"""H1 observations (SPEC §5.2 "Observations (H1)", §5.7; D-014, D-034): routine METARs at the H1 station, read from
AviationWeather.gov (AWC) and the NWS API together.

- `fetch_reports(...)` (async): both feeds for one station over a span, merged with `metar.merge_reports` (AWC text
  wins, NWS fills its gaps, D-014). One feed failing is a warning; both failing means nobody answered (`answered`
  is empty) and the caller must not treat "no report" as a fact.
- `refresh_observation(...)` (async; the `refresh_forecasts` job calls it): the newest usable routine report (routine,
  with a T-group, observed at or before now) becomes the station's stored `ObservationRecord` (`app_kv`
  `latest_obs:<station>`) when it is newer than the stored one or a correction of it.
- `usable_observation(session, station, now)`: the stored record when it was fetched by `now` and observed at most
  3 h before `now` (`OBS_MAX_AGE`, like NBM's 3 h freshness rule), else `(None, reason)`. An H1 question opens and
  refreshes only with one: the prompt players see and the facts models get both carry it (parity, fail closed).

Temperatures always come from the T-group (`metar.Metar.temp_c_tenths`), never from decoded feed fields.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.data import awc, nws
from app.data.http import Clock, FetchError, Sleep
from app.data.metar import SOURCE_AWC, SOURCE_NWS, Metar, latest_routine, merge_reports, tenths_c_to_f
from app.db import session_scope, utcnow
from app.models import AppKV
from app.timeutil import as_utc

OBS_PREFIX = "latest_obs:"
OBS_MAX_AGE = timedelta(hours=3)  # a routine METAR comes every hour; 3 h allows two missed reports
OBS_LOOKBACK = timedelta(hours=3)  # how far back `refresh_observation` reads
AWC_MAX_HOURS = 48  # AWC's `hours` goes back from now; older windows rely on NWS's explicit start/end
FEED_ERRORS = (FetchError, ValueError, KeyError, TypeError)


# ================================================================================================= stored record
@dataclass(frozen=True)
class ObservationRecord:
    """The latest routine observation stored for a station: what the H1 prompt (and the model prompt) shows."""

    station: str
    obs_time_utc: datetime
    temp_c_tenths: int  # exact T-group value
    source: str  # awc_metar | nws_metar
    report: str  # the METAR text (public aviation weather; never personal data)
    raw_payload_id: int
    fetched_at: datetime

    @property
    def temp_f(self) -> float:
        """°F with the decimal kept, exact to the hundredth (`metar.tenths_c_to_f`)."""
        return tenths_c_to_f(self.temp_c_tenths)

    def to_json(self) -> dict[str, Any]:
        """JSON-safe dict for `app_kv.value`."""
        return {"station": self.station, "obs_time_utc": as_utc(self.obs_time_utc).isoformat(),
                "temp_c_tenths": self.temp_c_tenths, "source": self.source, "report": self.report,
                "raw_payload_id": self.raw_payload_id, "fetched_at": as_utc(self.fetched_at).isoformat()}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ObservationRecord:
        """Inverse of `to_json` (raises `KeyError`/`TypeError`/`ValueError` on a malformed record)."""
        tenths = data["temp_c_tenths"]
        if isinstance(tenths, bool) or not isinstance(tenths, int):
            raise TypeError("temp_c_tenths must be an integer")
        return cls(station=str(data["station"]), obs_time_utc=as_utc(datetime.fromisoformat(data["obs_time_utc"])),
                   temp_c_tenths=tenths, source=str(data["source"]), report=str(data["report"]),
                   raw_payload_id=int(data["raw_payload_id"]),
                   fetched_at=as_utc(datetime.fromisoformat(data["fetched_at"])))

    @classmethod
    def of(cls, report: Metar, raw_payload_id: int, fetched_at: datetime) -> ObservationRecord:
        """The record for a usable routine report (`ValueError` for a special or a report without a T-group)."""
        tenths = report.temp_c_tenths
        if not report.usable or tenths is None:
            raise ValueError("only a routine report with a T-group can be the H1 observation")
        return cls(station=report.station, obs_time_utc=report.obs_time_utc, temp_c_tenths=tenths,
                   source=report.source, report=report.raw, raw_payload_id=raw_payload_id,
                   fetched_at=as_utc(fetched_at))


def obs_key(station: str) -> str:
    """`app_kv` key of a station's latest observation."""
    return f"{OBS_PREFIX}{station.strip().upper()}"


def load_observation(session: Session, station: str) -> ObservationRecord | None:
    """The stored latest observation for `station`, or `None` (none yet, or an unreadable record)."""
    row = session.get(AppKV, obs_key(station))
    if row is None or not isinstance(row.value, dict):
        return None
    try:
        return ObservationRecord.from_json(row.value)
    except (KeyError, TypeError, ValueError):
        return None


def save_observation(session: Session, record: ObservationRecord, now: datetime) -> None:
    """Insert or replace the station's latest observation."""
    key = obs_key(record.station)
    row = session.get(AppKV, key)
    if row is None:
        session.add(AppKV(key=key, value=record.to_json(), updated_at=as_utc(now)))
    else:
        row.value = record.to_json()
        row.updated_at = as_utc(now)
    session.flush()


def replaces(new: ObservationRecord, old: ObservationRecord | None) -> bool:
    """True when `new` should replace the stored record: nothing stored, a later observation, or a correction of the
    same observation (different text). An older report never replaces a newer one."""
    if old is None or new.obs_time_utc > old.obs_time_utc:
        return True
    return new.obs_time_utc == old.obs_time_utc and new.report != old.report


def _hm(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes // 60}:{minutes % 60:02d}"


def usable_observation(session: Session, station: str, now: datetime) -> tuple[ObservationRecord | None, str | None]:
    """The station's latest routine observation if usable at `now` (fetched by `now`, observed ≤ 3 h before `now`),
    else `(None, why)`. Reads stored data only (no network)."""
    now = as_utc(now)
    record = load_observation(session, station)
    if record is None:
        return None, "no routine observation stored yet"
    if record.fetched_at > now or record.obs_time_utc > now:
        return None, "only an observation fetched after the check time"
    age = now - record.obs_time_utc
    if age > OBS_MAX_AGE:
        return None, f"latest routine observation is {_hm(age)} old (limit {_hm(OBS_MAX_AGE)})"
    return record, None


# ======================================================================================================== feeds
@dataclass
class ReportsFetch:
    """Merged reports from both feeds, which feeds answered, their raw payload ids and fetch times, and failures."""

    reports: list[Metar] = field(default_factory=list)
    answered: list[str] = field(default_factory=list)  # awc_metar / nws_metar that returned a parsed payload
    raw_payload_ids: dict[str, int] = field(default_factory=dict)
    fetched_at: dict[str, datetime] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)  # source → error text

    @property
    def ok(self) -> bool:
        """True when at least one feed answered (an empty answer is still an answer)."""
        return bool(self.answered)

    def failure_text(self) -> str:
        """`awc_metar: …; nws_metar: …` for logs and job errors."""
        return "; ".join(f"{source}: {error}" for source, error in sorted(self.failures.items()))


def awc_hours(start: datetime, now: datetime) -> int:
    """AWC's `hours` (back from now) covering `start`: at least the usual 3, at most 48."""
    span = (as_utc(now) - as_utc(start)).total_seconds() / 3600
    return max(awc.DEFAULT_HOURS, min(AWC_MAX_HOURS, math.ceil(span) + 1))


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:200]


async def fetch_reports(client: httpx.AsyncClient, factory: sessionmaker[Session], station: str, start: datetime,
                        end: datetime, *, user_agent: str, clock: Clock = utcnow,
                        sleep: Sleep = asyncio.sleep) -> ReportsFetch:
    """Read both METAR feeds for `station` covering `[start, end]` (raw payloads stored by the adapters) and merge
    them (D-014). Never raises for a feed failure: it lands in `failures`."""
    out = ReportsFetch()
    awc_reports: list[Metar] = []
    nws_reports: list[Metar] = []
    try:
        got = await awc.fetch_metars(client, factory, [station], awc_hours(start, clock()), clock=clock, sleep=sleep)
        awc_reports = got.reports
        out.answered.append(SOURCE_AWC)
        out.raw_payload_ids[SOURCE_AWC] = got.raw_payload_id
        out.fetched_at[SOURCE_AWC] = got.fetched_at
    except FEED_ERRORS as exc:
        out.failures[SOURCE_AWC] = _error_text(exc)
    try:
        got_nws = await nws.fetch_observations(client, factory, station, start, end, user_agent=user_agent,
                                               clock=clock, sleep=sleep)
        nws_reports = got_nws.reports
        out.answered.append(SOURCE_NWS)
        out.raw_payload_ids[SOURCE_NWS] = got_nws.raw_payload_id
        out.fetched_at[SOURCE_NWS] = got_nws.fetched_at
    except FEED_ERRORS as exc:
        out.failures[SOURCE_NWS] = _error_text(exc)
    out.reports = merge_reports(awc_reports, nws_reports)
    return out



@dataclass
class ObservationRefresh:
    """What one `refresh_observation` run did. `errors` only when no feed answered (the job may alert)."""

    station: str
    record: ObservationRecord | None = None  # the stored record after the run
    updated: bool = False
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when at least one feed answered."""
        return not self.errors

    def summary(self) -> str:
        """One log line."""
        if self.record is None:
            head = "no routine observation stored"
        else:
            head = (f"{'new' if self.updated else 'unchanged'} obs {self.record.obs_time_utc:%d %H:%M}Z "
                    f"{self.record.temp_f:g}°F ({self.record.source})")
        extra = self.errors + self.warnings
        return head + (f"; {'; '.join(extra)}" if extra else "")


def _store_if_newer(factory: sessionmaker[Session], record: ObservationRecord,
                    now: datetime) -> tuple[ObservationRecord, bool]:
    with session_scope(factory) as session:
        stored = load_observation(session, record.station)
        if replaces(record, stored):
            save_observation(session, record, now)
            return record, True
        assert stored is not None
        return stored, False


def _stored(factory: sessionmaker[Session], station: str) -> ObservationRecord | None:
    with session_scope(factory) as session:
        return load_observation(session, station)


async def refresh_observation(client: httpx.AsyncClient, factory: sessionmaker[Session], station: str, *,
                              user_agent: str, clock: Clock = utcnow,
                              sleep: Sleep = asyncio.sleep) -> ObservationRefresh:
    """Read both feeds for the last 3 h and store the newest usable routine report as the station's observation
    (see the module docstring). Never raises for a feed failure."""
    now = as_utc(clock())
    out = ObservationRefresh(station=station)
    fetched = await fetch_reports(client, factory, station, now - OBS_LOOKBACK, now, user_agent=user_agent,
                                  clock=clock, sleep=sleep)
    if not fetched.ok:
        out.errors.append(f"{station} METAR feeds: {fetched.failure_text()}")
        out.record = await asyncio.to_thread(_stored, factory, station)
        return out
    if fetched.failures:
        out.warnings.append(f"{station} METAR feed down, the other answered: {fetched.failure_text()}")
    latest = latest_routine(fetched.reports, station, now)
    if latest is None:
        out.warnings.append(f"{station}: no routine report with a temperature group in the last 3 h")
        out.record = await asyncio.to_thread(_stored, factory, station)
        return out
    record = ObservationRecord.of(latest, fetched.raw_payload_ids[latest.source], fetched.fetched_at[latest.source])
    out.record, out.updated = await asyncio.to_thread(_store_if_newer, factory, record, now)
    return out

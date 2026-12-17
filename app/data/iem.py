"""Iowa Environmental Mesonet (IEM): CLI daily climate rows and NBM MOS (`NBS`) — URLs and payload parsing.

Verified against live responses on 2026-12-17 (T03); details in `docs/api-notes/iem.md`, trimmed payloads in
`tests/fixtures/iem/`. Parsing here is pure (dict/str in, dataclasses out) so settlement (T09), adapters (T06) and the
Blind Replay builder share one reading of these payloads. Async fetchers arrive with T06.

CLI JSON (`/json/cli.py?station=KNYC&year=2026`): `{"results": [row, ...], "generated_at": ...}`; one row per
climate day with `valid` (local date), integer `high` (°F; `"M"` when missing) and `product`, an id whose first 12
characters are the product's UTC issue time `YYYYMMDDHHMM` (e.g. `202612150641-KOKX-CDUS41-CLINYC`). A row is final
only when that time is at or after the local midnight ending the climate day (SPEC §5.7).

NBS MOS JSON (`/api/1/mos.json?station=KNYC&model=NBS&runtime=...`): `{"schema": ..., "data": [row, ...]}`, one row
per (station, run, 3-hourly forecast time). IEM keeps NBS runs at 00/06/12/18Z. The daytime maximum lives in `txn` on
the row whose `ftime_utc` is 00Z after the target date (`n_x` is null for NBS); the 12Z `txn` is the overnight minimum
and `xnd` is the NBM spread of that max/min (°F).

Async fetchers (T06) store every response in `raw_payloads` and record the last good fetch (`app/data/freshness.py`):
`fetch_cli_rows` serves the whole-year CLI file from storage for 15 minutes per station (SPEC §5.7), `fetch_nbs_runs`
reads one NBS run.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.data.freshness import FetchState, remember_ok
from app.data.http import Clock, Sleep
from app.data.raw_store import fetch_and_store
from app.db import utcnow
from app.timeutil import as_utc, next_local_midnight_utc

IEM_BASE = "https://mesonet.agron.iastate.edu"
CLI_JSON_URL = IEM_BASE + "/json/cli.py?station={station}&year={year}"
NBS_MOS_URL = IEM_BASE + "/api/1/mos.json?{stations}&model=NBS&runtime={runtime}"
NWSTEXT_URL = IEM_BASE + "/api/1/nwstext/{product}"
CLI_ENDPOINT = IEM_BASE + "/json/cli.py"
MOS_ENDPOINT = IEM_BASE + "/api/1/mos.json"
CLI_CACHE = timedelta(minutes=15)  # SPEC §5.7: the CLI file is the whole year; cache it per station
CLI_SOURCE = "iem_cli"
NBS_SOURCE = "iem_nbs"

# Point in time for Blind Replay (SPEC §5.10): the latest NBS run issued ≥ 6 h before 13:00 UTC on the target date.
REPLAY_REFERENCE_HOUR_UTC = 13
REPLAY_LEAD = timedelta(hours=6)
# Fail closed when the newest usable run is older than this (a player that morning would have seen something newer).
REPLAY_MAX_RUN_AGE = timedelta(hours=12)

_PRODUCT_TS = re.compile(r"^(\d{12})-")
_CLI_SUMMARY_DATE = re.compile(r"CLIMATE SUMMARY FOR\s+([A-Z]+)\s+(\d{1,2})\s+(\d{4})")
_CLI_MAXIMUM = re.compile(r"^\s*MAXIMUM\s+(-?\d+|MM)\b", re.MULTILINE)
_MONTHS = {
    name: index
    for index, name in enumerate(
        ("JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST", "SEPTEMBER", "OCTOBER",
         "NOVEMBER", "DECEMBER"),
        start=1,
    )
}


# ----------------------------------------------------------------------------------------------------------- URLs
def cli_json_url(station: str, year: int) -> str:
    """IEM CLI JSON for one station and a whole year (cache ~15 min per station; it is the full year)."""
    return CLI_JSON_URL.format(station=station, year=year)


def nbs_mos_url(stations: Sequence[str], runtime_utc: datetime) -> str:
    """IEM MOS JSON for one `NBS` run (up to 6 stations per request)."""
    if not 1 <= len(stations) <= 6:
        raise ValueError("IEM MOS accepts 1 to 6 stations per request")
    query = "&".join(f"station={s}" for s in stations)
    return NBS_MOS_URL.format(stations=query, runtime=as_utc(runtime_utc).strftime("%Y-%m-%dT%H:%MZ"))


def nwstext_url(product: str) -> str:
    """Raw NWS text of a product id from a CLI row (e.g. the CLI bulletin behind a daily high)."""
    return NWSTEXT_URL.format(product=product)


# ------------------------------------------------------------------------------------------------------------ CLI
@dataclass(frozen=True)
class CliRow:
    """One IEM CLI climate-day row, reduced to what settlement needs."""

    station: str
    valid: date
    high_f: int | None
    high_time: str | None
    product: str
    product_ts_utc: datetime

    @property
    def high(self) -> int | None:
        """The daily high (°F) as published, `None` when missing (card name for `high_f`)."""
        return self.high_f

    @property
    def product_id(self) -> str:
        """The CLI product id (`settlements.product_id`), e.g. `202612150641-KOKX-CDUS41-CLINYC`."""
        return self.product

    def is_final_for(self, day: date, tz_name: str) -> bool:
        """True when this row is the final report for climate day `day`: it is that day's row and its product was
        issued at/after the local midnight ending the day (SPEC §5.7). An afternoon preliminary is never final."""
        return self.valid == day and self.product_ts_utc >= next_local_midnight_utc(day, tz_name)


def cli_product_time(product: str) -> datetime:
    """UTC issue time from a CLI `product` id's `YYYYMMDDHHMM` prefix. Raises `ValueError` if it is malformed."""
    match = _PRODUCT_TS.match(product or "")
    if not match:
        raise ValueError(f"CLI product id without a YYYYMMDDHHMM prefix: {product!r}")
    return datetime.strptime(match.group(1), "%Y%m%d%H%M").replace(tzinfo=UTC)


def parse_cli_payload(payload: Mapping[str, Any]) -> list[CliRow]:
    """Rows of an IEM CLI JSON payload. A missing/non-integer `high` (e.g. `"M"`) becomes `None` (wait, never guess)."""
    rows: list[CliRow] = []
    for raw in payload.get("results") or []:
        high = raw.get("high")
        rows.append(
            CliRow(
                station=str(raw["station"]),
                valid=date.fromisoformat(raw["valid"]),
                high_f=high if isinstance(high, int) and not isinstance(high, bool) else None,
                high_time=raw.get("high_time") if isinstance(raw.get("high_time"), str) else None,
                product=str(raw["product"]),
                product_ts_utc=cli_product_time(str(raw["product"])),
            )
        )
    return rows


def find_cli_row(rows: Iterable[CliRow], station: str, day: date) -> CliRow | None:
    """The row for `station` on climate day `day`, or `None`."""
    return next((row for row in rows if row.station == station and row.valid == day), None)


def is_final_cli(row: CliRow, tz_name: str) -> bool:
    """True when the row's product was issued at/after the local midnight ending its climate day (SPEC §5.7)."""
    return row.product_ts_utc >= next_local_midnight_utc(row.valid, tz_name)


def settled_high(row: CliRow, tz_name: str) -> int | None:
    """The official daily high (°F) if the row is final and has a value; otherwise `None` (keep waiting)."""
    if row.high_f is None or not is_final_cli(row, tz_name):
        return None
    return row.high_f


@dataclass(frozen=True)
class CliText:
    """What we read from a raw CLI bulletin: the climate day it summarizes and its temperature MAXIMUM."""

    summary_date: date | None
    maximum_f: int | None


def parse_cli_text(text: str) -> CliText:
    """Climate-summary date and the first `MAXIMUM` value of the TEMPERATURE section of a CLI bulletin."""
    summary: date | None = None
    m = _CLI_SUMMARY_DATE.search(text)
    if m and m.group(1) in _MONTHS:
        summary = date(int(m.group(3)), _MONTHS[m.group(1)], int(m.group(2)))
    maximum: int | None = None
    section = text.find("TEMPERATURE (F)")
    if section >= 0:
        mx = _CLI_MAXIMUM.search(text, section)
        if mx and mx.group(1) != "MM":
            maximum = int(mx.group(1))
    return CliText(summary_date=summary, maximum_f=maximum)


# ------------------------------------------------------------------------------------------------------------ NBS
@dataclass(frozen=True)
class NbsRow:
    """One `NBS` MOS row: a station, a run (`runtime_utc`) and a 3-hourly forecast time (`ftime_utc`)."""

    station: str
    runtime_utc: datetime
    ftime_utc: datetime
    tmp_f: int | None
    txn_f: float | None
    xnd_f: float | None


def _iem_utc(value: str) -> datetime:
    """IEM `*_utc` strings look like `2026-12-14T06:00:00.000` (UTC, no offset)."""
    return datetime.fromisoformat(value.replace("Z", "")).replace(tzinfo=UTC)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def parse_nbs_payload(payload: Mapping[str, Any]) -> list[NbsRow]:
    """Rows of an IEM MOS JSON payload for `model=NBS` (rows of other models are skipped)."""
    rows: list[NbsRow] = []
    for raw in payload.get("data") or []:
        if raw.get("model") != "NBS":
            continue
        tmp = _number(raw.get("tmp"))
        rows.append(
            NbsRow(
                station=str(raw["station"]),
                runtime_utc=_iem_utc(raw["runtime_utc"]),
                ftime_utc=_iem_utc(raw["ftime_utc"]),
                tmp_f=int(tmp) if tmp is not None else None,
                txn_f=_number(raw.get("txn")),
                xnd_f=_number(raw.get("xnd")),
            )
        )
    return rows


def replay_run_cutoff_utc(target: date) -> datetime:
    """Latest NBS run time allowed for a replay item on `target`: 13:00 UTC − 6 h = 07:00 UTC that day."""
    return datetime.combine(target, time(REPLAY_REFERENCE_HOUR_UTC), tzinfo=UTC) - REPLAY_LEAD


def select_replay_run(runtimes: Iterable[datetime], target: date) -> datetime | None:
    """Point-in-time run for `target`: the latest run at/before the cutoff, if it is ≤ 12 h older than the cutoff.

    Later runs are never used (no lookahead). `None` when no run qualifies (fail closed).
    """
    cutoff = replay_run_cutoff_utc(target)
    eligible = [as_utc(t) for t in runtimes if as_utc(t) <= cutoff]
    if not eligible:
        return None
    best = max(eligible)
    return best if cutoff - best <= REPLAY_MAX_RUN_AGE else None


def daytime_max_ftime_utc(target: date) -> datetime:
    """`ftime_utc` of the NBS row carrying the daytime max for local date `target`: 00Z on the next UTC day."""
    return datetime.combine(target + timedelta(days=1), time(0), tzinfo=UTC)


def nbs_daytime_max(rows: Iterable[NbsRow], station: str, runtime_utc: datetime, target: date) -> NbsRow | None:
    """The row holding the NBS daytime max (`txn`) for `station`, run `runtime_utc` and local date `target`."""
    want = daytime_max_ftime_utc(target)
    run = as_utc(runtime_utc)
    for row in rows:
        if row.station == station and row.runtime_utc == run and row.ftime_utc == want and row.txn_f is not None:
            return row
    return None


@dataclass(frozen=True)
class NbsRun:
    """One NBS MOS run for one station: its cycle time and 3-hourly rows (SPEC §5.10 replay, §7 benchmark)."""

    station: str
    runtime_utc: datetime
    rows: tuple[NbsRow, ...]

    def daytime_max(self, target: date) -> float | None:
        """The NBS daytime max (`txn` on the 00Z row after `target`, D-007/D-015) in °F, or `None` if absent."""
        row = nbs_daytime_max(self.rows, self.station, self.runtime_utc, target)
        return row.txn_f if row is not None else None


def parse_nbs_runs(payload: Mapping[str, Any]) -> list[NbsRun]:
    """NBS rows grouped into runs per (station, runtime), ordered by station then runtime, rows by forecast time."""
    groups: dict[tuple[str, datetime], list[NbsRow]] = {}
    for row in parse_nbs_payload(payload):
        groups.setdefault((row.station, row.runtime_utc), []).append(row)
    return [NbsRun(station=station, runtime_utc=runtime, rows=tuple(sorted(rows, key=lambda r: r.ftime_utc)))
            for (station, runtime), rows in sorted(groups.items())]


# ---------------------------------------------------------------------------------------------- async fetchers
def cli_params(station: str, year: int) -> dict[str, Any]:
    """Query for one station's whole-year CLI JSON."""
    return {"station": station, "year": year}


def nbs_params(stations: Sequence[str], runtime_utc: datetime) -> dict[str, Any]:
    """Query for one NBS run at up to 6 stations (`station` repeats)."""
    if not 1 <= len(stations) <= 6:
        raise ValueError("IEM MOS accepts 1 to 6 stations per request")
    return {"station": list(stations), "model": "NBS", "runtime": as_utc(runtime_utc).strftime("%Y-%m-%dT%H:%MZ")}


@dataclass(frozen=True)
class CliFetch:
    """Parsed CLI rows plus the stored raw payload they came from (`from_cache`: no request was made)."""

    rows: list[CliRow]
    raw_payload_id: int
    fetched_at: datetime
    from_cache: bool


async def fetch_cli_rows(client: httpx.AsyncClient, factory: sessionmaker[Session], station: str, year: int, *,
                         clock: Clock = utcnow, sleep: Sleep = asyncio.sleep,
                         max_age: timedelta = CLI_CACHE) -> CliFetch:
    """The station's CLI rows for `year`, from a stored response ≤ `max_age` old, else a new GET (stored).

    Raises `FetchError` (no answer or non-2xx) or `ValueError`/`KeyError` (unparsable payload).
    """
    stored = await fetch_and_store(client, factory, source=CLI_SOURCE, url=CLI_ENDPOINT,
                                   params=cli_params(station, year), clock=clock, sleep=sleep, max_age=max_age)
    stored.result.raise_for_status()
    rows = parse_cli_payload(stored.json())
    fetched_at = stored.result.fetched_at
    if not stored.from_cache:
        await remember_ok(factory, FetchState(CLI_SOURCE, station, fetched_at, stored.raw_payload_id), fetched_at)
    return CliFetch(rows=rows, raw_payload_id=stored.raw_payload_id, fetched_at=fetched_at,
                    from_cache=stored.from_cache)


@dataclass(frozen=True)
class NbsFetch:
    """Parsed NBS runs plus the stored raw payload they came from."""

    runs: list[NbsRun]
    raw_payload_id: int
    fetched_at: datetime


async def fetch_nbs_runs(client: httpx.AsyncClient, factory: sessionmaker[Session], stations: Sequence[str],
                         runtime_utc: datetime, *, clock: Clock = utcnow,
                         sleep: Sleep = asyncio.sleep) -> NbsFetch:
    """One NBS run for `stations` (IEM answers 404 for a run it doesn't have → `FetchError`)."""
    stored = await fetch_and_store(client, factory, source=NBS_SOURCE, url=MOS_ENDPOINT,
                                   params=nbs_params(stations, runtime_utc), clock=clock, sleep=sleep)
    stored.result.raise_for_status()
    runs = parse_nbs_runs(stored.json())
    fetched_at = stored.result.fetched_at
    await remember_ok(factory, FetchState(NBS_SOURCE, ",".join(stations), fetched_at, stored.raw_payload_id),
                      fetched_at)
    return NbsFetch(runs=runs, raw_payload_id=stored.raw_payload_id, fetched_at=fetched_at)

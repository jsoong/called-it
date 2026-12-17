"""Forecast inputs for questions: fetch per run/cycle, freshness rules and `usable_inputs` (SPEC §5.2, DATA-1/2,
OPS-4, NFR-2).

`refresh_inputs(...)` (async; the `refresh_forecasts` job of T07 calls it) reads each model's `static/meta.json`
once, then per station:
- **NBM** (`ncep_nbm_conus`): fetched only when meta.json shows a new, settled run that our stored data isn't labeled
  with; when meta.json fails or is stalled (run ≥ 3 h old) it fetches on time instead, at most hourly (D-011). The
  run label needs meta.json read before *and* after the fetch to agree (`openmeteo.nbm_run_utc`). If NBM fails and
  our last good data is ≥ 2 h old (or missing), the `gfs_seamless` fallback is fetched (never labeled).
- **Each ensemble family** (ECMWF, GEFS; one call each, D-013): fetched for a new settled cycle, when its data is
  ≥ 3 h old (so the 6 h rule only trips when the source is really failing), or hourly when meta.json fails.
A fetch counts as successful only when the payload parses (NBM: covers local today and tomorrow; a family: ≥ 90 %
of its member columns). Every response is stored in `raw_payloads`; every Open-Meteo call is counted in `app_kv`
(`freshness.record_openmeteo_call`); a successful fetch replaces the source's `FetchState`.

`usable_inputs(session, station, target, now)` reads stored data only (no network) and applies §5.2:
- NBM usable ⇔ last successful fetch ≤ 3 h old and its hourly series covers the target (all local hours of a daily
  target; the exact hour of an H1 target). A missing or frozen run label never makes it unusable.
- A family usable ⇔ fetched ≤ 6 h ago, cycle ≤ 24 h old when known, and ≥ 90 % of its members (46 of 51, 28 of 31)
  have a value for the target.
Data fetched after `now` is never used (point in time).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.core.reference import FAMILIES_NONE, EnsembleMembers
from app.data import openmeteo as om
from app.data.freshness import FetchState, load_state, record_openmeteo_call, save_state
from app.data.http import Clock, FetchError, FetchResult, Sleep, fetch
from app.data.raw_store import payload_json, store_raw_payload
from app.db import session_scope, utcnow
from app.models import RawPayload
from app.stations import GAME_STATIONS, Station, get_station
from app.timeutil import as_utc

log = logging.getLogger(__name__)

NBM_SOURCE = "nbm"
NBM_MAX_FETCH_AGE = timedelta(hours=3)  # SPEC §5.2
NBM_ON_TIME_EVERY = timedelta(hours=1)  # D-011: cadence when meta.json can't tell us about new runs
NBM_FALLBACK_AFTER = timedelta(hours=2)  # use gfs_seamless only when our NBM data is this old (or missing)
ENS_MAX_FETCH_AGE = timedelta(hours=6)  # SPEC §5.2
ENS_MAX_CYCLE_AGE = timedelta(hours=24)  # SPEC §5.2
ENS_REFETCH_EVERY = timedelta(hours=3)  # keep fetch age well inside 6 h while the source is up
ENS_ON_TIME_EVERY = timedelta(hours=1)  # cadence when a family's meta.json fails
RAW_FORECAST = "openmeteo_forecast"
RAW_ENSEMBLE = "openmeteo_ensemble"
RAW_META = "openmeteo_meta"

Target = date | datetime  # a local date (daily high) or an aware instant (H1 hour)


def family_source(family: om.EnsembleFamily) -> str:
    """`FetchState.source` of an ensemble family: `ens_ECMWF`, `ens_GEFS`."""
    return f"ens_{family.label}"


def _hm(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    sign = "-" if minutes < 0 else ""
    minutes = abs(minutes)
    return f"{sign}{minutes // 60}:{minutes % 60:02d}"


def _is_hourly(target: Target) -> bool:
    return isinstance(target, datetime)


def _target_text(target: Target) -> str:
    return f"{as_utc(target):%Y-%m-%d %H:%MZ}" if isinstance(target, datetime) else target.isoformat()


# ================================================================================================ fetch decisions
@dataclass(frozen=True)
class FetchDecision:
    """Whether to fetch a source now, and why (logged in the refresh report)."""

    fetch: bool
    reason: str


def should_fetch_nbm(state: FetchState | None, meta: om.ModelMeta | None, now: datetime) -> FetchDecision:
    """Fetch the NBM forecast now? Per run when meta.json is trustworthy, else on time at most hourly (D-011)."""
    if state is None:
        return FetchDecision(True, "no NBM data yet")
    if state.model != om.NBM_MODEL:
        return FetchDecision(True, f"last data came from the {state.model} fallback")
    if meta is not None and meta.settled(now) and not om.nbm_meta_stalled(meta, now):
        if state.run_utc != meta.init_utc:
            return FetchDecision(True, f"new run {meta.init_utc:%d %H}Z")
        return FetchDecision(False, f"run {meta.init_utc:%d %H}Z already stored")
    if now - state.fetched_at >= NBM_ON_TIME_EVERY:
        return FetchDecision(True, "meta.json unavailable, unsettled or stalled: on-time fetch")
    return FetchDecision(False, "meta.json unavailable, unsettled or stalled; fetched < 1 h ago")


def should_fetch_family(state: FetchState | None, meta: om.ModelMeta | None, now: datetime) -> FetchDecision:
    """Fetch an ensemble family now? Per cycle, plus every 3 h regardless, plus hourly when meta.json fails."""
    if state is None:
        return FetchDecision(True, "no data yet")
    age = now - state.fetched_at
    if age >= ENS_REFETCH_EVERY:
        return FetchDecision(True, f"data is {_hm(age)} old")
    if meta is None:
        if age >= ENS_ON_TIME_EVERY:
            return FetchDecision(True, "meta.json unavailable: on-time fetch")
        return FetchDecision(False, "meta.json unavailable; fetched < 1 h ago")
    if meta.settled(now) and state.run_utc != meta.init_utc:
        return FetchDecision(True, f"new cycle {meta.init_utc:%d %H}Z")
    return FetchDecision(False, "cycle unchanged or not settled yet")


# ======================================================================================================= refresh
@dataclass
class RefreshReport:
    """What one `refresh_inputs` run did. `errors` = a source failed (the job may alert); `warnings` = degraded but
    working (meta.json missing, fallback model in use); `new_data` = stations that got a new successful fetch."""

    started_at: datetime
    fetched: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    new_data: set[str] = field(default_factory=set)

    @property
    def ok(self) -> bool:
        """True when no source failed."""
        return not self.errors

    def summary(self) -> str:
        """One log line."""
        return (f"fetched {len(self.fetched)}, skipped {len(self.skipped)}, warnings {len(self.warnings)}, "
                f"errors {len(self.errors)}" + (f": {'; '.join(self.errors)[:300]}" if self.errors else ""))


@dataclass
class _Run:
    client: httpx.AsyncClient
    factory: sessionmaker[Session]
    clock: Clock
    sleep: Sleep
    report: RefreshReport


def _store(factory: sessionmaker[Session], *, source: str, params: dict[str, Any], result: FetchResult,
           at: datetime, kind: str, weight: float, state: FetchState | None) -> int:
    """Store one Open-Meteo response, count the call and (for a successful fetch) replace the source's state."""
    with session_scope(factory) as session:
        row = store_raw_payload(session, source=source, url=result.url, body=result.text,
                                fetched_at=result.fetched_at, http_status=result.status, params=params)
        record_openmeteo_call(session, at, weight, kind)
        if state is not None:
            save_state(session, replace(state, raw_payload_id=row.id), at)
        return row.id


def _load_state(factory: sessionmaker[Session], source: str, station: str) -> FetchState | None:
    with session_scope(factory) as session:
        return load_state(session, source, station)


async def _get(run: _Run, url: str, params: dict[str, Any] | None, what: str) -> FetchResult | None:
    try:
        return await fetch(run.client, url, params=params, clock=run.clock, sleep=run.sleep)
    except FetchError as exc:
        run.report.errors.append(f"{what}: {exc}")
        return None


async def _read_meta(run: _Run, domain: str) -> om.ModelMeta | None:
    """meta.json of `domain`, stored and counted; `None` (with a warning, never an error) when it can't be read."""
    try:
        result = await fetch(run.client, om.meta_url(domain), clock=run.clock, sleep=run.sleep)
    except FetchError as exc:
        run.report.warnings.append(f"meta.json {domain}: {exc}")
        return None
    await asyncio.to_thread(_store, run.factory, source=RAW_META, params={"domain": domain}, result=result,
                            at=result.fetched_at, kind="meta", weight=om.call_weight(result, "meta"), state=None)
    if not result.ok:
        run.report.warnings.append(f"meta.json {domain}: HTTP {result.status}")
        return None
    try:
        return om.parse_meta(result.json(), domain)
    except ValueError as exc:
        run.report.warnings.append(f"meta.json {domain}: {exc}")
        return None


def _forecast_problem(forecast: om.NbmForecast, at: datetime, tz: str) -> str | None:
    today = as_utc(at).astimezone(ZoneInfo(tz)).date()
    missing = [d.isoformat() for d in (today, today + timedelta(days=1)) if not forecast.covers(d)]
    return f"hourly series does not cover {', '.join(missing)}" if missing else None


async def _fetch_forecast_model(run: _Run, station: Station, model: str, meta_before: om.ModelMeta | None) -> bool:
    """Fetch, validate and store one forecast model for `station`; True when it became the station's NBM data."""
    sid, params = station.station_id, om.forecast_params(station, model)
    result = await _get(run, om.FORECAST_URL, params, f"{sid} {model}")
    if result is None:
        return False
    run_utc: datetime | None = None
    if model == om.NBM_MODEL and result.ok:
        meta_after = await _read_meta(run, om.NBM_MODEL)
        run_utc = om.nbm_run_utc(model, meta_before, meta_after, result.started_at)
    problem: str | None = None
    if not result.ok:
        problem = f"HTTP {result.status}"
    else:
        try:
            forecast = om.parse_forecast(result.json(), tz=station.tz, model=model, run_utc=run_utc,
                                         fetched_at=result.fetched_at)
            problem = _forecast_problem(forecast, result.fetched_at, station.tz)
        except ValueError as exc:
            problem = str(exc)
    state = None if problem else FetchState(NBM_SOURCE, sid, result.fetched_at, 0, model=model, run_utc=run_utc)
    await asyncio.to_thread(_store, run.factory, source=RAW_FORECAST, params=params, result=result,
                            at=result.fetched_at, kind="forecast", weight=om.call_weight(result, "forecast"),
                            state=state)
    if problem:
        run.report.errors.append(f"{sid} {model}: {problem}")
        return False
    label = f"run {run_utc:%d %H}Z" if run_utc else f"latest (fetched {result.fetched_at:%H:%M}Z)"
    run.report.fetched.append(f"{sid} {model} ({label})")
    run.report.new_data.add(sid)
    return True


async def _refresh_nbm(run: _Run, station: Station, meta: om.ModelMeta | None) -> None:
    sid = station.station_id
    state = await asyncio.to_thread(_load_state, run.factory, NBM_SOURCE, sid)
    now = run.clock()
    decision = should_fetch_nbm(state, meta, now)
    if not decision.fetch:
        run.report.skipped.append(f"{sid} NBM: {decision.reason}")
        return
    if await _fetch_forecast_model(run, station, om.NBM_MODEL, meta):
        return
    if state is None or now - state.fetched_at >= NBM_FALLBACK_AFTER:
        if await _fetch_forecast_model(run, station, om.NBM_FALLBACK_MODEL, None):
            run.report.warnings.append(f"{sid}: NBM unavailable, using {om.NBM_FALLBACK_MODEL}")


async def _refresh_family(run: _Run, station: Station, family: om.EnsembleFamily, meta: om.ModelMeta | None) -> None:
    sid, source = station.station_id, family_source(family)
    state = await asyncio.to_thread(_load_state, run.factory, source, sid)
    decision = should_fetch_family(state, meta, run.clock())
    if not decision.fetch:
        run.report.skipped.append(f"{sid} {family.label}: {decision.reason}")
        return
    params = om.ensemble_params(station, family)
    result = await _get(run, om.ENSEMBLE_URL, params, f"{sid} {family.label}")
    if result is None:
        return
    cycle = meta.init_utc if meta is not None and meta.settled(result.started_at) else None
    problem: str | None = None
    count = 0
    if not result.ok:
        problem = f"HTTP {result.status}"
    else:
        try:
            ensemble = om.parse_ensemble(result.json(), tz=station.tz, families=[family],
                                         cycle_utc={family.label: cycle}, fetched_at=result.fetched_at)
            count = ensemble.member_count(family.label)
            if count < family.min_members:
                problem = f"{count} of {family.members} member columns (need {family.min_members})"
        except ValueError as exc:
            problem = str(exc)
    state_new = None if problem else FetchState(source, sid, result.fetched_at, 0, model=family.api_model,
                                                run_utc=cycle, members=count)
    await asyncio.to_thread(_store, run.factory, source=RAW_ENSEMBLE, params=params, result=result,
                            at=result.fetched_at, kind="ensemble",
                            weight=om.call_weight(result, "ensemble", members=family.members), state=state_new)
    if problem:
        run.report.errors.append(f"{sid} {family.label}: {problem}")
        return
    run.report.fetched.append(f"{sid} {family.label} ({count} members, cycle "
                              f"{f'{cycle:%d %H}Z' if cycle else 'unknown'})")
    run.report.new_data.add(sid)


async def refresh_inputs(client: httpx.AsyncClient, factory: sessionmaker[Session], *,
                         stations: Sequence[str] = GAME_STATIONS, clock: Clock = utcnow,
                         sleep: Sleep = asyncio.sleep) -> RefreshReport:
    """Bring stored NBM and ensemble data up to date for `stations` (see the module docstring). Never raises for a
    source failure: it lands in `report.errors` and the other sources still refresh."""
    run = _Run(client, factory, clock, sleep, RefreshReport(started_at=clock()))
    metas = {domain: await _read_meta(run, domain) for domain in (om.NBM_MODEL, *(f.domain for f in om.FAMILIES))}
    for sid in stations:
        station = get_station(sid)
        await _refresh_nbm(run, station, metas[om.NBM_MODEL])
        for family in om.FAMILIES:
            await _refresh_family(run, station, family, metas[family.domain])
    log.info("refresh_inputs: %s", run.report.summary())
    return run.report


# ================================================================================================ usable inputs
@dataclass(frozen=True)
class NbmInput:
    """The NBM anchor for one target: daily max (with its time) or the hourly value, plus provenance."""

    value_f: float
    model: str  # ncep_nbm_conus, or gfs_seamless when the fallback is in use
    run_utc: datetime | None  # None → "latest (fetched HH:MMZ)"
    fetched_at: datetime
    raw_payload_id: int
    argmax_utc: datetime | None = None  # daily targets: first hour of the max
    tz: str = "UTC"

    @property
    def argmax_local(self) -> datetime | None:
        """`argmax_utc` in station time (cold-front guard: is the max at/after 12:00 local?)."""
        return self.argmax_utc.astimezone(ZoneInfo(self.tz)) if self.argmax_utc else None

    @property
    def is_fallback(self) -> bool:
        """True when the value comes from `gfs_seamless`, not NBM (label it honestly)."""
        return self.model != om.NBM_MODEL


@dataclass(frozen=True)
class FamilyStatus:
    """One ensemble family for one target: usable (with member values) or not (with the reason)."""

    family: str  # ECMWF | GEFS
    usable: bool
    reason: str | None = None
    values_f: tuple[float, ...] = ()
    expected: int = 0
    cycle_utc: datetime | None = None
    fetched_at: datetime | None = None
    raw_payload_id: int | None = None


@dataclass(frozen=True)
class UsableInputs:
    """Everything a forecast snapshot needs for one (station, target), from stored data at `checked_at`."""

    station: str
    target: Target
    checked_at: datetime
    nbm: NbmInput | None
    families: tuple[FamilyStatus, ...]  # every family, ECMWF first
    nbm_reason: str | None = None

    @property
    def usable_families(self) -> tuple[FamilyStatus, ...]:
        """The families that passed the freshness rules."""
        return tuple(f for f in self.families if f.usable)

    @property
    def usable(self) -> bool:
        """True when a question may open or refresh: a usable NBM anchor and ≥ 1 usable family (SPEC §5.1–§5.2)."""
        return self.nbm is not None and bool(self.usable_families)

    @property
    def ens_families(self) -> str:
        """`forecast_snapshots.ens_families`: `ECMWF+GEFS`, `ECMWF`, `GEFS` or `NONE`."""
        return "+".join(f.family for f in self.usable_families) or FAMILIES_NONE

    @property
    def members_used(self) -> int:
        """`M`: member values available across the usable families."""
        return sum(len(f.values_f) for f in self.usable_families)

    def ensemble_members(self) -> EnsembleMembers:
        """The usable families' member values for `core.reference.p_ref` (unusable families stay empty)."""
        return om.ensemble_members({f.family: f.values_f for f in self.usable_families})

    @property
    def ens_cycles(self) -> dict[str, str | None]:
        """`forecast_snapshots.ens_cycles`: usable family → cycle (ISO UTC) or `None` when unknown."""
        return {f.family: (f.cycle_utc.isoformat() if f.cycle_utc else None) for f in self.usable_families}

    @property
    def ens_fetched_at(self) -> datetime | None:
        """Oldest fetch time among the usable families (`forecast_snapshots.ens_fetched_at`)."""
        times = [f.fetched_at for f in self.usable_families if f.fetched_at is not None]
        return min(times) if times else None

    @property
    def raw_payload_ids(self) -> dict[str, int]:
        """`forecast_snapshots.raw_payload_ids`: `nbm` and `ens_<family>` → `raw_payloads.id` of the data used."""
        ids: dict[str, int] = {}
        if self.nbm is not None:
            ids[NBM_SOURCE] = self.nbm.raw_payload_id
        for f in self.usable_families:
            if f.raw_payload_id is not None:
                ids[f"ens_{f.family}"] = f.raw_payload_id
        return ids

    @property
    def reasons(self) -> list[str]:
        """Why something is missing: NBM and each unusable family (empty when everything is usable)."""
        out = [f"NBM: {self.nbm_reason}"] if self.nbm_reason else []
        out += [f"{f.family}: {f.reason}" for f in self.families if not f.usable and f.reason]
        return out


def evaluate_nbm(state: FetchState | None, forecast: om.NbmForecast | None, target: Target, now: datetime,
                 tz: str = "UTC") -> tuple[NbmInput | None, str | None]:
    """The NBM anchor for `target` if NBM is usable at `now` (SPEC §5.2), else `(None, reason)`."""
    now = as_utc(now)
    if state is None:
        return None, "no NBM forecast fetched yet"
    if state.fetched_at > now:
        return None, "only data fetched after the check time"
    age = now - state.fetched_at
    if age > NBM_MAX_FETCH_AGE:
        return None, f"last fetched {_hm(age)} ago (limit {_hm(NBM_MAX_FETCH_AGE)})"
    if forecast is None:
        return None, "stored payload unreadable"
    if _is_hourly(target):
        value, argmax = forecast.value_at(target), None  # type: ignore[arg-type]
    else:
        value, argmax = forecast.daily_max(target), forecast.argmax_hour(target)
    if value is None:
        return None, f"hourly series does not cover {_target_text(target)}"
    return NbmInput(value_f=value, model=state.model or om.NBM_MODEL, run_utc=state.run_utc,
                    fetched_at=state.fetched_at, raw_payload_id=state.raw_payload_id,
                    argmax_utc=as_utc(argmax) if argmax else None, tz=tz), None


def evaluate_family(family: om.EnsembleFamily, state: FetchState | None, ensemble: om.Ensemble | None,
                    target: Target, now: datetime) -> FamilyStatus:
    """Is `family` usable for `target` at `now` (SPEC §5.2)? With its member values when it is."""
    now = as_utc(now)

    def unusable(reason: str) -> FamilyStatus:
        return FamilyStatus(family.label, False, reason, expected=family.members,
                            cycle_utc=state.run_utc if state else None, fetched_at=state.fetched_at if state else None,
                            raw_payload_id=state.raw_payload_id if state else None)

    if state is None:
        return unusable("not fetched yet")
    if state.fetched_at > now:
        return unusable("only data fetched after the check time")
    age = now - state.fetched_at
    if age > ENS_MAX_FETCH_AGE:
        return unusable(f"last fetched {_hm(age)} ago (limit {_hm(ENS_MAX_FETCH_AGE)})")
    if state.run_utc is not None and now - state.run_utc > ENS_MAX_CYCLE_AGE:
        return unusable(f"cycle {state.run_utc:%d %H}Z is {_hm(now - state.run_utc)} old "
                        f"(limit {_hm(ENS_MAX_CYCLE_AGE)})")
    if ensemble is None:
        return unusable("stored payload unreadable")
    by_family = ensemble.members_at(target) if _is_hourly(target) else ensemble.daily_max_members(target)  # type: ignore[arg-type]
    values = by_family.get(family.label, ())
    if len(values) < family.min_members:
        return unusable(f"{len(values)} of {family.members} members cover {_target_text(target)} "
                        f"(need {family.min_members})")
    return FamilyStatus(family.label, True, None, values_f=tuple(values), expected=family.members,
                        cycle_utc=state.run_utc, fetched_at=state.fetched_at, raw_payload_id=state.raw_payload_id)


def _payload(session: Session, raw_payload_id: int) -> Any | None:
    row = session.get(RawPayload, raw_payload_id)
    if row is None:
        return None
    try:
        return payload_json(row)
    except ValueError:
        return None


def stored_forecast(session: Session, state: FetchState, station: Station) -> om.NbmForecast | None:
    """The `NbmForecast` behind a stored NBM state, or `None` if the payload is gone or unreadable."""
    payload = _payload(session, state.raw_payload_id)
    try:
        return om.parse_forecast(payload, tz=station.tz, model=state.model or om.NBM_MODEL, run_utc=state.run_utc,
                                 fetched_at=state.fetched_at) if payload is not None else None
    except ValueError:
        return None


def stored_ensemble(session: Session, state: FetchState, station: Station,
                    family: om.EnsembleFamily) -> om.Ensemble | None:
    """The `Ensemble` behind a stored family state, or `None` if the payload is gone or unreadable."""
    payload = _payload(session, state.raw_payload_id)
    try:
        return om.parse_ensemble(payload, tz=station.tz, families=[family], cycle_utc={family.label: state.run_utc},
                                 fetched_at=state.fetched_at) if payload is not None else None
    except ValueError:
        return None


def usable_inputs(session: Session, station: str, target: Target, now: datetime) -> UsableInputs:
    """NBM + the usable ensemble families for `target` at `station`, from stored data as of `now` (SPEC §5.2).

    `target` is a local `date` for a daily high or an aware `datetime` (the H1 hour). Use `.usable` to decide whether
    a question may open or refresh, `.ens_families` / `.ensemble_members()` for the reference, `.reasons` for logs.
    """
    st = get_station(station)
    now = as_utc(now)
    nbm_state = load_state(session, NBM_SOURCE, st.station_id)
    forecast = stored_forecast(session, nbm_state, st) if nbm_state is not None else None
    nbm, nbm_reason = evaluate_nbm(nbm_state, forecast, target, now, tz=st.tz)
    statuses = []
    for family in om.FAMILIES:
        state = load_state(session, family_source(family), st.station_id)
        ensemble = stored_ensemble(session, state, st, family) if state is not None else None
        statuses.append(evaluate_family(family, state, ensemble, target, now))
    return UsableInputs(station=st.station_id, target=target, checked_at=now, nbm=nbm, families=tuple(statuses),
                        nbm_reason=nbm_reason)

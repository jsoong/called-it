"""Open-Meteo: the NBM anchor, model run metadata and the ECMWF / GEFS ensembles (SPEC §5.2, §7; DATA-1, DATA-2).

Verified in T01 (`docs/api-notes/openmeteo.md`, fixtures in `tests/fixtures/openmeteo/`). This module is pure:
request parameters, payload parsing into typed objects, the run-label rule (D-011) and call weights. Fetching,
caching per run/cycle and freshness live in `app/data/inputs.py`.

- `parse_forecast` → `NbmForecast` (hourly °F; `daily_max`, `argmax_hour`, `value_at`, coverage checks).
- `parse_meta` → `ModelMeta` (`static/meta.json`: run/cycle time and when it became available).
- `parse_ensemble` → `Ensemble` (member series per family; `daily_max_members`, `members_at` with linear
  interpolation). One call per family (D-013); multi-model payloads (columns suffixed `_<domain>`) parse too.

Times: Open-Meteo returns local wall-clock stamps without offset plus `utc_offset_seconds`; we convert every stamp
to a UTC instant once (`local − offset`) and compute station-local days with `zoneinfo`, so nothing downstream
handles naive times. Values that are missing, non-numeric or implausible become `None` (a member or hour with a gap
counts as missing; nothing is filled in).
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from typing import Any
from zoneinfo import ZoneInfo

from app.core.reference import FAMILY_ECMWF, FAMILY_GEFS, EnsembleMembers
from app.data.http import FetchResult
from app.stations import Station
from app.timeutil import as_utc, local_midnight_utc

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
META_URL = "https://api.open-meteo.com/data/{domain}/static/meta.json"
NBM_MODEL = "ncep_nbm_conus"  # forecast-API model name and its meta.json domain
NBM_FALLBACK_MODEL = "gfs_seamless"  # SPEC §5.2 fallback (never `best_match`); has no meta.json
FORECAST_DAYS = 3
META_SETTLE = timedelta(minutes=10)  # Open-Meteo: servers agree 10 min after `last_run_availability_time`
NBM_META_STALLED_AFTER = timedelta(hours=3)  # NBM runs hourly, readable ~1.3 h after init: older = meta stalled
MAX_INTERPOLATION_GAP = timedelta(hours=6)  # never interpolate members across a longer gap
PLAUSIBLE_F = (-80.0, 140.0)
UNIT_F = "°F"


@dataclass(frozen=True)
class EnsembleFamily:
    """One ensemble family on the Open-Meteo ensemble API (names verified in T01)."""

    label: str  # forecast_snapshots.ens_families part: ECMWF | GEFS
    api_model: str  # `models=` value
    domain: str  # meta.json domain, and the column suffix in multi-model payloads
    members: int  # expected member columns: control + perturbed

    @property
    def min_members(self) -> int:
        """Members a target needs for the family to be usable (SPEC §5.2, ≥ 90 %): 46 of 51, 28 of 31."""
        return -(-self.members * 9 // 10)


ECMWF = EnsembleFamily(FAMILY_ECMWF, "ecmwf_ifs025", "ecmwf_ifs025_ensemble", 51)
GEFS = EnsembleFamily(FAMILY_GEFS, "gfs025", "ncep_gefs025", 31)
FAMILIES: tuple[EnsembleFamily, ...] = (ECMWF, GEFS)


def family_by_label(label: str) -> EnsembleFamily:
    """`ECMWF` or `GEFS` → its `EnsembleFamily` (KeyError otherwise)."""
    for family in FAMILIES:
        if family.label == label:
            return family
    raise KeyError(label)


# ------------------------------------------------------------------------------------------------- requests
def meta_url(domain: str) -> str:
    """`static/meta.json` of a model domain (`ncep_nbm_conus`, `ecmwf_ifs025_ensemble`, `ncep_gefs025`)."""
    return META_URL.format(domain=domain)


def forecast_params(station: Station, model: str = NBM_MODEL) -> dict[str, Any]:
    """Query for the hourly °F forecast of `model` at `station`, in station local time, 3 days from local midnight."""
    return {"latitude": station.lat, "longitude": station.lon, "hourly": "temperature_2m", "models": model,
            "temperature_unit": "fahrenheit", "timezone": station.tz, "forecast_days": FORECAST_DAYS}


def ensemble_params(station: Station, family: EnsembleFamily) -> dict[str, Any]:
    """Query for one ensemble family's hourly °F members at `station` (one call per family, D-013)."""
    return {"latitude": station.lat, "longitude": station.lon, "hourly": "temperature_2m",
            "models": family.api_model, "temperature_unit": "fahrenheit", "timezone": station.tz,
            "forecast_days": FORECAST_DAYS}


def call_weight(result: FetchResult | None, kind: str, *, members: int = 1, days: int = FORECAST_DAYS) -> float:
    """Weighted cost of one call: `X-RateLimit-Cost` when the response has it, else Open-Meteo's formula
    (columns ÷ 10, at least 1, × days ÷ 14 past two weeks); `meta.json` carries no cost (0)."""
    if result is not None:
        header = result.header("X-RateLimit-Cost")
        try:
            if header is not None:
                return float(header)
        except ValueError:
            pass
    if kind == "meta":
        return 0.0
    columns = members if kind == "ensemble" else 1
    return round(max(1.0, columns / 10) * max(1.0, days / 14), 3)


# ------------------------------------------------------------------------------------------------- meta.json
@dataclass(frozen=True)
class ModelMeta:
    """A model's `static/meta.json`: the newest run (`init_utc`) and when the API began serving it."""

    domain: str
    init_utc: datetime
    available_utc: datetime
    update_interval: timedelta | None = None

    def settled(self, at: datetime) -> bool:
        """True once every Open-Meteo server serves this run: `at` ≥ availability + 10 min (eventual consistency)."""
        return as_utc(at) >= self.available_utc + META_SETTLE

    def age(self, at: datetime) -> timedelta:
        """Time since the run's initialisation (its cycle time)."""
        return as_utc(at) - self.init_utc


def utc_from_epoch(seconds: int | float) -> datetime:
    """Aware UTC datetime from Unix seconds."""
    return datetime.fromtimestamp(seconds, UTC)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_meta(payload: Any, domain: str) -> ModelMeta:
    """`ModelMeta` from a meta.json payload; `ValueError` when the run fields are missing, non-integer or inverted."""
    if not isinstance(payload, Mapping):
        raise ValueError(f"meta.json for {domain}: not an object")
    init, avail = payload.get("last_run_initialisation_time"), payload.get("last_run_availability_time")
    if not _is_int(init) or not _is_int(avail):
        raise ValueError(f"meta.json for {domain}: missing or non-integer run times")
    if avail < init:
        raise ValueError(f"meta.json for {domain}: availability before initialisation")
    interval = payload.get("update_interval_seconds")
    return ModelMeta(domain=domain, init_utc=utc_from_epoch(init), available_utc=utc_from_epoch(avail),
                     update_interval=timedelta(seconds=interval) if _is_int(interval) else None)


def nbm_meta_stalled(meta: ModelMeta, at: datetime) -> bool:
    """True when the NBM meta.json names a run ≥ 3 h old: hourly runs should have replaced it (frozen metadata)."""
    return meta.age(at) >= NBM_META_STALLED_AFTER


def nbm_run_utc(model: str, meta_before: ModelMeta | None, meta_after: ModelMeta | None,
                fetch_started_at: datetime) -> datetime | None:
    """The run to label an NBM fetch with (D-011), or `None` → shown as "latest (fetched HH:MMZ)".

    Labeled only for `ncep_nbm_conus` when meta.json was read before and after the fetch, both reads name the same
    run, the fetch started ≥ 10 min after that run became available, and the run isn't stale (meta.json stalled,
    SPEC §5.2). The `gfs_seamless` fallback has no meta.json, so it is never labeled.
    """
    if model != NBM_MODEL or meta_before is None or meta_after is None:
        return None
    if meta_before.init_utc != meta_after.init_utc:
        return None
    if not meta_before.settled(fetch_started_at) or nbm_meta_stalled(meta_before, fetch_started_at):
        return None
    return meta_before.init_utc


# ---------------------------------------------------------------------------------------------- hourly parsing
def _clean(value: Any) -> float | None:
    """A plausible °F number, else `None` (missing, non-numeric, non-finite or outside −80…140 °F)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    if not math.isfinite(number) or not PLAUSIBLE_F[0] <= number <= PLAUSIBLE_F[1]:
        return None
    return number


def _times_utc(payload: Mapping[str, Any], hourly: Mapping[str, Any]) -> tuple[datetime, ...]:
    offset = payload.get("utc_offset_seconds", 0)
    if not _is_int(offset):
        raise ValueError("payload: non-integer utc_offset_seconds")
    times = []
    for stamp in hourly.get("time") or []:
        moment = datetime.fromisoformat(str(stamp))
        if moment.tzinfo is not None:
            times.append(as_utc(moment))
        else:
            times.append((moment - timedelta(seconds=offset)).replace(tzinfo=UTC))
    if any(b <= a for a, b in zip(times, times[1:])):
        raise ValueError("payload: time stamps are not strictly increasing")
    return tuple(times)


def _hourly_block(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("hourly"), Mapping):
        raise ValueError("payload: no `hourly` block")
    return payload["hourly"]


def _check_unit(payload: Mapping[str, Any], column: str) -> None:
    unit = (payload.get("hourly_units") or {}).get(column)
    if unit != UNIT_F:
        raise ValueError(f"payload: {column} in {unit!r}, expected {UNIT_F!r}")


def local_day_hours_utc(day: date, tz: str) -> tuple[datetime, ...]:
    """UTC instants of every local hour of `day` in `tz` (24; 23 or 25 on DST change days)."""
    start, end = local_midnight_utc(day, tz), local_midnight_utc(day + timedelta(days=1), tz)
    hours, moment = [], start
    while moment < end:
        hours.append(moment)
        moment += timedelta(hours=1)
    return tuple(hours)


# ---------------------------------------------------------------------------------------------------- NBM
@dataclass(frozen=True)
class NbmForecast:
    """Hourly °F forecast of one model at one station (NBM, or the `gfs_seamless` fallback).

    `run_utc` is the run label (D-011; `None` → "latest (fetched HH:MMZ)" with `fetched_at`). Day queries are
    strict: a local day counts only when every one of its hours has a value (SPEC §5.2 "covers the target").
    """

    model: str
    tz: str
    times_utc: tuple[datetime, ...]
    values_f: tuple[float | None, ...]
    run_utc: datetime | None = None
    fetched_at: datetime | None = None

    def __post_init__(self) -> None:
        if len(self.times_utc) != len(self.values_f):
            raise ValueError("NbmForecast: times and values differ in length")

    @cached_property
    def _by_time(self) -> dict[datetime, float | None]:
        return dict(zip(self.times_utc, self.values_f))

    @property
    def hourly_local(self) -> tuple[tuple[datetime, float | None], ...]:
        """`(local aware time, °F or None)` pairs in station time."""
        zone = ZoneInfo(self.tz)
        return tuple((moment.astimezone(zone), value) for moment, value in zip(self.times_utc, self.values_f))

    def _day(self, day: date) -> list[tuple[datetime, float]] | None:
        values = []
        for moment in local_day_hours_utc(day, self.tz):
            value = self._by_time.get(moment)
            if value is None:
                return None
            values.append((moment, value))
        return values

    def covers(self, day: date) -> bool:
        """True when every local hour of `day` has a value."""
        return self._day(day) is not None

    def daily_max(self, day: date) -> float | None:
        """Max of the hourly values within local `day` (SPEC §5.2 daily anchor `x̂`); `None` unless fully covered."""
        values = self._day(day)
        return max(v for _, v in values) if values else None

    def argmax_hour(self, day: date) -> datetime | None:
        """Local time of the daily max; the earliest hour on ties (cold-front guard, SPEC §5.1). `None` if uncovered."""
        values = self._day(day)
        if not values:
            return None
        best = max(v for _, v in values)
        first = next(moment for moment, v in values if v == best)
        return first.astimezone(ZoneInfo(self.tz))

    def value_at(self, when: datetime) -> float | None:
        """The hourly value at instant `when` (H1 anchor); `None` when `when` is not on the grid or has no value."""
        return self._by_time.get(as_utc(when))


def parse_forecast(payload: Any, *, tz: str, model: str, run_utc: datetime | None = None,
                   fetched_at: datetime | None = None) -> NbmForecast:
    """`NbmForecast` from a `/v1/forecast` payload (`hourly=temperature_2m`, °F). `ValueError` if malformed."""
    hourly = _hourly_block(payload)
    _check_unit(payload, "temperature_2m")
    times = _times_utc(payload, hourly)
    raw = hourly.get("temperature_2m")
    if not isinstance(raw, list) or len(raw) != len(times) or not times:
        raise ValueError("forecast: temperature_2m missing or not aligned with time")
    return NbmForecast(model=model, tz=tz, times_utc=times, values_f=tuple(_clean(v) for v in raw),
                       run_utc=as_utc(run_utc) if run_utc else None,
                       fetched_at=as_utc(fetched_at) if fetched_at else None)


# ------------------------------------------------------------------------------------------------ ensembles
Series = tuple[float | None, ...]


@dataclass(frozen=True)
class Ensemble:
    """Ensemble member series per family (control first) on one hourly or 3-hourly UTC grid.

    `cycle_utc` maps each family to its cycle (from that family's meta.json) or `None` when unknown.
    """

    tz: str
    times_utc: tuple[datetime, ...]
    members: Mapping[str, tuple[Series, ...]]
    cycle_utc: Mapping[str, datetime | None] = field(default_factory=dict)
    fetched_at: datetime | None = None

    def __post_init__(self) -> None:
        for label, series in self.members.items():
            if any(len(s) != len(self.times_utc) for s in series):
                raise ValueError(f"Ensemble {label}: a member series is not aligned with the time grid")

    @cached_property
    def _index(self) -> dict[datetime, int]:
        return {moment: i for i, moment in enumerate(self.times_utc)}

    def member_count(self, label: str) -> int:
        """Member columns present for family `label` (0 when absent)."""
        return len(self.members.get(label, ()))

    def spans(self, day: date) -> bool:
        """True when the grid runs through all of local `day`: it starts at/before the day's first instant and its
        last step is within one grid spacing of the day's end (hourly: 23:00 local; 3-hourly: the last step)."""
        if len(self.times_utc) < 2:
            return False
        start, end = local_midnight_utc(day, self.tz), local_midnight_utc(day + timedelta(days=1), self.tz)
        spacing = self.times_utc[-1] - self.times_utc[-2]
        return self.times_utc[0] <= start and self.times_utc[-1] >= end - spacing

    def daily_max_members(self, day: date) -> dict[str, tuple[float, ...]]:
        """Per family, each member's max over the grid steps inside local `day` (SPEC §5.2, D-013).

        A member counts only if it has a value at every grid step of the day; a day the grid doesn't fully span
        gives no members (never a partial-day maximum).
        """
        start, end = local_midnight_utc(day, self.tz), local_midnight_utc(day + timedelta(days=1), self.tz)
        steps = [i for moment, i in self._index.items() if start <= moment < end] if self.spans(day) else []
        out: dict[str, tuple[float, ...]] = {}
        for label, series in self.members.items():
            maxima = []
            if steps:
                for values in series:
                    day_values = [values[i] for i in steps]
                    if all(v is not None for v in day_values):
                        maxima.append(max(v for v in day_values if v is not None))
            out[label] = tuple(maxima)
        return out

    def members_at(self, when: datetime) -> dict[str, tuple[float, ...]]:
        """Per family, each member's value at instant `when`, linearly interpolated between the bracketing grid steps
        (exact on a step). Members with a gap at those steps, or `when` off the grid or across a gap > 6 h, drop out."""
        moment = as_utc(when)
        out: dict[str, tuple[float, ...]] = {}
        exact = self._index.get(moment)
        right = bisect.bisect_left(self.times_utc, moment)
        for label, series in self.members.items():
            values: list[float] = []
            if exact is not None:
                values = [s[exact] for s in series if s[exact] is not None]
            elif 0 < right < len(self.times_utc):
                t0, t1 = self.times_utc[right - 1], self.times_utc[right]
                if t1 - t0 <= MAX_INTERPOLATION_GAP:
                    weight = (moment - t0) / (t1 - t0)
                    for s in series:
                        v0, v1 = s[right - 1], s[right]
                        if v0 is not None and v1 is not None:
                            values.append(v0 + (v1 - v0) * weight)
            out[label] = tuple(values)
        return out


def family_columns(hourly: Mapping[str, Any], family: EnsembleFamily, *, suffixed: bool) -> list[str]:
    """Member columns of `family` in an ensemble `hourly` block, control first then by member number.

    One model per request: `temperature_2m`, `temperature_2m_member01`…; several models per request: the same names
    with `_<domain>` appended (`temperature_2m_member07_ncep_gefs025`).
    """
    suffix = re.escape(f"_{family.domain}") if suffixed else ""
    pattern = re.compile(rf"^temperature_2m(?:_member(\d+))?{suffix}$")
    found = []
    for name in hourly:
        match = pattern.match(str(name))
        if match:
            found.append((int(match.group(1) or 0), str(name)))
    return [name for _, name in sorted(found)]


def parse_ensemble(payload: Any, *, tz: str, families: Sequence[EnsembleFamily],
                   cycle_utc: Mapping[str, datetime | None] | None = None,
                   fetched_at: datetime | None = None) -> Ensemble:
    """`Ensemble` from a `/v1/ensemble` payload for `families` (one family → unsuffixed columns; several → columns
    suffixed with each family's domain). A family whose columns are absent gets no members. `ValueError` if
    malformed (no hourly block, non-°F members, misaligned series)."""
    hourly = _hourly_block(payload)
    times = _times_utc(payload, hourly)
    suffixed = len(families) > 1
    members: dict[str, tuple[Series, ...]] = {}
    for family in families:
        series = []
        for column in family_columns(hourly, family, suffixed=suffixed):
            _check_unit(payload, column)
            raw = hourly[column]
            if not isinstance(raw, list) or len(raw) != len(times):
                raise ValueError(f"ensemble: {column} not aligned with time")
            series.append(tuple(_clean(v) for v in raw))
        members[family.label] = tuple(series)
    cycles = {f.label: (as_utc(c) if (c := (cycle_utc or {}).get(f.label)) else None) for f in families}
    return Ensemble(tz=tz, times_utc=times, members=members, cycle_utc=cycles,
                    fetched_at=as_utc(fetched_at) if fetched_at else None)


def ensemble_members(values: Mapping[str, Sequence[float]]) -> EnsembleMembers:
    """`core.reference.EnsembleMembers` from per-family values (`{"ECMWF": [...], "GEFS": [...]}`; absent = empty)."""
    return EnsembleMembers.of(ecmwf=values.get(FAMILY_ECMWF, ()), gefs=values.get(FAMILY_GEFS, ()))

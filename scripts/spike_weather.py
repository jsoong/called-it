"""T01 spike: verify the SPEC §7 weather APIs for KNYC and KMDW and record trimmed fixtures.

    python scripts/spike_weather.py                  # check every source, refresh fixtures, print PASS/FAIL
    python scripts/spike_weather.py --no-write       # check only, write nothing
    python scripts/spike_weather.py --only nws,awc   # subset of: openmeteo ensemble iem nws awc acis

Network: read-only GETs to the public endpoints of SPEC §7 (no keys). NWS requests send `NWS_USER_AGENT` from the
settings (never printed); everything else sends a plain spike user agent. Exit status 1 if any check fails.

The `validate_*`, `report_kind`, `tgroup_temp_c`, `member_columns` and `cross_check_nws_awc` helpers are pure, and
`tests/test_fixtures.py` runs them offline on the committed fixtures, so what passed live keeps passing on what we
recorded. They check shapes and facts only; the production adapters are T06's (`app/data/*`).
Findings, decisions and surprises: `docs/SPIKE_REPORT.md` and `docs/api-notes/*.md`.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app.data import iem  # noqa: E402
from app.stations import GAME_STATIONS, STATIONS, Station  # noqa: E402
from app.timeutil import iso_utc, next_local_midnight_utc  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"
USER_AGENT = "called-it-spike/1.0"
SOURCES = ("openmeteo", "ensemble", "iem", "nws", "awc", "acis")

# --------------------------------------------------------------------------------------------------- Open-Meteo
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
META_URL = "https://api.open-meteo.com/data/{domain}/static/meta.json"
NBM_MODEL = "ncep_nbm_conus"  # forecast-API model name; also its meta.json domain
NBM_FALLBACK_MODEL = "gfs_seamless"  # SPEC §5.2 fallback; has no meta.json of its own (404)
FORECAST_DAYS = 3
META_SETTLE = timedelta(minutes=10)  # Open-Meteo: wait 10 min after `last_run_availability_time` (eventual consistency)
META_FIELDS = ("last_run_initialisation_time", "last_run_availability_time", "last_run_modification_time",
               "temporal_resolution_seconds", "update_interval_seconds")


@dataclass(frozen=True)
class Family:
    """One ensemble family on the Open-Meteo ensemble API."""

    label: str  # value used in `forecast_snapshots.ens_families`
    api_model: str  # `models=` value
    domain: str  # meta.json domain, and the column suffix in multi-model responses
    members: int  # control (`temperature_2m`) + perturbed members (`temperature_2m_member01`…)


FAMILIES: tuple[Family, ...] = (
    Family("ECMWF", "ecmwf_ifs025", "ecmwf_ifs025_ensemble", 51),
    Family("GEFS", "gfs025", "ncep_gefs025", 31),
)

# ------------------------------------------------------------------------------------------------ NWS / AWC / ACIS
NWS_STATION_URL = "https://api.weather.gov/stations/{station}"
NWS_OBS_URL = "https://api.weather.gov/stations/{station}/observations"
NWS_OBS_KEEP = ("@id", "stationId", "timestamp", "rawMessage", "textDescription", "temperature", "dewpoint")
NWS_OBS_WINDOW = timedelta(hours=26)
AWC_METAR_URL = "https://aviationweather.gov/api/data/metar"
AWC_HOURS = 30
ACIS_URL = "https://data.rcc-acis.org/StnData"
ACIS_START = date(2026, 12, 1)
AFOS_LIST_URL = iem.IEM_BASE + "/api/1/nws/afos/list.json?pil={pil}&date={day}"
PRELIM_DAY = date(2026, 12, 16)  # a day whose afternoon preliminary CLI we record (both stations)
REPLAY_DAYS = (date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16))

TGROUP = re.compile(r"\bT([01])(\d{3})(?:[01]\d{3})?\b")  # SPEC §5.7
SLP_GROUP = re.compile(r"\bSLP(?:\d{3}|NO)\b")
CLI_PRODUCT = re.compile(r"^\d{12}-K[A-Z]{3}-CDUS\d{2}-CLI[A-Z]{3}$")
ACIS_VALUE = re.compile(r"^(-?\d+|M)$")


# ======================================================================================================= helpers
def utc_from_epoch(seconds: int | float) -> datetime:
    """A UTC datetime from Unix seconds (Open-Meteo meta.json, AWC `obsTime`)."""
    return datetime.fromtimestamp(seconds, UTC)


def is_number(value: Any) -> bool:
    """True for finite ints/floats (not bools)."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


# ------------------------------------------------------------------------------------------------- Open-Meteo
def validate_meta(payload: Mapping[str, Any]) -> list[str]:
    """Problems with an Open-Meteo `static/meta.json` (the run-time source for NBM and each ensemble family)."""
    problems = [f"meta.json: missing or non-integer {k}" for k in META_FIELDS if not isinstance(payload.get(k), int)]
    if problems:
        return problems
    if payload["last_run_availability_time"] < payload["last_run_initialisation_time"]:
        problems.append("meta.json: availability before initialisation")
    return problems


def meta_times(payload: Mapping[str, Any]) -> dict[str, datetime]:
    """`last_run_initialisation_time` etc. as UTC datetimes."""
    return {k: utc_from_epoch(payload[k]) for k in META_FIELDS[:3]}


def validate_hourly_forecast(payload: Mapping[str, Any], tz: str, *, min_hours: int = 48) -> list[str]:
    """Problems with an Open-Meteo forecast payload (`hourly=temperature_2m`, °F, local `timezone`)."""
    problems: list[str] = []
    hourly = payload.get("hourly")
    if not isinstance(hourly, Mapping):
        return ["forecast: no `hourly` block"]
    times, temps = hourly.get("time") or [], hourly.get("temperature_2m") or []
    if payload.get("timezone") != tz:
        problems.append(f"forecast: timezone {payload.get('timezone')!r} != {tz!r}")
    if (payload.get("hourly_units") or {}).get("temperature_2m") != "°F":
        problems.append("forecast: temperature_2m not in °F")
    if len(times) != len(temps) or len(times) < min_hours:
        problems.append(f"forecast: {len(times)} times vs {len(temps)} values (need ≥ {min_hours})")
    if any(not is_number(v) or not -60 <= v <= 130 for v in temps[:min_hours]):
        problems.append("forecast: missing or implausible value in the first hours")
    steps = {_step_hours(a, b) for a, b in zip(times, times[1:])}
    if steps != {1}:
        problems.append(f"forecast: steps {sorted(steps)} h, expected hourly")
    return problems


def _step_hours(a: str, b: str) -> float:
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 3600


def local_daily_max(times: Sequence[str], values: Sequence[float | None], day: date) -> tuple[float, str] | None:
    """Max of the values whose local time stamp falls on `day`, and the first hour it occurs (`HH:MM`)."""
    best: tuple[float, str] | None = None
    for t, v in zip(times, values):
        if v is None or not t.startswith(day.isoformat()):
            continue
        if best is None or v > best[0]:
            best = (v, t[11:16])
    return best


def member_columns(hourly: Mapping[str, Any], family: Family, *, combined: bool) -> list[str]:
    """The member columns of `family` present in an ensemble `hourly` block, control first.

    One model per request: `temperature_2m`, `temperature_2m_member01`…; several models per request: the same names
    with `_<domain>` appended (`temperature_2m_member07_ncep_gefs025`).
    """
    suffix = f"_{family.domain}" if combined else ""
    names = [f"temperature_2m{suffix}"] + [f"temperature_2m_member{i:02d}{suffix}" for i in range(1, family.members)]
    return [n for n in names if n in hourly]


def validate_ensemble(payload: Mapping[str, Any], families: Sequence[Family], *, combined: bool,
                      step_hours: int = 1, min_hours: int = 48) -> list[str]:
    """Problems with an Open-Meteo ensemble payload: every member column present, full length, no early gaps."""
    hourly = payload.get("hourly")
    if not isinstance(hourly, Mapping):
        return ["ensemble: no `hourly` block"]
    problems: list[str] = []
    times = hourly.get("time") or []
    expected: set[str] = set()
    for fam in families:
        cols = member_columns(hourly, fam, combined=combined)
        expected.update(cols)
        if len(cols) != fam.members:
            problems.append(f"ensemble {fam.label}: {len(cols)} member columns, expected {fam.members}")
        need = min_hours // step_hours
        for col in cols:
            series = hourly[col]
            if len(series) != len(times):
                problems.append(f"ensemble {col}: {len(series)} values for {len(times)} times")
            if any(not is_number(v) for v in series[:need]):
                problems.append(f"ensemble {col}: missing values in the first {min_hours} h")
    extra = sorted(k for k in hourly if k != "time" and k not in expected)
    if extra:
        problems.append(f"ensemble: unexpected columns {extra[:3]}…")
    steps = {_step_hours(a, b) for a, b in zip(times, times[1:])}
    if steps != {step_hours}:
        problems.append(f"ensemble: steps {sorted(steps)} h, expected {step_hours}")
    return problems


# ----------------------------------------------------------------------------------------------------- METAR
def tgroup_temp_c(raw: str | None) -> float | None:
    """Temperature (°C, tenths) from a METAR's remark T-group (`T00221039` → 2.2, `T1006` → −0.6), else `None`."""
    m = TGROUP.search(raw or "")
    if not m:
        return None
    value = int(m.group(2)) / 10
    return -value if m.group(1) == "1" else value


def report_kind(raw: str | None) -> str:
    """`METAR` (routine), `SPECI` or `""` (no raw text).

    AWC text starts with `METAR`/`SPECI`. NWS `rawMessage` starts with the station id instead, so there a report counts
    as routine when it carries the sea-level-pressure group (`SLP261` or `SLPNO`), which US routine METARs always
    include and specials don't (D-012; checked against AWC's `metarType` in `cross_check_nws_awc`).
    """
    text = (raw or "").strip()
    if not text:
        return ""
    head = text.split(None, 1)[0]
    if head in ("METAR", "SPECI"):
        return head
    return "METAR" if SLP_GROUP.search(text) else "SPECI"


def validate_nws_observations(payload: Mapping[str, Any], station_id: str) -> list[str]:
    """Problems with an NWS `/stations/<ID>/observations` payload; needs ≥ 1 routine report with a T-group."""
    features = payload.get("features")
    if not isinstance(features, list) or not features:
        return ["nws observations: no features"]
    problems: list[str] = []
    routine_with_t = 0
    for f in features:
        p = f.get("properties") or {}
        ts = p.get("timestamp")
        try:
            if datetime.fromisoformat(ts).tzinfo is None:
                problems.append(f"nws observations: naive timestamp {ts}")
        except (TypeError, ValueError):
            problems.append(f"nws observations: bad timestamp {ts!r}")
        if p.get("stationId") != station_id:
            problems.append(f"nws observations: stationId {p.get('stationId')!r}")
        if not isinstance(p.get("rawMessage"), str) or not isinstance(p.get("temperature"), Mapping):
            problems.append(f"nws observations: {ts}: rawMessage/temperature missing")
            continue
        if report_kind(p["rawMessage"]) == "METAR" and tgroup_temp_c(p["rawMessage"]) is not None:
            routine_with_t += 1
    if not routine_with_t:
        problems.append("nws observations: no routine report with a T-group")
    return problems


def validate_awc(entries: Any, stations: Iterable[str]) -> list[str]:
    """Problems with an AWC `/api/data/metar?format=json` list; needs a routine T-group report per station."""
    if not isinstance(entries, list) or not entries:
        return ["awc: empty or not a list"]
    problems: list[str] = []
    for e in entries:
        kind, sid, raw = e.get("metarType"), e.get("icaoId"), e.get("rawOb") or ""
        if kind not in ("METAR", "SPECI"):
            problems.append(f"awc: metarType {kind!r}")
        if not raw.startswith(f"{kind} {sid} "):
            problems.append(f"awc: rawOb does not start with '{kind} {sid}'")
        if not isinstance(e.get("obsTime"), int):
            problems.append(f"awc: obsTime {e.get('obsTime')!r} is not Unix seconds")
    for sid in stations:
        if not any(e.get("icaoId") == sid and e.get("metarType") == "METAR" and tgroup_temp_c(e.get("rawOb"))
                   is not None for e in entries):
            problems.append(f"awc: no routine T-group report for {sid}")
    return problems


def cross_check_nws_awc(nws_payload: Mapping[str, Any], awc_entries: Sequence[Mapping[str, Any]]) -> \
        tuple[int, list[str]]:
    """Match NWS reports (with raw text) to AWC by station + observation time; compare kind and T-group temperature.

    Returns (number of matched reports, problems). A mismatch means our NWS routine rule (`report_kind`) is wrong.
    """
    by_key = {(e.get("icaoId"), e.get("obsTime")): e for e in awc_entries}
    matched, problems = 0, []
    for f in nws_payload.get("features") or []:
        p = f.get("properties") or {}
        raw = p.get("rawMessage") or ""
        if not raw:
            continue
        key = (p.get("stationId"), int(datetime.fromisoformat(p["timestamp"]).timestamp()))
        awc = by_key.get(key)
        if awc is None:
            continue
        matched += 1
        if report_kind(raw) != awc.get("metarType"):
            problems.append(f"{key}: NWS kind {report_kind(raw)} vs AWC {awc.get('metarType')}")
        if tgroup_temp_c(raw) != tgroup_temp_c(awc.get("rawOb")):
            problems.append(f"{key}: T-group differs")
    return matched, problems


# ------------------------------------------------------------------------------------------------- ACIS / NWS st
def validate_acis(payload: Mapping[str, Any], station_id: str) -> list[str]:
    """Problems with an ACIS `StnData` (`elems=maxt`) payload: station ids, `[date, value]` rows, values or `M`."""
    if "error" in payload:
        return [f"acis: error {payload['error']!r}"]
    problems: list[str] = []
    sids = [str(s).split()[0] for s in (payload.get("meta") or {}).get("sids") or []]
    if station_id not in sids:
        problems.append(f"acis: {station_id} not among the station ids")
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows:
        return problems + ["acis: no data rows"]
    for row in rows:
        if not (isinstance(row, list) and len(row) == 2 and isinstance(row[1], str) and ACIS_VALUE.match(row[1])):
            problems.append(f"acis: odd row {row!r}")
            continue
        try:
            date.fromisoformat(row[0])
        except ValueError:
            problems.append(f"acis: bad date {row[0]!r}")
    return problems


def acis_maxt(payload: Mapping[str, Any]) -> dict[date, int | None]:
    """ACIS `maxt` rows as {date: °F or None for `M`}."""
    return {date.fromisoformat(d): (None if v == "M" else int(v)) for d, v in payload.get("data") or []}


def validate_station(payload: Mapping[str, Any], station: Station) -> list[str]:
    """Problems when an NWS `/stations/<ID>` payload disagrees with `app/stations.py`."""
    problems: list[str] = []
    props = payload.get("properties") or {}
    geom = payload.get("geometry") or {}
    coords = geom.get("coordinates") or []
    if geom.get("type") != "Point" or len(coords) != 2:
        return ["station: geometry is not a Point"]
    lon, lat = coords
    if abs(lat - station.lat) > 1e-5 or abs(lon - station.lon) > 1e-5:
        problems.append(f"station {station.station_id}: ({lat}, {lon}) != registry ({station.lat}, {station.lon})")
    if props.get("stationIdentifier") != station.station_id:
        problems.append(f"station: id {props.get('stationIdentifier')!r}")
    if props.get("timeZone") != station.tz:
        problems.append(f"station {station.station_id}: timeZone {props.get('timeZone')!r} != {station.tz!r}")
    if props.get("name") != station.name:
        problems.append(f"station {station.station_id}: name {props.get('name')!r} != {station.name!r}")
    elev = (props.get("elevation") or {}).get("value")
    if not is_number(elev) or abs(elev - station.elevation_m) > 0.01:
        problems.append(f"station {station.station_id}: elevation {elev!r} != {station.elevation_m}")
    return problems


# =================================================================================================== live checks
@dataclass
class Check:
    """One PASS/FAIL line of the spike report."""

    item: str
    station: str
    ok: bool
    detail: str


class Spike:
    """Runs the live checks with one HTTP client and writes fixtures (unless `write=False`)."""

    def __init__(self, write: bool, nws_user_agent: str) -> None:
        import httpx

        self.write = write
        self.nws_user_agent = nws_user_agent
        self.client = httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0), follow_redirects=True,
                                   headers={"User-Agent": USER_AGENT})
        self.now = datetime.now(UTC)
        self.checks: list[Check] = []
        self.nws_obs: dict[str, dict[str, Any]] = {}
        self.cli_rows: dict[str, list[iem.CliRow]] = {}

    # ------------------------------------------------------------------------------------------- plumbing
    def get(self, url: str, params: Mapping[str, Any] | None = None, headers: Mapping[str, str] | None = None) -> Any:
        response = self.client.get(url, params=params, headers=headers)
        response.raise_for_status()
        return response

    def record(self, item: str, station: str, problems: Sequence[str], detail: str) -> None:
        ok = not problems
        self.checks.append(Check(item, station, ok, detail if ok else "; ".join(problems[:4])))

    def guarded(self, item: str, station: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception as exc:  # a failed source is a FAIL line, not a crash
            self.checks.append(Check(item, station, False, f"{type(exc).__name__}: {exc}"[:300]))

    def provenance(self, response: Any, note: str, **extra: Any) -> dict[str, Any]:
        info = {"url": str(response.url), "fetched_utc": iso_utc(datetime.now(UTC)), "trimmed": note}
        cost = response.headers.get("X-RateLimit-Cost")
        if cost is not None:
            info["x_ratelimit_cost"] = float(cost)
        info.update(extra)
        return info

    def save_json(self, rel: str, payload: Any) -> None:
        if not self.write:
            return
        path = FIXTURES / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")

    def save_text(self, rel: str, text: str) -> None:
        if not self.write:
            return
        path = FIXTURES / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def meta(self, domain: str) -> tuple[dict[str, Any], Any]:
        response = self.get(META_URL.format(domain=domain))
        payload = {k: v for k, v in response.json().items() if k != "crs_wkt"}  # drop the long projection text
        return payload, response

    # ------------------------------------------------------------------------------------- (a) NBM + meta
    def nbm(self, st: Station) -> None:
        meta_before, meta_resp = self.meta(NBM_MODEL)
        params = {"latitude": st.lat, "longitude": st.lon, "hourly": "temperature_2m", "models": NBM_MODEL,
                  "temperature_unit": "fahrenheit", "timezone": st.tz, "forecast_days": FORECAST_DAYS}
        response = self.get(FORECAST_URL, params)
        meta_after, _ = self.meta(NBM_MODEL)
        payload = response.json()
        problems = validate_hourly_forecast(payload, st.tz) + validate_meta(meta_before)
        times = meta_times(meta_before)
        init, avail = times["last_run_initialisation_time"], times["last_run_availability_time"]
        stable = meta_before["last_run_initialisation_time"] == meta_after["last_run_initialisation_time"]
        settled = self.now >= avail + META_SETTLE
        today = datetime.now(ZoneInfo(st.tz)).date()
        hourly = payload.get("hourly") or {}
        daily = [local_daily_max(hourly.get("time") or [], hourly.get("temperature_2m") or [], today + timedelta(d))
                 for d in (0, 1)]
        detail = (f"{len(hourly.get('time') or [])} h; run {init:%d %H}Z, available +{_hm(avail - init)}, "
                  f"run age {_hm(self.now - init)}; meta stable across fetch: {stable}; past 10-min settle: {settled}; "
                  f"max today/tomorrow {daily[0]}/{daily[1]}; cost {response.headers.get('X-RateLimit-Cost')}")
        self.record("(a) NBM forecast + meta.json run time", st.station_id, problems, detail)
        payload["_fixture"] = self.provenance(response, "unchanged (hourly temperature_2m, 3 days)",
                                              meta_last_run_initialisation_time=meta_before[
                                                  "last_run_initialisation_time"])
        self.save_json(f"openmeteo/nbm_{st.station_id}.json", payload)
        if st.station_id == GAME_STATIONS[0]:
            meta_before["_fixture"] = self.provenance(meta_resp, "crs_wkt dropped")
            self.save_json(f"openmeteo/meta_{NBM_MODEL}.json", meta_before)

    def nbm_fallback(self, st: Station) -> None:
        params = {"latitude": st.lat, "longitude": st.lon, "hourly": "temperature_2m", "models": NBM_FALLBACK_MODEL,
                  "temperature_unit": "fahrenheit", "timezone": st.tz, "forecast_days": FORECAST_DAYS}
        response = self.get(FORECAST_URL, params)
        payload = response.json()
        meta_status = self.client.get(META_URL.format(domain=NBM_FALLBACK_MODEL)).status_code
        self.record("(a) NBM fallback gfs_seamless", st.station_id, validate_hourly_forecast(payload, st.tz),
                    f"{len(payload['hourly']['time'])} h; meta.json for {NBM_FALLBACK_MODEL}: HTTP {meta_status}")
        payload["_fixture"] = self.provenance(response, "unchanged (hourly temperature_2m, 3 days)")
        self.save_json(f"openmeteo/fallback_{NBM_FALLBACK_MODEL}_{st.station_id}.json", payload)

    # ---------------------------------------------------------------------------------------- (b) ensembles
    def ensemble_family(self, st: Station, fam: Family) -> None:
        params = {"latitude": st.lat, "longitude": st.lon, "hourly": "temperature_2m", "models": fam.api_model,
                  "temperature_unit": "fahrenheit", "timezone": st.tz, "forecast_days": FORECAST_DAYS}
        response = self.get(ENSEMBLE_URL, params)
        payload = response.json()
        problems = validate_ensemble(payload, [fam], combined=False)
        cols = member_columns(payload.get("hourly") or {}, fam, combined=False)
        self.record(f"(b) ensemble {fam.label} ({fam.api_model})", st.station_id, problems,
                    f"{len(cols)} members ({cols[0]} … {cols[-1]}), hourly, cost "
                    f"{response.headers.get('X-RateLimit-Cost')}")
        payload["_fixture"] = self.provenance(response, "unchanged (hourly temperature_2m, 3 days)")
        self.save_json(f"openmeteo/ensemble_{fam.api_model}_{st.station_id}.json", payload)

    def ensemble_combined(self, st: Station) -> None:
        base = {"latitude": st.lat, "longitude": st.lon, "hourly": "temperature_2m", "temperature_unit": "fahrenheit",
                "models": ",".join(f.api_model for f in FAMILIES), "forecast_days": FORECAST_DAYS}
        hourly_resp = self.get(ENSEMBLE_URL, {**base, "timezone": "GMT"})
        native_resp = self.get(ENSEMBLE_URL, {**base, "timezone": "GMT", "temporal_resolution": "native"})
        hourly, native = hourly_resp.json(), native_resp.json()
        problems = validate_ensemble(hourly, FAMILIES, combined=True)
        problems += validate_ensemble(native, FAMILIES, combined=True, step_hours=3)
        mismatch = native_vs_hourly_mismatches(hourly, native)
        if mismatch:
            problems.append(f"native and hourly differ at native steps ({mismatch} values): run changed mid-fetch?")
        self.record("(b) ensemble ECMWF+GEFS in one call (+ native steps)", st.station_id, problems,
                    f"82 members with _<domain> suffixes; native step 3 h; cost hourly "
                    f"{hourly_resp.headers.get('X-RateLimit-Cost')}, native {native_resp.headers.get('X-RateLimit-Cost')}")
        hourly["_fixture"] = self.provenance(hourly_resp, "unchanged (hourly, GMT, 3 days)")
        native["_fixture"] = self.provenance(native_resp, "unchanged (temporal_resolution=native, GMT, 3 days)")
        self.save_json(f"openmeteo/ensemble_combined_{st.station_id}.json", hourly)
        self.save_json(f"openmeteo/ensemble_combined_native_{st.station_id}.json", native)

    def ensemble_meta(self, fam: Family) -> None:
        payload, response = self.meta(fam.domain)
        times = meta_times(payload) if not validate_meta(payload) else {}
        detail = ""
        if times:
            init, avail = times["last_run_initialisation_time"], times["last_run_availability_time"]
            detail = (f"cycle {init:%d %H}Z, available +{_hm(avail - init)}, cycle age {_hm(self.now - init)}, "
                      f"step {payload['temporal_resolution_seconds'] // 3600} h, "
                      f"updates every {payload['update_interval_seconds'] // 3600} h")
        self.record(f"(b) {fam.label} cycle time ({fam.domain}/static/meta.json)", "-", validate_meta(payload), detail)
        payload["_fixture"] = self.provenance(response, "crs_wkt dropped")
        self.save_json(f"openmeteo/meta_{fam.domain}.json", payload)

    # ------------------------------------------------------------------------------------------- (c)/(d) IEM
    def iem_cli(self, st: Station) -> None:
        payload = self.get(iem.cli_json_url(st.station_id, REPLAY_DAYS[0].year)).json()
        rows = iem.parse_cli_payload(payload)
        self.cli_rows[st.station_id] = rows
        problems: list[str] = []
        highs = []
        for day in REPLAY_DAYS:
            row = iem.find_cli_row(rows, st.station_id, day)
            if row is None:
                problems.append(f"no CLI row for {day}")
                continue
            if not CLI_PRODUCT.match(row.product):
                problems.append(f"{day}: product {row.product!r} has an unexpected format")
            if iem.settled_high(row, st.tz) is None:
                problems.append(f"{day}: not final or no high")
            highs.append(f"{day:%d}: {row.high_f} ({row.product[:12]}Z)")
        self.record("(c) IEM CLI JSON Dec 14–16 (final products)", st.station_id, problems,
                    f"{len(rows)} rows in 2026; " + ", ".join(highs))

    def iem_prelim(self, st: Station) -> None:
        listing = self.get(AFOS_LIST_URL.format(pil=st.cli_pil, day=PRELIM_DAY.isoformat())).json()
        products = [r["product_id"] for r in listing.get("data") or []]
        cutoff = next_local_midnight_utc(PRELIM_DAY, st.tz)
        prelim = [p for p in products if iem.cli_product_time(p).date() == PRELIM_DAY
                  and iem.cli_product_time(p) < cutoff and iem.cli_product_time(p).hour >= 12]
        problems: list[str] = [] if prelim else [f"no afternoon preliminary {st.cli_pil} on {PRELIM_DAY}"]
        detail = ""
        if prelim:
            text = iem_trim_cli_text(self.get(iem.nwstext_url(prelim[0])).text)
            parsed = iem.parse_cli_text(text)
            if parsed.summary_date != PRELIM_DAY or "TODAY" not in text or "VALID TODAY AS OF" not in text:
                problems.append("preliminary text lacks 'VALID TODAY AS OF' / summary date")
            detail = (f"{len(products)} products on {PRELIM_DAY}: {', '.join(products)}; preliminary "
                      f"{prelim[0][:12]}Z (before final, < local midnight {cutoff:%H:%M}Z), MAXIMUM {parsed.maximum_f}")
            self.save_text(f"iem/cli_prelim_{prelim[0]}.txt", text)
        listing["_fixture"] = {"url": AFOS_LIST_URL.format(pil=st.cli_pil, day=PRELIM_DAY.isoformat()),
                               "fetched_utc": iso_utc(datetime.now(UTC)), "trimmed": "unchanged"}
        self.save_json(f"iem/afos_list_{st.cli_pil}_{PRELIM_DAY.isoformat()}.json", listing)
        self.record("(c) IEM CLI afternoon preliminary vs overnight final", st.station_id, problems, detail)

    def iem_nbs(self) -> None:
        problems: list[str] = []
        values = []
        for day in REPLAY_DAYS:
            run = datetime(day.year, day.month, day.day, 6, tzinfo=UTC)
            payload = self.get(iem.nbs_mos_url(list(GAME_STATIONS), run)).json()
            rows = iem.parse_nbs_payload(payload)
            if any(r.get("n_x") is not None for r in payload.get("data") or []):
                problems.append(f"{day}: n_x is not null any more (D-007)")
            for sid in GAME_STATIONS:
                row = iem.nbs_daytime_max(rows, sid, run, day)
                if row is None or row.txn_f is None:
                    problems.append(f"{sid} {day}: no txn at 00Z")
                else:
                    values.append(f"{sid} {day:%d} {row.txn_f:g}")
        self.record("(d) IEM NBS MOS 06Z runs Dec 14–16 (txn at 00Z)", "both", problems, "; ".join(values))

    # --------------------------------------------------------------------------------------------- (e)/(h) NWS
    def nws_station(self, st: Station) -> None:
        response = self.get(NWS_STATION_URL.format(station=st.station_id),
                            headers={"User-Agent": self.nws_user_agent, "Accept": "application/geo+json"})
        payload = response.json()
        payload.pop("@context", None)
        coords = (payload.get("geometry") or {}).get("coordinates")
        self.record("(h) station coordinates (api.weather.gov)", st.station_id, validate_station(payload, st),
                    f"lon/lat {coords}, {payload['properties'].get('timeZone')}")
        payload["_fixture"] = self.provenance(response, "@context dropped")
        self.save_json(f"nws/station_{st.station_id}.json", payload)

    def nws_observations(self, st: Station) -> None:
        start = (self.now - NWS_OBS_WINDOW).replace(microsecond=0)
        params = {"start": iso_utc(start), "end": iso_utc(self.now.replace(microsecond=0))}
        response = self.get(NWS_OBS_URL.format(station=st.station_id), params,
                            headers={"User-Agent": self.nws_user_agent, "Accept": "application/geo+json"})
        payload = response.json()
        features = [{"properties": {k: (f.get("properties") or {}).get(k) for k in NWS_OBS_KEEP}}
                    for f in payload.get("features") or []]
        trimmed = {"type": payload.get("type"), "features": features, "pagination": payload.get("pagination")}
        self.nws_obs[st.station_id] = trimmed
        kinds = [report_kind(f["properties"]["rawMessage"]) for f in features]
        null_temp_with_t = sum(1 for f in features if (f["properties"].get("temperature") or {}).get("value") is None
                               and tgroup_temp_c(f["properties"]["rawMessage"]) is not None)
        status = self.client.get(NWS_STATION_URL.format(station=st.station_id),
                                 headers={"User-Agent": ""}).status_code
        self.record("(e) NWS observations (routine METAR + T-group)", st.station_id,
                    validate_nws_observations(trimmed, st.station_id),
                    f"{len(features)} reports in {NWS_OBS_WINDOW.total_seconds() / 3600:g} h: {kinds.count('METAR')} "
                    f"routine, {kinds.count('SPECI')} special, {kinds.count('')} without raw text; "
                    f"{null_temp_with_t} with null temperature but a T-group; no User-Agent → HTTP {status}; "
                    f"Cache-Control {response.headers.get('Cache-Control')!r}")
        trimmed["_fixture"] = self.provenance(response, f"features[].properties kept: {list(NWS_OBS_KEEP)}; "
                                                        "@context and geometry dropped")
        self.save_json(f"nws/observations_{st.station_id}.json", trimmed)

    # ------------------------------------------------------------------------------------------------- (f) AWC
    def awc(self) -> None:
        response = self.get(AWC_METAR_URL, {"ids": ",".join(GAME_STATIONS), "format": "json", "hours": AWC_HOURS})
        entries = response.json()
        problems = validate_awc(entries, GAME_STATIONS)
        matched = 0
        for sid, obs in self.nws_obs.items():
            n, issues = cross_check_nws_awc(obs, entries)
            matched += n
            problems += issues
        kinds = [e.get("metarType") for e in entries]
        self.record("(f) AWC METAR JSON (+ NWS routine rule cross-check)", "both", problems,
                    f"{len(entries)} reports in {AWC_HOURS} h: {kinds.count('METAR')} METAR, {kinds.count('SPECI')} "
                    f"SPECI; {matched} NWS reports matched by station+obsTime, kinds and T-groups agree")
        self.save_json(f"awc/metar_{'_'.join(GAME_STATIONS)}.json",
                       {"_fixture": self.provenance(response, "unchanged; the API returns a bare list, kept "
                                                              "under `response`"), "response": entries})

    # ------------------------------------------------------------------------------------------------ (g) ACIS
    def acis(self, st: Station) -> None:
        params = {"sid": st.station_id, "sdate": ACIS_START.isoformat(), "edate": self.now.date().isoformat(),
                  "elems": "maxt", "meta": "name,sids,ll,uid", "output": "json"}
        response = self.get(ACIS_URL, params)
        payload = response.json()
        problems = validate_acis(payload, st.station_id)
        agree = []
        maxt = acis_maxt(payload) if not problems else {}
        for row in self.cli_rows.get(st.station_id, []):
            if row.valid in maxt and maxt[row.valid] is not None and row.high_f is not None:
                if maxt[row.valid] != row.high_f:
                    problems.append(f"{row.valid}: ACIS {maxt[row.valid]} != CLI {row.high_f}")
                agree.append(row.valid)
        missing = [d.isoformat() for d, v in maxt.items() if v is None]
        self.record("(g) ACIS StnData maxt Dec 2026", st.station_id, problems,
                    f"{len(maxt)} days, missing {missing}; agrees with IEM CLI on {len(agree)} days")
        payload["_fixture"] = self.provenance(response, "unchanged")
        self.save_json(f"acis/stndata_{st.station_id}_2026-12.json", payload)

    # ------------------------------------------------------------------------------------------------- run
    def run(self, only: Sequence[str]) -> list[Check]:
        game = [STATIONS[s] for s in GAME_STATIONS]
        if "openmeteo" in only:
            for st in game:
                self.guarded("(a) NBM forecast + meta.json run time", st.station_id, lambda st=st: self.nbm(st))
                self.guarded("(a) NBM fallback gfs_seamless", st.station_id, lambda st=st: self.nbm_fallback(st))
        if "ensemble" in only:
            for fam in FAMILIES:
                self.guarded(f"(b) {fam.label} cycle time", "-", lambda fam=fam: self.ensemble_meta(fam))
                for st in game:
                    self.guarded(f"(b) ensemble {fam.label}", st.station_id,
                                 lambda st=st, fam=fam: self.ensemble_family(st, fam))
            self.guarded("(b) ensemble combined", game[0].station_id, lambda: self.ensemble_combined(game[0]))
        if "iem" in only or "acis" in only:
            for st in game:
                self.guarded("(c) IEM CLI JSON", st.station_id, lambda st=st: self.iem_cli(st))
        if "iem" in only:
            for st in game:
                self.guarded("(c) IEM CLI preliminary", st.station_id, lambda st=st: self.iem_prelim(st))
            self.guarded("(d) IEM NBS MOS", "both", self.iem_nbs)
        if "nws" in only or "awc" in only:
            for st in STATIONS.values():
                if "nws" in only:
                    self.guarded("(h) station coordinates", st.station_id, lambda st=st: self.nws_station(st))
            for st in game:
                self.guarded("(e) NWS observations", st.station_id, lambda st=st: self.nws_observations(st))
        if "awc" in only:
            self.guarded("(f) AWC METAR JSON", "both", self.awc)
        if "acis" in only:
            for st in game:
                self.guarded("(g) ACIS StnData", st.station_id, lambda st=st: self.acis(st))
        return self.checks


def native_vs_hourly_mismatches(hourly: Mapping[str, Any], native: Mapping[str, Any]) -> int:
    """How many member values differ between an hourly and a native-step payload at the shared (native) times."""
    h, n = hourly.get("hourly") or {}, native.get("hourly") or {}
    index = {t: i for i, t in enumerate(h.get("time") or [])}
    bad = 0
    for col, series in n.items():
        if col == "time" or col not in h:
            continue
        for t, v in zip(n["time"], series):
            i = index.get(t)
            if i is not None and v is not None and h[col][i] is not None and abs(h[col][i] - v) > 1e-6:
                bad += 1
    return bad


def iem_trim_cli_text(text: str) -> str:
    """CLI bulletin from its header through the TEMPERATURE block (same trim as the T03 fixtures)."""
    end = text.find("PRECIPITATION (IN)")
    excerpt = text if end < 0 else text[:end]
    return "\n".join(line.rstrip() for line in excerpt.splitlines()).rstrip() + "\n"


def _hm(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes // 60}:{minutes % 60:02d}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--no-write", action="store_true", help="check only; do not refresh fixtures")
    parser.add_argument("--only", default=",".join(SOURCES), help=f"comma list of {', '.join(SOURCES)}")
    args = parser.parse_args(argv)
    only = [s.strip() for s in args.only.split(",") if s.strip()]
    unknown = sorted(set(only) - set(SOURCES))
    if unknown:
        parser.error(f"unknown source(s): {unknown}")

    from app.config import get_settings

    spike = Spike(write=not args.no_write, nws_user_agent=get_settings().nws_user_agent)
    checks = spike.run(only)
    print(f"Weather API spike at {iso_utc(spike.now)} ({'fixtures refreshed' if spike.write else 'no writes'})")
    for c in checks:
        print(f"{'PASS' if c.ok else 'FAIL'}  {c.item} [{c.station}]\n      {c.detail}")
    failed = sum(not c.ok for c in checks)
    print(f"{len(checks) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

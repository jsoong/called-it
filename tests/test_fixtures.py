"""T01: every recorded weather fixture parses and has the fields later tasks use (offline).

The checks reuse the pure validators of `scripts/spike_weather.py`, so what passed against the live APIs on
2026-12-17 keeps passing on the committed fixtures. Facts and decisions: `docs/SPIKE_REPORT.md`, `docs/api-notes/`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.data import iem
from app.stations import GAME_STATIONS, STATIONS, get_station
from app.timeutil import next_local_midnight_utc

REPO = Path(__file__).resolve().parent.parent
FIX = REPO / "tests" / "fixtures"
_spec = importlib.util.spec_from_file_location("spike_weather", REPO / "scripts" / "spike_weather.py")
assert _spec and _spec.loader
sw = importlib.util.module_from_spec(_spec)
sys.modules["spike_weather"] = sw
_spec.loader.exec_module(sw)

ECMWF, GEFS = sw.FAMILIES
T01_DIRS = ("openmeteo", "nws", "awc", "acis")


def load(rel: str) -> Any:
    return json.loads((FIX / rel).read_text(encoding="utf-8"))


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# ----------------------------------------------------------------------------------------------------- hygiene
def test_every_t01_fixture_is_small_json_with_provenance() -> None:
    paths = [p for d in T01_DIRS for p in sorted((FIX / d).glob("*.json"))]
    paths += sorted((FIX / "iem").glob("afos_list_*.json"))
    assert len(paths) == 24  # 13 Open-Meteo, 6 NWS, 1 AWC, 2 ACIS, 2 IEM AFOS lists
    for path in paths:
        assert path.stat().st_size < 300_000, path.name
        payload = json.loads(path.read_text(encoding="utf-8"))
        info = payload["_fixture"]
        assert info["url"].startswith("https://"), path.name
        assert "key=" not in info["url"].lower(), path.name
        assert info["fetched_utc"].startswith("2026-12-17T"), path.name


def test_expected_fixture_files_exist() -> None:
    names = {p.relative_to(FIX).as_posix() for d in (*T01_DIRS, "iem") for p in (FIX / d).iterdir()}
    for sid in GAME_STATIONS:
        assert {f"openmeteo/nbm_{sid}.json", f"openmeteo/fallback_gfs_seamless_{sid}.json",
                f"openmeteo/ensemble_ecmwf_ifs025_{sid}.json", f"openmeteo/ensemble_gfs025_{sid}.json",
                f"nws/observations_{sid}.json", f"acis/stndata_{sid}_2026-12.json"} <= names
    for sid in STATIONS:
        assert f"nws/station_{sid}.json" in names
    assert {"openmeteo/meta_ncep_nbm_conus.json", "openmeteo/meta_ecmwf_ifs025_ensemble.json",
            "openmeteo/meta_ncep_gefs025.json", "openmeteo/ensemble_combined_KNYC.json",
            "openmeteo/ensemble_combined_native_KNYC.json", "awc/metar_KNYC_KMDW.json",
            "iem/cli_prelim_202612162156-KOKX-CDUS41-CLINYC.txt",
            "iem/cli_prelim_202612162234-KLOT-CDUS43-CLIMDW.txt",
            "iem/afos_list_CLINYC_2026-12-16.json", "iem/afos_list_CLIMDW_2026-12-16.json"} <= names


# ------------------------------------------------------------------------------------------- (a) NBM + meta
@pytest.mark.parametrize("sid", GAME_STATIONS)
def test_nbm_forecast_fixture(sid: str) -> None:
    payload = load(f"openmeteo/nbm_{sid}.json")
    st = STATIONS[sid]
    assert sw.validate_hourly_forecast(payload, st.tz) == []
    hourly = payload["hourly"]
    assert len(hourly["time"]) == 72 and hourly["time"][0] == "2026-12-17T00:00"  # local midnight, 3 days
    assert payload["utc_offset_seconds"] == {"KNYC": -5, "KMDW": -6}[sid] * 3600
    for day in (date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 19)):
        top = sw.local_daily_max(hourly["time"], hourly["temperature_2m"], day)
        assert top is not None and 0 < top[0] < 80
    # the forecast itself carries no run time; the fixture notes which meta.json run was current
    assert payload["_fixture"]["meta_last_run_initialisation_time"] == int(utc(2026, 12, 17, 12).timestamp())
    assert payload["_fixture"]["x_ratelimit_cost"] == 1.0


@pytest.mark.parametrize("sid", GAME_STATIONS)
def test_nbm_fallback_fixture(sid: str) -> None:
    assert sw.validate_hourly_forecast(load(f"openmeteo/fallback_gfs_seamless_{sid}.json"), STATIONS[sid].tz) == []


@pytest.mark.parametrize(
    ("domain", "init", "step_s", "every_s", "lag_min"),
    [
        ("ncep_nbm_conus", utc(2026, 12, 17, 12), 3600, 3600, 79),
        ("ecmwf_ifs025_ensemble", utc(2026, 12, 17, 0), 10800, 21600, 650),
        ("ncep_gefs025", utc(2026, 12, 17, 6), 10800, 21600, 347),
    ],
)
def test_meta_json_fixtures(domain: str, init: datetime, step_s: int, every_s: int, lag_min: int) -> None:
    payload = load(f"openmeteo/meta_{domain}.json")
    assert sw.validate_meta(payload) == []
    times = sw.meta_times(payload)
    assert times["last_run_initialisation_time"] == init
    lag = times["last_run_availability_time"] - init
    assert timedelta(minutes=lag_min) <= lag < timedelta(minutes=lag_min + 1)
    assert payload["temporal_resolution_seconds"] == step_s
    assert payload["update_interval_seconds"] == every_s
    assert "crs_wkt" not in payload


def test_validate_meta_rejects_bad_payloads() -> None:
    good = load("openmeteo/meta_ncep_nbm_conus.json")
    assert sw.validate_meta({**good, "last_run_initialisation_time": None})
    assert sw.validate_meta({**good, "last_run_availability_time": good["last_run_initialisation_time"] - 1})
    assert sw.validate_meta({}) != []


# ------------------------------------------------------------------------------------------------ (b) ensembles
@pytest.mark.parametrize("sid", GAME_STATIONS)
@pytest.mark.parametrize(("fam", "cost"), [(ECMWF, 5.1), (GEFS, 3.1)])
def test_single_family_ensemble_fixtures(sid: str, fam: sw.Family, cost: float) -> None:
    payload = load(f"openmeteo/ensemble_{fam.api_model}_{sid}.json")
    assert sw.validate_ensemble(payload, [fam], combined=False) == []
    cols = sw.member_columns(payload["hourly"], fam, combined=False)
    assert len(cols) == fam.members
    assert cols[0] == "temperature_2m" and cols[1] == "temperature_2m_member01"
    assert cols[-1] == f"temperature_2m_member{fam.members - 1:02d}"
    assert payload["timezone"] == STATIONS[sid].tz
    assert payload["_fixture"]["x_ratelimit_cost"] == cost  # weighted calls: members / 10 for ≤ 14 days


def test_combined_ensemble_fixture_uses_domain_suffixes() -> None:
    payload = load("openmeteo/ensemble_combined_KNYC.json")
    assert sw.validate_ensemble(payload, sw.FAMILIES, combined=True) == []
    hourly = payload["hourly"]
    assert "temperature_2m_ecmwf_ifs025_ensemble" in hourly
    assert "temperature_2m_member30_ncep_gefs025" in hourly
    assert "temperature_2m" not in hourly  # no unsuffixed columns when two models are requested
    assert len(hourly) - 1 == 82
    assert payload["_fixture"]["x_ratelimit_cost"] == pytest.approx(8.2)
    # one-family parsing would find nothing here: callers must know which form they asked for
    assert sw.member_columns(hourly, GEFS, combined=False) == []


def test_native_steps_are_3_hourly_and_match_the_hourly_series() -> None:
    hourly = load("openmeteo/ensemble_combined_KNYC.json")
    native = load("openmeteo/ensemble_combined_native_KNYC.json")
    assert sw.validate_ensemble(native, sw.FAMILIES, combined=True, step_hours=3) == []
    assert native["hourly"]["time"][:3] == ["2026-12-17T00:00", "2026-12-17T03:00", "2026-12-17T06:00"]
    assert sw.native_vs_hourly_mismatches(hourly, native) == 0  # same run; hourly = native steps + interpolation


def _member_daily_max_local(payload: dict, col: str, day: date, tz: str) -> float:
    """Daily max of one member column of a GMT payload over the local calendar day."""
    zone = ZoneInfo(tz)
    h = payload["hourly"]
    return max(v for t, v in zip(h["time"], h[col])
               if datetime.fromisoformat(t).replace(tzinfo=UTC).astimezone(zone).date() == day)


def test_hourly_member_max_is_never_below_native_max() -> None:
    """D-013: Open-Meteo's hourly interpolation can peak between native steps, never below them."""
    hourly = load("openmeteo/ensemble_combined_KNYC.json")
    native = load("openmeteo/ensemble_combined_native_KNYC.json")
    day = date(2026, 12, 18)
    diffs = []
    for col in (c for c in native["hourly"] if c != "time"):
        h = _member_daily_max_local(hourly, col, day, "America/New_York")
        n = _member_daily_max_local(native, col, day, "America/New_York")
        assert h >= n - 1e-9, col
        diffs.append(h - n)
    assert len(diffs) == 82
    assert max(diffs) > 0  # the choice matters (by a few tenths of a °F on this run)
    assert max(diffs) < 2.0


def test_validate_ensemble_flags_missing_members() -> None:
    payload = load("openmeteo/ensemble_gfs025_KNYC.json")
    broken = {**payload, "hourly": {k: v for k, v in payload["hourly"].items() if k != "temperature_2m_member07"}}
    assert any("30 member columns" in p for p in sw.validate_ensemble(broken, [GEFS], combined=False))
    gappy = {**payload, "hourly": {**payload["hourly"], "temperature_2m": [None] * 72}}
    assert sw.validate_ensemble(gappy, [GEFS], combined=False)


# ------------------------------------------------------------------------------------------- (c) IEM preliminary
@pytest.mark.parametrize(
    ("product", "pil", "tz", "maximum"),
    [
        ("202612162156-KOKX-CDUS41-CLINYC", "CLINYC", "America/New_York", 57),
        ("202612162234-KLOT-CDUS43-CLIMDW", "CLIMDW", "America/Chicago", 32),
    ],
)
def test_afternoon_preliminary_cli_is_not_final(product: str, pil: str, tz: str, maximum: int) -> None:
    text = (FIX / "iem" / f"cli_prelim_{product}.txt").read_text(encoding="utf-8")
    parsed = iem.parse_cli_text(text)
    assert parsed.summary_date == date(2026, 12, 16)
    assert parsed.maximum_f == maximum  # same value the overnight final later confirmed
    assert "VALID TODAY AS OF 0400 PM LOCAL TIME" in text and " TODAY\n" in text
    issued = iem.cli_product_time(product)
    assert issued < next_local_midnight_utc(date(2026, 12, 16), tz)
    row = iem.CliRow(station="K" + pil[3:], valid=date(2026, 12, 16), high_f=maximum, high_time=None,
                     product=product, product_ts_utc=issued)
    assert not iem.is_final_cli(row, tz) and iem.settled_high(row, tz) is None
    listing = load(f"iem/afos_list_{pil}_2026-12-16.json")
    ids = [r["product_id"] for r in listing["data"]]
    assert product in ids and len(ids) == 2  # the overnight final for Dec 15 + this afternoon preliminary
    assert all(r["text_link"].endswith(r["product_id"]) for r in listing["data"])


# --------------------------------------------------------------------------------------- (h) station registry
@pytest.mark.parametrize("sid", sorted(STATIONS))
def test_station_registry_matches_nws(sid: str) -> None:
    assert sw.validate_station(load(f"nws/station_{sid}.json"), STATIONS[sid]) == []


def test_station_lookup() -> None:
    assert get_station(" knyc ").cli_pil == "CLINYC"
    assert get_station("KMDW").tz == "America/Chicago"
    assert GAME_STATIONS == ("KNYC", "KMDW")
    with pytest.raises(KeyError):
        get_station("KXYZ")


# ------------------------------------------------------------------------------------- (e) NWS observations
@pytest.mark.parametrize("sid", GAME_STATIONS)
def test_nws_observation_fixture(sid: str) -> None:
    payload = load(f"nws/observations_{sid}.json")
    assert sw.validate_nws_observations(payload, sid) == []
    raws = [f["properties"]["rawMessage"] for f in payload["features"]]
    with_text = [r for r in raws if r]
    # NWS raw text starts with the station id, never with METAR/SPECI (D-012)
    assert with_text and all(r.startswith(f"{sid} ") for r in with_text)
    assert "" in raws  # some reports come without raw text
    props = payload["features"][0]["properties"]
    assert set(sw.NWS_OBS_KEEP) <= set(props)
    assert props["temperature"]["unitCode"] == "wmoUnit:degC"


def test_nws_fixture_has_routine_special_and_blank_reports() -> None:
    feats = [f["properties"] for f in load("nws/observations_KNYC.json")["features"]]
    kinds = {sw.report_kind(p["rawMessage"]) for p in feats}
    assert kinds == {"METAR", "SPECI", ""}
    routine_minutes = {p["timestamp"][14:16] for p in feats if sw.report_kind(p["rawMessage"]) == "METAR"}
    assert routine_minutes == {"51"}  # KNYC's routine reports are at :51
    mdw = [f["properties"] for f in load("nws/observations_KMDW.json")["features"]]
    assert sum(1 for p in mdw if not p["rawMessage"]) > 50  # 5-minute ASOS rows without METAR text


@pytest.mark.parametrize(
    ("raw", "kind", "temp_c"),
    [
        ("METAR KNYC 171351Z AUTO 24005KT 10SM CLR 02/M04 A3032 RMK AO2 SLP261 T00221039", "METAR", 2.2),
        ("SPECI KMDW 171417Z 22003KT 3/4SM -SN BR FEW005 OVC019 M01/M01 A2993 RMK AO2 P0000 T10061011", "SPECI", -0.6),
        ("KNYC 170951Z AUTO 28006KT 10SM CLR 03/M06 A3024 RMK AO2 SLP231 T00281056", "METAR", 2.8),
        ("KNYC 161621Z AUTO 10SM -RA BKN016 OVC022 03/01 A2966 RMK AO2 P0002 T00330011", "SPECI", 3.3),
        ("KNYC 171051Z AUTO 10SM CLR 03/M06 A3028 RMK AO2 SLPNO T0056", "METAR", 5.6),
        ("KNYC 171051Z AUTO 10SM CLR 03/M06 A3028 RMK AO2 SLP244", "METAR", None),
        ("", "", None),
        (None, "", None),
    ],
)
def test_report_kind_and_tgroup(raw: str | None, kind: str, temp_c: float | None) -> None:
    assert sw.report_kind(raw) == kind
    assert sw.tgroup_temp_c(raw) == temp_c


# ------------------------------------------------------------------------------------------------------ (f) AWC
def test_awc_fixture() -> None:
    entries = load("awc/metar_KNYC_KMDW.json")["response"]
    assert sw.validate_awc(entries, GAME_STATIONS) == []
    keys = {"icaoId", "obsTime", "reportTime", "receiptTime", "metarType", "rawOb", "temp"}
    assert all(keys <= set(e) for e in entries)
    knyc_1351 = next(e for e in entries if e["rawOb"].startswith("METAR KNYC 171351Z"))
    # obsTime is the real observation time; reportTime is rounded to the hour (don't use it)
    assert datetime.fromtimestamp(knyc_1351["obsTime"], UTC) == utc(2026, 12, 17, 13, 51)
    assert knyc_1351["reportTime"].startswith("2026-12-17T14:00")
    assert knyc_1351["temp"] == sw.tgroup_temp_c(knyc_1351["rawOb"]) == 2.2
    assert any(" COR " in e["rawOb"] and e["metarType"] == "METAR" for e in entries)  # corrections stay METAR


def test_nws_routine_rule_agrees_with_awc_metar_type() -> None:
    entries = load("awc/metar_KNYC_KMDW.json")["response"]
    total = 0
    for sid in GAME_STATIONS:
        matched, problems = sw.cross_check_nws_awc(load(f"nws/observations_{sid}.json"), entries)
        assert problems == []
        total += matched
    assert total >= 30


def test_awc_has_routine_reports_nws_lost_the_text_of() -> None:
    """D-014: NWS blanked raw text the AWC feed still has (e.g. KNYC 13:51Z), so H1 reads both."""
    entries = load("awc/metar_KNYC_KMDW.json")["response"]
    awc_routine = {(e["icaoId"], e["obsTime"]) for e in entries if e["metarType"] == "METAR"}
    blank = []
    for sid in GAME_STATIONS:
        for f in load(f"nws/observations_{sid}.json")["features"]:
            p = f["properties"]
            key = (sid, int(datetime.fromisoformat(p["timestamp"]).timestamp()))
            if not p["rawMessage"] and key in awc_routine:
                blank.append(key)
    assert (("KNYC", int(utc(2026, 12, 17, 13, 51).timestamp()))) in blank
    assert len(blank) >= 5


# ----------------------------------------------------------------------------------------------------- (g) ACIS
@pytest.mark.parametrize("sid", GAME_STATIONS)
def test_acis_fixture_matches_iem_cli(sid: str) -> None:
    payload = load(f"acis/stndata_{sid}_2026-12.json")
    assert sw.validate_acis(payload, sid) == []
    maxt = sw.acis_maxt(payload)
    assert maxt[date(2026, 12, 17)] is None  # today: "M" until the day is over
    cli = iem.parse_cli_payload(load(f"iem/cli_{sid}_2026.json"))
    assert len(cli) == 7
    for row in cli:
        assert maxt[row.valid] == row.high_f, row.valid


def test_validate_acis_flags_bad_rows() -> None:
    good = load("acis/stndata_KNYC_2026-12.json")
    assert sw.validate_acis({**good, "data": [["2026-12-01", "49A"]]}, "KNYC")
    assert sw.validate_acis({"error": "Unknown sId"}, "KNYC")
    assert sw.validate_acis(good, "KMDW")  # wrong station

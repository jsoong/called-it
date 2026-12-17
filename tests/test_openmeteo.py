"""T06 Open-Meteo parsing (`app/data/openmeteo.py`) on the T01 fixtures and hand-built payloads (offline)."""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta

import pytest

from app.channels.formatting import nbm_run_label
from app.data import openmeteo as om
from app.data.http import FetchResult
from app.stations import get_station
from tests.weather_fakes import SPIKE_TIME, load_fixture

NY, CHI = "America/New_York", "America/Chicago"
DEC17, DEC18, DEC19 = date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 19)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def nbm(station: str = "KNYC", tz: str = NY) -> om.NbmForecast:
    return om.parse_forecast(load_fixture(f"openmeteo/nbm_{station}.json"), tz=tz, model=om.NBM_MODEL)


def hourly_payload(values: list, *, start: str = "2026-12-18T00:00", offset: int = -18000, unit: str = "°F",
                   step_h: int = 1) -> dict:
    first = datetime.fromisoformat(start)
    times = [(first + timedelta(hours=i * step_h)).strftime("%Y-%m-%dT%H:%M") for i in range(len(values))]
    return {"utc_offset_seconds": offset, "timezone": NY, "hourly_units": {"time": "iso8601", "temperature_2m": unit},
            "hourly": {"time": times, "temperature_2m": values}}


# ------------------------------------------------------------------------------------------------- forecast
@pytest.mark.parametrize(("station", "tz", "day", "high", "hour"), [
    ("KNYC", NY, DEC17, 43.1, 15), ("KNYC", NY, DEC18, 45.6, 15),
    ("KMDW", CHI, DEC17, 37.5, 14), ("KMDW", CHI, DEC18, 34.3, 14),
])
def test_nbm_daily_max_and_argmax_from_fixtures(station: str, tz: str, day: date, high: float, hour: int) -> None:
    forecast = nbm(station, tz)
    assert forecast.daily_max(day) == high  # values from docs/api-notes/openmeteo.md
    argmax = forecast.argmax_hour(day)
    assert argmax.hour == hour and argmax.date() == day and str(argmax.tzinfo) == tz
    local = [v for t, v in forecast.hourly_local if t.date() == day]
    assert len(local) == 24 and max(local) == high


def test_nbm_times_are_utc_instants_from_local_stamps() -> None:
    forecast = nbm()
    assert forecast.times_utc[0] == utc(2026, 12, 17, 5)  # local midnight NYC = 05:00Z
    assert len(forecast.times_utc) == 72 and forecast.model == om.NBM_MODEL
    first_local, _ = forecast.hourly_local[0]
    assert first_local.hour == 0 and first_local.utcoffset() == timedelta(hours=-5)
    chicago = nbm("KMDW", CHI)
    assert chicago.times_utc[0] == utc(2026, 12, 17, 6)


def test_value_at_is_the_exact_hour() -> None:
    forecast = nbm()
    payload = load_fixture("openmeteo/nbm_KNYC.json")
    index = payload["hourly"]["time"].index("2026-12-18T15:00")
    assert forecast.value_at(utc(2026, 12, 18, 20)) == payload["hourly"]["temperature_2m"][index]
    assert forecast.value_at(utc(2026, 12, 18, 20, 30)) is None  # off the hourly grid
    assert forecast.value_at(utc(2026, 12, 21, 20)) is None  # past the 3 days
    with pytest.raises(ValueError):
        forecast.value_at(datetime(2026, 12, 18, 20))  # naive


def test_days_must_be_fully_covered() -> None:
    forecast = nbm()
    assert forecast.covers(DEC19) and not forecast.covers(date(2026, 12, 20)) and not forecast.covers(date(2026, 12, 16))
    payload = load_fixture("openmeteo/nbm_KNYC.json")
    payload["hourly"]["temperature_2m"][24 + 3] = None  # one hour missing on Dec 18
    gappy = om.parse_forecast(payload, tz=NY, model=om.NBM_MODEL)
    assert gappy.daily_max(DEC18) is None and gappy.argmax_hour(DEC18) is None and not gappy.covers(DEC18)
    assert gappy.daily_max(DEC17) == 43.1  # other days unaffected
    payload["hourly"]["temperature_2m"][24 + 3] = 999.0  # implausible → treated as missing
    assert om.parse_forecast(payload, tz=NY, model=om.NBM_MODEL).daily_max(DEC18) is None


def test_argmax_ties_pick_the_earliest_hour() -> None:
    values = [30.0] * 24
    values[11] = values[14] = 41.2
    forecast = om.parse_forecast(hourly_payload(values), tz=NY, model=om.NBM_MODEL)
    assert forecast.daily_max(DEC18) == 41.2 and forecast.argmax_hour(DEC18).hour == 11


@pytest.mark.parametrize("mutate", [
    lambda p: p.pop("hourly"),
    lambda p: p["hourly_units"].update(temperature_2m="°C"),
    lambda p: p["hourly"]["temperature_2m"].pop(),
    lambda p: p["hourly"].update(time=list(reversed(p["hourly"]["time"]))),
    lambda p: p.update(utc_offset_seconds="x"),
])
def test_parse_forecast_rejects_malformed(mutate) -> None:
    payload = load_fixture("openmeteo/nbm_KNYC.json")
    mutate(payload)
    with pytest.raises(ValueError):
        om.parse_forecast(payload, tz=NY, model=om.NBM_MODEL)


def test_fallback_model_parses_the_same_way() -> None:
    gfs = om.parse_forecast(load_fixture("openmeteo/fallback_gfs_seamless_KNYC.json"), tz=NY,
                            model=om.NBM_FALLBACK_MODEL)
    assert gfs.covers(DEC18) and gfs.model == "gfs_seamless" and gfs.run_utc is None


def test_request_params() -> None:
    knyc = get_station("KNYC")
    assert om.forecast_params(knyc) == {"latitude": 40.78333, "longitude": -73.96667, "hourly": "temperature_2m",
                                        "models": "ncep_nbm_conus", "temperature_unit": "fahrenheit",
                                        "timezone": NY, "forecast_days": 3}
    assert om.forecast_params(knyc, om.NBM_FALLBACK_MODEL)["models"] == "gfs_seamless"
    assert om.ensemble_params(knyc, om.GEFS)["models"] == "gfs025"
    assert om.meta_url("ncep_gefs025") == "https://api.open-meteo.com/data/ncep_gefs025/static/meta.json"


# ---------------------------------------------------------------------------------------------- meta + labels
@pytest.mark.parametrize(("domain", "init", "available"), [
    ("ncep_nbm_conus", utc(2026, 12, 17, 12), utc(2026, 12, 17, 13, 19, 21)),
    ("ecmwf_ifs025_ensemble", utc(2026, 12, 17, 0), utc(2026, 12, 17, 10, 50, 53)),
    ("ncep_gefs025", utc(2026, 12, 17, 6), utc(2026, 12, 17, 11, 47, 53)),
])
def test_parse_meta_fixtures(domain: str, init: datetime, available: datetime) -> None:
    meta = om.parse_meta(load_fixture(f"openmeteo/meta_{domain}.json"), domain)
    assert (meta.init_utc, meta.available_utc) == (init, available)
    assert meta.settled(available + timedelta(minutes=10)) and not meta.settled(available + timedelta(minutes=9))


@pytest.mark.parametrize("bad", [None, [], {}, {"last_run_initialisation_time": 1797508800},
                                 {"last_run_initialisation_time": "1797508800", "last_run_availability_time": 1},
                                 {"last_run_initialisation_time": 1797508800, "last_run_availability_time": 1}])
def test_parse_meta_rejects_bad_payloads(bad) -> None:
    with pytest.raises(ValueError):
        om.parse_meta(bad, "ncep_nbm_conus")


META = om.ModelMeta("ncep_nbm_conus", utc(2026, 12, 17, 12), utc(2026, 12, 17, 13, 19))
NEXT = om.ModelMeta("ncep_nbm_conus", utc(2026, 12, 17, 13), utc(2026, 12, 17, 14, 20))


@pytest.mark.parametrize(("model", "before", "after", "started", "label"), [
    (om.NBM_MODEL, META, META, SPIKE_TIME, utc(2026, 12, 17, 12)),  # stable and settled
    (om.NBM_MODEL, META, NEXT, SPIKE_TIME, None),  # run changed during the fetch
    (om.NBM_MODEL, META, META, utc(2026, 12, 17, 13, 28), None),  # < 10 min after availability
    (om.NBM_MODEL, META, META, utc(2026, 12, 17, 13, 29), utc(2026, 12, 17, 12)),  # exactly 10 min
    (om.NBM_MODEL, META, META, utc(2026, 12, 17, 15), None),  # run ≥ 3 h old: meta.json stalled
    (om.NBM_MODEL, None, META, SPIKE_TIME, None),  # meta.json failed before
    (om.NBM_MODEL, META, None, SPIKE_TIME, None),  # meta.json failed after
    (om.NBM_FALLBACK_MODEL, META, META, SPIKE_TIME, None),  # fallback is never labeled
])
def test_nbm_run_label_rule(model, before, after, started, label) -> None:
    assert om.nbm_run_utc(model, before, after, started) == label


def test_run_label_text() -> None:
    assert nbm_run_label(utc(2026, 12, 18, 6), utc(2026, 12, 18, 7, 25)) == "run 06Z"
    assert nbm_run_label(None, utc(2026, 12, 18, 14, 38, 50)) == "latest (fetched 14:38Z)"
    assert nbm_run_label(None, None) == "latest"


def test_call_weight() -> None:
    def result(cost: str | None) -> FetchResult:
        headers = {"x-ratelimit-cost": cost} if cost is not None else {}
        return FetchResult(url="u", status=200, text="{}", started_at=SPIKE_TIME, fetched_at=SPIKE_TIME,
                           headers=headers)

    assert om.call_weight(result("5.1"), "ensemble", members=51) == 5.1  # header wins (case-insensitive)
    assert om.call_weight(result("junk"), "ensemble", members=31) == 3.1  # unparsable header → formula
    assert om.call_weight(None, "forecast") == 1.0
    assert om.call_weight(None, "ensemble", members=82) == 8.2
    assert om.call_weight(None, "ensemble", members=31, days=16) == pytest.approx(3.543, abs=1e-3)
    assert om.call_weight(None, "meta") == 0.0


# ------------------------------------------------------------------------------------------------ ensembles
@pytest.mark.parametrize(("family", "station", "tz"), [
    (om.ECMWF, "KNYC", NY), (om.GEFS, "KNYC", NY), (om.ECMWF, "KMDW", CHI), (om.GEFS, "KMDW", CHI),
])
def test_single_family_fixture_daily_max_members(family: om.EnsembleFamily, station: str, tz: str) -> None:
    payload = load_fixture(f"openmeteo/ensemble_{family.api_model}_{station}.json")
    ens = om.parse_ensemble(payload, tz=tz, families=[family], cycle_utc={family.label: utc(2026, 12, 17, 6)})
    assert ens.member_count(family.label) == family.members and ens.cycle_utc[family.label] == utc(2026, 12, 17, 6)
    maxima = ens.daily_max_members(DEC18)[family.label]
    assert len(maxima) == family.members
    hourly = payload["hourly"]
    columns = om.family_columns(hourly, family, suffixed=False)
    assert columns[0] == "temperature_2m" and columns[1] == "temperature_2m_member01"
    day = [i for i, t in enumerate(hourly["time"]) if t.startswith("2026-12-18")]
    assert maxima == tuple(max(hourly[c][i] for i in day) for c in columns)  # by hand, column by column


def test_combined_payload_matches_single_family_calls() -> None:
    combined = om.parse_ensemble(load_fixture("openmeteo/ensemble_combined_KNYC.json"), tz=NY, families=om.FAMILIES)
    assert (combined.member_count("ECMWF"), combined.member_count("GEFS")) == (51, 31)
    for family in om.FAMILIES:
        single = om.parse_ensemble(load_fixture(f"openmeteo/ensemble_{family.api_model}_KNYC.json"), tz=NY,
                                   families=[family])
        assert single.daily_max_members(DEC18)[family.label] == combined.daily_max_members(DEC18)[family.label]
    # a single-family parse of the combined payload finds no unsuffixed columns
    assert om.parse_ensemble(load_fixture("openmeteo/ensemble_combined_KNYC.json"), tz=NY,
                             families=[om.GEFS]).member_count("GEFS") == 0


def test_members_at_on_the_hourly_grid_is_exact() -> None:
    payload = load_fixture("openmeteo/ensemble_gfs025_KNYC.json")
    ens = om.parse_ensemble(payload, tz=NY, families=[om.GEFS])
    index = payload["hourly"]["time"].index("2026-12-18T15:00")
    values = ens.members_at(utc(2026, 12, 18, 20))["GEFS"]
    assert values == tuple(payload["hourly"][c][index] for c in om.family_columns(payload["hourly"], om.GEFS,
                                                                                  suffixed=False))


def test_members_at_interpolates_linearly_between_native_steps() -> None:
    native = om.parse_ensemble(load_fixture("openmeteo/ensemble_combined_native_KNYC.json"), tz=NY,
                               families=om.FAMILIES)
    hourly = om.parse_ensemble(load_fixture("openmeteo/ensemble_combined_KNYC.json"), tz=NY, families=om.FAMILIES)
    assert len(native.times_utc) == 24 and native.times_utc[1] - native.times_utc[0] == timedelta(hours=3)
    # at native steps both forms agree exactly
    assert native.members_at(utc(2026, 12, 18, 15)) == hourly.members_at(utc(2026, 12, 18, 15))
    # between steps: v0 + (v1 − v0) · (t − t0)/(t1 − t0), here 2/3 of the way from 12Z to 15Z
    at12, at15 = native.members_at(utc(2026, 12, 18, 12)), native.members_at(utc(2026, 12, 18, 15))
    at14 = native.members_at(utc(2026, 12, 18, 14))
    for family in ("ECMWF", "GEFS"):
        expected = [a + (b - a) * 2 / 3 for a, b in zip(at12[family], at15[family])]
        assert at14[family] == pytest.approx(expected, abs=1e-9)
        assert len(at14[family]) == {"ECMWF": 51, "GEFS": 31}[family]
        # Open-Meteo's own hourly curve stays within half a degree of the straight line here
        assert max(abs(a - b) for a, b in zip(at14[family], hourly.members_at(utc(2026, 12, 18, 14))[family])) < 0.6


def _tiny_ensemble(values_by_member: list[list[float | None]], step_h: int = 3) -> om.Ensemble:
    times = tuple(utc(2026, 12, 18, 0) + timedelta(hours=step_h * i) for i in range(len(values_by_member[0])))
    return om.Ensemble(tz=NY, times_utc=times, members={"GEFS": tuple(tuple(v) for v in values_by_member)})


def test_members_with_gaps_drop_out() -> None:
    ens = _tiny_ensemble([[40.0, 43.0, 46.0], [40.0, None, 46.0], [41.0, 44.0, None]])  # 00Z, 03Z, 06Z
    assert ens.members_at(utc(2026, 12, 18, 1))["GEFS"] == pytest.approx((41.0, 42.0))  # member 2 lacks 03Z
    assert ens.members_at(utc(2026, 12, 18, 3))["GEFS"] == (43.0, 44.0)  # exact step: member 2 has no value
    assert ens.members_at(utc(2026, 12, 18, 5))["GEFS"] == pytest.approx((45.0,))  # 2/3 of 43 → 46
    assert ens.members_at(utc(2026, 12, 18, 7))["GEFS"] == ()  # past the grid
    assert ens.members_at(utc(2026, 12, 17, 23))["GEFS"] == ()  # before the grid
    wide = _tiny_ensemble([[40.0, 49.0]], step_h=9)
    assert wide.members_at(utc(2026, 12, 18, 3))["GEFS"] == ()  # never across a gap > 6 h


def test_daily_max_needs_the_whole_local_day() -> None:
    combined = om.parse_ensemble(load_fixture("openmeteo/ensemble_combined_KNYC.json"), tz=NY, families=om.FAMILIES)
    # the GMT grid runs Dec 17 00Z → Dec 19 23Z, i.e. until 6 PM on Dec 19 in New York: Dec 19 is not covered
    assert combined.spans(DEC18) and not combined.spans(DEC19)
    assert combined.daily_max_members(DEC19) == {"ECMWF": (), "GEFS": ()}
    native = om.parse_ensemble(load_fixture("openmeteo/ensemble_combined_native_KNYC.json"), tz=NY,
                               families=om.FAMILIES)
    assert native.spans(DEC18) and len(native.daily_max_members(DEC18)["ECMWF"]) == 51
    # the hourly maximum is never below the native-step maximum (D-013)
    for family in ("ECMWF", "GEFS"):
        pairs = zip(combined.daily_max_members(DEC18)[family], native.daily_max_members(DEC18)[family])
        assert all(h >= n for h, n in pairs)
    local = om.parse_ensemble(load_fixture("openmeteo/ensemble_gfs025_KNYC.json"), tz=NY, families=[om.GEFS])
    assert local.spans(DEC19) and not local.spans(date(2026, 12, 20)) and not local.spans(date(2026, 12, 16))
    # 3-hourly grid Dec 18 00Z → Dec 19 21Z; New York's Dec 18 runs 05Z → 05Z Dec 19
    grid = _tiny_ensemble([[40.0] * 16, [40.0] * 15 + [None], [40.0] * 3 + [None] + [40.0] * 12], step_h=3)
    assert grid.daily_max_members(DEC17)["GEFS"] == ()  # grid starts after the day began
    assert grid.daily_max_members(date(2026, 12, 19))["GEFS"] == ()  # grid ends before the day does
    assert grid.daily_max_members(DEC18)["GEFS"] == (40.0, 40.0)  # 21Z Dec 19 gap is outside; 09Z Dec 18 is inside


def test_member_with_a_gap_inside_the_day_is_dropped() -> None:
    payload = load_fixture("openmeteo/ensemble_gfs025_KNYC.json")
    index = payload["hourly"]["time"].index("2026-12-18T09:00")
    payload["hourly"]["temperature_2m_member07"][index] = None
    payload["hourly"]["temperature_2m_member08"][index] = "n/a"
    ens = om.parse_ensemble(payload, tz=NY, families=[om.GEFS])
    assert len(ens.daily_max_members(DEC18)["GEFS"]) == 29 and len(ens.daily_max_members(DEC17)["GEFS"]) == 31


@pytest.mark.parametrize("mutate", [
    lambda p: p["hourly_units"].update(temperature_2m_member05="°C"),
    lambda p: p["hourly"]["temperature_2m_member05"].pop(),
    lambda p: p.pop("hourly"),
])
def test_parse_ensemble_rejects_malformed(mutate) -> None:
    payload = copy.deepcopy(load_fixture("openmeteo/ensemble_gfs025_KNYC.json"))
    mutate(payload)
    with pytest.raises(ValueError):
        om.parse_ensemble(payload, tz=NY, families=[om.GEFS])


def test_ensemble_members_for_core() -> None:
    members = om.ensemble_members({"GEFS": [41.0, 42.5]})
    assert members.ecmwf == () and members.gefs == (41.0, 42.5) and members.families == "GEFS"

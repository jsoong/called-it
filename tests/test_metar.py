"""T06 METAR parsing (SPEC §5.7; D-012 routine rule, D-014 AWC-first merge) on hand cases and the T01 fixtures."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.data import awc, metar, nws
from app.data.metar import (
    Metar,
    closest_routine,
    latest_routine,
    make_metar,
    merge_reports,
    parse_tgroup,
    report_kind,
    tenths_c_to_f,
)
from tests.weather_fakes import load_fixture


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# --------------------------------------------------------------------------------------------------- T-group
@pytest.mark.parametrize(("raw", "tenths"), [
    ("METAR KNYC 171351Z AUTO 24005KT 10SM CLR 02/M04 A3032 RMK AO2 SLP261 T00221039", 22),  # temp + dew point
    ("KNYC 171251Z AUTO 00000KT 10SM CLR 02/M05 A3030 RMK AO2 SLP253 T00221050", 22),  # NWS text, no prefix
    ("METAR KNYC 171451Z 10SM CLR 03/ A3030 RMK AO2 SLP253 T0028", 28),  # temperature only (dew point missing)
    ("SPECI KMDW 171417Z 22003KT 3/4SM -SN BR M01/M01 A2993 RMK AO2 P0000 T10061011", -6),  # negative temperature
    ("METAR KMDW 181353Z 27010KT 10SM CLR M12/M18 A3040 RMK AO2 SLP312 T11221178", -122),  # negative temp + dew
    ("METAR KNYC 181351Z 10SM CLR M00/M04 RMK AO2 SLP261 T1000", 0),  # −0.0 °C
    ("METAR KNYC 171351Z AUTO 24005KT 10SM CLR 02/M04 A3032 RMK AO2 SLP261", None),  # no T-group
    ("METAR KNYC 171351Z RMK AO2 SLP261 T002", None),  # truncated group
    ("METAR KNYC 171351Z RMK AO2 SLP261 T20221039", None),  # sign digit must be 0 or 1
    ("METAR KNYC 171351Z RMK AO2 SLP261 XT00221039", None),  # not a word on its own
    ("", None),
    (None, None),
])
def test_parse_tgroup(raw: str | None, tenths: int | None) -> None:
    assert parse_tgroup(raw) == tenths


@pytest.mark.parametrize(("tenths", "fahrenheit"), [
    (22, 35.96), (-6, 30.92), (50, 41.0), (0, 32.0), (-122, 10.04), (-178, -0.04), (333, 91.94), (1, 32.18),
])
def test_tenths_c_to_f_keeps_the_decimal_exactly(tenths: int, fahrenheit: float) -> None:
    assert tenths_c_to_f(tenths) == fahrenheit


def test_threshold_compare_is_exact_at_the_boundary() -> None:
    at_41 = make_metar("KNYC", utc(2026, 12, 18, 19, 51), "METAR KNYC 181951Z RMK AO2 SLP100 T00500011", "awc_metar")
    just_below = make_metar("KNYC", utc(2026, 12, 18, 19, 51), "METAR KNYC 181951Z RMK SLP100 T00491011", "awc_metar")
    assert at_41.temp_f == 41.0 and at_41.temp_f >= 41
    assert just_below.temp_f == 40.82 and not just_below.temp_f >= 41
    assert at_41.temp_c == 5.0 and just_below.temp_c == 4.9


# --------------------------------------------------------------------------------------- routine vs special
@pytest.mark.parametrize(("raw", "kind"), [
    ("METAR KNYC 171351Z AUTO 24005KT RMK AO2 SLP261 T00221039", "METAR"),
    ("METAR KMDW 171353Z COR 21003KT RMK AO2 SLP146 P0000 T00001017", "METAR"),  # corrections stay routine
    ("SPECI KMDW 171417Z 22003KT RMK AO2 P0000 T10061011", "SPECI"),
    ("KNYC 171251Z AUTO 00000KT RMK AO2 SLP253 T00221050", "METAR"),  # NWS: SLP group → routine
    ("KNYC 171251Z AUTO 00000KT RMK AO2 SLPNO T00221050", "METAR"),
    ("KNYC 161213Z AUTO 00000KT RMK AO2 T00221050", "SPECI"),  # NWS: no SLP group → special
    ("", ""),
    ("   ", ""),
    (None, ""),
])
def test_report_kind(raw: str | None, kind: str) -> None:
    assert report_kind(raw) == kind


def test_speci_and_reports_without_tgroup_are_never_usable() -> None:
    t = utc(2026, 12, 17, 14, 17)
    speci = make_metar("KMDW", t, "SPECI KMDW 171417Z RMK AO2 P0000 T10061011", "awc_metar")
    no_t = make_metar("KMDW", t, "METAR KMDW 171453Z RMK AO2 SLP146", "awc_metar")
    blank = make_metar("KMDW", t, "", "nws_metar")
    assert speci.temp_c_tenths == -6 and not speci.is_routine and not speci.usable
    assert no_t.is_routine and no_t.temp_f is None and not no_t.usable
    assert blank.kind == "" and not blank.usable
    assert latest_routine([speci, no_t, blank], "KMDW", t + timedelta(hours=1)) is None


# ---------------------------------------------------------------------------------------------- fixtures
def test_parse_awc_fixture() -> None:
    reports = awc.parse_metars(load_fixture("awc/metar_KNYC_KMDW.json"))
    assert len(reports) == 65 and reports == sorted(reports, key=lambda m: (m.obs_time_utc, m.station))
    assert sum(r.kind == "SPECI" for r in reports) == 8
    knyc_1351 = next(r for r in reports if r.station == "KNYC" and r.obs_time_utc == utc(2026, 12, 17, 13, 51))
    assert knyc_1351.usable and knyc_1351.temp_c_tenths == 22 and knyc_1351.source == "awc_metar"
    assert knyc_1351.received_at == datetime(2026, 12, 17, 13, 54, 8, 581000, tzinfo=UTC)
    entries = load_fixture("awc/metar_KNYC_KMDW.json")
    by_key = {(e["icaoId"], e["obsTime"]): e for e in entries}
    for report in reports:  # our routine rule matches AWC's explicit metarType on every report
        entry = by_key[(report.station, int(report.obs_time_utc.timestamp()))]
        assert report.kind == entry["metarType"]
        if report.temp_c is not None:
            assert report.temp_c == pytest.approx(entry["temp"])


def test_parse_nws_fixture_never_uses_decoded_temperature() -> None:
    reports = nws.parse_observations(load_fixture("nws/observations_KNYC.json"))
    assert len(reports) == 28 and reports[0].obs_time_utc < reports[-1].obs_time_utc
    blank = next(r for r in reports if r.obs_time_utc == utc(2026, 12, 17, 13, 51))
    assert blank.raw == "" and blank.temp_f is None and not blank.usable  # NWS had value 2.2 but no text
    assert sum(r.kind == "METAR" for r in reports) == 21 and sum(r.kind == "SPECI" for r in reports) == 3
    assert all(r.source == "nws_metar" for r in reports)


@pytest.mark.parametrize("bad", [{}, {"features": "x"}, {"features": [{"properties": {"stationId": "KNYC"}}]},
                                 {"features": [{"properties": {"stationId": "KNYC",
                                                               "timestamp": "2026-12-17T13:51:00"}}]}])
def test_parse_nws_rejects_malformed(bad) -> None:
    with pytest.raises(ValueError):
        nws.parse_observations(bad)


@pytest.mark.parametrize("bad", [{}, [{"icaoId": "KNYC"}], [{"icaoId": "KNYC", "obsTime": "1797515460"}]])
def test_parse_awc_rejects_malformed(bad) -> None:
    with pytest.raises(ValueError):
        awc.parse_metars(bad)


# --------------------------------------------------------------------------------------------- merging (D-014)
def test_merge_prefers_awc_text_and_fills_gaps_from_nws() -> None:
    merged = merge_reports(awc.parse_metars(load_fixture("awc/metar_KNYC_KMDW.json")),
                           nws.parse_observations(load_fixture("nws/observations_KNYC.json")))
    knyc = {r.obs_time_utc: r for r in merged if r.station == "KNYC"}
    # NWS blanked the 13:51Z text; AWC has it
    assert knyc[utc(2026, 12, 17, 13, 51)].source == "awc_metar" and knyc[utc(2026, 12, 17, 13, 51)].usable
    # every merged report has text; AWC wins wherever it has the observation
    assert all(r.raw for r in merged)
    awc_keys = {(r.station, r.obs_time_utc) for r in awc.parse_metars(load_fixture("awc/metar_KNYC_KMDW.json"))}
    assert all(r.source == "awc_metar" for r in merged if (r.station, r.obs_time_utc) in awc_keys)


def test_merge_uses_nws_when_awc_lacks_the_report() -> None:
    t = utc(2026, 12, 18, 13, 51)
    from_nws = make_metar("KNYC", t, "KNYC 181351Z AUTO RMK AO2 SLP200 T00331011", "nws_metar")
    assert merge_reports([], [from_nws]) == [from_nws]
    blank_awc = make_metar("KNYC", t, "", "awc_metar")
    assert merge_reports([blank_awc], [from_nws]) == [from_nws]


def test_merge_keeps_the_latest_correction() -> None:
    t = utc(2026, 12, 17, 13, 53)
    original = make_metar("KMDW", t, "METAR KMDW 171353Z 21003KT RMK AO2 SLP146 T00001017", "awc_metar",
                          received_at=utc(2026, 12, 17, 13, 56))
    corrected = make_metar("KMDW", t, "METAR KMDW 171353Z COR 21003KT RMK AO2 SLP146 T00061017", "awc_metar",
                           received_at=utc(2026, 12, 17, 14, 4))
    assert merge_reports([corrected, original], [])[0].temp_c_tenths == 6
    assert merge_reports([original, corrected], [])[0].temp_c_tenths == 6
    no_times = [Metar("KMDW", t, original.raw, "nws_metar"), Metar("KMDW", t, corrected.raw, "nws_metar")]
    assert merge_reports([], no_times)[0].raw == corrected.raw  # without receipt times, COR wins


# ---------------------------------------------------------------------------------------- selection helpers
def _routine(minute_offset: int, tenths: int, target: datetime, station: str = "KNYC",
             special: bool = False) -> Metar:
    t = target + timedelta(minutes=minute_offset)
    prefix = "SPECI" if special else "METAR"
    slp = "" if special else " SLP200"
    return make_metar(station, t, f"{prefix} {station} {t:%d%H%M}Z RMK AO2{slp} T{'1' if tenths < 0 else '0'}"
                                  f"{abs(tenths):03d}1011", "awc_metar")


def test_closest_routine_window_and_ties() -> None:
    target = utc(2026, 12, 18, 20)
    reports = [_routine(-31, 10, target), _routine(-9, 20, target), _routine(6, 30, target),
               _routine(-2, 99, target, special=True), _routine(-1, 40, target, station="KMDW")]
    assert closest_routine(reports, "KNYC", target).temp_c_tenths == 20
    assert closest_routine([_routine(-30, 11, target), _routine(5, 12, target)], "KNYC", target).temp_c_tenths == 12
    tie = [_routine(4, 21, target), _routine(-4, 22, target)]
    assert closest_routine(tie, "KNYC", target).temp_c_tenths == 22  # equal distance → earlier report
    assert closest_routine([_routine(-31, 1, target), _routine(6, 2, target)], "KNYC", target) is None


def test_latest_routine_is_the_newest_usable_report_before_now() -> None:
    now = utc(2026, 12, 18, 18, 30)
    reports = [_routine(-99, 10, now), _routine(-39, 20, now), _routine(-5, 30, now, special=True),
               _routine(+21, 40, now)]
    assert latest_routine(reports, "KNYC", now).temp_c_tenths == 20
    assert latest_routine(reports, "KMDW", now) is None


def test_settlement_window_constants() -> None:
    assert metar.SETTLE_BEFORE == timedelta(minutes=30) and metar.SETTLE_AFTER == timedelta(minutes=5)

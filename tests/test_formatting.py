"""Display formatting shared by channels: whole percents, Brier to 3 decimals, signed edges, °F, dates."""

from __future__ import annotations

from datetime import date

import pytest

from app.channels.formatting import MINUS, brier_text, day_label, percent, short_day, signed, temp_f


@pytest.mark.parametrize(
    ("p", "text"),
    [(0.0, "0%"), (1.0, "100%"), (0.27425311775007355, "27%"), (0.579259709439103, "58%"),
     (0.7257468822499265, "73%"), (0.125, "13%"), (0.3, "30%"), (0.29, "29%"), (0.57, "57%"), (0.994, "99%")],
)
def test_percent_is_whole_and_rounds_halves_up(p: float, text: str) -> None:
    assert percent(p) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [(0.0, "0.000"), (1.0, "1.000"), (0.09, "0.090"), (0.0752147725956357, "0.075"), (0.36, "0.360"),
     (0.0625, "0.063")],
)
def test_brier_three_decimals(value: float, text: str) -> None:
    assert brier_text(value) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [(0.0148, "+0.015"), (-0.0148, f"{MINUS}0.015"), (0.0004, "0.000"), (-0.0004, "0.000"), (0.0, "0.000"),
     (-0.0, "0.000"), (0.25, "+0.250"), (-1.0, f"{MINUS}1.000")],
)
def test_signed_edge(value: float, text: str) -> None:
    assert signed(value) == text


def test_temperatures_and_dates() -> None:
    assert temp_f(64) == "64°F" and temp_f(64.0) == "64°F" and temp_f(38.5) == "38.5°F"
    assert day_label(date(2026, 12, 14)) == "Mon Dec 14, 2026"
    assert day_label(date(2026, 12, 5)) == "Sat Dec 5, 2026"
    assert short_day(date(2026, 12, 15)) == "Dec 15"


# ------------------------------------------------------------------------------------------------- T10 additions
from datetime import UTC, datetime  # noqa: E402

from app.channels.formatting import (  # noqa: E402
    clock_label,
    game_number,
    phone_display,
    sms_uri,
    target_day_label,
    when_label,
)

AREA, EXCHANGE, LINE = "212", "555", "01" + "42"  # fictional 555-01xx, assembled at runtime


@pytest.mark.parametrize(("moment", "tz", "text"), [
    (datetime(2026, 12, 18, 17, 0, tzinfo=UTC), "America/New_York", "12:00 PM EST"),
    (datetime(2026, 12, 18, 18, 0, tzinfo=UTC), "America/Chicago", "12:00 PM CST"),
    (datetime(2026, 12, 19, 6, 15, tzinfo=UTC), "America/New_York", "1:15 AM EST"),
    (datetime(2026, 12, 18, 5, 0, tzinfo=UTC), "America/New_York", "12:00 AM EST"),
    (datetime(2026, 7, 4, 16, 5, tzinfo=UTC), "America/New_York", "12:05 PM EDT"),
])
def test_clock_label(moment: datetime, tz: str, text: str) -> None:
    assert clock_label(moment, tz) == text


def test_when_label_uses_the_local_day() -> None:
    assert when_label(datetime(2026, 12, 19, 6, 15, tzinfo=UTC), "America/New_York") == "Sat Dec 19, 1:15 AM EST"
    assert when_label(datetime(2026, 12, 19, 4, 0, tzinfo=UTC), "America/Chicago") == "Fri Dec 18, 10:00 PM CST"


@pytest.mark.parametrize(("day", "text"), [
    (date(2026, 12, 18), "today, Fri Dec 18"),
    (date(2026, 12, 19), "tomorrow, Sat Dec 19"),
    (date(2026, 12, 20), "Sun Dec 20"),
    (date(2026, 12, 17), "Thu Dec 17"),
])
def test_target_day_label_is_relative_to_the_station_day(day: date, text: str) -> None:
    now = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)  # 10:00 ET
    assert target_day_label(day, now, "America/New_York") == text
    late = datetime(2026, 12, 19, 5, 30, tzinfo=UTC)  # Dec 19 00:30 ET, still Dec 18 23:30 CT
    assert target_day_label(date(2026, 12, 18), late, "America/Chicago") == "today, Fri Dec 18"
    assert target_day_label(date(2026, 12, 18), late, "America/New_York") == "Fri Dec 18"


def test_game_number_and_sms_link() -> None:
    e164 = f"+1{AREA}{EXCHANGE}{LINE}"
    for written in (e164, f"({AREA}) {EXCHANGE}-{LINE}", f"{AREA}.{EXCHANGE}.{LINE}", f" 1 {AREA} {EXCHANGE} {LINE} "):
        assert game_number(written) == e164
    for bad in (None, "", "   ", "call us", "12345"):
        assert game_number(bad) is None
    assert phone_display(e164) == f"+1 ({AREA}) {EXCHANGE}-{LINE}"
    assert phone_display("+44" + "2071838750") == "+44" + "2071838750"
    assert sms_uri(e164, "PLAY") == f"sms:{e164}?&body=PLAY"

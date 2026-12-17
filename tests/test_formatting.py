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

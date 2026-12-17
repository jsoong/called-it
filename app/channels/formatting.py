"""How numbers look to players, on every channel (SPEC §2: whole percents, °F, Brier to 3 decimals).

Pure display helpers: they never compute game numbers, only format the ones services hand over.
"""

from __future__ import annotations

import math
from datetime import date

MINUS = "\u2212"  # typographic minus, so "−0.015" reads clearly on a projector


def percent(p: float) -> str:
    """A probability in [0, 1] as a whole percent, rounding halves up: `0.27425` → `"27%"`, `0.725` → `"73%"`."""
    return f"{math.floor(p * 100 + 0.5)}%"


def brier_text(value: float) -> str:
    """A Brier score to 3 decimals: `0.0752` → `"0.075"`."""
    return f"{_round3(value):.3f}"


def signed(value: float) -> str:
    """A signed 3-decimal number for edges: `0.0148` → `"+0.015"`, `-0.0148` → `"−0.015"`, tiny → `"0.000"`."""
    rounded = _round3(value)
    if rounded == 0:
        return "0.000"
    return f"+{rounded:.3f}" if rounded > 0 else f"{MINUS}{abs(rounded):.3f}"


def temp_f(value: float) -> str:
    """A temperature in °F without a trailing `.0`: `64.0` → `"64°F"`, `38.5` → `"38.5°F"`."""
    return f"{_number(value)}°F"


def day_label(day: date) -> str:
    """A short date: `2026-12-14` → `"Mon Dec 14, 2026"` (no platform-specific strftime flags)."""
    return f"{day:%a} {day:%b} {day.day}, {day.year}"


def short_day(day: date) -> str:
    """A compact date for tables: `2026-12-14` → `"Dec 14"`."""
    return f"{day:%b} {day.day}"


def _round3(value: float) -> float:
    # Round half away from zero at 3 decimals (format() alone would use the float's binary value).
    scaled = abs(value) * 1000
    return math.copysign(math.floor(scaled + 0.5) / 1000, value) + 0.0


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"

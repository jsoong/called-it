"""How numbers look to players, on every channel (SPEC §2: whole percents, °F, Brier to 3 decimals).

Pure display helpers: they never compute game numbers, only format the ones services hand over.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.privacy import normalize_e164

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


def latency_label(ms: int | None) -> str:
    """A model's response time: `420` → `"420 ms"`, `1840` → `"1.8 s"`, unknown → `""`."""
    if ms is None:
        return ""
    if ms < 1000:
        return f"{int(ms)} ms"
    return f"{ms / 1000:.1f} s"


def nbm_run_label(run_utc: datetime | None, fetched_at: datetime | None) -> str:
    """How the NBM run is shown (SPEC §5.2, D-011): `"run 06Z"`, or `"latest (fetched 14:38Z)"` when the run is
    unknown (meta.json failed, stalled or unsettled, or the `gfs_seamless` fallback)."""
    if run_utc is not None:
        return f"run {run_utc.astimezone(UTC):%H}Z"
    if fetched_at is not None:
        return f"latest (fetched {fetched_at.astimezone(UTC):%H:%M}Z)"
    return "latest"


def day_label(day: date) -> str:
    """A short date: `2026-12-14` → `"Mon Dec 14, 2026"` (no platform-specific strftime flags)."""
    return f"{day:%a} {day:%b} {day.day}, {day.year}"


def short_day(day: date) -> str:
    """A compact date for tables: `2026-12-14` → `"Dec 14"`."""
    return f"{day:%b} {day.day}"


def clock_label(moment: datetime, tz: str) -> str:
    """A wall-clock time in zone `tz` with its abbreviation: `17:00Z` in New York → `"12:00 PM EST"`."""
    local = moment.astimezone(ZoneInfo(tz))
    hour = local.hour % 12 or 12
    return f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'} {local.tzname()}"


def when_label(moment: datetime, tz: str) -> str:
    """Day and time in zone `tz`: `"Sat Dec 19, 1:15 AM EST"`."""
    local = moment.astimezone(ZoneInfo(tz))
    return f"{local:%a} {short_day(local.date())}, {clock_label(moment, tz)}"


def hour_label(moment: datetime, tz: str) -> str:
    """A target hour in zone `tz` with its abbreviation, minutes only when not on the hour: `"3 PM EST"`,
    `"9:30 AM EST"`."""
    local = moment.astimezone(ZoneInfo(tz))
    hour = local.hour % 12 or 12
    minutes = f":{local.minute:02d}" if local.minute else ""
    return f"{hour}{minutes} {'AM' if local.hour < 12 else 'PM'} {local.tzname()}"


def target_hour_label(moment: datetime, now: datetime, tz: str) -> str:
    """An H1 target relative to `now` in the station's zone: `"3 PM EST today"`, `"9 AM EST tomorrow"`, else
    `"9 AM EST Sat Dec 19"`."""
    day = moment.astimezone(ZoneInfo(tz)).date()
    today = now.astimezone(ZoneInfo(tz)).date()
    if day == today:
        when = "today"
    elif day == today + timedelta(days=1):
        when = "tomorrow"
    else:
        when = f"{day:%a} {short_day(day)}"
    return f"{hour_label(moment, tz)} {when}"


def ago_label(moment: datetime, now: datetime) -> str:
    """How long before `now` `moment` was: `"just now"`, `"12 min ago"`, `"3 h ago"`, `"2 days ago"` (a future
    `moment` reads `"just now"`)."""
    seconds = int((now - moment).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 48 * 3600:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} days ago"


def target_day_label(day: date, now: datetime, tz: str) -> str:
    """A question's target day relative to `now` in the station's zone: `"today, Thu Dec 17"`,
    `"tomorrow, Fri Dec 18"`, else `"Sat Dec 19"`."""
    today = now.astimezone(ZoneInfo(tz)).date()
    plain = f"{day:%a} {short_day(day)}"
    if day == today:
        return f"today, {plain}"
    if day == today + timedelta(days=1):
        return f"tomorrow, {plain}"
    return plain


def waiting_label(cities: tuple[str, ...] | list[str]) -> str:
    """Which cities have no open question yet, as the start of a sentence: `"Chicago's question isn't open yet"`,
    `"New York's and Chicago's questions aren't open yet"`."""
    names = " and ".join(f"{city}'s" for city in cities)
    return f"{names} question isn't open yet" if len(cities) == 1 else f"{names} questions aren't open yet"


def game_number(number: str | None) -> str | None:
    """The game's text number (`LINQ_PHONE_NUMBER`) as E.164, or `None` when unset or not a phone number (the
    play-by-text panel then stays hidden)."""
    if not number or not number.strip():
        return None
    try:
        return normalize_e164(number)
    except ValueError:
        return None


def phone_display(e164: str) -> str:
    """How the game number is written on the page: `+1` numbers as `"+1 (AAA) EEE-LLLL"`, others as E.164."""
    digits = e164.removeprefix("+")
    if len(digits) == 11 and digits.startswith("1"):
        return f"+1 ({digits[1:4]}) {digits[4:7]}-{digits[7:]}"
    return e164


def sms_uri(e164: str, body: str) -> str:
    """An `sms:` link that opens a message to `e164` with `body` filled in. `?&body=` works on both iOS (which reads
    `&body=`) and Android (which reads the `?` query) (D-027)."""
    return f"sms:{e164}?&body={body}"


def _round3(value: float) -> float:
    # Round half away from zero at 3 decimals (format() alone would use the float's binary value).
    scaled = abs(value) * 1000
    return math.copysign(math.floor(scaled + 0.5) / 1000, value) + 0.0


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"

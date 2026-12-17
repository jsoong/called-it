"""Quiet hours for proactive texts (SPEC §5.7, §8.5 `SMS_QUIET_HOURS`): settlement texts that come due inside the
window are held and go out when it ends. Default `23:00-07:30`, America/New_York. Pure: pass the time in.

The window is `[start, end)` in local time and may wrap midnight (`23:00-07:30`). `start == end` means no quiet
hours at all. At exactly `end` (07:30 ET) the window is over and held texts may go out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

QUIET_TZ = "America/New_York"
DEFAULT_QUIET_HOURS = "23:00-07:30"

_SPEC = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


@dataclass(frozen=True)
class QuietHours:
    """A daily local-time window `[start, end)` in `tz` (wraps midnight when `start > end`)."""

    start: time
    end: time
    tz: str = QUIET_TZ

    def contains(self, at: datetime) -> bool:
        """True when the aware instant `at` falls inside the window (texts must be held)."""
        local = _local(at, self.tz).time().replace(tzinfo=None)
        if self.start == self.end:
            return False
        if self.start < self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end

    def release_at(self, at: datetime) -> datetime:
        """When texts held at `at` may go out (UTC): the end of the current window, or `at` itself outside it."""
        if not self.contains(at):
            return at.astimezone(UTC)
        local = _local(at, self.tz)
        end_today = datetime.combine(local.date(), self.end, tzinfo=ZoneInfo(self.tz))
        end = end_today if local < end_today else end_today + timedelta(days=1)
        # Re-attach the zone after the date arithmetic so a DST change between the two days is honored.
        end = datetime.combine(end.date(), self.end, tzinfo=ZoneInfo(self.tz))
        return end.astimezone(UTC)

    def label(self) -> str:
        """`"23:00-07:30 ET"`-style text for logs and admin JSON."""
        zone = "ET" if self.tz == QUIET_TZ else self.tz
        return f"{self.start:%H:%M}-{self.end:%H:%M} {zone}"


def parse_quiet_hours(text: str, tz: str = QUIET_TZ) -> QuietHours:
    """`"23:00-07:30"` → `QuietHours(23:00, 07:30)`. Raises `ValueError` for anything else (hours 0–23, minutes
    0–59)."""
    match = _SPEC.match(text or "")
    if not match:
        raise ValueError(f"quiet hours must look like 23:00-07:30, got {text!r}")
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    if not (0 <= h1 <= 23 and 0 <= h2 <= 23 and 0 <= m1 <= 59 and 0 <= m2 <= 59):
        raise ValueError(f"quiet hours out of range: {text!r}")
    ZoneInfo(tz)  # unknown zone → ZoneInfoNotFoundError (a KeyError) right here, not at first use
    return QuietHours(start=time(h1, m1), end=time(h2, m2), tz=tz)


def _local(at: datetime, tz: str) -> datetime:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("naive datetime: quiet hours need an aware instant")
    return at.astimezone(ZoneInfo(tz))

"""Time helpers: UTC-aware datetimes and station-local day boundaries (SPEC §2 "Time", §5.1, §5.7).

Everything stored is UTC with `tzinfo`; local dates are converted with `zoneinfo` (the `tzdata` package supplies the
zone files on Windows).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def as_utc(value: datetime) -> datetime:
    """Return `value` in UTC. Raises `ValueError` for a naive datetime (never guess a zone)."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetime: attach a tzinfo before converting to UTC")
    return value.astimezone(UTC)


def local_midnight_utc(day: date, tz_name: str) -> datetime:
    """UTC instant of 00:00 local time at the start of `day` in zone `tz_name`."""
    return datetime.combine(day, time(0, 0), tzinfo=ZoneInfo(tz_name)).astimezone(UTC)


def next_local_midnight_utc(day: date, tz_name: str) -> datetime:
    """UTC instant of the local midnight that ends `day` (00:00 local on `day + 1`).

    A daily-high CLI product counts as final only if it was issued at or after this instant (SPEC §5.7).
    In December this is 05:00 UTC for America/New_York and 06:00 UTC for America/Chicago.
    """
    return local_midnight_utc(day + timedelta(days=1), tz_name)


def iso_utc(value: datetime) -> str:
    """Format an aware datetime as `YYYY-MM-DDTHH:MM:SSZ` in UTC."""
    return as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")

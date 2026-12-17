"""METAR reports for H1 observations and settlement (SPEC §5.7; D-012, D-014). Pure: text and dicts in, `Metar` out.

- Temperature comes **only** from the remark T-group `T[01]ddd[[01]ddd]` (sign digit 1 = negative, tenths of °C),
  never from decoded fields: `parse_tgroup("… T00221039")` → 22 (2.2 °C). °F = °C × 9/5 + 32 with the decimal kept,
  computed exactly from the tenths (`(t × 18 + 3200) / 100`), so a threshold compare can't be flipped by rounding.
- Routine vs special (D-012): text starting with `METAR` is routine, `SPECI` special; text without that prefix (NWS
  `rawMessage`) is routine when it carries the sea-level-pressure group `SLPddd`/`SLPNO`. Empty text = no report.
- Merging (D-014): one report per (station, observation time); AWC's text wins over NWS's, NWS fills gaps; text-less
  rows are dropped. Then `latest_routine` (the observation shown at the H1 prompt) and `closest_routine` (the
  settlement pick in `[target − 30 min, target + 5 min]`) only look at routine reports with a T-group.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.timeutil import as_utc

TGROUP = re.compile(r"\bT([01])(\d{3})(?:[01]\d{3})?\b")  # SPEC §5.7
SLP_GROUP = re.compile(r"\bSLP(?:\d{3}|NO)\b")
SETTLE_BEFORE = timedelta(minutes=30)
SETTLE_AFTER = timedelta(minutes=5)
SOURCE_AWC = "awc_metar"
SOURCE_NWS = "nws_metar"


def parse_tgroup(raw: str | None) -> int | None:
    """Temperature in tenths of °C from a METAR's remark T-group (`T00221039` → 22, `T1006` → −6), else `None`."""
    match = TGROUP.search(raw or "")
    if not match:
        return None
    tenths = int(match.group(2))
    return -tenths if match.group(1) == "1" else tenths


def tenths_c_to_f(tenths: int) -> float:
    """°F from tenths of °C, exact to the hundredth (`22` → 35.96, `-6` → 30.92, `50` → 41.0)."""
    return (tenths * 18 + 3200) / 100


def report_kind(raw: str | None) -> str:
    """`METAR` (routine), `SPECI` (special) or `""` (no text), per D-012."""
    text = (raw or "").strip()
    if not text:
        return ""
    head = text.split(None, 1)[0]
    if head in ("METAR", "SPECI"):
        return head
    return "METAR" if SLP_GROUP.search(text) else "SPECI"


@dataclass(frozen=True)
class Metar:
    """One METAR/SPECI report as text, with what settlement needs parsed out of it."""

    station: str
    obs_time_utc: datetime
    raw: str
    source: str  # awc_metar | nws_metar
    received_at: datetime | None = None  # AWC `receiptTime` (orders corrections); None for NWS

    @property
    def kind(self) -> str:
        """`METAR`, `SPECI` or `""` (D-012)."""
        return report_kind(self.raw)

    @property
    def is_routine(self) -> bool:
        """True for a routine report (SPECI and text-less rows are never used)."""
        return self.kind == "METAR"

    @property
    def temp_c_tenths(self) -> int | None:
        """T-group temperature in tenths of °C (exact), or `None` when the report has no T-group."""
        return parse_tgroup(self.raw)

    @property
    def temp_c(self) -> float | None:
        """T-group temperature in °C (one decimal)."""
        tenths = self.temp_c_tenths
        return tenths / 10 if tenths is not None else None

    @property
    def temp_f(self) -> float | None:
        """T-group temperature in °F, decimal kept (SPEC §5.7)."""
        tenths = self.temp_c_tenths
        return tenths_c_to_f(tenths) if tenths is not None else None

    @property
    def usable(self) -> bool:
        """A routine report with a T-group: the only kind H1 shows or settles on."""
        return self.is_routine and self.temp_c_tenths is not None


def make_metar(station: str, obs_time: datetime, raw: str | None, source: str,
               received_at: datetime | None = None) -> Metar:
    """A `Metar` with normalized fields (station upper-case, aware UTC times, stripped text)."""
    return Metar(station=station.strip().upper(), obs_time_utc=as_utc(obs_time), raw=(raw or "").strip(),
                 source=source, received_at=as_utc(received_at) if received_at else None)


def _newer(a: Metar, b: Metar) -> Metar:
    """Of two texts for the same observation from one source, the later correction."""
    if a.received_at and b.received_at and a.received_at != b.received_at:
        return a if a.received_at > b.received_at else b
    a_cor, b_cor = " COR " in f" {a.raw} ", " COR " in f" {b.raw} "
    if a_cor != b_cor:
        return a if a_cor else b
    return a


def merge_reports(awc: Iterable[Metar], nws: Iterable[Metar]) -> list[Metar]:
    """One report per (station, observation time): AWC text when present, else NWS (D-014); text-less rows dropped.

    Sorted by observation time, then station.
    """
    merged: dict[tuple[str, datetime], Metar] = {}
    for source_reports in (nws, awc):  # AWC second, so it replaces NWS
        own: dict[tuple[str, datetime], Metar] = {}
        for report in source_reports:
            if not report.raw:
                continue
            key = (report.station, report.obs_time_utc)
            own[key] = _newer(own[key], report) if key in own else report
        merged.update(own)
    return sorted(merged.values(), key=lambda m: (m.obs_time_utc, m.station))


def latest_routine(reports: Iterable[Metar], station: str, at: datetime) -> Metar | None:
    """The newest usable routine report at `station` observed at or before `at` (H1 prompt line), or `None`."""
    moment = as_utc(at)
    candidates = [r for r in reports if r.station == station and r.usable and r.obs_time_utc <= moment]
    return max(candidates, key=lambda r: r.obs_time_utc, default=None)


def closest_routine(reports: Iterable[Metar], station: str, target: datetime, *,
                    before: timedelta = SETTLE_BEFORE, after: timedelta = SETTLE_AFTER) -> Metar | None:
    """The usable routine report closest to `target` within `[target − before, target + after]` (SPEC §5.7);
    ties go to the earlier report. `None` when there is none yet."""
    moment = as_utc(target)
    window = [r for r in reports if r.station == station and r.usable
              and moment - before <= r.obs_time_utc <= moment + after]
    return min(window, key=lambda r: (abs(r.obs_time_utc - moment), r.obs_time_utc), default=None)

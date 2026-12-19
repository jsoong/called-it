"""Preliminary benchmark tab (T20, WEB-9, BENCH-1/BENCH-5): the static results JSON behind the publication gate.

`scripts/build_benchmark.py` builds `data/benchmark/prelim_g16.json` offline from stored inputs; this module only
reads it. `load_benchmark()` is the one place that decides whether `/benchmark` may show numbers:

- the results file exists, parses and has the expected schema;
- the point-in-time check passed on every row that used an NBS run (`violations == 0`);
- `data/reconciliation_audit.md` holds at least 3 city-days marked `Verdict: PASS` whose official CLI high equals the
  high in the results (BENCH-5).

Anything else → "In progress" with the reasons, and no numbers (fail closed).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parent.parent.parent
BENCHMARK_PATH = REPO_DIR / "data" / "benchmark" / "prelim_g16.json"
AUDIT_PATH = REPO_DIR / "data" / "reconciliation_audit.md"
SCHEMA = "called-it/benchmark-prelim/1"
TITLE = "Preliminary benchmark (G = 16 dates, Dec 1–16, 2026)"
MIN_AUDITED = 3

_AUDIT_HEADING = re.compile(r"^###\s+(K[A-Z]{3})\s+(\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE)
_VERDICT = re.compile(r"^-\s*Verdict:\s*(PASS|FAIL)\b", re.MULTILINE | re.IGNORECASE)
_CLI_HIGH = re.compile(r"^-\s*Official CLI high:\s*(-?\d+)", re.MULTILINE)


@dataclass(frozen=True)
class AuditEntry:
    """One hand-verified city-day from the audit file."""

    station: str
    date: str
    passed: bool
    cli_high_f: int | None


@dataclass
class BenchmarkPage:
    """What `/benchmark` renders: results only when `published`, otherwise the reasons it is still in progress."""

    published: bool
    title: str = TITLE
    reasons: list[str] = field(default_factory=list)
    doc: dict[str, Any] | None = None
    audited: list[AuditEntry] = field(default_factory=list)

    @property
    def audited_ok(self) -> list[AuditEntry]:
        """Audit entries that passed and match the results."""
        return [entry for entry in self.audited if entry.passed]


def parse_audit(text: str) -> list[AuditEntry]:
    """City-day sections (`### KNYC 2026-12-04`) with their verdict and official CLI high."""
    entries = []
    headings = list(_AUDIT_HEADING.finditer(text))
    for i, heading in enumerate(headings):
        end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        body = text[heading.end():end]
        verdict = _VERDICT.search(body)
        high = _CLI_HIGH.search(body)
        entries.append(AuditEntry(station=heading.group(1), date=heading.group(2),
                                  passed=bool(verdict and verdict.group(1).upper() == "PASS"),
                                  cli_high_f=int(high.group(1)) if high else None))
    return entries


def _matches(entry: AuditEntry, rows: dict[tuple[str, str], dict[str, Any]]) -> bool:
    row = rows.get((entry.station, entry.date))
    return bool(entry.passed and row is not None and entry.cli_high_f is not None
                and row.get("observed_high_f") == entry.cli_high_f)


def _point_in_time_ok(doc: dict[str, Any]) -> bool:
    pit = doc.get("point_in_time") or {}
    nbs_rows = [row for row in doc.get("rows", []) if row.get("nbs_run_utc")]
    return (pit.get("violations") == 0 and pit.get("rows_checked") == len(nbs_rows)
            and all(row.get("point_in_time_ok") is True for row in nbs_rows))


def load_benchmark(path: Path = BENCHMARK_PATH, audit_path: Path = AUDIT_PATH) -> BenchmarkPage:
    """Read the results and the audit and apply the publication gate (never raises; fails closed)."""
    reasons: list[str] = []
    doc: dict[str, Any] | None = None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and loaded.get("schema") == SCHEMA and isinstance(loaded.get("rows"), list):
            doc = loaded
        else:
            reasons.append("The results file is not in the expected format.")
    except FileNotFoundError:
        reasons.append("The results haven't been built yet.")
    except (OSError, ValueError):
        reasons.append("The results file can't be read.")

    if doc is not None and not _point_in_time_ok(doc):
        reasons.append("The point-in-time check didn't pass on every row.")

    audited: list[AuditEntry] = []
    try:
        audited = parse_audit(audit_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        reasons.append("The hand audit of 3 city-days isn't committed yet.")
    except (OSError, ValueError):
        reasons.append("The hand audit can't be read.")
    if doc is not None and audited:
        rows = {(row.get("station"), row.get("date")): row for row in doc["rows"]}
        audited = [AuditEntry(e.station, e.date, _matches(e, rows), e.cli_high_f) for e in audited]
    if (doc is not None or audited) and sum(e.passed for e in audited) < MIN_AUDITED:
        reasons.append(f"Fewer than {MIN_AUDITED} hand-verified city-days match the results.")

    published = doc is not None and not reasons
    return BenchmarkPage(published=published, reasons=reasons, doc=doc if published else None, audited=audited)


def arm_grid(doc: dict[str, Any]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Arms grouped by (row, column) for the 2 × 2 table: rows `no_info`/`info`, columns `models`/`baselines`."""
    grid: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for arm in doc.get("arms", []):
        grid.setdefault((arm.get("row", ""), arm.get("column", "")), []).append(arm)
    return grid

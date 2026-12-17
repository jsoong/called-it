"""Build or check the Blind Replay v1 data: `data/replay/blind_replay_v1.json` + `docs/replay_v1_handcheck.md`.

SPEC §5.10, T03. Three settled Dec 14–16, 2026 daily highs at KNYC/KMDW, from IEM fixtures in `tests/fixtures/iem/`:

- anchor `x̂` = the NBM MOS (`NBS`) daytime max (`txn` on the 00Z row after the date) from the latest run at or
  before 07:00 UTC on the target date (issued ≥ 6 h before 13:00 UTC; point in time, no lookahead);
- `T` per SPEC §5.4 with the Normal reference `P = 1 − Φ((T − 0.5 − x̂) / σ_floor)` (SPEC §5.3 step 6);
- settled high = IEM CLI JSON `high`, final product only (issued at/after the local midnight ending the day),
  cross-checked against the raw CLI bulletin's `MAXIMUM` line;
- keep the first 3-item combination (date order, then KNYC before KMDW) that covers the low/mid/high bands and both
  stations. The rule never looks at outcomes.

Usage (from the repo root, with the project interpreter):
    python scripts/build_replay_v1.py            # build JSON + hand-check doc from the fixtures (offline)
    python scripts/build_replay_v1.py --fetch    # refresh the IEM fixtures first (network: read-only GETs)
    python scripts/build_replay_v1.py --check    # validate the committed JSON offline; exit 1 on any problem
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app.core.reference import continuity_for, p_ref, sigma_floor_for  # noqa: E402
from app.core.thresholds import (  # noqa: E402
    BAND_CYCLE,
    BAND_TARGETS,
    ThresholdPick,
    band_for,
    is_valid_probability,
    pick_threshold,
    question_slot,
)
from app.data import iem  # noqa: E402
from app.timeutil import iso_utc, next_local_midnight_utc  # noqa: E402

FIXTURES_DIR = REPO / "tests" / "fixtures" / "iem"
OUTPUT_PATH = REPO / "data" / "replay" / "blind_replay_v1.json"
HANDCHECK_PATH = REPO / "docs" / "replay_v1_handcheck.md"

VERSION = "v1"
BADGE = "Dec 14–16 settled NWS highs; NBM MOS"
TARGET_DATES: tuple[date, ...] = (date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16))
KIND = "daily_high"
ITEM_COUNT = 3
P_REF_TOLERANCE = 1e-9
CLI_KEEP_FROM = date(2026, 12, 10)  # trimmed CLI fixture keeps Dec 10–16 rows
FETCH_RUN_HOURS = (0, 6, 12)  # NBS runs saved per target date: the pick (06Z) plus one earlier and one later run
USER_AGENT = "called-it-replay-builder/1.0"


@dataclass(frozen=True)
class Station:
    """A replay station: ICAO id, display names, zone and the question code whose band slot it uses."""

    id: str
    city: str
    name: str
    tz: str
    code: str


STATIONS: dict[str, Station] = {
    "KNYC": Station("KNYC", "New York", "Central Park", "America/New_York", "D1"),
    "KMDW": Station("KMDW", "Chicago", "Midway", "America/Chicago", "D2"),
}

# Item fields (SPEC §5.10 names first). Only VISIBLE_BEFORE_ANSWER may be rendered before the player answers.
REQUIRED_ITEM_KEYS = (
    "id", "station", "city", "nbm_f", "nbm_run_label", "threshold_f", "p_ref", "sigma_floor", "observed_high_f",
    "outcome", "date", "cli_product", "sources",
)
VISIBLE_BEFORE_ANSWER = ("id", "station", "city", "station_name", "nbm_f", "nbm_run_label", "threshold_f")
HIDDEN_UNTIL_ANSWER = (
    "date", "p_ref", "band", "observed_high_f", "observed_high_time", "outcome", "nbm_run_utc", "cli_product",
    "cli_product_utc", "sources",
)


# ------------------------------------------------------------------------------------------------ fixture loading
@dataclass(frozen=True)
class Fixtures:
    """Parsed IEM fixtures plus the raw rows (for the hand-check doc)."""

    nbs_rows: list[iem.NbsRow]
    nbs_raw: list[dict[str, Any]]
    cli_rows: list[iem.CliRow]
    cli_raw: list[dict[str, Any]]
    cli_text: dict[str, str]  # product id → raw bulletin excerpt


def load_fixtures(fixtures_dir: Path = FIXTURES_DIR) -> Fixtures:
    """Read every `nbs_*.json`, `cli_*.json` and `cli_text_*.txt` under `fixtures_dir`."""
    nbs_rows: list[iem.NbsRow] = []
    nbs_raw: list[dict[str, Any]] = []
    for path in sorted(fixtures_dir.glob("nbs_*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        nbs_rows.extend(iem.parse_nbs_payload(payload))
        nbs_raw.extend(row for row in payload.get("data") or [] if row.get("model") == "NBS")
    cli_rows: list[iem.CliRow] = []
    cli_raw: list[dict[str, Any]] = []
    for path in sorted(fixtures_dir.glob("cli_K*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        cli_rows.extend(iem.parse_cli_payload(payload))
        cli_raw.extend(payload.get("results") or [])
    cli_text = {
        path.stem.removeprefix("cli_text_"): path.read_text(encoding="utf-8")
        for path in sorted(fixtures_dir.glob("cli_text_*.txt"))
    }
    return Fixtures(nbs_rows, nbs_raw, cli_rows, cli_raw, cli_text)


# ------------------------------------------------------------------------------------------------------ candidates
@dataclass(frozen=True)
class Candidate:
    """One city-day, fully derived from fixtures. `problem` is set (and the rest may be partial) when it can't be used."""

    station: Station
    target: date
    slot: int
    band: str
    run_utc: datetime | None = None
    runs_seen: tuple[datetime, ...] = ()
    nbs: iem.NbsRow | None = None
    pick: ThresholdPick | None = None
    cli: iem.CliRow | None = None
    observed_high_f: int | None = None
    cli_text: iem.CliText | None = None
    problem: str | None = None

    @property
    def anchor_f(self) -> float:
        assert self.nbs is not None and self.nbs.txn_f is not None
        return self.nbs.txn_f

    @property
    def outcome(self) -> int:
        assert self.pick is not None and self.observed_high_f is not None
        return int(self.observed_high_f >= self.pick.threshold_f)


def baseline(station: str, anchor_f: float, threshold_f: int) -> float:
    """Normal-form `P_ref` for a daily high (SPEC §5.3 step 6), via T02's single entry point."""
    return p_ref(
        anchor_f, threshold_f, sigma_floor_f=sigma_floor_for(station, KIND), continuity=continuity_for(KIND)
    ).p_ref


def build_candidate(fx: Fixtures, station: Station, target: date) -> Candidate:
    """Derive one city-day: point-in-time NBS run, anchor, band, threshold, settled high, bulletin cross-check."""
    slot = question_slot(station.code)
    cand = Candidate(station=station, target=target, slot=slot, band=band_for(target, slot))
    runs = tuple(sorted({row.runtime_utc for row in fx.nbs_rows if row.station == station.id}))
    run = iem.select_replay_run(runs, target)
    cand = _replace(cand, runs_seen=tuple(r for r in runs if r.date() == target), run_utc=run)
    if run is None:
        return _replace(cand, problem="no NBS run at/before the 07:00 UTC cutoff in the fixtures")
    nbs = iem.nbs_daytime_max(fx.nbs_rows, station.id, run, target)
    if nbs is None:
        return _replace(cand, problem=f"no NBS txn row for run {iso_utc(run)}")
    cand = _replace(cand, nbs=nbs)
    anchor = cand.anchor_f
    pick = pick_threshold(anchor, cand.band, lambda t: baseline(station.id, anchor, t))
    if pick is None:
        return _replace(cand, problem="no valid threshold in [0.15, 0.85]")
    cand = _replace(cand, pick=pick)
    cli = iem.find_cli_row(fx.cli_rows, station.id, target)
    if cli is None:
        return _replace(cand, problem="no CLI row")
    high = iem.settled_high(cli, station.tz)
    cand = _replace(cand, cli=cli, observed_high_f=high)
    if high is None:
        return _replace(cand, problem="CLI row is not final or has no high")
    text = fx.cli_text.get(cli.product)
    if text is None:
        return _replace(cand, problem=f"no CLI bulletin fixture for {cli.product}")
    parsed = iem.parse_cli_text(text)
    cand = _replace(cand, cli_text=parsed)
    if parsed.summary_date != target or parsed.maximum_f != high:
        return _replace(
            cand,
            problem=f"CLI bulletin says {parsed.summary_date} MAXIMUM {parsed.maximum_f}, JSON says {target} {high}",
        )
    return cand


def _replace(cand: Candidate, **changes: Any) -> Candidate:
    return replace(cand, **changes)


def build_candidates(fx: Fixtures) -> list[Candidate]:
    """All 6 city-days in (date, slot) order."""
    stations = sorted(STATIONS.values(), key=lambda s: question_slot(s.code))
    return [build_candidate(fx, station, target) for target in TARGET_DATES for station in stations]


def select_items(candidates: Sequence[Candidate]) -> list[Candidate]:
    """First 3-combination (input order) of usable candidates covering every band and every station. Outcome-blind.

    Raises `ValueError` when no combination qualifies (the build fails closed).
    """
    usable = [c for c in candidates if c.problem is None]
    for combo in itertools.combinations(usable, ITEM_COUNT):
        if {c.band for c in combo} == set(BAND_CYCLE) and {c.station.id for c in combo} == set(STATIONS):
            return list(combo)
    raise ValueError("no 3 usable city-days cover low/mid/high and both stations")


# -------------------------------------------------------------------------------------------------------- document
def _whole(value: float) -> int | float:
    return int(value) if float(value).is_integer() else value


def run_label(run_utc: datetime) -> str:
    """Display label for an NBM run, e.g. `run 06Z` (SPEC §5.2)."""
    return f"run {run_utc.astimezone(UTC):%H}Z"


def item_dict(cand: Candidate, index: int) -> dict[str, Any]:
    """The JSON item for a selected candidate (SPEC §5.10 fields plus audit fields)."""
    assert cand.problem is None and cand.pick and cand.cli and cand.nbs and cand.run_utc
    st = cand.station
    return {
        "id": f"{VERSION}-{index}",
        "station": st.id,
        "city": st.city,
        "station_name": st.name,
        "nbm_f": _whole(cand.anchor_f),
        "nbm_run_label": run_label(cand.run_utc),
        "threshold_f": cand.pick.threshold_f,
        "p_ref": cand.pick.p_ref,
        "sigma_floor": sigma_floor_for(st.id, KIND),
        "continuity": continuity_for(KIND),
        "band": cand.band,
        "observed_high_f": cand.observed_high_f,
        "observed_high_time": cand.cli.high_time,
        "outcome": cand.outcome,
        "date": cand.target.isoformat(),
        "nbm_run_utc": iso_utc(cand.run_utc),
        "nbs_xnd_f": cand.nbs.xnd_f,
        "cli_product": cand.cli.product,
        "cli_product_utc": iso_utc(cand.cli.product_ts_utc),
        "sources": item_sources(st.id, cand.target, cand.run_utc, cand.cli.product),
    }


def item_sources(station: str, target: date, run_utc: datetime, product: str) -> dict[str, str]:
    """URLs a person can open to see the raw numbers behind an item."""
    return {
        "nbm_mos": iem.nbs_mos_url([station], run_utc),
        "cli_json": iem.cli_json_url(station, target.year),
        "cli_text": iem.nwstext_url(product),
    }


def build_document(fx: Fixtures) -> tuple[dict[str, Any], list[Candidate]]:
    """The whole replay document (deterministic: same fixtures → same bytes) and every candidate considered."""
    candidates = build_candidates(fx)
    chosen = select_items(candidates)
    doc = {
        "version": VERSION,
        "badge": BADGE,
        "about": (
            "Three settled daily highs from Dec 14–16, 2026. You see the morning NBM forecast and the question; "
            "the date, the baseline and the official high stay hidden until you answer."
        ),
        "method": {
            "baseline": "Normal around the NBM MOS daytime max: P = 1 − Φ((T − 0.5 − NBM) / σ_floor)",
            "anchor": "IEM NBS MOS txn (daytime max, 00Z row) from the latest run at or before 07:00 UTC that day",
            "settlement": "IEM CLI daily high (°F), final bulletin only (issued after local midnight)",
            "threshold": "SPEC §5.4: band by date and slot (KNYC = D1, KMDW = D2), valid 15–85%, closest to "
                         "the band target, ties to the lower T",
            "selection": "first 3 city-days (date order, KNYC before KMDW) covering low/mid/high and both "
                         "stations; outcomes are never used to choose",
            "raw_sims": False,
        },
        "visible_before_answer": list(VISIBLE_BEFORE_ANSWER),
        "items": [item_dict(cand, i) for i, cand in enumerate(chosen, start=1)],
    }
    return doc, candidates


def dump_json(doc: dict[str, Any]) -> str:
    """Stable JSON text (UTF-8, 2-space indent, trailing newline)."""
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


# ----------------------------------------------------------------------------------------------------------- check
def check_document(doc: Any, fx: Fixtures, handcheck_text: str | None = None) -> list[str]:
    """Every problem with a replay document, checked offline against the fixtures. Empty list = valid."""
    problems: list[str] = []
    if not isinstance(doc, dict):
        return ["document is not a JSON object"]
    if doc.get("version") != VERSION:
        problems.append(f"version must be {VERSION!r}")
    if doc.get("badge") != BADGE:
        problems.append(f"badge must be {BADGE!r}")
    visible = doc.get("visible_before_answer")
    if not isinstance(visible, list) or not visible:
        problems.append("visible_before_answer must be a non-empty list")
    else:
        leaked = sorted(set(visible) & set(HIDDEN_UNTIL_ANSWER))
        if leaked:
            problems.append(f"visible_before_answer exposes hidden fields: {leaked}")
        unknown = sorted(set(visible) - set(VISIBLE_BEFORE_ANSWER))
        if unknown:
            problems.append(f"visible_before_answer has fields not allowed before answering: {unknown}")
    items = doc.get("items")
    if not isinstance(items, list) or len(items) != ITEM_COUNT:
        return problems + [f"items must be a list of {ITEM_COUNT}"]

    for item in items:
        problems.extend(check_item(item, fx))
    if problems:
        return problems

    if len({i["id"] for i in items}) != ITEM_COUNT:
        problems.append("item ids must be unique")
    if len({(i["station"], i["date"]) for i in items}) != ITEM_COUNT:
        problems.append("items must be different city-days")
    if {i["band"] for i in items} != set(BAND_CYCLE):
        problems.append("items must cover the low, mid and high bands")
    if {i["station"] for i in items} != set(STATIONS):
        problems.append("items must include both KNYC and KMDW")

    try:
        rebuilt, _ = build_document(fx)
    except ValueError as exc:
        problems.append(f"fixtures no longer build: {exc}")
    else:
        if rebuilt != doc:
            problems.append("JSON differs from a fresh build from the fixtures (rerun scripts/build_replay_v1.py)")

    if handcheck_text is None:
        problems.append(f"hand-check doc missing: {HANDCHECK_PATH.relative_to(REPO).as_posix()}")
    else:
        for item in items:
            for needle in (item["cli_product"], item["sources"]["nbm_mos"], f"T = {item['threshold_f']}"):
                if needle not in handcheck_text:
                    problems.append(f"{item['id']}: hand-check doc does not mention {needle!r}")
    return problems


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def check_item(item: Any, fx: Fixtures) -> list[str]:
    """Problems with one item: schema, recomputed math, and agreement with the NBS and CLI fixtures."""
    if not isinstance(item, dict):
        return ["item is not a JSON object"]
    label = str(item.get("id", "?"))
    missing = [k for k in REQUIRED_ITEM_KEYS + HIDDEN_UNTIL_ANSWER + VISIBLE_BEFORE_ANSWER if k not in item]
    if missing:
        return [f"{label}: missing keys {sorted(set(missing))}"]
    station = STATIONS.get(item["station"])
    if station is None:
        return [f"{label}: unknown station {item['station']!r}"]
    out: list[str] = []
    if (item["city"], item["station_name"]) != (station.city, station.name):
        out.append(f"{label}: city/station_name must be {station.city!r}/{station.name!r}")
    if not (_is_num(item["nbm_f"]) and _is_int(item["threshold_f"]) and _is_num(item["p_ref"])):
        return out + [f"{label}: nbm_f/p_ref must be numbers and threshold_f an integer"]
    if not (_is_int(item["observed_high_f"]) and item["outcome"] in (0, 1) and _is_int(item["outcome"])):
        return out + [f"{label}: observed_high_f must be an integer and outcome 0 or 1"]
    try:
        target = date.fromisoformat(item["date"])
    except (TypeError, ValueError):
        return out + [f"{label}: date must be YYYY-MM-DD"]
    if target not in TARGET_DATES:
        out.append(f"{label}: date {target} is outside Dec 14–16, 2026")

    sigma = sigma_floor_for(station.id, KIND)
    if item["sigma_floor"] != sigma or item["continuity"] != continuity_for(KIND):
        out.append(f"{label}: sigma_floor/continuity must be {sigma}/{continuity_for(KIND)}")
    expected_p = baseline(station.id, float(item["nbm_f"]), item["threshold_f"])
    if abs(expected_p - item["p_ref"]) > P_REF_TOLERANCE:
        out.append(f"{label}: p_ref {item['p_ref']} != recomputed {expected_p}")
    if not is_valid_probability(item["p_ref"]):
        out.append(f"{label}: p_ref {item['p_ref']:.4f} outside [0.15, 0.85]")
    band = band_for(target, question_slot(station.code))
    if item["band"] != band:
        out.append(f"{label}: band {item['band']!r} != {band!r} for {target} slot {station.code}")
    pick = pick_threshold(float(item["nbm_f"]), band, lambda t: baseline(station.id, float(item["nbm_f"]), t))
    if pick is None or pick.threshold_f != item["threshold_f"]:
        out.append(f"{label}: threshold {item['threshold_f']} is not the §5.4 pick ({pick and pick.threshold_f})")

    runs = {row.runtime_utc for row in fx.nbs_rows if row.station == station.id}
    run = iem.select_replay_run(runs, target)
    if run is None or item["nbm_run_utc"] != iso_utc(run) or item["nbm_run_label"] != run_label(run):
        out.append(f"{label}: NBM run must be the point-in-time run {run and iso_utc(run)}")
    else:
        nbs = iem.nbs_daytime_max(fx.nbs_rows, station.id, run, target)
        if nbs is None or nbs.txn_f != float(item["nbm_f"]):
            out.append(f"{label}: nbm_f {item['nbm_f']} != NBS fixture txn {nbs and nbs.txn_f}")

    cli = iem.find_cli_row(fx.cli_rows, station.id, target)
    if cli is None:
        return out + [f"{label}: no CLI fixture row for {station.id} {target}"]
    if not iem.is_final_cli(cli, station.tz):
        out.append(f"{label}: CLI product {cli.product} was issued before local midnight (not final)")
    if item["cli_product"] != cli.product or item["cli_product_utc"] != iso_utc(cli.product_ts_utc):
        out.append(f"{label}: cli_product must be {cli.product}")
    if item["observed_high_f"] != cli.high_f:
        out.append(f"{label}: observed_high_f {item['observed_high_f']} != CLI fixture high {cli.high_f}")
    if item["outcome"] != int(item["observed_high_f"] >= item["threshold_f"]):
        out.append(f"{label}: outcome must be 1[observed_high_f ≥ threshold_f]")
    text = fx.cli_text.get(cli.product)
    parsed = iem.parse_cli_text(text) if text is not None else None
    if parsed is None or parsed.maximum_f != cli.high_f or parsed.summary_date != target:
        out.append(f"{label}: CLI bulletin {cli.product} does not confirm {target} high {cli.high_f}")
    if run is not None and item["sources"] != item_sources(station.id, target, run, cli.product):
        out.append(f"{label}: sources must point at the NBS run, CLI JSON and CLI bulletin")
    return out


# ------------------------------------------------------------------------------------------------- hand-check doc
def _fmt_p(p: float) -> str:
    return f"{p:.4f} ({round(p * 100)}%)"


def render_handcheck(doc: dict[str, Any], candidates: Sequence[Candidate], fx: Fixtures) -> str:
    """Markdown that lets a person verify every item by eye: raw rows, URLs, the arithmetic and the selection."""
    lines: list[str] = [
        "# Blind Replay v1 — hand check",
        "",
        "Generated by `scripts/build_replay_v1.py` from the IEM fixtures in `tests/fixtures/iem/` (fetched",
        "2026-12-17). Do not edit by hand: rerun the script. `--check` recomputes everything below offline.",
        "",
        f"Badge: **{doc['badge']}**. Baseline (SPEC §5.3 step 6): `P_ref = 1 − Φ((T − c − x̂) / σ_floor)` with",
        "`c = 0.5` (the CLI high is a whole °F), `σ_floor = 2.5 °F` (KNYC and KMDW priors, SPEC §5.1) and",
        "`x̂` = the NBS daytime max. No raw-sims line in v1.",
        "",
        "## How to verify an item in 3 steps",
        "",
        "1. Open the **NBM MOS** URL, find the row with `ftime_utc` = 00Z the day after the date: its `txn` is `x̂`",
        "   (the NBS max for the 12Z–06Z window per the NBM text card; the 12Z `txn` is the overnight low).",
        "2. Check the arithmetic: `z = (T − 0.5 − x̂) / 2.5`, `P_ref = 1 − Φ(z)` (any normal table).",
        "3. Open the **CLI bulletin** URL: `MAXIMUM` under `TEMPERATURE (F) / YESTERDAY` is the official high;",
        "   the CLI JSON row has the same `high` and `product`. Outcome = 1 if high ≥ T.",
        "",
        "## Summary",
        "",
        "| # | Station | Date | NBM `x̂` (run) | Band | T | `P_ref` | Official high | Outcome | Baseline Brier |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for item in doc["items"]:
        brier = (item["p_ref"] - item["outcome"]) ** 2
        lines.append(
            f"| {item['id']} | {item['station']} ({item['station_name']}) | {item['date']} | "
            f"{item['nbm_f']}°F ({item['nbm_run_label']}) | {item['band']} | {item['threshold_f']}°F | "
            f"{_fmt_p(item['p_ref'])} | {item['observed_high_f']}°F | {item['outcome']} | {brier:.4f} |"
        )
    lines += ["", "Pre-answer fields (the only ones a page may show before the answer): "
              + ", ".join(f"`{k}`" for k in doc["visible_before_answer"]) + ".", ""]

    by_key = {(c.station.id, c.target): c for c in candidates}
    for item in doc["items"]:
        cand = by_key[(item["station"], date.fromisoformat(item["date"]))]
        lines += _item_section(item, cand, fx)

    lines += [
        "## Selection (all 6 city-days)",
        "",
        "Band = `[\"mid\", \"high\", \"low\"][(date.toordinal() + slot) % 3]`, slot KNYC (D1) = 0, KMDW (D2) = 1.",
        "Rule: the first 3-item combination in this table's order that covers low, mid and high and both stations.",
        "It never looks at the outcome column.",
        "",
        "| Station | Date | Run | `x̂` | Band | T | `P_ref` | High | Outcome | Used |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    chosen = {(i["station"], i["date"]) for i in doc["items"]}
    for cand in candidates:
        if cand.problem:
            lines.append(f"| {cand.station.id} | {cand.target} | – | – | {cand.band} | – | – | – | – | "
                         f"no: {cand.problem} |")
            continue
        assert cand.pick and cand.run_utc
        used = "yes" if (cand.station.id, cand.target.isoformat()) in chosen else "no"
        lines.append(
            f"| {cand.station.id} | {cand.target} | {run_label(cand.run_utc)} | {_whole(cand.anchor_f)}°F | "
            f"{cand.band} | {cand.pick.threshold_f}°F | {_fmt_p(cand.pick.p_ref)} | {cand.observed_high_f}°F | "
            f"{cand.outcome} | {used} |"
        )
    times = "; ".join(
        f"{c.station.id} {c.target:%b %d} {c.cli.high_time}" for c in candidates if c.cli and c.cli.high_time
    )
    lines += [
        "",
        "## Caveats",
        "",
        "- The NBS max covers the daytime window; the CLI high covers the whole local-standard-time day. On warm",
        "  nights the official high can come after dark or just after midnight. Times of the official highs",
        f"  (local standard time): {times}. That is the real target players forecast, so the replay keeps it.",
        "- IEM stores NBS runs at 00/06/12/18Z. The 06Z run is the latest at or before 07:00 UTC; it reaches users",
        "  about an hour later, still hours before the daytime max window opens.",
        "",
    ]
    return "\n".join(lines)


def _item_section(item: dict[str, Any], cand: Candidate, fx: Fixtures) -> list[str]:
    assert cand.pick and cand.cli and cand.nbs and cand.run_utc
    st = cand.station
    target = cand.target
    x = cand.anchor_f
    sigma = item["sigma_floor"]
    c = item["continuity"]
    ordinal = target.toordinal()
    nbs_raw = next(
        r for r in fx.nbs_raw
        if r["station"] == st.id and r["runtime_utc"].startswith(cand.run_utc.strftime("%Y-%m-%dT%H:%M"))
        and r["ftime_utc"].startswith(iem.daytime_max_ftime_utc(target).strftime("%Y-%m-%dT%H:%M"))
    )
    cli_raw = next(r for r in fx.cli_raw if r["station"] == st.id and r["valid"] == target.isoformat())
    nbs_show = {k: nbs_raw.get(k) for k in ("model", "station", "runtime_utc", "ftime_utc", "tmp", "txn", "xnd")}
    cli_show = {k: cli_raw.get(k) for k in ("station", "valid", "high", "high_time", "product")}
    max_line = next(
        (ln.strip() for ln in fx.cli_text[cand.cli.product].splitlines() if ln.strip().startswith("MAXIMUM")), "?"
    )
    midnight = next_local_midnight_utc(target, st.tz)
    runs = ", ".join(f"{r:%H}Z" for r in cand.runs_seen)
    lines = [
        f"## {item['id']} — {st.city} ({st.id}, {st.name}), {target:%a %b %d, %Y}",
        "",
        f"Shown before answering: **{st.name}, {st.city} · NBM {item['nbm_f']}°F ({item['nbm_run_label']}) · "
        f"official high ≥ {item['threshold_f']}°F?**",
        "",
        f"1. **NBS row** (run {cand.run_utc:%Y-%m-%d %H}Z; runs in the fixture for this date: {runs}; cutoff "
        f"{iem.replay_run_cutoff_utc(target):%H:%M}Z → {cand.run_utc:%H}Z):",
        f"   `{json.dumps(nbs_show)}`",
        f"   <{item['sources']['nbm_mos']}>",
        f"   → `x̂ = {_whole(x)}°F` (NBM spread `xnd` = {cand.nbs.xnd_f}°F, not used).",
        f"2. **Band:** `{target}.toordinal() = {ordinal}`, slot {cand.slot} ({st.code}) → "
        f"`({ordinal} + {cand.slot}) % 3 = {(ordinal + cand.slot) % 3}` → **{cand.band}** "
        f"(target {BAND_TARGETS[cand.band]:.2f}).",
        f"3. **Thresholds** `T ∈ [⌊x̂⌋ − 2, ⌈x̂⌉ + 3]`, `P_ref(T) = 1 − Φ((T − {c} − {_whole(x)}) / {sigma})`:",
        "",
        "   | T | z | P_ref | valid | distance to target |",
        "   |---|---|---|---|---|",
    ]
    for opt in cand.pick.options:
        z = (opt.threshold_f - c - x) / sigma
        mark = " **← pick**" if opt.threshold_f == cand.pick.threshold_f else ""
        lines.append(
            f"   | {opt.threshold_f} | {z:+.2f} | {opt.p_ref:.4f} | {'yes' if opt.valid else 'no'} | "
            f"{abs(opt.p_ref - cand.pick.target_p):.4f}{mark} |"
        )
    brier = (item["p_ref"] - item["outcome"]) ** 2
    best = round(abs(cand.pick.p_ref - cand.pick.target_p), 9)
    tied = [o.threshold_f for o in cand.pick.options
            if o.valid and o.threshold_f != cand.pick.threshold_f and round(abs(o.p_ref - cand.pick.target_p), 9) == best]
    tie_note = f" (tie with T = {', '.join(map(str, tied))} → lower T)" if tied else ""
    lines += [
        "",
        f"   **T = {item['threshold_f']}°F**, `P_ref` = {_fmt_p(item['p_ref'])}{tie_note}.",
        f"4. **CLI row:** `{json.dumps(cli_show)}`",
        f"   <{item['sources']['cli_json']}>",
        f"   Product issued {cand.cli.product_ts_utc:%Y-%m-%d %H:%M}Z ≥ local midnight "
        f"{midnight:%Y-%m-%d %H:%M}Z → final.",
        f"   Bulletin <{item['sources']['cli_text']}>: `{max_line}`.",
        f"5. **Outcome:** {item['observed_high_f']} ≥ {item['threshold_f']}? "
        f"{'Yes → 1' if item['outcome'] else 'No → 0'}. Baseline Brier = ({item['p_ref']:.4f} − "
        f"{item['outcome']})² = {brier:.4f}.",
        "",
    ]
    return lines


# ----------------------------------------------------------------------------------------------------------- fetch
def trim_cli_payload(payload: dict[str, Any], url: str, fetched: datetime) -> dict[str, Any]:
    """Keep the Dec 10–16 rows of an IEM CLI payload, with provenance."""
    keep = [
        r for r in payload.get("results") or []
        if CLI_KEEP_FROM.isoformat() <= str(r.get("valid")) <= TARGET_DATES[-1].isoformat()
    ]
    return {
        "_fixture": {"url": url, "fetched_utc": iso_utc(fetched), "trimmed": "results kept for Dec 10–16 only"},
        "results": keep,
        "generated_at": payload.get("generated_at"),
    }


NBS_KEEP_FIELDS = ("model", "station", "runtime", "ftime", "runtime_utc", "ftime_utc", "tmp", "dpt", "n_x", "txn",
                   "xnd")


def trim_nbs_payload(payload: dict[str, Any], url: str, fetched: datetime, target: date) -> dict[str, Any]:
    """Keep the fields we use and the rows up to 12Z the day after `target`, with provenance."""
    last = (iem.daytime_max_ftime_utc(target) + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M")
    rows = [
        {k: r.get(k) for k in NBS_KEEP_FIELDS}
        for r in payload.get("data") or []
        if str(r.get("ftime_utc", ""))[:16] <= last
    ]
    fields = [f for f in (payload.get("schema") or {}).get("fields", []) if f.get("name") in NBS_KEEP_FIELDS]
    return {
        "_fixture": {"url": url, "fetched_utc": iso_utc(fetched),
                     "trimmed": f"fields {list(NBS_KEEP_FIELDS)}; rows with ftime_utc <= {last}"},
        "schema": {"fields": fields},
        "data": rows,
    }


def trim_cli_text(text: str) -> str:
    """CLI bulletin from its header through the TEMPERATURE section (stops before PRECIPITATION)."""
    end = text.find("PRECIPITATION (IN)")
    excerpt = text if end < 0 else text[:end]
    return "\n".join(line.rstrip() for line in excerpt.splitlines()).rstrip() + "\n"


def fetch_fixtures(fixtures_dir: Path = FIXTURES_DIR) -> None:
    """Refresh the IEM fixtures (read-only GETs). Network is optional: the build itself only reads fixtures."""
    import httpx

    fixtures_dir.mkdir(parents=True, exist_ok=True)
    timeout = httpx.Timeout(20.0, connect=5.0)
    with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        def get(url: str) -> httpx.Response:
            response = client.get(url)
            response.raise_for_status()
            return response

        for station in STATIONS:
            url = iem.cli_json_url(station, 2026)
            payload = trim_cli_payload(get(url).json(), url, datetime.now(UTC))
            _write_json(fixtures_dir / f"cli_{station}_2026.json", payload)
            for row in iem.parse_cli_payload(payload):
                if row.valid in TARGET_DATES:
                    text = trim_cli_text(get(iem.nwstext_url(row.product)).text)
                    (fixtures_dir / f"cli_text_{row.product}.txt").write_text(text, encoding="utf-8", newline="\n")
        for target in TARGET_DATES:
            for hour in FETCH_RUN_HOURS:
                run = datetime(target.year, target.month, target.day, hour, tzinfo=UTC)
                url = iem.nbs_mos_url(list(STATIONS), run)
                payload = trim_nbs_payload(get(url).json(), url, datetime.now(UTC), target)
                _write_json(fixtures_dir / f"nbs_{run:%Y-%m-%dT%H}Z.json", payload)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


# ------------------------------------------------------------------------------------------------------------ main
def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Returns the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate the committed JSON offline")
    mode.add_argument("--fetch", action="store_true", help="refresh IEM fixtures from the network, then build")
    parser.add_argument("--fixtures", type=Path, default=FIXTURES_DIR)
    parser.add_argument("--output", type=Path, default=OUTPUT_PATH)
    parser.add_argument("--handcheck", type=Path, default=HANDCHECK_PATH)
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # °/≥ on a cp1252 console must never crash the gate

    if args.check:
        try:
            doc = json.loads(args.output.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"FAIL: cannot read {args.output}: {exc}")
            return 1
        handcheck = args.handcheck.read_text(encoding="utf-8") if args.handcheck.exists() else None
        problems = check_document(doc, load_fixtures(args.fixtures), handcheck)
        for problem in problems:
            print(f"FAIL: {problem}")
        if problems:
            return 1
        print(f"OK: {args.output.name} — {len(doc['items'])} items valid against the IEM fixtures")
        return 0

    if args.fetch:
        fetch_fixtures(args.fixtures)
    fx = load_fixtures(args.fixtures)
    doc, candidates = build_document(fx)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(dump_json(doc), encoding="utf-8", newline="\n")
    args.handcheck.parent.mkdir(parents=True, exist_ok=True)
    args.handcheck.write_text(render_handcheck(doc, candidates, fx), encoding="utf-8", newline="\n")
    for item in doc["items"]:
        print(f"{item['id']}: {item['station']} {item['date']} NBM {item['nbm_f']}°F T={item['threshold_f']} "
              f"p_ref={item['p_ref']:.3f} ({item['band']}) high={item['observed_high_f']} outcome={item['outcome']}")
    print(f"wrote {args.output} and {args.handcheck}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

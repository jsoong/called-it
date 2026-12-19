"""Preliminary benchmark (T20, BENCH-1…BENCH-6): G = 16 dates (Dec 1–16, 2026) × KNYC, KMDW, KMIA, KLAX.

Design (pre-registered): `docs/benchmark_preregistration.md`. Math: `app/core/benchmark.py`.

    python scripts/build_benchmark.py --fetch    # live read-only GETs (IEM NBS + CLI, NOAA ACIS) → trimmed inputs
    python scripts/build_benchmark.py            # offline: stored inputs (+ model answers) → results JSON
    python scripts/build_benchmark.py --check    # offline: rebuild equals the committed JSON; point in time holds
    python scripts/build_benchmark.py --models --model "<id>|<Name>|<YYYY-MM-DD release>" [--model ...]
                                                 # Nebius arms (needs NEBIUS_API_KEY); then rebuilds

Files: `data/benchmark/inputs_g16.json` (trimmed inputs, the only thing the build reads), optional
`data/benchmark/model_answers_g16.json` (every Nebius answer, raw text kept), `data/benchmark/prelim_g16.json`
(results, served read-only at `/benchmark` behind the BENCH-5 gate in `app/services/benchmark.py`).

The build stops (exit 1) on any point-in-time violation or a CLI/ACIS disagreement; it never fills a gap.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time as time_mod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app.core import benchmark as bm  # noqa: E402
from app.data import iem  # noqa: E402
from app.stations import STATIONS  # noqa: E402

BENCH_DIR = REPO / "data" / "benchmark"
INPUTS_PATH = BENCH_DIR / "inputs_g16.json"
ANSWERS_PATH = BENCH_DIR / "model_answers_g16.json"
RESULTS_PATH = BENCH_DIR / "prelim_g16.json"

SCHEMA = "called-it/benchmark-prelim/1"
TITLE = "Preliminary benchmark (G = 16 dates, Dec 1–16, 2026)"
BENCH_STATIONS = ("KNYC", "KMDW", "KMIA", "KLAX")
TARGET_DATES = tuple(date(2026, 12, 1) + timedelta(days=n) for n in range(16))
NBS_FIRST = TARGET_DATES[0] - timedelta(days=bm.ERROR_WINDOW_DAYS)  # Nov 1: start of Dec 1's error window
ACIS_URL = "https://data.rcc-acis.org/StnData"
USER_AGENT = "called-it-benchmark/1 (offline research script)"
MODEL_CUTOFF = date(2026, 12, 1)  # a model released on/after this could have seen the answers (BENCH-3)

ARM_CLIM = "noinfo_climatology"
ARM_STAT_BC = "info_stat_bc"
ARM_STAT_RAW = "info_stat_raw"

CAVEATS = [
    "G = 16 dates is small. Percentile bootstrap intervals over only 16 date clusters under-cover: a nominal 95% "
    "interval likely covers less than 95%. Treat every interval as optimistic.",
    "Winter weather regimes last several days, so consecutive dates are not independent; the effective number of "
    "dates (n_eff) is below 16.",
    "One month, four stations, one season: nothing here generalizes beyond Dec 1–16, 2026.",
    "An edge is claimed only when the 95% interval of a difference excludes zero.",
]

CITATIONS = [
    {"key": "KalshiBench", "arxiv": "2512.16030", "url": "https://arxiv.org/abs/2512.16030",
     "title": "Do Large Language Models Know What They Don't Know? Kalshibench: A New Benchmark for Evaluating "
              "Epistemic Calibration via Prediction Markets",
     "note": "LLM calibration on questions resolved after the models' training cutoffs."},
    {"key": "Prophet Arena", "arxiv": "2510.17638", "url": "https://arxiv.org/abs/2510.17638",
     "title": "LLM-as-a-Prophet: Understanding Predictive Intelligence with Prophet Arena",
     "note": "A live benchmark of LLM forecasting on real future events."},
    {"key": "TimeSeek", "arxiv": "2604.04220", "url": "https://arxiv.org/abs/2604.04220",
     "title": "TimeSeek: Temporal Reliability of Agentic Forecasters",
     "note": "How agentic forecasters' accuracy changes over a question's life."},
    {"key": "Crosier", "arxiv": "2609.23969", "url": "https://arxiv.org/abs/2609.23969",
     "title": "Prediction Markets Beat the Weather Forecast on Tomorrow's High Temperature",
     "note": "Next-day highs in seven US cities: a market-implied forecast beat the NBM in six of seven, with "
             "about 10% lower RMSE across all city-days."},
]
CITATIONS_VERIFIED_ON = "2026-12-18"


class BuildError(RuntimeError):
    """The inputs can't produce an honest result (lookahead, disagreeing sources, malformed file)."""


# ================================================================================================== inputs
@dataclass(frozen=True)
class NbsMax:
    """The NBS 00Z daytime max for one station and date."""

    runtime_utc: datetime
    txn_f: float


@dataclass(frozen=True)
class CliHigh:
    """The CLI row for one station and date: its high (None = missing) and the product it came from."""

    high_f: int | None
    product: str


@dataclass
class Inputs:
    """Everything the build reads, per station."""

    nbs: dict[str, dict[date, NbsMax | None]] = field(default_factory=dict)
    acis: dict[str, dict[date, int | None]] = field(default_factory=dict)
    cli: dict[str, dict[date, CliHigh]] = field(default_factory=dict)
    about: dict[str, Any] = field(default_factory=dict)
    sha256: str = ""


def canonical_sha256(payload: Any) -> str:
    """sha256 of canonical JSON (sorted keys, no spaces): stable across platforms and line endings."""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def parse_inputs(payload: dict[str, Any]) -> Inputs:
    """`Inputs` from the stored inputs document. `BuildError` on a malformed file."""
    try:
        out = Inputs(about=dict(payload.get("_about") or {}), sha256=canonical_sha256(payload))
        for station, block in payload["stations"].items():
            out.nbs[station] = {
                date.fromisoformat(d): (None if v is None else NbsMax(_utc(v["runtime_utc"]), float(v["txn_f"])))
                for d, v in block["nbs_00z"].items()}
            out.acis[station] = {date.fromisoformat(d): (None if v is None else int(v))
                                 for d, v in block["acis_maxt"].items()}
            out.cli[station] = {date.fromisoformat(d): CliHigh(v["high_f"], str(v["product"]))
                                for d, v in block["cli"].items()}
    except (KeyError, TypeError, ValueError) as exc:
        raise BuildError(f"inputs file is malformed: {exc!r}") from exc
    return out


def load_inputs(path: Path = INPUTS_PATH) -> Inputs:
    """Read and parse the stored inputs."""
    if not path.exists():
        raise BuildError(f"{path.relative_to(REPO)} is missing: run with --fetch first")
    return parse_inputs(json.loads(path.read_text(encoding="utf-8")))


# =========================================================================================== model answers
@dataclass(frozen=True)
class ModelInfo:
    """A Nebius model in the benchmark, with its public release date (BENCH-3)."""

    id: str
    name: str
    release_date: date | None
    release_source: str = ""

    @property
    def released_after_cutoff(self) -> bool | None:
        """True if released on/after 2026-12-01 (could have seen the answers); None when the date is unknown."""
        return None if self.release_date is None else self.release_date >= MODEL_CUTOFF


@dataclass
class ModelAnswers:
    """Stored Nebius answers: `answers[(arm, model_id, station, date)] = BinAnswer`."""

    models: list[ModelInfo] = field(default_factory=list)
    answers: dict[tuple[str, str, str, date], bm.BinAnswer] = field(default_factory=dict)


def load_answers(path: Path = ANSWERS_PATH) -> ModelAnswers:
    """Stored model answers, re-parsed from their raw text (so the parse rule is what decides). Empty if absent."""
    if not path.exists():
        return ModelAnswers()
    doc = json.loads(path.read_text(encoding="utf-8"))
    models = [ModelInfo(m["id"], m["name"], date.fromisoformat(m["release_date"]) if m.get("release_date") else None,
                        m.get("release_source", "")) for m in doc.get("models", [])]
    answers = {}
    for a in doc.get("answers", []):
        answers[(a["arm"], a["model_id"], a["station"], date.fromisoformat(a["date"]))] = bm.parse_bin_answer(
            a.get("raw") or "")
    return ModelAnswers(models=models, answers=answers)


# ==================================================================================================== build
def _r(value: float, places: int = 4) -> float:
    return round(value + 0.0, places)  # + 0.0 turns -0.0 into 0.0


@dataclass(frozen=True)
class ArmResult:
    """One arm on one city-day."""

    probs: list[float]
    rps: float
    brier: float
    p_ge: float

    def as_dict(self) -> dict[str, Any]:
        """Rounded JSON form."""
        return {"rps": _r(self.rps), "brier": _r(self.brier), "p_ge_center": _r(self.p_ge),
                "probs": [_r(p) for p in self.probs]}


def score_arm(probs: Sequence[float], outcome_bin: int, outcome: int) -> ArmResult:
    """RPS, Brier and P(high ≥ c) for one arm's bin probabilities."""
    p_ge = bm.prob_at_least_center(probs)
    return ArmResult(list(probs), bm.rps(probs, outcome_bin), bm.brier(p_ge, outcome), p_ge)


def official_high(inputs: Inputs, station: str, target: date) -> tuple[int | None, str, str]:
    """(final CLI high or None, product id, reason). Raises `BuildError` if CLI and ACIS disagree."""
    row = inputs.cli.get(station, {}).get(target)
    if row is None:
        return None, "", "no CLI row"
    cli_row = iem.CliRow(station=station, valid=target, high_f=row.high_f, high_time=None, product=row.product,
                         product_ts_utc=iem.cli_product_time(row.product))
    high = iem.settled_high(cli_row, STATIONS[station].tz)
    if high is None:
        return None, row.product, "no final CLI high"
    acis = inputs.acis.get(station, {}).get(target)
    if acis is not None and acis != high:
        raise BuildError(f"{station} {target}: CLI high {high} but ACIS maxt {acis}; check by hand")
    return high, row.product, "ok"


def build_row(inputs: Inputs, answers: ModelAnswers, station: str, target: date) -> dict[str, Any]:
    """Every arm for one city-day, with the point-in-time checks (raises `PointInTimeError` on lookahead)."""
    info = STATIONS[station]
    high, product, why = official_high(inputs, station, target)
    sample = bm.climatology_sample(inputs.acis[station], target)
    center = bm.round_half_up(bm.median(sample))
    bins = bm.Bins(center)
    eval_ts = bm.eval_ts_utc(target)
    row: dict[str, Any] = {"station": station, "city": info.city, "date": target.isoformat(), "center_f": center,
                           "threshold_f": bins.threshold_f, "eval_ts_utc": eval_ts.strftime("%Y-%m-%dT%H:%MZ"),
                           "climatology_n": len(sample), "cli_product": product or None}
    if high is None:
        row.update(observed_high_f=None, dropped=why, arms={})
        return row
    outcome_bin = bins.index_of(high)
    outcome = 1 if high >= bins.threshold_f else 0
    row.update(observed_high_f=high, outcome_bin=outcome_bin, outcome_ge_center=outcome)
    arms: dict[str, Any] = {ARM_CLIM: score_arm(bm.empirical_bin_probs(sample, bins), outcome_bin, outcome)}

    nbs = inputs.nbs[station].get(target)
    stat = None
    if nbs is not None:
        if nbs.runtime_utc != bm.run_init_utc(target):
            raise bm.PointInTimeError(f"{station} {target}: stored run {nbs.runtime_utc} is not the 00Z run")
        bm.assert_point_in_time(nbs.runtime_utc, eval_ts)
        pairs = []
        for d in bm.error_window(target):
            past, obs = inputs.nbs[station].get(d), inputs.acis[station].get(d)
            if past is None or obs is None:
                continue
            bm.assert_point_in_time(past.runtime_utc, eval_ts)
            pairs.append((d, obs - past.txn_f))
        bm.assert_before([d for d, _ in pairs], target)
        stat = bm.stat_baseline(nbs.txn_f, [e for _, e in pairs])
        row.update(nbs_run_utc=nbs.runtime_utc.strftime("%Y-%m-%dT%H:%MZ"), nbs_max_f=nbs.txn_f,
                   point_in_time_ok=True, error_pairs=len(pairs))
    else:
        row.update(nbs_run_utc=None, nbs_max_f=None, point_in_time_ok=None, error_pairs=0)
    if stat is not None:
        row.update(bias_f=_r(stat.bias_f), sigma_bc_f=_r(stat.sigma_bc), sigma_raw_f=_r(stat.sigma_raw))
        arms[ARM_STAT_BC] = score_arm(bm.normal_bin_probs(stat.mu_bc, stat.sigma_bc, bins), outcome_bin, outcome)
        arms[ARM_STAT_RAW] = score_arm(bm.normal_bin_probs(stat.mu_raw, stat.sigma_raw, bins), outcome_bin, outcome)

    for model in answers.models:
        for kind in ("no_info", "info"):
            if kind == "info" and nbs is None:
                continue  # no Info-Parity prompt without the NBS forecast
            answer = answers.answers.get((kind, model.id, station, target))
            if answer is not None and answer.probs is not None:
                arms[model_arm_id(kind, model.id)] = score_arm(answer.probs, outcome_bin, outcome)
    row["arms"] = {arm: result.as_dict() for arm, result in arms.items()}
    return row


def model_arm_id(kind: str, model_id: str) -> str:
    """Arm id for a model: `noinfo_model:<id>` or `info_model:<id>`."""
    return f"{'noinfo' if kind == 'no_info' else 'info'}_model:{model_id}"


def _by_date(rows: Sequence[dict[str, Any]], arm: str, metric: str) -> dict[date, list[float]]:
    out: dict[date, list[float]] = {}
    for row in rows:
        if arm in row["arms"]:
            out.setdefault(date.fromisoformat(row["date"]), []).append(row["arms"][arm][metric])
    return out


def _paired(rows: Sequence[dict[str, Any]], a: str, b: str, metric: str) -> dict[date, list[float]]:
    out: dict[date, list[float]] = {}
    for row in rows:
        if a in row["arms"] and b in row["arms"]:
            out.setdefault(date.fromisoformat(row["date"]), []).append(
                row["arms"][a][metric] - row["arms"][b][metric])
    return out


def _interval(iv: bm.Interval | None) -> dict[str, Any] | None:
    if iv is None:
        return None
    return {"mean": _r(iv.mean), "ci_low": _r(iv.low), "ci_high": _r(iv.high), "n": iv.n, "g": iv.g}


def _verdict(iv: bm.Interval | None, a_label: str, b_label: str) -> str:
    if iv is None:
        return "missing"
    if not iv.excludes_zero:
        return "no clear difference"
    return f"{a_label} better" if iv.high < 0 else f"{b_label} better"


def build_document(inputs: Inputs, answers: ModelAnswers) -> dict[str, Any]:
    """The full results document (deterministic: same inputs and answers → same JSON)."""
    rows = [build_row(inputs, answers, station, target) for target in TARGET_DATES for station in BENCH_STATIONS]
    scored = [row for row in rows if row["observed_high_f"] is not None]
    pit_rows = [row for row in scored if row["point_in_time_ok"] is not None]

    arm_defs: list[dict[str, Any]] = [
        {"id": ARM_CLIM, "row": "no_info", "column": "baselines", "label": "ACIS station climatology",
         "detail": "Observed highs, Dec 1996–2025, ± 7 days around the date; bin shares."},
        {"id": ARM_STAT_BC, "row": "info", "column": "baselines", "primary": True,
         "label": "Statistical NWP baseline (bias-corrected)",
         "detail": "NBS 00Z max + mean 30-day error; spread = SD of those errors."},
        {"id": ARM_STAT_RAW, "row": "info", "column": "baselines", "label": "Statistical NWP baseline (raw, b = 0)",
         "detail": "NBS 00Z max as is; spread = RMSE of the 30-day errors."},
    ]
    for model in answers.models:
        for kind, row_name in (("no_info", "no_info"), ("info", "info")):
            arm_defs.append({"id": model_arm_id(kind, model.id), "row": row_name, "column": "models",
                             "label": model.name, "model_id": model.id})
    arms = []
    for spec in arm_defs:
        rps_iv = bm.date_clustered_ci(_by_date(scored, spec["id"], "rps"))
        brier_iv = bm.date_clustered_ci(_by_date(scored, spec["id"], "brier"))
        status = "ok" if rps_iv is not None else "missing"
        arms.append({**spec, "status": status, "rps": _interval(rps_iv), "brier": _interval(brier_iv)})
    if not answers.models:
        reason = "Not run yet: no Nebius model has answered these city-days."
        how_to_run = ("Needs the Nebius models (task T08) and NEBIUS_API_KEY: python scripts/build_benchmark.py "
                      "--models --model '<id>|<Name>|<release date YYYY-MM-DD>'")
        for row_name in ("no_info", "info"):
            arms.append({"id": f"{'noinfo' if row_name == 'no_info' else 'info'}_models", "row": row_name,
                         "column": "models", "label": "Nebius open models", "status": "missing", "reason": reason,
                         "how_to_run": how_to_run, "rps": None, "brier": None})

    labels = {a["id"]: a["label"] for a in arms}
    pairs = [(ARM_STAT_BC, ARM_CLIM, "What the NBM forecast adds over climatology"),
             (ARM_STAT_BC, ARM_STAT_RAW, "Bias correction vs raw NBS")]
    for model in answers.models:
        pairs.append((model_arm_id("no_info", model.id), ARM_CLIM, f"{model.name} (No-Info) vs climatology"))
        pairs.append((model_arm_id("info", model.id), ARM_STAT_BC,
                      f"{model.name} (Info-Parity) vs statistical baseline"))
    comparisons = []
    for a, b, question in pairs:
        entry: dict[str, Any] = {"a": a, "b": b, "question": question, "a_label": labels[a], "b_label": labels[b]}
        for metric in ("rps", "brier"):
            iv = bm.date_clustered_ci(_paired(scored, a, b, metric))
            entry[metric] = {**(_interval(iv) or {}), "verdict": _verdict(iv, labels[a], labels[b])}
        comparisons.append(entry)
    if not answers.models:
        comparisons.append({"a": "noinfo_models", "b": ARM_CLIM, "question": "Nebius models (No-Info) vs climatology",
                            "status": "missing"})
        comparisons.append({"a": "info_models", "b": ARM_STAT_BC,
                            "question": "Nebius models (Info-Parity) vs statistical baseline", "status": "missing"})

    return {
        "schema": SCHEMA,
        "title": TITLE,
        "preregistration": "docs/benchmark_preregistration.md",
        "inputs": {"path": "data/benchmark/inputs_g16.json", "sha256": inputs.sha256,
                   "fetched_at": inputs.about.get("fetched_at")},
        "design": {
            "dates": [TARGET_DATES[0].isoformat(), TARGET_DATES[-1].isoformat()], "g": len(TARGET_DATES),
            "stations": list(BENCH_STATIONS), "k_bins": bm.K_BINS, "bin_width_f": bm.BIN_WIDTH_F,
            "binary_event": "observed high >= c (climatology median for the date, rounded half up)",
            "eval_hour_utc": bm.EVAL_HOUR_UTC, "nbs_run_hour_utc": bm.RUN_HOUR_UTC,
            "min_run_lag_hours": int(bm.MIN_RUN_LAG.total_seconds() // 3600),
            "climatology_years": [bm.CLIMATOLOGY_YEARS[0], bm.CLIMATOLOGY_YEARS[-1]],
            "climatology_half_window_days": bm.CLIMATOLOGY_HALF_WINDOW_DAYS,
            "climatology_before": bm.CLIMATOLOGY_CUTOFF.isoformat(),
            "error_window_days": bm.ERROR_WINDOW_DAYS, "min_error_pairs": bm.MIN_ERROR_PAIRS,
            "sigma_min_f": bm.SIGMA_MIN_F, "bootstrap_resamples": bm.BOOTSTRAP_RESAMPLES,
            "bootstrap_seed": bm.BOOTSTRAP_SEED, "ci_level": bm.CI_LEVEL,
            "coherence_error": "not reported: bins are elicited jointly, not one call per bin (BENCH-4)",
        },
        "point_in_time": {"rule": "run_init_utc + 6h <= eval_ts_utc (00Z NBS run, 13:00 UTC evaluation)",
                          "rows_checked": len(pit_rows), "rows_scored": len(scored), "violations": 0},
        "models": [{"id": m.id, "name": m.name,
                    "release_date": m.release_date.isoformat() if m.release_date else None,
                    "release_source": m.release_source, "released_after_cutoff": m.released_after_cutoff}
                   for m in answers.models],
        "arms": arms,
        "comparisons": comparisons,
        "dropped": [{"station": r["station"], "date": r["date"], "reason": r["dropped"]}
                    for r in rows if r["observed_high_f"] is None],
        "caveats": CAVEATS,
        "citations": CITATIONS,
        "citations_verified_on": CITATIONS_VERIFIED_ON,
        "rows": rows,
    }


def dump_document(doc: dict[str, Any]) -> str:
    """Readable JSON: the summary indented, one line per city-day row."""
    head = {k: v for k, v in doc.items() if k != "rows"}
    text = json.dumps(head, indent=1, ensure_ascii=False)
    rows = ",\n".join("  " + json.dumps(row, ensure_ascii=False) for row in doc["rows"])
    return text[:-2] + ',\n "rows": [\n' + rows + "\n ]\n}\n"


def check(results_path: Path = RESULTS_PATH, inputs_path: Path = INPUTS_PATH,
          answers_path: Path = ANSWERS_PATH) -> list[str]:
    """Problems with the committed results (empty = fine): rebuild differs, or point in time not on every row."""
    problems: list[str] = []
    try:
        rebuilt = build_document(load_inputs(inputs_path), load_answers(answers_path))
    except (BuildError, bm.PointInTimeError) as exc:
        return [f"rebuild failed: {exc}"]
    if not results_path.exists():
        return [f"{results_path.name} is missing"]
    committed = json.loads(results_path.read_text(encoding="utf-8"))
    if committed != json.loads(dump_document(rebuilt)):
        problems.append(f"{results_path.name} differs from a rebuild of the stored inputs")
    pit = committed.get("point_in_time", {})
    nbs_rows = [r for r in committed.get("rows", []) if r.get("nbs_run_utc")]
    if pit.get("violations") != 0 or pit.get("rows_checked") != len(nbs_rows) or not all(
            r.get("point_in_time_ok") for r in nbs_rows):
        problems.append("point-in-time check did not pass on every row")
    return problems


# ==================================================================================================== fetch
def _get_json(client: Any, url: str, params: dict[str, Any]) -> Any:
    for attempt in range(3):
        response = client.get(url, params=params)
        if response.status_code < 500:
            break
        time_mod.sleep(2 * (attempt + 1))
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def fetch_inputs(path: Path = INPUTS_PATH) -> dict[str, Any]:
    """Live read-only GETs → the trimmed inputs document (written to `path`)."""
    import httpx

    fetched_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    stations: dict[str, dict[str, Any]] = {s: {"nbs_00z": {}, "acis_maxt": {}, "cli": {}} for s in BENCH_STATIONS}
    keep_acis = {d for t in TARGET_DATES for d in bm.climatology_dates(t)}
    keep_acis |= {NBS_FIRST + timedelta(days=n) for n in range((TARGET_DATES[-1] - NBS_FIRST).days + 1)}
    with httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0), headers={"User-Agent": USER_AGENT}) as client:
        day = NBS_FIRST
        while day <= TARGET_DATES[-1]:
            run = bm.run_init_utc(day)
            payload = _get_json(client, iem.MOS_ENDPOINT, iem.nbs_params(BENCH_STATIONS, run))
            runs = {r.station: r for r in iem.parse_nbs_runs(payload)} if payload else {}
            for station in BENCH_STATIONS:
                found = runs.get(station)
                value = found.daytime_max(day) if found and found.runtime_utc == run else None
                stations[station]["nbs_00z"][day.isoformat()] = None if value is None else {
                    "runtime_utc": run.strftime("%Y-%m-%dT%H:%M:%SZ"), "txn_f": value}
            day += timedelta(days=1)
        for station in BENCH_STATIONS:
            payload = _get_json(client, iem.CLI_ENDPOINT, iem.cli_params(station, 2026))
            for row in iem.parse_cli_payload(payload or {}):
                if row.station == station and row.valid in TARGET_DATES:
                    stations[station]["cli"][row.valid.isoformat()] = {"high_f": row.high_f, "product": row.product}
            payload = _get_json(client, ACIS_URL, {"sid": station, "sdate": "1996-01-01",
                                                   "edate": TARGET_DATES[-1].isoformat(), "elems": "maxt",
                                                   "meta": "name,sids", "output": "json"})
            from app.data.acis import parse_maxt

            maxt = parse_maxt(payload, station)
            stations[station]["acis_maxt"] = {d.isoformat(): v for d, v in sorted(maxt.values.items())
                                              if d in keep_acis}
    doc = {
        "_about": {
            "what": "Trimmed inputs for the T20 preliminary benchmark (Dec 1-16, 2026). The build reads only this.",
            "fetched_at": fetched_at,
            "nbs": "IEM NBS MOS JSON, 00Z run of each day Nov 1 - Dec 16, 2026: txn on the next-day 00Z row "
                   "(" + iem.MOS_ENDPOINT + "?station=..&model=NBS&runtime=YYYY-MM-DDT00:00Z)",
            "cli": "IEM CLI JSON rows Dec 1-16, 2026: high and product id (" + iem.CLI_ENDPOINT + "?station=..&year=2026)",
            "acis": "NOAA RCC ACIS StnData maxt (" + ACIS_URL + "?sid=..&sdate=1996-01-01&edate=2026-12-16"
                    "&elems=maxt): climatology windows (Nov 24 - Dec 23, 1996-2025) and Nov 1 - Dec 16, 2026",
            "attribution": "NOAA/NWS products via the Iowa Environmental Mesonet; NOAA RCC ACIS",
        },
        "stations": stations,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return doc


# ============================================================================================ Nebius arms
Complete = Callable[[str, str], str]  # (model_id, prompt) -> raw text


def nebius_complete(api_key: str, base_url: str, transport: Any = None) -> Complete:
    """A `Complete` for Nebius Token Factory's OpenAI-compatible `/chat/completions` (temperature 0, JSON mode).
    `transport` lets tests answer offline (`httpx.MockTransport`)."""
    import httpx

    client = httpx.Client(base_url=base_url.rstrip("/") + "/", timeout=httpx.Timeout(60.0, connect=5.0),
                          headers={"Authorization": f"Bearer {api_key}"}, transport=transport)

    def complete(model_id: str, prompt: str) -> str:
        body = {"model": model_id, "temperature": 0, "max_tokens": 400,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": prompt}]}
        response = client.post("chat/completions", json=body)
        response.raise_for_status()
        return str(response.json()["choices"][0]["message"]["content"] or "")

    return complete


def ask_models(inputs: Inputs, models: Sequence[ModelInfo], complete: Complete) -> dict[str, Any]:
    """Every (model, arm, city-day) prompt once, one retry on a bad answer; raw text kept. Returns the answers doc."""
    answers = []
    for target in TARGET_DATES:
        for station in BENCH_STATIONS:
            info = STATIONS[station]
            bins = bm.Bins(bm.round_half_up(bm.median(bm.climatology_sample(inputs.acis[station], target))))
            nbs = inputs.nbs[station].get(target)
            prompts = {"no_info": bm.model_prompt(station=station, station_name=info.name, target=target, bins=bins)}
            if nbs is not None:
                bm.assert_point_in_time(nbs.runtime_utc, bm.eval_ts_utc(target))
                prompts["info"] = bm.model_prompt(station=station, station_name=info.name, target=target, bins=bins,
                                                  nbs_max_f=nbs.txn_f, run_init=nbs.runtime_utc)
            for model in models:
                for kind, prompt in prompts.items():
                    raw, tries = "", 0
                    for tries in (1, 2):
                        try:
                            raw = complete(model.id, prompt)
                        except Exception as exc:  # noqa: BLE001 - a failed call is "no forecast", never a number
                            raw = f"(error: {type(exc).__name__})"
                        if bm.parse_bin_answer(raw).probs is not None:
                            break
                    parsed = bm.parse_bin_answer(raw)
                    answers.append({"arm": kind, "model_id": model.id, "station": station,
                                    "date": target.isoformat(), "tries": tries, "reason": parsed.reason,
                                    "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(), "raw": raw})
    return {"models": [{"id": m.id, "name": m.name,
                        "release_date": m.release_date.isoformat() if m.release_date else None,
                        "release_source": m.release_source} for m in models],
            "asked_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "answers": answers}


def parse_model_spec(spec: str) -> ModelInfo:
    """`id|Name|YYYY-MM-DD[|source url]` → `ModelInfo` (release date may be `unknown`)."""
    parts = [p.strip() for p in spec.split("|")]
    if len(parts) < 3 or not parts[0] or not parts[1]:
        raise argparse.ArgumentTypeError("--model needs 'id|Name|YYYY-MM-DD[|source]'")
    released = None if parts[2].lower() in ("", "unknown") else date.fromisoformat(parts[2])
    return ModelInfo(parts[0], parts[1], released, parts[3] if len(parts) > 3 else "")


# ===================================================================================================== main
def write_results(doc: dict[str, Any], path: Path = RESULTS_PATH) -> None:
    """Write the results JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_document(doc), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fetch", action="store_true", help="refresh the trimmed inputs with live GETs first")
    parser.add_argument("--check", action="store_true", help="verify the committed results offline and exit")
    parser.add_argument("--models", action="store_true", help="ask the Nebius models (needs NEBIUS_API_KEY)")
    parser.add_argument("--model", action="append", type=parse_model_spec, default=[],
                        help="'id|Name|YYYY-MM-DD[|source]' (repeat per model)")
    args = parser.parse_args(argv)
    try:
        if args.check:
            problems = check()
            for problem in problems:
                print(f"benchmark check: {problem}", file=sys.stderr)
            print("benchmark check: OK" if not problems else "benchmark check: FAILED")
            return 1 if problems else 0
        if args.fetch:
            fetch_inputs()
        inputs = load_inputs()
        if args.models:
            from app.config import get_settings

            settings = get_settings()
            key = settings.nebius_api_key.get_secret_value() if settings.nebius_api_key else ""
            if not key or not args.model:
                print("--models needs NEBIUS_API_KEY in the environment and at least one --model", file=sys.stderr)
                return 2
            base = settings.nebius_base_url or "https://api.tokenfactory.nebius.com/v1/"
            doc = ask_models(inputs, args.model, nebius_complete(key, base))
            ANSWERS_PATH.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        doc = build_document(inputs, load_answers())
    except (BuildError, bm.PointInTimeError) as exc:
        print(f"benchmark build stopped: {exc}", file=sys.stderr)
        return 1
    write_results(doc)
    print(f"wrote {RESULTS_PATH.relative_to(REPO)}: {doc['point_in_time']['rows_scored']} city-days scored, "
          f"point in time OK on {doc['point_in_time']['rows_checked']} rows")
    for arm in doc["arms"]:
        if arm["status"] == "ok":
            print(f"  {arm['label']}: RPS {arm['rps']['mean']:.4f} [{arm['rps']['ci_low']:.4f}, "
                  f"{arm['rps']['ci_high']:.4f}]  Brier {arm['brier']['mean']:.4f}")
        else:
            print(f"  {arm['label']} ({arm['row']}): missing")
    return 0


if __name__ == "__main__":
    sys.exit(main())

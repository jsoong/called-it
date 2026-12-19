"""Preliminary benchmark math (T20, BENCH-2…BENCH-4). Pure: no I/O, no clock; callers pass data and dates in.

The design is pre-registered in `docs/benchmark_preregistration.md`; every constant here is a choice made there:

- point in time: the NBS 00Z run of the target date, evaluated at 13:00 UTC, `run_init + 6 h ≤ eval_ts` (BENCH-3);
- K = 20 ordered 2 °F bins around `c`, the rounded median of the station's climatology for the date, with open
  tails; the binary event is `high ≥ c`;
- arms: ACIS station climatology (No-Info), a statistical NWP baseline on the NBS 00Z max with a 30-day trailing
  error window (Info-Parity; bias-corrected and raw b = 0), and Nebius models eliciting 20 bin probabilities;
- metrics: RPS over the bins, Brier for `high ≥ c`, date-clustered percentile bootstrap CIs (10,000 resamples).
"""

from __future__ import annotations

import json
import math
import random
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from app.core.reference import normal_cdf

# ---------------------------------------------------------------------------------------------- pre-registered
EVAL_HOUR_UTC = 13  # evaluation cutoff on the target date (8 AM EST, 7 AM CST, 5 AM PST)
RUN_HOUR_UTC = 0  # the NBS run paired with that cutoff (BENCH-3)
MIN_RUN_LAG = timedelta(hours=6)  # run init + 6 h must not be after the evaluation time

CLIMATOLOGY_CUTOFF = date(2026, 12, 1)  # climatology uses only dates before this (BENCH-2)
CLIMATOLOGY_YEARS = tuple(range(1996, 2026))  # the 30 most recent complete Decembers before the cutoff
CLIMATOLOGY_HALF_WINDOW_DAYS = 7  # ± calendar days around the target month-day

ERROR_WINDOW_DAYS = 30  # trailing NBS error window: D−30 … D−1
MIN_ERROR_PAIRS = 20  # fewer (NBS, observed) pairs in the window → the statistical arm is missing for that row
SIGMA_MIN_F = 1.0  # guard against a degenerate error window

BIN_WIDTH_F = 2
INNER_BINS = 18  # [c−18, c−17] … [c+16, c+17]
K_BINS = INNER_BINS + 2  # plus the two open tails
CENTER_BIN = 1 + INNER_BINS // 2  # index of [c, c+1]: the binary event high ≥ c is bins CENTER_BIN … K−1

BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 20261216
CI_LEVEL = 0.95

BIN_SUM_TOLERANCE = 0.02  # model bin probabilities must sum to 1 ± this before renormalizing


# ---------------------------------------------------------------------------------------------- point in time
class PointInTimeError(AssertionError):
    """A forecast input was issued too late for the evaluation time (lookahead). The build must stop."""


def eval_ts_utc(target: date) -> datetime:
    """The evaluation cutoff for local climate day `target`: 13:00 UTC on that date."""
    return datetime.combine(target, time(EVAL_HOUR_UTC), tzinfo=UTC)


def run_init_utc(target: date) -> datetime:
    """The NBS run paired with `target`'s evaluation time: 00Z on the target date."""
    return datetime.combine(target, time(RUN_HOUR_UTC), tzinfo=UTC)


def assert_point_in_time(run_init: datetime, eval_ts: datetime) -> None:
    """Raise `PointInTimeError` unless `run_init + 6 h ≤ eval_ts` (both timezone-aware). Not an `assert`
    statement, so it also runs under `python -O`."""
    if run_init.tzinfo is None or eval_ts.tzinfo is None:
        raise PointInTimeError("point-in-time check needs timezone-aware datetimes")
    if run_init + MIN_RUN_LAG > eval_ts:
        raise PointInTimeError(
            f"run {run_init.isoformat()} + 6 h is after the evaluation time {eval_ts.isoformat()}")


def assert_climatology_dates(dates: Iterable[date]) -> None:
    """Raise `PointInTimeError` if any climatology date is on/after the 2026-12-01 cutoff."""
    late = sorted(d for d in dates if d >= CLIMATOLOGY_CUTOFF)
    if late:
        raise PointInTimeError(f"climatology uses {late[0].isoformat()}, not before {CLIMATOLOGY_CUTOFF}")


def assert_before(dates: Iterable[date], target: date) -> None:
    """Raise `PointInTimeError` if any observation date used for `target` is on/after `target` itself."""
    late = sorted(d for d in dates if d >= target)
    if late:
        raise PointInTimeError(f"observation from {late[0].isoformat()} used for {target.isoformat()}")


# ------------------------------------------------------------------------------------------------------- bins
@dataclass(frozen=True)
class Bins:
    """K = 20 ordered whole-°F bins around `center`: `≤ c−19`, 18 bins of 2 °F from `c−18` to `c+17`, `≥ c+18`."""

    center: int

    @property
    def k(self) -> int:
        """Number of bins (20)."""
        return K_BINS

    @property
    def threshold_f(self) -> int:
        """The binary question's threshold: high ≥ `center`."""
        return self.center

    def ranges(self) -> list[tuple[int | None, int | None]]:
        """Inclusive whole-°F `(low, high)` per bin; `None` marks an open tail."""
        lowest = self.center - BIN_WIDTH_F * (INNER_BINS // 2)
        inner = [(lowest + BIN_WIDTH_F * i, lowest + BIN_WIDTH_F * i + BIN_WIDTH_F - 1) for i in range(INNER_BINS)]
        return [(None, lowest - 1), *inner, (lowest + BIN_WIDTH_F * INNER_BINS, None)]

    def labels(self) -> list[str]:
        """Human labels in bin order (`31°F or lower`, `32–33°F`, …, `68°F or higher`)."""
        out = []
        for low, high in self.ranges():
            if low is None:
                out.append(f"{high}°F or lower")
            elif high is None:
                out.append(f"{low}°F or higher")
            else:
                out.append(f"{low}–{high}°F")
        return out

    def index_of(self, high_f: int) -> int:
        """The bin holding whole-°F `high_f`."""
        for i, (low, high) in enumerate(self.ranges()):
            if (low is None or high_f >= low) and (high is None or high_f <= high):
                return i
        raise ValueError(f"no bin for {high_f}")  # unreachable: the tails are open


def median(values: Sequence[float]) -> float:
    """Sample median (mean of the middle two for an even count). `ValueError` on an empty sample."""
    if not values:
        raise ValueError("median of an empty sample")
    ordered = sorted(values)
    mid = len(ordered) // 2
    return float(ordered[mid]) if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def round_half_up(value: float) -> int:
    """Round to a whole number with halves going up (52.5 → 53), unlike Python's banker's `round`."""
    return math.floor(value + 0.5)


# ------------------------------------------------------------------------------------------------ climatology
def climatology_dates(target: date) -> list[date]:
    """The calendar dates in `target`'s climatology window: ± 7 days around its month-day in 1996–2025."""
    out = []
    for year in CLIMATOLOGY_YEARS:
        middle = date(year, target.month, target.day)
        out += [middle + timedelta(days=offset)
                for offset in range(-CLIMATOLOGY_HALF_WINDOW_DAYS, CLIMATOLOGY_HALF_WINDOW_DAYS + 1)]
    return out


def climatology_sample(history: Mapping[date, int | None], target: date) -> list[int]:
    """Observed highs in `target`'s climatology window (missing days skipped). Checks the 2026-12-01 cutoff."""
    window = climatology_dates(target)
    assert_climatology_dates(window)
    return [value for d in window if (value := history.get(d)) is not None]


def empirical_bin_probs(sample: Sequence[int], bins: Bins) -> list[float]:
    """Share of `sample` (whole °F) in each bin."""
    if not sample:
        raise ValueError("empty climatology sample")
    counts = [0] * bins.k
    for value in sample:
        counts[bins.index_of(value)] += 1
    return [count / len(sample) for count in counts]


# --------------------------------------------------------------------------------------- statistical baseline
def error_window(target: date) -> list[date]:
    """The trailing error window for `target`: the 30 days D−30 … D−1, oldest first."""
    return [target - timedelta(days=n) for n in range(ERROR_WINDOW_DAYS, 0, -1)]


@dataclass(frozen=True)
class StatForecast:
    """The statistical NWP baseline for one city-day: bias-corrected and raw (b = 0) Normal forecasts."""

    anchor_f: float
    n_pairs: int
    bias_f: float  # mean(obs − NBS) over the window
    mu_bc: float
    sigma_bc: float
    mu_raw: float
    sigma_raw: float


def stat_baseline(anchor_f: float, errors: Sequence[float]) -> StatForecast | None:
    """Normal forecasts from the NBS max `anchor_f` and the window's errors `obs − NBS`.

    Bias-corrected: N(x̂ + mean(e), sd(e)) with ddof = 1. Raw: N(x̂, sqrt(mean(e²))). σ ≥ 1 °F. `None` when the
    window has fewer than 20 pairs (that arm is missing for the row; never filled in).
    """
    n = len(errors)
    if n < MIN_ERROR_PAIRS:
        return None
    bias = sum(errors) / n
    sd = math.sqrt(sum((e - bias) ** 2 for e in errors) / (n - 1))
    rmse = math.sqrt(sum(e * e for e in errors) / n)
    return StatForecast(anchor_f=anchor_f, n_pairs=n, bias_f=bias, mu_bc=anchor_f + bias,
                        sigma_bc=max(sd, SIGMA_MIN_F), mu_raw=anchor_f, sigma_raw=max(rmse, SIGMA_MIN_F))


def normal_bin_probs(mu: float, sigma: float, bins: Bins) -> list[float]:
    """Bin probabilities of N(mu, sigma) with the half-degree continuity correction (whole-°F highs)."""
    if not sigma > 0:
        raise ValueError("sigma must be positive")
    probs = []
    for low, high in bins.ranges():
        upper = 1.0 if high is None else normal_cdf((high + 0.5 - mu) / sigma)
        lower = 0.0 if low is None else normal_cdf((low - 0.5 - mu) / sigma)
        probs.append(max(0.0, upper - lower))
    return probs


# ---------------------------------------------------------------------------------------------------- metrics
def rps(probs: Sequence[float], outcome_bin: int) -> float:
    """Ranked probability score `1/(K−1) Σ_{k<K} (F_k − O_k)²` over ordered bins. Lower is better; 0 is perfect."""
    k = len(probs)
    if k < 2 or not 0 <= outcome_bin < k:
        raise ValueError("RPS needs ≥ 2 bins and an outcome bin among them")
    total = cum_f = 0.0
    for i in range(k - 1):
        cum_f += probs[i]
        cum_o = 1.0 if outcome_bin <= i else 0.0
        total += (cum_f - cum_o) ** 2
    return total / (k - 1)


def prob_at_least_center(probs: Sequence[float]) -> float:
    """P(high ≥ c) from bin probabilities: the mass from the `[c, c+1]` bin up, clamped to [0, 1]."""
    return min(1.0, max(0.0, sum(probs[CENTER_BIN:])))


def brier(p: float, outcome: int) -> float:
    """Binary Brier score `(p − y)²`."""
    if outcome not in (0, 1):
        raise ValueError("outcome must be 0 or 1")
    return (p - outcome) ** 2


# ------------------------------------------------------------------------------------ Nebius elicitation (pure)
def day_text(target: date) -> str:
    """`Tue Dec 1, 2026`."""
    return f"{target:%a} {target:%b} {target.day}, {target.year}"


def model_prompt(*, station: str, station_name: str, target: date, bins: Bins, nbs_max_f: float | None = None,
                 run_init: datetime | None = None) -> str:
    """The benchmark prompt. No-Info: station, date and the 20 bins. Info-Parity (`nbs_max_f` + `run_init`): plus
    the NBS 00Z daily-high forecast, worded like the live game's prompt (SPEC §5.9)."""
    lines = [
        "You are forecasting a weather outcome. Answer with probabilities only.",
        f"Station: {station} ({station_name}). Quantity: the official NWS daily high temperature (°F) for "
        f"{day_text(target)} (local standard time day).",
    ]
    if nbs_max_f is not None:
        if run_init is None:
            raise ValueError("the Info-Parity prompt needs the NBM run time")
        lines.append(f"Morning NBM forecast of the daily high: {nbs_max_f:.0f}°F "
                     f"(NBM run {run_init.astimezone(UTC):%Y-%m-%dT%H}Z).")
    lines.append(f"Give the probability of each of these {bins.k} ranges (they cover every outcome and do not "
                 "overlap):")
    lines += [f"{i}. {label}" for i, label in enumerate(bins.labels(), start=1)]
    lines.append(f'Reply with JSON only: {{"probabilities": [{bins.k} numbers between 0 and 1 that sum to 1, '
                 "in the order above]}")
    return "\n".join(lines)


@dataclass(frozen=True)
class BinAnswer:
    """A parsed model answer: normalized `probs` (or `None` = "no forecast"), the raw sum and why it failed."""

    probs: tuple[float, ...] | None
    raw_sum: float | None
    reason: str  # "ok", "not_json", "wrong_shape", "out_of_range", "bad_sum"


_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def parse_bin_answer(text: str, k: int = K_BINS) -> BinAnswer:
    """Strictly parse `{"probabilities": [k numbers]}`: each finite and in [0, 1], summing to 1 ± 0.02 (then
    renormalized). Tolerates a code fence around the JSON. Anything else → `probs=None` (never filled in)."""
    payload = None
    for candidate in (text.strip(), *(m.group(0) for m in [_JSON_OBJECT.search(text or "")] if m)):
        try:
            payload = json.loads(candidate)
            break
        except (TypeError, ValueError):
            continue
    if not isinstance(payload, dict):
        return BinAnswer(None, None, "not_json")
    values = payload.get("probabilities")
    if not isinstance(values, list) or len(values) != k or any(
            isinstance(v, bool) or not isinstance(v, int | float) for v in values):
        return BinAnswer(None, None, "wrong_shape")
    numbers = [float(v) for v in values]
    if any(not math.isfinite(v) or v < 0 or v > 1 for v in numbers):
        return BinAnswer(None, None, "out_of_range")
    total = sum(numbers)
    if abs(total - 1.0) > BIN_SUM_TOLERANCE:
        return BinAnswer(None, total, "bad_sum")
    return BinAnswer(tuple(v / total for v in numbers), total, "ok")


# -------------------------------------------------------------------------------------------------- bootstrap
@dataclass(frozen=True)
class Interval:
    """A mean with its date-clustered bootstrap CI over `n` city-days in `g` dates."""

    mean: float
    low: float
    high: float
    n: int
    g: int

    @property
    def excludes_zero(self) -> bool:
        """True when the whole interval is on one side of zero (an edge may be claimed, BENCH-6)."""
        return self.low > 0 or self.high < 0


def percentile(ordered: Sequence[float], q: float) -> float:
    """Linear-interpolation percentile (`q` in [0, 1]) of an already sorted sequence (NumPy's default method)."""
    if not ordered:
        raise ValueError("percentile of an empty sequence")
    pos = q * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def date_clustered_ci(values_by_date: Mapping[date, Sequence[float]], *, resamples: int = BOOTSTRAP_RESAMPLES,
                      seed: int = BOOTSTRAP_SEED, level: float = CI_LEVEL) -> Interval | None:
    """Mean over all city-days and its percentile CI from resampling whole dates with replacement.

    Dates without values are left out (G counts dates with data). Each resample draws G dates with
    `random.Random(seed).random()`, so every arm and comparison with the same dates sees the same resamples.
    `None` when there is nothing to average.
    """
    groups = [(sum(vals), len(vals)) for _, vals in sorted(values_by_date.items()) if vals]
    if not groups:
        return None
    g = len(groups)
    total = sum(s for s, _ in groups)
    count = sum(c for _, c in groups)
    rng = random.Random(seed)
    stats = []
    for _ in range(resamples):
        s = c = 0.0
        for _ in range(g):
            gs, gc = groups[int(rng.random() * g)]
            s += gs
            c += gc
        stats.append(s / c)
    stats.sort()
    tail = (1.0 - level) / 2
    return Interval(mean=total / count, low=percentile(stats, tail), high=percentile(stats, 1.0 - tail),
                    n=int(count), g=g)

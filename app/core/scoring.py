"""Brier scores, edge vs the baseline, and leaderboard aggregation (SPEC §5.8, SCORE-1, SCORE-2).

- Per forecast: `BS = (p − y)²`; `BS_ref` from the baseline `P_ref` at `lock_ts`; `BS_raw` from `P_raw`; one
  `BS_model[i]` per Nebius model snapshot used at lock (`None` = "no forecast"). **Edge = BS_ref − BS**
  (positive = beat the baseline).
- Leaderboard: mean edge (desc), ties → more settled forecasts; column 2 = mean Brier; **Provisional** until
  N ≥ 10 settled forecasts. The same aggregation serves humans and the non-human rows (Baseline, Raw sims, each
  model, Crowd): services hand in one `ScoreEntry` per settled forecast (or per settled question for non-humans).

Probabilities are taken as stored: unclipped floats in [0, 1]. Anything outside that, or an outcome other than 0/1,
raises `ValueError` (fail closed: no score without valid inputs).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

PROVISIONAL_BELOW_N = 10

# Means closer than this count as equal when ranking (float noise must not split a real tie).
_TIE_DECIMALS = 9


@dataclass(frozen=True)
class ForecastScore:
    """Scores for one locked forecast, shaped like the `scores` table (SPEC §4)."""

    brier: float
    brier_ref: float
    brier_raw: float | None
    edge: float
    brier_models: dict[str, float | None] = field(default_factory=dict)


@dataclass(frozen=True)
class ScoreEntry:
    """One settled, scored forecast of one leaderboard participant (a player id, or e.g. `baseline`, `raw`)."""

    participant: str
    brier: float
    edge: float


@dataclass(frozen=True)
class LeaderboardRow:
    """One participant's aggregate. `rank` is shared by rows tied on both mean edge and settled count."""

    rank: int
    participant: str
    n: int
    mean_edge: float
    mean_brier: float
    provisional: bool


def daily_high_outcome(high_f: int, threshold_f: int) -> int:
    """Outcome of "daily high ≥ T °F?" from the official whole-degree high: `y = 1[high ≥ T]` (SPEC §5.7).

    The CLI high is an integer, so no continuity correction here (it lives in the forecast side, §5.3). Booleans and
    non-integers raise `ValueError` (fail closed: settle only from a real reading).
    """
    for name, value in (("high_f", high_f), ("threshold_f", threshold_f)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be a whole °F integer, got {value!r}")
    return 1 if high_f >= threshold_f else 0


def hourly_temp_outcome(temp_f: float, threshold_f: int) -> int:
    """Outcome of "temperature at the H1 hour ≥ T °F?" from the routine METAR T-group in decimal °F:
    `y = 1[temp_f ≥ T]`, compared directly (SPEC §5.7: no continuity correction, the reading keeps its decimal).

    `temp_f` is the exact quotient `(tenths × 18 + 3200) / 100`, so the compare with a whole `T` can't be flipped by
    float rounding. Booleans, non-numbers, non-finite values and a non-integer `T` raise `ValueError`.
    """
    if isinstance(temp_f, bool) or not isinstance(temp_f, (int, float)) or not math.isfinite(temp_f):
        raise ValueError(f"temp_f must be a finite °F reading, got {temp_f!r}")
    if isinstance(threshold_f, bool) or not isinstance(threshold_f, int):
        raise ValueError(f"threshold_f must be a whole °F integer, got {threshold_f!r}")
    return 1 if temp_f >= threshold_f else 0


def brier(p: float, outcome: int) -> float:
    """Brier score `(p − y)²` for probability `p` in [0, 1] and outcome `y` in {0, 1}. Lower is better."""
    _check_probability(p, "p")
    y = _check_outcome(outcome)
    return (p - y) ** 2


def edge(brier_ref: float, brier_forecast: float) -> float:
    """Edge vs the baseline: `BS_ref − BS` (positive = beat the baseline; the baseline's own edge is 0)."""
    return brier_ref - brier_forecast


def score_forecast(
    p: float,
    outcome: int,
    p_ref: float,
    p_raw: float | None = None,
    model_ps: Mapping[str, float | None] | None = None,
) -> ForecastScore:
    """Score one forecast against its lock-time baseline, raw sims and model picks (SPEC §5.8).

    `p_raw` is `None` when the snapshot had no members (Normal fallback, Blind Replay v1). A model with `p = None`
    ("no forecast") gets `None`, never an invented score.
    """
    bs = brier(p, outcome)
    bs_ref = brier(p_ref, outcome)
    bs_raw = None if p_raw is None else brier(p_raw, outcome)
    bs_models = {model: (None if mp is None else brier(mp, outcome)) for model, mp in (model_ps or {}).items()}
    return ForecastScore(brier=bs, brier_ref=bs_ref, brier_raw=bs_raw, edge=edge(bs_ref, bs), brier_models=bs_models)


def is_provisional(n: int) -> bool:
    """True while a participant has fewer than 10 settled forecasts (SCORE-2)."""
    return n < PROVISIONAL_BELOW_N


def aggregate_leaderboard(entries: Iterable[ScoreEntry]) -> list[LeaderboardRow]:
    """Rank participants by mean edge (desc), ties → more settled forecasts; mean Brier is column 2.

    Rows tied on both share a rank (1, 2, 2, 4) and are listed by lower mean Brier, then participant id, so the
    order is deterministic. Participants with no entries don't appear.
    """
    totals: dict[str, list[float]] = {}
    for entry in entries:
        _check_finite(entry.brier, "brier")
        _check_finite(entry.edge, "edge")
        brier_sum, edge_sum, n = totals.setdefault(entry.participant, [0.0, 0.0, 0])
        totals[entry.participant] = [brier_sum + entry.brier, edge_sum + entry.edge, n + 1]

    stats = [
        (participant, int(n), edge_sum / n, brier_sum / n)
        for participant, (brier_sum, edge_sum, n) in totals.items()
    ]
    stats.sort(key=lambda s: (-_q(s[2]), -s[1], _q(s[3]), s[0]))

    rows: list[LeaderboardRow] = []
    for position, (participant, n, mean_edge, mean_brier) in enumerate(stats, start=1):
        previous = rows[-1] if rows else None
        tied = previous is not None and _q(previous.mean_edge) == _q(mean_edge) and previous.n == n
        rows.append(
            LeaderboardRow(
                rank=previous.rank if tied else position,
                participant=participant,
                n=n,
                mean_edge=mean_edge,
                mean_brier=mean_brier,
                provisional=is_provisional(n),
            )
        )
    return rows


def _q(value: float) -> float:
    return round(value, _TIE_DECIMALS)


def _check_probability(p: float, name: str) -> None:
    if not (isinstance(p, (int, float)) and math.isfinite(p) and 0.0 <= p <= 1.0):
        raise ValueError(f"{name} must be a probability in [0, 1], got {p!r}")


def _check_outcome(outcome: int) -> int:
    if outcome not in (0, 1) or isinstance(outcome, float):
        raise ValueError(f"outcome must be 0 or 1, got {outcome!r}")
    return int(outcome)


def _check_finite(value: float, name: str) -> None:
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value!r}")

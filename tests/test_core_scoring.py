"""Brier, edge and leaderboard aggregation (SPEC §5.8, SCORE-1, SCORE-2). Expected numbers are worked out by hand in
the comments."""

from __future__ import annotations

import math

import pytest

from app.core.scoring import (
    ForecastScore,
    LeaderboardRow,
    ScoreEntry,
    aggregate_leaderboard,
    brier,
    edge,
    is_provisional,
    score_forecast,
)


@pytest.mark.parametrize(
    ("p", "y", "expected"),
    [
        (0.7, 1, 0.09),  # (0.7 − 1)² = 0.3² = 0.09
        (0.7, 0, 0.49),  # 0.7² = 0.49
        (0.5, 1, 0.25),
        (0.5, 0, 0.25),
        (0.0, 0, 0.0),
        (1.0, 1, 0.0),
        (1.0, 0, 1.0),
        (0.0, 1, 1.0),
        (0.005, 0, 0.000025),  # parser output "0.5%"
        (True, 1, 0.0),  # bools are ints in Python; harmless
    ],
)
def test_brier(p, y, expected):
    assert brier(p, y) == pytest.approx(expected, abs=1e-12)


def test_edge_is_baseline_brier_minus_forecast_brier():
    assert edge(0.3364, 0.09) == pytest.approx(0.2464, abs=1e-12)
    assert edge(0.25, 0.25) == 0.0


def test_score_forecast_outcome_yes():
    # p = 0.70, y = 1, P_ref = 0.42, P_raw = 0.61 (k = 50 of 82), Llama 0.52, Qwen no forecast
    score = score_forecast(0.70, 1, p_ref=0.42, p_raw=0.61, model_ps={"llama": 0.52, "qwen": None})
    assert score.brier == pytest.approx(0.09, abs=1e-12)  # 0.30²
    assert score.brier_ref == pytest.approx(0.3364, abs=1e-12)  # 0.58²
    assert score.brier_raw == pytest.approx(0.1521, abs=1e-12)  # 0.39²
    assert score.edge == pytest.approx(0.2464, abs=1e-12)  # 0.3364 − 0.09: beat the baseline
    assert score.brier_models["llama"] == pytest.approx(0.2304, abs=1e-12)  # 0.48²
    assert score.brier_models["qwen"] is None


def test_score_forecast_outcome_no():
    # same forecast, but the high stayed below T: 0.70² = 0.49 vs baseline 0.42² = 0.1764
    score = score_forecast(0.70, 0, p_ref=0.42)
    assert score.brier == pytest.approx(0.49, abs=1e-12)
    assert score.brier_ref == pytest.approx(0.1764, abs=1e-12)
    assert score.edge == pytest.approx(-0.3136, abs=1e-12)  # lost to the baseline
    assert score.brier_raw is None  # Normal fallback / replay: no raw sims
    assert score.brier_models == {}


def test_forecast_equal_to_baseline_has_zero_edge():
    score = score_forecast(0.42, 1, p_ref=0.42)
    assert score.edge == 0.0
    assert isinstance(score, ForecastScore)


@pytest.mark.parametrize("p", [-0.01, 1.01, math.nan, math.inf, "0.5", None])
def test_invalid_probability_fails_closed(p):
    with pytest.raises(ValueError):
        brier(p, 1)


@pytest.mark.parametrize("y", [2, -1, 0.5, 1.0, None])
def test_invalid_outcome_fails_closed(y):
    with pytest.raises(ValueError):
        brier(0.5, y)


def test_invalid_baseline_or_model_probability_fails_closed():
    with pytest.raises(ValueError):
        score_forecast(0.5, 1, p_ref=1.2)
    with pytest.raises(ValueError):
        score_forecast(0.5, 1, p_ref=0.5, p_raw=-0.1)
    with pytest.raises(ValueError):
        score_forecast(0.5, 1, p_ref=0.5, model_ps={"m": 2.0})


# --- leaderboard ---------------------------------------------------------------------------------------------------


def entries(participant: str, pairs: list[tuple[float, float]]) -> list[ScoreEntry]:
    """`pairs` = [(brier, edge), ...]"""
    return [ScoreEntry(participant, b, e) for b, e in pairs]


def test_leaderboard_ranks_by_mean_edge_then_settled_count():
    board = aggregate_leaderboard(
        entries("alice", [(0.20, 0.10), (0.10, 0.20)])  # mean edge (0.10 + 0.20) / 2 = 0.15, mean Brier 0.15
        + entries("bob", [(0.30, 0.15)] * 3)  # mean edge 0.15 over 3 → ahead of alice on the tie
        + entries("carol", [(0.05, 0.40)])  # mean edge 0.40 → first
        + entries("baseline", [(0.25, 0.0)] * 3)  # the baseline row is always 0.000
        + entries("dave", [(0.60, -0.10)])
    )
    assert [row.participant for row in board] == ["carol", "bob", "alice", "baseline", "dave"]
    assert [row.rank for row in board] == [1, 2, 3, 4, 5]
    alice = board[2]
    assert alice == LeaderboardRow(
        rank=3, participant="alice", n=2, mean_edge=pytest.approx(0.15), mean_brier=pytest.approx(0.15),
        provisional=True,
    )
    assert board[3].mean_edge == 0.0 and board[3].mean_brier == pytest.approx(0.25)


def test_leaderboard_float_noise_still_ties_on_edge():
    # (0.1 + 0.2) / 2 = 0.15000000000000002 in floats; it must still tie with an exact 0.15
    board = aggregate_leaderboard(entries("x", [(0.1, 0.1), (0.1, 0.2)]) + entries("y", [(0.1, 0.15)] * 2))
    assert board[0].rank == board[1].rank == 1


def test_full_ties_share_a_rank_and_list_by_lower_brier_then_id():
    board = aggregate_leaderboard(
        entries("zed", [(0.10, 0.05)])
        + entries("erin", [(0.20, 0.05)])
        + entries("frank", [(0.10, 0.05)])
        + entries("gus", [(0.10, 0.01)])
    )
    assert [(row.participant, row.rank) for row in board] == [("frank", 1), ("zed", 1), ("erin", 1), ("gus", 4)]


def test_provisional_until_ten_settled():
    assert is_provisional(0) and is_provisional(9)
    assert not is_provisional(10) and not is_provisional(25)
    board = aggregate_leaderboard(entries("nine", [(0.2, 0.01)] * 9) + entries("ten", [(0.2, 0.01)] * 10))
    by_name = {row.participant: row for row in board}
    assert by_name["nine"].provisional is True
    assert by_name["ten"].provisional is False
    assert board[0].participant == "ten"  # same mean edge, more settled forecasts


def test_empty_leaderboard():
    assert aggregate_leaderboard([]) == []


def test_non_finite_entries_fail_closed():
    with pytest.raises(ValueError):
        aggregate_leaderboard([ScoreEntry("x", math.nan, 0.0)])

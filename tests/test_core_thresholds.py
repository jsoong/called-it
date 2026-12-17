"""Threshold selection (SPEC §5.4, CORE-2). Probabilities in the tables are hand-computed from a standard normal table
with σ_floor = 2.5 °F and c = 0.5 (daily highs): `P(T) = 1 − Φ((T − 0.5 − x̂) / 2.5)`."""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from app.core.reference import p_ref
from app.core.thresholds import (
    BAND_TARGETS,
    band_for,
    candidate_thresholds,
    is_valid_probability,
    pick_threshold,
    question_slot,
    threshold_options,
    valid_thresholds,
)

TABLE = 5e-5


def normal(anchor: float, sigma: float = 2.5, c: float = 0.5):
    return lambda t: p_ref(anchor, t, sigma_floor_f=sigma, continuity=c).p_ref


def table(values: dict[int, float]):
    return lambda t: values[t]


@pytest.mark.parametrize(
    ("anchor", "expected"),
    [
        (41.0, list(range(39, 45))),  # ⌊41⌋ − 2 … ⌈41⌉ + 3
        (41.3, list(range(39, 46))),
        (41.5, list(range(39, 46))),
        (41.7, list(range(39, 46))),
        (-3.5, list(range(-6, 1))),  # ⌊−3.5⌋ = −4, ⌈−3.5⌉ = −3
    ],
)
def test_candidate_range(anchor, expected):
    assert candidate_thresholds(anchor) == expected


def test_candidate_range_rejects_non_finite_anchor():
    with pytest.raises(ValueError):
        candidate_thresholds(math.nan)


@pytest.mark.parametrize(
    ("p", "valid"),
    [(0.15, True), (0.85, True), (0.5, True), (0.1499, False), (0.8501, False), (0.0, False), (math.nan, False)],
)
def test_valid_range_is_inclusive(p, valid):
    assert is_valid_probability(p) is valid


# Hand table: anchor → {T: P(T)} for every candidate (z = (T − 0.5 − x̂) / 2.5), then the pick per band.
FRACTIONAL_ANCHORS = {
    41.3: (
        {39: 0.8686, 40: 0.7642, 41: 0.6255, 42: 1 - 0.5319, 43: 1 - 0.6844, 44: 1 - 0.8106, 45: 1 - 0.8997},
        {"low": 43, "mid": 42, "high": 40},
    ),
    41.5: (
        {39: 0.8849, 40: 0.7881, 41: 0.6554, 42: 0.5, 43: 1 - 0.6554, 44: 1 - 0.7881, 45: 1 - 0.8849},
        {"low": 43, "mid": 42, "high": 41},
    ),
    41.7: (
        {39: 0.8997, 40: 0.8106, 41: 0.6844, 42: 0.5319, 43: 1 - 0.6255, 44: 1 - 0.7642, 45: 1 - 0.8686},
        {"low": 44, "mid": 42, "high": 41},
    ),
}


@pytest.mark.parametrize("anchor", sorted(FRACTIONAL_ANCHORS))
def test_fractional_anchor_probabilities_and_valid_set(anchor):
    hand, _ = FRACTIONAL_ANCHORS[anchor]
    options = threshold_options(anchor, normal(anchor))
    assert [o.threshold_f for o in options] == sorted(hand)
    for option in options:
        assert option.p_ref == pytest.approx(hand[option.threshold_f], abs=TABLE)
    # 39 and 45 fall outside [0.15, 0.85] for all three anchors; 40–44 are inside
    assert [o.threshold_f for o in valid_thresholds(anchor, normal(anchor))] == [40, 41, 42, 43, 44]


@pytest.mark.parametrize("anchor", sorted(FRACTIONAL_ANCHORS))
@pytest.mark.parametrize("band", ["low", "mid", "high"])
def test_fractional_anchor_pick_per_band(anchor, band):
    _, picks = FRACTIONAL_ANCHORS[anchor]
    pick = pick_threshold(anchor, band, normal(anchor))
    assert pick is not None
    assert pick.threshold_f == picks[band]
    assert pick.band == band and pick.target_p == BAND_TARGETS[band]
    assert is_valid_probability(pick.p_ref)
    assert len(pick.options) == 7


def test_integer_anchor_tie_goes_to_lower_threshold():
    # x̂ = 41: P(41) = Φ(0.2) = 0.5793 and P(42) = 1 − Φ(0.2) = 0.4207 are both 0.0793 from 0.50
    pick = pick_threshold(41.0, "mid", normal(41.0))
    assert pick is not None and pick.threshold_f == 41
    # every candidate is valid here: P(39) = 0.8413, P(44) = 0.1587
    assert [o.threshold_f for o in valid_thresholds(41.0, normal(41.0))] == list(range(39, 45))


def test_float_noise_does_not_break_a_tie():
    # 40 is 1e-12 farther from 0.50 than 41, which is noise: still a tie, so the lower T wins
    p = {t: 0.9 for t in range(38, 45)} | {40: 0.55 + 1e-12, 41: 0.45}
    pick = pick_threshold(40.0, "mid", table(p))
    assert pick is not None and pick.threshold_f == 40


def test_closest_valid_threshold_wins_over_invalid_closer_one():
    # 39 (0.86) is 0.16 from the 0.70 target and 40 (0.15) is 0.55 away, but only valid candidates count
    p = {t: 0.97 for t in range(38, 44)} | {39: 0.86, 40: 0.15}
    pick = pick_threshold(40.0, "high", table(p))
    assert pick is not None and pick.threshold_f == 40 and pick.p_ref == 0.15


def test_hourly_question_without_continuity():
    # H1: σ = 1.5, c = 0, x̂ = 38.5 → P(37) = Φ(1) = 0.8413, P(38) = Φ(1/3), P(39) = 1 − Φ(1/3), P(40) = 0.1587
    hourly = normal(38.5, sigma=1.5, c=0.0)
    assert [o.threshold_f for o in valid_thresholds(38.5, hourly)] == [37, 38, 39, 40]
    assert pick_threshold(38.5, "mid", hourly).threshold_f == 38  # 38 and 39 tie at 0.1306 from 0.50 → lower T
    assert pick_threshold(38.5, "high", hourly).threshold_f == 38
    assert pick_threshold(38.5, "low", hourly).threshold_f == 39


def test_no_valid_threshold_means_no_question():
    # a very narrow spread puts every candidate near 0 or 1
    assert pick_threshold(41.25, "mid", normal(41.25, sigma=0.1)) is None
    assert valid_thresholds(41.25, normal(41.25, sigma=0.1)) == []
    assert pick_threshold(40.0, "low", table({t: 0.97 for t in range(38, 44)})) is None


def test_band_cycles_by_date_and_slot():
    # date(2026, 12, 18).toordinal() = 739968, which is divisible by 3
    friday = date(2026, 12, 18)
    assert band_for(friday, question_slot("D1")) == "mid"
    assert band_for(friday, question_slot("D2")) == "high"
    assert band_for(friday, question_slot("H1", 0)) == "low"
    assert band_for(friday, question_slot("H1", 1)) == "mid"
    assert band_for(friday, question_slot("H1", 2)) == "high"
    assert band_for(date(2026, 12, 17), question_slot("D1")) == "low"
    assert band_for(date(2026, 12, 19), question_slot("D1")) == "high"


def test_band_cycle_covers_all_bands_every_three_days_and_differs_between_cities():
    start = date(2026, 12, 14)
    for offset in range(30):
        day = start + timedelta(days=offset)
        assert band_for(day, 0) != band_for(day, 1)
        assert {band_for(day + timedelta(days=k), 0) for k in range(3)} == {"low", "mid", "high"}


def test_question_slots():
    assert question_slot("D1") == 0
    assert question_slot("D2") == 1
    assert [question_slot("H1", i) for i in range(3)] == [2, 3, 4]
    for bad in [("H1", None), ("H1", 3), ("H1", -1), ("S0", None), ("X9", None)]:
        with pytest.raises(ValueError):
            question_slot(*bad)

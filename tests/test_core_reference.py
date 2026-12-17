"""Normal-form reference `P_ref` (SPEC §5.3 steps 4 and 6). Expected values are hand-computed from a standard normal
table: `P = 1 − Φ(z)`, `z = (T − c − x̂) / σ_floor`, so they check the code, not the code against itself."""

from __future__ import annotations

import math

import pytest

from app.core.reference import (
    EnsembleMembers,
    continuity_for,
    normal_cdf,
    p_ref,
    p_ref_normal,
    sigma_floor_for,
)

TABLE = 5e-5  # standard normal tables give 4 decimals


@pytest.mark.parametrize(
    ("anchor", "threshold", "sigma", "c", "expected", "why"),
    [
        (41.0, 42, 2.5, 0.5, 1 - 0.5793, "z = (42 - 0.5 - 41) / 2.5 = 0.2"),
        (41.0, 42, 2.5, 0.0, 1 - 0.6554, "no continuity: z = (42 - 41) / 2.5 = 0.4"),
        (41.0, 40, 2.5, 0.5, 0.7257, "below the anchor: z = -0.6, P = Φ(0.6)"),
        (41.0, 39, 2.5, 0.5, 0.8413, "z = -1.0"),
        (41.0, 44, 2.5, 0.5, 1 - 0.8413, "z = +1.0"),
        (37.5, 39, 1.5, 0.0, 1 - 0.8413, "H1 prior σ = 1.5, c = 0: z = 1.0"),
        (37.5, 39, 1.5, 0.5, 1 - 0.7475, "same with c = 0.5: z = 2/3"),
        (44.0, 45, 2.5, 0.5, 1 - 0.5793, "Blind Replay v1 style: NBS max 44 °F, T = 45, KMDW σ = 2.5"),
        (78.7, 80, 1.6, 0.5, 1 - 0.6915, "KMIA prior σ = 1.6: z = 0.8 / 1.6 = 0.5"),
    ],
)
def test_normal_p_ref_matches_hand_computed_values(anchor, threshold, sigma, c, expected, why):
    assert p_ref_normal(anchor, threshold, sigma, c) == pytest.approx(expected, abs=TABLE), why


def test_threshold_at_anchor_plus_continuity_is_exactly_one_half():
    assert p_ref_normal(41.5, 42, 2.5, 0.5) == 0.5
    assert p_ref_normal(38.0, 38, 1.5, 0.0) == 0.5


def test_continuity_correction_raises_the_chance_of_reaching_t():
    with_c = p_ref_normal(41.0, 43, 2.5, 0.5)
    without_c = p_ref_normal(41.0, 43, 2.5, 0.0)
    assert with_c > without_c
    # c = 0.5 is the same as lowering T by half a degree with no correction
    assert with_c == pytest.approx(p_ref_normal(41.0, 42.5, 2.5, 0.0), abs=1e-15)


def test_p_ref_decreases_as_threshold_rises_and_is_symmetric():
    values = [p_ref_normal(41.3, t, 2.5, 0.5) for t in range(30, 54)]
    assert all(a > b for a, b in zip(values, values[1:]))
    # mirror thresholds around x̂ + c sum to 1
    assert p_ref_normal(41.0, 40, 2.5, 0.5) + p_ref_normal(41.0, 43, 2.5, 0.5) == pytest.approx(1.0, abs=1e-12)


def test_wider_floor_pulls_probabilities_toward_one_half():
    narrow = p_ref_normal(41.0, 44, 1.5, 0.5)
    wide = p_ref_normal(41.0, 44, 2.5, 0.5)
    assert narrow < wide < 0.5


def test_normal_cdf_basics():
    assert normal_cdf(0.0) == 0.5
    assert normal_cdf(1.96) == pytest.approx(0.9750, abs=TABLE)
    assert normal_cdf(-1.0) == pytest.approx(1 - normal_cdf(1.0), abs=1e-15)


@pytest.mark.parametrize("sigma", [0.0, -1.0, math.nan, math.inf])
def test_bad_sigma_floor_fails_closed(sigma):
    with pytest.raises(ValueError):
        p_ref_normal(41.0, 42, sigma, 0.5)


@pytest.mark.parametrize("anchor", [math.nan, math.inf, -math.inf])
def test_non_finite_anchor_fails_closed(anchor):
    with pytest.raises(ValueError):
        p_ref_normal(anchor, 42, 2.5, 0.5)


def test_entry_point_without_members_is_the_normal_form():
    ref = p_ref(41.0, 42, sigma_floor_f=2.5, continuity=0.5)
    assert ref.p_ref == p_ref_normal(41.0, 42, 2.5, 0.5)
    assert ref.method == "normal"
    assert ref.ens_families == "NONE"
    assert ref.members_used == 0
    assert ref.m_raw == 0
    assert ref.k_raw is None and ref.p_raw is None and ref.sigma_a is None and ref.inter_model_gap_f is None
    assert ref.sigma_floor_f == 2.5
    assert ref.threshold_f == 42


def test_entry_point_with_empty_families_is_the_normal_form():
    ref = p_ref(41.0, 42, sigma_floor_f=2.5, continuity=0.5, members=EnsembleMembers())
    assert ref.method == "normal"
    assert ref.p_ref == p_ref_normal(41.0, 42, 2.5, 0.5)


def test_ensemble_members_labels_and_counts():
    assert EnsembleMembers().families == "NONE"
    assert EnsembleMembers().count == 0
    both = EnsembleMembers.of(ecmwf=[40.0] * 51, gefs=[46] * 31)
    assert both.families == "ECMWF+GEFS" and both.count == 82
    assert isinstance(both.gefs[0], float)
    assert EnsembleMembers.of(gefs=[46.0] * 31).families == "GEFS"
    assert EnsembleMembers.of(ecmwf=[40.0] * 51).families == "ECMWF"


def test_sigma_floor_priors_by_station_and_kind():
    assert sigma_floor_for("KNYC", "daily_high") == 2.5
    assert sigma_floor_for("KMDW", "daily_high") == 2.5
    assert sigma_floor_for("KMIA", "daily_high") == 1.6
    assert sigma_floor_for("KLAX", "daily_high") == 2.0
    assert sigma_floor_for("KNYC", "hourly_temp") == 1.5


def test_unknown_station_or_kind_fails_closed():
    with pytest.raises(KeyError):
        sigma_floor_for("KXYZ", "daily_high")
    with pytest.raises(KeyError):
        sigma_floor_for("KNYC", "weekly_low")


def test_continuity_by_kind():
    assert continuity_for("daily_high") == 0.5
    assert continuity_for("hourly_temp") == 0.0

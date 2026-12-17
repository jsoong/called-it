"""Ensemble-member reference (SPEC §5.3 steps 1–3 and 5, T02B): per-model demeaning, spread floor, raw sims.

Most expected values are member counts worked out by hand in the comments (which recentered members land on which
side of `T − c`), plus simple square roots for `σ_a`, so the tests check the code rather than the code against
itself. The Normal-form agreement tests compare with T02's `p_ref_normal` and its no-members entry point.
"""

from __future__ import annotations

import json
import math
import random
import statistics
from pathlib import Path
from statistics import NormalDist

import pytest

from app.core.reference import (
    SIGMA_A_MIN_F,
    EnsembleMembers,
    count_reaching,
    demeaned_anomalies,
    floor_scale,
    inter_model_gap,
    p_ref,
    p_ref_normal,
    pooled_sigma,
    recentered_members,
    sigma_floor_for,
)
from app.core.thresholds import candidate_thresholds, pick_threshold

OPENMETEO_FIXTURES = Path(__file__).parent / "fixtures" / "openmeteo"


def repeat(*pairs: tuple[float, int]) -> list[float]:
    """Members from `(value, how many)` pairs: `repeat((39.0, 17), (40.0, 17))`."""
    return [value for value, n in pairs for _ in range(n)]


def daily(anchor: float, threshold: float, members: EnsembleMembers, floor: float = 2.5):
    """`p_ref` for a daily-high question (continuity 0.5)."""
    return p_ref(anchor, threshold, sigma_floor_f=floor, continuity=0.5, members=members)


# ---------------------------------------------------------------------------------------------------- bimodal case
# ECMWF clumps around 40 °F, GEFS around 46 °F; inside each family the members sit one degree either side of the
# family's own mean. NBM says 44 °F. Per-model anomalies: ECMWF −1/0/+1 (17 each), GEFS −1 (10), 0 (11), +1 (10),
# pooled −1 ×27, 0 ×28, +1 ×27 → σ_a = √(54/82) = 0.8115. Floor 2.5 → factor 2.5/0.8115 = 3.0807, so the
# recentered members are 44 − 3.08 = 40.92 (27), 44.00 (28) and 47.08 (27).
BIMODAL_ECMWF = repeat((39.0, 17), (40.0, 17), (41.0, 17))
BIMODAL_GEFS = repeat((45.0, 10), (46.0, 11), (47.0, 10))
BIMODAL = EnsembleMembers.of(BIMODAL_ECMWF, BIMODAL_GEFS)
BIMODAL_SIGMA_A = math.sqrt(54 / 82)


def test_bimodal_anomalies_are_demeaned_per_model_and_pooled_around_zero():
    anomalies = demeaned_anomalies(BIMODAL)
    assert anomalies[:51] == tuple(repeat((-1.0, 17), (0.0, 17), (1.0, 17)))  # ECMWF first, minus 40
    assert anomalies[51:] == tuple(repeat((-1.0, 10), (0.0, 11), (1.0, 10)))  # GEFS, minus 46
    assert math.fsum(anomalies) == 0.0
    assert pooled_sigma(anomalies) == pytest.approx(BIMODAL_SIGMA_A, abs=1e-12)
    # The 6 °F gap between the clumps adds nothing to σ_a; one pooled mean would have called it 3 °F of spread.
    assert statistics.pstdev(BIMODAL.pooled) > 3.0


@pytest.mark.parametrize(
    ("threshold", "k"),
    [
        (41, 82),  # T − c = 40.5: all three groups (40.92, 44, 47.08)
        (42, 55),  # 41.5: the 28 at 44 and the 27 at 47.08
        (44, 55),  # 43.5: same
        (45, 27),  # 44.5: only 47.08
        (47, 27),  # 46.5: same
        (48, 0),  # 47.5: none
    ],
)
def test_bimodal_baseline_counts_recentered_members(threshold, k):
    ref = daily(44.0, threshold, BIMODAL)
    assert ref.method == "members"
    assert ref.p_ref == k / 82
    assert ref.sigma_a == pytest.approx(BIMODAL_SIGMA_A, abs=1e-12)


def test_bimodal_baseline_is_centered_on_the_anchor_not_on_the_clump_midpoint():
    recentered = recentered_members(44.0, 2.5, BIMODAL)
    assert statistics.median(recentered) == pytest.approx(44.0, abs=1e-12)
    assert statistics.fmean(recentered) == pytest.approx(44.0, abs=1e-12)
    # 50% sits between T = 44 and T = 45 (x̂ + c = 44.5), and the two straddling thresholds mirror each other,
    # exactly as in T02's Normal form: 55/82 + 27/82 = 1.
    p44, p45 = daily(44.0, 44, BIMODAL).p_ref, daily(44.0, 45, BIMODAL).p_ref
    assert p44 > 0.5 > p45
    assert p44 + p45 == pytest.approx(1.0, abs=1e-15)
    assert p_ref_normal(44.0, 44, 2.5, 0.5) + p_ref_normal(44.0, 45, 2.5, 0.5) == pytest.approx(1.0, abs=1e-15)
    # The raw clump midpoint is 3466/82 = 42.27 °F. Centered there, 50% would fall between T = 42 and T = 43;
    # instead those two read the same 55/82.
    assert statistics.fmean(BIMODAL.pooled) == pytest.approx(3466 / 82)
    assert daily(44.0, 42, BIMODAL).p_ref == daily(44.0, 43, BIMODAL).p_ref == 55 / 82


def test_bimodal_baseline_moves_with_the_anchor():
    # x̂ = 42 shifts every recentered member down 2 °F: the 50% point moves from 44.5 to 42.5 with it.
    assert (daily(42.0, 42, BIMODAL).p_ref, daily(42.0, 43, BIMODAL).p_ref) == (55 / 82, 27 / 82)


def naive_pooled_p_ref(anchor: float, threshold: float, floor: float, c: float, values: list[float]) -> float:
    """What one pooled mean would give: the 51-vs-31 clump distortion that per-model demeaning removes."""
    mean = statistics.fmean(values)
    anomalies = [x - mean for x in values]
    spread = statistics.pstdev(anomalies)
    scale = max(spread, floor) / spread
    return sum(anchor + scale * a >= threshold - c for a in anomalies) / len(values)


def test_bimodal_contrast_with_one_pooled_mean():
    # One pooled mean (42.27) turns the clumps into a 3.02 °F "spread" (no floor needed) and leaves a hole at the
    # anchor: members land at 40.7–42.7 (ECMWF) and 46.7–48.7 (GEFS), so T = 44 and T = 45 both read 31/82.
    pooled = BIMODAL_ECMWF + BIMODAL_GEFS
    assert naive_pooled_p_ref(44.0, 44, 2.5, 0.5, pooled) == 31 / 82
    assert naive_pooled_p_ref(44.0, 45, 2.5, 0.5, pooled) == 31 / 82
    # Per-model demeaning gives a single hump on x̂ instead.
    assert (daily(44.0, 44, BIMODAL).p_ref, daily(44.0, 45, BIMODAL).p_ref) == (55 / 82, 27 / 82)


def test_bimodal_raw_sims_and_inter_model_gap():
    # Raw members are untouched: T = 44 (T − c = 43.5) is reached by every GEFS member (45–47), no ECMWF member.
    ref = daily(44.0, 44, BIMODAL)
    assert (ref.k_raw, ref.m_raw, ref.p_raw) == (31, 82, 31 / 82)
    assert ref.inter_model_gap_f == -6.0  # mean(ECMWF) − mean(GEFS) = 40 − 46
    assert ref.ens_families == "ECMWF+GEFS" and ref.members_used == 82 and ref.sigma_floor_f == 2.5
    assert ref.threshold_f == 44
    assert daily(44.0, 41, BIMODAL).k_raw == 31 + 17  # 40.5: GEFS + the ECMWF 41s
    assert daily(44.0, 40, BIMODAL).k_raw == 31 + 34  # 39.5: GEFS + the ECMWF 40s and 41s
    assert daily(44.0, 48, BIMODAL).k_raw == 0  # 47.5: above every member


# ------------------------------------------------------------------------------------------------- spread floor
# Both families one degree either side of their own means: ECMWF 39/40/41 (25/1/25), GEFS 41/42/43 (15/1/15).
# Pooled anomalies −1 ×40, 0 ×2, +1 ×40 → σ_a = √(80/82) = 0.98773 (ddof = 0; ddof = 1 would be √(80/81)).
FLOOR_CASE = EnsembleMembers.of(repeat((39.0, 25), (40.0, 1), (41.0, 25)), repeat((41.0, 15), (42.0, 1), (43.0, 15)))
FLOOR_SIGMA_A = math.sqrt(80 / 82)


def test_sigma_a_is_the_population_sd():
    ref = daily(44.0, 45, FLOOR_CASE)
    assert ref.sigma_a == pytest.approx(math.sqrt(80 / 82), abs=1e-12)
    assert abs(ref.sigma_a - math.sqrt(80 / 81)) > 1e-3


@pytest.mark.parametrize(
    ("threshold", "k"),
    [
        (41, 82),  # T − c = 40.5: 41.47, 44 and 46.53 all reach it
        (42, 42),  # 41.5: the bottom 40 sit at 41.47 and miss; 2 + 40 reach
        (46, 40),  # 45.5: unstretched, the top group would sit at 45.0 and miss; stretched to 46.53 it reaches
        (47, 40),  # 46.5: 46.53 still reaches
        (48, 0),  # 47.5: none
    ],
)
def test_floor_stretches_an_under_dispersed_ensemble(threshold, k):
    # Floor 2.5 > σ_a: factor 2.5/0.98773 = 2.5311 → recentered 41.47 (40), 44.00 (2), 46.53 (40).
    ref = daily(44.0, threshold, FLOOR_CASE)
    assert ref.method == "members"
    assert ref.p_ref == k / 82


def test_floor_recentered_members_have_mean_anchor_and_sd_floor():
    factor = 2.5 / FLOOR_SIGMA_A
    assert floor_scale(FLOOR_SIGMA_A, 2.5) == pytest.approx(factor, abs=1e-12)
    recentered = recentered_members(44.0, 2.5, FLOOR_CASE)
    assert len(recentered) == 82
    assert statistics.fmean(recentered) == pytest.approx(44.0, abs=1e-12)
    assert statistics.pstdev(recentered) == pytest.approx(2.5, abs=1e-12)
    assert sorted({round(x, 9) for x in recentered}) == [round(44.0 - factor, 9), 44.0, round(44.0 + factor, 9)]


def test_floor_never_narrows_a_wider_ensemble():
    # Floor 0.5 < σ_a: factor exactly 1, members keep their own spread (x̃ = x̂ + a).
    assert floor_scale(FLOOR_SIGMA_A, 0.5) == 1.0
    assert floor_scale(FLOOR_SIGMA_A, FLOOR_SIGMA_A) == 1.0  # floor equal to σ_a: also unchanged
    recentered = recentered_members(44.0, 0.5, FLOOR_CASE)
    assert recentered == tuple(44.0 + a for a in demeaned_anomalies(FLOOR_CASE))
    assert statistics.pstdev(recentered) == pytest.approx(FLOOR_SIGMA_A, abs=1e-12)
    # Recentered 43.0 (40), 44.0 (2), 45.0 (40):
    assert daily(44.0, 46, FLOOR_CASE, floor=0.5).p_ref == 0.0  # 45.5: the top group at 45.0 misses
    assert daily(44.0, 45, FLOOR_CASE, floor=0.5).p_ref == 40 / 82  # 44.5: only the 45.0s reach
    assert daily(44.0, 44, FLOOR_CASE, floor=0.5).p_ref == 42 / 82  # 43.5: the 44.0s and 45.0s


@pytest.mark.parametrize("floor", [0.5, 1.5, 2.0, 2.5, 4.0])
def test_recentered_sd_is_the_larger_of_sigma_a_and_the_floor(floor):
    recentered = recentered_members(41.3, floor, BIMODAL)
    assert statistics.pstdev(recentered) == pytest.approx(max(BIMODAL_SIGMA_A, floor), abs=1e-12)
    assert statistics.fmean(recentered) == pytest.approx(41.3, abs=1e-12)


def test_wider_floor_moves_tail_chances_toward_one_half():
    # T = 47 (46.5) is 2.5 °F above x̂ = 44: only the stretched top group reaches it, and only once the floor
    # stretches the ±1 anomalies past 2.5 °F.
    assert daily(44.0, 47, FLOOR_CASE, floor=2.0).p_ref == 0.0  # factor 2.02 → top at 46.02
    assert daily(44.0, 47, FLOOR_CASE, floor=2.5).p_ref == 40 / 82  # factor 2.53 → top at 46.53


# ---------------------------------------------------------------------------------------------- σ_a = 0 fallback
def test_flat_families_fall_back_to_the_normal_form_and_keep_the_raw_count():
    # Every ECMWF member 40.1 °F, every GEFS member 46.3 °F: 6.2 °F apart, but no spread inside either family, so
    # nothing but float noise from the means is left after per-model demeaning.
    flat = EnsembleMembers.of([40.1] * 51, [46.3] * 31)
    # Raw: T − c = 39.5 → all 82; 40.5 and 43.5 → the 31 GEFS members; 46.5 → none.
    for threshold, k_raw in [(40, 82), (41, 31), (44, 31), (47, 0)]:
        ref = daily(44.0, threshold, flat)
        assert ref.method == "normal"
        assert ref.p_ref == p_ref_normal(44.0, threshold, 2.5, 0.5)
        assert ref.sigma_a < SIGMA_A_MIN_F
        assert (ref.k_raw, ref.m_raw, ref.p_raw) == (k_raw, 82, k_raw / 82)
        assert (ref.ens_families, ref.members_used) == ("ECMWF+GEFS", 82)
        assert ref.inter_model_gap_f == pytest.approx(-6.2, abs=1e-12)


def test_flat_single_family_falls_back_too():
    ref = p_ref(38.0, 39, sigma_floor_f=1.5, continuity=0.0, members=EnsembleMembers.of(gefs=[37.0] * 31))
    assert (ref.method, ref.sigma_a) == ("normal", 0.0)
    assert ref.p_ref == p_ref_normal(38.0, 39, 1.5, 0.0)
    assert (ref.k_raw, ref.m_raw, ref.p_raw, ref.ens_families, ref.inter_model_gap_f) == (0, 31, 0.0, "GEFS", None)


def test_one_member_per_family_has_no_spread():
    # Each lone member is its family's mean, so nothing is left after demeaning: Normal form, raw count still 1 of 2.
    ref = daily(44.0, 44, EnsembleMembers.of([41.0], [46.0]))
    assert (ref.method, ref.sigma_a, ref.k_raw, ref.m_raw, ref.inter_model_gap_f) == ("normal", 0.0, 1, 2, -5.0)
    assert ref.p_ref == p_ref_normal(44.0, 44, 2.5, 0.5)


@pytest.mark.parametrize(
    ("spread", "method"),
    [(0.0, "normal"), (1e-12, "normal"), (1e-6, "members"), (0.1, "members")],
)
def test_sigma_a_cutoff_separates_float_noise_from_real_spread(spread, method):
    members = EnsembleMembers.of(gefs=[45.0 - spread] * 15 + [45.0] + [45.0 + spread] * 15)
    ref = daily(45.0, 46, members)
    assert ref.method == method
    assert (ref.sigma_a < SIGMA_A_MIN_F) == (method == "normal")


def test_a_tiny_real_spread_is_still_stretched_to_the_floor():
    members = EnsembleMembers.of(gefs=[45.0 - 1e-6] * 15 + [45.0] + [45.0 + 1e-6] * 15)
    assert statistics.pstdev(recentered_members(45.0, 2.5, members)) == pytest.approx(2.5, abs=1e-6)


def test_recentering_needs_members_with_spread():
    with pytest.raises(ValueError):
        recentered_members(44.0, 2.5, EnsembleMembers.of([40.1] * 51, [46.3] * 31))
    with pytest.raises(ValueError):
        recentered_members(44.0, 2.5, EnsembleMembers())
    for sigma_a in (0.0, 1e-12, -1.0, math.nan, math.inf):
        with pytest.raises(ValueError):
            floor_scale(sigma_a, 2.5)


# ------------------------------------------------------------------------------------------ continuity correction
# GEFS alone in half-degree steps: 41.5 (10), 42.0 (11), 42.5 (10); mean exactly 42.0, σ_a = √(5/31) = 0.40. With
# x̂ = 42.0 and a floor below σ_a (factor 1) the recentered members equal the raw ones, so P_ref and P_raw count the
# same values, and members sitting exactly on T − c show the tie rule (≥ counts).
HALF_STEPS = EnsembleMembers.of(gefs=repeat((41.5, 10), (42.0, 11), (42.5, 10)))


@pytest.mark.parametrize(
    ("threshold", "c", "k"),
    [
        (42, 0.5, 31),  # daily: T − c = 41.5, every member (the 41.5s tie and count)
        (43, 0.5, 10),  # 42.5: only the 42.5s (tie)
        (44, 0.5, 0),  # 43.5: none
        (41, 0.0, 31),  # H1, no correction: T − c = 41.0, every member
        (42, 0.0, 21),  # 42.0: the 42.0s (tie) and the 42.5s
        (43, 0.0, 0),  # 43.0: none
    ],
)
def test_continuity_correction_on_members(threshold, c, k):
    assert recentered_members(42.0, 0.25, HALF_STEPS) == HALF_STEPS.gefs
    ref = p_ref(42.0, threshold, sigma_floor_f=0.25, continuity=c, members=HALF_STEPS)
    assert ref.method == "members"
    assert (ref.p_ref, ref.k_raw, ref.p_raw) == (k / 31, k, k / 31)


def test_half_degree_correction_equals_lowering_t_by_half_a_degree():
    for members in (BIMODAL, FLOOR_CASE, HALF_STEPS):
        for threshold in range(36, 50):
            with_c = p_ref(42.0, threshold, sigma_floor_f=1.5, continuity=0.5, members=members)
            lowered = p_ref(42.0, threshold - 0.5, sigma_floor_f=1.5, continuity=0.0, members=members)
            no_c = p_ref(42.0, threshold, sigma_floor_f=1.5, continuity=0.0, members=members)
            assert (with_c.p_ref, with_c.k_raw) == (lowered.p_ref, lowered.k_raw)
            assert with_c.p_ref >= no_c.p_ref and with_c.k_raw >= no_c.k_raw


@pytest.mark.parametrize(
    ("members", "anchor", "threshold", "c", "floor", "k"),
    [
        # GEFS 30.1/30.2/30.3 (10/11/10): the family mean computes as 30.2 + 3.6e-15, so the 11 middle members get an
        # anomaly of −3.6e-15 instead of 0; stretched by the floor (×31) and recentered on x̂ = 41.5 they land at
        # 41.4999999999999 instead of exactly on T − c = 41.5. A tie counts: 10 + 11 = 21 of 31.
        (EnsembleMembers.of(gefs=repeat((30.1, 10), (30.2, 11), (30.3, 10))), 41.5, 42, 0.5, 2.5, 21),
        # ECMWF 28.4/32.1/35.8 (17 each): σ_a = 3.02 > floor 1.5 (factor 1). x̂ = 32.3, H1 (c = 0), T = 36: the top
        # group is exactly 32.3 + 3.7 = 36.0 but computes as 35.99999999999999. A tie counts: 17 of 51.
        (EnsembleMembers.of(repeat((28.4, 17), (32.1, 17), (35.8, 17))), 32.3, 36, 0.0, 1.5, 17),
    ],
)
def test_members_exactly_on_t_minus_c_count_despite_float_noise(members, anchor, threshold, c, floor, k):
    cutoff = threshold - c
    assert any(0.0 < cutoff - x < 1e-9 for x in recentered_members(anchor, floor, members))  # the noise is real
    assert p_ref(anchor, threshold, sigma_floor_f=floor, continuity=c, members=members).p_ref == k / members.count


def test_count_reaching_tie_rule():
    assert count_reaching([41.4, 41.5, 41.6], 41.5) == 2
    assert count_reaching([41.5 - 1e-12], 41.5) == 1  # float noise below T − c: a tie, counts
    assert count_reaching([41.5 - 1e-6], 41.5) == 0  # a real miss
    assert count_reaching([], 41.5) == 0


# --------------------------------------------------------------------------------------------- one family alone
def test_gefs_only_runs_on_its_31_members():
    # GEFS 45/46/47 (10/11/10): σ_a = √(20/31) = 0.8032, factor 2.5/0.8032 = 3.1125 → recentered on x̂ = 44:
    # 40.89 (10), 44.00 (11), 47.11 (10).
    gefs_only = EnsembleMembers.of(gefs=BIMODAL_GEFS)
    for threshold, k in {41: 31, 44: 21, 45: 10, 47: 10, 48: 0}.items():
        ref = daily(44.0, threshold, gefs_only)
        assert (ref.method, ref.p_ref) == ("members", k / 31)
        assert (ref.ens_families, ref.members_used, ref.m_raw, ref.inter_model_gap_f) == ("GEFS", 31, 31, None)
        assert ref.sigma_a == pytest.approx(math.sqrt(20 / 31), abs=1e-12)
    # Raw sims over 31: T = 44 (43.5) → all 31 (45–47); T = 47 (46.5) → the ten 47s.
    assert (daily(44.0, 44, gefs_only).k_raw, daily(44.0, 44, gefs_only).p_raw) == (31, 1.0)
    assert (daily(44.0, 47, gefs_only).k_raw, daily(44.0, 47, gefs_only).p_raw) == (10, 10 / 31)


def test_ecmwf_only_runs_on_its_51_members():
    # ECMWF 39/40/41 (17 each): σ_a = √(34/51) = 0.8165, factor 3.0619 → recentered on x̂ = 44:
    # 40.94 (17), 44.00 (17), 47.06 (17).
    ecmwf_only = EnsembleMembers.of(ecmwf=BIMODAL_ECMWF)
    for threshold, k in {41: 51, 44: 34, 45: 17, 47: 17, 48: 0}.items():
        ref = daily(44.0, threshold, ecmwf_only)
        assert (ref.method, ref.p_ref) == ("members", k / 51)
        assert (ref.ens_families, ref.members_used, ref.m_raw, ref.inter_model_gap_f) == ("ECMWF", 51, 51, None)
        assert ref.sigma_a == pytest.approx(math.sqrt(34 / 51), abs=1e-12)
    # Raw sims over 51: T = 40 (39.5) → the 40s and 41s; T = 44 (43.5) → none.
    assert (daily(44.0, 40, ecmwf_only).k_raw, daily(44.0, 40, ecmwf_only).p_raw) == (34, 34 / 51)
    assert daily(44.0, 44, ecmwf_only).k_raw == 0


def test_one_family_is_demeaned_exactly_as_inside_the_pool():
    assert demeaned_anomalies(EnsembleMembers.of(ecmwf=BIMODAL_ECMWF)) == demeaned_anomalies(BIMODAL)[:51]
    assert demeaned_anomalies(EnsembleMembers.of(gefs=BIMODAL_GEFS)) == demeaned_anomalies(BIMODAL)[51:]


def test_m_is_whatever_the_usable_families_hold():
    # §5.2 lets a family through with ≥ 90% of its members (e.g. 46 of 51); the math uses the members it gets.
    members = EnsembleMembers.of(BIMODAL_ECMWF[:46], BIMODAL_GEFS)
    ref = daily(44.0, 44, members)
    assert (ref.members_used, ref.m_raw, ref.k_raw, ref.p_raw) == (77, 77, 31, 31 / 77)
    assert (ref.p_ref * 77) == pytest.approx(round(ref.p_ref * 77), abs=1e-9)


# ------------------------------------------------------------------------------------------------------ raw sims
# ECMWF: 40 at 43.0, 11 at 41.0; GEFS: 21 at 44.0, 10 at 40.0. T = 42 (T − c = 41.5): 40 + 21 = 61 of 82.
RAW_61 = EnsembleMembers.of(repeat((43.0, 40), (41.0, 11)), repeat((44.0, 21), (40.0, 10)))


def test_raw_count_reads_61_of_82():
    ref = daily(42.3, 42, RAW_61)
    assert (ref.k_raw, ref.m_raw) == (61, 82)
    assert ref.p_raw == 61 / 82  # 0.7439 → "61 of 82 sims (74%)"
    assert round(100 * ref.p_raw) == 74


@pytest.mark.parametrize("anchor", [36.0, 42.3, 49.0])
@pytest.mark.parametrize("floor", [1.5, 2.5, 6.0])
def test_raw_count_ignores_the_anchor_and_the_floor(anchor, floor):
    ref = daily(anchor, 42, RAW_61, floor=floor)
    assert (ref.k_raw, ref.p_raw) == (61, 61 / 82)


def test_baseline_follows_the_anchor_while_raw_sims_stay_put():
    # σ_a = 1.32, factor 1.89: recentered on 36.0 every member stays below 41.5; on 49.0 every member is above it.
    cold, warm = daily(36.0, 42, RAW_61), daily(49.0, 42, RAW_61)
    assert (cold.p_ref, warm.p_ref) == (0.0, 1.0)
    assert cold.p_raw == warm.p_raw == 61 / 82


def test_inter_model_gap_sign_and_absence():
    assert inter_model_gap(BIMODAL) == -6.0  # ECMWF colder than GEFS
    assert inter_model_gap(EnsembleMembers.of([46.0] * 51, [40.0] * 31)) == 6.0
    assert inter_model_gap(EnsembleMembers.of(ecmwf=BIMODAL_ECMWF)) is None
    assert inter_model_gap(EnsembleMembers.of(gefs=BIMODAL_GEFS)) is None
    assert inter_model_gap(EnsembleMembers()) is None


# ------------------------------------------------------------------------------- agreement with T02's Normal form
def normal_sample(n: int, mean: float, sd: float) -> list[float]:
    """`n` evenly spaced quantiles of N(mean, sd²): a normal sample without sampling noise."""
    unit = NormalDist()
    return [mean + sd * unit.inv_cdf((i + 0.5) / n) for i in range(n)]


@pytest.mark.parametrize(
    ("sd", "floor", "c", "anchor"),
    [
        (1.2, 2.5, 0.5, 41.3),  # daily, narrower than the floor → stretched to N(x̂, 2.5²)
        (0.8, 1.5, 0.0, 38.6),  # H1: floor 1.5, no continuity correction
        (2.2, 2.0, 0.5, 70.4),  # KLAX-style floor 2.0, ensemble a little wider → keeps σ = 2.2
        (4.0, 2.5, 0.5, 41.3),  # much wider than the floor → keeps σ = 4.0
    ],
)
def test_large_normal_sample_matches_the_normal_form(sd, floor, c, anchor):
    # Two clumps 6 °F apart (5,100 "ECMWF" and 3,100 "GEFS" members, same spread): after per-model demeaning they
    # pool into one normal sample, recentered on x̂ with SD max(σ, σ_floor).
    members = EnsembleMembers.of(normal_sample(5100, anchor - 3.0, sd), normal_sample(3100, anchor + 3.0, sd))
    for threshold in range(math.floor(anchor) - 6, math.ceil(anchor) + 8):
        ref = p_ref(anchor, threshold, sigma_floor_f=floor, continuity=c, members=members)
        assert ref.method == "members"
        assert ref.p_ref == pytest.approx(p_ref_normal(anchor, threshold, max(sd, floor), c), abs=1e-3)


def test_narrow_normal_sample_matches_the_no_members_entry_point():
    # Under the floor, the member form and T02's no-members form both describe N(x̂, σ_floor²).
    members = EnsembleMembers.of(normal_sample(5100, 40.0, 1.0), normal_sample(3100, 46.0, 1.0))
    for threshold in candidate_thresholds(43.4):
        without = p_ref(43.4, threshold, sigma_floor_f=2.5, continuity=0.5)
        assert without.method == "normal"
        assert daily(43.4, threshold, members).p_ref == pytest.approx(without.p_ref, abs=1e-3)


def test_seeded_random_normal_sample_matches_the_normal_form():
    rng = random.Random(20261217)
    ecmwf = [rng.gauss(40.0, 1.2) for _ in range(20_000)]
    gefs = [rng.gauss(46.0, 1.2) for _ in range(12_000)]
    members = EnsembleMembers.of(ecmwf, gefs)
    for threshold in range(36, 49):
        assert daily(41.3, threshold, members).p_ref == pytest.approx(
            p_ref_normal(41.3, threshold, 2.5, 0.5), abs=0.015
        )


def test_real_sized_normal_ensemble_is_within_a_member_or_two_of_the_normal_form():
    # 51 + 31 members shaped like a normal: the member form moves in 1/82 steps; it stays within 1.5 members.
    members = EnsembleMembers.of(normal_sample(51, 40.0, 1.2), normal_sample(31, 46.0, 1.2))
    for threshold in range(34, 50):
        assert daily(41.3, threshold, members).p_ref == pytest.approx(
            p_ref_normal(41.3, threshold, 2.5, 0.5), abs=1.5 / 82
        )


# ------------------------------------------------------------------------------------------------------ properties
def random_members(rng: random.Random, sizes: tuple[int, int] | None = None) -> EnsembleMembers:
    """A plausible ensemble: 0.1 °F steps, each family with its own center and spread, sometimes one family only."""
    n_ecmwf, n_gefs = sizes or rng.choice([(51, 31), (51, 31), (51, 0), (0, 31), (46, 28)])
    center = rng.uniform(10.0, 90.0)

    def family(n: int) -> list[float]:
        mean, sd = center + rng.uniform(-3.0, 3.0), rng.uniform(0.2, 4.0)
        return [round(rng.gauss(mean, sd), 1) for _ in range(n)]

    return EnsembleMembers.of(family(n_ecmwf), family(n_gefs))


def test_properties_on_random_ensembles():
    rng = random.Random(1217)
    for _ in range(200):
        members = random_members(rng)
        m = members.count
        anchor = round(statistics.fmean(members.pooled) + rng.uniform(-4.0, 4.0), 1)
        floor, c = rng.choice([1.5, 1.6, 2.0, 2.5]), rng.choice([0.0, 0.5])
        thresholds = range(math.floor(anchor) - 25, math.ceil(anchor) + 26)
        refs = [p_ref(anchor, t, sigma_floor_f=floor, continuity=c, members=members) for t in thresholds]
        for ref in refs:
            assert (ref.method, ref.members_used, ref.m_raw) == ("members", m, m)
            assert 0.0 <= ref.p_ref <= 1.0 and 0.0 <= ref.p_raw <= 1.0
            assert ref.p_ref * m == pytest.approx(round(ref.p_ref * m), abs=1e-9)  # whole members
            assert ref.p_raw == ref.k_raw / m
        # never rises with T, and runs from certain to impossible across ±25 °F
        assert all(a.p_ref >= b.p_ref and a.k_raw >= b.k_raw for a, b in zip(refs, refs[1:]))
        assert (refs[0].p_ref, refs[-1].p_ref, refs[0].p_raw, refs[-1].p_raw) == (1.0, 0.0, 1.0, 0.0)
        recentered = recentered_members(anchor, floor, members)
        assert statistics.fmean(recentered) == pytest.approx(anchor, abs=1e-9)
        assert statistics.pstdev(recentered) == pytest.approx(max(refs[0].sigma_a, floor), abs=1e-9)


def test_shifting_one_family_moves_raw_sims_and_the_gap_but_never_the_baseline():
    rng = random.Random(20261218)
    for _ in range(100):
        members = random_members(rng, sizes=(51, 31))
        shift = rng.choice([-6.0, -2.5, 1.7, 4.0])
        moved = EnsembleMembers.of(members.ecmwf, [round(x + shift, 1) for x in members.gefs])
        assert inter_model_gap(moved) == pytest.approx(inter_model_gap(members) - shift, abs=1e-9)
        assert pooled_sigma(demeaned_anomalies(moved)) == pytest.approx(
            pooled_sigma(demeaned_anomalies(members)), abs=1e-9
        )
        anchor, floor = round(statistics.fmean(members.ecmwf) + rng.uniform(-3.0, 3.0), 1), 2.5
        for t in range(math.floor(anchor) - 8, math.ceil(anchor) + 9):
            assert daily(anchor, t, moved, floor).p_ref == daily(anchor, t, members, floor).p_ref


def test_member_order_inside_a_family_does_not_matter():
    rng = random.Random(7)
    for _ in range(20):
        members = random_members(rng, sizes=(51, 31))
        shuffled = EnsembleMembers.of(
            rng.sample(members.ecmwf, len(members.ecmwf)), rng.sample(members.gefs, len(members.gefs))
        )
        anchor = round(statistics.fmean(members.pooled), 1)
        for t in range(math.floor(anchor) - 6, math.ceil(anchor) + 7):
            a, b = daily(anchor, t, members), daily(anchor, t, shuffled)
            assert (a.p_ref, a.k_raw, a.sigma_a, a.inter_model_gap_f) == (b.p_ref, b.k_raw, b.sigma_a, b.inter_model_gap_f)


@pytest.mark.parametrize("members", [BIMODAL, FLOOR_CASE, RAW_61, HALF_STEPS])
def test_moving_anchor_and_threshold_together_changes_nothing(members):
    for shift in (-20, -3, 5, 31):
        for t in range(36, 50):
            assert daily(44.0 + shift, t + shift, members).p_ref == daily(44.0, t, members).p_ref


# -------------------------------------------------------------------------------------- thresholds on members
@pytest.mark.parametrize(("band", "threshold"), [("mid", 42), ("low", 45), ("high", 42)])
def test_pick_threshold_on_member_probabilities(band, threshold):
    # Candidates for x̂ = 44 are 42…47 with P_ref 55/82 (42–44) and 27/82 (45–47), all valid. "mid" (0.50) is 14/82
    # from both values → tie → lower T = 42; "low" (0.30) → 27/82, lowest such T = 45; "high" (0.70) → 55/82 → 42.
    pick = pick_threshold(44.0, band, lambda t: daily(44.0, t, BIMODAL).p_ref)
    assert pick is not None
    assert pick.threshold_f == threshold


# ----------------------------------------------------------------------------------- recorded T01 ensembles
def member_daily_maxima(name: str, day: str) -> list[float]:
    """Each member's max over one local date from a one-family T01 fixture (hourly, station time zone)."""
    hourly = json.loads((OPENMETEO_FIXTURES / name).read_text(encoding="utf-8"))["hourly"]
    rows = [i for i, stamp in enumerate(hourly["time"]) if stamp.startswith(day)]
    columns = [key for key in hourly if key.startswith("temperature_2m")]
    return [max(hourly[col][i] for i in rows) for col in columns]


def nbm_daily_max(station: str, day: str) -> float:
    """NBM anchor `x̂`: max of the hourly NBM values over one local date (T01 fixture)."""
    hourly = json.loads((OPENMETEO_FIXTURES / f"nbm_{station}.json").read_text(encoding="utf-8"))["hourly"]
    return max(v for stamp, v in zip(hourly["time"], hourly["temperature_2m"]) if stamp.startswith(day))


@pytest.mark.parametrize(
    ("station", "anchor", "sigma_a", "gap"),
    [("KNYC", 45.6, 0.5734, -1.9703), ("KMDW", 34.3, 0.9725, -1.9534)],
)
def test_recorded_dec_18_ensembles(station, anchor, sigma_a, gap):
    """Dec 18 daily highs from the T01 recordings (fetched Dec 17 14:38Z), 51 ECMWF + 31 GEFS members.

    A realism check: raw counts are recounted here, `σ_a` and the gap were worked out separately with `statistics`.
    """
    day = "2026-12-18"
    ecmwf = member_daily_maxima(f"ensemble_ecmwf_ifs025_{station}.json", day)
    gefs = member_daily_maxima(f"ensemble_gfs025_{station}.json", day)
    assert (len(ecmwf), len(gefs)) == (51, 31)
    assert nbm_daily_max(station, day) == anchor
    members = EnsembleMembers.of(ecmwf, gefs)
    floor = sigma_floor_for(station, "daily_high")
    refs = {t: daily(anchor, t, members, floor) for t in candidate_thresholds(anchor)}
    for t, ref in refs.items():
        assert (ref.method, ref.ens_families, ref.members_used) == ("members", "ECMWF+GEFS", 82)
        assert ref.k_raw == sum(x >= t - 0.5 for x in ecmwf + gefs)
        assert ref.sigma_a == pytest.approx(sigma_a, abs=1e-4)
        assert ref.inter_model_gap_f == pytest.approx(gap, abs=1e-4)
    # Real members are under-dispersed (σ_a well under the 2.5 °F prior) and ECMWF runs ~2 °F colder than GEFS:
    # exactly what the floor and per-model demeaning are for.
    assert sigma_a < floor
    ps = [refs[t].p_ref for t in sorted(refs)]
    assert all(a >= b for a, b in zip(ps, ps[1:]))
    for band in ("low", "mid", "high"):
        pick = pick_threshold(anchor, band, lambda t: refs[t].p_ref)
        assert pick is not None and 0.15 <= pick.p_ref <= 0.85


def test_recorded_knyc_raw_sims_read_much_colder_than_the_nbm_centered_baseline():
    # KNYC Dec 18: NBM 45.6 °F, the members ~2 °F colder. At T = 46 the raw count is low while the baseline,
    # centered on NBM, sits near one half: the "surprising raw N of 82 sims" line the reveal shows.
    day = "2026-12-18"
    members = EnsembleMembers.of(
        member_daily_maxima("ensemble_ecmwf_ifs025_KNYC.json", day), member_daily_maxima("ensemble_gfs025_KNYC.json", day)
    )
    ref = daily(45.6, 46, members)
    assert ref.k_raw == sum(x >= 45.5 for x in members.pooled) == 14
    assert ref.p_raw < 0.2 < 0.4 < ref.p_ref < 0.6


# --------------------------------------------------------------------------------------------------- fail closed
@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_member_fails_closed(bad):
    with pytest.raises(ValueError):
        EnsembleMembers.of(ecmwf=[40.0] * 50 + [bad])
    with pytest.raises(ValueError):
        EnsembleMembers(gefs=(45.0, bad))


def test_missing_member_value_fails_closed():
    with pytest.raises(TypeError):
        EnsembleMembers.of(gefs=[45.0] * 30 + [None])


def test_members_are_stored_as_float_tuples():
    members = EnsembleMembers(ecmwf=[40, 41], gefs=(45,))  # lists and ints, as an adapter might pass them
    assert (members.ecmwf, members.gefs, members.pooled) == ((40.0, 41.0), (45.0,), (40.0, 41.0, 45.0))
    assert all(isinstance(x, float) for x in members.pooled)
    assert hash(members) == hash(EnsembleMembers.of([40.0, 41.0], [45.0]))
    assert [label for label, _ in members.by_family()] == ["ECMWF", "GEFS"]
    assert EnsembleMembers.of(gefs=[45.0]).by_family() == (("GEFS", (45.0,)),)


@pytest.mark.parametrize("sigma", [0.0, -1.0, math.nan, math.inf])
def test_bad_floor_fails_closed_with_members(sigma):
    with pytest.raises(ValueError):
        daily(44.0, 45, BIMODAL, floor=sigma)
    wide = EnsembleMembers.of(normal_sample(51, 40.0, 8.0), normal_sample(31, 46.0, 8.0))  # floor would not matter
    with pytest.raises(ValueError):
        daily(44.0, 45, wide, floor=sigma)


@pytest.mark.parametrize("bad", [{"anchor": math.nan}, {"threshold": math.inf}, {"c": math.nan}])
def test_non_finite_inputs_fail_closed_with_members(bad):
    args = {"anchor": 44.0, "threshold": 45, "c": 0.5} | bad
    with pytest.raises(ValueError):
        p_ref(args["anchor"], args["threshold"], sigma_floor_f=2.5, continuity=args["c"], members=BIMODAL)


def test_member_reference_fills_every_snapshot_field():
    ref = daily(44.0, 45, BIMODAL)
    assert ref == type(ref)(
        threshold_f=45,
        p_ref=27 / 82,
        method="members",
        ens_families="ECMWF+GEFS",
        members_used=82,
        sigma_floor_f=2.5,
        sigma_a=ref.sigma_a,
        k_raw=31,
        m_raw=82,
        p_raw=31 / 82,
        inter_model_gap_f=-6.0,
    )
    assert ref.sigma_a == pytest.approx(BIMODAL_SIGMA_A, abs=1e-12)

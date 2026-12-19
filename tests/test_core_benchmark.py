"""Benchmark math (T20, BENCH-3/BENCH-4): point-in-time contract, bins, RPS, Brier, baselines, parsing, bootstrap."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from app.core import benchmark as bm

D1 = date(2026, 12, 1)


# ----------------------------------------------------------------------------------------------- point in time
def test_eval_time_is_13z_and_run_is_00z_on_the_target_date() -> None:
    assert bm.eval_ts_utc(D1) == datetime(2026, 12, 1, 13, 0, tzinfo=UTC)
    assert bm.run_init_utc(D1) == datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    bm.assert_point_in_time(bm.run_init_utc(D1), bm.eval_ts_utc(D1))  # the pairing BENCH-3 names passes


@pytest.mark.parametrize("hour, minute", [(0, 0), (6, 0), (7, 0)])
def test_point_in_time_accepts_runs_at_least_6h_before_eval(hour: int, minute: int) -> None:
    bm.assert_point_in_time(datetime(2026, 12, 1, hour, minute, tzinfo=UTC), bm.eval_ts_utc(D1))  # 07:00 = edge


@pytest.mark.parametrize("run", [
    datetime(2026, 12, 1, 7, 1, tzinfo=UTC),  # one minute too late
    datetime(2026, 12, 1, 12, 0, tzinfo=UTC),  # the same day's 12Z run (12Z + 6 h = 18Z > 13Z)
    datetime(2026, 12, 2, 0, 0, tzinfo=UTC),  # tomorrow's run
])
def test_point_in_time_rejects_late_runs(run: datetime) -> None:
    with pytest.raises(bm.PointInTimeError, match="after the evaluation time"):
        bm.assert_point_in_time(run, bm.eval_ts_utc(D1))


def test_point_in_time_compares_instants_not_wall_clocks() -> None:
    est = timezone(timedelta(hours=-5))
    bm.assert_point_in_time(datetime(2026, 11, 30, 19, 0, tzinfo=est), bm.eval_ts_utc(D1))  # = 00Z Dec 1
    with pytest.raises(bm.PointInTimeError):
        bm.assert_point_in_time(datetime(2026, 12, 1, 3, 0, tzinfo=est), bm.eval_ts_utc(D1))  # = 08Z


def test_point_in_time_refuses_naive_datetimes_and_is_not_an_assert_statement() -> None:
    with pytest.raises(bm.PointInTimeError, match="timezone-aware"):
        bm.assert_point_in_time(datetime(2026, 12, 1, 0, 0), bm.eval_ts_utc(D1))
    assert issubclass(bm.PointInTimeError, AssertionError)  # reads like an assertion, still raised under -O


def test_climatology_dates_end_before_the_cutoff() -> None:
    for target in (D1, date(2026, 12, 16)):
        window = bm.climatology_dates(target)
        assert len(window) == 30 * 15
        assert min(window).year == 1996 and max(window) < bm.CLIMATOLOGY_CUTOFF
    assert min(bm.climatology_dates(D1)) == date(1996, 11, 24)
    assert max(bm.climatology_dates(date(2026, 12, 16))) == date(2025, 12, 23)
    bm.assert_climatology_dates([date(2026, 11, 30)])
    with pytest.raises(bm.PointInTimeError, match="2026-12-01"):
        bm.assert_climatology_dates([date(2025, 12, 1), date(2026, 12, 1)])


def test_observations_must_be_before_the_target_date() -> None:
    bm.assert_before([date(2026, 11, 30)], D1)
    with pytest.raises(bm.PointInTimeError):
        bm.assert_before([date(2026, 11, 30), D1], D1)


def test_error_window_is_the_30_days_before_the_target() -> None:
    window = bm.error_window(D1)
    assert len(window) == 30 and window[0] == date(2026, 11, 1) and window[-1] == date(2026, 11, 30)


def test_climatology_sample_skips_missing_days() -> None:
    history = {d: 40 for d in bm.climatology_dates(D1)}
    history[date(2000, 12, 1)] = None
    history[date(2026, 12, 1)] = 99  # after the cutoff: never in the window
    sample = bm.climatology_sample(history, D1)
    assert len(sample) == 449 and set(sample) == {40}


# ------------------------------------------------------------------------------------------------------- bins
def test_bins_layout_around_the_center() -> None:
    bins = bm.Bins(40)
    ranges = bins.ranges()
    assert bins.k == len(ranges) == 20
    assert ranges[0] == (None, 21) and ranges[1] == (22, 23) and ranges[18] == (56, 57) and ranges[19] == (58, None)
    assert ranges[bm.CENTER_BIN] == (40, 41) and bins.threshold_f == 40
    assert bins.labels()[0] == "21°F or lower" and bins.labels()[10] == "40–41°F" and bins.labels()[19] == "58°F or higher"


@pytest.mark.parametrize("high, index", [(-40, 0), (21, 0), (22, 1), (39, 9), (40, 10), (41, 10), (57, 18),
                                         (58, 19), (130, 19)])
def test_bin_index(high: int, index: int) -> None:
    assert bm.Bins(40).index_of(high) == index


def test_median_and_half_up_rounding() -> None:
    assert bm.median([3, 1, 2]) == 2 and bm.median([1, 2, 3, 4]) == 2.5
    assert bm.round_half_up(52.5) == 53 and bm.round_half_up(52.49) == 52 and bm.round_half_up(-0.5) == 0
    with pytest.raises(ValueError):
        bm.median([])


def test_empirical_bin_probs() -> None:
    probs = bm.empirical_bin_probs([40, 41, 42, 10, 100], bm.Bins(40))
    assert probs[10] == pytest.approx(0.4) and probs[11] == pytest.approx(0.2)
    assert probs[0] == pytest.approx(0.2) and probs[19] == pytest.approx(0.2)
    assert sum(probs) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        bm.empirical_bin_probs([], bm.Bins(40))


def test_normal_bin_probs_use_the_half_degree_correction() -> None:
    probs = bm.normal_bin_probs(40.0, 2.0, bm.Bins(40))
    assert sum(probs) == pytest.approx(1.0, abs=1e-12)
    # P(high ≥ 40) = 1 − Φ((39.5 − 40) / 2) = Φ(0.25) = 0.598706
    assert bm.prob_at_least_center(probs) == pytest.approx(0.598706, abs=1e-6)
    # bin [40, 41] = Φ((41.5 − 40)/2) − Φ((39.5 − 40)/2) = Φ(0.75) − Φ(−0.25) = 0.773373 − 0.401294
    assert probs[10] == pytest.approx(0.372079, abs=1e-6)
    with pytest.raises(ValueError):
        bm.normal_bin_probs(40.0, 0.0, bm.Bins(40))


# ---------------------------------------------------------------------------------------------------- metrics
def test_rps_hand_cases() -> None:
    assert bm.rps([0.2, 0.5, 0.3], 2) == pytest.approx((0.2 ** 2 + 0.7 ** 2) / 2)  # 0.265
    assert bm.rps([0.2, 0.5, 0.3], 0) == pytest.approx((0.8 ** 2 + 0.3 ** 2) / 2)  # 0.365
    assert bm.rps([0.2, 0.5, 0.3], 1) == pytest.approx((0.2 ** 2 + 0.3 ** 2) / 2)  # 0.065


def test_rps_is_zero_when_perfect_and_one_when_all_mass_is_at_the_far_end() -> None:
    one_hot = [0.0] * 20
    one_hot[7] = 1.0
    assert bm.rps(one_hot, 7) == 0.0
    first = [1.0] + [0.0] * 19
    assert bm.rps(first, 19) == pytest.approx(1.0)


def test_rps_of_a_uniform_forecast() -> None:
    # outcome in the first bin: Σ_{k=1}^{19} (k/20 − 1)² / 19 = Σ j² (j = 1..19) / 400 / 19 = 2470 / 7600
    assert bm.rps([0.05] * 20, 0) == pytest.approx(2470 / 7600)


def test_rps_with_two_bins_is_the_brier_score() -> None:
    for p in (0.0, 0.3, 0.75, 1.0):
        assert bm.rps([1 - p, p], 1) == pytest.approx(bm.brier(p, 1))
        assert bm.rps([1 - p, p], 0) == pytest.approx(bm.brier(p, 0))


def test_rps_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        bm.rps([1.0], 0)
    with pytest.raises(ValueError):
        bm.rps([0.5, 0.5], 2)


def test_rps_rewards_mass_near_the_outcome() -> None:
    bins = bm.Bins(40)
    near, far = bm.normal_bin_probs(45, 2, bins), bm.normal_bin_probs(55, 2, bins)
    assert bm.rps(near, bins.index_of(45)) < bm.rps(far, bins.index_of(45))


def test_brier() -> None:
    assert bm.brier(0.7, 1) == pytest.approx(0.09) and bm.brier(0.7, 0) == pytest.approx(0.49)
    with pytest.raises(ValueError):
        bm.brier(0.5, 2)


# ------------------------------------------------------------------------------------------ statistical arm
def test_stat_baseline_by_hand() -> None:
    errors = [1.0] * 10 + [3.0] * 10  # mean 2, SD (ddof 1) sqrt(20/19), RMSE sqrt(5)
    f = bm.stat_baseline(50.0, errors)
    assert f is not None and f.n_pairs == 20 and f.bias_f == pytest.approx(2.0)
    assert f.mu_bc == pytest.approx(52.0) and f.sigma_bc == pytest.approx(math.sqrt(20 / 19))
    assert f.mu_raw == 50.0 and f.sigma_raw == pytest.approx(math.sqrt(5))


def test_stat_baseline_needs_20_pairs_and_floors_sigma() -> None:
    assert bm.stat_baseline(50.0, [1.0] * 19) is None
    f = bm.stat_baseline(50.0, [0.0] * 25)
    assert f is not None and f.sigma_bc == bm.SIGMA_MIN_F and f.sigma_raw == bm.SIGMA_MIN_F


# --------------------------------------------------------------------------------------------- model prompts
def test_no_info_prompt_has_only_station_date_and_bins() -> None:
    text = bm.model_prompt(station="KNYC", station_name="New York City, Central Park", target=D1, bins=bm.Bins(49))
    assert "KNYC (New York City, Central Park)" in text and "Tue Dec 1, 2026" in text
    assert "NBM" not in text and "1. 30°F or lower" in text and "20. 67°F or higher" in text
    assert '{"probabilities": [20 numbers' in text


def test_info_prompt_adds_the_nbm_forecast_and_run() -> None:
    text = bm.model_prompt(station="KNYC", station_name="New York City, Central Park", target=D1, bins=bm.Bins(49),
                           nbs_max_f=47.0, run_init=bm.run_init_utc(D1))
    assert "Morning NBM forecast of the daily high: 47°F (NBM run 2026-12-01T00Z)." in text
    with pytest.raises(ValueError):
        bm.model_prompt(station="KNYC", station_name="x", target=D1, bins=bm.Bins(49), nbs_max_f=47.0)


# ----------------------------------------------------------------------------------------------- model answers
def _answer(values: list) -> str:
    return json.dumps({"probabilities": values})


def test_parse_bin_answer_accepts_and_renormalizes() -> None:
    parsed = bm.parse_bin_answer(_answer([0.05] * 20))
    assert parsed.reason == "ok" and parsed.probs is not None and sum(parsed.probs) == pytest.approx(1.0)
    near = bm.parse_bin_answer(_answer([0.0495] * 20))  # sums to 0.99: within tolerance, renormalized
    assert near.reason == "ok" and near.raw_sum == pytest.approx(0.99) and near.probs[0] == pytest.approx(0.05)
    fenced = bm.parse_bin_answer("```json\n" + _answer([0.05] * 20) + "\n```")
    assert fenced.reason == "ok"


@pytest.mark.parametrize("text, reason", [
    ("", "not_json"),
    ("about 40%", "not_json"),
    ("[0.05]", "not_json"),
    (_answer([0.05] * 19), "wrong_shape"),
    (_answer([0.05] * 19 + [True]), "wrong_shape"),
    (_answer([0.05] * 19 + ["0.05"]), "wrong_shape"),
    (json.dumps({"probability": 0.5}), "wrong_shape"),
    (_answer([-0.05] + [0.1] * 19), "out_of_range"),
    (_answer([1.5] + [0.0] * 19), "out_of_range"),
    ('{"probabilities": [NaN' + ", 0.05" * 19 + "]}", "out_of_range"),
    (_answer([0.045] * 20), "bad_sum"),  # 0.90
    (_answer([0.1] * 20), "bad_sum"),  # 2.0
])
def test_parse_bin_answer_refuses_anything_else(text: str, reason: str) -> None:
    parsed = bm.parse_bin_answer(text)
    assert parsed.probs is None and parsed.reason == reason


# --------------------------------------------------------------------------------------------------- bootstrap
def test_percentile_interpolates() -> None:
    assert bm.percentile([1, 2, 3, 4], 0.5) == 2.5
    assert bm.percentile([1, 2, 3, 4], 0.0) == 1 and bm.percentile([1, 2, 3, 4], 1.0) == 4
    with pytest.raises(ValueError):
        bm.percentile([], 0.5)


def test_bootstrap_resamples_whole_dates() -> None:
    # one date holding two very different city-days: every resample draws that date with both rows, so the
    # interval collapses to the mean (a row-level bootstrap would spread from 0 to 1)
    iv = bm.date_clustered_ci({D1: [0.0, 1.0]}, resamples=500)
    assert iv is not None and iv.mean == 0.5 and iv.low == 0.5 and iv.high == 0.5 and iv.n == 2 and iv.g == 1


def test_bootstrap_mean_weights_city_days_and_skips_empty_dates() -> None:
    data = {D1: [0.0, 0.0, 0.0], date(2026, 12, 2): [1.0], date(2026, 12, 3): []}
    iv = bm.date_clustered_ci(data)
    assert iv is not None and iv.mean == pytest.approx(0.25) and iv.n == 4 and iv.g == 2
    assert iv.low == 0.0 and iv.high == 1.0  # resample means can only be 0, 0.25 or 1
    assert bm.date_clustered_ci({}) is None and bm.date_clustered_ci({D1: []}) is None


def test_bootstrap_is_deterministic_and_brackets_the_mean() -> None:
    data = {D1 + timedelta(days=i): [0.01 * i, 0.02 * (i % 5)] for i in range(16)}
    a, b = bm.date_clustered_ci(data), bm.date_clustered_ci(data)
    assert a == b and a is not None and a.low < a.mean < a.high and a.g == 16 and a.n == 32
    other = bm.date_clustered_ci(data, seed=1)
    assert other is not None and other.mean == a.mean and (other.low, other.high) != (a.low, a.high)


def test_constant_values_give_a_zero_width_interval() -> None:
    iv = bm.date_clustered_ci({D1 + timedelta(days=i): [0.3] for i in range(16)}, resamples=200)
    assert iv is not None and iv.low == pytest.approx(0.3) and iv.high == pytest.approx(0.3)


def test_an_edge_needs_the_interval_to_exclude_zero() -> None:
    assert bm.Interval(-0.1, -0.2, -0.01, 10, 5).excludes_zero
    assert bm.Interval(0.1, 0.01, 0.2, 10, 5).excludes_zero
    assert not bm.Interval(-0.1, -0.2, 0.0, 10, 5).excludes_zero
    assert not bm.Interval(0.0, -0.1, 0.1, 10, 5).excludes_zero


def test_preregistered_constants() -> None:
    assert (bm.K_BINS, bm.BIN_WIDTH_F, bm.BOOTSTRAP_RESAMPLES, bm.CI_LEVEL) == (20, 2, 10_000, 0.95)
    assert (bm.EVAL_HOUR_UTC, bm.RUN_HOUR_UTC, bm.MIN_RUN_LAG) == (13, 0, timedelta(hours=6))
    assert bm.CLIMATOLOGY_YEARS == tuple(range(1996, 2026)) and bm.CLIMATOLOGY_CUTOFF == date(2026, 12, 1)
    assert (bm.ERROR_WINDOW_DAYS, bm.MIN_ERROR_PAIRS) == (30, 20)

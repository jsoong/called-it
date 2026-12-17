"""T09 leaderboard (SPEC §5.8; SCORE-1, SCORE-2, USR-2, I15): ordering by mean edge with the settled-count
tie-break, Provisional until N ≥ 10, the Baseline / Raw sims / model / Crowd rows, cohorts (testers excluded from
every outside total), and shadow questions excluded everywhere. Questions are settled directly (no network)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.db import session_scope
from app.services import leaderboard, play, settlement, shadow, slate
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc
from tests.weather_fakes import make_factory

MODELS = (("llama", "Llama"), ("qwen", "Qwen"))


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


@pytest.fixture
def session(db):
    with session_scope(db) as s:
        yield s


def question_on(session, day: date, *, threshold: int = 50, p_ref: float = 0.5, k: int | None = 41,
                code: str = "D1", station: str = "KNYC", shadow_q: bool = False):
    opens = utc(day.year, day.month, day.day) - timedelta(hours=7)
    question = add_question(session, code=code, station=station, target=day, threshold=threshold, opens_at=opens,
                            deadline=utc(day.year, day.month, day.day, 17), status="closed", shadow=shadow_q)
    add_snapshot(session, question, opens, p_ref=p_ref, k=k)
    return question


def lock(session, player, question, p, minutes: int = 60):
    result = play.lock(session, player=player, question=question, p=p,
                       lock_ts=question.opens_at + timedelta(minutes=minutes))
    assert result.ok, result
    return result


def settle(session, question, observed: int):
    when = utc(question.target_date.year, question.target_date.month, question.target_date.day) + timedelta(hours=30)
    return settlement.settle_question(session, question, settlement.Reading(observed, "iem_cli", "p", None, None),
                                      when)


def days(n: int) -> list[date]:
    return [date(2026, 12, 1) + timedelta(days=i) for i in range(n)]


# ======================================================================================================= players
def test_rank_by_mean_edge_then_more_settled_with_mean_brier_as_column_two(session) -> None:
    alice, bob, carol = add_player(session), add_player(session), add_player(session)
    for i, day in enumerate(days(3)):
        q = question_on(session, day, p_ref=0.5)
        lock(session, alice, q, 0.9)  # y = 1 → BS 0.01, edge 0.24
        if i < 2:
            lock(session, bob, q, 0.5)  # edge 0
        lock(session, carol, q, 0.5)  # edge 0, but one more settled than Bob
        settle(session, q, observed=60)
    rows = leaderboard.player_rows(session)
    assert [r.player_id for r in rows] == [alice.id, carol.id, bob.id]
    assert [r.rank for r in rows] == [1, 2, 3]
    assert rows[0].mean_edge == pytest.approx(0.24) and rows[0].mean_brier == pytest.approx(0.01)
    assert (rows[1].n, rows[2].n) == (3, 2) and rows[1].mean_brier == pytest.approx(0.25)


def test_provisional_until_ten_settled_forecasts(session) -> None:
    veteran, rookie = add_player(session), add_player(session)
    for i, day in enumerate(days(10)):
        q = question_on(session, day)
        lock(session, veteran, q, 0.6)
        if i == 0:
            lock(session, rookie, q, 0.6)
        settle(session, q, observed=60 if i % 2 else 40)
    rows = {r.player_id: r for r in leaderboard.player_rows(session)}
    assert rows[veteran.id].n == 10 and not rows[veteran.id].provisional
    assert rows[rookie.id].n == 1 and rows[rookie.id].provisional
    assert leaderboard.player_rank(session, rookie)[2] is True


def test_only_settled_questions_count(session) -> None:
    player = add_player(session)
    open_q = question_on(session, date(2026, 12, 1))
    lock(session, player, open_q, 0.9)
    assert leaderboard.player_rows(session) == ()
    assert leaderboard.player_rank(session, player) == (None, 0, True)


# ================================================================================================ non-human rows
def test_baseline_raw_model_and_crowd_rows(session) -> None:
    q = question_on(session, date(2026, 12, 1), p_ref=0.4, k=60)  # v1 at open: baseline 40%, raw 60/82
    add_model_snapshot(session, q, "llama", 0.7, q.opens_at + timedelta(minutes=5))  # sees v1
    add_model_snapshot(session, q, "qwen", None, q.opens_at + timedelta(minutes=5))  # no forecast
    add_snapshot(session, q, q.opens_at + timedelta(hours=2), p_ref=0.6, k=70)  # v2: the deadline snapshot
    players = [add_player(session) for _ in range(3)]
    for player, p in zip(players, (0.2, 0.5, 0.8)):
        lock(session, player, q, p, minutes=180)
    settle(session, q, observed=55)  # y = 1
    refs = {r.key: r for r in leaderboard.reference_rows(session, MODELS)}
    assert set(refs) == {"baseline", "raw", "model:llama", "crowd"}  # qwen had no forecast: not scored
    assert refs["baseline"].mean_edge == 0.0 and refs["baseline"].mean_brier == pytest.approx(0.16)  # (0.6−1)²
    assert refs["raw"].mean_brier == pytest.approx((70 / 82 - 1) ** 2)
    assert refs["raw"].mean_edge == pytest.approx(0.16 - (70 / 82 - 1) ** 2)
    # Llama's edge compares against the baseline at its model_ts (v1, 40%): 0.36 − 0.09
    assert refs["model:llama"].mean_brier == pytest.approx(0.09) and refs["model:llama"].mean_edge == pytest.approx(0.27)
    assert refs["model:llama"].label == "Llama" and refs["raw"].label == "Raw 82 sims"
    assert refs["crowd"].mean_brier == pytest.approx(0.25) and refs["crowd"].mean_edge == pytest.approx(0.16 - 0.25)
    assert refs["model:llama"].rank == 1 and refs["crowd"].rank == len(refs)


def test_crowd_row_needs_three_outside_forecasts(session) -> None:
    q = question_on(session, date(2026, 12, 1))
    lock(session, add_player(session), q, 0.5)
    lock(session, add_player(session), q, 0.5)
    lock(session, add_player(session, tester=True), q, 0.5)  # testers aren't the crowd
    settle(session, q, observed=60)
    assert "crowd" not in {r.key for r in leaderboard.reference_rows(session)}


def test_raw_label_says_82_only_when_every_question_had_82_members(session) -> None:
    q = question_on(session, date(2026, 12, 1), k=41)
    settle(session, q, observed=60)
    assert {r.key: r.label for r in leaderboard.reference_rows(session)}["raw"] == "Raw 82 sims"
    gefs_only = question_on(session, date(2026, 12, 2), k=None)
    add_snapshot(session, gefs_only, gefs_only.opens_at + timedelta(minutes=1), k=20, m=31, families="GEFS")
    settle(session, gefs_only, observed=60)
    raw = {r.key: r for r in leaderboard.reference_rows(session)}["raw"]
    assert raw.label == "Raw sims" and raw.n == 2


def test_questions_settled_without_players_still_feed_the_reference_rows(session) -> None:
    for day in days(2):
        settle(session, question_on(session, day, p_ref=0.5), observed=60)
    refs = {r.key: r for r in leaderboard.reference_rows(session)}
    assert refs["baseline"].n == 2 and refs["baseline"].provisional


# ======================================================================================================= cohorts
def test_testers_are_their_own_cohort_and_excluded_from_outside_totals(session) -> None:
    outside = [add_player(session) for _ in range(2)]
    tester = add_player(session, tester=True)
    q = question_on(session, date(2026, 12, 1))
    for player in [*outside, tester]:
        lock(session, player, q, 0.7)
    settle(session, q, observed=60)
    assert {r.player_id for r in leaderboard.player_rows(session)} == {p.id for p in outside}
    assert [r.player_id for r in leaderboard.player_rows(session, leaderboard.COHORT_TESTERS)] == [tester.id]
    counts = leaderboard.cohort_counts(session)
    assert (counts.outside_players, counts.outside_forecasts, counts.tester_players, counts.tester_forecasts,
            counts.settled_questions) == (2, 2, 1, 1, 1)
    assert leaderboard.player_rank(session, tester) == (1, 1, True)
    board = leaderboard.leaderboard(session, MODELS)
    assert board.cohort == "outside" and len(board.players) == 2 and board.counts == counts
    with pytest.raises(ValueError):
        leaderboard.player_rows(session, "everyone")


# ======================================================================================================== shadow
def test_shadow_forecasts_are_scored_but_appear_in_no_row_crowd_or_count(session) -> None:
    now = utc(2026, 12, 17, 15)
    s0, _ = slate.seed_shadow(session, "KNYC", date(2026, 12, 17), now)  # fallback snapshot (no weather stored)
    testers = [shadow.ensure_autopilot_tester(session, now)] + [add_player(session, tester=True) for _ in range(3)]
    for tester in testers:
        assert shadow.add_shadow_forecast(session, s0, tester, 0.6, now).status == shadow.ADDED
    result = settle(session, s0, observed=45)
    assert result.created and result.scores == 4  # every tester forecast is scored…
    assert leaderboard.player_rows(session) == () and leaderboard.player_rows(session, "testers") == ()
    assert leaderboard.reference_rows(session) == ()  # …but S0 feeds no baseline/raw/model/crowd row
    assert leaderboard.cohort_counts(session) == leaderboard.CohortCounts(0, 0, 0, 0, 0)
    assert play.crowd_stats(session, s0, s0.lock_deadline + timedelta(days=1)) == (None, 0)
    assert play.visible_numbers(session, s0, add_player(session)) is None  # a player without a forecast sees nothing

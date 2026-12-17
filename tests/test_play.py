"""T07 play service (SPEC §5.6): prompt, unique lock, the `lock_ts ≤ lock_deadline` rule (queued answers accepted
after `roll_slate` closed the question), lock-time snapshot alignment with the NBM-drift note, AI picks at
`model_ts ≤ lock_ts`, the crowd (n ≥ 3, provisional < 10), the single blind gate and the next step."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.db import session_scope
from app.models import Forecast, ForecastSnapshot, Player, Question
from app.services import play, slate
from tests.slate_fakes import (
    DEC18,
    add_model_snapshot,
    add_player,
    add_question,
    add_snapshot,
    seed_all,
    utc,
)
from tests.weather_fakes import make_factory

T_OPEN = utc(2026, 12, 17, 17)  # question opens (noon ET Dec 17)
DEADLINE = utc(2026, 12, 18, 17)  # D1 Dec 18 locks at noon ET
MODELS = (("meta-llama/llama-x", "Llama"), ("qwen/qwen-y", "Qwen"), ("other/z", "Zed"))


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


@pytest.fixture
def session(db):
    with session_scope(db) as s:
        yield s


@pytest.fixture
def d1(session):
    question = add_question(session, opens_at=T_OPEN, deadline=DEADLINE, threshold=42)
    add_snapshot(session, question, T_OPEN, nbm=41.0, p_ref=0.40, k=30, run_utc=utc(2026, 12, 17, 6))
    return question


def lock(session, player, question, p, at, **kwargs):
    return play.lock(session, player=player, question=question, p=p, lock_ts=at, **kwargs)


def forecast(session, result) -> Forecast:
    return session.get(Forecast, result.forecast_id)


# ========================================================================================================= prompt
def test_prompt_shows_the_pre_lock_facts_only(session, d1) -> None:
    player = add_player(session)
    shown = play.prompt(session, d1, player, utc(2026, 12, 18, 9))
    assert (shown.question_id, shown.code, shown.station, shown.city, shown.station_label) == \
        (d1.id, "D1", "KNYC", "New York", "Central Park")
    assert (shown.threshold_f, shown.nbm_value_f, shown.anchor_name) == (42, 41.0, "NBM")
    assert shown.nbm_run_utc == utc(2026, 12, 17, 6) and shown.lock_deadline == DEADLINE
    assert shown.target_date == DEC18 and shown.tz == "America/New_York"
    hidden_words = ("p_ref", "p_raw", "k_raw", "m_raw", "raw", "model", "crowd", "sigma", "members")
    assert not [f.name for f in dataclasses.fields(play.Prompt) if any(w in f.name for w in hidden_words)]
    assert player.active_question_id is None  # web players carry the prompt snapshot in a hidden field


def test_prompt_records_the_snapshot_for_sms_players(session, d1) -> None:
    sms = add_player(session, channel="sms")
    shown = play.prompt(session, d1, sms, utc(2026, 12, 18, 9))
    assert sms.active_question_id == d1.id and sms.prompt_snapshot_id == shown.snapshot_id


def test_prompt_uses_the_latest_snapshot_at_now(session, d1) -> None:
    v2 = add_snapshot(session, d1, utc(2026, 12, 18, 10), nbm=44.0, p_ref=0.62)
    assert play.prompt(session, d1, None, utc(2026, 12, 18, 9, 59)).nbm_value_f == 41.0
    shown = play.prompt(session, d1, None, utc(2026, 12, 18, 10))
    assert shown.snapshot_id == v2.id and shown.nbm_value_f == 44.0


def test_no_prompt_for_closed_shadow_or_past_deadline_questions(session, d1) -> None:
    assert play.prompt(session, d1, None, DEADLINE) is None
    shadow = add_question(session, code="S0", shadow=True, status="closed")
    add_snapshot(session, shadow, T_OPEN)
    assert play.prompt(session, shadow, None, utc(2026, 12, 18, 9)) is None
    d1.status = "closed"
    assert play.prompt(session, d1, None, utc(2026, 12, 18, 9)) is None


# =========================================================================================================== lock
def test_first_answer_locks_and_no_edits(session, d1) -> None:
    player = add_player(session)
    first = lock(session, player, d1, 0.65, utc(2026, 12, 18, 9))
    assert first.ok and first.status == "locked" and first.p == 0.65
    again = lock(session, player, d1, 0.30, utc(2026, 12, 18, 9, 1))
    assert (again.status, again.forecast_id, again.p) == ("already_locked", first.forecast_id, 0.65)
    assert session.scalar(select(func.count()).select_from(Forecast)) == 1
    row = forecast(session, first)
    assert (row.p, row.locked_at, row.channel, row.origin) == (0.65, utc(2026, 12, 18, 9), "web", "player")


def test_concurrent_duplicate_lock_reports_the_winner(session, d1, monkeypatch) -> None:
    player = add_player(session)
    winner = lock(session, player, d1, 0.65, utc(2026, 12, 18, 9))
    real = play.forecast_for
    calls = {"n": 0}

    def racing(s, player_id, question_id):  # the first check misses the row, as a concurrent request would
        calls["n"] += 1
        return None if calls["n"] == 1 else real(s, player_id, question_id)

    monkeypatch.setattr(play, "forecast_for", racing)
    loser = lock(session, player, d1, 0.20, utc(2026, 12, 18, 9, 0, 1))
    assert (loser.status, loser.forecast_id, loser.p) == ("already_locked", winner.forecast_id, 0.65)
    assert session.scalar(select(func.count()).select_from(Forecast)) == 1
    session.add(Player(channel="web", is_tester=False, status="active"))  # the session is still usable
    session.flush()


@pytest.mark.parametrize("bad", [-0.01, 1.01, float("nan"), float("inf"), None, True])
def test_lock_rejects_values_that_are_not_probabilities(session, d1, bad) -> None:
    with pytest.raises(ValueError):
        lock(session, add_player(session), d1, bad, utc(2026, 12, 18, 9))


def test_lock_accepts_the_bounds_and_stores_them_unclipped(session, d1) -> None:
    assert lock(session, add_player(session), d1, 0.0, utc(2026, 12, 18, 9)).p == 0.0
    assert lock(session, add_player(session), d1, 1.0, utc(2026, 12, 18, 9)).p == 1.0


def test_queued_pre_deadline_answer_is_accepted_after_roll_slate_closed_it(db, session, d1) -> None:
    slate.close_due(session, DEADLINE + timedelta(seconds=30))  # roll_slate flips the status at 17:00:30Z
    assert d1.status == "closed"
    queued = lock(session, add_player(session, channel="sms"), d1, 0.7, DEADLINE - timedelta(seconds=2))
    assert queued.ok  # webhook received_at was before the deadline
    at_deadline = lock(session, add_player(session), d1, 0.7, DEADLINE)
    assert at_deadline.ok  # lock_ts ≤ lock_deadline is inclusive
    late = lock(session, add_player(session), d1, 0.7, DEADLINE + timedelta(seconds=1))
    assert late.status == "closed" and late.lock_deadline == DEADLINE and late.forecast_id is None
    assert "after the lock deadline" in late.reason


def test_post_deadline_answer_is_refused_even_while_still_open(session, d1) -> None:
    assert d1.status == "open"  # roll_slate hasn't run yet
    assert lock(session, add_player(session), d1, 0.5, DEADLINE + timedelta(minutes=2)).status == "closed"


@pytest.mark.parametrize("status", ["settled", "void"])
def test_settled_or_void_questions_refuse_even_pre_deadline_answers(session, d1, status) -> None:
    d1.status = status
    result = lock(session, add_player(session), d1, 0.5, DEADLINE - timedelta(hours=1))
    assert result.status == "closed" and status in result.reason


def test_shadow_questions_take_no_player_forecasts(session) -> None:
    shadow = add_question(session, code="S0", shadow=True, status="closed")
    add_snapshot(session, shadow, T_OPEN)
    result = lock(session, add_player(session, tester=True), shadow, 0.6, utc(2026, 12, 18, 9))
    assert result.status == "unavailable" and session.scalar(select(func.count()).select_from(Forecast)) == 0


def test_lock_before_any_snapshot_existed_is_unavailable(session, d1) -> None:
    result = lock(session, add_player(session), d1, 0.5, T_OPEN - timedelta(seconds=1))
    assert result.status == "unavailable" and "no forecast snapshot" in result.reason


# ============================================================================================ point-in-time reveal
def test_lock_binds_the_latest_snapshot_at_lock_ts_and_reveal_notes_nbm_drift(session, d1) -> None:
    v1 = slate.latest_snapshot(session, d1.id)
    player = add_player(session)
    shown = play.prompt(session, d1, player, utc(2026, 12, 18, 9))
    assert shown.snapshot_id == v1.id
    v2 = add_snapshot(session, d1, utc(2026, 12, 18, 10), nbm=44.0, p_ref=0.62, k=55, run_utc=utc(2026, 12, 18, 12))
    result = lock(session, player, d1, 0.30, utc(2026, 12, 18, 10, 5), prompt_snapshot_id=shown.snapshot_id)
    row = forecast(session, result)
    assert (row.snapshot_id, row.prompt_snapshot_id) == (v2.id, v1.id)
    out = play.reveal(session, row)
    assert out.hidden.snapshot_id == v2.id and out.hidden.p_ref == 0.62  # scored against the lock-time snapshot
    assert (out.hidden.raw.k, out.hidden.raw.m) == (55, 82) and out.hidden.raw.family_note is None
    assert (out.facts.nbm_value_f, out.facts.prompt_nbm_value_f) == (44.0, 41.0)  # "NBM 44°F (was 41°F at prompt)"
    assert out.facts.nbm_run_utc == utc(2026, 12, 18, 12) and out.facts.station_label == "Central Park"
    assert out.p == 0.30 and out.locked_at == utc(2026, 12, 18, 10, 5) and out.hidden.as_of == out.locked_at


def test_queued_sms_answer_binds_the_snapshot_at_its_receipt_time(session, d1) -> None:
    v1 = slate.latest_snapshot(session, d1.id)
    sms = add_player(session, channel="sms")
    play.prompt(session, d1, sms, utc(2026, 12, 18, 9))
    add_snapshot(session, d1, utc(2026, 12, 18, 10), nbm=44.0, p_ref=0.62)  # written before the worker ran
    result = lock(session, sms, d1, 0.55, utc(2026, 12, 18, 9, 59), prompt_snapshot_id=sms.prompt_snapshot_id)
    out = play.reveal(session, forecast(session, result))
    assert out.hidden.snapshot_id == v1.id and out.hidden.p_ref == 0.40 and out.facts.prompt_nbm_value_f is None


@pytest.mark.parametrize(("prompt_nbm", "lock_nbm", "noted"), [
    (41.0, 41.9, False),
    (31.3, 32.3, True),  # exactly 1 °F, but 32.3 − 31.3 is 0.9999999999999964 in floats
    (41.3, 42.3, True),
    (41.0, 40.0, True),  # a drop counts too
    (45.6, 45.6, False),
])
def test_drift_note_only_when_nbm_moved_at_least_one_degree(session, d1, prompt_nbm, lock_nbm, noted) -> None:
    question = add_question(session, code="D2", station="KMDW", deadline=utc(2026, 12, 18, 18))
    p1 = add_snapshot(session, question, T_OPEN, nbm=prompt_nbm)
    add_snapshot(session, question, utc(2026, 12, 18, 10), nbm=lock_nbm)
    result = lock(session, add_player(session), question, 0.5, utc(2026, 12, 18, 11), prompt_snapshot_id=p1.id)
    facts = play.reveal(session, forecast(session, result)).facts
    assert (facts.prompt_nbm_value_f is not None) is noted
    assert facts.station_label == "Midway"


def test_prompt_snapshot_of_another_question_or_from_the_future_is_ignored(session, d1) -> None:
    other = add_question(session, code="D2", station="KMDW", deadline=utc(2026, 12, 18, 18))
    foreign = add_snapshot(session, other, T_OPEN, nbm=20.0)
    future = add_snapshot(session, d1, utc(2026, 12, 18, 12), nbm=50.0)
    a = lock(session, add_player(session), d1, 0.5, utc(2026, 12, 18, 9), prompt_snapshot_id=foreign.id)
    b = lock(session, add_player(session), d1, 0.5, utc(2026, 12, 18, 9), prompt_snapshot_id=future.id)
    c = lock(session, add_player(session), d1, 0.5, utc(2026, 12, 18, 9), prompt_snapshot_id=999_999)
    for result in (a, b, c):
        row = forecast(session, result)
        assert row.prompt_snapshot_id is None and play.reveal(session, row).facts.prompt_nbm_value_f is None


def test_ai_picks_are_the_latest_model_snapshots_at_lock_ts(session, d1) -> None:
    add_model_snapshot(session, d1, "meta-llama/llama-x", 0.40, utc(2026, 12, 18, 6))
    llama = add_model_snapshot(session, d1, "meta-llama/llama-x", 0.52, utc(2026, 12, 18, 8, 20))
    add_model_snapshot(session, d1, "qwen/qwen-y", None, utc(2026, 12, 18, 8, 20))  # malformed twice → no forecast
    add_model_snapshot(session, d1, "unlisted/model", 0.33, utc(2026, 12, 18, 7))
    result = lock(session, add_player(session), d1, 0.5, utc(2026, 12, 18, 9))
    add_model_snapshot(session, d1, "meta-llama/llama-x", 0.90, utc(2026, 12, 18, 9, 30))  # after the lock
    add_model_snapshot(session, d1, "other/z", 0.75, utc(2026, 12, 18, 9, 30))
    picks = play.reveal(session, forecast(session, result), MODELS).hidden.models
    assert [(m.name, m.p, m.model_ts) for m in picks] == [
        ("Llama", 0.52, utc(2026, 12, 18, 8, 20)),
        ("Qwen", None, utc(2026, 12, 18, 8, 20)),
        ("Zed", None, None),  # no snapshot at lock time → "no forecast"
        ("unlisted/model", 0.33, utc(2026, 12, 18, 7)),
    ]
    assert picks[0].snapshot_id == llama.id


def test_raw_sims_line_is_absent_without_members(session) -> None:
    question = add_question(session, code="D2", station="KMDW", deadline=utc(2026, 12, 18, 18))
    add_snapshot(session, question, T_OPEN, k=None)
    result = lock(session, add_player(session), question, 0.5, utc(2026, 12, 18, 9))
    assert play.reveal(session, forecast(session, result)).hidden.raw is None


# ========================================================================================================== crowd
def test_crowd_line_needs_three_other_non_tester_forecasts(session, d1) -> None:
    ps = [0.20, 0.50, 0.80, 0.60]
    results = []
    add_player_tester = add_player(session, tester=True)
    lock(session, add_player_tester, d1, 0.99, utc(2026, 12, 18, 8))  # testers never count
    for i, p in enumerate(ps):
        results.append(lock(session, add_player(session), d1, p, utc(2026, 12, 18, 9, i)))
    crowds = [play.reveal(session, forecast(session, r)).hidden.crowd for r in results]
    assert crowds[:3] == [None, None, None]  # 0, 1, 2 others locked before them
    assert crowds[3] == play.CrowdLine(p=pytest.approx(0.5), n=3) and crowds[3].provisional
    row = forecast(session, results[3])
    assert (row.crowd_n_at_lock, row.crowd_p_at_lock) == (3, pytest.approx(0.5))


def test_crowd_is_provisional_below_ten(session, d1) -> None:
    for i in range(10):
        lock(session, add_player(session), d1, 0.5, utc(2026, 12, 18, 8, i))
    last = lock(session, add_player(session), d1, 0.1, utc(2026, 12, 18, 9))
    crowd = play.reveal(session, forecast(session, last)).hidden.crowd
    assert crowd.n == 10 and not crowd.provisional
    assert play.crowd_line(0.5, 2) is None and play.crowd_line(None, 5) is None


def test_crowd_counts_only_forecasts_locked_by_lock_ts(session, d1) -> None:
    for i in range(3):
        lock(session, add_player(session), d1, 0.3, utc(2026, 12, 18, 10, i))
    early = lock(session, add_player(session, channel="sms"), d1, 0.9, utc(2026, 12, 18, 9))  # queued answer
    assert play.reveal(session, forecast(session, early)).hidden.crowd is None


# ===================================================================================================== blind gate
def test_visible_numbers_is_closed_until_lock_or_settlement(session, d1) -> None:
    viewer, locker = add_player(session), add_player(session)
    assert play.visible_numbers(session, d1, viewer) is None
    assert play.visible_numbers(session, d1, None) is None
    lock(session, locker, d1, 0.5, utc(2026, 12, 18, 9))
    assert play.visible_numbers(session, d1, viewer) is None  # someone else's lock opens nothing
    d1.status = "closed"
    assert play.visible_numbers(session, d1, viewer) is None  # closed but unsettled: a queued SMS may still lock
    d1.status = "void"
    assert play.visible_numbers(session, d1, viewer) is None
    numbers = play.visible_numbers(session, d1, locker)
    assert numbers is not None and numbers.p_ref == 0.40


def test_settled_question_shows_numbers_as_of_its_lock_deadline(session, d1) -> None:
    add_snapshot(session, d1, DEADLINE - timedelta(minutes=5), nbm=43.0, p_ref=0.55)
    add_snapshot(session, d1, DEADLINE + timedelta(minutes=5), nbm=46.0, p_ref=0.90)  # after the lock: ignored
    add_model_snapshot(session, d1, "meta-llama/llama-x", 0.52, DEADLINE - timedelta(hours=1))
    for i in range(3):
        lock(session, add_player(session), d1, 0.2 * (i + 1), utc(2026, 12, 18, 9, i))
    d1.status = "settled"
    numbers = play.visible_numbers(session, d1, None, MODELS)
    assert numbers.p_ref == 0.55 and numbers.as_of == DEADLINE
    assert numbers.models[0].p == 0.52 and numbers.crowd.n == 3


def test_settled_shadow_question_stays_hidden_from_players(session) -> None:
    shadow = add_question(session, code="S0", shadow=True, status="settled")
    add_snapshot(session, shadow, T_OPEN)
    assert play.visible_numbers(session, shadow, add_player(session)) is None
    assert play.crowd_stats(session, shadow, DEADLINE) == (None, 0)


# ====================================================================================================== next step
def test_round_order_is_d1_then_d2_and_completes(db) -> None:
    now = utc(2026, 12, 18, 16)
    with session_scope(db) as s:
        seed_all(s, now)
    with slate.slate_transaction(db) as s:
        slate.roll(s, now)
    with session_scope(db) as s:
        player = add_player(s, channel="sms")
        step = play.next_step(s, player, now)
        assert step.prompt.code == "D1" and not step.round_complete and not step.paused
        assert player.active_question_id == step.prompt.question_id
        lock(s, player, s.get(Question, step.prompt.question_id), 0.6, now + timedelta(minutes=1),
             prompt_snapshot_id=player.prompt_snapshot_id)
        step = play.next_step(s, player, now + timedelta(minutes=2))
        assert step.prompt.code == "D2" and player.prompt_snapshot_id == step.prompt.snapshot_id
        lock(s, player, s.get(Question, step.prompt.question_id), 0.4, now + timedelta(minutes=3))
        done = play.next_step(s, player, now + timedelta(minutes=4))
        assert done.prompt is None and done.round_complete and not done.paused
        assert done.results_eta_utc == utc(2026, 12, 19, 6, 15)  # KNYC: 01:15 ET the next day comes first
        newcomer = play.next_step(s, None, now + timedelta(minutes=4))
        assert newcomer.prompt.code == "D1"


def test_next_step_is_paused_when_nothing_is_open(session) -> None:
    step = play.next_step(session, add_player(session), utc(2026, 12, 18, 16))
    assert step.paused and step.prompt is None and not step.round_complete and step.results_eta_utc is None


def test_open_round_skips_locked_closed_and_shadow_questions(session, d1) -> None:
    d2 = add_question(session, code="D2", station="KMDW", deadline=utc(2026, 12, 18, 18))
    add_snapshot(session, d2, T_OPEN)
    shadow = add_question(session, code="S0", shadow=True, status="open")
    add_snapshot(session, shadow, T_OPEN)
    player = add_player(session)
    assert [q.code for q in play.open_round(session, player, utc(2026, 12, 18, 9))] == ["D1", "D2"]
    lock(session, player, d1, 0.5, utc(2026, 12, 18, 9))
    assert [q.code for q in play.open_round(session, player, utc(2026, 12, 18, 9))] == ["D2"]
    assert [q.code for q in play.open_round(session, player, utc(2026, 12, 18, 17, 30))] == ["D2"]  # D1 past lock


def test_reveal_never_needs_a_live_call(session, d1) -> None:
    # every reveal number comes from rows: deleting nothing upstream, adding later rows changes nothing
    result = lock(session, add_player(session), d1, 0.5, utc(2026, 12, 18, 9))
    before = play.reveal(session, forecast(session, result), MODELS)
    add_snapshot(session, d1, utc(2026, 12, 18, 9, 30), nbm=50.0, p_ref=0.99)
    add_model_snapshot(session, d1, "meta-llama/llama-x", 0.99, utc(2026, 12, 18, 9, 30))
    assert play.reveal(session, forecast(session, result), MODELS) == before
    assert session.scalar(select(func.count()).select_from(ForecastSnapshot)) == 2

"""T09 settlement texts (SPEC §5.7, §6.2; I9, I10, I16): quiet hours hold texts that come due 23:00–07:30 ET and
`flush_held_messages` releases them at 07:30 ET; once per player per question with `settle-{question}-{player}`;
STOP honored; only SMS players; the pre-T12 `NullNotifier` never pretends to send; resend and forced resend."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import select

from app.core.quiet_hours import QuietHours, parse_quiet_hours
from app.db import session_scope
from app.models import Forecast, MessageLog
from app.services import notify, play
from tests.settle_fakes import FakeClimate, RecordingNotifier, job_ctx, run
from tests.slate_fakes import add_player, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock, make_factory

DEC16 = date(2026, 12, 16)
OPENED = utc(2026, 12, 15, 17)
SETTLE_AT = utc(2026, 12, 17, 6, 30)  # 01:30 ET: inside quiet hours
RELEASE = utc(2026, 12, 17, 12, 30)  # 07:30 ET


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


def sms_player(session, *, tester: bool = False, status: str = "active", chat: str | None = "chat-x"):
    player = add_player(session, channel="sms", tester=tester)
    player.linq_chat_id = f"{chat}-{player.id}" if chat else None
    player.status = status
    session.flush()
    return player


def setup_d1(db, *players_spec):
    """D1 KNYC Dec 16 (T=57, settles YES on the real final CLI) with locks for the given players."""
    with session_scope(db) as session:
        question = add_question(session, code="D1", station="KNYC", target=DEC16, threshold=57, opens_at=OPENED,
                                deadline=utc(2026, 12, 16, 17), status="closed")
        add_snapshot(session, question, OPENED, p_ref=0.4, k=30)
        ids = []
        for spec in players_spec:
            player = spec(session)
            assert play.lock(session, player=player, question=question, p=0.7,
                             lock_ts=OPENED + timedelta(hours=1)).ok
            ids.append(player.id)
        return question.id, ids


def texts(db):
    with session_scope(db) as session:
        return [(r.idempotency_key, r.status, r.player_id) for r in
                session.scalars(select(MessageLog).order_by(MessageLog.id))]


# =================================================================================================== quiet hours
@pytest.mark.parametrize(("local", "quiet"), [
    (time(22, 59), False), (time(23, 0), True), (time(1, 15), True), (time(7, 29), True), (time(7, 30), False),
    (time(12, 0), False)])
def test_default_quiet_hours_window(local, quiet) -> None:
    window = parse_quiet_hours("23:00-07:30")
    at = datetime.combine(date(2026, 12, 18), local, tzinfo=window_tz())
    assert window.contains(at) is quiet


def window_tz():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York")


def test_release_time_is_the_end_of_the_window() -> None:
    window = parse_quiet_hours("23:00-07:30")
    assert window.release_at(utc(2026, 12, 18, 6, 15)) == utc(2026, 12, 18, 12, 30)  # 01:15 ET → 07:30 ET
    assert window.release_at(utc(2026, 12, 18, 4, 30)) == utc(2026, 12, 18, 12, 30)  # 23:30 ET Dec 17 → next 07:30
    assert window.release_at(utc(2026, 12, 18, 15)) == utc(2026, 12, 18, 15)  # 10:00 ET: not quiet
    assert window.label() == "23:00-07:30 ET"


def test_non_wrapping_and_empty_windows() -> None:
    day = parse_quiet_hours("01:00-06:00")
    assert day.contains(utc(2026, 12, 18, 7)) and not day.contains(utc(2026, 12, 18, 11))
    assert not QuietHours(time(5), time(5)).contains(utc(2026, 12, 18, 10))


@pytest.mark.parametrize("bad", ["", "23:00", "25:00-07:30", "23:61-07:00", "11pm-7am", "23:00-07:30-01:00"])
def test_bad_quiet_hours_fall_back_to_the_default(bad) -> None:
    with pytest.raises(ValueError):
        parse_quiet_hours(bad)
    assert notify.quiet_hours_from(bad) == parse_quiet_hours("23:00-07:30")


def test_quiet_hours_refuse_naive_times() -> None:
    with pytest.raises(ValueError):
        parse_quiet_hours("23:00-07:30").contains(datetime(2026, 12, 18, 1))
    assert datetime(2026, 12, 18, tzinfo=UTC)  # aware is fine


# ======================================================================================================= keys
def test_settlement_keys_are_hyphenated_and_deterministic() -> None:
    assert notify.settlement_key(12, 34) == "settle-12-34"
    assert notify.settlement_key(12, 34, resend=2) == "settle-12-34-r2"
    assert notify.KEY_PATTERN.match(notify.settlement_key(1, 2, 3)) and ":" not in notify.settlement_key(1, 2)


# ============================================================================================ hold and release
def test_settlement_in_quiet_hours_is_held_and_released_at_0730(db) -> None:
    qid, (pid,) = setup_d1(db, sms_player)
    fake, notifier = FakeClimate(), RecordingNotifier()
    clock = FakeClock(SETTLE_AT)
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock, notifier)) == "ok"
    assert texts(db) == [(f"settle-{qid}-{pid}", "held", pid)] and notifier.sent == []
    clock.now = RELEASE - timedelta(minutes=1)  # 07:29 ET
    assert run("flush_held_messages", job_ctx(db, clock, notifier)) == "ok"
    assert notifier.sent == [] and texts(db)[0][1] == "held"
    clock.now = RELEASE  # 07:30 ET
    assert run("flush_held_messages", job_ctx(db, clock, notifier)) == "ok"
    assert notifier.keys == [f"settle-{qid}-{pid}"] and texts(db)[0][1] == "sent"
    card = notifier.sent[0].scorecard
    assert (card.observed_f, card.outcome, card.p, card.source_label) == (57.0, 1, 0.7, "NWS")
    assert card.brier == pytest.approx(0.09) and card.edge == pytest.approx(0.27) and card.first_settlement
    with session_scope(db) as session:
        row = session.scalars(select(MessageLog)).one()
        assert row.sent_at == RELEASE and row.linq_message_id == "linq-1" and row.ok and row.question_id == qid
    clock.advance(minutes=5)
    assert run("flush_held_messages", job_ctx(db, clock, notifier)) == "ok"
    assert len(notifier.sent) == 1  # once per player per question


def test_settlement_outside_quiet_hours_is_sent_at_once(db) -> None:
    qid, (pid,) = setup_d1(db, sms_player)
    fake, notifier = FakeClimate(), RecordingNotifier()
    clock = FakeClock(utc(2026, 12, 17, 13))  # 08:00 ET (a late CLI)
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock, notifier)) == "ok"
    assert notifier.keys == [f"settle-{qid}-{pid}"] and texts(db) == [(f"settle-{qid}-{pid}", "sent", pid)]


def test_custom_quiet_hours_setting_is_honored(db) -> None:
    setup_d1(db, sms_player)
    fake, notifier = FakeClimate(), RecordingNotifier()
    clock = FakeClock(SETTLE_AT)  # 01:30 ET, outside a 02:00-03:00 window
    with fake.mock():
        run("settle_daily", job_ctx(db, clock, notifier, sms_quiet_hours="02:00-03:00"))
    assert len(notifier.sent) == 1


def test_only_active_sms_players_get_texts(db) -> None:
    def web(session):
        return add_player(session)

    def stopped(session):
        return sms_player(session, status="stopped")

    def no_chat(session):
        return sms_player(session, chat=None)

    qid, (ok_id, web_id, stopped_id, no_chat_id) = setup_d1(db, sms_player, web, stopped, no_chat)
    fake, notifier = FakeClimate(), RecordingNotifier()
    with fake.mock():
        run("settle_daily", job_ctx(db, FakeClock(utc(2026, 12, 17, 13)), notifier))
    assert [n.player_id for n in notifier.sent] == [ok_id]
    assert {pid for _, _, pid in texts(db)} == {ok_id}  # never a row for web, stopped or chat-less players


def test_player_who_stops_before_the_release_is_skipped(db) -> None:
    qid, (pid,) = setup_d1(db, sms_player)
    fake, notifier = FakeClimate(), RecordingNotifier()
    clock = FakeClock(SETTLE_AT)
    with fake.mock():
        run("settle_daily", job_ctx(db, clock, notifier))
    with session_scope(db) as session:
        session.get(play.Player, pid).status = "stopped"  # texted STOP at 3 AM
    clock.now = RELEASE
    assert run("flush_held_messages", job_ctx(db, clock, notifier)) == "ok"
    assert notifier.sent == [] and texts(db)[0][1] == "skipped"


def test_null_notifier_never_claims_a_send(db) -> None:
    qid, (pid,) = setup_d1(db, sms_player)
    fake, clock = FakeClimate(), FakeClock(RELEASE)
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "ok"  # notifier None → NullNotifier
    with session_scope(db) as session:
        row = session.scalars(select(MessageLog)).one()
        assert (row.status, row.ok, row.sent_at) == ("failed", False, None) and row.error == notify.NO_TRANSPORT


def test_failed_send_fails_the_flush_job_and_is_recorded(db) -> None:
    setup_d1(db, sms_player)
    fake, clock = FakeClimate(), FakeClock(SETTLE_AT)
    with fake.mock():
        run("settle_daily", job_ctx(db, clock, RecordingNotifier()))
    clock.now = RELEASE
    assert run("flush_held_messages", job_ctx(db, clock, RecordingNotifier(ok=False))) == "failed"
    assert texts(db)[0][1] == "failed"


# ======================================================================================================= resend
def test_resend_reaches_only_players_without_the_text(db) -> None:
    qid, (a, b) = setup_d1(db, sms_player, sms_player)
    fake, notifier = FakeClimate(), RecordingNotifier()
    with fake.mock():
        run("settle_daily", job_ctx(db, FakeClock(utc(2026, 12, 17, 13)), notifier))
    with session_scope(db) as session:
        row = session.scalars(select(MessageLog).where(MessageLog.player_id == b)).one()
        row.status = "failed"  # b's send failed
        question = session.get(play.Question, qid)
        report = notify.plan_resend(session, question, utc(2026, 12, 17, 14), notify.quiet_hours_from(None))
    assert report.requeued == [f"settle-{qid}-{b}"] and report.already == [f"settle-{qid}-{a}"] and not report.queued
    assert dict((k, s) for k, s, _ in texts(db))[f"settle-{qid}-{b}"] == "pending"


def test_forced_resend_goes_to_testers_only_with_fresh_keys(db) -> None:
    def tester(session):
        return sms_player(session, tester=True)

    qid, (outside, tester_id) = setup_d1(db, sms_player, tester)
    with session_scope(db) as session:
        question = session.get(play.Question, qid)
        question.status = "settled"
        quiet = notify.quiet_hours_from(None)
        first = notify.plan_resend(session, question, utc(2026, 12, 17, 14), quiet, force=True)
        second = notify.plan_resend(session, question, utc(2026, 12, 17, 4), quiet, force=True)  # 23:00 ET
    assert first.queued == [f"settle-{qid}-{tester_id}-r1"] and second.queued == [f"settle-{qid}-{tester_id}-r2"]
    statuses = {k: s for k, s, _ in texts(db)}
    assert statuses == {f"settle-{qid}-{tester_id}-r1": "pending", f"settle-{qid}-{tester_id}-r2": "held"}
    assert all(pid == tester_id for _, _, pid in texts(db)) and outside != tester_id


def test_queue_is_once_per_player_per_question(db) -> None:
    qid, (pid,) = setup_d1(db, sms_player)
    with session_scope(db) as session:
        question = session.get(play.Question, qid)
        first = notify.queue_settlement(session, question, SETTLE_AT, notify.quiet_hours_from(None))
        second = notify.queue_settlement(session, question, SETTLE_AT, notify.quiet_hours_from(None))
        assert session.scalar(select(Forecast.id).where(Forecast.player_id == pid)) is not None
    assert (first.created, first.held, second.created, second.existing) == (1, 1, 0, 1)

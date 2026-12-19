"""T12 Linq bot (SPEC §6.2; LINQ-2, -3, -5, -6 floor, -8, -10; I9, I10, I11, I16) end to end through
`POST /webhooks/linq` with a fake Linq client (nothing is ever sent): onboarding, keywords, STOP, cap and judge
keyword, group guard, lock → typing → tapback → reveal → next with `lock_ts = received_at`, ASK_NUMBER once,
message limits, re-processing with the same keys, and settlement texts (once, quiet hours)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.channels.linq import bot as linq_bot
from app.channels.linq import messages as copy
from app.models import Feedback, Forecast, MessageLog, Player, WebhookEvent
from app.services import play
from tests.linq_bot_fakes import (
    MODELS,
    NOW,
    FakeLinq,
    error_result,
    events,
    log_rows,
    make_client,
    other_sender,
    post_event,
    say,
    seed_round,
    sms_players,
    text_event,
)
from tests.settle_fakes import FakeClimate, job_ctx, run
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock

CONSENT_D1 = "\n".join([
    copy.CONSENT_LINE,
    "New York high today, Fri Dec 18: will it reach 45°F or more?",
    "Morning NBM forecast: 44.6°F (run 11Z)",
    "Reply with a chance from 0 to 100.",
])
REVEAL_D1_65 = "\n".join([
    "Locked: you 65%",
    "Baseline: 43%",
    "Raw sims: 29 of 82 (35%)",
    "AI: Llama 64% · Qwen 20% (8:20 AM EST)",
    "NBM 44.6°F, run 11Z · Central Park",
])
QUESTION_D2 = "\n".join([
    "Chicago high today, Fri Dec 18: 34°F or more?",
    "Morning NBM forecast: 33.4°F (run 16Z)",
    "Reply 0-100.",
])
HIDDEN_D1 = ("43%", "37%", "29 of 82", "23 of 82", "64%", "20%")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
def fake() -> FakeLinq:
    return FakeLinq()


@pytest.fixture
def client(tmp_path, clean_env, clock, fake):
    with make_client(tmp_path, clock, fake) as test_client:
        yield test_client


def onboard(client, fake, clock, text: str = "PLAY", **kwargs) -> None:
    say(client, text, **kwargs)
    clock.advance(seconds=30)


# ============================================================================================ onboarding
def test_first_text_from_unknown_number_gets_consent_and_question_in_one_link_free_message(client, fake) -> None:
    ids = seed_round(client)
    say(client, "hi there")
    assert fake.texts() == [CONSENT_D1]
    body = fake.sends[0][1]
    assert body["message"]["parts"] == [{"type": "text", "value": CONSENT_D1}]  # one part, no link, no effect
    assert "effect" not in body["message"] and "override_optout" not in body
    assert body["message"]["idempotency_key"] == "in-" + events(client)[0].payload["data"]["id"] + "-1"
    [player] = sms_players(client)
    assert player.status == "active" and player.consent_at == NOW and player.is_tester is False
    assert player.active_question_id == ids["d1"] and player.prompt_snapshot_id == ids["d1_v2"]
    assert player.linq_chat_id == "chat-a" and player.phone_hash and len(player.phone_hash) == 64
    for hidden in HIDDEN_D1:  # blind before lock (I1): the prompt shows no hidden number
        assert hidden not in fake.texts()[0]


def test_play_with_a_tag_stores_the_source_tag(client, fake) -> None:
    seed_round(client)
    say(client, "play nyu")
    [player] = sms_players(client)
    assert player.source_tag == "NYU" and fake.texts() == [CONSENT_D1]


def test_first_text_web_gets_consent_first_and_the_link_as_its_own_message(client, fake) -> None:
    seed_round(client)
    say(client, "WEB")
    texts = fake.texts()
    assert texts == [CONSENT_D1, "LINK https://called-it.example/live"]
    link_body = fake.sends[1][1]
    assert link_body["message"]["parts"] == [{"type": "link", "value": "https://called-it.example/live"}]


def test_onboarding_while_paused_says_so_without_inventing_a_question(client, fake) -> None:
    say(client, "PLAY")
    assert fake.texts() == ["\n".join([copy.CONSENT_LINE, copy.PAUSED])]


# ================================================================================================ the play
def test_lock_then_typing_then_tapback_then_reveal_then_next(client, fake, clock) -> None:
    ids = seed_round(client)
    onboard(client, fake, clock)
    fake.clear()
    received = clock()
    say(client, "65", msg="msg-answer-1")
    assert fake.kinds() == ["typing", "react", "send", "send"]
    assert fake.calls[0] == ("typing", "chat-a") and fake.calls[1] == ("react", "msg-answer-1", "like")
    assert fake.texts() == [REVEAL_D1_65, QUESTION_D2]
    assert fake.keys() == ["in-msg-answer-1-1", "in-msg-answer-1-2"]
    with client.app.state.session_factory() as session:
        [forecast] = session.scalars(select(Forecast)).all()
        player = session.get(Player, forecast.player_id)
        assert (forecast.p, forecast.channel, forecast.question_id) == (0.65, "sms", ids["d1"])
        assert forecast.locked_at == received  # lock_ts = webhook_events.received_at
        assert forecast.snapshot_id == ids["d1_v2"] and forecast.prompt_snapshot_id == ids["d1_v2"]
        assert player.active_question_id == ids["d2"]
    [event] = [e for e in events(client) if e.payload["data"]["id"] == "msg-answer-1"]
    assert event.received_at == received and event.status == "done"


def test_sms_chat_gets_typing_but_no_tapback(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock, service="SMS")
    fake.clear()
    say(client, "65", service="SMS")
    assert fake.kinds() == ["typing", "send", "send"]  # D-030: SMS would turn the tapback into an extra text


def test_full_round_ends_with_round_done_and_the_results_time_after_quiet_hours(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    say(client, "65")
    clock.advance(seconds=30)
    fake.clear()
    say(client, "70%")
    reveal, nxt = fake.texts()
    assert reveal.startswith("Locked: you 70%\nBaseline: 68%\nRaw sims: 61 of 82 (74%)\nAI: Llama 53% · Qwen no forecast")
    assert reveal.endswith("NBM 33.4°F, run 16Z · Midway")
    # D1 settles ~01:15 ET Sat, inside quiet hours, so the text arrives at 07:30 ET.
    assert nxt == ("Round done. Results text after the official NWS reading (expected Sat Dec 19, 7:30 AM EST). "
                   "Text SCORE anytime.")


def test_every_message_has_at_most_six_lines_and_three_per_inbound(client, fake, clock) -> None:
    ids = seed_round(client)
    with client.app.state.session_factory() as session:  # a crowd of 3 others makes the reveal 6 lines long
        d1 = session.get(play.Question, ids["d1"])
        for _ in range(3):
            other = add_player(session)
            assert play.lock(session, player=other, question=d1, p=0.5, lock_ts=utc(2026, 12, 18, 14)).ok
        session.commit()
    for text in ("PLAY", "65", "SCORE", "HELP", "RULES", "WEB", "70", "FEEDBACK more cities", "lol"):
        before = len(fake.sends)
        say(client, text)
        clock.advance(seconds=20)
        assert len(fake.sends) - before <= copy.MAX_PER_INBOUND
    assert any(len(t.splitlines()) == 6 for t in fake.texts())  # the crowd reveal uses all 6 lines
    for chat, body in fake.sends:
        part = body["message"]["parts"]
        assert len(part) == 1
        if part[0]["type"] == "text":
            assert len(part[0]["value"].splitlines()) <= copy.MAX_LINES
            assert "**" not in part[0]["value"] and "`" not in part[0]["value"]


def test_unparseable_or_ambiguous_answer_gets_one_ask_number_then_quiet(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    fake.clear()
    say(client, "I think 70, maybe 75")
    say(client, "yes")
    say(client, "lol")
    assert fake.texts() == [copy.ASK_NUMBER]
    say(client, "65")  # a valid number still locks
    assert fake.texts()[1] == REVEAL_D1_65
    clock.advance(seconds=30)
    fake.clear()
    say(client, "no idea")  # the next question gets its own single ask
    assert fake.texts() == [copy.ASK_NUMBER]


def test_second_number_after_lock_doesnt_change_the_first_answer(client, fake, clock) -> None:
    ids = seed_round(client)
    onboard(client, fake, clock)
    say(client, "65")
    clock.advance(seconds=30)
    say(client, "70")  # locks D2 (the question now shown)
    clock.advance(seconds=30)
    fake.clear()
    say(client, "80")  # round complete: nothing to answer
    with client.app.state.session_factory() as session:
        values = {f.question_id: f.p for f in session.scalars(select(Forecast))}
    assert values == {ids["d1"]: 0.65, ids["d2"]: 0.70}
    assert fake.texts() == ["Your first answer stands: you 70%.\n" + copy.ROUND_DONE.format(
        eta_label="expected Sat Dec 19, 7:30 AM EST")]


def test_two_quick_texts_never_lock_a_question_sent_after_the_second_one(client, fake, clock) -> None:
    """The second number reached us before the next question went out, so it can't answer that question."""
    ids = seed_round(client)
    onboard(client, fake, clock)
    first = text_event("65", msg="m-1")
    second = text_event("70", msg="m-2")
    bot = client.app.state.linq_bot
    client.app.state.linq_bot = None  # both arrive before any processing
    assert post_event(client, first).status_code == 200
    clock.advance(seconds=1)
    assert post_event(client, second).status_code == 200
    client.app.state.linq_bot = bot
    clock.advance(seconds=5)
    fake.clear()
    for event in events(client)[-2:]:
        client.portal.call(bot.process_event, event.id)
    with client.app.state.session_factory() as session:
        values = {f.question_id: f.p for f in session.scalars(select(Forecast))}
    assert values == {ids["d1"]: 0.65}
    assert fake.texts() == [REVEAL_D1_65, QUESTION_D2, QUESTION_D2]


def test_answer_after_the_deadline_gets_closed_and_the_next_question(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    clock.now = utc(2026, 12, 18, 17, 0, 1)  # D1 locked at 12:00 PM EST
    fake.clear()
    say(client, "65")
    assert fake.texts() == ["That one closed at 12:00 PM EST. Here's the next:\n" + QUESTION_D2]
    assert [k for k in fake.kinds()] == ["send"]  # no typing or tapback without a lock


def test_queued_pre_deadline_answer_locks_at_received_at_with_the_snapshot_of_that_moment(client, fake, clock) -> None:
    """The webhook arrived before the deadline; the worker ran after the deadline and after a newer snapshot."""
    ids = seed_round(client)
    onboard(client, fake, clock)
    bot = client.app.state.linq_bot
    client.app.state.linq_bot = None  # the process died right after answering 200
    clock.now = utc(2026, 12, 18, 16, 59, 59)
    assert post_event(client, text_event("65", msg="late-1")).status_code == 200
    [pending] = [e for e in events(client) if e.status == "pending"]
    with client.app.state.session_factory() as session:
        d1 = session.get(play.Question, ids["d1"])
        add_snapshot(session, d1, utc(2026, 12, 18, 17, 5), nbm=47.0, p_ref=0.81, k=70, run_utc=utc(2026, 12, 18, 16))
        add_model_snapshot(session, d1, "meta-llama/llama-x", 0.9, utc(2026, 12, 18, 17, 5))
        d1.status = "closed"  # roll_slate ran in between
        session.commit()
    client.app.state.linq_bot = bot
    clock.now = utc(2026, 12, 18, 17, 3)
    fake.clear()
    counts = client.portal.call(bot.sweep)
    assert counts == {"done": 1}
    with client.app.state.session_factory() as session:
        forecast = session.scalars(select(Forecast)).one()
        event = session.get(WebhookEvent, pending.id)
    assert forecast.locked_at == event.received_at == utc(2026, 12, 18, 16, 59, 59)
    assert forecast.snapshot_id == ids["d1_v2"]  # not the 17:05 snapshot
    assert fake.texts()[0] == REVEAL_D1_65  # Baseline 43%, 29 of 82, Llama 64%: the numbers stored at lock_ts


# ================================================================================================ keywords
def test_stop_confirms_once_with_override_then_silence_until_play(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    fake.clear()
    say(client, "Stop")
    assert fake.texts() == [copy.STOP]
    assert fake.sends[0][1]["override_optout"] is True
    [player] = sms_players(client)
    assert player.status == "stopped" and player.stopped_at is not None
    for text in ("65", "HELP", "STOP", "hello?"):
        say(client, text)
    assert fake.texts() == [copy.STOP]  # permanent silence (I9)
    clock.advance(minutes=5)
    say(client, "START")
    assert fake.texts()[1] == CONSENT_D1  # re-joined: consent again, then the game
    assert sms_players(client)[0].status == "active"


def test_stop_from_an_unknown_number_is_recorded_and_confirmed_once(client, fake) -> None:
    say(client, "STOP")
    say(client, "STOP")
    assert fake.texts() == [copy.STOP]
    [player] = sms_players(client)
    assert player.status == "stopped" and player.consent_at is None


@pytest.mark.parametrize("text", ["CANCEL", "quit", "End"])
def test_linq_opt_out_words_count_as_stop_only_as_the_whole_message(client, fake, clock, text) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    fake.clear()
    say(client, text)
    assert fake.texts() == [copy.STOP]


def test_help_rules_score_web_feedback(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    fake.clear()
    dashed = "-".join((other_sender(99)[2:5], other_sender(99)[5:8], other_sender(99)[8:]))  # built at runtime
    for text in ("help", "RULES please", "score", "web", f"feedback more cities like {dashed} please"):
        say(client, text)
    texts = fake.texts()
    assert texts[0] == copy.HELP and texts[1] == copy.RULES
    assert texts[2] == "You have 0 locked calls, none settled yet.\nResults text after the official NWS reading."
    assert texts[3] == "LINK https://called-it.example/live"
    assert texts[4] == copy.FEEDBACK_THANKS
    with client.app.state.session_factory() as session:
        [note] = session.scalars(select(Feedback)).all()
    assert note.text == "more cities like <number> please" and note.channel == "sms" and not note.consent_to_quote


# ============================================================================================== cap + judge
def fill_public_places(client, n: int) -> None:
    with client.app.state.session_factory() as session:
        for i in range(n):
            session.add(Player(channel="sms", linq_chat_id=f"filler-{i}", status="active", is_tester=False))
        session.commit()


def test_player_71_is_capped_without_a_link_and_web_still_works(client, fake, clock) -> None:
    seed_round(client)
    fill_public_places(client, 70)
    say(client, "PLAY", chat="chat-71", sender=other_sender(71))
    assert fake.texts() == [copy.CAPPED]
    newest = sms_players(client)[-1]
    assert newest.status == "capped" and newest.linq_chat_id == "chat-71"
    say(client, "65", chat="chat-71", sender=other_sender(71))
    say(client, "WEB", chat="chat-71", sender=other_sender(71))
    assert fake.texts() == [copy.CAPPED, copy.CAPPED, "LINK https://called-it.example/live"]
    assert fake.sends[-1][1]["message"]["parts"] == [{"type": "link", "value": "https://called-it.example/live"}]
    with client.app.state.session_factory() as session:
        assert session.scalars(select(Forecast)).all() == []  # a capped player can't lock by text


def test_judge_keyword_bypasses_the_cap_and_flags_a_tester(client, fake, clock) -> None:
    seed_round(client)
    fill_public_places(client, 70)
    say(client, "play judge", chat="chat-judge", sender=other_sender(72))
    assert fake.texts() == [CONSENT_D1]
    judge = sms_players(client)[-1]
    assert judge.status == "active" and judge.is_tester is True and judge.source_tag is None  # keyword never stored
    # A capped player who later texts the keyword gets in too.
    say(client, "PLAY", chat="chat-73", sender=other_sender(73))
    say(client, "PLAY JUDGE", chat="chat-73", sender=other_sender(73))
    capped_then_judge = sms_players(client)[-1]
    assert capped_then_judge.status == "active" and capped_then_judge.is_tester is True
    assert fake.texts()[-2:] == [copy.CAPPED, CONSENT_D1]


def test_judge_keyword_comes_from_settings(tmp_path, clean_env, clock) -> None:
    fake = FakeLinq()
    with make_client(tmp_path, clock, fake, judge_keyword="SECRETWORD", public_player_cap=0) as client:
        seed_round(client)
        say(client, "PLAY JUDGE", chat="c1", sender=other_sender(5))
        say(client, "PLAY secretword", chat="c2", sender=other_sender(6))
        first, second = sms_players(client)
        assert (first.status, first.is_tester) == ("capped", False)
        assert (second.status, second.is_tester) == ("active", True)


# =============================================================================================== group guard
def test_group_chat_gets_exactly_one_reply_and_no_player(client, fake) -> None:
    seed_round(client)
    for text in ("PLAY", "65", "hello?"):
        say(client, text, chat="group-1", is_group=True)
    assert fake.texts() == [copy.GROUP]
    assert sms_players(client) == []
    with client.app.state.session_factory() as session:
        assert session.scalars(select(Forecast)).all() == []


def test_null_is_group_is_looked_up_and_a_failed_lookup_is_retried_by_the_sweep(client, fake, clock) -> None:
    seed_round(client)
    say(client, "PLAY", chat="chat-n", is_group=None)
    [event] = events(client)
    assert event.status == "error" and "lookup" in (event.error or "") and fake.sends == []
    fake.chats["chat-n"] = linq_bot.LinqResult(ok=True, status=200, data={"is_group": False})
    clock.advance(minutes=1)
    assert client.portal.call(client.app.state.linq_bot.sweep) == {"done": 1}
    assert fake.texts() == [CONSENT_D1]
    assert [c[0] for c in fake.calls].count("get_chat") == 2


# ================================================================================================ health
def test_opted_out_403_marks_the_player_stopped_and_stops_the_replies(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    fake.clear()
    fake.send_results = [error_result(403, 2024, "Recipient asked you to stop messaging them")]
    say(client, "65")
    assert len(fake.sends) == 1  # Msg 2 is not attempted after the refusal
    [player] = sms_players(client)
    assert player.status == "stopped"
    rows = {r.idempotency_key: r.status for r in log_rows(client, "out") if r.idempotency_key}
    assert sorted(rows.values()).count("skipped") == 1 and "failed" in rows.values()


def test_other_403_marks_the_chat_unhealthy_and_critical_chats_get_nothing(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    fake.clear()
    fake.send_results = [error_result(403, 2027, "line restricted")]
    say(client, "65")
    assert sms_players(client)[0].chat_health == "BLOCKED"
    fake.clear()
    say(client, "70", health="CRITICAL")
    assert fake.sends == [] and sms_players(client)[0].chat_health == "CRITICAL"


# =================================================================================== idempotency + re-runs
def test_duplicate_delivery_is_processed_once(client, fake, clock) -> None:
    seed_round(client)
    payload = text_event("PLAY")
    assert post_event(client, payload).json() == {"ok": True}
    clock.advance(seconds=40)  # Linq retries with a new timestamp and signature; same event_id
    assert post_event(client, payload).json() == {"ok": True, "duplicate": True}
    assert fake.texts() == [CONSENT_D1] and len(events(client)) == 1


def test_same_message_in_a_second_event_is_dropped(client, fake) -> None:
    seed_round(client)
    first = text_event("PLAY", msg="same-message")
    second = text_event("PLAY", msg="same-message")
    assert post_event(client, first).json() == {"ok": True}
    assert post_event(client, second).json() == {"ok": True, "duplicate": True}
    assert len(fake.sends) == 1


def test_a_crashed_worker_rerun_reuses_the_same_keys_and_reveal(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    fake.clear()
    say(client, "65", msg="crash-1")
    first_keys, first_texts = fake.keys(), fake.texts()
    # Pretend the worker died after sending: the row is still `working` and the sweep picks it up 5 min later.
    with client.app.state.session_factory() as session:
        event = session.scalars(select(WebhookEvent).where(WebhookEvent.message_id == "crash-1")).one()
        event.status, event.processed_at = "working", clock()
        session.commit()
    clock.advance(minutes=6)
    fake.clear()
    assert client.portal.call(client.app.state.linq_bot.sweep) == {"done": 1}
    assert fake.keys() == first_keys == ["in-crash-1-1", "in-crash-1-2"]  # Linq dedupes these: nothing twice
    assert fake.texts()[0] == first_texts[0] == REVEAL_D1_65
    with client.app.state.session_factory() as session:
        assert len(session.scalars(select(Forecast)).all()) == 1


def test_stored_payload_has_no_phone_number(client, fake) -> None:
    from tests.linq_fakes import LINE, SENDER

    seed_round(client)
    say(client, "PLAY")
    [event] = events(client)
    stored = str(event.payload)
    assert SENDER not in stored and LINE not in stored and SENDER[2:] not in stored
    assert event.payload["data"]["sender_handle"]["handle"] == sms_players(client)[0].phone_hash
    assert event.message_id == event.payload["data"]["id"] and event.attempts == 1


def test_other_payload_versions_and_outbound_echoes_get_no_reply(client, fake) -> None:
    seed_round(client)
    say(client, "PLAY", version="2025-01-01")
    echo = text_event("PLAY", chat="chat-echo")
    echo["data"]["direction"] = "outbound"
    assert post_event(client, echo).status_code == 200
    assert fake.sends == [] and sms_players(client) == []
    assert [e.status for e in events(client)] == ["skipped", "skipped"]


def test_message_failed_event_marks_our_message_failed(client, fake) -> None:
    from tests.linq_fakes import load_linq

    seed_round(client)
    say(client, "PLAY")
    [row] = [r for r in log_rows(client, "out") if r.kind == copy.KIND_CONSENT]
    failed = load_linq("webhook_message_failed")
    failed["data"]["message_id"] = row.linq_message_id
    assert post_event(client, failed).status_code == 200
    [row] = [r for r in log_rows(client, "out") if r.kind == copy.KIND_CONSENT]
    assert row.status == "failed" and "4006" in row.error


# ======================================================================================== settlement texts
def settled_text_setup(client, clock, fake) -> dict[str, int]:
    """A Dec 16 D1 (real final CLI: 57 °F ≥ 56 → YES) answered by text."""
    with client.app.state.session_factory() as session:
        q = add_question(session, code="D1", station="KNYC", target=utc(2026, 12, 16).date(), threshold=56,
                         opens_at=utc(2026, 12, 15, 17), deadline=utc(2026, 12, 16, 17))
        add_snapshot(session, q, utc(2026, 12, 16, 12), nbm=55.2, p_ref=0.4268, k=29, run_utc=utc(2026, 12, 16, 11))
        add_model_snapshot(session, q, "meta-llama/llama-x", 0.6421, utc(2026, 12, 16, 12, 20))
        add_model_snapshot(session, q, "qwen/qwen-y", None, utc(2026, 12, 16, 12, 20))
        session.commit()
        qid = q.id
    clock.now = utc(2026, 12, 16, 15)
    say(client, "PLAY")
    clock.advance(seconds=30)
    say(client, "70")
    return {"q": qid, "player": sms_players(client)[0].id}


def ctx_for(client, clock):
    """A leader job context with the app's notifier (the Linq one, on the fake client) and model names."""
    return job_ctx(client.app.state.session_factory, clock, client.app.state.notifier, nebius_models=MODELS)


def settle(client, clock, fake) -> str:
    with FakeClimate().mock():
        return run("settle_daily", ctx_for(client, clock))


def test_settlement_text_once_per_player_held_in_quiet_hours_until_0730(client, fake, clock) -> None:
    ids = settled_text_setup(client, clock, fake)
    fake.clear()
    clock.now = utc(2026, 12, 17, 7)  # 02:00 ET: the final CLI is in, but it's quiet hours
    assert settle(client, clock, fake) == "ok"
    assert fake.sends == []
    [row] = [r for r in log_rows(client) if r.kind == "settlement"]
    assert (row.status, row.idempotency_key) == ("held", f"settle-{ids['q']}-{ids['player']}")
    clock.now = utc(2026, 12, 17, 12, 29)  # 07:29 ET: still held
    assert run("flush_held_messages", ctx_for(client, clock)) == "ok" and fake.sends == []
    clock.now = utc(2026, 12, 17, 12, 30)  # 07:30 ET
    assert run("flush_held_messages", ctx_for(client, clock)) == "ok"
    assert fake.keys() == [f"settle-{ids['q']}-{ids['player']}"]
    assert fake.texts() == ["\n".join([
        "Settled: New York high Wed Dec 16 = 57°F (NWS) -> YES",
        "You 70% · Brier 0.090 · Edge +0.239",
        "Baseline 43% · Sims 35% · Llama 64% · Qwen no forecast",
        "Rank 1 of 1 (provisional)",
        copy.FEEDBACK_PROMPT,
    ])]
    for _ in range(2):  # once per player per question
        clock.advance(minutes=5)
        assert run("flush_held_messages", ctx_for(client, clock)) == "ok"
        assert settle(client, clock, fake) == "ok"
    assert len(fake.sends) == 1
    [row] = [r for r in log_rows(client) if r.kind == "settlement"]
    assert row.status == "sent" and row.linq_message_id


@pytest.mark.parametrize("change", [{"chat_health": "BLOCKED"}, {"chat_health": "CRITICAL"},
                                    {"status": "stopped"}])
def test_settlement_text_skips_a_player_who_stopped_or_whose_chat_went_bad_while_held(client, fake, clock,
                                                                                      change) -> None:
    settled_text_setup(client, clock, fake)
    fake.clear()
    clock.now = utc(2026, 12, 17, 7)  # 02:00 ET: settled and held
    assert settle(client, clock, fake) == "ok"
    with client.app.state.session_factory() as session:
        player = session.scalars(select(Player).where(Player.channel == "sms")).one()
        for key, value in change.items():
            setattr(player, key, value)
        session.commit()
    clock.now = utc(2026, 12, 17, 12, 30)  # 07:30 ET
    assert run("flush_held_messages", ctx_for(client, clock)) == "ok"
    assert fake.sends == []
    [row] = [r for r in log_rows(client) if r.kind == "settlement"]
    assert row.status == "skipped"


def test_no_settlement_row_for_a_chat_already_blocked_when_the_question_settles(client, fake, clock) -> None:
    settled_text_setup(client, clock, fake)
    with client.app.state.session_factory() as session:
        player = session.scalars(select(Player).where(Player.channel == "sms")).one()
        player.chat_health = "BLOCKED"
        session.commit()
    fake.clear()
    clock.now = utc(2026, 12, 17, 13)  # 08:00 ET: outside quiet hours
    assert settle(client, clock, fake) == "ok"
    assert fake.sends == [] and [r for r in log_rows(client) if r.kind == "settlement"] == []


def test_typing_and_tapback_are_logged_for_proof_without_keys(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    say(client, "65")
    calls = [(r.kind, r.status, r.idempotency_key) for r in log_rows(client, "out") if r.kind in ("typing", "tapback")]
    assert calls == [("typing", "sent", None), ("tapback", "sent", None)]
    inbound = [(r.kind, r.linq_message_id is not None) for r in log_rows(client, "in")]
    assert inbound == [("onboarding", True), ("answer", True)]


def test_no_linq_key_means_nothing_is_sent_and_rows_say_so(tmp_path, clean_env, clock) -> None:
    from app.config import Settings
    from app.main import create_app
    from tests.linq_bot_fakes import make_settings

    settings: Settings = make_settings(tmp_path)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    from fastapi.testclient import TestClient

    with TestClient(create_app(settings, changelog_path=changelog, clock=clock)) as client:
        assert client.app.state.linq_client is None
        seed_round(client)
        say(client, "PLAY")
        [row] = [r for r in log_rows(client, "out")]
        assert row.status == "failed" and "LINQ_API_KEY" in row.error


def test_received_at_is_the_request_time_not_the_processing_time(client, fake, clock) -> None:
    seed_round(client)
    say(client, "PLAY")
    [event] = events(client)
    assert event.received_at == NOW and event.processed_at == NOW
    assert event.status == "done"
    clock.advance(hours=1)
    assert client.portal.call(client.app.state.linq_bot.sweep) == {}  # nothing left to do


def test_messages_kinds_fit_the_column() -> None:
    for name in dir(copy):
        if name.startswith("KIND_"):
            assert len(getattr(copy, name)) <= 16
    assert len("onboarding") <= 16


def test_reply_key_is_hyphenated_and_safe() -> None:
    assert linq_bot.reply_key("89e3566e-1d13-49e5-a8ee-48490d5bfeb7", 2) == "in-89e3566e-1d13-49e5-a8ee-48490d5bfeb7-2"
    odd = linq_bot.reply_key("weird:id/with spaces", 1)
    assert copy.key_ok(odd) and odd.startswith("in-") and ":" not in odd


def test_command_parsing() -> None:
    assert linq_bot.command_of("  play   NYU now ") == linq_bot.Command("PLAY", "NYU now", "PLAY NYU NOW")
    assert linq_bot.command_of("STOP.").is_stop and linq_bot.command_of("stop texting me").is_stop
    assert not linq_bot.command_of("end of day maybe 60").is_stop
    assert linq_bot.command_of("Opt out").is_stop
    assert linq_bot.command_of("65").word == "" and linq_bot.command_of("Stopped at 65").word == "STOPPED"


def test_unused_message_log_columns_stay_phone_free(client, fake, clock) -> None:
    seed_round(client)
    onboard(client, fake, clock)
    say(client, "65")
    for row in log_rows(client):
        for value in (row.error, row.idempotency_key, row.linq_message_id, row.kind):
            assert value is None or "+1" not in value
    assert timedelta(0) <= clock() - NOW
    assert all(isinstance(r, MessageLog) for r in log_rows(client))


# ===================================================================================================== /proof
def test_proof_lists_the_craft_with_live_counts_and_nothing_personal(client, fake, clock) -> None:
    from tests.linq_fakes import SENDER

    seed_round(client)
    onboard(client, fake, clock)
    say(client, "65")
    say(client, "PLAY", chat="group-9", is_group=True)
    html = client.get("/proof").text
    assert "Typing indicator" in html and "1 typing indicators so far" in html
    assert "Tapback on your answer" in html and "1 tapbacks so far" in html
    assert "3 texts verified and handled so far" in html  # PLAY, 65, the group text
    assert "4 messages sent with a key so far" in html  # consent, reveal, next, GROUP
    assert "1 group chats answered once so far" in html
    assert SENDER not in html and SENDER[2:] not in html and "chat-a" not in html
    for hidden in ("43%", "29 of 82", "68%", "61 of 82"):  # D2 is still open for this... and everyone else
        assert hidden not in html

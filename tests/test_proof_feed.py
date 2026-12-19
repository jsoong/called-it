"""T18 anonymized live text feed on `/proof` and `/api/turns` (WEB-7; I1, I4, I15; USR-2): the last 10 round trips
with channel, question code, typing, tapback, reply time and the question's state; no phone numbers, chat ids, names,
message text or probabilities (not even after settlement); shadow questions and unanswered texts left out; sender
counts with testers apart. Texts go through the real bot with the fake Linq client (nothing is sent)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.channels.linq.bot import reply_key
from app.models import MessageLog, Player, Question, WebhookEvent
from app.services import proof, settlement
from tests.linq_bot_fakes import NOW, FakeLinq, make_client, other_sender, say, seed_round
from tests.linq_fakes import SENDER
from tests.slate_fakes import add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock

HIDDEN_ROUND = ("43%", "37%", "29 of 82", "23 of 82", "64%", "20%", "68%", "61 of 82", "53%")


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


def feed(client) -> proof.TextFeed:
    with client.app.state.session_factory() as session:
        return proof.text_feed(session, client.app.state.settings.public_player_cap)


def play_two_players(client, clock) -> None:
    """iMessage player: PLAY → 65 (locks D1). SMS player: PLAY → 40 (locks D1, no tapback on SMS)."""
    say(client, "PLAY")
    clock.advance(seconds=30)
    say(client, "65")
    clock.advance(seconds=30)
    say(client, "PLAY", chat="chat-b", sender=other_sender(7), service="SMS")
    clock.advance(seconds=30)
    say(client, "40", chat="chat-b", sender=other_sender(7), service="SMS")
    clock.advance(seconds=30)


# ================================================================================================= the rows
def test_feed_lists_round_trips_newest_first_with_channel_code_typing_tapback(client, clock) -> None:
    seed_round(client)
    play_two_players(client, clock)
    rows = feed(client).rows
    assert [(r.channel, r.what, r.question_code) for r in rows] == [
        ("SMS", "Answer locked, reveal sent", "D1"),
        ("SMS", "First text: welcome + question", "D1"),
        ("iMessage", "Answer locked, reveal sent", "D1"),
        ("iMessage", "First text: welcome + question", "D1"),
    ]
    sms_lock, _, imessage_lock, imessage_join = rows
    assert (imessage_lock.typing, imessage_lock.tapback, imessage_lock.replies) == (True, True, 2)
    assert imessage_lock.is_lock and imessage_lock.result == "waiting for the official reading"
    assert (sms_lock.typing, sms_lock.tapback) == (True, None)  # no tapback on SMS (D-030)
    assert (imessage_join.typing, imessage_join.tapback, imessage_join.replies) == (None, None, 1)
    assert imessage_lock.at == NOW + timedelta(seconds=30)  # the arrival time, not the processing time
    assert all(r.reply_ms == 0 for r in rows)  # the fake clock doesn't move inside one request


def test_page_renders_the_feed_and_marks_sms_tapbacks(client, clock) -> None:
    seed_round(client)
    play_two_players(client, clock)
    html = client.get("/proof").text
    assert "Live text feed, anonymized" in html and "The last 4 texts the game answered" in html
    assert "Answer locked, reveal sent" in html and "not on SMS" in html and "✓" in html
    assert "<td>iMessage</td>" in html and "<td>SMS</td>" in html and "<td>D1</td>" in html
    assert "Fri Dec 18, 10:00 AM EST" in html  # arrival time in ET
    assert "2</strong> outside people have texted the line" in html and "(0 testers excluded)" in html
    assert 'href="/api/turns"' in html


def test_feed_never_shows_numbers_chat_ids_text_or_any_probability(client, clock) -> None:
    seed_round(client)
    play_two_players(client, clock)
    say(client, "FEEDBACK more cities please")
    html = client.get("/proof").text
    turns = client.get("/api/turns").text
    for text in (html, turns):
        for secret in (SENDER, SENDER[2:], other_sender(7), other_sender(7)[2:], "chat-a", "chat-b", "msg-chat",
                       "more cities", "65%", "40%"):
            assert secret not in text, secret
        for hidden in HIDDEN_ROUND:
            assert hidden not in text, hidden
    body = json.loads(turns)
    assert "65" not in turns and "40" not in json.dumps(body["turns"])  # no answer in any form
    assert set(body["turns"][0]) == {"at", "channel", "what", "question", "typing", "tapback", "reply_ms", "replies",
                                     "result"}
    assert body["turns"][0]["what"] == "FEEDBACK noted"


def test_after_settlement_the_row_says_settled_and_still_shows_no_probability(client, clock) -> None:
    ids = seed_round(client)
    play_two_players(client, clock)
    with client.app.state.session_factory() as session:
        question = session.get(Question, ids["d1"])
        question.status = "closed"
        settlement.settle_question(session, question, settlement.Reading(47, "iem_cli", "p", None, None),
                                   utc(2026, 12, 19, 7))
        session.commit()
    rows = feed(client).rows
    assert [r.result for r in rows if r.is_lock] == ["settled", "settled"]
    html = client.get("/proof").text
    assert "<td>settled</td>" in html
    for text in ("65%", "40%", "0.123", "0.360"):  # the calls and their Brier scores stay private
        assert text not in html


def test_api_turns_matches_the_page(client, clock) -> None:
    seed_round(client)
    play_two_players(client, clock)
    body = client.get("/api/turns").json()
    assert [t["what"] for t in body["turns"]] == [r.what for r in feed(client).rows]
    assert body["turns"][0] == {"at": "2026-12-18T15:01:30Z", "channel": "SMS", "what": "Answer locked, reveal sent",
                                "question": "D1", "typing": True, "tapback": None, "reply_ms": 0, "replies": 2,
                                "result": "waiting for the official reading"}
    assert body["senders"] == {"outside": 2, "testers_excluded": 0, "capped": 0}


# ============================================================================================ what's left out
def test_only_the_last_ten_round_trips_are_listed(client, clock) -> None:
    seed_round(client)
    say(client, "PLAY")
    for _ in range(12):
        clock.advance(seconds=10)
        say(client, "HELP")
    rows = feed(client).rows
    assert len(rows) == 10 and {r.what for r in rows} == {"HELP answered"}
    assert rows[0].at == NOW + timedelta(seconds=120) and rows[-1].at == NOW + timedelta(seconds=30)
    assert [r.at for r in rows] == sorted((r.at for r in rows), reverse=True)


def test_texts_without_a_reply_are_not_round_trips(client, clock) -> None:
    seed_round(client)
    say(client, "PLAY")
    clock.advance(seconds=10)
    say(client, "STOP")
    clock.advance(seconds=10)
    say(client, "65")  # stopped: silence (I9)
    clock.advance(seconds=10)
    say(client, "hello?")  # still silence
    assert [r.what for r in feed(client).rows] == ["STOP confirmed", "First text: welcome + question"]


def test_failed_sends_are_not_round_trips_and_group_guards_are(client, clock, fake) -> None:
    from tests.linq_bot_fakes import error_result

    seed_round(client)
    fake.send_results = [error_result(500, 3000, "down")]  # the first reply fails (the fake pops one per send)
    say(client, "PLAY")
    clock.advance(seconds=10)
    say(client, "hi all", chat="group-1", is_group=True, sender=other_sender(3))
    rows = feed(client).rows
    assert [(r.what, r.question_code) for r in rows] == [("Group chat: asked to text 1-on-1", None)]


def test_shadow_question_rows_are_left_out(client, clock) -> None:
    seed_round(client)
    with client.app.state.session_factory() as session:
        shadow = add_question(session, code="S0", station="KNYC", target=utc(2026, 12, 17).date(), shadow=True,
                              status="settled")
        add_snapshot(session, shadow, utc(2026, 12, 17, 12))
        player = Player(channel="sms", status="active", is_tester=True, linq_chat_id="chat-z")
        session.add(player)
        session.flush()
        add_round_trip(session, player.id, shadow.id, "msg-shadow-1", NOW, "reveal")
        session.commit()
    assert feed(client).rows == ()


# ======================================================================================== hand-built round trips
def add_round_trip(session, player_id: int | None, question_id: int | None, message_id: str, at, first_kind: str,
                   *, reply_after_ms: int = 0, service: str | None = "iMessage", typing_ok: bool | None = True,
                   tapback_ok: bool | None = True, status: str = "sent") -> None:
    """The rows the bot writes for one text: the webhook event, the inbound row, replies, typing and tapback."""
    if service is not None:
        session.add(WebhookEvent(webhook_id=f"evt-{message_id}", event_type="message.received", received_at=at,
                                 status="done", message_id=message_id,
                                 payload={"data": {"id": message_id, "service": service}}))
    question = session.get(Question, question_id) if question_id else None
    code = question.code if question else None
    session.add(MessageLog(created_at=at, player_id=player_id, direction="in", kind="answer",
                           linq_message_id=message_id, question_id=question_id, question_code=code))
    sent_at = at + timedelta(milliseconds=reply_after_ms)
    for n, kind in enumerate((first_kind, "next"), 1):
        session.add(MessageLog(created_at=at, player_id=player_id, direction="out", kind=kind, status=status,
                               idempotency_key=reply_key(message_id, n), question_id=question_id, question_code=code,
                               sent_at=sent_at if status == "sent" else None, ok=status == "sent"))
    for kind, ok in (("typing", typing_ok), ("tapback", tapback_ok)):
        if ok is not None:
            session.add(MessageLog(created_at=at, player_id=player_id, direction="out", kind=kind, status="sent",
                                   question_id=question_id, ok=ok))
    session.flush()


def test_reply_time_runs_from_arrival_to_the_first_reply(client) -> None:
    ids = seed_round(client)
    with client.app.state.session_factory() as session:
        fast, slow = (Player(channel="sms", status="active", linq_chat_id=f"chat-{n}") for n in ("f", "s"))
        session.add_all([fast, slow])
        session.flush()
        add_round_trip(session, fast.id, ids["d1"], "m-fast", NOW, "reveal", reply_after_ms=850)
        add_round_trip(session, slow.id, ids["d2"], "m-slow", NOW + timedelta(minutes=1), "reveal",
                       reply_after_ms=1340, service="RCS", typing_ok=False, tapback_ok=False)
        session.commit()
    rows = feed(client).rows
    assert [(r.question_code, r.channel, r.reply_ms, r.typing, r.tapback) for r in rows] == [
        ("D2", "RCS", 1340, False, False), ("D1", "iMessage", 850, True, True)]
    html = client.get("/proof").text
    assert "<td class=\"nowrap\">1.3 s</td>" in html and "<td class=\"nowrap\">850 ms</td>" in html
    assert "<td>failed</td>" in html


def test_unknown_service_shows_as_text_and_unknown_reply_kind_is_generic(client) -> None:
    ids = seed_round(client)
    with client.app.state.session_factory() as session:
        player = Player(channel="sms", status="active", linq_chat_id="chat-u")
        session.add(player)
        session.flush()
        add_round_trip(session, player.id, ids["d1"], "m-unknown", NOW, "something_new", service=None,
                       typing_ok=None, tapback_ok=None)
        session.commit()
    [row] = feed(client).rows
    assert (row.channel, row.what, row.typing, row.tapback, row.is_lock) == ("text", "Reply sent", None, None, False)


def test_empty_feed_explains_what_will_appear(client) -> None:
    html = client.get("/proof").text
    assert "No texts answered yet" in html and "0</strong> outside people have texted the line" in html
    assert client.get("/api/turns").json()["turns"] == []


# ================================================================================================ sender counts
def test_sender_counts_match_the_database_with_testers_apart(client, clock) -> None:
    seed_round(client)
    say(client, "PLAY")
    say(client, "PLAY JUDGE", chat="chat-j", sender=other_sender(11))
    say(client, "PLAY", chat="chat-c", sender=other_sender(12))
    current = feed(client)
    with client.app.state.session_factory() as session:
        sms = list(session.scalars(select(Player).where(Player.channel == "sms")))
    assert current.outside_senders == sum(1 for p in sms if not p.is_tester and p.status != "capped") == 2
    assert current.tester_senders == sum(1 for p in sms if p.is_tester) == 1
    assert current.capped_senders == 0
    html = client.get("/proof").text
    assert "2</strong> outside people have texted the line" in html and "(1 tester excluded)" in html

"""T14 (v2) fixes from own testing of the live round and the text bot (no peer notes arrived in time):

1. Text chatter after a player's last lock ("thanks!", "ok", a bare yes) gets where the round stands, not
   "Your first answer stands" (that note is only for a text that tries to give a chance).
2. "Round done" names any daily-slate city whose question isn't open yet (paused for stale data, or between the noon
   close and the next `roll_slate`), on the web and by text, so a player isn't told the round is over while Chicago
   waits.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.changelog import load_changelog
from app.channels import formatting
from app.channels.linq import bot as linq_bot
from app.channels.linq import messages as copy
from app.config import Settings
from app.core.parser import parse_probability
from app.db import session_scope
from app.main import create_app
from app.models import Forecast, Question
from app.services import play
from tests.linq_bot_fakes import FakeLinq, make_client, say, seed_round
from tests.slate_fakes import add_player, add_question, add_snapshot, utc
from tests.test_pages import BANNED
from tests.weather_fakes import FakeClock, make_factory

NOW = utc(2026, 12, 18, 15)  # 10:00 ET / 09:00 CT: D1 locks 17:00Z, D2 locks 18:00Z
ROUND_DONE_DEC18 = copy.ROUND_DONE.format(eta_label="expected Sat Dec 19, 7:30 AM EST")
CHICAGO_WAITING = ("Chicago's question isn't open yet: we open a question only once fresh forecast data is in. "
                   "Text PLAY later.")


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


def seed_new_york_only(client: TestClient) -> int:
    """D1 (KNYC, T=45) open with one snapshot; Chicago has no open question (its data is late)."""
    with client.app.state.session_factory() as session:
        d1 = add_question(session, code="D1", station="KNYC", threshold=45, deadline=utc(2026, 12, 18, 17))
        add_snapshot(session, d1, utc(2026, 12, 18, 13), nbm=44.6, p_ref=0.4268, k=29, run_utc=utc(2026, 12, 18, 11))
        session.commit()
        return d1.id


def play_whole_round(client: TestClient, fake: FakeLinq, clock: FakeClock) -> dict[str, int]:
    """PLAY, then 65 for D1 and 70 for D2: the round is complete."""
    ids = seed_round(client)
    for text in ("PLAY", "65", "70"):
        say(client, text)
        clock.advance(seconds=30)
    fake.clear()
    return ids


def locked_values(client: TestClient) -> dict[int, float]:
    with client.app.state.session_factory() as session:
        return {f.question_id: f.p for f in session.scalars(select(Forecast))}


# ================================================================================ 1. chatter after the last lock
@pytest.mark.parametrize("text", ["thanks!", "ok", "hi", "yes", "who won?", "lol 😂"])
def test_chatter_after_the_round_gets_where_the_round_stands_without_the_first_answer_note(
        client, fake, clock, text) -> None:
    ids = play_whole_round(client, fake, clock)
    say(client, text)
    assert fake.texts() == [ROUND_DONE_DEC18]
    assert fake.kinds() == ["send"]  # no typing, no tapback: nothing locked
    assert locked_values(client) == {ids["d1"]: 0.65, ids["d2"]: 0.70}


@pytest.mark.parametrize("text", ["80", "80%", "maybe 60 or 70", "150"])
def test_a_text_that_tries_to_change_a_locked_answer_still_hears_the_first_answer_stands(
        client, fake, clock, text) -> None:
    ids = play_whole_round(client, fake, clock)
    say(client, text)
    assert fake.texts() == ["Your first answer stands: you 70%.\n" + ROUND_DONE_DEC18]
    assert locked_values(client) == {ids["d1"]: 0.65, ids["d2"]: 0.70}


def test_chatter_still_gets_an_answer_every_time_and_each_reply_is_one_message(client, fake, clock) -> None:
    play_whole_round(client, fake, clock)
    for text in ("thanks", "ok"):
        say(client, text)
        clock.advance(seconds=30)
    assert fake.texts() == [ROUND_DONE_DEC18, ROUND_DONE_DEC18]


def test_chatter_before_locking_the_active_question_still_gets_one_ask_number(client, fake, clock) -> None:
    seed_round(client)
    say(client, "PLAY")
    clock.advance(seconds=30)
    fake.clear()
    say(client, "thanks")
    say(client, "ok")
    assert fake.texts() == [copy.ASK_NUMBER]  # unchanged: the active question is open and unlocked


@pytest.mark.parametrize(("text", "tries"), [
    ("65", True), ("65%", True), ("0.4", True), ("coin flip", True), ("60 or 70", True), ("150", True),
    ("thanks", False), ("yes", False), ("no", False), ("", False), ("ok!", False),
])
def test_tries_an_answer(text: str, tries: bool) -> None:
    assert linq_bot.tries_an_answer(parse_probability(text)) is tries


# =========================================================================== 2. round done names waiting cities
@pytest.fixture
def db(tmp_path):
    _, factory = make_factory(tmp_path)
    return factory


def test_next_step_lists_the_city_with_no_open_question_once_the_open_ones_are_locked(db) -> None:
    with session_scope(db) as s:
        d1 = add_question(s, code="D1", station="KNYC", threshold=45)
        add_snapshot(s, d1, utc(2026, 12, 18, 13), nbm=44.6, run_utc=utc(2026, 12, 18, 11))
        player = add_player(s)
        first = play.next_step(s, player, NOW)
        assert first.prompt is not None and first.waiting_cities == ()  # a question to answer: nothing to note
        play.lock(s, player=player, question=d1, p=0.6, lock_ts=NOW)
        done = play.next_step(s, player, NOW + timedelta(minutes=1))
        assert done.round_complete and not done.paused and done.waiting_cities == ("Chicago",)


def test_next_step_lists_no_city_when_both_are_open(db) -> None:
    with session_scope(db) as s:
        player = add_player(s)
        for code, station in (("D1", "KNYC"), ("D2", "KMDW")):
            question = add_question(s, code=code, station=station, deadline=utc(2026, 12, 18, 18))
            add_snapshot(s, question, utc(2026, 12, 18, 13))
            play.lock(s, player=player, question=question, p=0.5, lock_ts=NOW)
        done = play.next_step(s, player, NOW + timedelta(minutes=1))
        assert done.round_complete and done.waiting_cities == ()


def test_a_question_past_its_deadline_but_not_yet_rolled_counts_as_waiting(db) -> None:
    with session_scope(db) as s:
        player = add_player(s)
        d1 = add_question(s, code="D1", station="KNYC", deadline=utc(2026, 12, 18, 17))
        d2 = add_question(s, code="D2", station="KMDW", deadline=utc(2026, 12, 18, 18))
        for question in (d1, d2):
            add_snapshot(s, question, utc(2026, 12, 18, 13))
        play.lock(s, player=player, question=d2, p=0.5, lock_ts=NOW)
        after_noon = utc(2026, 12, 18, 17, 2)  # New York closed at noon ET; roll_slate hasn't opened Saturday yet
        done = play.next_step(s, player, after_noon)
        assert done.round_complete and done.waiting_cities == ("New York",)


def test_paused_step_lists_no_waiting_city(db) -> None:
    with session_scope(db) as s:
        step = play.next_step(s, add_player(s), NOW)
        assert step.paused and step.waiting_cities == ()


def test_shadow_questions_never_count_as_open(db) -> None:
    with session_scope(db) as s:
        player = add_player(s)
        d1 = add_question(s, code="D1", station="KNYC")
        add_snapshot(s, d1, utc(2026, 12, 18, 13))
        add_question(s, code="D2", station="KMDW", shadow=True)  # a shadow row is not Chicago's public question
        play.lock(s, player=player, question=d1, p=0.5, lock_ts=NOW)
        assert play.next_step(s, player, NOW).waiting_cities == ("Chicago",)


def test_waiting_label_reads_for_one_or_two_cities() -> None:
    assert formatting.waiting_label(("Chicago",)) == "Chicago's question isn't open yet"
    assert formatting.waiting_label(("New York", "Chicago")) == "New York's and Chicago's questions aren't open yet"


def test_text_round_done_names_the_waiting_city(client, fake, clock) -> None:
    seed_new_york_only(client)
    say(client, "PLAY")
    clock.advance(seconds=30)
    fake.clear()
    say(client, "65")
    reveal, after = fake.texts()
    assert reveal.startswith("Locked: you 65%")
    assert after == ROUND_DONE_DEC18 + "\n" + CHICAGO_WAITING
    assert len(after.splitlines()) <= 4  # NEXT stays within its line budget
    clock.advance(seconds=30)
    fake.clear()
    say(client, "70")  # with the lead line the message is still within 6 lines
    [stands] = fake.texts()
    assert stands == "Your first answer stands: you 65%.\n" + ROUND_DONE_DEC18 + "\n" + CHICAGO_WAITING
    assert len(stands.splitlines()) <= copy.MAX_LINES


def test_text_play_after_the_waiting_city_opens_shows_its_question(client, fake, clock) -> None:
    seed_new_york_only(client)
    for text in ("PLAY", "65"):
        say(client, text)
        clock.advance(seconds=30)
    with client.app.state.session_factory() as session:
        d2 = add_question(session, code="D2", station="KMDW", threshold=34, deadline=utc(2026, 12, 18, 18))
        add_snapshot(session, d2, clock.now - timedelta(seconds=10), nbm=33.4, run_utc=utc(2026, 12, 18, 12))
        session.commit()
    fake.clear()
    say(client, "PLAY")
    [question] = fake.texts()
    assert question.startswith("Chicago high today, Fri Dec 18: 34°F or more?")


def test_text_round_done_has_no_waiting_line_when_both_cities_were_called(client, fake, clock) -> None:
    seed_round(client)
    for text in ("PLAY", "65"):
        say(client, text)
        clock.advance(seconds=30)
    fake.clear()
    say(client, "70")
    assert fake.texts()[-1] == ROUND_DONE_DEC18


def test_next_lines_without_an_eta_still_name_the_waiting_city() -> None:
    step = play.NextStep(prompt=None, paused=False, results_eta_utc=None, waiting_cities=("Chicago",))
    assert copy.next_lines(step, NOW, None) == [copy.ROUND_DONE_NO_ETA, CHICAGO_WAITING]
    assert copy.check(copy.next_message(step, NOW, None)) == []


def test_web_round_done_names_the_waiting_city(client) -> None:
    d1 = seed_new_york_only(client)
    response = client.post("/live/answer", data={"question_id": str(d1), "p": "40"})
    html = response.text
    assert response.status_code == 200 and "Round done" in html
    assert "Chicago&#39;s question isn&#39;t open yet: we open a question only once fresh forecast data is in." in html
    assert "Check back later." in html
    again = client.get("/live").text  # the same note on a reload
    assert "Chicago&#39;s question isn&#39;t open yet" in again


def test_web_round_done_has_no_waiting_note_when_every_city_was_called(client) -> None:
    ids = seed_round(client)
    client.post("/live/answer", data={"question_id": str(ids["d1"]), "p": "40"})
    html = client.post("/live/answer", data={"question_id": str(ids["d2"]), "p": "60"}).text
    assert "Round done" in html and "open yet" not in html


def test_web_paused_round_is_unchanged(client) -> None:
    html = client.get("/live").text
    assert "Live round paused" in html and "open yet" not in html


def test_waiting_note_never_shows_while_a_question_waits_for_an_answer(client) -> None:
    seed_new_york_only(client)
    html = client.get("/live").text
    assert "will it reach 45°F or more?" in html and "open yet" not in html
    with client.app.state.session_factory() as session:
        assert session.scalar(select(Question.code).where(Question.code == "D2")) is None


# ======================================================================================= v2 changelog (PROG-1/3)
def test_changelog_shows_v2_first_with_every_change_sourced_and_evidenced(tmp_path, clean_env) -> None:
    entries = load_changelog()
    versions = [e.version for e in entries]
    assert versions.index("v2") < versions.index("v1")  # newest first; v3 (T19) and later sit above v2
    v2 = entries[versions.index("v2")]
    assert v2.version == "v2" and v2.date.endswith(" ET") and v2.tag_url is None  # placeholder until the repo is set
    assert len(v2.changes) >= 2
    assert all(c.source == "own test" or c.source.startswith("peer note PN-") for c in v2.changes)
    assert all(c.evidence and "before:" in c.evidence for c in v2.changes[2:])  # the fixes carry before/after
    settings = Settings(_env_file=None, database_url="sqlite://", github_repo_url="https://github.com/example/ci")
    with TestClient(create_app(settings)) as web:
        html = web.get("/changelog").text
    assert html.index("Live round on the web and by text") < html.index("Blind Replay: three settled days")
    assert 'href="https://github.com/example/ci/tree/v2"' in html
    assert not BANNED.search(html)

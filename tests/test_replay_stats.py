"""Blind Replay usage counter (`app_kv["replay_stats"]`) and the Replay → Live handoff.

- every valid `POST /replay/answer` counts one answer; only the last item counts a completion;
- the replay stays stateless: no `players` row, no `ci_player` cookie, a reload starts fresh;
- a failing counter never breaks the replay (fail open);
- `/leaderboard` shows live outside forecasters, excluded testers and demo runs apart; `/status` and
  `GET /admin/export/evidence` carry the counter;
- the summary card's primary button goes to `/live`, with a text option only when a game number is configured.
"""

from __future__ import annotations

import html as html_lib
import re
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.db import session_scope
from app.main import create_app
from app.models import AppKV, Player
from app.services import play, players, replay_stats
from app.services.replay import load_deck
from tests.slate_fakes import add_player, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock

DECK = load_deck()
HTMX = {"HX-Request": "true"}
NOW = utc(2026, 12, 20, 15)
TOKEN = "replay-stats-" + "admin"
FAKE_NUMBER = "+1202" + "5550" + "142"  # built here; a reserved fictional number, never a real line
BANNED = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)


def make_client(tmp_path: Path, **overrides) -> TestClient:
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'stats.db').as_posix()}",
                        admin_token=TOKEN, **overrides)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    return TestClient(create_app(settings, changelog_path=changelog, replay_v2_path=None, clock=FakeClock(NOW)))


@pytest.fixture
def client(tmp_path: Path, clean_env) -> Iterator[TestClient]:
    with make_client(tmp_path) as test_client:
        yield test_client


def stats(client: TestClient) -> dict:
    with session_scope(client.app.state.session_factory) as session:
        return replay_stats.read_stats(session)


def answer(client: TestClient, item_id: str, p: str, answers: str):
    return client.post("/replay/answer", data={"item_id": item_id, "p": p, "answers": answers}, headers=HTMX)


def play_through(client: TestClient) -> str:
    answers, html = "", ""
    for item in DECK.items:
        html = answer(client, item.id, "50", answers).text
        match = re.search(r'name="answers" value="([^"]*)"', html)
        answers = html_lib.unescape(match.group(1)) if match else answers
    return html


# ====================================================================================================== counter
def test_each_valid_answer_counts_and_only_the_last_item_completes(client: TestClient) -> None:
    assert stats(client) == {"answers": 0, "completions": 0, "last_played_at": None}
    answer(client, "v1-1", "30", "")
    assert stats(client) == {"answers": 1, "completions": 0, "last_played_at": "2026-12-20T15:00:00Z"}
    answer(client, "v1-2", "60", "v1-1:30")
    assert stats(client)["answers"] == 2 and stats(client)["completions"] == 0
    html = answer(client, "v1-3", "70", "v1-1:30,v1-2:60").text
    assert "Your Blind Replay" in html
    assert stats(client) == {"answers": 3, "completions": 1, "last_played_at": "2026-12-20T15:00:00Z"}
    play_through(client)
    assert stats(client)["answers"] == 6 and stats(client)["completions"] == 2


@pytest.mark.parametrize(("item_id", "p", "answers"), [("v1-1", "", ""), ("v1-1", "150", ""), ("v1-3", "50", ""),
                                                       ("zzz", "50", ""), ("v1-2", "50", "v1-2:40")])
def test_bad_or_out_of_step_posts_count_nothing(client: TestClient, item_id: str, p: str, answers: str) -> None:
    assert answer(client, item_id, p, answers).status_code == 200
    assert stats(client) == {"answers": 0, "completions": 0, "last_played_at": None}


def test_completing_the_replay_stays_stateless(client: TestClient) -> None:
    first = client.get("/").text
    responses = [answer(client, "v1-1", "30", ""), answer(client, "v1-2", "60", "v1-1:30"),
                 answer(client, "v1-3", "70", "v1-1:30,v1-2:60")]
    with session_scope(client.app.state.session_factory) as session:
        assert session.scalar(select(func.count(Player.id))) == 0
        assert [row.key for row in session.scalars(select(AppKV))] == [replay_stats.KEY]
    for response in responses:
        assert "set-cookie" not in response.headers
    assert players.WEB_COOKIE not in client.cookies
    again = client.get("/").text
    assert again == first and "Question 1 of 3" in again and "replay-reveal" not in again


def test_a_failing_counter_never_breaks_the_replay(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("database is away")

    monkeypatch.setattr(replay_stats, "record_answer", boom)
    response = answer(client, "v1-1", "30", "")
    assert response.status_code == 200 and "Answer 1 of 3" in response.text and "Question 2 of 3" in response.text


def test_counter_fails_open_without_a_database_or_table(tmp_path: Path) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    assert replay_stats.record_answer_safely(None, NOW) is False
    engine = create_engine(f"sqlite:///{(tmp_path / 'empty.db').as_posix()}")  # no tables created
    try:
        assert replay_stats.record_answer_safely(sessionmaker(engine), NOW, completed=True) is False
    finally:
        engine.dispose()


def test_a_malformed_record_reads_as_zeros_and_recovers(client: TestClient) -> None:
    with session_scope(client.app.state.session_factory) as session:
        session.add(AppKV(key=replay_stats.KEY, value={"answers": "many", "completions": -4}))
    assert stats(client) == {"answers": 0, "completions": 0, "last_played_at": None}
    answer(client, "v1-1", "30", "")
    assert stats(client)["answers"] == 1


# ================================================================================================= public counts
def test_leaderboard_separates_live_forecasters_testers_and_demo_runs(client: TestClient) -> None:
    with session_scope(client.app.state.session_factory) as session:
        day = date(2026, 12, 21)
        question = add_question(session, code="D1", target=day, threshold=45, opens_at=utc(2026, 12, 20, 12),
                                deadline=utc(2026, 12, 21, 17))
        add_snapshot(session, question, utc(2026, 12, 20, 12), p_ref=0.4, k=29)
        people = [add_player(session, token="t-web-1"), add_player(session, token="t-web-2"),
                  add_player(session, channel="sms"), add_player(session, tester=True, token="t-tester")]
        for person in people:
            assert play.lock(session, player=person, question=question, p=0.6,
                             lock_ts=question.opens_at + timedelta(minutes=30)).ok
    play_through(client)
    answer(client, "v1-1", "30", "")  # a second run, abandoned after one answer
    html = client.get("/leaderboard").text
    assert "<strong>3</strong> live outside forecasters (1 by text · 2 on the web)" in html
    assert "<strong>1</strong> tester or reviewer excluded from the outside count" in html
    assert "<strong>1</strong> Blind Replay demos: 1 completed · 4 answers" in html
    assert "stateless practice runs" in html and "never as live outside forecasters" in html
    assert "Players so far: 3 outside (2 on the web, 1 by text), plus 1 tester excluded." in html  # unchanged line
    assert not BANNED.search(html)


def test_leaderboard_shows_zero_demo_runs_before_anyone_plays(client: TestClient) -> None:
    html = client.get("/leaderboard").text
    assert "<strong>0</strong> live outside forecasters (0 by text · 0 on the web)" in html
    assert "<strong>0</strong> Blind Replay demos: 0 completed · 0 answers" in html


def test_evidence_export_and_status_page_carry_the_counter(client: TestClient) -> None:
    play_through(client)
    document = client.get("/admin/export/evidence", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert document["replay_stats"] == {"answers": 3, "completions": 1, "last_played_at": "2026-12-20T15:00:00Z"}
    assert "replay_stats" in document["definitions"]
    assert document["totals"]["outside"]["players"] == 0 and document["totals"]["outside"]["answers"] == 0
    status = client.get("/status")
    assert status.status_code == 200
    assert "Blind Replay demos" in status.text and "1 completed · 3 answers" in status.text


# ====================================================================================================== handoff
def test_summary_card_hands_off_to_the_live_round(client: TestClient) -> None:
    html = play_through(client)
    actions = html.split('<div class="actions">', 1)[1].split("</div>", 1)[0]
    buttons = re.findall(r'<a class="([^"]+)" href="([^"]+)">', actions)
    assert buttons == [("button", "/live"), ("button button-secondary", "/")]  # primary goes to the live round
    assert "Now call today&#39;s live weather" in actions or "Now call today's live weather" in actions
    assert "sms:" not in html and "Prefer texting?" not in html  # no game number configured: no text option
    assert not BANNED.search(html)


def test_summary_card_offers_play_by_text_when_a_number_is_configured(tmp_path: Path, clean_env) -> None:
    with make_client(tmp_path, linq_phone_number=FAKE_NUMBER) as client:
        html = play_through(client)
        mid = answer(client, "v1-1", "30", "").text
    assert 'href="/live"' in html
    assert "Send <strong>PLAY</strong> to" in html and 'href="sms:' in html
    assert "Prefer texting?" not in mid  # only on the completion card

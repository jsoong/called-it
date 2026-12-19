"""T18 blind scan (CORE-4, I1, I4): with open questions that have snapshots, model picks, a crowd, locked answers
from web and text players, text round trips about those open questions in the feed, and a settled question on the
board, `/proof`, `/api/turns` and `/leaderboard` (both cohorts, page and htmx, with and without a locker's or a
viewer's cookie) show none of the hidden numbers in any format, no locked probability, and nothing phone-shaped.
The settled question's rows do show, so the scan isn't looking at empty pages."""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Player, Question
from app.services import play, settlement
from tests.slate_fakes import add_player, add_question, add_snapshot, utc
from tests.test_blind_routes import MODELS, NOW, VIEWER_TOKEN, find_leaks, hidden_patterns, seed_open_questions
from tests.test_proof_feed import add_round_trip

PAGES = ("/proof", "/api/turns", "/leaderboard", "/leaderboard?cohort=testers")
PHONE_SHAPE = re.compile(r"\+1\d{10}|(?<!\d)\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
TEXT_P = 0.5873  # a text player's locked answer on the open D1


@pytest.fixture
def blind_app(tmp_path: Path, clean_env):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'blind18.db').as_posix()}",
                        nebius_models=MODELS, linq_phone_number=None)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    app = create_app(settings, changelog_path=changelog, clock=lambda: NOW)
    with TestClient(app) as client:
        yield app, client


def seed_feed_and_board(app, ids: dict[str, int]) -> None:
    """Text round trips about the open D1/D2 (locks with typing and tapback) and one settled Dec 16 question."""
    with app.state.session_factory() as session:
        d1, d2 = session.get(Question, ids["d1"]), session.get(Question, ids["d2"])
        texter = Player(channel="sms", status="active", linq_chat_id="chat-blind", phone_hash="a" * 64)
        session.add(texter)
        session.flush()
        assert play.lock(session, player=texter, question=d1, p=TEXT_P, lock_ts=utc(2026, 12, 18, 14, 30)).ok
        add_round_trip(session, texter.id, d1.id, "m-open-1", utc(2026, 12, 18, 14, 30), "reveal",
                       reply_after_ms=1200)
        add_round_trip(session, texter.id, d2.id, "m-open-2", utc(2026, 12, 18, 14, 31), "ask_number",
                       typing_ok=None, tapback_ok=None, service="SMS")
        day = date(2026, 12, 16)
        settled = add_question(session, code="D1", target=day, threshold=50, opens_at=utc(2026, 12, 15, 17),
                               deadline=utc(2026, 12, 16, 17), status="closed")
        add_snapshot(session, settled, utc(2026, 12, 15, 17), p_ref=0.8, k=70)
        for p in (0.9, 0.7, 0.6):  # BS 0.010 / 0.090 / 0.160 vs baseline 0.040; crowd 0.733 → BS 0.071
            player = add_player(session)
            assert play.lock(session, player=player, question=settled, p=p,
                             lock_ts=settled.opens_at + timedelta(hours=1)).ok
        settlement.settle_question(session, settled, settlement.Reading(55, "iem_cli", "p", None, None),
                                   utc(2026, 12, 17, 7))
        session.commit()


def scan(client: TestClient) -> tuple[list[str], dict[str, str]]:
    hidden = hidden_patterns()
    hidden["text player's p"] = [re.compile(r"(?<![\d.])0?\.587"), re.compile(r"(?<![\d.])59\s*%")]
    leaks: list[str] = []
    seen: dict[str, str] = {}
    for path in PAGES:
        for headers in ({}, {"HX-Request": "true"}):
            for cookie in (None, VIEWER_TOKEN, "locker-3", "tester-token"):
                client.cookies.clear()
                if cookie:
                    client.cookies.set("ci_player", cookie)
                response = client.get(path, headers=headers)
                assert response.status_code == 200, (path, response.status_code)
                seen[path] = response.text
                leaks += [f"{path} {headers} {cookie}: {leak}" for leak in find_leaks(response.text, hidden)]
                if PHONE_SHAPE.search(response.text) or "chat-blind" in response.text:
                    leaks.append(f"{path}: phone- or chat-shaped text")
    return leaks, seen


def test_board_and_proof_stay_blind_with_open_questions_present(blind_app) -> None:
    app, client = blind_app
    ids = seed_open_questions(app)
    seed_feed_and_board(app, ids)
    leaks, seen = scan(client)
    assert leaks == [], "\n".join(leaks)
    # not vacuous: the open questions are in the feed, the settled one is on the board
    assert "<td>D1</td>" in seen["/proof"] and "<td>D2</td>" in seen["/proof"] and "1.2 s" in seen["/proof"]
    assert '"question": "D1"' in seen["/api/turns"].replace('":"', '": "')
    assert "<td>+0.030</td>" in seen["/leaderboard"] and "Raw 82 sims" in seen["/leaderboard"]
    assert "Crowd" in seen["/leaderboard"]  # the settled question's crowd (n = 3); open questions add nothing


def test_scan_would_catch_an_open_number_on_these_pages(blind_app) -> None:
    app, client = blind_app
    ids = seed_open_questions(app)
    seed_feed_and_board(app, ids)
    with app.state.session_factory() as session:  # put the open D1 baseline into the footer every page renders
        from app.services import slate

        p_ref = slate.latest_snapshot(session, ids["d1"]).p_ref
    app.state.templates.env.globals["github_repo_url"] = f"https://example.org/baseline-{round(p_ref * 100)}%"
    leaks, _ = scan(client)
    assert any("p_ref 0.4268" in leak for leak in leaks)
    assert any(leak.startswith("/leaderboard") for leak in leaks) and any(leak.startswith("/proof") for leak in leaks)

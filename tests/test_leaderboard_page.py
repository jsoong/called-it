"""T18 `/leaderboard` (WEB-6, SCORE-2, USR-2, I15, MOD-6 fallback): players and the Baseline / Raw sims / AI / Crowd
rows ranked together by mean edge (ties → more settled), Provisional badges, cohort counters that match the database
(checked here with independent SQL), the testers view, and the "no settled pick yet" line for models without a
scored pick (T08: release date and cost per call beside a scored model; these fake ids aren't in the catalog).
Questions are settled directly from readings (no network)."""

from __future__ import annotations

import html as html_lib
import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.main import create_app
from app.models import Forecast, Player, Question, Score
from app.services import leaderboard, play, settlement, shadow, slate
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock

NOW = utc(2026, 12, 18, 15)
MODELS = "llama|Llama,qwen|Qwen"


@pytest.fixture
def client(tmp_path: Path, clean_env):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'board.db').as_posix()}",
                        nebius_models=MODELS)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    with TestClient(create_app(settings, changelog_path=changelog, clock=FakeClock(NOW))) as test_client:
        yield test_client


def settled_question(session, day: date, *, code: str = "D1", station: str = "KNYC", p_ref: float = 0.5,
                     k: int | None = 41) -> Question:
    opens = utc(day.year, day.month, day.day) - timedelta(hours=7)
    question = add_question(session, code=code, station=station, target=day, threshold=50, opens_at=opens,
                            deadline=utc(day.year, day.month, day.day, 17), status="closed")
    add_snapshot(session, question, opens, p_ref=p_ref, k=k)
    return question


def lock(session, player: Player, question: Question, p: float) -> None:
    assert play.lock(session, player=player, question=question, p=p,
                     lock_ts=question.opens_at + timedelta(minutes=60)).ok


def settle(session, question: Question, observed: int = 60) -> None:
    day = question.target_date
    settlement.settle_question(session, question, settlement.Reading(observed, "iem_cli", "p", None, None),
                               utc(day.year, day.month, day.day) + timedelta(hours=30))


def seed_board(client: TestClient) -> dict[str, int]:
    """Two settled questions (y = 1), four outside players (one by text), a tester, an S0 shadow forecast, a Llama
    pick, and an open question someone has only locked."""
    with client.app.state.session_factory() as session:
        q1 = settled_question(session, date(2026, 12, 1))
        q2 = settled_question(session, date(2026, 12, 2), code="D2", station="KMDW")
        alice, bob, carol = add_player(session, token="t-alice"), add_player(session, token="t-bob"), \
            add_player(session, token="t-carol")
        alice.nickname = "Alice"
        dave = add_player(session, channel="sms")
        tess = add_player(session, tester=True, token="t-tess")
        for question in (q1, q2):
            lock(session, alice, question, 0.9)  # BS 0.01, edge +0.24
            lock(session, bob, question, 0.5)  # edge 0
            lock(session, tess, question, 0.99)
        lock(session, carol, q1, 0.3)  # BS 0.49, edge −0.24
        lock(session, dave, q1, 0.8)  # BS 0.04, edge +0.21
        add_model_snapshot(session, q1, "llama", 0.7, q1.opens_at + timedelta(minutes=5))  # BS 0.09, edge +0.16
        settle(session, q1)
        settle(session, q2)
        s0, _ = slate.seed_shadow(session, "KNYC", date(2026, 12, 17), utc(2026, 12, 17, 15))
        auto = shadow.ensure_autopilot_tester(session, utc(2026, 12, 17, 15))
        assert shadow.add_shadow_forecast(session, s0, auto, 0.6, utc(2026, 12, 17, 15)).status == shadow.ADDED
        settle(session, s0, observed=45)
        open_q = add_question(session, code="D1", target=date(2026, 12, 18), threshold=45,
                              opens_at=utc(2026, 12, 17, 17), deadline=utc(2026, 12, 18, 17))
        add_snapshot(session, open_q, utc(2026, 12, 17, 17), p_ref=0.4268, k=29)
        erin = add_player(session, token="t-erin")
        assert play.lock(session, player=erin, question=open_q, p=0.66, lock_ts=utc(2026, 12, 18, 14)).ok
        session.commit()
        return {"alice": alice.id, "bob": bob.id, "carol": carol.id, "dave": dave.id, "tess": tess.id}


def board_labels(html: str) -> list[str]:
    body = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    cells = re.findall(r'<th scope="row">(.*?)</th>', body, re.S)
    return [html_lib.unescape(re.sub(r"<span.*?</span>", "", cell, flags=re.S)).strip() for cell in cells]


def board_rows_html(html: str) -> list[str]:
    body = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    return re.findall(r"<tr.*?</tr>", body, re.S)


# ============================================================================================ ranking + rows
def test_players_and_forecasters_are_ranked_together_by_mean_edge(client: TestClient) -> None:
    ids = seed_board(client)
    html = client.get("/leaderboard").text
    assert board_labels(html) == ["Alice", f"Player {ids['dave']}", "Llama", "Crowd", "Baseline (NBM-centered)",
                                  f"Player {ids['bob']}", "Raw 82 sims", f"Player {ids['carol']}"]
    rows = board_rows_html(html)
    assert "<td>1</td>" in rows[0] and "<td>+0.240</td>" in rows[0] and "<td>0.010</td>" in rows[0]
    assert "<td>2</td>" in rows[1] and "<td>+0.210</td>" in rows[1]
    assert "<td>+0.160</td>" in rows[2] and "<td>0.090</td>" in rows[2]
    assert "<td>+0.109</td>" in rows[3] and "<td>0.141</td>" in rows[3]  # crowd 62.5% on Dec 1 only (n = 4)
    for tied in rows[4:7]:  # baseline, Bob and the raw sims all have edge 0 over 2 questions: one shared rank
        assert "<td>5</td>" in tied and "<td>0.000</td>" in tied and "<td>0.250</td>" in tied and "<td>2</td>" in tied
    assert "<td>8</td>" in rows[7] and "<td>\u22120.240</td>" in rows[7]


def test_badges_mark_forecasters_provisional_and_models_coming(client: TestClient) -> None:
    seed_board(client)
    html = client.get("/leaderboard").text
    rows = board_rows_html(html)
    assert all("Provisional" in row for row in rows)  # nobody has 10 settled calls yet
    assert 'badge-ref">the zero line<' in rows[4] and 'badge-ref">unadjusted ensemble<' in rows[6]
    assert 'badge-ref">players&#39; average<' in rows[3]
    assert 'badge-ref">open-weight AI<' in rows[2] and "release date unknown" in rows[2]  # not in the T08 catalog
    assert "badge-ref" not in rows[0] and "badge-ref" not in rows[1]  # people carry no forecaster badge
    assert "Qwen: no settled pick yet" in html  # configured, but no scored pick (no invented numbers)


def test_provisional_badge_only_under_ten_settled(client: TestClient) -> None:
    with client.app.state.session_factory() as session:
        veteran, rookie = add_player(session), add_player(session)
        veteran.nickname, rookie.nickname = "Veteran", "Rookie"
        for i in range(10):
            question = settled_question(session, date(2026, 12, 1) + timedelta(days=i))
            lock(session, veteran, question, 0.6)
            if i == 0:
                lock(session, rookie, question, 0.6)
            settle(session, question)
        session.commit()
    rows = {board_labels(row_html.join(["<tbody>", "</tbody>"]))[0]: row_html
            for row_html in board_rows_html(client.get("/leaderboard").text)}
    assert "Provisional" not in rows["Veteran"] and "Provisional" in rows["Rookie"]
    assert "Provisional" not in rows["Baseline (NBM-centered)"]  # 10 settled questions


def test_testers_view_ranks_testers_and_never_mixes_cohorts(client: TestClient) -> None:
    ids = seed_board(client)
    outside = client.get("/leaderboard").text
    testers = client.get("/leaderboard?cohort=testers").text
    assert f"Player {ids['tess']}" not in board_labels(outside)
    labels = board_labels(testers)
    assert labels[0] == f"Player {ids['tess']}" and "Alice" not in labels and f"Player {ids['dave']}" not in labels
    assert "<strong>testers</strong>" in testers and 'href="/leaderboard?cohort=testers"' in outside
    assert board_labels(client.get("/leaderboard?cohort=everyone").text) == board_labels(outside)  # unknown → outside


def test_board_rows_service_uses_one_aggregation_for_people_and_forecasters(client: TestClient) -> None:
    ids = seed_board(client)
    with client.app.state.session_factory() as session:
        rows = leaderboard.board_rows(session, client.app.state.settings.nebius_model_list)
        assert [(r.kind, r.key) for r in rows][:4] == [("player", f"player:{ids['alice']}"),
                                                       ("player", f"player:{ids['dave']}"), ("model", "model:llama"),
                                                       ("crowd", "crowd")]
        players = {f"player:{r.player_id}": r for r in leaderboard.player_rows(session)}
        for row in rows:  # same numbers as the T09 rows the SMS SCORE text uses
            if row.kind == "player":
                twin = players[row.key]
                assert (row.n, row.mean_edge, row.mean_brier, row.provisional) == (
                    twin.n, twin.mean_edge, twin.mean_brier, twin.provisional)
        with pytest.raises(ValueError):
            leaderboard.board_rows(session, (), "everyone")


# ================================================================================================== counters
def test_counters_match_the_database(client: TestClient) -> None:
    seed_board(client)
    with client.app.state.session_factory() as session:
        settled_live = (select(Player.id, Player.is_tester).join(Forecast, Forecast.player_id == Player.id)
                        .join(Score, Score.forecast_id == Forecast.id)
                        .join(Question, Question.id == Forecast.question_id)
                        .where(Question.status == "settled", Question.is_shadow.is_(False),
                               Forecast.origin == "player"))
        scored = session.execute(settled_live).all()
        outside_players = len({pid for pid, tester in scored if not tester})
        outside_calls = sum(1 for _, tester in scored if not tester)
        tester_players = len({pid for pid, tester in scored if tester})
        tester_calls = sum(1 for _, tester in scored if tester)
        settled_questions = session.scalar(select(func.count(Question.id)).where(
            Question.status == "settled", Question.is_shadow.is_(False)))
        locked = session.execute(select(Player.id, Player.channel, Player.is_tester).distinct()
                                 .join(Forecast, Forecast.player_id == Player.id)
                                 .join(Question, Question.id == Forecast.question_id)
                                 .where(Question.is_shadow.is_(False), Forecast.origin == "player")).all()
    assert (outside_players, outside_calls, tester_players, tester_calls, settled_questions) == (4, 6, 1, 2, 2)
    web = sum(1 for _, ch, t in locked if not t and ch == "web")
    text = sum(1 for _, ch, t in locked if not t and ch == "sms")
    testers = sum(1 for *_, t in locked if t)
    assert (web, text, testers) == (4, 1, 1)  # Erin counts as a player (open question only); S0's tester doesn't
    html = client.get("/leaderboard").text
    assert f"<strong>{outside_players}</strong> outside players with a settled call ({outside_calls} settled calls)" \
        in html
    assert f"<strong>{tester_players}</strong> tester excluded ({tester_calls} settled calls)" in html
    assert f"<strong>{settled_questions}</strong> settled live questions" in html
    assert (f"Players so far: {web + text} outside ({web} on the web, {text} by text), plus {testers} tester "
            "excluded.") in html


# ================================================================================================ empty states
def test_empty_board_explains_when_rows_appear(client: TestClient) -> None:
    html = client.get("/leaderboard").text
    assert "Nothing has settled yet" in html and 'href="/live"' in html
    assert "<strong>0</strong> outside players with a settled call (0 settled calls)" in html
    assert "Llama, Qwen: no settled pick yet" in html
    assert "<tbody>" not in html


def test_settled_questions_without_outside_players_say_so(client: TestClient) -> None:
    with client.app.state.session_factory() as session:
        question = settled_question(session, date(2026, 12, 1))
        lock(session, add_player(session, tester=True), question, 0.7)
        settle(session, question)
        session.commit()
    html = client.get("/leaderboard").text
    assert board_labels(html) == ["Baseline (NBM-centered)", "Raw 82 sims"]
    assert "No outside player has a settled call yet" in html

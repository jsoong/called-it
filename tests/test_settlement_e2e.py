"""T09 end to end on recorded data: `refresh_forecasts` opens D1/D2 from the T01 Open-Meteo fixtures (Dec 17), players
lock through `services/play.py` (outside players, a tester, an SMS player), `settle_daily` settles from the final CLI
(the recorded IEM payloads plus a Dec 17 row shaped exactly like the real finals — Dec 17's real CLI didn't exist when
the fixtures were recorded), scores land in `scores`, the SMS player's text is held overnight and released at 07:30
ET, and the leaderboard ranks everyone."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.core.scoring import brier
from app.db import session_scope
from app.models import Forecast, ForecastSnapshot, Question, Score, Settlement
from app.services import leaderboard, play, slate
from tests.settle_fakes import FakeClimate, RecordingNotifier, job_ctx, run, set_cli_row
from tests.slate_fakes import add_player, utc
from tests.weather_fakes import FakeClock, FakeOpenMeteo, make_factory

DEC17 = date(2026, 12, 17)


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


def test_open_lock_settle_score_leaderboard(db) -> None:
    clock, notifier = FakeClock(), RecordingNotifier()  # 14:38Z Dec 17 = 09:38 ET
    with FakeOpenMeteo().mock():
        assert run("refresh_forecasts", job_ctx(db, clock, notifier)) == "ok"
    picks = {"outside_a": 0.9, "outside_b": 0.5, "outside_c": 0.1, "tester": 0.7, "sms": 0.8}
    with session_scope(db) as session:
        opened = {q.code: q for q in slate.open_questions(session, clock.now)}
        assert {code: q.target_date for code, q in opened.items()} == {"D1": DEC17, "D2": DEC17}
        players = {name: add_player(session, tester=(name == "tester"), channel="sms" if name == "sms" else "web")
                   for name in picks}
        players["sms"].linq_chat_id = "chat-e2e"
        for minute, (name, p) in enumerate(picks.items(), start=1):
            for question in opened.values():
                result = play.lock(session, player=players[name], question=question, p=p,
                                   lock_ts=clock.now + timedelta(minutes=minute))
                assert result.ok
        ids = {code: q.id for code, q in opened.items()}
        thresholds = {code: q.threshold_f for code, q in opened.items()}
        pids = {name: player.id for name, player in players.items()}
        p_refs = {code: slate.latest_snapshot(session, qid).p_ref for code, qid in ids.items()}

    # The slate rolls past noon; the final CLIs arrive overnight: KNYC reaches T (YES), KMDW stays below (NO).
    fake = FakeClimate()
    set_cli_row(fake.cli["KNYC"], DEC17, high=thresholds["D1"], product="202612180611-KOKX-CDUS41-CLINYC")
    set_cli_row(fake.cli["KMDW"], DEC17, high=thresholds["D2"] - 1, product="202612180640-KLOT-CDUS43-CLIMDW")
    clock.now = utc(2026, 12, 18, 7, 0)  # 02:00 ET / 01:00 CT
    with fake.mock():
        assert run("roll_slate", job_ctx(db, clock, notifier)) in ("ok", "failed")  # tomorrow's slate may pause
        assert run("settle_daily", job_ctx(db, clock, notifier)) == "ok"

    with session_scope(db) as session:
        for code, outcome in (("D1", 1), ("D2", 0)):
            question = session.get(Question, ids[code])
            row = session.scalars(select(Settlement).where(Settlement.question_id == question.id)).one()
            assert question.status == "settled" and row.outcome == outcome and row.source == "iem_cli"
            for name, p in picks.items():
                forecast = play.forecast_for(session, pids[name], question.id)
                score = session.scalars(select(Score).where(Score.forecast_id == forecast.id)).one()
                snapshot = session.get(ForecastSnapshot, forecast.snapshot_id)
                assert snapshot.p_ref == p_refs[code]  # scored against the lock-time snapshot
                assert score.brier == pytest.approx(brier(p, outcome))
                assert score.edge == pytest.approx(brier(p_refs[code], outcome) - brier(p, outcome))
                assert score.brier_raw == pytest.approx(brier(snapshot.p_raw, outcome))
        board = leaderboard.leaderboard(session)
        outside = [pids[n] for n in ("outside_a", "outside_b", "outside_c", "sms")]
        assert sorted(r.player_id for r in board.players) == sorted(outside)
        assert all(r.n == 2 and r.provisional for r in board.players)
        edges = [r.mean_edge for r in board.players]
        assert all(x >= y - 1e-9 for x, y in zip(edges, edges[1:])) and board.players[0].rank == 1
        # 0.9 and 0.1 across one YES and one NO have identical Brier scores: a real tie (same rank), even though
        # the two float means differ in the 17th digit.
        ranks = {r.player_id: r.rank for r in board.players}
        assert ranks[pids["outside_a"]] == ranks[pids["outside_c"]]
        assert {r.key for r in board.references} >= {"baseline", "raw", "crowd"}
        assert (board.counts.outside_players, board.counts.tester_players, board.counts.settled_questions) == (4, 1, 2)
        assert [r.player_id for r in leaderboard.player_rows(session, "testers")] == [pids["tester"]]
        sms_forecasts = session.scalars(select(Forecast.id).where(Forecast.player_id == pids["sms"])).all()
        assert len(sms_forecasts) == 2

    # Settled at 02:00 ET: the SMS player's two texts wait for 07:30 ET, then go out once each.
    assert notifier.sent == []
    clock.now = utc(2026, 12, 18, 12, 30)
    assert run("flush_held_messages", job_ctx(db, clock, notifier)) == "ok"
    assert sorted(notifier.keys) == sorted(f"settle-{ids[c]}-{pids['sms']}" for c in ("D1", "D2"))
    first = [n.scorecard for n in notifier.sent if n.scorecard.first_settlement]
    assert len(first) == 1 and all(n.scorecard.rank is not None for n in notifier.sent)

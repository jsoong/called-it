"""`scripts/replay_all.py` (NFR-7, T22): every score of a settled question is rebuilt exactly from stored rows (the
reading from its raw IEM CLI payload, the lock-time bindings, the Brier math), and each kind of tampering is caught.
The script never writes."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.data import iem
from app.data.raw_store import store_raw_payload
from app.db import init_db, make_engine, make_session_factory
from app.models import Forecast, ForecastSnapshot, Player, Question, Score, Settlement
from app.services import play
from app.services import settlement as settle
from tests.settle_fakes import DEC16_KNYC_FINAL, cli_payload
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("replay_all", REPO / "scripts" / "replay_all.py")
assert _spec and _spec.loader
replay_all = importlib.util.module_from_spec(_spec)
sys.modules["replay_all"] = replay_all
_spec.loader.exec_module(replay_all)

DEC16 = date(2026, 12, 16)
SETTLED_AT = utc(2026, 12, 17, 12)


@pytest.fixture
def db(tmp_path: Path):
    url = f"sqlite:///{(tmp_path / 'replay.db').as_posix()}"
    engine = make_engine(url)
    init_db(engine)
    factory = make_session_factory(engine)
    yield url, factory
    engine.dispose()


def seed_settled(factory) -> dict[str, int]:
    """D1 KNYC for Dec 16 (T = 55), two snapshots, two model picks, three locks, settled from the real final CLI
    (57 °F) through the app's own settlement path; plus a void question with one unscored forecast."""
    with factory() as session:
        q = add_question(session, code="D1", station="KNYC", target=DEC16, threshold=55,
                         opens_at=utc(2026, 12, 15, 17), deadline=utc(2026, 12, 16, 17))
        add_snapshot(session, q, utc(2026, 12, 15, 17), nbm=54.0, p_ref=0.41, k=30)
        v2 = add_snapshot(session, q, utc(2026, 12, 16, 13), nbm=55.6, p_ref=0.58, k=47)
        add_model_snapshot(session, q, "meta-llama/llama-x", 0.62, utc(2026, 12, 16, 12))
        add_model_snapshot(session, q, "qwen/qwen-y", None, utc(2026, 12, 16, 12))
        for i, (p, minute) in enumerate(((0.7, 5), (0.2, 30), (0.55, 50))):  # after v2 (13:00Z) and the picks
            player = add_player(session, token=f"replay-{i}")
            assert play.lock(session, player=player, question=q, p=p, lock_ts=utc(2026, 12, 16, 13, minute)).ok
        raw = store_raw_payload(session, source="iem_cli", url=iem.cli_json_url("KNYC", 2026),
                                body=cli_payload("KNYC"), fetched_at=SETTLED_AT, http_status=200)
        reading, why = settle.cli_reading(iem.parse_cli_payload(cli_payload("KNYC")), "KNYC", DEC16, raw.id)
        assert reading is not None and reading.product_id == DEC16_KNYC_FINAL, why
        assert settle.settle_question(session, q, reading, SETTLED_AT).scores == 3
        void_q = add_question(session, code="H1", station="KNYC", target=DEC16, threshold=40,
                              opens_at=utc(2026, 12, 16, 10), deadline=utc(2026, 12, 16, 18))
        add_snapshot(session, void_q, utc(2026, 12, 16, 11), nbm=39.0, p_ref=0.35, k=20)
        assert play.lock(session, player=add_player(session, token="replay-v"), question=void_q, p=0.4,
                         lock_ts=utc(2026, 12, 16, 12)).ok
        settle.void_question(session, void_q, utc(2026, 12, 16, 21), "no routine METAR")
        session.commit()
        return {"q": q.id, "v2": v2.id, "void": void_q.id}


def run(factory) -> replay_all.Summary:
    with factory() as session:
        return replay_all.replay(session)


def test_every_score_is_rebuilt_exactly_from_stored_data(db) -> None:
    url, factory = db
    seed_settled(factory)
    summary = run(factory)
    assert summary.problems == []
    assert (summary.settled, summary.void, summary.readings_rebuilt, summary.forecasts, summary.scores_rebuilt) == \
        (1, 1, 1, 3, 3)


def test_the_script_writes_nothing_and_reports_json(db, capsys: pytest.CaptureFixture[str]) -> None:
    url, factory = db
    seed_settled(factory)
    with factory() as session:
        before = [session.scalar(select(func.count()).select_from(t)) for t in (Score, Settlement, Forecast)]
    assert replay_all.main(["--database-url", url, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True and doc["scores_rebuilt"] == 3
    with factory() as session:
        assert [session.scalar(select(func.count()).select_from(t)) for t in (Score, Settlement, Forecast)] == before


def tamper(factory, fn) -> list[str]:
    with factory() as session:
        fn(session)
        session.commit()
    return run(factory).problems


def test_a_changed_score_is_caught(db) -> None:
    _, factory = db
    seed_settled(factory)
    problems = tamper(factory, lambda s: setattr(s.scalars(select(Score).limit(1)).one(), "edge", 0.5))
    assert len(problems) == 1 and "stored score" in problems[0]


def test_a_changed_model_brier_is_caught(db) -> None:
    _, factory = db
    seed_settled(factory)

    def change(session) -> None:
        score = session.scalars(select(Score).limit(1)).one()
        score.brier_models = {**score.brier_models, "meta-llama/llama-x": 0.0}

    assert any("stored score" in p for p in tamper(factory, change))


def test_a_reading_that_differs_from_its_raw_payload_is_caught(db) -> None:
    _, factory = db
    ids = seed_settled(factory)

    def change(session) -> None:
        row = session.scalars(select(Settlement).where(Settlement.question_id == ids["q"])).one()
        row.observed_f = 54.0  # and the outcome no longer follows from it

    problems = tamper(factory, change)
    assert any("differs from the raw payload" in p for p in problems)
    assert any("stored outcome 1, rule gives 0" in p for p in problems)


def test_a_missing_raw_payload_is_not_traceable(db) -> None:
    _, factory = db
    ids = seed_settled(factory)
    problems = tamper(factory, lambda s: setattr(
        s.scalars(select(Settlement).where(Settlement.question_id == ids["q"])).one(), "raw_payload_id", None))
    assert problems == [f"question {ids['q']} (D1 KNYC 2026-12-16): reading not rebuilt from raw data "
                        "(no raw payload id)"]


def test_a_stale_snapshot_binding_is_caught(db) -> None:
    _, factory = db
    ids = seed_settled(factory)

    def change(session) -> None:
        forecast = session.scalars(select(Forecast).where(Forecast.question_id == ids["q"]).limit(1)).one()
        first = session.scalars(select(ForecastSnapshot).where(ForecastSnapshot.question_id == ids["q"])
                                .order_by(ForecastSnapshot.version)).first()
        forecast.snapshot_id = first.id  # the prompt-time snapshot instead of the one at lock_ts

    problems = tamper(factory, change)
    assert any(f"latest at lock_ts is {ids['v2']}" in p for p in problems)


def test_a_model_pick_after_the_lock_is_caught(db) -> None:
    _, factory = db
    ids = seed_settled(factory)

    def change(session) -> None:
        q = session.get(Question, ids["q"])
        late = add_model_snapshot(session, q, "meta-llama/llama-x", 0.99, utc(2026, 12, 16, 16))
        forecast = session.scalars(select(Forecast).where(Forecast.question_id == ids["q"]).limit(1)).one()
        forecast.model_snapshot_ids = [*forecast.model_snapshot_ids[1:], late.id]

    assert any("model snapshots" in p for p in tamper(factory, change))


def test_scores_on_a_void_question_or_a_missing_score_are_caught(db) -> None:
    _, factory = db
    ids = seed_settled(factory)

    def score_void(session) -> None:
        forecast = session.scalars(select(Forecast).where(Forecast.question_id == ids["void"])).one()
        session.add(Score(forecast_id=forecast.id, brier=0.16, brier_ref=0.1225, brier_raw=None, edge=-0.0375,
                          brier_models={}, created_at=SETTLED_AT + timedelta(hours=1)))

    assert any("void but forecasts" in p for p in tamper(factory, score_void))
    problems = tamper(factory, lambda s: s.delete(s.scalars(select(Score).join(Forecast)
                                                            .where(Forecast.question_id == ids["q"])).first()))
    assert any("score row missing" in p for p in problems)


def test_an_unreadable_database_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert replay_all.main(["--database-url", f"sqlite:///{(tmp_path / 'none.db').as_posix()}"]) == 2
    assert "can't read" in capsys.readouterr().err


def test_players_are_never_named_in_problems(db) -> None:
    _, factory = db
    seed_settled(factory)
    problems = tamper(factory, lambda s: [setattr(sc, "brier", 0.9) for sc in s.scalars(select(Score))])
    with factory() as session:
        tokens = [p.web_token for p in session.scalars(select(Player))]
    assert problems and not any(token in p for p in problems for token in tokens if token)

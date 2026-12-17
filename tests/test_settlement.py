"""T09 settlement (SPEC §5.7; CORE-6, DATA-3, DATA-6, I7) and per-forecast scoring (SPEC §5.8; SCORE-1).

Real Dec 16 CLI rows from the T03/T01 fixtures: KNYC final `202612170618` (57 °F) vs the afternoon preliminary
`202612162156`; KMDW final `202612170639` (32 °F). Frozen clocks; IEM and ACIS are served offline (`respx`).
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.core.scoring import daily_high_outcome
from app.data import iem
from app.db import session_scope
from app.jobs import tasks
from app.models import Forecast, JobRun, Question, Score, Settlement
from app.services import leaderboard, play, settlement
from tests.settle_fakes import (
    DEC16_KMDW_FINAL,
    DEC16_KNYC_FINAL,
    DEC16_KNYC_PRELIM,
    FakeClimate,
    acis_payload,
    cli_payload,
    drop_cli_row,
    job_ctx,
    run,
    set_cli_row,
)
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock, load_fixture, make_factory

DEC16 = date(2026, 12, 16)
OPENED = utc(2026, 12, 15, 17)
DEADLINE_NY = utc(2026, 12, 16, 17)  # noon ET
DEADLINE_CHI = utc(2026, 12, 16, 18)  # noon CT
NY_POLL_START = utc(2026, 12, 17, 6)  # 01:00 EST Dec 17
CHI_POLL_START = utc(2026, 12, 17, 7)  # 01:00 CST Dec 17
NY_FALLBACK = utc(2026, 12, 17, 12, 15)  # 01:15 EST + 6 h
MODELS = (("llama", "Llama"), ("qwen", "Qwen"))


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


def make_d1(session, threshold: int = 57, p_ref: float = 0.40, k: int | None = 30):
    question = add_question(session, code="D1", station="KNYC", target=DEC16, threshold=threshold, opens_at=OPENED,
                            deadline=DEADLINE_NY, status="closed")
    add_snapshot(session, question, OPENED, nbm=56.0, p_ref=p_ref, k=k)
    return question


def make_d2(session, threshold: int = 33):
    question = add_question(session, code="D2", station="KMDW", target=DEC16, threshold=threshold, opens_at=OPENED,
                            deadline=DEADLINE_CHI, status="closed")
    add_snapshot(session, question, OPENED, nbm=33.0, p_ref=0.55, k=50)
    return question


def lock(session, player, question, p, at):
    result = play.lock(session, player=player, question=question, p=p, lock_ts=at)
    assert result.ok, result
    return session.get(Forecast, result.forecast_id)


def rows(payload):
    return iem.parse_cli_payload(payload)


# ===================================================================================================== readings
def test_preliminary_cli_is_ignored() -> None:
    payload = set_cli_row(cli_payload("KNYC"), DEC16, product=DEC16_KNYC_PRELIM)
    reading, why = settlement.cli_reading(rows(payload), "KNYC", DEC16, raw_payload_id=1)
    assert reading is None and "preliminary" in why and DEC16_KNYC_PRELIM in why


def test_final_cli_settles_with_its_product_and_timestamp() -> None:
    reading, why = settlement.cli_reading(rows(cli_payload("KNYC")), "KNYC", DEC16, raw_payload_id=7)
    assert why == "final CLI"
    assert (reading.observed_f, reading.source, reading.product_id, reading.raw_payload_id) == \
        (57, "iem_cli", DEC16_KNYC_FINAL, 7)
    assert reading.product_ts_utc == utc(2026, 12, 17, 6, 18)


def test_final_cli_exactly_at_local_midnight_counts_and_one_minute_before_does_not() -> None:
    at_midnight = set_cli_row(cli_payload("KNYC"), DEC16, product="202612170500-KOKX-CDUS41-CLINYC")
    before = set_cli_row(cli_payload("KNYC"), DEC16, product="202612170459-KOKX-CDUS41-CLINYC")
    assert settlement.cli_reading(rows(at_midnight), "KNYC", DEC16, None)[0] is not None
    assert settlement.cli_reading(rows(before), "KNYC", DEC16, None)[0] is None
    chicago = set_cli_row(cli_payload("KMDW"), DEC16, product="202612170559-KLOT-CDUS43-CLIMDW")
    assert settlement.cli_reading(rows(chicago), "KMDW", DEC16, None)[0] is None  # Chicago midnight is 06:00Z


@pytest.mark.parametrize("high", ["M", None, "57"])
def test_missing_high_waits(high) -> None:
    payload = set_cli_row(cli_payload("KNYC"), DEC16, high=high)
    reading, why = settlement.cli_reading(rows(payload), "KNYC", DEC16, None)
    assert reading is None and "no high" in why


def test_missing_row_waits() -> None:
    payload = drop_cli_row(cli_payload("KNYC"), DEC16)
    reading, why = settlement.cli_reading(rows(payload), "KNYC", DEC16, None)
    assert reading is None and "no CLI row" in why


def test_rows_of_other_stations_or_days_never_settle() -> None:
    assert settlement.cli_reading(rows(cli_payload("KMDW")), "KNYC", DEC16, None)[0] is None
    assert settlement.cli_reading(rows(cli_payload("KNYC")), "KNYC", date(2026, 12, 17), None)[0] is None


@pytest.mark.parametrize(("high", "threshold", "y"), [
    (57, 57, 1), (58, 57, 1), (56, 57, 0), (-3, -3, 1), (-4, -3, 0), (0, 1, 0), (100, 99, 1)])
def test_outcome_is_high_at_least_threshold(high, threshold, y) -> None:
    assert daily_high_outcome(high, threshold) == y


@pytest.mark.parametrize("bad", [56.5, True, None, "57"])
def test_outcome_refuses_non_integer_readings(bad) -> None:
    with pytest.raises(ValueError):
        daily_high_outcome(bad, 57)


def test_acis_reading_is_labeled_and_missing_waits() -> None:
    from app.data import acis
    maxt = acis.parse_maxt(acis_payload("KNYC"), "KNYC")
    reading, why = settlement.acis_reading(maxt, DEC16, raw_payload_id=3)
    assert (reading.observed_f, reading.source, reading.product_id, reading.product_ts_utc) == (57, "acis", None, None)
    assert settlement.acis_reading(maxt, date(2026, 12, 17), None)[0] is None  # "M"


# =================================================================================================== time rules
def test_poll_start_and_fallback_times(db) -> None:
    with session_scope(db) as session:
        d1, d2 = make_d1(session), make_d2(session)
        assert settlement.poll_start_utc(d1) == NY_POLL_START
        assert settlement.poll_start_utc(d2) == CHI_POLL_START
        assert settlement.fallback_after_utc(d1) == NY_FALLBACK
        assert settlement.fallback_after_utc(d2) == utc(2026, 12, 17, 13, 15)
        assert settlement.due_daily_questions(session, NY_POLL_START - timedelta(seconds=1)) == []
        assert [q.code for q in settlement.due_daily_questions(session, NY_POLL_START)] == ["D1"]
        assert [q.code for q in settlement.due_daily_questions(session, CHI_POLL_START)] == ["D1", "D2"]


def test_no_fetch_before_the_poll_window(db) -> None:
    with session_scope(db) as session:
        make_d1(session)
    fake, clock = FakeClimate(), FakeClock(utc(2026, 12, 17, 5, 59))
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "ok"
    assert fake.calls == []


# ===================================================================================================== settling
def test_settle_daily_settles_scores_and_marks_settled(db) -> None:
    with session_scope(db) as session:
        d1 = make_d1(session, threshold=57, p_ref=0.40, k=30)
        alice, bob = add_player(session), add_player(session)
        add_model_snapshot(session, d1, "llama", 0.52, OPENED + timedelta(minutes=5))
        add_model_snapshot(session, d1, "qwen", None, OPENED + timedelta(minutes=6))  # "no forecast"
        fa = lock(session, alice, d1, 0.70, OPENED + timedelta(hours=1))
        fb = lock(session, bob, d1, 0.20, OPENED + timedelta(hours=2))
        ids = (d1.id, fa.id, fb.id)
    fake, clock = FakeClimate(), FakeClock(utc(2026, 12, 17, 6, 30))
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "ok"
    with session_scope(db) as session:
        question = session.get(Question, ids[0])
        row = session.scalars(select(Settlement)).one()
        assert question.status == "settled"
        assert (row.observed_f, row.outcome, row.source, row.product_id) == (57.0, 1, "iem_cli", DEC16_KNYC_FINAL)
        assert row.product_ts_utc == utc(2026, 12, 17, 6, 18) and row.settled_at == clock.now
        assert row.raw_payload_id is not None
        a = session.scalars(select(Score).where(Score.forecast_id == ids[1])).one()
        b = session.scalars(select(Score).where(Score.forecast_id == ids[2])).one()
    # Hand-computed (y = 1): you (0.70−1)² = 0.09; baseline (0.40−1)² = 0.36; raw 30/82; Llama (0.52−1)² = 0.2304
    assert a.brier == pytest.approx(0.09) and a.brier_ref == pytest.approx(0.36) and a.edge == pytest.approx(0.27)
    assert a.brier_raw == pytest.approx((30 / 82 - 1) ** 2)
    assert a.brier_models == {"llama": pytest.approx(0.2304), "qwen": None}
    assert b.brier == pytest.approx(0.64) and b.edge == pytest.approx(0.36 - 0.64)


def test_scores_use_the_snapshot_bound_at_lock_not_the_latest(db) -> None:
    with session_scope(db) as session:
        d1 = make_d1(session, p_ref=0.40)
        player = add_player(session)
        forecast = lock(session, player, d1, 0.5, OPENED + timedelta(hours=1))
        add_snapshot(session, d1, OPENED + timedelta(hours=3), nbm=60.0, p_ref=0.90, k=80)  # after the lock
        fid = forecast.id
    fake, clock = FakeClimate(), FakeClock(utc(2026, 12, 17, 6, 30))
    with fake.mock():
        run("settle_daily", job_ctx(db, clock))
    with session_scope(db) as session:
        score = session.scalars(select(Score).where(Score.forecast_id == fid)).one()
        assert score.brier_ref == pytest.approx(0.36)  # p_ref 0.40 at lock, not the later 0.90
        assert score.brier_raw == pytest.approx((30 / 82 - 1) ** 2)


def test_outcome_no_when_the_high_is_below_threshold(db) -> None:
    with session_scope(db) as session:
        d1 = make_d1(session, threshold=58)
        forecast = lock(session, add_player(session), d1, 0.3, OPENED + timedelta(hours=1))
        fid = forecast.id
    fake, clock = FakeClimate(), FakeClock(utc(2026, 12, 17, 6, 30))
    with fake.mock():
        run("settle_daily", job_ctx(db, clock))
    with session_scope(db) as session:
        assert session.scalars(select(Settlement)).one().outcome == 0
        assert session.scalars(select(Score).where(Score.forecast_id == fid)).one().brier == pytest.approx(0.09)


def test_preliminary_only_waits_then_the_final_settles(db) -> None:
    with session_scope(db) as session:
        make_d1(session)
    fake = FakeClimate()
    set_cli_row(fake.cli["KNYC"], DEC16, product=DEC16_KNYC_PRELIM)
    clock = FakeClock(utc(2026, 12, 17, 6, 1))
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "ok"  # waiting is normal, not a failure
        with session_scope(db) as session:
            assert session.scalar(select(func.count()).select_from(Settlement)) == 0
        fake.cli["KNYC"] = cli_payload("KNYC")  # the overnight final arrives
        clock.advance(minutes=15)
        assert run("settle_daily", job_ctx(db, clock)) == "ok"
    with session_scope(db) as session:
        assert session.scalars(select(Settlement)).one().product_id == DEC16_KNYC_FINAL
    assert fake.count("cli", "KNYC") == 2  # each 15-min run fetches (the 14-min cache never serves a stale copy)


def test_settlement_is_idempotent(db) -> None:
    with session_scope(db) as session:
        d1 = make_d1(session)
        lock(session, add_player(session), d1, 0.6, OPENED + timedelta(hours=1))
    fake, clock = FakeClimate(), FakeClock(utc(2026, 12, 17, 6, 30))
    with fake.mock():
        run("settle_daily", job_ctx(db, clock))
        clock.advance(minutes=15)
        run("settle_daily", job_ctx(db, clock))
    with session_scope(db) as session:
        assert session.scalar(select(func.count()).select_from(Settlement)) == 1
        assert session.scalar(select(func.count()).select_from(Score)) == 1
        question = session.scalars(select(Question)).one()
        again = settlement.settle_question(session, question, settlement.Reading(99, "iem_cli", "x", None, None),
                                           clock.now)
        assert not again.created and again.outcome == 1  # the first settlement stands
    assert fake.count("cli") == 1  # nothing due after settling → no more polling


def test_both_stations_settle_in_one_run_with_one_fetch_each(db) -> None:
    with session_scope(db) as session:
        make_d1(session)
        make_d2(session, threshold=33)
    fake, clock = FakeClimate(), FakeClock(utc(2026, 12, 17, 7, 0))
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "ok"
    with session_scope(db) as session:
        got = {s.question_id: s for s in session.scalars(select(Settlement))}
        assert sorted((s.product_id, s.outcome) for s in got.values()) == [(DEC16_KNYC_FINAL, 1),
                                                                           (DEC16_KMDW_FINAL, 0)]
    assert fake.count("cli", "KNYC") == 1 and fake.count("cli", "KMDW") == 1


def test_iem_error_fails_the_job_but_other_stations_still_settle(db) -> None:
    with session_scope(db) as session:
        make_d1(session)
        make_d2(session)
    fake, clock = FakeClimate(), FakeClock(utc(2026, 12, 17, 7, 0))
    fake.fail["cli:KNYC"] = 404
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "failed"
    with session_scope(db) as session:
        run_row = session.scalars(select(JobRun).where(JobRun.job == "settle_daily")).one()
        assert "SettlementNeedsAttention" in run_row.error and "IEM CLI KNYC" in run_row.error
        assert [s.product_id for s in session.scalars(select(Settlement))] == [DEC16_KMDW_FINAL]


# ================================================================================================= ACIS fallback
def test_acis_is_not_tried_before_six_hours_after_the_expected_time(db) -> None:
    with session_scope(db) as session:
        make_d1(session)
    fake = FakeClimate()
    drop_cli_row(fake.cli["KNYC"], DEC16)
    clock = FakeClock(NY_FALLBACK - timedelta(minutes=1))
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "ok"
    assert fake.count("acis") == 0


def test_acis_fallback_settles_labeled_and_alerts(db) -> None:
    with session_scope(db) as session:
        d1 = make_d1(session)
        player = add_player(session)
        forecast = lock(session, player, d1, 0.8, OPENED + timedelta(hours=1))
        fid = forecast.id
    fake = FakeClimate()
    set_cli_row(fake.cli["KNYC"], DEC16, product=DEC16_KNYC_PRELIM)  # IEM still only has the preliminary
    clock = FakeClock(NY_FALLBACK)
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "failed"  # settled, but OPS-3 must hear about it
        clock.advance(minutes=15)
        assert run("settle_daily", job_ctx(db, clock)) == "failed"  # still inside the alert window → 2 in a row
        clock.advance(minutes=50)
        assert run("settle_daily", job_ctx(db, clock)) == "ok"
    with session_scope(db) as session:
        row = session.scalars(select(Settlement)).one()
        assert (row.source, row.observed_f, row.outcome, row.product_id) == ("acis", 57.0, 1, None)
        runs = list(session.scalars(select(JobRun).where(JobRun.job == "settle_daily").order_by(JobRun.id)))
        assert "settled from the ACIS fallback: D1 KNYC 2026-12-16" in runs[0].error
        assert [r.consecutive_failures for r in runs] == [1, 2, 0]
        card = leaderboard.scorecard(session, session.get(Forecast, fid))
        assert card.source == "acis" and card.source_label == "NOAA ACIS fallback"
    assert fake.count("acis", "KNYC") == 1


def test_late_question_with_acis_missing_keeps_failing(db) -> None:
    with session_scope(db) as session:
        make_d1(session)
    fake = FakeClimate()
    drop_cli_row(fake.cli["KNYC"], DEC16)
    fake.acis["KNYC"] = acis_payload("KNYC", {DEC16: "M"})
    clock = FakeClock(NY_FALLBACK + timedelta(minutes=5))
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "failed"
    with session_scope(db) as session:
        error = session.scalars(select(JobRun).where(JobRun.job == "settle_daily")).one().error
        assert "late" in error and "D1 KNYC 2026-12-16" in error and "ACIS has no maxt" in error
        assert session.scalar(select(func.count()).select_from(Settlement)) == 0


def test_cli_final_wins_over_acis_even_when_late(db) -> None:
    with session_scope(db) as session:
        make_d1(session)
    fake, clock = FakeClimate(), FakeClock(NY_FALLBACK + timedelta(hours=1))
    with fake.mock():
        assert run("settle_daily", job_ctx(db, clock)) == "ok"
    with session_scope(db) as session:
        assert session.scalars(select(Settlement)).one().source == "iem_cli"
    assert fake.count("acis") == 0


# ========================================================================================================= misc
def test_void_and_settled_questions_are_never_due(db) -> None:
    with session_scope(db) as session:
        d1 = make_d1(session)
        d1.status = "void"
        assert settlement.due_daily_questions(session, NY_POLL_START + timedelta(hours=1)) == []


def test_jobs_are_registered_with_their_intervals() -> None:
    assert tasks.REGISTRY.get("settle_daily").every == timedelta(minutes=15)
    assert tasks.REGISTRY.get("flush_held_messages").every == timedelta(minutes=5)
    assert tasks.REGISTRY.get("settle_daily").leader_only and tasks.REGISTRY.get("flush_held_messages").leader_only


def test_settlement_and_scoring_never_touch_an_llm() -> None:
    import ast
    from pathlib import Path
    for rel in ("app/services/settlement.py", "app/services/leaderboard.py", "app/services/notify.py",
                "app/services/shadow.py"):
        tree = ast.parse(Path(rel).read_text(encoding="utf-8"))
        names = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        names += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        assert not any("models_llm" in m or m.split(".")[0] in {"openai", "anthropic", "litellm"} for m in names), rel


def test_fixture_rows_are_the_real_finals() -> None:
    knyc = iem.find_cli_row(rows(load_fixture("iem/cli_KNYC_2026.json")), "KNYC", DEC16)
    assert (knyc.high, knyc.product_id) == (57, DEC16_KNYC_FINAL)

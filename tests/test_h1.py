"""H1 fixed-hour question (T15; SPEC §5.1–§5.3, §5.6, §5.7, §5.9, §6.2; D-014, D-034).

Card items: target/lock times across the day boundary; routine vs SPECI; T-group with and without dew point;
closest report in the window; waiting before `target + 90 min` vs voiding at/after it; parity (the facts a player
sees before locking == the facts the models get, and the observation is in the snapshot hash that gates model
calls); end-to-end settlement on the recorded T01 METAR fixtures. Plus fail-closed opening, copy (text + web), the
blind gate and the jobs. No request leaves the process (`respx` fakes)."""

from __future__ import annotations

import inspect
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.channels import formatting
from app.channels.linq import messages
from app.config import Settings
from app.core import model_prompt
from app.core.reference import p_ref
from app.core.scoring import brier, hourly_temp_outcome
from app.core.thresholds import band_for
from app.data import observations
from app.data.inputs import usable_inputs
from app.data.metar import Metar, make_metar
from app.db import session_scope
from app.jobs import tasks
from app.main import create_app
from app.models import ForecastSnapshot, JobRun, Question, Score, Settlement
from app.services import history, leaderboard, models_llm, play, settlement, slate
from tests.settle_fakes import RecordingNotifier, job_ctx, run
from tests.slate_fakes import add_model_snapshot, add_player, metar_body, seed_all, seed_obs, utc
from tests.test_blind_routes import count_patterns, find_leaks, get_routes, probability_patterns
from tests.weather_fakes import FakeClock, FakeMetarFeeds, FakeOpenMeteo, make_factory, run_async

NY = "America/New_York"
DEC17, DEC18, DEC19 = date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 19)
TARGET = utc(2026, 12, 18, 20)  # Fri Dec 18, 3 PM EST
MODELS = "meta-llama/llama-x|Llama,qwen/qwen-y|Qwen"


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


def roll(factory, now: datetime) -> slate.SlateReport:
    with slate.slate_transaction(factory) as session:
        return slate.roll(session, now)


def refresh(factory, now: datetime) -> slate.SlateReport:
    with slate.slate_transaction(factory) as session:
        return slate.refresh_slate(session, now)


def seed(factory, at: datetime, **obs) -> observations.ObservationRecord | None:
    """Fresh NBM + both families for both stations at `at`, plus a KNYC routine observation unless `obs=None`."""
    with session_scope(factory) as session:
        seed_all(session, at)
        return seed_obs(session, at, **obs) if obs.get("temp_c_tenths", 0) is not None else None


def h1_questions(factory) -> list[Question]:
    with session_scope(factory) as session:
        rows = session.scalars(select(Question).where(Question.code == "H1").order_by(Question.id)).all()
        session.expunge_all()
        return list(rows)


def open_h1(factory) -> Question:
    return next(q for q in h1_questions(factory) if q.status == "open")


def snapshots(factory, question_id: int) -> list[ForecastSnapshot]:
    with session_scope(factory) as session:
        rows = session.scalars(select(ForecastSnapshot).where(ForecastSnapshot.question_id == question_id)
                               .order_by(ForecastSnapshot.version)).all()
        session.expunge_all()
        return list(rows)


def report(minutes: float, temp_c_tenths: int | None = 56, *, routine: bool = True, dew: str = "1017",
           target: datetime = TARGET, source: str = "awc_metar", nws_style: bool = False) -> Metar:
    """A KNYC report observed `minutes` after `target` (negative = before). `temp_c_tenths=None` → no T-group."""
    obs = target + timedelta(minutes=minutes)
    body = metar_body(obs, temp_c_tenths if temp_c_tenths is not None else 0, routine=routine, dew=dew)
    if temp_c_tenths is None:
        body = body.rsplit(" ", 1)[0]  # drop the T-group
    text = f"KNYC {body}" if nws_style else f"{'METAR' if routine else 'SPECI'} KNYC {body}"
    return make_metar("KNYC", obs, text, "nws_metar" if nws_style else source)


# =========================================================================================== target and lock times
@pytest.mark.parametrize(("now", "target", "deadline", "local_day", "index"), [
    (utc(2026, 12, 18, 5), utc(2026, 12, 18, 14), utc(2026, 12, 18, 12), DEC18, 0),  # local midnight → 9 AM
    (utc(2026, 12, 18, 11, 59, 59), utc(2026, 12, 18, 14), utc(2026, 12, 18, 12), DEC18, 0),  # 06:59:59 ET
    (utc(2026, 12, 18, 12), utc(2026, 12, 18, 20), utc(2026, 12, 18, 18), DEC18, 1),  # 07:00 ET: 9 AM locked
    (utc(2026, 12, 18, 18), utc(2026, 12, 19, 2), utc(2026, 12, 19, 0), DEC18, 2),  # 9 PM ET = 02:00Z next UTC day
    (utc(2026, 12, 18, 23, 59, 59), utc(2026, 12, 19, 2), utc(2026, 12, 19, 0), DEC18, 2),  # 18:59:59 ET
    (utc(2026, 12, 19, 0), utc(2026, 12, 19, 14), utc(2026, 12, 19, 12), DEC19, 0),  # 19:00 ET → tomorrow 9 AM
    (utc(2026, 12, 19, 4, 59), utc(2026, 12, 19, 14), utc(2026, 12, 19, 12), DEC19, 0),  # 23:59 ET Dec 18
    (utc(2027, 1, 1, 0, 30), utc(2027, 1, 1, 14), utc(2027, 1, 1, 12), date(2027, 1, 1), 0),  # New Year's Eve
])
def test_next_h1_target_and_lock_across_the_day_boundary(now, target, deadline, local_day, index) -> None:
    got = slate.next_h1_target(now, NY)
    assert (got.target_utc, got.lock_deadline, got.local_date, got.index) == (target, deadline, local_day, index)
    assert got.lock_deadline == got.target_utc - timedelta(hours=2)


def test_h1_targets_are_local_hours_through_daylight_saving() -> None:
    winter = slate.h1_targets_on(DEC18, NY)
    assert [t.target_utc for t in winter] == [utc(2026, 12, 18, 14), utc(2026, 12, 18, 20), utc(2026, 12, 19, 2)]
    spring = slate.h1_targets_on(date(2027, 3, 14), NY)  # DST starts at 2 AM that day: EDT = UTC−4
    assert [t.target_utc for t in spring] == [utc(2027, 3, 14, 13), utc(2027, 3, 14, 19), utc(2027, 3, 15, 1)]
    assert [t.index for t in spring] == [0, 1, 2]


# ========================================================================================================= opening
def test_h1_opens_on_the_hourly_anchor_with_members_floor_obs_and_no_correction(db) -> None:
    at = utc(2026, 12, 17, 23, 30)  # 18:30 ET Thu: the next target is 9 PM tonight
    obs = seed(db, at, temp_c_tenths=-6)  # observed 23:00Z, −0.6 °C
    report_ = roll(db, at)
    h1 = open_h1(db)
    assert h1.id in report_.opened and "H1" not in report_.paused
    assert (h1.station, h1.kind, h1.target_time_utc, h1.lock_deadline) == ("KNYC", "hourly_temp", utc(2026, 12, 18, 2),
                                                                           utc(2026, 12, 18, 0))
    assert h1.target_date == DEC17  # the local date, though the target is Dec 18 in UTC
    assert h1.continuity == 0.0 and h1.band == band_for(DEC17, 2 + 2)  # slot 2 + index of 9 PM
    (snap,) = snapshots(db, h1.id)
    with session_scope(db) as session:
        inputs = usable_inputs(session, "KNYC", h1.target_time_utc, at)
    expected = p_ref(inputs.nbm.value_f, h1.threshold_f, sigma_floor_f=1.5, continuity=0.0,
                     members=inputs.ensemble_members())
    assert snap.nbm_value_f == inputs.nbm.value_f  # the NBM value at the target hour
    assert snap.p_ref == expected.p_ref and snap.k_raw == expected.k_raw and snap.members_used == 82
    assert snap.sigma_floor == 1.5 and 0.15 <= snap.p_ref <= 0.85
    assert (snap.obs_time_utc, snap.obs_temp_f) == (obs.obs_time_utc, 30.92)
    assert set(snap.raw_payload_ids) == {"nbm", "ens_ECMWF", "ens_GEFS", "obs"}
    with session_scope(db) as session:  # same members with c = 0.5 would count differently: c = 0 is applied
        assert session.get(Question, h1.id).continuity == slate.continuity_for("hourly_temp") == 0.0


def test_h1_locks_two_hours_before_and_the_next_opens_on_the_same_roll(db) -> None:
    at = utc(2026, 12, 17, 23, 30)
    seed(db, at)
    roll(db, at)
    tonight = open_h1(db)
    assert roll(db, utc(2026, 12, 17, 23, 59, 59)).opened == []  # still before 19:00 ET
    assert open_h1(db).id == tonight.id
    report_ = roll(db, utc(2026, 12, 18, 0))  # 19:00 ET: 9 PM locks, tomorrow 9 AM opens
    assert (tonight.id, "lock deadline passed") in report_.closed
    tomorrow = open_h1(db)
    assert tomorrow.id in report_.opened and tomorrow.id != tonight.id
    assert (tomorrow.target_time_utc, tomorrow.lock_deadline, tomorrow.target_date) == \
        (utc(2026, 12, 18, 14), utc(2026, 12, 18, 12), DEC18)
    assert tomorrow.band == band_for(DEC18, 2)
    assert [q.status for q in h1_questions(db)] == ["closed", "open"]


def test_h1_is_first_in_the_round_when_open(db) -> None:
    at = utc(2026, 12, 18, 15)  # 10:00 ET: D1, D2 and the 3 PM H1 open
    seed(db, at)
    roll(db, at)
    with session_scope(db) as session:
        player = add_player(session, channel="sms")
        assert [q.code for q in play.open_round(session, player, at)] == ["H1", "D1", "D2"]
        step = play.next_step(session, player, at)
        assert step.prompt.code == "H1" and player.active_question_id == step.prompt.question_id


def test_h1_needs_a_fresh_routine_observation(db) -> None:
    at = utc(2026, 12, 18, 15)
    seed(db, at, temp_c_tenths=None)
    first = roll(db, at)
    assert h1_questions(db) == [] and "observation: no routine observation stored yet" in first.paused["H1"]
    with session_scope(db) as session:
        seed_obs(session, at, obs_time=at - timedelta(hours=3, minutes=1))
    stale = roll(db, at)
    assert h1_questions(db) == [] and "observation: latest routine observation is 3:01 old (limit 3:00)" in \
        stale.paused["H1"]
    with session_scope(db) as session:
        seed_obs(session, at, obs_time=at - timedelta(hours=3))  # exactly 3 h: still usable
    assert "H1" not in roll(db, at).paused and open_h1(db).target_time_utc == TARGET


def test_h1_without_forecast_inputs_stays_closed(db) -> None:
    at = utc(2026, 12, 18, 15)
    with session_scope(db) as session:
        seed_obs(session, at)
    paused = roll(db, at).paused["H1"]
    assert h1_questions(db) == [] and any("forecast inputs for H1 2026-12-18 15:00 local" in r for r in paused)


def test_an_h1_snapshot_without_an_observation_is_refused(db) -> None:
    at = utc(2026, 12, 18, 15)
    seed(db, at)
    roll(db, at)
    with session_scope(db) as session:
        h1 = session.get(Question, open_h1(db).id)
        inputs = usable_inputs(session, "KNYC", h1.target_time_utc, at)
        with pytest.raises(ValueError, match="routine observation"):
            slate.build_snapshot(h1, inputs, at, version=9)


# ========================================================================================================= parity
def test_prompt_facts_equal_model_facts_and_the_obs_drives_new_snapshots(db) -> None:
    at = utc(2026, 12, 18, 15)
    seed(db, at, obs_time=utc(2026, 12, 18, 14, 51), temp_c_tenths=56)  # 5.6 °C = 42.08 °F
    roll(db, at)
    h1 = open_h1(db)
    with session_scope(db) as session:
        player = add_player(session, channel="sms")
        shown = play.next_step(session, player, at + timedelta(minutes=1)).prompt
        snap = slate.latest_snapshot(session, h1.id, at=at + timedelta(minutes=1))
        question = session.get(Question, h1.id)
        # Models are asked from the same latest snapshot (T08 `models_llm.facts_for(question, snapshot)` reads exactly
        # these fields); the player's prompt must carry the same facts.
        model_facts = {"threshold": question.threshold_f, "kind": question.kind, "station": question.station,
                       "target": question.target_time_utc, "nbm_value_f": snap.nbm_value_f,
                       "nbm_run_utc": snap.nbm_run_utc, "obs_time": snap.obs_time_utc, "obs_temp": snap.obs_temp_f}
        prompt_facts = {"threshold": shown.threshold_f, "kind": shown.kind, "station": shown.station,
                        "target": shown.target_time_utc, "nbm_value_f": shown.nbm_value_f,
                        "nbm_run_utc": shown.nbm_run_utc, "obs_time": shown.obs_time_utc, "obs_temp": shown.obs_temp_f}
        assert prompt_facts == model_facts and shown.snapshot_id == snap.id
        assert (shown.obs_time_utc, shown.obs_temp_f) == (utc(2026, 12, 18, 14, 51), 42.08)
        lines = messages.question_lines(shown, at, first=False)
        # T08 merged: build the real model prompt from that snapshot; it carries the player's facts word for word.
        facts = models_llm.facts_for(question, snap)
        asked = model_prompt.build_prompt(facts)
    assert lines[1].endswith("for that hour (run 13Z) · Latest obs: 42.08°F at 9:51 AM EST")
    assert "Latest routine observation: 42.08°F at 9:51 AM EST." in asked
    assert f"at that hour: {formatting.temp_f(shown.nbm_value_f)} (NBM run 2026-12-18T13Z)." in asked
    assert f"at least {formatting.temp_f(shown.threshold_f)}?" in asked
    assert f"at {formatting.clock_label(shown.target_time_utc, 'America/New_York')} on Fri Dec 18, 2026" in asked
    # Same inputs → same hash → no new version; a new routine observation → v2 with it, reported for the model hook.
    assert h1.id not in refresh(db, at + timedelta(minutes=20)).new_snapshots
    with session_scope(db) as session:
        seed_obs(session, at + timedelta(minutes=58), obs_time=utc(2026, 12, 18, 15, 51), temp_c_tenths=61)
    later = refresh(db, at + timedelta(hours=1))
    assert h1.id in later.new_snapshots
    v1, v2 = snapshots(db, h1.id)
    assert (v2.obs_time_utc, v2.obs_temp_f) == (utc(2026, 12, 18, 15, 51), 42.98)
    assert v2.input_hash != v1.input_hash and v2.nbm_value_f == v1.nbm_value_f and v2.p_ref == v1.p_ref
    # …and the models' input hash moves with the observation too, so they are asked again (T08 gate).
    with session_scope(db) as session:
        question = session.get(Question, h1.id)
        assert model_prompt.input_hash(models_llm.facts_for(question, v2)) != model_prompt.input_hash(
            models_llm.facts_for(question, v1)) == model_prompt.input_hash(facts)


def test_snapshot_hash_covers_the_observation_only_for_h1(db) -> None:
    at = utc(2026, 12, 18, 15)
    obs = seed(db, at)
    roll(db, at)
    with session_scope(db) as session:
        h1 = session.get(Question, open_h1(db).id)
        inputs = usable_inputs(session, "KNYC", h1.target_time_utc, at)
        later = observations.ObservationRecord(obs.station, obs.obs_time_utc + timedelta(hours=1), obs.temp_c_tenths,
                                               obs.source, obs.report, obs.raw_payload_id, obs.fetched_at)
        warmer = observations.ObservationRecord(obs.station, obs.obs_time_utc, obs.temp_c_tenths + 1, obs.source,
                                                obs.report, obs.raw_payload_id, obs.fetched_at)
        base = slate.snapshot_input_hash(h1, inputs, obs)
        assert base == slate.latest_snapshot(session, h1.id).input_hash
        assert len({base, slate.snapshot_input_hash(h1, inputs, later),
                     slate.snapshot_input_hash(h1, inputs, warmer)}) == 3
        d1 = next(q for q in slate.open_questions(session, at) if q.code == "D1")
        d1_inputs = usable_inputs(session, "KNYC", d1.target_date, at)
        assert slate.latest_snapshot(session, d1.id).input_hash == slate.snapshot_input_hash(d1, d1_inputs)


def test_an_open_h1_keeps_its_last_snapshot_when_the_obs_goes_stale(db) -> None:
    at = utc(2026, 12, 18, 12, 30)  # 07:30 ET: the 3 PM question
    seed(db, at)
    roll(db, at)
    h1 = open_h1(db)
    with session_scope(db) as session:
        seed_all(session, at + timedelta(hours=3))  # fresh forecasts, but no new observation
    kept = refresh(db, at + timedelta(hours=3))
    assert any("observation: latest routine observation is 3:30 old" in r for r in kept.kept[h1.id])
    assert len(snapshots(db, h1.id)) == 1 and open_h1(db).id == h1.id  # still open and playable


# ================================================================================================ reading the METAR
def test_routine_report_wins_over_a_closer_speci() -> None:
    speci = report(0, 70, routine=False)  # exactly at the target hour, but a special
    nws_special = report(1, 72, routine=False, nws_style=True)  # NWS text without the SLP group = special (D-012)
    routine = report(-9, 56)
    reading, _ = settlement.h1_reading([speci, nws_special, routine], "KNYC", TARGET, {"awc_metar": 7})
    assert (reading.observed_f, reading.product_ts_utc, reading.source) == (42.08, TARGET - timedelta(minutes=9),
                                                                            "awc_metar")
    assert reading.product_id == "METAR KNYC 181951Z" and reading.raw_payload_id == 7
    none, why = settlement.h1_reading([speci, nws_special], "KNYC", TARGET, {})
    assert none is None and "no routine METAR with a temperature group between 19:30Z and 20:05Z" in why


def test_tgroup_with_and_without_dew_point_and_negative_temperatures() -> None:
    with_dew = settlement.h1_reading([report(-9, 56, dew="1017")], "KNYC", TARGET, {})[0]
    temp_only = settlement.h1_reading([report(-9, 56, dew="")], "KNYC", TARGET, {})[0]
    assert with_dew.observed_f == temp_only.observed_f == 42.08  # T00561017 and T0056
    negative = settlement.h1_reading([report(-9, -6, dew="")], "KNYC", TARGET, {})[0]
    assert negative.observed_f == 30.92  # T1006 = −0.6 °C
    # a routine report without a T-group never settles: the closest report *with* one does
    no_tgroup, older = report(-9, None), report(-25, 50)
    assert settlement.h1_reading([no_tgroup, older], "KNYC", TARGET, {})[0].observed_f == 41.0
    assert settlement.h1_reading([no_tgroup], "KNYC", TARGET, {})[0] is None


def test_closest_report_in_the_window_ties_to_the_earlier_and_edges_count() -> None:
    reports = [report(-29, 40), report(-9, 50), report(4, 60)]
    assert settlement.h1_reading(reports, "KNYC", TARGET, {})[0].observed_f == 42.8  # T+4 is closest (6.0 °C)
    tie = [report(5, 60), report(-5, 50)]
    assert settlement.h1_reading(tie, "KNYC", TARGET, {})[0].product_ts_utc == TARGET - timedelta(minutes=5)
    for minutes, inside in ((-30, True), (-31, False), (5, True), (6, False)):
        got = settlement.h1_reading([report(minutes, 50)], "KNYC", TARGET, {})[0]
        assert (got is not None) is inside, minutes
    other_station = make_metar("KLGA", TARGET, f"METAR KLGA {metar_body(TARGET, 50)}", "awc_metar")
    assert settlement.h1_reading([other_station], "KNYC", TARGET, {})[0] is None


def test_hourly_outcome_compares_the_decimal_reading_with_t_directly() -> None:
    assert hourly_temp_outcome(41.0, 41) == 1  # T0050 = 41.00 °F reaches 41
    assert hourly_temp_outcome(40.98, 41) == 0  # T0049 = 40.98 °F does not (no −0.5 correction)
    assert hourly_temp_outcome(-0.4, 0) == 0 and hourly_temp_outcome(32.0, 32) == 1
    for bad in (True, None, float("nan"), "41"):
        with pytest.raises(ValueError):
            hourly_temp_outcome(bad, 41)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        hourly_temp_outcome(41.0, 40.5)  # type: ignore[arg-type]


# ====================================================================================================== settle_h1
def add_h1(session, *, target: datetime = TARGET, threshold: int = 42, status: str = "closed",
           p_ref_: float = 0.4, k: int = 30) -> Question:
    """A hand-made H1 question for `target` with one snapshot (deadline − 3 h; NBM 41 °F; obs 39.2 °F)."""
    deadline = target - timedelta(hours=2)
    question = Question(code="H1", kind="hourly_temp", station="KNYC", target_date=DEC18, target_time_utc=target,
                        threshold_f=threshold, band="mid", opens_at=deadline - timedelta(hours=6),
                        lock_deadline=deadline, status=status, is_shadow=False, continuity=0.0,
                        created_at=deadline - timedelta(hours=6))
    session.add(question)
    session.flush()
    session.add(ForecastSnapshot(created_at=deadline - timedelta(hours=3), question_id=question.id, version=1,
                                 nbm_run_utc=None, nbm_fetched_at=deadline - timedelta(hours=3), nbm_value_f=41.0,
                                 nbm_model="ncep_nbm_conus", ens_families="ECMWF+GEFS", members_used=82,
                                 method="members", p_ref=p_ref_, p_raw=k / 82, k_raw=k, m_raw=82, sigma_a=0.8,
                                 sigma_floor=1.5, obs_time_utc=deadline - timedelta(hours=3, minutes=9),
                                 obs_temp_f=39.2, input_hash="h1-v1"))
    session.flush()
    return question


def open_target_question(factory, *, target: datetime = TARGET, threshold: int = 42,
                         picks: tuple[float, ...] = (0.7, 0.2)) -> tuple[int, list[int]]:
    """An H1 question for `target` (p_ref 0.4, 30 of 82 sims) locked by players — the first by text (with a chat),
    the rest on the web; returns (question id, player ids). The question is closed (past its deadline)."""
    deadline = target - timedelta(hours=2)
    with session_scope(factory) as session:
        question = add_h1(session, target=target, threshold=threshold)
        ids = []
        for i, p in enumerate(picks):
            player = add_player(session, channel="sms" if i == 0 else "web")
            if i == 0:
                player.linq_chat_id = "chat-h1-test"
            result = play.lock(session, player=player, question=question, p=p,
                               lock_ts=deadline - timedelta(minutes=30 - i))
            assert result.ok
            ids.append(player.id)
        return question.id, ids


def settle_pass(factory, feeds: FakeMetarFeeds, now: datetime) -> settlement.SettleReport:
    feeds.clock = lambda: now

    async def go(client):
        return await settlement.settle_h1(client, factory, now, user_agent="test-agent", clock=lambda: now,
                                          sleep=_no_sleep)

    with feeds.mock():
        return run_async(go)


async def _no_sleep(_: float) -> None:
    return None


def settlement_row(factory, question_id: int) -> Settlement | None:
    with session_scope(factory) as session:
        row = session.scalars(select(Settlement).where(Settlement.question_id == question_id)).first()
        session.expunge_all()
        return row


def status_of(factory, question_id: int) -> str:
    with session_scope(factory) as session:
        return session.get(Question, question_id).status


def score_count(factory) -> int:
    with session_scope(factory) as session:
        return len(session.scalars(select(Score)).all())


def test_not_polled_before_the_window_has_closed_plus_grace(db) -> None:
    qid, _ = open_target_question(db)
    feeds = FakeMetarFeeds()
    feeds.add("KNYC", TARGET - timedelta(minutes=9), metar_body(TARGET - timedelta(minutes=9), 56))
    early = settle_pass(db, feeds, TARGET + timedelta(minutes=9, seconds=59))
    assert early.due == [] and feeds.calls == [] and settlement_row(db, qid) is None
    done = settle_pass(db, feeds, TARGET + timedelta(minutes=10))
    assert done.settled and settlement_row(db, qid).observed_f == 42.08


def test_waits_before_target_plus_90_and_voids_at_it(db) -> None:
    qid, _ = open_target_question(db)
    feeds = FakeMetarFeeds()  # both feeds answer, but nothing routine with a T-group in the window
    feeds.add("KNYC", TARGET + timedelta(minutes=1), metar_body(TARGET + timedelta(minutes=1), 56, routine=False),
              kind="SPECI")
    feeds.add("KNYC", TARGET - timedelta(minutes=45), metar_body(TARGET - timedelta(minutes=45), 56))  # too early
    for minutes in (10, 30, 89):
        waiting = settle_pass(db, feeds, TARGET + timedelta(minutes=minutes, seconds=59 if minutes == 89 else 0))
        assert waiting.waiting and not waiting.voided and not waiting.needs_attention
        assert settlement_row(db, qid) is None and status_of(db, qid) == "closed"
    voided = settle_pass(db, feeds, TARGET + timedelta(minutes=90))
    assert voided.voided == ["H1 KNYC 2026-12-18 20:00Z"] and voided.needs_attention
    row = settlement_row(db, qid)
    assert row.outcome is None and row.observed_f is None and row.source is None
    assert "no routine METAR with a temperature group between 19:30Z and 20:05Z by 21:30Z" in row.void_reason
    assert status_of(db, qid) == "void" and score_count(db) == 0  # nobody is scored
    again = settle_pass(db, feeds, TARGET + timedelta(minutes=95))  # void is final: not due any more
    assert again.due == [] and again.recent_voids == ["H1 KNYC 2026-12-18 20:00Z"]
    assert settle_pass(db, feeds, TARGET + timedelta(minutes=106)).recent_voids == []


def test_a_report_that_arrives_late_still_settles_before_the_void_time(db) -> None:
    qid, _ = open_target_question(db, threshold=42)
    feeds = FakeMetarFeeds()
    assert settle_pass(db, feeds, TARGET + timedelta(minutes=60)).waiting  # NWS/AWC ingest lag: keep waiting
    feeds.add("KNYC", TARGET - timedelta(minutes=9), metar_body(TARGET - timedelta(minutes=9), 56),
              received_at=TARGET + timedelta(minutes=70))
    done = settle_pass(db, feeds, TARGET + timedelta(minutes=75))
    assert done.settled == ["H1 KNYC 2026-12-18 20:00Z: 42.08°F → YES (awc_metar METAR KNYC 181951Z)"]
    assert status_of(db, qid) == "settled" and settlement_row(db, qid).outcome == 1


def test_both_feeds_down_never_voids_and_the_job_reports_it(db) -> None:
    qid, _ = open_target_question(db)
    feeds = FakeMetarFeeds(fail={"awc": 503, "nws": 502})
    down = settle_pass(db, feeds, TARGET + timedelta(minutes=120))
    assert settlement_row(db, qid) is None and status_of(db, qid) == "closed"
    assert down.needs_attention and down.late and "METAR feeds KNYC" in down.attention_text()
    feeds.fail.clear()
    feeds.add("KNYC", TARGET - timedelta(minutes=9), metar_body(TARGET - timedelta(minutes=9), 50))
    back = settle_pass(db, feeds, TARGET + timedelta(minutes=125))
    assert back.settled and settlement_row(db, qid).outcome == 0  # 41.0 °F < 42


def test_one_feed_down_is_a_warning_and_nws_settles_alone(db) -> None:
    qid, _ = open_target_question(db)
    feeds = FakeMetarFeeds(fail={"awc": 503})
    feeds.add("KNYC", TARGET - timedelta(minutes=9), metar_body(TARGET - timedelta(minutes=9), 56), feeds="nws")
    result = settle_pass(db, feeds, TARGET + timedelta(minutes=10))
    assert result.settled and not result.needs_attention and "awc_metar" in result.warnings[0]
    row = settlement_row(db, qid)
    assert (row.source, row.observed_f, row.product_id) == ("nws_metar", 42.08, "METAR KNYC 181951Z")


def test_settles_scores_against_the_lock_time_snapshot_and_texts_once(db) -> None:
    qid, pids = open_target_question(db, threshold=42, picks=(0.7, 0.2))
    feeds = FakeMetarFeeds()
    feeds.add("KNYC", TARGET - timedelta(minutes=9), metar_body(TARGET - timedelta(minutes=9), 56))  # 42.08 °F
    clock, notifier = FakeClock(TARGET + timedelta(minutes=10)), RecordingNotifier()
    feeds.clock = clock
    router = feeds.mock()
    with router:
        assert run("settle_h1", job_ctx(db, clock, notifier)) == "ok"
        clock.advance(minutes=5)
        assert run("settle_h1", job_ctx(db, clock, notifier)) == "ok"  # nothing due: no second text
    row = settlement_row(db, qid)
    assert (row.outcome, row.observed_f, row.source) == (1, 42.08, "awc_metar")
    assert row.product_ts_utc == TARGET - timedelta(minutes=9) and row.raw_payload_id is not None
    with session_scope(db) as session:
        for pid, p in zip(pids, (0.7, 0.2)):
            forecast = play.forecast_for(session, pid, qid)
            score = session.scalars(select(Score).where(Score.forecast_id == forecast.id)).one()
            assert score.brier == pytest.approx(brier(p, 1)) and score.brier_ref == pytest.approx(brier(0.4, 1))
            assert score.brier_raw == pytest.approx(brier(30 / 82, 1))
    assert len(notifier.sent) == 1 and notifier.keys == [f"settle-{qid}-{pids[0]}"]
    text = messages.settlement(notifier.sent[0].scorecard).text
    assert text.splitlines()[0] == "Settled: NYC 3 PM EST Fri Dec 18 = 42.08°F (NWS METAR) -> YES"
    assert "You 70% · Brier 0.090 · Edge +0.270" in text and len(text.splitlines()) <= 6


def test_settle_h1_job_fails_on_a_void_so_alerts_fire(db) -> None:
    qid, _ = open_target_question(db)
    feeds, clock = FakeMetarFeeds(), FakeClock(TARGET + timedelta(minutes=90))
    feeds.clock = clock
    with feeds.mock():
        assert run("settle_h1", job_ctx(db, clock)) == "failed"
        clock.advance(minutes=5)
        assert run("settle_h1", job_ctx(db, clock)) == "failed"
        clock.advance(minutes=15)
        assert run("settle_h1", job_ctx(db, clock)) == "ok"
    with session_scope(db) as session:
        runs = session.scalars(select(JobRun).where(JobRun.job == "settle_h1").order_by(JobRun.id)).all()
        assert [r.consecutive_failures for r in runs] == [1, 2, 0] and "voided" in runs[0].error
    assert status_of(db, qid) == "void"
    assert tasks.REGISTRY.get("settle_h1").every == timedelta(minutes=5)


def test_void_h1_shows_on_me_without_a_score_and_stays_off_the_board(db) -> None:
    qid, pids = open_target_question(db)
    settle_pass(db, FakeMetarFeeds(), TARGET + timedelta(minutes=90))
    with session_scope(db) as session:
        player = session.get(play.Player, pids[1])
        mine = history.player_history(session, player)
        assert mine.settled == () and mine.waiting == () and len(mine.void) == 1
        assert mine.void[0].kind == "hourly_temp" and mine.void[0].target_time_utc == TARGET
        assert leaderboard.leaderboard(session).players == () and leaderboard.settled_live_questions(session) == []


# ======================================================================================== end to end on fixtures
def test_end_to_end_on_recorded_metars_open_lock_settle_score_text(db) -> None:
    """09:00 ET Thu Dec 17 at Central Park: `refresh_forecasts` at 06:30 ET opens H1 with the 05:51 ET routine
    report (T00281056 = 37.04 °F); players lock; at 09:10 ET `settle_h1` settles on the 08:51 ET routine report, whose
    NWS text was blank (recorded) and whose AWC text has T00221039 = 35.96 °F (D-014)."""
    clock, notifier = FakeClock(utc(2026, 12, 17, 11, 30)), RecordingNotifier()
    feeds = FakeMetarFeeds.recorded(clock)
    with FakeOpenMeteo(metars=feeds).mock():
        assert run("refresh_forecasts", job_ctx(db, clock, notifier)) == "ok"
    h1 = open_h1(db)
    assert (h1.target_time_utc, h1.lock_deadline) == (utc(2026, 12, 17, 14), utc(2026, 12, 17, 12))
    (snap,) = snapshots(db, h1.id)
    assert (snap.obs_time_utc, snap.obs_temp_f) == (utc(2026, 12, 17, 10, 51), 37.04)
    picks = {"web_a": 0.9, "web_b": 0.1, "sms": 0.6}
    with session_scope(db) as session:
        question = session.get(Question, h1.id)
        players = {name: add_player(session, channel="sms" if name == "sms" else "web") for name in picks}
        players["sms"].linq_chat_id = "chat-h1-e2e"
        for minute, (name, p) in enumerate(picks.items(), start=1):
            prompt = play.prompt(session, question, players[name], clock.now)
            assert prompt.obs_temp_f == 37.04 and prompt.code == "H1"
            assert play.lock(session, player=players[name], question=question, p=p,
                             lock_ts=clock.now + timedelta(minutes=minute), prompt_snapshot_id=prompt.snapshot_id).ok
        pids = {name: player.id for name, player in players.items()}
    threshold = h1.threshold_f
    expected = hourly_temp_outcome(35.96, threshold)

    clock.now = utc(2026, 12, 17, 14, 10)  # 09:10 ET
    with feeds.mock():
        assert run("roll_slate", job_ctx(db, clock, notifier)) in ("ok", "failed")
        assert run("settle_h1", job_ctx(db, clock, notifier)) == "ok"
    row = settlement_row(db, h1.id)
    assert (row.observed_f, row.source, row.product_id) == (35.96, "awc_metar", "METAR KNYC 171351Z")
    assert row.outcome == expected and status_of(db, h1.id) == "settled"
    with session_scope(db) as session:
        for name, p in picks.items():
            forecast = play.forecast_for(session, pids[name], h1.id)
            score = session.scalars(select(Score).where(Score.forecast_id == forecast.id)).one()
            assert forecast.snapshot_id == snap.id
            assert score.brier == pytest.approx(brier(p, expected))
            assert score.edge == pytest.approx(brier(snap.p_ref, expected) - brier(p, expected))
        board = leaderboard.leaderboard(session)
        assert sorted(r.player_id for r in board.players) == sorted(pids.values())
    assert len(notifier.sent) == 1 and notifier.sent[0].player_id == pids["sms"]
    first_line = messages.settlement(notifier.sent[0].scorecard).text.splitlines()[0]
    assert first_line == f"Settled: NYC 9 AM EST Thu Dec 17 = 35.96°F (NWS METAR) -> {'YES' if expected else 'NO'}"


def test_without_awc_the_recorded_nws_gap_waits_instead_of_settling(db) -> None:
    """The same 9 AM hour from NWS alone: its 13:51Z text was blank, and nothing else routine is in the window."""
    clock = FakeClock(utc(2026, 12, 17, 11, 30))
    feeds = FakeMetarFeeds.recorded(clock)
    with FakeOpenMeteo(metars=feeds).mock():
        assert run("refresh_forecasts", job_ctx(db, clock)) == "ok"
    h1 = open_h1(db)
    feeds.fail["awc"] = 503
    waiting = settle_pass(db, feeds, utc(2026, 12, 17, 14, 10))
    assert waiting.waiting and settlement_row(db, h1.id) is None and not waiting.needs_attention


# ============================================================================================ observation refresh
def test_refresh_observation_keeps_the_newest_routine_report_and_corrections(db) -> None:
    now = utc(2026, 12, 17, 14, 38)
    feeds = FakeMetarFeeds.recorded(lambda: now)

    async def go(client):
        return await observations.refresh_observation(client, db, "KNYC", user_agent="test-agent",
                                                      clock=lambda: now, sleep=_no_sleep)

    with feeds.mock():
        first = run_async(go)
    assert first.ok and first.updated and first.record.obs_time_utc == utc(2026, 12, 17, 13, 51)
    assert first.record.source == "awc_metar" and first.record.temp_f == 35.96  # NWS's copy was blank
    assert feeds.calls[0][1]["hours"] == "4" and feeds.count("nws") == 1  # 3 h back, plus an hour of margin
    with feeds.mock():
        assert run_async(go).updated is False  # same report again
    feeds.fail = {"awc": 503, "nws": 503}
    with feeds.mock():
        down = run_async(go)
    assert not down.ok and down.record.obs_time_utc == utc(2026, 12, 17, 13, 51)  # the stored one stays
    with session_scope(db) as session:
        assert observations.usable_observation(session, "KNYC", now)[0].temp_c_tenths == 22


def test_replace_rule_for_stored_observations() -> None:
    base = observations.ObservationRecord("KNYC", utc(2026, 12, 18, 14, 51), 56, "awc_metar", "METAR KNYC 181451Z A",
                                          1, utc(2026, 12, 18, 14, 55))
    newer = observations.ObservationRecord("KNYC", utc(2026, 12, 18, 15, 51), 50, "awc_metar", "x", 2, base.fetched_at)
    corrected = observations.ObservationRecord("KNYC", base.obs_time_utc, 57, "awc_metar",
                                               "METAR KNYC 181451Z COR A", 3, base.fetched_at)
    assert observations.replaces(base, None) and observations.replaces(newer, base)
    assert observations.replaces(corrected, base) and not observations.replaces(base, newer)
    assert not observations.replaces(base, base)
    assert observations.ObservationRecord.from_json(base.to_json()) == base
    with pytest.raises(ValueError):
        observations.ObservationRecord.of(report(0, 50, routine=False), 1, base.fetched_at)


def test_awc_hours_cover_the_window() -> None:
    now = utc(2026, 12, 18, 22)
    assert observations.awc_hours(now - timedelta(hours=1), now) == 3
    assert observations.awc_hours(now - timedelta(hours=5, minutes=30), now) == 7
    assert observations.awc_hours(now - timedelta(days=5), now) == 48


# ============================================================================================== copy: text + web
def h1_prompt(**overrides) -> play.Prompt:
    values = dict(question_id=7, snapshot_id=3, code="H1", kind="hourly_temp", station="KNYC", city="New York",
                  station_label="Central Park", tz=NY, target_date=DEC18, target_time_utc=TARGET, threshold_f=41,
                  anchor_name="NBM", nbm_value_f=40.0, nbm_run_utc=utc(2026, 12, 18, 12),
                  nbm_fetched_at=utc(2026, 12, 18, 13, 30), lock_deadline=TARGET - timedelta(hours=2),
                  obs_time_utc=utc(2026, 12, 18, 18, 51), obs_temp_f=38.5)
    values.update(overrides)
    return play.Prompt(**values)


def test_text_question_h1_copy_matches_the_template() -> None:
    now = utc(2026, 12, 18, 15)
    assert messages.question_lines(h1_prompt(), now, first=False) == [
        "NYC (Central Park) at 3 PM EST today: 41°F or more?",
        "NBM: 40°F for that hour (run 12Z) · Latest obs: 38.5°F at 1:51 PM EST",
        "Reply 0-100. Locks at 1:00 PM EST.",
    ]
    tomorrow = h1_prompt(target_time_utc=utc(2026, 12, 19, 14), lock_deadline=utc(2026, 12, 19, 12))
    assert messages.question_lines(tomorrow, utc(2026, 12, 19, 1), first=False)[0] == \
        "NYC (Central Park) at 9 AM EST tomorrow: 41°F or more?"
    first = messages.consent(play.NextStep(prompt=h1_prompt(), paused=False), now)
    lines = first.text.splitlines()
    assert lines[1] == "NYC (Central Park) at 3 PM EST today: will it reach 41°F or more?"
    assert lines[3] == "Reply with a chance from 0 to 100. Locks at 1:00 PM EST."
    assert messages.check_batch([first], first_outbound=True) == [] and len(lines) <= 6


def test_web_live_round_shows_h1_first_with_its_observation(tmp_path: Path, clean_env) -> None:
    clock = FakeClock(utc(2026, 12, 18, 15))
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'h1web.db').as_posix()}")
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    with TestClient(create_app(settings, changelog_path=changelog, clock=clock)) as client:
        factory = client.app.state.session_factory
        with session_scope(factory) as session:
            seed_all(session, clock.now)
            seed_obs(session, clock.now, obs_time=utc(2026, 12, 18, 14, 51), temp_c_tenths=56)
        roll(factory, clock.now)
        page = client.get("/live").text
        assert "Temperature at 3 PM EST today: will it be" in page
        assert "NBM forecast for that hour" in page and "Latest routine observation: <strong>42.08°F</strong>" in page
        assert "Official high" not in page  # one question at a time, and H1 comes first
        about = client.get("/about").text
        assert "why the fixed-hour question has none" in about and "compares ≥ T directly" in about


def test_h1_numbers_stay_blind_on_every_get_route(tmp_path: Path, clean_env) -> None:
    clock = FakeClock(utc(2026, 12, 18, 15))
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'h1blind.db').as_posix()}",
                        nebius_models=MODELS)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    with TestClient(create_app(settings, changelog_path=changelog, clock=clock)) as client:
        factory = client.app.state.session_factory
        with session_scope(factory) as session:  # distinctive numbers (as in test_blind_routes): no false matches
            h1 = add_h1(session, status="open", p_ref_=0.3712, k=23)
            add_model_snapshot(session, h1, "meta-llama/llama-x", 0.6421, clock.now - timedelta(minutes=5))
            hidden = {"p_ref": probability_patterns(0.3712), "p_raw": probability_patterns(23 / 82)
                      + count_patterns(23, 82), "model": probability_patterns(0.6421)}
            ids = {"default": h1.id}
        leaks = []
        for path in get_routes(client.app, ids):
            response = client.get(path)
            leaks += [f"{path}: {name}" for name in find_leaks(response.text, hidden)]
        assert leaks == []
        assert "Latest routine observation" in client.get("/live").text  # the observation itself is shown


def test_scorecard_and_status_name_the_h1_reading(db) -> None:
    qid, pids = open_target_question(db, threshold=42)
    feeds = FakeMetarFeeds()
    feeds.add("KNYC", TARGET - timedelta(minutes=9), metar_body(TARGET - timedelta(minutes=9), 56))
    settle_pass(db, feeds, TARGET + timedelta(minutes=10))
    with session_scope(db) as session:
        forecast = play.forecast_for(session, pids[1], qid)
        card = leaderboard.scorecard(session, forecast)
    assert (card.kind, card.target_time_utc, card.observed_at_utc) == ("hourly_temp", TARGET,
                                                                       TARGET - timedelta(minutes=9))
    assert card.source_label == "NWS METAR" and card.observed_f == 42.08 and card.outcome == 1


def test_jobs_registry_includes_settle_h1_every_five_minutes() -> None:
    spec = tasks.REGISTRY.get("settle_h1")
    assert spec.every == timedelta(minutes=5) and spec.leader_only


def test_h1_settlement_eta_is_shortly_after_the_hour() -> None:
    question = Question(code="H1", kind="hourly_temp", station="KNYC", target_date=DEC18, target_time_utc=TARGET)
    assert slate.expected_settlement_utc(question) == TARGET + timedelta(minutes=15)
    assert settlement.h1_settle_from_utc(question) == TARGET + timedelta(minutes=10)
    assert settlement.h1_void_at_utc(question) == TARGET + timedelta(minutes=90)
    assert inspect.iscoroutinefunction(settlement.settle_h1)


def test_me_renders_a_settled_h1_scorecard_and_a_void_h1(tmp_path: Path, clean_env) -> None:
    clock = FakeClock(TARGET - timedelta(hours=3))  # noon ET: the 3 PM question is open
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'h1me.db').as_posix()}")
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    with TestClient(create_app(settings, changelog_path=changelog, clock=clock)) as client:
        factory = client.app.state.session_factory
        evening = TARGET + timedelta(hours=6)  # 9 PM ET
        with session_scope(factory) as session:
            player = add_player(session, channel="web", token="h1-viewer-token-01")
            for target in (TARGET, evening):
                question = add_h1(session, target=target, threshold=42, status="open")
                assert play.lock(session, player=player, question=question, p=0.7,
                                 lock_ts=question.lock_deadline - timedelta(minutes=30)).ok
        client.cookies.set("ci_player", "h1-viewer-token-01")
        waiting = client.get("/me")
        assert waiting.status_code == 200 and "Temperature at" in waiting.text
        feeds = FakeMetarFeeds()
        feeds.add("KNYC", TARGET - timedelta(minutes=9), metar_body(TARGET - timedelta(minutes=9), 56))
        settle_pass(factory, feeds, TARGET + timedelta(minutes=10))  # 3 PM settles on the 2:51 PM report
        settle_pass(factory, feeds, evening + timedelta(minutes=90))  # nothing near 9 PM: void
        clock.now = evening + timedelta(minutes=95)
        page = client.get("/me")
    assert page.status_code == 200
    text = page.text
    assert "Temperature at 3:00 PM EST 42.08°F:" in text and "yes, it reached 42°F" in text
    assert "routine NWS METAR report at 2:51 PM EST, the one closest to 3:00 PM EST" in text
    assert "Not scored" in text and "temperature at Fri Dec 18, 9:00 PM EST, 42°F or more: you said 70%" in text
    assert "label-precomputed" not in text  # METAR is H1's own source, not a fallback

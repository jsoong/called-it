"""T07 live slate (SPEC §5.1–§5.4): rolling D1/D2 at local noon in both time zones, the cold-front guard, band
cycling, fail-closed opening, single-family snapshots, versioned snapshots and the `refresh_forecasts` /
`roll_slate` jobs. Frozen clocks; weather comes from the T01 fixtures stored directly or through a fake Open-Meteo."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.core.reference import p_ref
from app.core.thresholds import BAND_TARGETS, band_for, pick_threshold
from app.data import openmeteo as om
from app.data.inputs import usable_inputs
from app.db import session_scope
from app.jobs import tasks
from app.jobs.scheduler import JobContext, JobRegistry, JobSpec, LeaderLease, build_scheduler, run_job
from app.models import ForecastSnapshot, JobRun, Question
from app.services import play, slate
from tests.slate_fakes import (
    seed_obs,
    DEC17,
    DEC18,
    DEC19,
    add_player,
    morning_max,
    seed_all,
    seed_family,
    seed_nbm,
    seed_weather,
    shift,
    utc,
)
from tests.weather_fakes import SPIKE_TIME, FakeClock, FakeOpenMeteo, make_factory


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


def roll(factory, now):
    with slate.slate_transaction(factory) as session:
        return slate.roll(session, now)


def refresh(factory, now):
    with slate.slate_transaction(factory) as session:
        return slate.refresh_slate(session, now)


def seed(factory, at, **kwargs):
    with session_scope(factory) as session:
        seed_all(session, at, **kwargs)


def questions(factory):
    with session_scope(factory) as session:
        return list(session.scalars(select(Question).order_by(Question.id)))


def open_by_code(factory):
    with session_scope(factory) as session:
        return {q.code: q for q in slate.open_questions(session)}


def snapshots(factory, question_id):
    with session_scope(factory) as session:
        return list(session.scalars(select(ForecastSnapshot).where(ForecastSnapshot.question_id == question_id)
                                    .order_by(ForecastSnapshot.version)))


# ===================================================================================================== pure rules
@pytest.mark.parametrize(("now", "argmax", "expected"), [
    (utc(2026, 12, 18, 13), utc(2026, 12, 18, 20), DEC18),  # 08:00 ET, max 15:00 ET → today
    (utc(2026, 12, 18, 16, 59, 59), utc(2026, 12, 18, 20), DEC18),  # 11:59:59 ET
    (utc(2026, 12, 18, 17), utc(2026, 12, 18, 20), DEC19),  # 12:00 ET → tomorrow
    (utc(2026, 12, 18, 13), utc(2026, 12, 18, 12), DEC19),  # max 07:00 ET → cold-front guard
    (utc(2026, 12, 18, 13), utc(2026, 12, 18, 17), DEC18),  # max exactly 12:00 ET counts as "at or after noon"
    (utc(2026, 12, 18, 13), utc(2026, 12, 18, 16, 59), DEC19),  # 11:59 ET is before noon
    (utc(2026, 12, 18, 5), utc(2026, 12, 18, 5), DEC19),  # 00:00 ET max (front at midnight)
])
def test_choose_daily_target_new_york(now, argmax, expected) -> None:
    target, _ = slate.choose_daily_target(now, "America/New_York", argmax)
    assert target == expected


def test_choose_daily_target_chicago_uses_its_own_noon() -> None:
    # 17:30Z = 11:30 CT (still morning in Chicago, already afternoon in New York)
    assert slate.choose_daily_target(utc(2026, 12, 18, 17, 30), "America/Chicago", utc(2026, 12, 18, 20))[0] == DEC18
    assert slate.choose_daily_target(utc(2026, 12, 18, 17, 30), "America/New_York", utc(2026, 12, 18, 20))[0] == DEC19
    assert slate.choose_daily_target(utc(2026, 12, 18, 18), "America/Chicago", utc(2026, 12, 18, 20))[0] == DEC19


def test_choose_daily_target_before_noon_needs_an_nbm_max() -> None:
    target, reason = slate.choose_daily_target(utc(2026, 12, 18, 13), "America/New_York", None)
    assert target is None and "cold-front guard can't be checked" in reason
    assert slate.choose_daily_target(utc(2026, 12, 18, 18), "America/New_York", None)[0] == DEC19  # after noon: fine


def test_lock_deadline_is_local_noon_and_settlement_eta_is_0115_next_day() -> None:
    assert slate.lock_deadline_for(DEC18, "America/New_York") == utc(2026, 12, 18, 17)
    assert slate.lock_deadline_for(DEC18, "America/Chicago") == utc(2026, 12, 18, 18)
    q = Question(code="D2", kind="daily_high", station="KMDW", target_date=DEC18)
    assert slate.expected_settlement_utc(q) == utc(2026, 12, 19, 7, 15)


# ================================================================================================ rollover at noon
def test_rollover_at_local_noon_for_both_time_zones(db) -> None:
    seed(db, utc(2026, 12, 18, 16))  # 11:00 ET / 10:00 CT
    report = roll(db, utc(2026, 12, 18, 16, 59, 59))
    # both daily questions open; H1 waits for a routine observation (none stored here, D-034)
    assert set(report.paused) == {"H1"} and len(report.opened) == 2
    first = open_by_code(db)
    assert (first["D1"].station, first["D1"].target_date, first["D1"].lock_deadline) == \
        ("KNYC", DEC18, utc(2026, 12, 18, 17))
    assert (first["D2"].station, first["D2"].target_date, first["D2"].lock_deadline) == \
        ("KMDW", DEC18, utc(2026, 12, 18, 18))
    assert first["D1"].opens_at == utc(2026, 12, 18, 16, 59, 59) and first["D1"].kind == "daily_high"
    assert first["D1"].continuity == 0.5 and not first["D1"].is_shadow

    # noon in New York: D1 rolls to tomorrow, Chicago (11:00 CT) keeps today's D2
    report = roll(db, utc(2026, 12, 18, 17))
    assert report.closed == [(first["D1"].id, "lock deadline passed")]
    second = open_by_code(db)
    assert second["D1"].target_date == DEC19 and second["D1"].lock_deadline == utc(2026, 12, 19, 17)
    assert second["D2"].id == first["D2"].id

    # noon in Chicago: D2 rolls too
    roll(db, utc(2026, 12, 18, 18))
    third = open_by_code(db)
    assert third["D2"].target_date == DEC19 and third["D2"].lock_deadline == utc(2026, 12, 19, 18)
    assert third["D1"].id == second["D1"].id
    statuses = {(q.code, q.target_date): q.status for q in questions(db)}
    assert statuses == {("D1", DEC18): "closed", ("D2", DEC18): "closed", ("D1", DEC19): "open",
                        ("D2", DEC19): "open"}


def test_exactly_one_open_question_per_station_across_repeated_rolls(db) -> None:
    seed(db, utc(2026, 12, 18, 15))
    for minutes in range(0, 180, 5):  # 10:00–12:55 ET, every roll_slate tick
        roll(db, utc(2026, 12, 18, 15) + timedelta(minutes=minutes))
        by_code: dict[str, int] = {}
        for q in questions(db):
            if q.status == "open":
                by_code[q.code] = by_code.get(q.code, 0) + 1
        assert by_code == {"D1": 1, "D2": 1}
    assert len(questions(db)) == 3  # D1 Dec 18, D2 Dec 18, D1 Dec 19 (D2 rolls at 18:00Z)


def test_question_opened_after_noon_stays_open_overnight(db) -> None:
    seed(db, utc(2026, 12, 17, 18))
    roll(db, utc(2026, 12, 17, 18))  # 13:00 ET → tomorrow
    d1 = open_by_code(db)["D1"]
    assert d1.target_date == DEC18
    seed(db, utc(2026, 12, 18, 5, 30))  # just after local midnight: the target is now "today"
    report = roll(db, utc(2026, 12, 18, 5, 35))
    assert report.closed == [] and open_by_code(db)["D1"].id == d1.id  # max at 15:00 → guard quiet


# =============================================================================================== cold-front guard
def test_cold_front_guard_targets_tomorrow_when_todays_max_is_in_the_morning(db) -> None:
    at = utc(2026, 12, 18, 13)  # 08:00 ET / 07:00 CT
    with session_scope(db) as session:
        seed_weather(session, "KNYC", at, nbm_transform=morning_max(DEC18, hour=7))
        seed_weather(session, "KMDW", at)
    roll(db, at)
    opened = open_by_code(db)
    assert opened["D1"].target_date == DEC19  # guard tripped for New York
    assert opened["D2"].target_date == DEC18  # Chicago's max is at 14:00 CT


def test_cold_front_guard_closes_an_open_today_question_and_moves_its_deadline(db) -> None:
    seed(db, utc(2026, 12, 17, 18))
    roll(db, utc(2026, 12, 17, 18))  # D1 for Dec 18 opens at 13:00 ET Dec 17
    d1 = open_by_code(db)["D1"]
    with session_scope(db) as session:
        player = add_player(session)
        early = add_player(session)
        assert play.lock(session, player=early, question=session.get(Question, d1.id), p=0.4,
                         lock_ts=utc(2026, 12, 18, 2)).ok

    # a new NBM run after midnight puts Dec 18's max at 07:00 ET
    later = utc(2026, 12, 18, 5, 30)
    with session_scope(db) as session:
        seed_weather(session, "KNYC", later, nbm_transform=morning_max(DEC18, hour=7))
        seed_weather(session, "KMDW", later)
    report = refresh(db, later)
    assert (d1.id, "cold-front guard: NBM maximum before local noon") in report.closed
    assert d1.id in report.new_snapshots  # the snapshot that tripped the guard is stored
    with session_scope(db) as session:
        closed = session.get(Question, d1.id)
        assert closed.status == "closed" and closed.lock_deadline == later  # moved up from 17:00Z
        assert slate.latest_snapshot(session, d1.id).nbm_argmax_utc == utc(2026, 12, 18, 12)
        # nobody can lock it now, but a queued answer that arrived before the guard still counts
        assert play.lock(session, player=player, question=closed, p=0.7,
                         lock_ts=later + timedelta(minutes=1)).status == play.CLOSED
        assert play.lock(session, player=player, question=closed, p=0.7, lock_ts=later - timedelta(minutes=1)).ok
    replacement = open_by_code(db)["D1"]
    assert replacement.target_date == DEC19 and replacement.id != d1.id


def test_guard_uses_a_fresh_nbm_run_even_when_no_new_snapshot_can_be_written(db) -> None:
    seed(db, utc(2026, 12, 17, 18))
    roll(db, utc(2026, 12, 17, 18))
    d1 = open_by_code(db)["D1"]  # Dec 18, opened Dec 17 13:00 ET
    later = utc(2026, 12, 18, 13)  # 08:00 ET: ensembles are 19 h old (unusable), a fresh NBM run arrives
    with session_scope(db) as session:
        seed_nbm(session, "KNYC", later, transform=morning_max(DEC18, hour=6))
    report = refresh(db, later)
    assert d1.id in report.kept  # no new snapshot without a usable family ...
    assert (d1.id, "cold-front guard: NBM maximum before local noon") in report.closed  # ... but the guard trips
    assert len(snapshots(db, d1.id)) == 1


def test_guard_ignores_tomorrow_questions(db) -> None:
    def both_mornings(t: str, v: float) -> float:  # Dec 18 and Dec 19 both peak at 06:00 local
        return morning_max(DEC18, hour=6)(t, morning_max(DEC19, hour=6)(t, v))

    at = utc(2026, 12, 18, 13)  # 08:00 ET
    with session_scope(db) as session:
        seed_weather(session, "KNYC", at, nbm_transform=both_mornings)
        seed_weather(session, "KMDW", at)
    roll(db, at)
    d1 = open_by_code(db)["D1"]
    assert d1.target_date == DEC19  # today's guard tripped at opening
    report = roll(db, at + timedelta(hours=1))  # 09:00 ET: Dec 19 also peaks in the morning, but it isn't today
    assert report.closed == [] and open_by_code(db)["D1"].id == d1.id


def test_a_day_closed_by_the_guard_moves_the_next_question_to_tomorrow(db) -> None:
    at = utc(2026, 12, 18, 13)  # 08:00 ET; NBM now puts Dec 18's max at 15:00 again
    seed(db, at)
    with session_scope(db) as session:  # D1 Dec 18 was closed by the guard on an earlier run
        session.add(Question(code="D1", kind="daily_high", station="KNYC", target_date=DEC18, threshold_f=46,
                             band="mid", opens_at=utc(2026, 12, 17, 17), lock_deadline=utc(2026, 12, 18, 6),
                             status="closed", is_shadow=False, continuity=0.5, created_at=utc(2026, 12, 17, 17)))
    report = roll(db, at)
    assert "D1" not in report.paused
    assert open_by_code(db)["D1"].target_date == DEC19
    assert sum(1 for q in questions(db) if (q.code, q.target_date) == ("D1", DEC18)) == 1


def test_guard_never_reopens_a_day_that_already_ran(db) -> None:
    at = utc(2026, 12, 18, 13)
    with session_scope(db) as session:
        seed_weather(session, "KNYC", at, nbm_transform=morning_max(DEC18, hour=7))
        seed_weather(session, "KMDW", at)
        session.add(Question(code="D1", kind="daily_high", station="KNYC", target_date=DEC19, threshold_f=40,
                             band="high", opens_at=at, lock_deadline=utc(2026, 12, 19, 17), status="closed",
                             is_shadow=False, continuity=0.5, created_at=at))
    report = roll(db, at)
    assert "D1" in report.paused and "already exists" in report.paused_text()
    assert sum(1 for q in questions(db) if q.code == "D1") == 1


# =================================================================================================== thresholds
def test_threshold_band_cycles_by_date_and_slot(db) -> None:
    seed(db, utc(2026, 12, 18, 16))
    roll(db, utc(2026, 12, 18, 16))
    roll(db, utc(2026, 12, 18, 18))  # both roll to Dec 19
    bands = {(q.code, q.target_date): q.band for q in questions(db)}
    # (ordinal + slot) % 3 over ("mid", "high", "low"); Dec 18 ordinal ≡ 0 (mod 3)
    assert DEC18.toordinal() % 3 == 0
    assert bands == {("D1", DEC18): "mid", ("D2", DEC18): "high", ("D1", DEC19): "high", ("D2", DEC19): "low"}
    for (code, day), band in bands.items():
        assert band == band_for(day, 0 if code == "D1" else 1)


def test_threshold_is_the_valid_t_closest_to_the_band_target(db) -> None:
    now = utc(2026, 12, 18, 16)
    seed(db, now)
    roll(db, now)
    for q in questions(db):
        with session_scope(db) as session:
            inputs = usable_inputs(session, q.station, q.target_date, now)
        members = inputs.ensemble_members()

        def p_of(t: int, x=inputs.nbm.value_f, m=members) -> float:
            return p_ref(x, t, sigma_floor_f=2.5, continuity=0.5, members=m).p_ref

        pick = pick_threshold(inputs.nbm.value_f, q.band, p_of)
        snap = snapshots(db, q.id)[0]
        assert q.threshold_f == pick.threshold_f and snap.p_ref == pytest.approx(pick.p_ref)
        assert 0.15 <= snap.p_ref <= 0.85
        for option in pick.options:
            if option.valid:
                assert abs(snap.p_ref - BAND_TARGETS[q.band]) <= abs(option.p_ref - BAND_TARGETS[q.band]) + 1e-12


def test_snapshot_v1_records_the_reference_inputs(db) -> None:
    now = utc(2026, 12, 18, 16)
    seed(db, now)
    roll(db, now)
    d1 = open_by_code(db)["D1"]
    snap = snapshots(db, d1.id)[0]
    assert (snap.version, snap.created_at, snap.nbm_value_f, snap.nbm_model) == (1, now, 45.6, om.NBM_MODEL)
    assert snap.nbm_run_utc == utc(2026, 12, 18, 14) and snap.nbm_fetched_at == now
    assert snap.nbm_argmax_utc == utc(2026, 12, 18, 20)  # 15:00 ET
    assert (snap.ens_families, snap.members_used, snap.m_raw, snap.method) == ("ECMWF+GEFS", 82, 82, "members")
    assert snap.ens_cycles == {"ECMWF": utc(2026, 12, 18, 10).isoformat(), "GEFS": utc(2026, 12, 18, 10).isoformat()}
    assert snap.k_raw == 14 and snap.p_raw == pytest.approx(14 / 82)  # raw sims stay untouched
    assert snap.sigma_floor == 2.5 and snap.sigma_a is not None and snap.inter_model_gap_f is not None
    assert set(snap.raw_payload_ids) == {"nbm", "ens_ECMWF", "ens_GEFS"} and len(snap.input_hash) == 64


# =================================================================================================== fail closed
def test_no_weather_data_opens_nothing_and_explains_why(db) -> None:
    report = roll(db, utc(2026, 12, 18, 16))
    assert questions(db) == [] and set(report.paused) == {"D1", "D2", "H1"}
    assert "no usable NBM maximum for today" in report.paused_text()
    assert "NBM: no NBM forecast fetched yet" in report.paused_text()
    assert "observation: no routine observation stored yet" in report.paused["H1"]


def test_stale_nbm_opens_nothing(db) -> None:
    seed(db, utc(2026, 12, 18, 12))
    report = roll(db, utc(2026, 12, 18, 18, 1))  # NBM fetched 6:01 ago (limit 3 h), families still fresh
    assert questions(db) == [] and "NBM: last fetched 6:01 ago" in report.paused_text()


def test_no_usable_ensemble_family_opens_nothing(db) -> None:
    at = utc(2026, 12, 18, 16)
    with session_scope(db) as session:
        for station in ("KNYC", "KMDW"):
            seed_nbm(session, station, at)
            seed_family(session, station, "ECMWF", at - timedelta(hours=7))  # fetched 7 h ago (limit 6 h)
    report = roll(db, at)
    assert questions(db) == []
    assert "forecast inputs for 2026-12-18 are not usable" in report.paused_text()
    assert "GEFS: not fetched yet" in report.paused_text() and "ECMWF: last fetched 7:00 ago" in report.paused_text()


def test_one_usable_family_opens_a_labeled_single_family_snapshot(db) -> None:
    at = utc(2026, 12, 18, 16)
    with session_scope(db) as session:
        seed_weather(session, "KNYC", at, families=("GEFS",))
        seed_weather(session, "KMDW", at, families=("ECMWF",))
    roll(db, at)
    opened = open_by_code(db)
    gefs, ecmwf = snapshots(db, opened["D1"].id)[0], snapshots(db, opened["D2"].id)[0]
    assert (gefs.ens_families, gefs.members_used, gefs.m_raw) == ("GEFS", 31, 31)
    assert set(gefs.ens_cycles) == {"GEFS"} and "ens_ECMWF" not in gefs.raw_payload_ids
    assert gefs.inter_model_gap_f is None
    assert (ecmwf.ens_families, ecmwf.members_used) == ("ECMWF", 51)
    with session_scope(db) as session:
        player = add_player(session)
        question = session.get(Question, opened["D1"].id)
        result = play.lock(session, player=player, question=question, p=0.5, lock_ts=at + timedelta(minutes=1))
        shown = play.reveal(session, session.get(play.Forecast, result.forecast_id))
    assert shown.hidden.raw.m == 31 and shown.hidden.raw.family_note == "GEFS only"


def test_no_valid_threshold_opens_nothing(db) -> None:
    # 30 identical GEFS members and one far outlier: P_ref jumps from 100% to 3% between neighbouring T's
    at = utc(2026, 12, 18, 16)

    def broken(column: str, _t: str, _v: float) -> float:
        return 95.0 if column == "temperature_2m_member01" else 45.0

    with session_scope(db) as session:
        seed_nbm(session, "KNYC", at)
        seed_family(session, "KNYC", "GEFS", at, member_transform=broken)
        seed_weather(session, "KMDW", at)
    report = roll(db, at)
    assert "D1" in report.paused and "D2" not in report.paused
    assert "no threshold with a baseline in [15%, 85%]" in report.paused["D1"][0]
    assert {q.code for q in questions(db)} == {"D2"}


def test_unknown_station_fails_closed(db) -> None:
    question, reasons = None, []
    with session_scope(db) as session:
        question, reasons = slate.open_daily_question(session, "D1", "KXYZ", utc(2026, 12, 18, 16))
    assert question is None and reasons == ["KXYZ: not a verified station"]


def test_gfs_seamless_fallback_is_recorded_and_never_called_nbm(db) -> None:
    at = utc(2026, 12, 18, 16)
    with session_scope(db) as session:
        seed_weather(session, "KNYC", at, nbm_model=om.NBM_FALLBACK_MODEL)
        seed_weather(session, "KMDW", at)
    roll(db, at)
    d1 = open_by_code(db)["D1"]
    snap = snapshots(db, d1.id)[0]
    assert snap.nbm_model == "gfs_seamless" and snap.nbm_run_utc is None
    with session_scope(db) as session:
        shown = play.prompt(session, session.get(Question, d1.id), None, at)
    assert shown.anchor_name == "GFS"


# ============================================================================================= snapshot refresh
def test_unchanged_inputs_write_no_new_snapshot(db) -> None:
    at = utc(2026, 12, 18, 14)
    seed(db, at)
    roll(db, at)
    seed(db, at + timedelta(minutes=20))  # same values fetched again (new payload ids, same data)
    report = refresh(db, at + timedelta(minutes=20))
    assert report.new_snapshots == []
    assert all(len(snapshots(db, q.id)) == 1 for q in questions(db))


def test_new_nbm_run_writes_the_next_version_for_the_same_threshold(db) -> None:
    at = utc(2026, 12, 18, 14)
    seed(db, at)
    roll(db, at)
    d1 = open_by_code(db)["D1"]
    later = at + timedelta(hours=1)
    with session_scope(db) as session:
        seed_nbm(session, "KNYC", later, transform=shift(2.0))  # the 15Z run is 2 °F warmer
    report = refresh(db, later)
    assert report.new_snapshots == [d1.id]
    v1, v2 = snapshots(db, d1.id)
    assert (v2.version, v2.created_at, v2.nbm_value_f) == (2, later, pytest.approx(47.6))
    assert v2.nbm_run_utc == utc(2026, 12, 18, 13) and v2.p_ref > v1.p_ref
    assert open_by_code(db)["D1"].threshold_f == d1.threshold_f  # T fixed at opening (§5.4)
    assert v2.input_hash != v1.input_hash


def test_open_question_keeps_its_last_snapshot_while_inputs_are_unusable(db) -> None:
    at = utc(2026, 12, 17, 18)
    seed(db, at)
    roll(db, at)
    later = at + timedelta(hours=4)  # NBM is 4 h old now
    report = refresh(db, later)
    d1 = open_by_code(db)["D1"]
    assert d1.status == "open" and len(snapshots(db, d1.id)) == 1
    assert d1.id in report.kept and any("NBM: last fetched 4:00 ago" in r for r in report.kept[d1.id])
    # the daily questions stay open and playable on their last snapshot (H1 never had an observation here)
    assert set(report.paused) == {"H1"}


# =========================================================================================================== jobs
def _ctx(factory, clock) -> JobContext:
    settings = Settings(_env_file=None, database_url="sqlite://")
    lease = LeaderLease(factory.kw["bind"], "test")
    lease.heartbeat(clock())
    return JobContext(factory.kw["bind"], factory, settings, lease, clock=clock)


def _job(name: str, ctx: JobContext) -> str:
    async def main() -> str:
        try:
            return await run_job(tasks.REGISTRY.get(name), ctx)
        finally:
            await ctx.aclose()

    return asyncio.run(main())


def _last_run(factory, job: str) -> JobRun:
    with session_scope(factory) as session:
        return session.scalars(select(JobRun).where(JobRun.job == job).order_by(JobRun.id.desc())).first()


def test_refresh_forecasts_opens_the_slate_from_fixtures_and_triggers_the_model_hook(db, monkeypatch) -> None:
    hooked: list[list[int]] = []

    async def hook(ctx, ids):
        hooked.append(list(ids))

    monkeypatch.setattr(tasks, "trigger_refresh_models", hook)
    fake, clock = FakeOpenMeteo(), FakeClock()  # 14:38Z Dec 17 = 09:38 ET / 08:38 CT
    with fake.mock():
        assert _job("refresh_forecasts", _ctx(db, clock)) == "ok"
    opened = open_by_code(db)
    assert {code: q.target_date for code, q in opened.items()} == {"D1": DEC17, "D2": DEC17}
    snap = snapshots(db, opened["D1"].id)[0]
    assert snap.created_at == SPIKE_TIME and snap.members_used == 82 and snap.nbm_value_f == 43.1
    assert snap.nbm_run_utc == utc(2026, 12, 17, 12)
    assert sorted(hooked[0]) == sorted(q.id for q in opened.values())

    # 20 minutes later nothing new upstream: no fetch, no snapshot, no hook call
    clock.advance(minutes=20)
    hooked.clear()
    with fake.mock():
        assert _job("refresh_forecasts", _ctx(db, clock)) == "ok"
    assert hooked == [[]]  # the hook runs every time; with no new snapshot it gets no question ids
    assert all(len(snapshots(db, q.id)) == 1 for q in questions(db))


def test_end_to_end_job_prompt_lock_reveal_on_recorded_data(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    with fake.mock():
        assert _job("refresh_forecasts", _ctx(db, clock)) == "ok"
    with session_scope(db) as session:
        player = add_player(session, channel="sms")
        step = play.next_step(session, player, clock.now + timedelta(minutes=1))
        assert (step.prompt.code, step.prompt.station_label, step.prompt.nbm_value_f) == ("D1", "Central Park", 43.1)
        question = session.get(Question, step.prompt.question_id)
        snap = slate.latest_snapshot(session, question.id)
        result = play.lock(session, player=player, question=question, p=0.35, lock_ts=clock.now + timedelta(minutes=2),
                           prompt_snapshot_id=player.prompt_snapshot_id)
        shown = play.reveal(session, session.get(play.Forecast, result.forecast_id))
    assert result.ok and shown.p == 0.35 and shown.hidden.p_ref == snap.p_ref
    assert 0.15 <= shown.hidden.p_ref <= 0.85
    assert (shown.hidden.raw.m, shown.hidden.raw.k, shown.hidden.raw.family_note) == (82, snap.k_raw, None)
    assert shown.facts.nbm_run_utc == utc(2026, 12, 17, 12) and shown.facts.prompt_nbm_value_f is None
    assert shown.hidden.models == () and shown.hidden.crowd is None  # no models configured, nobody else yet


def test_refresh_forecasts_fails_on_a_source_error_but_still_refreshes_the_slate(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    fake.fail["ensemble:ecmwf_ifs025"] = 503
    with fake.mock():
        assert _job("refresh_forecasts", _ctx(db, clock)) == "failed"
    run = _last_run(db, "refresh_forecasts")
    assert run.ok is False and "WeatherRefreshError" in run.error and "ECMWF: HTTP 503" in run.error
    opened = open_by_code(db)
    assert set(opened) == {"D1", "D2"}  # GEFS alone is enough (labeled)
    assert snapshots(db, opened["D1"].id)[0].ens_families == "GEFS"


def test_roll_slate_fails_while_paused_and_recovers(db) -> None:
    clock = FakeClock(utc(2026, 12, 18, 16))
    assert _job("roll_slate", _ctx(db, clock)) == "failed"
    run = _last_run(db, "roll_slate")
    assert "SlatePaused" in run.error and "D1:" in run.error and "D2:" in run.error and "H1:" in run.error
    seed(db, clock.now)
    with session_scope(db) as session:
        seed_obs(session, clock.now)
    clock.advance(minutes=5)
    assert _job("roll_slate", _ctx(db, clock)) == "ok"
    assert set(open_by_code(db)) == {"D1", "D2", "H1"}
    assert _last_run(db, "roll_slate").consecutive_failures == 0


def test_jobs_are_registered_with_their_intervals() -> None:
    assert tasks.REGISTRY.get("refresh_forecasts").every == timedelta(minutes=20)
    assert tasks.REGISTRY.get("refresh_forecasts").start_after == timedelta(seconds=30)
    assert tasks.REGISTRY.get("roll_slate").every == timedelta(minutes=5)
    assert tasks.REGISTRY.get("roll_slate").leader_only and tasks.REGISTRY.get("refresh_forecasts").leader_only


def test_start_after_schedules_the_first_run_early(db) -> None:
    clock = FakeClock(utc(2026, 12, 18, 16))
    registry = JobRegistry()
    registry.add(JobSpec("soon", lambda c: None, timedelta(minutes=20), start_after=timedelta(seconds=30)))
    registry.add(JobSpec("later", lambda c: None, timedelta(minutes=5)))
    scheduler = build_scheduler(registry, _ctx(db, clock))
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert jobs["soon"].next_run_time == clock.now + timedelta(seconds=30)
    with pytest.raises(ValueError):
        registry.add(JobSpec("bad", lambda c: None, timedelta(minutes=5), start_after=timedelta(seconds=-1)))


def test_slate_transaction_serializes_concurrent_rolls(db) -> None:
    import threading

    seed(db, utc(2026, 12, 18, 16))
    barrier = threading.Barrier(4)

    def worker() -> None:
        barrier.wait()
        roll(db, utc(2026, 12, 18, 16, 1))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(q.code for q in questions(db)) == ["D1", "D2"]
    with session_scope(db) as session:
        assert session.scalar(select(func.count()).select_from(ForecastSnapshot)) == 2


def test_open_round_order_and_dates_helpers() -> None:
    assert play.ROUND_ORDER == ("H1", "D1", "D2")
    assert slate.round_half_up(40.5) == 41 and slate.round_half_up(40.49) == 40 and round(40.5) == 40
    assert isinstance(DEC19, date) and isinstance(SPIKE_TIME, datetime)

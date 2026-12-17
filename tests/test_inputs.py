"""T06 forecast inputs: per-run/per-cycle fetching, freshness rules (SPEC §5.2) and `usable_inputs`, offline on the
T01 fixtures through a fake Open-Meteo (`tests/weather_fakes.py`)."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.channels.formatting import nbm_run_label
from app.config import Settings
from app.data import inputs as wi
from app.data import openmeteo as om
from app.data.freshness import FetchState, all_states, load_state, openmeteo_usage, save_state
from app.data.inputs import refresh_inputs, should_fetch_family, should_fetch_nbm, usable_inputs
from app.db import session_scope
from app.jobs.scheduler import JobContext, LeaderLease
from app.models import RawPayload
from tests.weather_fakes import SPIKE_TIME, FakeClock, FakeOpenMeteo, load_fixture, make_factory, no_sleep, run_async

NBM_INIT = datetime(2026, 12, 17, 12, tzinfo=UTC)  # meta_ncep_nbm_conus.json
ECMWF_CYCLE = datetime(2026, 12, 17, 0, tzinfo=UTC)  # meta_ecmwf_ifs025_ensemble.json
GEFS_CYCLE = datetime(2026, 12, 17, 6, tzinfo=UTC)  # meta_ncep_gefs025.json
DEC17, DEC18, DEC19 = date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 19)


@pytest.fixture
def db(tmp_path):
    engine, factory = make_factory(tmp_path)
    yield factory
    engine.dispose()


def refresh(factory, fake: FakeOpenMeteo, clock: FakeClock, **kwargs):
    with fake.mock():
        return run_async(lambda client: refresh_inputs(client, factory, clock=clock, sleep=no_sleep, **kwargs))


def inputs_at(factory, station, target, now):
    with session_scope(factory) as session:
        return usable_inputs(session, station, target, now)


def meta(domain: str, init: datetime, available: datetime) -> dict:
    return {"last_run_initialisation_time": int(init.timestamp()),
            "last_run_availability_time": int(available.timestamp()),
            "last_run_modification_time": int(available.timestamp()),
            "temporal_resolution_seconds": 3600, "update_interval_seconds": 3600}


# ============================================================================================== end-to-end refresh
def test_first_refresh_fetches_everything_and_stores_it(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    report = refresh(db, fake, clock)
    assert report.ok, report.errors
    assert report.new_data == {"KNYC", "KMDW"}
    assert fake.count("forecast") == 2 and fake.count("ensemble") == 4
    assert fake.count("meta", "ncep_nbm_conus") == 3  # once up front, then after each station's NBM fetch (D-011)
    with session_scope(db) as session:
        nbm = load_state(session, "nbm", "KNYC")
        assert nbm.model == om.NBM_MODEL and nbm.run_utc == NBM_INIT and nbm.fetched_at == SPIKE_TIME
        ecmwf, gefs = load_state(session, "ens_ECMWF", "KMDW"), load_state(session, "ens_GEFS", "KMDW")
        assert (ecmwf.run_utc, ecmwf.members) == (ECMWF_CYCLE, 51)
        assert (gefs.run_utc, gefs.members) == (GEFS_CYCLE, 31)
        # every response is stored, and each state points at the payload it was parsed from
        assert session.scalar(select(func.count()).select_from(RawPayload)) == 2 + 4 + 5
        raw = session.get(RawPayload, nbm.raw_payload_id)
        assert raw.source == "openmeteo_forecast" and "models=ncep_nbm_conus" in raw.url and raw.http_status == 200
        assert len(all_states(session)) == 6
        usage = openmeteo_usage(session, DEC17)
    assert usage["calls"] == 11
    assert usage["weight"] == pytest.approx(2 * 1.0 + 2 * 5.1 + 2 * 3.1)  # X-RateLimit-Cost; meta.json is free
    assert usage["by_kind"]["meta"] == {"calls": 5, "weight": 0.0}


def test_refreshed_inputs_match_the_fixtures(db) -> None:
    refresh(db, FakeOpenMeteo(), FakeClock())
    knyc = inputs_at(db, "KNYC", DEC18, SPIKE_TIME + timedelta(minutes=5))
    assert knyc.usable and knyc.ens_families == "ECMWF+GEFS" and knyc.members_used == 82
    assert knyc.nbm.value_f == 45.6 and knyc.nbm.run_utc == NBM_INIT and not knyc.nbm.is_fallback
    assert knyc.nbm.argmax_local.hour == 15 and knyc.nbm.argmax_utc == datetime(2026, 12, 18, 20, tzinfo=UTC)
    members = knyc.ensemble_members()
    assert (len(members.ecmwf), len(members.gefs)) == (51, 31)
    ens = om.parse_ensemble(load_fixture("openmeteo/ensemble_gfs025_KNYC.json"), tz="America/New_York",
                            families=[om.GEFS])
    assert members.gefs == ens.daily_max_members(DEC18)["GEFS"]
    assert knyc.ens_cycles == {"ECMWF": ECMWF_CYCLE.isoformat(), "GEFS": GEFS_CYCLE.isoformat()}
    assert knyc.ens_fetched_at == SPIKE_TIME and set(knyc.raw_payload_ids) == {"nbm", "ens_ECMWF", "ens_GEFS"}
    assert knyc.reasons == []
    assert nbm_run_label(knyc.nbm.run_utc, knyc.nbm.fetched_at) == "run 12Z"
    kmdw = inputs_at(db, "KMDW", DEC17, SPIKE_TIME)
    assert kmdw.usable and kmdw.nbm.value_f == 37.5 and kmdw.nbm.argmax_local.hour == 14


def test_h1_target_uses_the_hourly_value_and_members_at_that_hour(db) -> None:
    refresh(db, FakeOpenMeteo(), FakeClock())
    target = datetime(2026, 12, 18, 20, tzinfo=UTC)  # 3 PM ET
    knyc = inputs_at(db, "KNYC", target, SPIKE_TIME)
    nbm = om.parse_forecast(load_fixture("openmeteo/nbm_KNYC.json"), tz="America/New_York", model=om.NBM_MODEL)
    assert knyc.usable and knyc.nbm.value_f == nbm.value_at(target) and knyc.nbm.argmax_utc is None
    assert knyc.members_used == 82
    off_grid = inputs_at(db, "KNYC", datetime(2026, 12, 21, 20, tzinfo=UTC), SPIKE_TIME)
    assert not off_grid.usable and "does not cover" in off_grid.nbm_reason


def test_second_refresh_is_cached_per_run_and_cycle(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    refresh(db, fake, clock)
    fake.calls.clear()
    clock.advance(minutes=20)
    report = refresh(db, fake, clock)
    assert report.ok and report.new_data == set()
    assert fake.count("forecast") == 0 and fake.count("ensemble") == 0 and fake.count("meta") == 3
    assert any("already stored" in s for s in report.skipped)


def test_new_nbm_run_refetches_nbm_only(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    refresh(db, fake, clock)
    fake.calls.clear()
    clock.now = datetime(2026, 12, 17, 15, 40, tzinfo=UTC)
    fake.metas["ncep_nbm_conus"] = meta("ncep_nbm_conus", NBM_INIT + timedelta(hours=1),
                                        datetime(2026, 12, 17, 14, 20, tzinfo=UTC))
    report = refresh(db, fake, clock)
    assert fake.count("forecast") == 2 and fake.count("ensemble") == 0
    with session_scope(db) as session:
        assert load_state(session, "nbm", "KNYC").run_utc == NBM_INIT + timedelta(hours=1)
    assert report.new_data == {"KNYC", "KMDW"}


def test_unsettled_new_run_waits_then_labels(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    refresh(db, fake, clock)
    clock.now = datetime(2026, 12, 17, 15, 25, tzinfo=UTC)
    fake.metas["ncep_nbm_conus"] = meta("ncep_nbm_conus", NBM_INIT + timedelta(hours=1),
                                        datetime(2026, 12, 17, 15, 20, tzinfo=UTC))  # 5 min ago: not settled
    fake.calls.clear()
    refresh(db, fake, clock)
    assert fake.count("forecast") == 0  # fetched < 1 h ago and the new run isn't settled: wait
    clock.advance(minutes=20)
    refresh(db, fake, clock)
    assert fake.count("forecast") == 2
    with session_scope(db) as session:
        assert load_state(session, "nbm", "KNYC").run_utc == NBM_INIT + timedelta(hours=1)


def test_meta_changing_during_the_fetch_drops_the_label(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    before = fake.metas["ncep_nbm_conus"]
    after = meta("ncep_nbm_conus", NBM_INIT + timedelta(hours=1), SPIKE_TIME)
    sequence = iter([before, after, after])

    original = fake.__call__

    def switching(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/data/ncep_nbm_conus/static/meta.json":
            fake.metas["ncep_nbm_conus"] = next(sequence, after)
        return original(request)

    with fake.mock() as router:
        router.routes.clear()
        router.route(host__regex=r"(api|ensemble-api)\.open-meteo\.com").mock(side_effect=switching)
        run_async(lambda client: refresh_inputs(client, db, clock=clock, sleep=no_sleep, stations=("KNYC",)))
    with session_scope(db) as session:
        state = load_state(session, "nbm", "KNYC")
    assert state.run_utc is None  # before/after reads disagree → "latest (fetched …)" (D-011)
    assert nbm_run_label(state.run_utc, state.fetched_at) == "latest (fetched 14:38Z)"


# ============================================================================================ freshness (card)
def test_stale_ecmwf_falls_back_to_gefs_only(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    refresh(db, fake, clock)
    # ECMWF stops answering; NBM and GEFS keep refreshing for 7 h
    fake.fail["ensemble:ecmwf_ifs025"] = 503
    for _ in range(7):
        clock.advance(hours=1)
        fake.metas["ncep_gefs025"] = meta("ncep_gefs025", clock.now - timedelta(hours=6), clock.now - timedelta(hours=1))
        fake.metas["ncep_nbm_conus"] = meta("ncep_nbm_conus", clock.now - timedelta(hours=2),
                                            clock.now - timedelta(minutes=40))
        report = refresh(db, fake, clock)
    assert any("ECMWF: HTTP 503" in e for e in report.errors)
    knyc = inputs_at(db, "KNYC", DEC18, clock.now)
    assert knyc.usable and knyc.ens_families == "GEFS" and knyc.members_used == 31
    assert knyc.ensemble_members().ecmwf == () and len(knyc.ensemble_members().gefs) == 31
    assert set(knyc.ens_cycles) == {"GEFS"} and "ens_ECMWF" not in knyc.raw_payload_ids
    assert any(r.startswith("ECMWF: last fetched 7:00 ago") for r in knyc.reasons)


def test_both_families_stale_means_unusable(db) -> None:
    refresh(db, FakeOpenMeteo(), FakeClock())
    later = SPIKE_TIME + timedelta(hours=6, minutes=1)
    knyc = inputs_at(db, "KNYC", DEC18, later)
    assert not knyc.usable and knyc.ens_families == "NONE" and knyc.members_used == 0
    assert knyc.nbm is None  # NBM is 6 h old too (limit 3 h)
    assert len(knyc.reasons) == 3


def test_freshness_limits_are_inclusive(db) -> None:
    refresh(db, FakeOpenMeteo(), FakeClock())
    at_3h = inputs_at(db, "KNYC", DEC18, SPIKE_TIME + timedelta(hours=3))
    assert at_3h.nbm is not None
    assert inputs_at(db, "KNYC", DEC18, SPIKE_TIME + timedelta(hours=3, seconds=1)).nbm is None
    at_6h = inputs_at(db, "KNYC", DEC18, SPIKE_TIME + timedelta(hours=6))
    assert at_6h.ens_families == "ECMWF+GEFS"


def test_old_cycle_makes_a_family_unusable(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    fake.metas["ecmwf_ifs025_ensemble"] = meta("ecmwf_ifs025_ensemble", SPIKE_TIME - timedelta(hours=24, minutes=1),
                                               SPIKE_TIME - timedelta(hours=12))
    refresh(db, fake, clock)
    knyc = inputs_at(db, "KNYC", DEC18, SPIKE_TIME)
    assert knyc.ens_families == "GEFS"
    assert any("ECMWF: cycle 16 14Z is 24:01 old" in r for r in knyc.reasons)


def test_meta_json_frozen_keeps_nbm_usable_with_fetch_label(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    refresh(db, fake, clock)
    # meta.json stops advancing: the 12Z run is 5 h old at 17:00Z
    clock.now = datetime(2026, 12, 17, 17, 0, tzinfo=UTC)
    fake.calls.clear()
    report = refresh(db, fake, clock)
    assert fake.count("forecast") == 2, report.skipped  # fetched on time even though meta.json didn't move
    knyc = inputs_at(db, "KNYC", DEC18, clock.now)
    assert knyc.usable and knyc.nbm.run_utc is None and knyc.nbm.fetched_at == clock.now
    assert nbm_run_label(knyc.nbm.run_utc, knyc.nbm.fetched_at) == "latest (fetched 17:00Z)"
    # and nothing more is fetched within the hour
    fake.calls.clear()
    clock.advance(minutes=20)
    refresh(db, fake, clock)
    assert fake.count("forecast") == 0


def test_meta_json_down_never_pauses(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    for domain in ("ncep_nbm_conus", "ecmwf_ifs025_ensemble", "ncep_gefs025"):
        fake.fail[f"meta:{domain}"] = 500
    report = refresh(db, fake, clock)
    assert report.ok and len(report.warnings) >= 3  # meta.json trouble is a warning, never an error
    knyc = inputs_at(db, "KNYC", DEC18, SPIKE_TIME)
    assert knyc.usable and knyc.ens_families == "ECMWF+GEFS"
    assert knyc.nbm.run_utc is None and knyc.ens_cycles == {"ECMWF": None, "GEFS": None}


def test_nbm_down_uses_gfs_seamless_fallback_when_nothing_fresher(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    fake.fail["forecast:ncep_nbm_conus"] = 502
    report = refresh(db, fake, clock, stations=("KNYC",))
    assert any("using gfs_seamless" in w for w in report.warnings)
    knyc = inputs_at(db, "KNYC", DEC18, SPIKE_TIME)
    gfs = om.parse_forecast(load_fixture("openmeteo/fallback_gfs_seamless_KNYC.json"), tz="America/New_York",
                            model=om.NBM_FALLBACK_MODEL)
    assert knyc.usable and knyc.nbm.is_fallback and knyc.nbm.value_f == gfs.daily_max(DEC18)
    assert knyc.nbm.run_utc is None
    # NBM is tried again on the next run and replaces the fallback
    del fake.fail["forecast:ncep_nbm_conus"]
    clock.advance(minutes=20)
    refresh(db, fake, clock, stations=("KNYC",))
    assert not inputs_at(db, "KNYC", DEC18, clock.now).nbm.is_fallback


def test_nbm_failure_keeps_recent_nbm_instead_of_fallback(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    refresh(db, fake, clock, stations=("KNYC",))
    fake.fail["forecast:ncep_nbm_conus"] = 500
    clock.now = datetime(2026, 12, 17, 15, 40, tzinfo=UTC)
    fake.metas["ncep_nbm_conus"] = meta("ncep_nbm_conus", NBM_INIT + timedelta(hours=1),
                                        datetime(2026, 12, 17, 14, 20, tzinfo=UTC))
    fake.calls.clear()
    report = refresh(db, fake, clock, stations=("KNYC",))
    assert not report.ok and fake.count("forecast", "KNYC:gfs_seamless") == 0
    knyc = inputs_at(db, "KNYC", DEC18, clock.now)
    assert knyc.usable and knyc.nbm.model == om.NBM_MODEL and knyc.nbm.run_utc == NBM_INIT


def test_incomplete_family_payload_is_not_a_successful_fetch(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    fake.ensemble_drop["ecmwf_ifs025"] = 6  # 45 of 51 columns < 46
    report = refresh(db, fake, clock, stations=("KNYC",))
    assert any("45 of 51 member columns (need 46)" in e for e in report.errors)
    with session_scope(db) as session:
        assert load_state(session, "ens_ECMWF", "KNYC") is None
    knyc = inputs_at(db, "KNYC", DEC18, SPIKE_TIME)
    assert knyc.ens_families == "GEFS"


def test_ninety_percent_of_members_is_enough(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    fake.ensemble_drop["ecmwf_ifs025"] = 5  # 46 of 51
    fake.ensemble_drop["gfs025"] = 3  # 28 of 31
    assert refresh(db, fake, clock, stations=("KNYC",)).ok
    knyc = inputs_at(db, "KNYC", DEC18, SPIKE_TIME)
    assert knyc.ens_families == "ECMWF+GEFS" and knyc.members_used == 46 + 28


def test_network_failure_after_retries_is_reported_not_raised(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock()
    fake.fail["ensemble:gfs025"] = httpx.ConnectTimeout("slow")
    report = refresh(db, fake, clock, stations=("KNYC",))
    assert fake.count("ensemble", "KNYC:gfs025") == 3  # 1 try + 2 retries
    assert any("GEFS" in e and "ConnectTimeout" in e for e in report.errors)
    assert inputs_at(db, "KNYC", DEC18, SPIKE_TIME).ens_families == "ECMWF"


def test_point_in_time_never_uses_data_fetched_later(db) -> None:
    refresh(db, FakeOpenMeteo(), FakeClock())
    earlier = inputs_at(db, "KNYC", DEC18, SPIKE_TIME - timedelta(minutes=1))
    assert not earlier.usable and "after the check time" in earlier.nbm_reason


def test_unreadable_stored_payload_fails_closed(db) -> None:
    refresh(db, FakeOpenMeteo(), FakeClock(), stations=("KNYC",))
    with session_scope(db) as session:
        state = load_state(session, "ens_GEFS", "KNYC")
        session.get(RawPayload, state.raw_payload_id).body = "not json"
    knyc = inputs_at(db, "KNYC", DEC18, SPIKE_TIME)
    assert knyc.ens_families == "ECMWF" and "GEFS: stored payload unreadable" in knyc.reasons


def test_no_data_at_all_is_unusable_with_reasons(db) -> None:
    knyc = inputs_at(db, "KNYC", DEC18, SPIKE_TIME)
    assert not knyc.usable and knyc.nbm is None and knyc.ens_families == "NONE"
    assert knyc.reasons == ["NBM: no NBM forecast fetched yet", "ECMWF: not fetched yet", "GEFS: not fetched yet"]


# ======================================================================================== fetch decision tables
def _state(source="nbm", fetched=SPIKE_TIME, model=om.NBM_MODEL, run=NBM_INIT) -> FetchState:
    return FetchState(source, "KNYC", fetched, 1, model=model, run_utc=run)


NBM_META = om.ModelMeta("ncep_nbm_conus", NBM_INIT, datetime(2026, 12, 17, 13, 19, tzinfo=UTC))


@pytest.mark.parametrize(("state", "meta_", "now", "fetch"), [
    (None, NBM_META, SPIKE_TIME, True),
    (_state(), NBM_META, SPIKE_TIME, False),  # same settled run
    (_state(run=None), NBM_META, SPIKE_TIME, True),  # last fetch unlabeled, run now settled
    (_state(model=om.NBM_FALLBACK_MODEL, run=None), NBM_META, SPIKE_TIME, True),  # retry NBM after fallback
    (_state(), None, SPIKE_TIME + timedelta(minutes=59), False),  # meta down, fetched < 1 h ago
    (_state(), None, SPIKE_TIME + timedelta(hours=1), True),  # meta down: hourly
    (_state(), NBM_META, datetime(2026, 12, 17, 15, 0, tzinfo=UTC), False),  # run 3 h old (stalled), fetched 0:22 ago
    (_state(), NBM_META, datetime(2026, 12, 17, 15, 40, tzinfo=UTC), True),  # stalled and fetched ≥ 1 h ago
    (_state(fetched=datetime(2026, 12, 17, 14, 30, tzinfo=UTC)), NBM_META,
     datetime(2026, 12, 17, 14, 59, tzinfo=UTC), False),
])
def test_should_fetch_nbm(state, meta_, now, fetch) -> None:
    assert should_fetch_nbm(state, meta_, now).fetch is fetch


GEFS_META = om.ModelMeta("ncep_gefs025", GEFS_CYCLE, datetime(2026, 12, 17, 11, 48, tzinfo=UTC))


@pytest.mark.parametrize(("state", "meta_", "now", "fetch"), [
    (None, GEFS_META, SPIKE_TIME, True),
    (_state("ens_GEFS", run=GEFS_CYCLE), GEFS_META, SPIKE_TIME, False),  # cached per cycle
    (_state("ens_GEFS", run=GEFS_CYCLE - timedelta(hours=6)), GEFS_META, SPIKE_TIME, True),  # new cycle
    (_state("ens_GEFS", run=GEFS_CYCLE), GEFS_META, SPIKE_TIME + timedelta(hours=3), True),  # 3 h old
    (_state("ens_GEFS", run=GEFS_CYCLE), None, SPIKE_TIME + timedelta(minutes=59), False),
    (_state("ens_GEFS", run=GEFS_CYCLE), None, SPIKE_TIME + timedelta(hours=1), True),
    (_state("ens_GEFS", run=GEFS_CYCLE - timedelta(hours=6)),
     om.ModelMeta("ncep_gefs025", GEFS_CYCLE, SPIKE_TIME - timedelta(minutes=5)), SPIKE_TIME, False),  # unsettled
])
def test_should_fetch_family(state, meta_, now, fetch) -> None:
    assert should_fetch_family(state, meta_, now).fetch is fetch


# ============================================================================================ state + counter
def test_fetch_state_round_trip_and_bad_records(db) -> None:
    state = FetchState("ens_GEFS", "KNYC", SPIKE_TIME, 7, model="gfs025", run_utc=GEFS_CYCLE, members=31)
    assert FetchState.from_json(state.to_json()) == state
    with session_scope(db) as session:
        save_state(session, state, SPIKE_TIME)
        save_state(session, FetchState("ens_GEFS", "KNYC", SPIKE_TIME, 8), SPIKE_TIME)  # replaces
        assert load_state(session, "ens_GEFS", "KNYC").raw_payload_id == 8
        assert load_state(session, "ens_GEFS", "KMDW") is None
        from app.models import AppKV

        session.add(AppKV(key="weather_state:nbm:KNYC", value={"source": "nbm"}, updated_at=SPIKE_TIME))
        session.flush()
        assert load_state(session, "nbm", "KNYC") is None  # unreadable → treated as never fetched


def test_openmeteo_counter_is_per_utc_day(db) -> None:
    fake, clock = FakeOpenMeteo(), FakeClock(datetime(2026, 12, 17, 23, 50, tzinfo=UTC))
    fake.metas["ncep_nbm_conus"] = meta("ncep_nbm_conus", datetime(2026, 12, 17, 22, tzinfo=UTC),
                                        datetime(2026, 12, 17, 23, 20, tzinfo=UTC))
    refresh(db, fake, clock, stations=("KNYC",))
    clock.now = datetime(2026, 12, 18, 3, 0, tzinfo=UTC)
    refresh(db, fake, clock, stations=("KNYC",))
    with session_scope(db) as session:
        day1, day2 = openmeteo_usage(session, DEC17), openmeteo_usage(session, DEC18)
        none = openmeteo_usage(session, DEC19)
    assert day1["weight"] == pytest.approx(1.0 + 5.1 + 3.1)
    assert day2["by_kind"]["ensemble"]["calls"] == 2 and day2["by_kind"]["forecast"]["calls"] == 1
    assert none == {"calls": 0, "weight": 0.0, "by_kind": {}}


# ====================================================================================== job context HTTP client
def test_job_context_shares_one_http_client_and_closes_it(tmp_path) -> None:
    engine, factory = make_factory(tmp_path)
    settings = Settings(_env_file=None, database_url="sqlite://")
    ctx = JobContext(engine, factory, settings, LeaderLease(engine, "test"))

    async def scenario() -> tuple[bool, bool]:
        first = ctx.http_client()
        same = ctx.http_client() is first
        await ctx.aclose()
        return same, first.is_closed

    assert asyncio.run(scenario()) == (True, True)
    assert ctx.http is None
    asyncio.run(ctx.aclose())  # closing twice is fine
    engine.dispose()


def test_ensemble_family_constants() -> None:
    assert (om.ECMWF.min_members, om.GEFS.min_members) == (46, 28)
    assert om.family_by_label("GEFS") is om.GEFS and wi.family_source(om.ECMWF) == "ens_ECMWF"
    with pytest.raises(KeyError):
        om.family_by_label("ICON")

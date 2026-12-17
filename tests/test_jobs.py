"""T05 job backbone (SPEC §8.1): registry, `job_runs` bookkeeping, failures recorded, process survives, scheduler
wiring and lifespan start/stop with the lease."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from apscheduler.triggers.interval import IntervalTrigger
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.db import init_db, lease_holder, make_engine, make_session_factory
from app.jobs import tasks
from app.jobs.scheduler import (
    FAILED,
    LEASE_NAME,
    OK,
    SKIPPED,
    JobContext,
    JobRegistry,
    JobSpec,
    LeaderLease,
    SchedulerService,
    build_scheduler,
    describe_error,
    run_job,
)
from app.main import create_app
from app.models import JobRun

T0 = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)


class StepClock:
    """Deterministic clock: each call advances one second."""

    def __init__(self, start: datetime) -> None:
        self.current = start - timedelta(seconds=1)

    def __call__(self) -> datetime:
        self.current += timedelta(seconds=1)
        return self.current


@pytest.fixture
def ctx(tmp_path: Path, settings: Settings) -> Iterator[JobContext]:
    engine = make_engine(f"sqlite:///{(tmp_path / 'jobs.db').as_posix()}")
    init_db(engine, now=T0)
    lease = LeaderLease(engine, "me")
    lease.heartbeat(T0)
    yield JobContext(engine, make_session_factory(engine), settings, lease, clock=StepClock(T0))
    engine.dispose()


def _runs(ctx: JobContext, job: str | None = None) -> list[JobRun]:
    with ctx.session_factory() as session:
        query = select(JobRun).order_by(JobRun.id)
        if job is not None:
            query = query.where(JobRun.job == job)
        return list(session.scalars(query))


def _run(spec: JobSpec, ctx: JobContext) -> str:
    return asyncio.run(run_job(spec, ctx))


# ------------------------------------------------------------------------------------------------------ registry
def test_registry_rejects_duplicates_and_bad_intervals() -> None:
    registry = JobRegistry()

    @registry.job("a", every=timedelta(minutes=5))
    def job_a(ctx: JobContext) -> None:
        return None

    assert registry.names() == ["a"] and len(registry) == 1
    assert registry.get("a").func is job_a and registry.get("a").leader_only is True
    with pytest.raises(ValueError):
        registry.add(JobSpec("a", job_a, timedelta(minutes=1)))
    with pytest.raises(ValueError):
        registry.add(JobSpec("b", job_a, timedelta(0)))


def test_app_registry_has_the_lease_heartbeat() -> None:
    spec = tasks.REGISTRY.get("lease_heartbeat")
    assert spec.every == timedelta(seconds=30)
    assert spec.leader_only is False  # every process heartbeats; that's how one becomes leader


def test_lease_heartbeat_job_claims_the_lease(ctx: JobContext) -> None:
    follower = LeaderLease(ctx.engine, "other")
    other_ctx = JobContext(ctx.engine, ctx.session_factory, ctx.settings, follower, clock=StepClock(T0))
    assert _run(tasks.REGISTRY.get("lease_heartbeat"), other_ctx) == OK
    assert not follower.is_leader(T0 + timedelta(seconds=2))
    assert _run(tasks.REGISTRY.get("lease_heartbeat"), ctx) == OK
    assert ctx.lease.is_leader(ctx.now())
    assert lease_holder(ctx.engine, LEASE_NAME, T0 + timedelta(seconds=5)) == "me"


# --------------------------------------------------------------------------------------------------- run_job
def test_successful_job_is_recorded(ctx: JobContext) -> None:
    seen: list[datetime] = []
    assert _run(JobSpec("roll_slate", lambda c: seen.append(c.now()), timedelta(minutes=5)), ctx) == OK
    [run] = _runs(ctx)
    assert (run.job, run.ok, run.error, run.consecutive_failures) == ("roll_slate", True, None, 0)
    assert run.started_at == T0 and run.finished_at == T0 + timedelta(seconds=2)
    assert seen == [T0 + timedelta(seconds=1)]


def test_failure_is_recorded_and_process_survives(ctx: JobContext) -> None:
    def broken(c: JobContext) -> None:
        raise RuntimeError("IEM answered 502")

    spec = JobSpec("settle_daily", broken, timedelta(minutes=15))
    assert _run(spec, ctx) == FAILED  # no exception escapes
    assert _run(spec, ctx) == FAILED
    runs = _runs(ctx)
    assert [r.ok for r in runs] == [False, False]
    assert [r.consecutive_failures for r in runs] == [1, 2]
    assert runs[0].error == "RuntimeError: IEM answered 502"
    assert all(r.finished_at is not None for r in runs)


def test_success_resets_the_failure_streak_per_job(ctx: JobContext) -> None:
    outcomes = iter([ValueError("x"), None, KeyError("y")])

    def flaky(c: JobContext) -> None:
        exc = next(outcomes)
        if exc is not None:
            raise exc

    def always_fails(c: JobContext) -> None:
        raise OSError("down")

    flaky_spec = JobSpec("refresh_forecasts", flaky, timedelta(minutes=20))
    other = JobSpec("refresh_models", always_fails, timedelta(minutes=20))
    results = [_run(flaky_spec, ctx), _run(other, ctx), _run(flaky_spec, ctx), _run(other, ctx),
               _run(flaky_spec, ctx)]
    assert results == [FAILED, FAILED, OK, FAILED, FAILED]
    assert [r.consecutive_failures for r in _runs(ctx, "refresh_forecasts")] == [1, 0, 1]
    assert [r.consecutive_failures for r in _runs(ctx, "refresh_models")] == [1, 2]


def test_async_jobs_run_and_fail_the_same_way(ctx: JobContext) -> None:
    calls: list[str] = []

    async def fine(c: JobContext) -> None:
        await asyncio.sleep(0)
        calls.append("fine")

    async def broken(c: JobContext) -> None:
        raise TimeoutError("read timeout")

    assert _run(JobSpec("a", fine, timedelta(minutes=1)), ctx) == OK
    assert _run(JobSpec("b", broken, timedelta(minutes=1)), ctx) == FAILED
    assert calls == ["fine"]
    assert [(r.job, r.ok, r.error) for r in _runs(ctx)] == [("a", True, None), ("b", False, "TimeoutError: read timeout")]


def test_leader_only_jobs_skip_on_followers(ctx: JobContext) -> None:
    follower = LeaderLease(ctx.engine, "follower")
    assert follower.heartbeat(T0) is False
    follower_ctx = JobContext(ctx.engine, ctx.session_factory, ctx.settings, follower, clock=StepClock(T0))
    calls: list[int] = []
    leader_job = JobSpec("roll_slate", lambda c: calls.append(1), timedelta(minutes=5))
    assert _run(leader_job, follower_ctx) == SKIPPED
    assert calls == [] and _runs(ctx) == []  # skipped runs aren't runs
    assert _run(JobSpec("lease_heartbeat", lambda c: calls.append(2), timedelta(seconds=30), leader_only=False),
                follower_ctx) == OK
    assert calls == [2]


def test_leader_stops_running_jobs_once_its_lease_lapses(ctx: JobContext) -> None:
    late = JobContext(ctx.engine, ctx.session_factory, ctx.settings, ctx.lease,
                      clock=StepClock(T0 + timedelta(seconds=85)))  # 90 s TTL − 10 s margin has passed
    assert _run(JobSpec("roll_slate", lambda c: None, timedelta(minutes=5)), late) == SKIPPED


def test_bookkeeping_failure_never_crashes(ctx: JobContext, tmp_path: Path) -> None:
    broken_engine = make_engine(f"sqlite:///{(tmp_path / 'missing-dir' / 'x.db').as_posix()}")
    broken_ctx = JobContext(broken_engine, make_session_factory(broken_engine), ctx.settings, ctx.lease,
                            clock=StepClock(T0))
    calls: list[int] = []
    assert _run(JobSpec("roll_slate", lambda c: calls.append(1), timedelta(minutes=5)), broken_ctx) == OK
    assert calls == [1]  # the job still ran

    def broken(c: JobContext) -> None:
        raise RuntimeError("boom")

    assert _run(JobSpec("roll_slate", broken, timedelta(minutes=5)), broken_ctx) == FAILED


def test_errors_are_redacted_and_truncated(tmp_path: Path, clean_env) -> None:
    token = "adm" + "q7" * 10
    salt = "salt" + "z" * 12
    settings = Settings(_env_file=None, admin_token=token, phone_hash_salt=salt)
    text = describe_error(RuntimeError(f"bad header Bearer {token} and {salt}"), settings)
    assert token not in text and salt not in text
    assert text == "RuntimeError: bad header Bearer *** and ***"
    long = describe_error(ValueError("x" * 2000), settings)
    assert len(long) == 500 and long.endswith("…")


def test_failed_job_error_is_stored_redacted(ctx: JobContext, clean_env) -> None:
    key = "neb" + "k4" * 12
    ctx.settings = Settings(_env_file=None, nebius_api_key=key)

    def leaky(c: JobContext) -> None:
        raise RuntimeError(f"401 for key {key}")

    _run(JobSpec("refresh_models", leaky, timedelta(minutes=20)), ctx)
    assert _runs(ctx)[0].error == "RuntimeError: 401 for key ***"


# ---------------------------------------------------------------------------------------------------- scheduler
def test_build_scheduler_adds_one_interval_job_per_spec(ctx: JobContext) -> None:
    registry = JobRegistry()
    registry.add(JobSpec("lease_heartbeat", lambda c: None, timedelta(seconds=30), leader_only=False))
    registry.add(JobSpec("roll_slate", lambda c: None, timedelta(minutes=5)))
    scheduler = build_scheduler(registry, ctx)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert set(jobs) == {"lease_heartbeat", "roll_slate"}
    assert isinstance(jobs["roll_slate"].trigger, IntervalTrigger)
    assert jobs["roll_slate"].trigger.interval == timedelta(minutes=5)
    assert jobs["lease_heartbeat"].trigger.interval == timedelta(seconds=30)
    assert jobs["roll_slate"].func is run_job and jobs["roll_slate"].args[0].name == "roll_slate"
    assert jobs["roll_slate"].max_instances == 1 and jobs["roll_slate"].coalesce is True


def test_scheduler_service_start_claims_lease_and_shutdown_releases(ctx: JobContext) -> None:
    lease = LeaderLease(ctx.engine, "fresh")
    ctx.lease.release(T0)  # hand the fixture's lease back first
    service_ctx = JobContext(ctx.engine, ctx.session_factory, ctx.settings, lease, clock=lambda: T0)

    async def lifecycle() -> tuple[bool, bool]:
        service = SchedulerService(service_ctx, tasks.REGISTRY)
        service.start()
        started = (service.running, lease.is_leader(T0))
        service.shutdown()
        await asyncio.sleep(0)
        return started

    assert asyncio.run(lifecycle()) == (True, True)
    assert lease_holder(ctx.engine, LEASE_NAME, T0) is None  # released at shutdown


def test_lifespan_starts_and_stops_the_scheduler_when_enabled(tmp_path: Path, clean_env,
                                                             empty_changelog: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'app.db').as_posix()}"
    settings = Settings(_env_file=None, database_url=url, scheduler_enabled=True)
    app = create_app(settings, changelog_path=empty_changelog)
    with TestClient(app) as client:
        service = app.state.scheduler
        assert service is not None and service.running
        assert {job.id for job in service.scheduler.get_jobs()} == set(tasks.REGISTRY.names())
        assert app.state.lease.is_leader(datetime.now(UTC))
        body = client.get("/status.json").json()
        assert body["scheduler"] == {"enabled": True, "running": True, "leader": True}
    assert app.state.scheduler is None
    probe = make_engine(url)
    assert lease_holder(probe, LEASE_NAME, datetime.now(UTC)) is None  # released on shutdown
    probe.dispose()


def test_scheduler_is_off_in_tests_by_default(client: TestClient) -> None:
    assert client.app.state.settings.scheduler_enabled is False
    assert client.app.state.scheduler is None


def test_scheduler_enabled_defaults_to_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCHEDULER_ENABLED", raising=False)
    assert Settings(_env_file=None).scheduler_enabled is True
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    assert Settings(_env_file=None).scheduler_enabled is False

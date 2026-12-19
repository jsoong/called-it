"""Job backbone (SPEC §8.1, §8.2): leader lease, job registry, `job_runs` bookkeeping, APScheduler wiring.

One `AsyncIOScheduler` runs in the web process. Every process heartbeats the `leases(name='scheduler')` row; only the
holder runs leader-only jobs, so Railway's overlapping deploys never double-run jobs or double-send texts. Each run
is wrapped in a `job_runs` row; exceptions are caught, redacted and recorded, and never reach the event loop.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import secrets
import socket
import traceback
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from pydantic import SecretStr
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.data.http import make_client
from app.db import release_lease, session_scope, try_acquire_lease, utcnow
from app.models import JobRun

log = logging.getLogger(__name__)

LEASE_NAME = "scheduler"
LEASE_TTL = timedelta(seconds=90)
HEARTBEAT_EVERY = timedelta(seconds=30)
# Stop acting as leader this long before our lease runs out, so a slow job can't overlap a successor.
LEADER_MARGIN = timedelta(seconds=10)
MAX_ERROR_CHARS = 500

OK, FAILED, SKIPPED = "ok", "failed", "skipped"

Clock = Callable[[], datetime]


def make_holder_id() -> str:
    """A lease holder id unique to this process: `<host>:<pid>:<random>` (no secrets, no user data)."""
    return f"{socket.gethostname()[:64]}:{os.getpid()}:{secrets.token_hex(4)}"


class LeaderLease:
    """This process's view of the `scheduler` lease: renew with `heartbeat`, check with `is_leader`."""

    def __init__(self, engine: Engine, holder: str, *, name: str = LEASE_NAME, ttl: timedelta = LEASE_TTL,
                 margin: timedelta = LEADER_MARGIN) -> None:
        if margin >= ttl:
            raise ValueError("leader margin must be shorter than the lease TTL")
        self.engine = engine
        self.holder = holder
        self.name = name
        self.ttl = ttl
        self.margin = margin
        self.expires_at: datetime | None = None

    def heartbeat(self, now: datetime) -> bool:
        """Acquire or renew the lease at `now`; True when this process holds it.

        A database error propagates (the job wrapper records it) and leaves the last known expiry untouched, so
        leadership lapses on its own when renewals keep failing.
        """
        self.expires_at = try_acquire_lease(self.engine, self.name, self.holder, now, self.ttl)
        return self.expires_at is not None

    def is_leader(self, now: datetime) -> bool:
        """True while our lease is valid for at least `margin` more (only then may leader-only jobs start)."""
        return self.expires_at is not None and now < self.expires_at - self.margin

    def release(self, now: datetime) -> None:
        """Give the lease up (shutdown), so the next process takes over at its next heartbeat. Never raises."""
        try:
            if self.expires_at is not None:
                release_lease(self.engine, self.name, self.holder, now)
        except Exception as exc:  # shutting down: nothing useful to do with a DB error
            log.warning("lease release failed: %s", type(exc).__name__)
        finally:
            self.expires_at = None


@dataclass
class JobContext:
    """What a job function receives: database, settings, the lease and an injectable clock."""

    engine: Engine
    session_factory: sessionmaker[Session]
    settings: Settings
    lease: LeaderLease
    clock: Clock = field(default=utcnow)
    http: httpx.AsyncClient | None = None  # shared by async jobs (SPEC §7); created on first use
    notifier: Any = None  # settlement texts (`services/notify.Notifier`); None → NullNotifier (no Linq key)
    bot: Any = None  # the Linq bot (`channels/linq/bot.LinqBot`) for the `process_webhooks` sweep (T12)

    def now(self) -> datetime:
        """The current UTC time from the injected clock."""
        return self.clock()

    def http_client(self) -> httpx.AsyncClient:
        """The process's one shared async HTTP client for the weather adapters (SPEC §7). Call it from async jobs
        only: it is created on first use inside the event loop that runs them."""
        if self.http is None:
            self.http = make_client()
        return self.http

    async def aclose(self) -> None:
        """Close the shared HTTP client, if one was created (lifespan shutdown)."""
        if self.http is not None:
            client, self.http = self.http, None
            await client.aclose()

    def session(self) -> AbstractContextManager[Session]:
        """`with ctx.session() as s:` — one committed unit of work (rolls back on error)."""
        return session_scope(self.session_factory)


JobFunc = Callable[[JobContext], Any]  # sync (runs in a worker thread) or async


@dataclass(frozen=True)
class JobSpec:
    """A registered job: `func(ctx)` every `every`; `leader_only` jobs run only on the lease holder.

    `start_after` (optional) runs the first tick that long after the scheduler starts instead of one full interval
    later (T07: fetch forecasts soon after a fresh deploy so the live slate doesn't wait 20 minutes).
    """

    name: str
    func: JobFunc
    every: timedelta
    leader_only: bool = True
    start_after: timedelta | None = None


class JobRegistry:
    """Ordered set of `JobSpec`s by name (`app/jobs/tasks.py` holds the app's registry)."""

    def __init__(self) -> None:
        self._jobs: dict[str, JobSpec] = {}

    def add(self, spec: JobSpec) -> JobSpec:
        """Register `spec`; a duplicate name or a non-positive interval raises `ValueError`."""
        if spec.name in self._jobs:
            raise ValueError(f"job {spec.name!r} is already registered")
        if spec.every <= timedelta(0):
            raise ValueError(f"job {spec.name!r} needs a positive interval")
        if spec.start_after is not None and spec.start_after < timedelta(0):
            raise ValueError(f"job {spec.name!r} can't start before the scheduler")
        self._jobs[spec.name] = spec
        return spec

    def job(self, name: str, every: timedelta, leader_only: bool = True,
            start_after: timedelta | None = None) -> Callable[[JobFunc], JobFunc]:
        """Decorator form of `add`: `@registry.job("roll_slate", every=timedelta(minutes=5))`."""

        def decorate(func: JobFunc) -> JobFunc:
            self.add(JobSpec(name=name, func=func, every=every, leader_only=leader_only, start_after=start_after))
            return func

        return decorate

    def get(self, name: str) -> JobSpec:
        """The spec registered as `name` (KeyError if none)."""
        return self._jobs[name]

    def names(self) -> list[str]:
        """Registered job names in registration order."""
        return list(self._jobs)

    def __iter__(self) -> Iterator[JobSpec]:
        return iter(list(self._jobs.values()))

    def __len__(self) -> int:
        return len(self._jobs)


# --------------------------------------------------------------------------------------------- run + bookkeeping
def secret_values(settings: Settings) -> list[str]:
    """Every non-empty secret setting value, longest first (for redaction)."""
    values = []
    for name in type(settings).model_fields:
        value = getattr(settings, name, None)
        if isinstance(value, SecretStr) and len(value.get_secret_value()) >= 4:
            values.append(value.get_secret_value())
    return sorted(set(values), key=len, reverse=True)


def describe_error(exc: BaseException, settings: Settings | None = None) -> str:
    """`Type: message`, with any secret setting value replaced by `***`, cut to `MAX_ERROR_CHARS`."""
    text = f"{type(exc).__name__}: {exc}".strip()
    for value in secret_values(settings) if settings is not None else []:
        text = text.replace(value, "***")
    return text if len(text) <= MAX_ERROR_CHARS else text[: MAX_ERROR_CHARS - 1] + "…"


def record_start(session_factory: sessionmaker[Session], job: str, started_at: datetime) -> int:
    """Insert a running `job_runs` row (`ok` NULL) and return its id."""
    with session_scope(session_factory) as session:
        run = JobRun(job=job, started_at=started_at, ok=None, consecutive_failures=0)
        session.add(run)
        session.flush()
        return run.id


def record_finish(session_factory: sessionmaker[Session], run_id: int | None, job: str, started_at: datetime,
                  finished_at: datetime, error: str | None) -> JobRun:
    """Close run `run_id` (or insert a complete row when the start couldn't be recorded) with the outcome.

    `consecutive_failures` = 0 on success, else 1 + the previous finished run's count when that one failed too.
    """
    ok = error is None
    with session_scope(session_factory) as session:
        previous_query = select(JobRun).where(JobRun.job == job, JobRun.ok.is_not(None))
        if run_id is not None:
            previous_query = previous_query.where(JobRun.id != run_id)
        previous = session.scalars(previous_query.order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(1)).first()
        streak = 0 if ok else 1 + (previous.consecutive_failures if previous is not None and previous.ok is False else 0)
        run = session.get(JobRun, run_id) if run_id is not None else None
        if run is None:
            run = JobRun(job=job, started_at=started_at)
            session.add(run)
        run.finished_at = finished_at
        run.ok = ok
        run.error = error
        run.consecutive_failures = streak
        session.flush()
        return run


async def run_job(spec: JobSpec, ctx: JobContext) -> str:
    """Run one job once: skip unless leader (for leader-only jobs), record it in `job_runs`, never raise.

    Returns `"ok"`, `"failed"` or `"skipped"`. Sync job functions run in a worker thread so the event loop (and the
    web requests it serves) never waits on them. Bookkeeping errors are logged and swallowed too.
    """
    started_at = ctx.now()
    if spec.leader_only and not ctx.lease.is_leader(started_at):
        return SKIPPED
    run_id: int | None = None
    try:
        run_id = await asyncio.to_thread(record_start, ctx.session_factory, spec.name, started_at)
    except Exception as exc:
        log.warning("job %s: could not record start: %s", spec.name, describe_error(exc, ctx.settings))
    error: str | None = None
    try:
        if inspect.iscoroutinefunction(spec.func):
            await spec.func(ctx)
        else:
            await asyncio.to_thread(spec.func, ctx)
    except Exception as exc:  # a job failure must never take the process down
        error = describe_error(exc, ctx.settings)
        # The traceback's frames (file/line/code) only; the message itself is logged redacted.
        log.error("job %s failed: %s\n%s", spec.name, error, "".join(traceback.format_tb(exc.__traceback__)))
    try:
        await asyncio.to_thread(record_finish, ctx.session_factory, run_id, spec.name, started_at, ctx.now(), error)
    except Exception as exc:
        log.warning("job %s: could not record finish: %s", spec.name, describe_error(exc, ctx.settings))
    return OK if error is None else FAILED


# ------------------------------------------------------------------------------------------------------ scheduler
def build_scheduler(registry: JobRegistry, ctx: JobContext) -> AsyncIOScheduler:
    """An `AsyncIOScheduler` (UTC) with one interval job per spec, each wrapped by `run_job`.

    `max_instances=1` + `coalesce` keep a slow job from piling up; the first run of every job is one interval after
    start, or `start_after` after start when the spec sets it (the lease is claimed directly at startup, see
    `SchedulerService.start`).
    """
    scheduler = AsyncIOScheduler(timezone=UTC)
    for spec in registry:
        first_run: dict[str, Any] = {}
        if spec.start_after is not None:
            first_run["next_run_time"] = ctx.now() + spec.start_after
        scheduler.add_job(
            run_job,
            trigger=IntervalTrigger(seconds=spec.every.total_seconds(), timezone=UTC),
            args=(spec, ctx),
            id=spec.name,
            name=spec.name,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
            **first_run,
        )
    return scheduler


class SchedulerService:
    """Lifespan owner of the scheduler: claim the lease, start jobs, and on shutdown stop and release."""

    def __init__(self, ctx: JobContext, registry: JobRegistry) -> None:
        self.ctx = ctx
        self.registry = registry
        self.scheduler: AsyncIOScheduler | None = None

    @property
    def running(self) -> bool:
        """True while the APScheduler instance is running."""
        return self.scheduler is not None and self.scheduler.running

    def start(self) -> None:
        """Try to take the lease now, then start the scheduler. Call inside the running event loop (lifespan)."""
        try:
            leader = self.ctx.lease.heartbeat(self.ctx.now())
            log.info("scheduler starting as %s", "leader" if leader else "follower")
        except Exception as exc:
            log.warning("initial lease heartbeat failed: %s", describe_error(exc, self.ctx.settings))
        logging.getLogger("apscheduler").setLevel(logging.WARNING)  # no "Running job" line every 30 s
        self.scheduler = build_scheduler(self.registry, self.ctx)
        self.scheduler.start()

    def shutdown(self) -> None:
        """Stop the scheduler without waiting for running jobs and release the lease. Never raises."""
        try:
            if self.scheduler is not None and self.scheduler.running:
                self.scheduler.shutdown(wait=False)
        except Exception as exc:
            log.warning("scheduler shutdown failed: %s", type(exc).__name__)
        self.ctx.lease.release(self.ctx.now())

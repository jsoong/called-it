"""The app's job registry (SPEC §8.1). Later cards add their jobs here with `@REGISTRY.job(...)`.

Rules for every job: a plain function `job(ctx: JobContext)` (sync runs in a worker thread; `async def` is fine for
httpx work), idempotent (it may run again after a crash or a lease handover), takes time from `ctx.now()`, and lets
exceptions propagate — `run_job` records them in `job_runs` and keeps the process alive.

T07 jobs:
- `refresh_forecasts` (20 min, first run 30 s after start): `refresh_inputs` (Open-Meteo NBM + ensembles per run/
  cycle) → new snapshots for open questions whose inputs changed + a slate roll → the `refresh_models` hook for every
  question that got a new snapshot. Fails (after doing all of that) when a weather source failed, so alerts fire.
- `roll_slate` (5 min, database only): close past-deadline and cold-front-guard questions, open what's missing.
  Fails when a game station has no open question (paused, OPS-4), naming the reasons, so alerts fire (§5.4 "log +
  alert").
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import timedelta

from app.data.inputs import refresh_inputs
from app.jobs.scheduler import HEARTBEAT_EVERY, JobContext, JobRegistry
from app.services import slate

log = logging.getLogger(__name__)

REGISTRY = JobRegistry()

REFRESH_FORECASTS_EVERY = timedelta(minutes=20)
REFRESH_FORECASTS_FIRST_RUN = timedelta(seconds=30)
ROLL_SLATE_EVERY = timedelta(minutes=5)


class WeatherRefreshError(RuntimeError):
    """At least one weather source failed during `refresh_forecasts` (the slate was still refreshed)."""


class SlatePaused(RuntimeError):
    """A game station has no open question: inputs unusable or no valid threshold (OPS-4 paused)."""


@REGISTRY.job("lease_heartbeat", every=HEARTBEAT_EVERY, leader_only=False)
def lease_heartbeat(ctx: JobContext) -> None:
    """Acquire or renew the `scheduler` lease (TTL 90 s). Runs on every process; only the holder runs other jobs."""
    ctx.lease.heartbeat(ctx.now())


async def trigger_refresh_models(ctx: JobContext, question_ids: Sequence[int]) -> None:
    """Hook called whenever questions get a new forecast snapshot (SPEC §5.9: `refresh_models` runs right after
    `refresh_forecasts` writes one). No-op until T08 wires the input-hash-gated Nebius calls in here."""
    if question_ids:
        log.info("refresh_models hook: new snapshots for questions %s (Nebius models arrive with T08)",
                 list(question_ids))


def _refresh_slate(ctx: JobContext) -> slate.SlateReport:
    with slate.slate_transaction(ctx.session_factory) as session:
        return slate.refresh_slate(session, ctx.now())


def _roll(ctx: JobContext) -> slate.SlateReport:
    with slate.slate_transaction(ctx.session_factory) as session:
        return slate.roll(session, ctx.now())


@REGISTRY.job("refresh_forecasts", every=REFRESH_FORECASTS_EVERY, start_after=REFRESH_FORECASTS_FIRST_RUN)
async def refresh_forecasts(ctx: JobContext) -> None:
    """Fetch new NBM runs / ensemble cycles, write new snapshots for open questions, roll the slate, and trigger the
    `refresh_models` hook for questions with a new snapshot (SPEC §8.1)."""
    weather = await refresh_inputs(ctx.http_client(), ctx.session_factory, clock=ctx.clock)
    report = await asyncio.to_thread(_refresh_slate, ctx)
    log.info("refresh_forecasts: %s; slate: %s", weather.summary(), report.summary())
    await trigger_refresh_models(ctx, report.new_snapshots)
    if not weather.ok:
        raise WeatherRefreshError(weather.summary())


@REGISTRY.job("roll_slate", every=ROLL_SLATE_EVERY)
async def roll_slate(ctx: JobContext) -> None:
    """Close past-deadline and guard-tripped questions and open the next ones from stored inputs (SPEC §5.1, §8.1)."""
    report = await asyncio.to_thread(_roll, ctx)
    if report.opened or report.closed:
        log.info("roll_slate: %s", report.summary())
    await trigger_refresh_models(ctx, report.new_snapshots)
    if report.paused:
        raise SlatePaused(f"live round paused: {report.paused_text()}")

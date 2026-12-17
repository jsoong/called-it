"""The app's job registry (SPEC §8.1). Later cards add their jobs here with `@REGISTRY.job(...)`.

Rules for every job: a plain function `job(ctx: JobContext)` (sync runs in a worker thread; `async def` is fine for
httpx work), idempotent (it may run again after a crash or a lease handover), takes time from `ctx.now()`, and lets
exceptions propagate — `run_job` records them in `job_runs` and keeps the process alive.
"""

from __future__ import annotations

from app.jobs.scheduler import HEARTBEAT_EVERY, JobContext, JobRegistry

REGISTRY = JobRegistry()


@REGISTRY.job("lease_heartbeat", every=HEARTBEAT_EVERY, leader_only=False)
def lease_heartbeat(ctx: JobContext) -> None:
    """Acquire or renew the `scheduler` lease (TTL 90 s). Runs on every process; only the holder runs other jobs."""
    ctx.lease.heartbeat(ctx.now())

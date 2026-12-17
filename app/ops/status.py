"""`GET /status` (OPS-2, minimal JSON until T16 builds the page): scheduler state and each job's last success.

Public and login-free, so it shows outcomes only — never error text, lease holder ids or anything from players.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import distinct, func, select
from sqlalchemy.orm import Session

from app.db import UTCDateTime, session_scope, utcnow
from app.models import JobRun
from app.timeutil import iso_utc

router = APIRouter()


@dataclass(frozen=True)
class JobSummary:
    """Latest state of one job from `job_runs` (all `None` when it has never run)."""

    job: str
    last_run_at: datetime | None
    last_ok: bool | None  # None: never finished
    last_success_at: datetime | None
    consecutive_failures: int


def job_summaries(session: Session, job_names: list[str]) -> list[JobSummary]:
    """One summary per job: the registered `job_names` first (in order), then any other job seen in `job_runs`."""
    seen = list(session.scalars(select(distinct(JobRun.job))))
    names = list(job_names) + sorted(name for name in seen if name not in job_names)
    summaries = []
    for name in names:
        last_run_at = session.scalar(select(func.max(JobRun.started_at)).where(JobRun.job == name))
        finished = session.scalars(
            select(JobRun)
            .where(JobRun.job == name, JobRun.ok.is_not(None))
            .order_by(JobRun.started_at.desc(), JobRun.id.desc())
            .limit(1)
        ).first()
        last_success_at = session.scalar(
            select(func.max(JobRun.finished_at)).where(JobRun.job == name, JobRun.ok.is_(True))
        )
        summaries.append(JobSummary(
            job=name,
            last_run_at=_aware(last_run_at),
            last_ok=finished.ok if finished is not None else None,
            last_success_at=_aware(last_success_at),
            consecutive_failures=finished.consecutive_failures if finished is not None else 0,
        ))
    return summaries


def _aware(value: datetime | None) -> datetime | None:
    # `max()` keeps the column type in SQLAlchemy, but re-apply UTCDateTime's read rule so a driver that hands back
    # a naive value can't leak one into the JSON.
    return UTCDateTime().process_result_value(value, None) if value is not None else None


def _iso(value: datetime | None) -> str | None:
    return iso_utc(value) if value is not None else None


@router.get("/status")
def status(request: Request) -> JSONResponse:
    """Scheduler (enabled, running, leader) and per-job last run / last success / failure streak. 503 if the DB
    can't be read."""
    state = request.app.state
    now = utcnow()
    service = getattr(state, "scheduler", None)
    scheduler = {
        "enabled": bool(state.settings.scheduler_enabled),
        "running": bool(service is not None and service.running),
        "leader": bool(state.lease.is_leader(now)),
    }
    try:
        with session_scope(state.session_factory) as session:
            summaries = job_summaries(session, state.job_registry.names())
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "now": iso_utc(now), "scheduler": scheduler, "error": type(exc).__name__},
            status_code=503,
        )
    jobs = []
    for summary in summaries:
        row = asdict(summary)
        row["last_run_at"] = _iso(summary.last_run_at)
        row["last_success_at"] = _iso(summary.last_success_at)
        jobs.append(row)
    return JSONResponse({"ok": True, "now": iso_utc(now), "scheduler": scheduler, "jobs": jobs})

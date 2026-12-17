"""Admin routes (SPEC §6.3): bearer `ADMIN_TOKEN`, 401 otherwise, never linked publicly.

`require_admin` guards the whole router. Fail closed: with no `ADMIN_TOKEN` configured every admin call is 401.
T05 ships the guard and `GET /admin/jobs`; later cards add the §6.3 commands to `router`.
"""

from __future__ import annotations

import hmac
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import lease_holder, utcnow
from app.deps import db_session
from app.jobs.scheduler import LEASE_NAME
from app.models import JobRun
from app.timeutil import iso_utc

UNAUTHORIZED = HTTPException(status_code=401, detail="unauthorized", headers={"WWW-Authenticate": "Bearer"})


def require_admin(request: Request) -> None:
    """Dependency: pass only with `Authorization: Bearer <ADMIN_TOKEN>` (constant-time compare), else 401."""
    configured = request.app.state.settings.admin_token
    expected = configured.get_secret_value() if configured is not None else ""
    scheme, _, supplied = (request.headers.get("authorization") or "").partition(" ")
    if not expected or scheme.lower() != "bearer":
        raise UNAUTHORIZED
    if not hmac.compare_digest(supplied.strip().encode("utf-8"), expected.encode("utf-8")):
        raise UNAUTHORIZED


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


def _iso(value: datetime | None) -> str | None:
    return iso_utc(value) if value is not None else None


@router.get("/jobs")
def admin_jobs(
    request: Request,
    session: Session = Depends(db_session),
    limit: int = Query(50, ge=1, le=500),
    job: str | None = Query(None, max_length=64),
) -> dict[str, object]:
    """Recent `job_runs` rows (optionally one `job`) with their redacted errors, plus who holds the scheduler lease."""
    now = utcnow()
    query = select(JobRun)
    if job:
        query = query.where(JobRun.job == job)
    runs = session.scalars(query.order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(limit)).all()
    lease = request.app.state.lease
    return {
        "now": iso_utc(now),
        "lease": {"holder": lease_holder(request.app.state.engine, LEASE_NAME, now), "this_process": lease.holder,
                  "this_process_is_leader": lease.is_leader(now)},
        "runs": [
            {"id": r.id, "job": r.job, "started_at": _iso(r.started_at), "finished_at": _iso(r.finished_at),
             "ok": r.ok, "error": r.error, "consecutive_failures": r.consecutive_failures}
            for r in runs
        ],
    }

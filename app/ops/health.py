"""`/healthz` (alias `/api/health`; internal DB only, never external APIs) and `/version` (what is deployed) —
SPEC §2, §8.6."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.db import ping

router = APIRouter()


@router.get("/healthz")
@router.get("/api/health")
def healthz(request: Request) -> JSONResponse:
    """200 when the database answers `SELECT 1`, else 503. Railway's health check uses this; `/api/health` is the
    same check under the path the Linq challenge brief asks for (T18)."""
    try:
        ok = ping(request.app.state.engine)
    except Exception as exc:  # any driver/connection error means "not healthy"
        return JSONResponse({"ok": False, "db": "error", "error": type(exc).__name__}, status_code=503)
    if not ok:
        return JSONResponse({"ok": False, "db": "error"}, status_code=503)
    return JSONResponse({"ok": True, "db": "ok"})


@router.get("/version")
def version(request: Request) -> JSONResponse:
    """Deployed commit SHA, latest released version and process start time (UTC, ISO 8601)."""
    return JSONResponse(dict(request.app.state.version_info))

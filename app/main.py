"""FastAPI entry point: `create_app()` wires settings, database, templates and routers.

Run locally with `uvicorn app.main:app`; Railway runs the same with `--host 0.0.0.0 --port $PORT --workers 1`.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.changelog import CHANGELOG_PATH
from app.channels import web
from app.config import Settings, get_settings
from app.db import make_engine, make_session_factory
from app.ops import health
from app.version import resolve_sha, resolve_version

APP_DIR = Path(__file__).resolve().parent


def create_app(
    settings: Settings | None = None,
    now: datetime | None = None,
    changelog_path: Path = CHANGELOG_PATH,
) -> FastAPI:
    """Build the app. Tests pass their own `settings`, a fixed `now` for `started_at`, or another changelog."""
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # T05 adds init_db() (migrations + schema-drift check) and the scheduler here.
        yield
        engine.dispose()

    app = FastAPI(title="Called It", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.state.changelog_path = changelog_path
    app.state.version_info = {
        "sha": resolve_sha(os.environ),
        "version": resolve_version(changelog_path),
        "started_at": (now or datetime.now(UTC)).isoformat(),
    }
    app.state.templates = web.make_templates(settings, app.state.version_info)

    app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
    app.include_router(health.router)
    app.include_router(web.router)
    return app


app = create_app()

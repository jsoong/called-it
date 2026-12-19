"""FastAPI entry point: `create_app()` wires settings, database, templates and routers.

Run locally with `uvicorn app.main:app`; Railway runs the same with `--host 0.0.0.0 --port $PORT --workers 1`.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import admin
from app.changelog import CHANGELOG_PATH
from app.channels import web
from app.channels.linq import webhooks as linq_webhooks
from app.channels.linq.bot import LinqBot, LinqNotifier
from app.channels.linq.client import LinqClient
from app.config import Settings, get_settings
from app.db import init_db, make_engine, make_session_factory, utcnow
from app.jobs.scheduler import JobContext, JobRegistry, LeaderLease, SchedulerService, make_holder_id
from app.jobs.tasks import REGISTRY
from app.ops import health, status
from app.services.benchmark import AUDIT_PATH, BENCHMARK_PATH, load_benchmark
from app.services.notify import Notifier, NullNotifier
from app.services.replay import REPLAY_V1_PATH, REPLAY_V2_PATH, ReplayDataError, ReplayDeck, combine_decks, load_deck
from app.version import resolve_sha, resolve_version

APP_DIR = Path(__file__).resolve().parent
log = logging.getLogger(__name__)


def load_replay_deck(path: Path, v2_path: Path | None = None) -> ReplayDeck | None:
    """The Blind Replay deck the site serves (SPEC §5.10): the v2 live-round items first (when `v2_path` holds a valid
    document), then the v1 items, up to 3. A missing v2 file is normal (logged as info: the replay is v1); an invalid
    one is logged as an error and skipped. With no valid document at all, `None`: `/` then shows a paused notice
    instead of numbers, and the rest of the site keeps serving (fail closed, OPS-4)."""
    first = None
    if v2_path is not None:
        if not v2_path.exists():
            log.info("Blind Replay: no %s yet, serving the v1 items", v2_path.name)
        else:
            try:
                first = load_deck(v2_path)
            except ReplayDataError as exc:
                log.error("Blind Replay v2 skipped, serving the v1 items: %s", exc)
    try:
        fallback = load_deck(path)
    except ReplayDataError as exc:
        log.error("Blind Replay v1 unavailable: %s", exc)
        fallback = None
    try:
        return combine_decks(first, fallback)
    except ReplayDataError as exc:
        log.error("Blind Replay unavailable: %s", exc)
        return None


def create_app(
    settings: Settings | None = None,
    now: datetime | None = None,
    changelog_path: Path = CHANGELOG_PATH,
    replay_path: Path = REPLAY_V1_PATH,
    replay_v2_path: Path | None = REPLAY_V2_PATH,
    benchmark_path: Path = BENCHMARK_PATH,
    audit_path: Path = AUDIT_PATH,
    job_registry: JobRegistry | None = None,
    clock: Callable[[], datetime] | None = None,
    notifier: Notifier | None = None,
    linq_client: Any = None,
) -> FastAPI:
    """Build the app. Tests pass their own `settings`, a fixed `now` for `started_at`, another changelog or
    replay documents (`replay_v2_path=None`: the v1 items only), benchmark results or audit file, their own job
    registry, a `clock` (`app.state.clock`: what routes and jobs take as "now"), a settlement-text `notifier`, or a
    `linq_client` (a fake; default: the real client when `LINQ_API_KEY` is set, else none). Settlement texts go through Linq when a client exists, else the
    honest `NullNotifier`."""
    settings = settings or get_settings()
    clock = clock or utcnow
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    registry = REGISTRY if job_registry is None else job_registry
    lease = LeaderLease(engine, make_holder_id())
    linq = linq_client if linq_client is not None else LinqClient.from_settings(settings)
    bot = LinqBot(session_factory, settings, linq, clock=clock)
    if notifier is None:
        notifier = LinqNotifier(linq, session_factory, clock=clock) if linq is not None else NullNotifier()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Migrations + schema-drift check. Raising here refuses to boot, so Railway keeps the old container serving.
        app.state.schema_version = init_db(engine)
        if linq_webhooks.line_check_failed(session_factory, settings):  # a number that isn't our line stays hidden
            web.hide_text_panel(app)
        service: SchedulerService | None = None
        if settings.scheduler_enabled:
            service = SchedulerService(JobContext(engine, session_factory, settings, lease, clock=clock,
                                                  notifier=app.state.notifier, bot=app.state.linq_bot), registry)
            service.start()
        app.state.scheduler = service
        try:
            yield
        finally:
            if service is not None:
                service.shutdown()
                await service.ctx.aclose()
            app.state.scheduler = None
            close = getattr(app.state.linq_client, "aclose", None)
            if close is not None:
                await close()
            engine.dispose()

    app = FastAPI(title="Called It", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.clock = clock
    app.state.notifier = notifier
    app.state.linq_client = linq
    app.state.linq_bot = bot
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.lease = lease
    app.state.job_registry = registry
    app.state.scheduler = None
    app.state.changelog_path = changelog_path
    app.state.replay_deck = load_replay_deck(replay_path, replay_v2_path)
    app.state.benchmark = load_benchmark(benchmark_path, audit_path)  # BENCH-5 gate, read once at startup
    app.state.version_info = {
        "sha": resolve_sha(os.environ),
        "version": resolve_version(changelog_path),
        "started_at": (now or datetime.now(UTC)).isoformat(),
    }
    app.state.templates = web.make_templates(settings, app.state.version_info)
    panel: web.TextPanel | None = app.state.templates.env.globals["text_panel"]  # WEB-4, None without a number
    app.state.qr_svg = web.qr_svg(panel) if panel is not None else None

    app.add_middleware(web.ReceivedAtMiddleware, clock=clock)

    app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
    app.include_router(health.router)
    app.include_router(status.router)
    app.include_router(admin.router)
    app.include_router(linq_webhooks.router)
    app.include_router(web.router)
    return app


app = create_app()

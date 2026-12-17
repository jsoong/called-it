"""Public status (OPS-2, SPEC §6.1): `GET /status` (page) and `GET /status.json` (the same facts as JSON).

What it shows, all from stored data: the last successful fetch per data source and station (Open-Meteo forecast and
ensembles, IEM, NWS, AviationWeather, ACIS — `app/data/freshness.py` records), the last answer per Nebius model, the
last processed Linq webhook, every job's last run / last success / failure streak, the Linq sandbox expiry, the SMS
contact count (`X / 70`, 25 reserved), today's weighted Open-Meteo calls and Nebius spend, whether failure alerts
are on, and the S0 settlement check (status and tester-score counts only).

Public and login-free, so it shows outcomes, times and counts only — never error text, lease holder ids, webhook
URLs, player ids, probabilities or anything phone-shaped.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.channels.web import render
from app.config import Settings
from app.data.freshness import FetchState, all_states, openmeteo_usage
from app.db import UTCDateTime, session_scope
from app.jobs.scheduler import JobRegistry
from app.models import Forecast, JobRun, ModelSnapshot, Question, Score, Settlement, WebhookEvent
from app.ops import alerts
from app.services import players
from app.services.slate import expected_settlement_utc
from app.timeutil import as_utc, iso_utc

router = APIRouter()

JUDGING_ENDS_UTC = datetime(2026, 12, 23, 23, 59, tzinfo=UTC)  # LINQ-1: the text line must live at least this long
RESERVED_CONTACTS = 25  # LINQ-8: of the sandbox's 100 contacts, 25 are kept for judges and sponsors
OPENMETEO_FREE_PER_DAY = 10_000  # weighted calls (SPEC §7, approximate)
SHADOW_SHOWN = 3
PRIMARY_NBM_MODEL = "ncep_nbm_conus"

# What each job is for, in words a visitor understands (jobs from later cards included; unknown jobs show nothing).
JOB_PURPOSES = {
    "lease_heartbeat": "Keeps exactly one server in charge of the jobs",
    "refresh_forecasts": "Fetches new forecast runs and updates open questions",
    "roll_slate": "Opens and closes questions on time",
    "refresh_models": "Asks the open-weight AI forecasters",
    "settle_daily": "Settles daily highs from official reports",
    "settle_h1": "Settles the hourly question from official observations",
    "flush_held_messages": "Sends results held during quiet hours",
    "process_webhooks": "Handles incoming texts",
    "alerts_check": "Alerts the team when a job keeps failing",
}

SETTLED_FROM = {
    "iem_cli": "the official NWS climate report",
    "acis": "NOAA ACIS (backup)",
    "nws_metar": "NWS observations",
    "awc_metar": "an NWS METAR report",
}

# (freshness source, label, text when never fetched). A source with `None` is listed only once it has a record.
SOURCES: tuple[tuple[str, str, str | None], ...] = (
    ("nbm", "Open-Meteo forecast (NBM)", "Not fetched yet"),
    ("ens_ECMWF", "Open-Meteo ensemble: ECMWF IFS, 51 members", "Not fetched yet"),
    ("ens_GEFS", "Open-Meteo ensemble: NOAA GEFS, 31 members", "Not fetched yet"),
    ("iem_cli", "IEM: official NWS climate reports (CLI)", "Not checked yet: the first results are due after 1 AM"),
    ("nws_obs", "NWS observations", "Not used yet: arrives with the hourly question"),
    ("awc_metar", "AviationWeather METAR reports", "Not used yet: arrives with the hourly question"),
    ("acis", "NOAA ACIS (backup when a climate report is late)", "Not needed so far"),
    ("iem_nbs", "IEM: NBM text guidance (Blind Replay data)", None),
)


# ============================================================================================================ jobs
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
    seen = list(session.scalars(select(JobRun.job).distinct()))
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


def job_state(summary: JobSummary) -> tuple[str, str]:
    """`(css state, label)` for a job row: `ok` OK · `bad` failed n in a row / failed last run · `wait` running or
    not run yet."""
    if summary.last_ok is True:
        return "ok", "OK"
    if summary.last_ok is False:
        streak = summary.consecutive_failures
        return "bad", f"Failed {streak} times in a row" if streak >= 2 else "Failed last run"
    return "wait", "Running its first run" if summary.last_run_at is not None else "Not run yet"


def every_label(every: timedelta | None) -> str:
    """`every 30 s` / `every 5 min` / `every 2 h`; `—` for a job that is no longer registered."""
    if every is None:
        return "—"
    seconds = int(every.total_seconds())
    if seconds < 60:
        return f"every {seconds} s"
    if seconds < 3600 or seconds % 3600:
        return f"every {seconds // 60} min"
    return f"every {seconds // 3600} h"


# ========================================================================================================= sources
@dataclass(frozen=True)
class SourceEntry:
    """The last success of one source at one station (or for one model)."""

    where: str
    at: datetime
    detail: str | None = None


@dataclass(frozen=True)
class SourceRow:
    """One data source with its per-station (or per-model) last successes; `empty` explains a source never used."""

    key: str
    label: str
    entries: tuple[SourceEntry, ...]
    empty: str | None = None


def _hour_label(moment: datetime | None) -> str | None:
    return f"{as_utc(moment):%H}Z" if moment is not None else None


def _detail(state: FetchState) -> str | None:
    parts = []
    if state.source == "nbm":
        if state.model and state.model != PRIMARY_NBM_MODEL:
            parts.append(f"fallback model {state.model}")
        if state.run_utc is not None:
            parts.append(f"run {_hour_label(state.run_utc)}")
    elif state.source.startswith("ens_"):
        if state.run_utc is not None:
            parts.append(f"cycle {_hour_label(state.run_utc)}")
        if state.members is not None:
            parts.append(f"{state.members} members")
    return ", ".join(parts) or None


def weather_rows(session: Session) -> list[SourceRow]:
    """One row per weather source in `SOURCES` order (unknown recorded sources last), from the freshness records."""
    by_source: dict[str, list[FetchState]] = {}
    for state in all_states(session):
        by_source.setdefault(state.source, []).append(state)
    rows = []
    known = {key for key, _, _ in SOURCES}
    listed = [*SOURCES, *((key, key, None) for key in sorted(by_source) if key not in known)]
    for key, label, empty in listed:
        states = sorted(by_source.get(key, []), key=lambda s: s.station)
        if not states and empty is None:
            continue
        entries = tuple(SourceEntry(where=s.station.replace(",", ", "), at=s.fetched_at, detail=_detail(s))
                        for s in states)
        rows.append(SourceRow(key=key, label=label, entries=entries, empty=empty))
    return rows


def nebius_row(session: Session, settings: Settings) -> SourceRow:
    """The last valid answer (`p` not NULL) of each configured Nebius model."""
    models = settings.nebius_model_list
    if not models:
        return SourceRow(key="nebius", label="Nebius AI forecasters", entries=(),
                         empty="Not running yet: arrives with the open-weight AI forecasters")
    entries = []
    for model_id, name in models:
        last = session.scalar(select(func.max(ModelSnapshot.model_ts))
                              .where(ModelSnapshot.model_id == model_id, ModelSnapshot.p.is_not(None)))
        if last is not None:
            entries.append(SourceEntry(where=name, at=as_utc(last)))
    return SourceRow(key="nebius", label="Nebius AI forecasters", entries=tuple(entries),
                     empty="No answers yet")


def linq_row(session: Session) -> SourceRow:
    """The last Linq webhook we processed (`webhook_events.status = done`)."""
    last = session.scalar(select(func.max(WebhookEvent.received_at)).where(WebhookEvent.status == "done"))
    entries = (SourceEntry(where="text line", at=as_utc(last)),) if last is not None else ()
    return SourceRow(key="linq_webhook", label="Linq text webhooks", entries=entries, empty="No texts received yet")


# ======================================================================================================= text line
@dataclass(frozen=True)
class LinqExpiry:
    """`LINQ_SANDBOX_EXPIRES_AT` read as a time: `configured` false when unset, `at` None when unreadable."""

    configured: bool
    at: datetime | None
    covers_judging: bool | None  # lasts through Dec 23 23:59 UTC (LINQ-1)


def linq_expiry(settings: Settings) -> LinqExpiry:
    """Parse `LINQ_SANDBOX_EXPIRES_AT` (ISO 8601; a time without an offset is read as UTC; a bare date means the end
    of that UTC day)."""
    raw = (settings.linq_sandbox_expires_at or "").strip()
    if not raw:
        return LinqExpiry(configured=False, at=None, covers_judging=None)
    try:
        if len(raw) == 10:
            moment = datetime.combine(date.fromisoformat(raw), time(23, 59), tzinfo=UTC)
        else:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            moment = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    except ValueError:
        return LinqExpiry(configured=True, at=None, covers_judging=None)
    moment = as_utc(moment)
    return LinqExpiry(configured=True, at=moment, covers_judging=moment >= JUDGING_ENDS_UTC)


# =========================================================================================================== usage
@dataclass(frozen=True)
class Usage:
    """Today's (UTC day) Open-Meteo calls and weight, and Nebius calls and spend against the daily limit."""

    day: date
    openmeteo_calls: int
    openmeteo_weight: float
    openmeteo_free: int
    nebius_calls: int
    nebius_spend_usd: float
    nebius_limit_usd: float


def nebius_usage(session: Session, day: date) -> tuple[int, float]:
    """`(calls, spend in USD)` of Nebius calls whose `model_ts` falls on UTC day `day` (unknown costs count as 0)."""
    start = datetime.combine(day, time(0, 0), tzinfo=UTC)
    window = (ModelSnapshot.model_ts >= start, ModelSnapshot.model_ts < start + timedelta(days=1))
    calls = session.scalar(select(func.count(ModelSnapshot.id)).where(*window)) or 0
    spend = session.scalar(select(func.coalesce(func.sum(ModelSnapshot.cost_usd), 0.0)).where(*window)) or 0.0
    return int(calls), float(spend)


def usage_today(session: Session, settings: Settings, now: datetime) -> Usage:
    """Counters for the UTC day containing `now` (Open-Meteo resets its free allowance on UTC days)."""
    day = as_utc(now).date()
    meteo = openmeteo_usage(session, day)
    calls, spend = nebius_usage(session, day)
    return Usage(day=day, openmeteo_calls=int(meteo.get("calls", 0)), openmeteo_weight=float(meteo.get("weight", 0.0)),
                 openmeteo_free=OPENMETEO_FREE_PER_DAY, nebius_calls=calls, nebius_spend_usd=round(spend, 4),
                 nebius_limit_usd=float(settings.nebius_daily_spend_limit_usd))


# ============================================================================================================= S0
@dataclass(frozen=True)
class ShadowCheck:
    """The S0 settlement check for one day: state and how many tester forecasts were scored. No numbers."""

    station: str
    target_date: date
    state: str  # waiting | settled | void
    expected_at: datetime
    settled_at: datetime | None
    source_label: str | None
    testers_scored: int
    testers_total: int


def shadow_checks(session: Session, limit: int = SHADOW_SHOWN) -> list[ShadowCheck]:
    """The newest `limit` shadow questions (S0) with their settlement state and scored tester forecasts."""
    questions = session.scalars(select(Question).where(Question.is_shadow.is_(True))
                                .order_by(Question.target_date.desc(), Question.id.desc()).limit(limit)).all()
    checks = []
    for question in questions:
        settlement = session.scalars(select(Settlement).where(Settlement.question_id == question.id)).first()
        total = session.scalar(select(func.count(Forecast.id)).where(Forecast.question_id == question.id)) or 0
        scored = session.scalar(select(func.count(Score.id)).join(Forecast, Score.forecast_id == Forecast.id)
                                .where(Forecast.question_id == question.id)) or 0
        if settlement is None:
            state, settled_at, label = "waiting", None, None
        elif settlement.outcome is None:
            state, settled_at, label = "void", as_utc(settlement.settled_at), None
        else:
            source = settlement.source or ""
            state, settled_at = "settled", as_utc(settlement.settled_at)
            label = SETTLED_FROM.get(source, source)
        checks.append(ShadowCheck(station=question.station, target_date=question.target_date, state=state,
                                  expected_at=expected_settlement_utc(question), settled_at=settled_at,
                                  source_label=label, testers_scored=int(scored), testers_total=int(total)))
    return checks


# ========================================================================================================= report
@dataclass(frozen=True)
class StatusReport:
    """Everything `/status` shows (read in one session)."""

    now: datetime
    jobs: list[JobSummary]
    sources: list[SourceRow]
    linq: LinqExpiry
    contacts: players.ContactCounts
    usage: Usage
    alerts: alerts.AlertsOverview
    shadow: list[ShadowCheck]


def build_status(session: Session, settings: Settings, job_names: list[str], now: datetime) -> StatusReport:
    """Read every status fact from the database and settings at `now`."""
    return StatusReport(
        now=as_utc(now),
        jobs=job_summaries(session, job_names),
        sources=[*weather_rows(session), nebius_row(session, settings), linq_row(session)],
        linq=linq_expiry(settings),
        contacts=players.contact_counts(session, settings.public_player_cap),
        usage=usage_today(session, settings, now),
        alerts=alerts.alerts_overview(session, settings),
        shadow=shadow_checks(session),
    )


def _iso(value: datetime | None) -> str | None:
    return iso_utc(value) if value is not None else None


def _scheduler_state(request: Request, now: datetime) -> dict[str, bool]:
    state = request.app.state
    service = getattr(state, "scheduler", None)
    return {
        "enabled": bool(state.settings.scheduler_enabled),
        "running": bool(service is not None and service.running),
        "leader": bool(state.lease.is_leader(now)),
    }


def _read(request: Request, now: datetime) -> StatusReport:
    state = request.app.state
    with session_scope(state.session_factory) as session:
        return build_status(session, state.settings, state.job_registry.names(), now)


def report_json(report: StatusReport) -> dict[str, Any]:
    """The report as JSON-safe data (times as `YYYY-MM-DDTHH:MM:SSZ`)."""
    jobs = []
    for summary in report.jobs:
        row = asdict(summary)
        row["last_run_at"] = _iso(summary.last_run_at)
        row["last_success_at"] = _iso(summary.last_success_at)
        jobs.append(row)
    return {
        "jobs": jobs,
        "sources": [{"source": row.key, "label": row.label,
                     "last_success": [{"where": e.where, "at": iso_utc(e.at), "detail": e.detail}
                                      for e in row.entries]} for row in report.sources],
        "linq": {"expires_at": _iso(report.linq.at), "configured": report.linq.configured,
                 "covers_judging": report.linq.covers_judging},
        "contacts": {"public": report.contacts.public, "cap": report.contacts.cap,
                     "testers": report.contacts.testers, "reserved": RESERVED_CONTACTS,
                     "capped": report.contacts.capped},
        "usage": {"day_utc": report.usage.day.isoformat(),
                  "openmeteo": {"calls": report.usage.openmeteo_calls, "weight": report.usage.openmeteo_weight,
                                "free_per_day": report.usage.openmeteo_free},
                  "nebius": {"calls": report.usage.nebius_calls, "spend_usd": report.usage.nebius_spend_usd,
                             "limit_usd": report.usage.nebius_limit_usd}},
        "alerts": {"configured": report.alerts.configured, "last_sent_at": _iso(report.alerts.last_sent_at),
                   "last_sent_job": report.alerts.last_sent_job, "last_test_at": _iso(report.alerts.last_test_at),
                   "last_test_ok": report.alerts.last_test_ok},
        "shadow": [{"station": c.station, "target_date": c.target_date.isoformat(), "state": c.state,
                    "expected_at": iso_utc(c.expected_at), "settled_at": _iso(c.settled_at),
                    "source": c.source_label, "testers_scored": c.testers_scored, "testers_total": c.testers_total}
                   for c in report.shadow],
    }


# ========================================================================================================== routes
@router.get("/status.json")
def status_json(request: Request) -> JSONResponse:
    """Scheduler state and every status fact as JSON. 503 (no facts) if the DB can't be read."""
    now = as_utc(request.app.state.clock())
    scheduler = _scheduler_state(request, now)
    try:
        report = _read(request, now)
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "now": iso_utc(now), "scheduler": scheduler, "error": type(exc).__name__},
            status_code=503,
        )
    return JSONResponse({"ok": True, "now": iso_utc(now), "scheduler": scheduler, **report_json(report)})


@router.get("/status", response_class=HTMLResponse)
def status_page(request: Request) -> HTMLResponse:
    """The public status page (OPS-2, no login). 503 with a plain notice if the DB can't be read."""
    now = as_utc(request.app.state.clock())
    scheduler = _scheduler_state(request, now)
    registry: JobRegistry = request.app.state.job_registry
    try:
        report = _read(request, now)
    except Exception:
        response = render(request, "status.html", report=None, scheduler=scheduler, now=now)
        response.status_code = 503
        return response
    intervals = {spec.name: spec.every for spec in registry}
    job_rows = [(summary, JOB_PURPOSES.get(summary.job, ""), every_label(intervals.get(summary.job)), *job_state(summary))
                for summary in report.jobs]
    return render(request, "status.html", report=report, scheduler=scheduler, now=now, job_rows=job_rows,
                  reserved=RESERVED_CONTACTS, judging_ends=JUDGING_ENDS_UTC)

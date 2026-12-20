"""Admin routes (SPEC §6.3): bearer `ADMIN_TOKEN`, 401 otherwise, never linked publicly.

`require_admin` guards the whole router. Fail closed: with no `ADMIN_TOKEN` configured every admin call is 401.
T05: the guard and `GET /admin/jobs`. T07: `POST /admin/seed-shadow` (S0, idempotent) and `GET /admin/shadow`.
T09: `tester_p` on seed-shadow (the `autopilot-tester` forecast), `POST /admin/shadow/attach-testers` (scores at once
when S0 is already settled) and `POST /admin/settlements/{question_id}/resend` (`force=1`: testers only, fresh key).
T16: `POST /admin/alerts/test` (one test post to `ALERT_WEBHOOK_URL`). T12: `POST /admin/linq/ensure-webhook` (create
or verify our Linq webhook subscription; the creation-only signing secret goes straight to `app_kv` and is never
returned). T19: `GET /admin/export/replay?date=` (the Blind Replay v2 document for that date's settled live rounds,
read-only; `scripts/build_replay_v2.py` fetches it). T21: `GET /admin/export/usage[?change_at=]` (PROG-4: text
parse-error rates from the event log, aggregates only; `scripts/usage_metrics.py` fetches it). T23:
`GET /admin/export/evidence` (USR-1…USR-4: outside-player totals with tester exclusions, daily table, invite tags,
consented quotes, de-identified records; `scripts/evidence_summary.py` fetches it). Later cards add the other §6.3
commands.

Admin JSON may show a shadow question's baseline: shadow questions never reach players (I15), and admin isn't a
player surface. Player ids only — never phone numbers or chat ids.
"""

from __future__ import annotations

import asyncio
import hmac
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.channels import web
from app.channels.linq import webhooks as linq_webhooks
from app.data.http import make_client
from app.db import lease_holder, session_scope, utcnow
from app.deps import db_session
from app.jobs.scheduler import LEASE_NAME
from app.models import Forecast, JobRun, MessageLog, Question, Score, Settlement
from app.ops import alerts
from app.services import evidence, notify, replay, replay_export, shadow, slate, usage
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


# ------------------------------------------------------------------------------------------------- S0 shadow (T07)
def _shadow_json(session: Session, question: Question) -> dict[str, Any]:
    """One shadow question with its latest snapshot, settlement (T09) and forecasts with their scores (T09)."""
    snapshot = slate.latest_snapshot(session, question.id)
    settlement = session.scalars(select(Settlement).where(Settlement.question_id == question.id)).first()
    forecasts = list(session.scalars(select(Forecast).where(Forecast.question_id == question.id)
                                     .order_by(Forecast.id)))
    scores = {s.forecast_id: s for s in session.scalars(
        select(Score).where(Score.forecast_id.in_([f.id for f in forecasts])))} if forecasts else {}
    return {
        "question": {
            "id": question.id, "code": question.code, "station": question.station,
            "target_date": question.target_date.isoformat(), "threshold_f": question.threshold_f,
            "status": question.status, "is_shadow": question.is_shadow, "opens_at": _iso(question.opens_at),
            "lock_deadline": _iso(question.lock_deadline),
        },
        "snapshot": None if snapshot is None else {
            "id": snapshot.id, "version": snapshot.version, "created_at": _iso(snapshot.created_at),
            "anchor": snapshot.nbm_model or "ncep_nbm_conus", "nbm_value_f": snapshot.nbm_value_f,
            "nbm_run_utc": _iso(snapshot.nbm_run_utc), "ens_families": snapshot.ens_families,
            "members_used": snapshot.members_used, "method": snapshot.method, "p_ref": snapshot.p_ref,
            "p_raw": snapshot.p_raw, "k_raw": snapshot.k_raw, "m_raw": snapshot.m_raw,
        },
        "settlement": None if settlement is None else {
            "observed_f": settlement.observed_f, "outcome": settlement.outcome, "source": settlement.source,
            "product_id": settlement.product_id, "product_ts_utc": _iso(settlement.product_ts_utc),
            "settled_at": _iso(settlement.settled_at), "void_reason": settlement.void_reason,
        },
        "forecasts": [
            {"id": f.id, "player_id": f.player_id, "p": f.p, "origin": f.origin, "locked_at": _iso(f.locked_at),
             "snapshot_id": f.snapshot_id,
             "score": None if f.id not in scores else {
                 "brier": scores[f.id].brier, "brier_ref": scores[f.id].brier_ref,
                 "brier_raw": scores[f.id].brier_raw, "edge": scores[f.id].edge}}
            for f in forecasts
        ],
        "texts": _texts_json(session, question.id),
    }


def _texts_json(session: Session, question_id: int) -> list[dict[str, Any]]:
    """Settlement text rows for a question: key, player id, status, times (never a body or a phone number)."""
    rows = session.scalars(select(MessageLog).where(MessageLog.question_id == question_id,
                                                    MessageLog.kind == notify.KIND_SETTLEMENT)
                           .order_by(MessageLog.id))
    return [{"key": r.idempotency_key, "player_id": r.player_id, "status": r.status, "created_at": _iso(r.created_at),
             "sent_at": _iso(r.sent_at), "error": r.error} for r in rows]


@router.post("/seed-shadow")
def admin_seed_shadow(
    request: Request,
    station: str = Query(..., min_length=3, max_length=8),
    day: date = Query(..., alias="date"),
    tester_p: float | None = Query(None, ge=0.0, le=1.0),
) -> dict[str, Any]:
    """Seed S0 for (station, date): a closed shadow daily-high question with a snapshot (SPEC §5.1). Idempotent: a
    second call returns the same question with `created: false`. With `tester_p`, the built-in `autopilot-tester`
    player also gets one `admin_shadow` forecast on it (first one stands; scored at once if S0 already settled)."""
    now = request.app.state.clock()
    try:
        with slate.slate_transaction(request.app.state.session_factory) as session:
            question, created = slate.seed_shadow(session, station, day, now)
            tester = None
            if tester_p is not None:
                player = shadow.ensure_autopilot_tester(session, now)
                tester = shadow.add_shadow_forecast(session, question, player, tester_p, now).as_json()
            body = _shadow_json(session, question)
    except KeyError:
        raise HTTPException(status_code=400, detail="unknown station") from None
    return {"created": created, "tester_forecast": tester, **body}


@router.post("/shadow/attach-testers")
def admin_attach_testers(
    request: Request,
    day: date = Query(..., alias="date"),
    p: float = Query(..., ge=0.0, le=1.0),
    station: str | None = Query(None, min_length=3, max_length=8),
) -> dict[str, Any]:
    """Give every tester player without one an `admin_shadow` forecast `p` on that date's shadow question(s) (SPEC
    §5.1); if a question is already settled, its scores are written at once. 404 when no shadow question exists."""
    now = request.app.state.clock()
    with slate.slate_transaction(request.app.state.session_factory) as session:
        questions = shadow.shadow_questions_on(session, day, station)
        if not questions:
            raise HTTPException(status_code=404, detail="no shadow question for that date")
        results = shadow.attach_testers(session, day, p, now, station)
        return {"date": day.isoformat(), "p": p, "attached": [r.as_json() for r in results],
                "shadow": [_shadow_json(session, q) for q in questions]}


@router.post("/settlements/{question_id}/resend")
async def admin_resend_settlement(
    request: Request,
    question_id: int,
    force: bool = Query(False),
) -> dict[str, Any]:
    """Queue settlement texts again (SPEC §6.3), then send what is due outside quiet hours. Reuses each player's
    `settle-{question}-{player}` key, so only players who never got the text are queued; `force=1` re-sends to tester
    players only with a fresh `settle-{question}-{player}-r{n}` key. 404 unknown question, 409 not settled."""
    now = request.app.state.clock()
    settings = request.app.state.settings
    factory = request.app.state.session_factory
    quiet = notify.quiet_hours_from(settings.sms_quiet_hours)

    def plan() -> notify.ResendReport:
        with session_scope(factory) as session:
            question = session.get(Question, question_id)
            if question is None:
                raise HTTPException(status_code=404, detail="unknown question")
            if question.status != slate.STATUS_SETTLED:
                raise HTTPException(status_code=409, detail=f"question is {question.status}, not settled")
            return notify.plan_resend(session, question, now, quiet, force=force)

    report = await asyncio.to_thread(plan)
    sent = await notify.dispatch_due(factory, notify.notifier_from(request.app.state), now, quiet,
                                     settings.nebius_model_list)
    in_quiet = quiet.contains(now)
    return {
        "question_id": question_id, "force": force, "queued": report.queued, "requeued": report.requeued,
        "already": report.already, "quiet_hours": {"window": quiet.label(), "now_quiet": in_quiet,
                                                   "release_at": iso_utc(quiet.release_at(now))},
        "dispatch": {"sent": sent.sent, "failed": sent.failed, "skipped": sent.skipped, "held": sent.held_back,
                     "busy": sent.busy, "errors": sent.errors},
    }


@router.get("/shadow")
def admin_shadow(request: Request, session: Session = Depends(db_session)) -> dict[str, Any]:
    """Every S0 shadow question: id, status, snapshot, settlement and its (tester) forecasts with scores."""
    questions = session.scalars(select(Question).where(Question.is_shadow.is_(True))
                                .order_by(Question.target_date.desc(), Question.id.desc()))
    return {"now": iso_utc(request.app.state.clock()), "shadow": [_shadow_json(session, q) for q in questions]}


# ---------------------------------------------------------------------------------------------------- alerts (T16)
@router.post("/alerts/test")
async def admin_alerts_test(request: Request) -> JSONResponse:
    """Post one test alert to `ALERT_WEBHOOK_URL` now (no rate limit) and remember the outcome for `/status`.
    200 delivered · 409 no webhook configured · 502 the webhook didn't take it (redacted error, never the URL)."""
    settings = request.app.state.settings
    url = alerts.webhook_url(settings)
    if url is None:
        raise HTTPException(status_code=409, detail="ALERT_WEBHOOK_URL is not set")
    now = request.app.state.clock()
    version_info = request.app.state.version_info
    version = f"{version_info.get('version', 'dev')} ({str(version_info.get('sha', 'unknown'))[:7]})"
    alert = alerts.make_test_alert(now, settings, version)
    async with make_client() as client:
        delivery = await alerts.deliver(client, url, alert, settings)

    def remember() -> None:
        with session_scope(request.app.state.session_factory) as session:
            alerts.record_test(session, delivery, now)

    await asyncio.to_thread(remember)
    body = {"sent": delivery.ok, "format": delivery.format, "http_status": delivery.http_status,
            "lines": len(alert.text.splitlines()), "at": iso_utc(now)}
    if not delivery.ok:
        body["error"] = delivery.error
    return JSONResponse(body, status_code=200 if delivery.ok else 502)


# ------------------------------------------------------------------------------------------------------ Linq (T12)
@router.post("/linq/ensure-webhook")
async def admin_linq_ensure_webhook(request: Request) -> JSONResponse:
    """Create or verify the subscription for `{PUBLIC_BASE_URL}/webhooks/linq?version=2026-02-03` (SPEC §6.3),
    idempotently. 200 with `created` true/false (and `warning: missing_secret` when an existing subscription's secret
    is known to neither `LINQ_WEBHOOK_SECRET` nor `app_kv`) · 409 without `PUBLIC_BASE_URL` (https) or `LINQ_API_KEY`
    · 502 when Linq refuses. Subscriptions with other URLs are never touched; the secret is never in the response.
    Also checks that `LINQ_PHONE_NUMBER` is our Linq line (`line_check`); if not, the public text panel is hidden."""
    settings = request.app.state.settings
    base = (settings.public_base_url or "").strip()
    if not base.startswith("https://"):
        raise HTTPException(status_code=409, detail="PUBLIC_BASE_URL must be set to the public https:// address")
    client = request.app.state.linq_client
    if client is None:
        raise HTTPException(status_code=409, detail="LINQ_API_KEY is not set")
    now = request.app.state.clock()
    status, body = await linq_webhooks.ensure_webhook(client, request.app.state.session_factory, settings, now)
    body["line_check"] = await linq_webhooks.check_line(client, request.app.state.session_factory, settings, now)
    if body["line_check"] == "mismatch":
        web.hide_text_panel(request.app)
        body["line_warning"] = ("LINQ_PHONE_NUMBER is not the Linq line (GET /v3/phone_numbers); the play-by-text "
                                "panel, sms: link and QR are hidden until it is set to the line's number.")
    return JSONResponse(body, status_code=status)


# ----------------------------------------------------------------------------------------------- replay (T19)
@router.get("/export/replay")
def admin_export_replay(
    request: Request,
    day: date = Query(..., alias="date"),
    session: Session = Depends(db_session),
) -> dict[str, Any]:
    """The Blind Replay v2 document for the settled D1/D2 live questions of `date` (SPEC §5.10 v3), read-only.

    Each item: the snapshot at the lock (baseline, raw sims + family label), every configured model's last pick
    before the lock with its time (`null` = "no forecast"), the official reading and public sources. No player data.
    `ready` is true when the document has items and passes the same checks the site runs before serving it;
    `skipped` says why a question was left out (e.g. not settled yet)."""
    document = replay_export.export_replay(session, day, request.app.state.settings.nebius_model_list,
                                           request.app.state.clock())
    problem = None
    if replay_export.is_export_ready(document):
        try:
            replay.parse_deck(document)
        except replay.ReplayDataError as exc:
            problem = str(exc)
    else:
        problem = "no settled live question for that date yet"
    return {"ready": problem is None, "problem": problem, "document": document}


# ------------------------------------------------------------------------------------------------ usage (T21)
@router.get("/export/usage")
def admin_export_usage(
    request: Request,
    change_at: datetime | None = Query(None, description="ISO time with a zone, e.g. 2026-12-20T02:00:00Z"),
    session: Session = Depends(db_session),
) -> dict[str, Any]:
    """PROG-4 usage metric (read-only, aggregates only): the share of answer texts that didn't lock, re-read by the v3
    parser and by today's, per cohort (outside players, testers); with `change_at`, answer texts and ASK_NUMBER
    replies before vs at/after it. No message text, ids or phone numbers."""
    if change_at is not None and (change_at.tzinfo is None or change_at.utcoffset() is None):
        raise HTTPException(status_code=422, detail="change_at needs a time zone (end it with Z)")
    return usage.usage_metrics(session, request.app.state.clock(), change_at)


# --------------------------------------------------------------------------------------------- evidence (T23)
@router.get("/export/evidence")
def admin_export_evidence(request: Request, session: Session = Depends(db_session)) -> dict[str, Any]:
    """USR-4 evidence (read-only): outside players, answers and settled answers with the excluded testers beside
    each total, a daily new/active table (Eastern dates), invite tags, text contacts, feedback with up to 3 consented
    quotes, and de-identified player records (USR-1). No ids, chat ids, hashes or phone numbers."""
    settings = request.app.state.settings
    return evidence.evidence_export(session, request.app.state.clock(), settings.public_player_cap)

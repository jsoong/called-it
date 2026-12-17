"""Failure alerts (OPS-3, SPEC §8.3): when any registered job has failed twice in a row, post a ≤ 10-line message to
`ALERT_WEBHOOK_URL`, at most once per job per hour.

- `failing_jobs` reads `job_runs`: a job alerts when its latest *finished* run failed with `consecutive_failures ≥ 2`.
  Only registered jobs count (a retired job's last streak never pages anyone).
- `job_alert` / `make_test_alert` build the message (pure): title + body lines, ≤ 10 lines in total. The error text is
  the redacted `Type: message` that `run_job` stored, flattened to one line, re-redacted for secret setting values
  and anything phone-shaped, and cut to `MAX_ERROR_CHARS`.
- `webhook_request` formats it like the autopilot's notifier: Discord (`content`), Slack (`text`), anything else
  ntfy-style (plain-text body, `Title`/`Priority`/`Tags` headers).
- `deliver` posts it and never raises; a failed post is reported with redacted error text (never the URL, which is
  a secret: Discord and Slack URLs carry their token).
- `check_and_alert` runs inside the `alerts_check` job (every 5 min, leader only). The per-job rate limit lives in
  `app_kv` (`alert_state:<job>`), so it survives deploys; only a delivered alert starts the hour.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.channels.formatting import when_label
from app.config import Settings
from app.db import session_scope
from app.jobs.scheduler import describe_error, secret_values
from app.models import AppKV, JobRun
from app.timeutil import as_utc

log = logging.getLogger(__name__)

PROJECT = "Called It"
ALERT_AFTER_FAILURES = 2  # OPS-3: "fails twice consecutively"
ALERT_EVERY = timedelta(hours=1)  # SPEC §8.3: once per job per hour
MAX_LINES = 10
MAX_ERROR_CHARS = 300
STATE_PREFIX = "alert_state:"
LAST_TEST_KEY = "alerts:last_test"
LAST_SENT_KEY = "alerts:last_sent"
DISPLAY_TZ = "America/New_York"
POST_TIMEOUT = httpx.Timeout(10.0, connect=5.0)

FORMAT_DISCORD, FORMAT_SLACK, FORMAT_NTFY = "discord", "slack", "ntfy"
LEVEL_HIGH, LEVEL_TEST = "high", "test"

# Same shapes as the repo's phone scan (SPEC §9): `+1` and ten digits, separated US numbers, any `+` E.164 number.
_PHONE_SHAPES = (
    re.compile(r"\+\d{8,15}"),
    re.compile(r"(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"),
)
_WHITESPACE = re.compile(r"\s+")


# ================================================================================================== what failed
@dataclass(frozen=True)
class JobFailure:
    """A job whose latest finished run failed `consecutive_failures` times in a row."""

    job: str
    run_id: int
    consecutive_failures: int
    error: str | None
    last_failed_at: datetime
    failing_since: datetime
    last_success_at: datetime | None


def failing_jobs(session: Session, job_names: Sequence[str],
                 threshold: int = ALERT_AFTER_FAILURES) -> list[JobFailure]:
    """Registered jobs (in `job_names` order) whose latest finished run failed at least `threshold` times in a row.
    A run still in progress doesn't hide the streak before it."""
    failures = []
    for name in job_names:
        latest = session.scalars(
            select(JobRun).where(JobRun.job == name, JobRun.ok.is_not(None))
            .order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(1)
        ).first()
        if latest is None or latest.ok is not False or latest.consecutive_failures < threshold:
            continue
        last_success = session.scalars(
            select(JobRun).where(JobRun.job == name, JobRun.ok.is_(True))
            .order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(1)
        ).first()
        since_query = select(func.min(JobRun.started_at)).where(JobRun.job == name, JobRun.ok.is_(False))
        if last_success is not None:
            since_query = since_query.where(JobRun.started_at > last_success.started_at)
        since = session.scalar(since_query)
        failures.append(JobFailure(
            job=name,
            run_id=latest.id,
            consecutive_failures=latest.consecutive_failures,
            error=latest.error,
            last_failed_at=as_utc(latest.finished_at or latest.started_at),
            failing_since=as_utc(since) if since is not None else as_utc(latest.started_at),
            last_success_at=as_utc(last_success.finished_at or last_success.started_at)
            if last_success is not None else None,
        ))
    return failures


# ===================================================================================================== messages
@dataclass(frozen=True)
class Alert:
    """One alert: a title line plus body lines (≤ `MAX_LINES` lines together) and a level (`high` or `test`)."""

    title: str
    lines: tuple[str, ...]
    level: str = LEVEL_HIGH

    def __post_init__(self) -> None:
        if 1 + len(self.lines) > MAX_LINES:
            raise ValueError(f"an alert has at most {MAX_LINES} lines")
        if any("\n" in line for line in (self.title, *self.lines)):
            raise ValueError("alert lines are single lines")

    @property
    def body(self) -> str:
        """The body lines joined with newlines (what ntfy shows under the title)."""
        return "\n".join(self.lines)

    @property
    def text(self) -> str:
        """Title and body as one plain-text message (≤ 10 lines)."""
        return "\n".join((self.title, *self.lines))


def stamp(moment: datetime) -> str:
    """`2026-12-18 06:15 UTC (Fri Dec 18, 1:15 AM EST)`: UTC for the logs, Eastern for reading at a glance."""
    moment = as_utc(moment)
    return f"{moment:%Y-%m-%d %H:%M} UTC ({when_label(moment, DISPLAY_TZ)})"


def clean_error(error: str | None, settings: Settings | None = None) -> str:
    """A stored job error made safe and short for an alert: one line, secret setting values → `***`, anything
    phone-shaped → `[phone]`, at most `MAX_ERROR_CHARS` characters. `None`/empty → `"(no error text)"`."""
    text = _WHITESPACE.sub(" ", error or "").strip()
    if not text:
        return "(no error text)"
    for value in secret_values(settings) if settings is not None else []:
        text = text.replace(value, "***")
    for pattern in _PHONE_SHAPES:
        text = pattern.sub("[phone]", text)
    return text if len(text) <= MAX_ERROR_CHARS else text[: MAX_ERROR_CHARS - 1] + "…"


def status_url(settings: Settings) -> str:
    """Where the public status page lives: `{PUBLIC_BASE_URL}/status`, or `/status` when the base URL is unset."""
    base = (settings.public_base_url or "").strip().rstrip("/")
    return f"{base}/status" if base else "/status"


def job_alert(failure: JobFailure, now: datetime, settings: Settings) -> Alert:
    """The failure message for one job: job, consecutive failures, error, since when, last success, `/status` link
    and when the next reminder may come (8 lines)."""
    last_success = stamp(failure.last_success_at) if failure.last_success_at is not None else "never"
    return Alert(
        title=f"{PROJECT}: {failure.job} failed {failure.consecutive_failures} times in a row",
        lines=(
            f"Job: {failure.job}",
            f"Consecutive failures: {failure.consecutive_failures}",
            f"Error: {clean_error(failure.error, settings)}",
            f"Failing since: {stamp(failure.failing_since)}",
            f"Last success: {last_success}",
            f"Status: {status_url(settings)}",
            f"Next reminder: not before {stamp(as_utc(now) + ALERT_EVERY)} if it still fails",
        ),
    )


def make_test_alert(now: datetime, settings: Settings, version: str | None = None) -> Alert:
    """The `/admin/alerts/test` message: proves the webhook works and states the alert rule (5 lines)."""
    lines = [
        "Test alert: failure alerts reach this channel.",
        f"Sent: {stamp(now)}",
        f"Rule: any job failing {ALERT_AFTER_FAILURES} times in a row, at most once per job per hour.",
        f"Status: {status_url(settings)}",
    ]
    if version:
        lines.append(f"Deployed: {version}")
    return Alert(title=f"{PROJECT}: test alert", lines=tuple(lines), level=LEVEL_TEST)


# ===================================================================================================== delivery
@dataclass(frozen=True)
class WebhookRequest:
    """What to POST: the format we picked from the URL, headers and the raw body bytes."""

    format: str
    headers: dict[str, str]
    content: bytes


def webhook_format(url: str) -> str:
    """`discord`, `slack` or `ntfy` (the default: plain text body with headers) from the webhook URL."""
    lowered = url.lower()
    if "discord.com/api/webhooks" in lowered or "discordapp.com/api/webhooks" in lowered:
        return FORMAT_DISCORD
    if "hooks.slack.com" in lowered:
        return FORMAT_SLACK
    return FORMAT_NTFY


def webhook_request(url: str, alert: Alert) -> WebhookRequest:
    """The POST for `alert` in the format `url` expects (the same three formats the autopilot's notifier uses)."""
    kind = webhook_format(url)
    if kind == FORMAT_DISCORD:
        body = json.dumps({"content": f"**{alert.title}**\n{alert.body}"[:1900]})
        return WebhookRequest(kind, {"Content-Type": "application/json"}, body.encode("utf-8"))
    if kind == FORMAT_SLACK:
        body = json.dumps({"text": f"*{alert.title}*\n{alert.body}"[:3000]})
        return WebhookRequest(kind, {"Content-Type": "application/json"}, body.encode("utf-8"))
    headers = {
        "Title": alert.title.encode("ascii", "replace").decode("ascii")[:200],
        "Priority": "4" if alert.level == LEVEL_HIGH else "3",
        "Tags": "warning" if alert.level == LEVEL_HIGH else "white_check_mark",
        "Content-Type": "text/plain; charset=utf-8",
    }
    return WebhookRequest(kind, headers, alert.body.encode("utf-8"))


@dataclass(frozen=True)
class Delivery:
    """Outcome of one POST: `ok` on a 2xx; `error` is redacted text (never the URL)."""

    ok: bool
    format: str
    http_status: int | None = None
    error: str | None = None


async def deliver(client: httpx.AsyncClient, url: str, alert: Alert, settings: Settings) -> Delivery:
    """POST `alert` to `url` once (no retries: the next check retries). Never raises."""
    request = webhook_request(url, alert)
    try:
        response = await client.post(url, content=request.content, headers=request.headers, timeout=POST_TIMEOUT)
    except Exception as exc:  # network trouble must not break the job; the text is redacted (URL is a secret)
        return Delivery(ok=False, format=request.format, error=describe_error(exc, settings))
    if 200 <= response.status_code < 300:
        return Delivery(ok=True, format=request.format, http_status=response.status_code)
    return Delivery(ok=False, format=request.format, http_status=response.status_code,
                    error=f"webhook answered HTTP {response.status_code}")


def webhook_url(settings: Settings) -> str | None:
    """`ALERT_WEBHOOK_URL` (stripped), or `None` when unset."""
    secret = settings.alert_webhook_url
    value = secret.get_secret_value().strip() if secret is not None else ""
    return value or None


# ================================================================================================== rate limit
def state_key(job: str) -> str:
    """`app_kv` key of the alert state for `job`."""
    return f"{STATE_PREFIX}{job}"


def _get(session: Session, key: str) -> dict[str, Any] | None:
    row = session.get(AppKV, key)
    return row.value if row is not None and isinstance(row.value, dict) else None


def _put(session: Session, key: str, value: dict[str, Any], now: datetime) -> None:
    row = session.get(AppKV, key)
    if row is None:
        session.add(AppKV(key=key, value=value, updated_at=as_utc(now)))
    else:
        row.value = value
        row.updated_at = as_utc(now)
    session.flush()


def last_sent_at(session: Session, job: str) -> datetime | None:
    """When an alert for `job` was last delivered (`None`: never, or an unreadable record)."""
    state = _get(session, state_key(job))
    try:
        return as_utc(datetime.fromisoformat(state["last_sent_at"])) if state else None
    except (KeyError, TypeError, ValueError):
        return None


def is_due(last_sent: datetime | None, now: datetime) -> bool:
    """True when no alert for this job went out in the last `ALERT_EVERY` (one hour)."""
    return last_sent is None or as_utc(now) - as_utc(last_sent) >= ALERT_EVERY


def record_sent(session: Session, failure: JobFailure, now: datetime) -> None:
    """Start the job's hour: remember when, for which run and at which streak an alert went out."""
    previous = _get(session, state_key(failure.job)) or {}
    _put(session, state_key(failure.job), {
        "last_sent_at": as_utc(now).isoformat(),
        "run_id": failure.run_id,
        "consecutive_failures": failure.consecutive_failures,
        "count": int(previous.get("count", 0)) + 1,
    }, now)
    _put(session, LAST_SENT_KEY, {"at": as_utc(now).isoformat(), "job": failure.job}, now)


def record_test(session: Session, delivery: Delivery, now: datetime) -> None:
    """Remember the latest `/admin/alerts/test` outcome (shown on `/status` as time + delivered or not)."""
    _put(session, LAST_TEST_KEY, {"at": as_utc(now).isoformat(), "ok": delivery.ok}, now)


@dataclass(frozen=True)
class AlertsOverview:
    """What `/status` may say about alerts: configured or not, last alert (time + job), last test (time + ok)."""

    configured: bool
    last_sent_at: datetime | None
    last_sent_job: str | None
    last_test_at: datetime | None
    last_test_ok: bool | None


def alerts_overview(session: Session, settings: Settings) -> AlertsOverview:
    """Alert state for the status page (no URL, no error text)."""
    sent = _get(session, LAST_SENT_KEY) or {}
    test = _get(session, LAST_TEST_KEY) or {}
    return AlertsOverview(
        configured=webhook_url(settings) is not None,
        last_sent_at=_parse_time(sent.get("at")),
        last_sent_job=str(sent["job"]) if sent.get("job") else None,
        last_test_at=_parse_time(test.get("at")),
        last_test_ok=bool(test["ok"]) if "ok" in test else None,
    )


def _parse_time(value: Any) -> datetime | None:
    try:
        return as_utc(datetime.fromisoformat(value)) if isinstance(value, str) else None
    except ValueError:
        return None


# ======================================================================================================= checks
@dataclass
class AlertReport:
    """One `alerts_check` pass: jobs alerted, held back by the hourly limit, not delivered, or not sendable."""

    sent: list[str] = field(default_factory=list)
    rate_limited: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # job → redacted delivery error
    unconfigured: list[str] = field(default_factory=list)  # due, but ALERT_WEBHOOK_URL is unset

    def summary(self) -> str:
        """One log line."""
        return (f"sent {self.sent or '-'}, rate-limited {self.rate_limited or '-'}, "
                f"failed {sorted(self.failed) or '-'}, no webhook {self.unconfigured or '-'}")


def _due_failures(factory: sessionmaker[Session], job_names: Sequence[str],
                  now: datetime) -> tuple[list[JobFailure], list[str]]:
    with session_scope(factory) as session:
        due, limited = [], []
        for failure in failing_jobs(session, job_names):
            (due if is_due(last_sent_at(session, failure.job), now) else limited).append(failure)
        return due, [f.job for f in limited]


def _record_sent(factory: sessionmaker[Session], failure: JobFailure, now: datetime) -> None:
    with session_scope(factory) as session:
        record_sent(session, failure, now)


async def check_and_alert(factory: sessionmaker[Session], client: httpx.AsyncClient, settings: Settings,
                          job_names: Sequence[str], now: datetime) -> AlertReport:
    """Alert on every registered job that failed ≥ 2 times in a row, at most once per job per hour (SPEC §8.3).

    No `ALERT_WEBHOOK_URL` → nothing is posted, each due job is logged and listed as `unconfigured`, and the hour
    doesn't start (so the first alert goes out as soon as the URL is set). A failed post leaves the job due, so the
    next check (5 min later) tries again.
    """
    report = AlertReport()
    due, report.rate_limited = await asyncio.to_thread(_due_failures, factory, job_names, now)
    url = webhook_url(settings)
    for failure in due:
        alert = job_alert(failure, now, settings)
        if url is None:
            report.unconfigured.append(failure.job)
            log.warning("alert due but ALERT_WEBHOOK_URL is not set: %s", alert.title)
            continue
        delivery = await deliver(client, url, alert, settings)
        if delivery.ok:
            await asyncio.to_thread(_record_sent, factory, failure, now)
            report.sent.append(failure.job)
            log.warning("alert sent: %s", alert.title)
        else:
            report.failed[failure.job] = delivery.error or "not delivered"
            log.error("alert not delivered (%s): %s", delivery.error, alert.title)
    return report

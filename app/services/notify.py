"""Settlement texts (SPEC §5.7, §6.2; CORE-6, I9, I10, I16): queue, quiet hours, dispatch, resend.

The notifier interface hands each SMS player their `Scorecard` once per question. T12 plugs in the Linq notifier
(which renders the SETTLEMENT copy); until then `NullNotifier` sends nothing and says so (rows end `failed` with that
reason, so nothing is ever recorded as sent when it wasn't).

- **Recipients:** SMS players (`channel='sms'`, a Linq chat id, `status='active'`: STOP is honored) with a locked
  forecast on the question. Nobody else is ever messaged (inbound-first, I10). Web players see `/me` instead.
- **Once per player per question:** every text is a `message_log` row with the deterministic idempotency key
  `settle-{question}-{player}` (unique), created when the question settles. A retry reuses the key (it also travels in
  the message body for Linq's own dedupe, T12), so a crash or a second dispatcher can't text anyone twice.
- **Quiet hours** (`SMS_QUIET_HOURS`, default `23:00-07:30` ET): a text that comes due inside the window is created
  `held`; outside it `pending`. `dispatch_due` sends `pending` and `held` rows only outside the window — right after
  settling, and every 5 min from `flush_held_messages`, so held texts go out at 07:30 ET.
- **Resend** (`/admin/settlements/{id}/resend`): reuses each player's key, so only players who never got the text
  (no row, or `failed`/`skipped`) are queued again; `force=1` re-sends to **tester** players only with a fresh key
  `settle-{question}-{player}-r{n}`. Quiet hours still apply.

Message bodies are never stored (no phone numbers in logs, NFR-4): a held text is rebuilt from storage when sent.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time as clock_time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.quiet_hours import DEFAULT_QUIET_HOURS, QuietHours, parse_quiet_hours
from app.db import session_scope
from app.models import Forecast, MessageLog, Player, Question
from app.services.leaderboard import Scorecard, scorecard
from app.services.play import ModelNames
from app.timeutil import as_utc

log = logging.getLogger(__name__)

KIND_SETTLEMENT = "settlement"
DIRECTION_OUT = "out"
STATUS_SENT, STATUS_HELD, STATUS_PENDING, STATUS_FAILED, STATUS_SKIPPED = "sent", "held", "pending", "failed", "skipped"
DUE_STATUSES = (STATUS_PENDING, STATUS_HELD)
RETRYABLE_STATUSES = (STATUS_FAILED, STATUS_SKIPPED)
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")  # SPEC §6.2 / I16: no colons, ≤ 255 chars
NO_TRANSPORT = "no SMS transport configured (LINQ_API_KEY is not set)"
# Chats we never text (SPEC §6.2 "don't send to unhealthy chats"): Linq's CRITICAL health, and our own mark after a
# 403 or "chat unavailable" on send (T12). The next inbound text from the chat replaces the mark with Linq's status.
CHAT_BLOCKED = "BLOCKED"
UNHEALTHY_CHAT = frozenset({"CRITICAL", CHAT_BLOCKED})
_MAX_DISPATCH_ROUNDS = 5

_DISPATCH_LOCK = threading.Lock()  # one dispatcher at a time in this process (the lease covers other processes)


# ================================================================================================== interface
@dataclass(frozen=True)
class SettlementNotice:
    """One settlement text to send: who (player id + Linq chat id), the idempotency key, and the scorecard."""

    message_id: int
    idempotency_key: str
    player_id: int
    chat_id: str
    scorecard: Scorecard


@dataclass(frozen=True)
class SendOutcome:
    """What the transport said: `ok`, Linq's message id, an error, and how long the send took."""

    ok: bool
    linq_message_id: str | None = None
    error: str | None = None
    latency_ms: int | None = None


class Notifier(Protocol):
    """A transport for settlement texts (T12: Linq). Must send `notice.idempotency_key` with the message."""

    async def send_settlement(self, notice: SettlementNotice) -> SendOutcome:
        """Send one settlement text; never raise for transport errors (return `ok=False`)."""
        ...


class NullNotifier:
    """The notifier before T12: sends nothing and reports that honestly (`ok=False`)."""

    async def send_settlement(self, notice: SettlementNotice) -> SendOutcome:
        """Nothing is sent; the row is marked `failed` with `NO_TRANSPORT`."""
        return SendOutcome(ok=False, error=NO_TRANSPORT)


def notifier_from(holder: Any) -> Notifier:
    """`holder.notifier` (the app state or a job context) or a `NullNotifier`."""
    notifier = getattr(holder, "notifier", None)
    return notifier if notifier is not None else NullNotifier()


def quiet_hours_from(text: str | None) -> QuietHours:
    """`SMS_QUIET_HOURS` parsed; a malformed value falls back to the default `23:00-07:30` ET (logged), never to
    "no quiet hours" (nobody gets a 1 AM text because of a typo)."""
    try:
        return parse_quiet_hours(text or DEFAULT_QUIET_HOURS)
    except (ValueError, KeyError):
        log.warning("SMS_QUIET_HOURS %r is not HH:MM-HH:MM; using %s", text, DEFAULT_QUIET_HOURS)
        return parse_quiet_hours(DEFAULT_QUIET_HOURS)


def settlement_key(question_id: int, player_id: int, resend: int | None = None) -> str:
    """`settle-{question}-{player}`, or `settle-{question}-{player}-r{n}` for a forced resend (SPEC §6.2)."""
    key = f"settle-{int(question_id)}-{int(player_id)}" + (f"-r{int(resend)}" if resend is not None else "")
    if not KEY_PATTERN.match(key) or len(key) > 255:
        raise ValueError(f"bad idempotency key {key!r}")
    return key


# ======================================================================================================= queue
def eligible(player: Player | None) -> bool:
    """True for an SMS player we may text: active (STOP honored), with a Linq chat id, in a healthy chat."""
    return (player is not None and player.channel == "sms" and bool(player.linq_chat_id)
            and player.status == "active" and (player.chat_health or "").upper() not in UNHEALTHY_CHAT)


def recipients(session: Session, question: Question, testers_only: bool = False) -> list[tuple[Player, Forecast]]:
    """SMS players (eligible now) with a locked forecast on `question`, by player id."""
    query = (select(Player, Forecast).join(Forecast, Forecast.player_id == Player.id)
             .where(Forecast.question_id == question.id).order_by(Player.id))
    if testers_only:
        query = query.where(Player.is_tester.is_(True))
    return [(player, forecast) for player, forecast in session.execute(query) if eligible(player)]


def _row_by_key(session: Session, key: str) -> MessageLog | None:
    return session.scalars(select(MessageLog).where(MessageLog.idempotency_key == key).limit(1)).first()


def _new_row(session: Session, question: Question, player: Player, key: str, now: datetime,
             status: str) -> MessageLog | None:
    row = MessageLog(created_at=as_utc(now), player_id=player.id, direction=DIRECTION_OUT, kind=KIND_SETTLEMENT,
                     question_code=question.code, question_id=question.id, idempotency_key=key, status=status)
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:  # someone else created this key first: once per player per question
        return None
    return row


def _due_status(quiet: QuietHours | None, now: datetime) -> str:
    return STATUS_HELD if quiet is not None and quiet.contains(now) else STATUS_PENDING


@dataclass
class QueueReport:
    """Rows created (held or pending) and recipients that already had a row."""

    created: int = 0
    held: int = 0
    existing: int = 0
    keys: list[str] = field(default_factory=list)


def queue_settlement(session: Session, question: Question, now: datetime,
                     quiet: QuietHours | None = None) -> QueueReport:
    """Create one settlement text row per eligible SMS player with a forecast on `question` (key
    `settle-{question}-{player}`): `held` inside quiet hours, else `pending`. Existing keys are left alone."""
    report = QueueReport()
    status = _due_status(quiet, now)
    for player, _ in recipients(session, question):
        key = settlement_key(question.id, player.id)
        if _row_by_key(session, key) is not None or _new_row(session, question, player, key, now, status) is None:
            report.existing += 1
            continue
        report.created += 1
        report.held += status == STATUS_HELD
        report.keys.append(key)
    return report


@dataclass
class ResendReport:
    """What a resend queued: new keys, re-queued keys, and players who already have the text (sent or queued)."""

    force: bool
    queued: list[str] = field(default_factory=list)
    requeued: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)


def plan_resend(session: Session, question: Question, now: datetime, quiet: QuietHours | None,
                force: bool = False) -> ResendReport:
    """Queue settlement texts again (SPEC §6.3). Without `force`: each eligible player's `settle-{q}-{p}` key —
    created if missing, re-queued if it `failed`/was `skipped`, left alone if sent or already queued. With `force`:
    tester players only, each with a fresh `settle-{q}-{p}-r{n}` key."""
    report = ResendReport(force=force)
    status = _due_status(quiet, now)
    for player, _ in recipients(session, question, testers_only=force):
        if force:
            prefix = settlement_key(question.id, player.id) + "-r"
            used = session.scalars(select(MessageLog.idempotency_key)
                                   .where(MessageLog.idempotency_key.like(prefix + "%"))).all()
            n = 1 + max((int(k[len(prefix):]) for k in used if k and k[len(prefix):].isdigit()), default=0)
            key = settlement_key(question.id, player.id, resend=n)
            if _new_row(session, question, player, key, now, status) is not None:
                report.queued.append(key)
            continue
        key = settlement_key(question.id, player.id)
        row = _row_by_key(session, key)
        if row is None:
            if _new_row(session, question, player, key, now, status) is not None:
                report.queued.append(key)
        elif row.status in RETRYABLE_STATUSES:
            row.status, row.error, row.ok = status, None, None
            report.requeued.append(key)
        else:
            report.already.append(key)
    session.flush()
    return report


# ==================================================================================================== dispatch
@dataclass
class DispatchReport:
    """What one dispatch pass did. `held_back` = due rows left waiting because it is quiet hours."""

    sent: int = 0
    failed: int = 0
    skipped: int = 0
    held_back: int = 0
    busy: bool = False  # another dispatcher in this process was running; it sends everything due
    errors: list[str] = field(default_factory=list)


def due_rows(session: Session) -> list[MessageLog]:
    """Outbound settlement rows waiting to be sent (`pending` or `held`), oldest first."""
    query = (select(MessageLog).where(MessageLog.direction == DIRECTION_OUT, MessageLog.kind == KIND_SETTLEMENT,
                                      MessageLog.status.in_(DUE_STATUSES))
             .order_by(MessageLog.id))
    return list(session.scalars(query))


def _prepare(factory: sessionmaker[Session], models: ModelNames, now: datetime, done: set[int],
             report: DispatchReport) -> list[SettlementNotice]:
    """Build notices for every due row not handled in this pass; mark rows that can't be sent `skipped` (player
    stopped or unreachable) or `failed` (no scorecard), counting them in `report`."""
    notices = []
    with session_scope(factory) as session:
        for row in due_rows(session):
            if row.id in done:
                continue
            done.add(row.id)
            player = session.get(Player, row.player_id) if row.player_id is not None else None
            if not eligible(player):
                row.status, row.ok, row.error = (STATUS_SKIPPED, False,
                                                 "player not reachable by SMS (stopped, no chat, or unhealthy chat)")
                report.skipped += 1
                continue
            forecast = session.scalars(select(Forecast).where(Forecast.player_id == row.player_id,
                                                              Forecast.question_id == row.question_id)).first()
            card = scorecard(session, forecast, models) if forecast is not None else None
            if card is None:
                row.status, row.ok, row.error = STATUS_FAILED, False, "no scorecard (question not settled or scored)"
                report.failed += 1
                report.errors.append(f"{row.idempotency_key}: {row.error}")
                continue
            assert player is not None and player.linq_chat_id is not None
            notices.append(SettlementNotice(message_id=row.id, idempotency_key=row.idempotency_key or "",
                                            player_id=player.id, chat_id=player.linq_chat_id, scorecard=card))
    return notices


def _record(factory: sessionmaker[Session], message_id: int, outcome: SendOutcome, now: datetime) -> None:
    with session_scope(factory) as session:
        row = session.get(MessageLog, message_id)
        if row is None:
            return
        row.ok = outcome.ok
        row.status = STATUS_SENT if outcome.ok else STATUS_FAILED
        row.linq_message_id = outcome.linq_message_id
        row.latency_ms = outcome.latency_ms
        row.error = None if outcome.ok else (outcome.error or "send failed")[:500]
        if outcome.ok:
            row.sent_at = as_utc(now)


def _count_due(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        return len(due_rows(session))


async def dispatch_due(factory: sessionmaker[Session], notifier: Notifier, now: datetime,
                       quiet: QuietHours | None, models: ModelNames = ()) -> DispatchReport:
    """Send every due settlement text when outside quiet hours (each with its stored key); inside them, leave them
    `held`/`pending` for `flush_held_messages`. Never raises for a send; failures are recorded on the row."""
    report = DispatchReport()
    now = as_utc(now)
    if quiet is not None and quiet.contains(now):
        report.held_back = await asyncio.to_thread(_count_due, factory)
        return report
    if not _DISPATCH_LOCK.acquire(blocking=False):
        report.busy = True
        return report
    try:
        done: set[int] = set()
        for _ in range(_MAX_DISPATCH_ROUNDS):  # rows queued while we were sending are picked up too
            notices = await asyncio.to_thread(_prepare, factory, models, now, done, report)
            if not notices:
                break
            for notice in notices:
                started = clock_time.perf_counter()
                try:
                    outcome = await notifier.send_settlement(notice)
                except Exception as exc:  # a broken transport must not stop the other texts
                    outcome = SendOutcome(ok=False, error=f"{type(exc).__name__}: {exc}"[:300])
                if outcome.latency_ms is None:
                    outcome = SendOutcome(outcome.ok, outcome.linq_message_id, outcome.error,
                                          int((clock_time.perf_counter() - started) * 1000))
                await asyncio.to_thread(_record, factory, notice.message_id, outcome, now)
                if outcome.ok:
                    report.sent += 1
                else:
                    report.failed += 1
                    report.errors.append(f"{notice.idempotency_key}: {outcome.error}")
    finally:
        _DISPATCH_LOCK.release()
    return report

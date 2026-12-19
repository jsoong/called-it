"""Usage metrics from the event log (PROG-4, T21): how often a text that answers a question can't be read.

An **answer text** is an inbound text the bot logged as an answer (`message_log`, direction `in`, kind `answer`) for a
question the player had not locked before it arrived (the text that locks counts; later texts don't). Its words
come from the stored, sanitized webhook payload (`webhook_events`, phone numbers already scrubbed).

Two views of the same log, each split into outside players and testers (USR-2: testers never count as outside):

- **parse errors, re-read**: every answer text read again by the v3 parser (`extended=False`) and by today's parser,
  so the before/after compares the very same texts. `newly_read` counts what the v4 rule reads (ratios, words).
- **by period** (`change_at` given): answer texts and ASK_NUMBER replies before vs at/after that time (for example
  when a fix went live), as the players actually saw them.

Aggregates only: no message text, ids, chat ids or phone numbers ever leave this module (NFR-4).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.parser import REASON_RATIO, REASON_WORDS, parse_probability
from app.models import Forecast, MessageLog, Player, WebhookEvent
from app.timeutil import as_utc, iso_utc

KIND_ANSWER = "answer"  # the inbound `message_log.kind` the bot writes for a text that answers a question
KIND_ASK_NUMBER = "ask_number"  # the outbound kind of the ASK_NUMBER reply (`linq/messages.py`)
COHORTS = ("outside", "testers")


@dataclass(frozen=True)
class AnswerText:
    """One answer text (never leaves this module): who sent it, when, and its words."""

    is_tester: bool
    at: datetime
    text: str


def answer_texts(session: Session) -> list[AnswerText]:
    """Every inbound answer text to a question its sender hadn't locked before it arrived, oldest first.

    Texts whose stored payload is gone (or carries no text part) are left out: they can't be re-read."""
    from app.channels.linq.bot import parse_inbound  # the payload → text rule lives with the bot that reads it

    rows = session.execute(
        select(MessageLog.player_id, MessageLog.question_id, MessageLog.created_at, MessageLog.linq_message_id,
               Player.is_tester)
        .join(Player, Player.id == MessageLog.player_id)
        .where(MessageLog.direction == "in", MessageLog.kind == KIND_ANSWER, MessageLog.question_id.is_not(None),
               MessageLog.linq_message_id.is_not(None))
        .order_by(MessageLog.created_at, MessageLog.id)
    ).all()
    if not rows:
        return []
    locks = {(player_id, question_id): as_utc(locked_at) for player_id, question_id, locked_at in session.execute(
        select(Forecast.player_id, Forecast.question_id, Forecast.locked_at))}
    payloads = {message_id: (event_id, received_at, payload) for message_id, event_id, received_at, payload in
                session.execute(select(WebhookEvent.message_id, WebhookEvent.id, WebhookEvent.received_at,
                                       WebhookEvent.payload)
                                .where(WebhookEvent.message_id.in_({row.linq_message_id for row in rows})))}
    found: list[AnswerText] = []
    for player_id, question_id, created_at, message_id, is_tester in rows:
        at = as_utc(created_at)
        locked_at = locks.get((player_id, question_id))
        if locked_at is not None and locked_at < at:
            continue  # the question was already locked: chatter or a second number, not an answer attempt
        stored = payloads.get(message_id)
        if stored is None or not isinstance(stored[2], dict):
            continue
        inbound = parse_inbound(stored[0], stored[1], stored[2])
        if isinstance(inbound, str) or not inbound.text.strip():
            continue
        found.append(AnswerText(is_tester=bool(is_tester), at=at, text=inbound.text))
    return found


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def reread(texts: list[AnswerText]) -> dict[str, Any]:
    """The same answer texts read by the v3 parser and by today's: counts and rates of texts that didn't lock."""
    v3_unread = sum(1 for t in texts if not parse_probability(t.text, extended=False).ok)
    today = [parse_probability(t.text) for t in texts]
    newly = Counter(parsed.reason for parsed in today if parsed.reason in (REASON_RATIO, REASON_WORDS))
    unread = Counter(parsed.reason for parsed in today if not parsed.ok)
    return {
        "answer_texts": len(texts),
        "parse_errors_v3": v3_unread,
        "parse_error_rate_v3": _rate(v3_unread, len(texts)),
        "parse_errors_v4": sum(unread.values()),
        "parse_error_rate_v4": _rate(sum(unread.values()), len(texts)),
        "newly_read": {"ratio": newly[REASON_RATIO], "words": newly[REASON_WORDS]},
        "unread_reasons_v4": dict(sorted(unread.items())),
    }


def _asks(session: Session) -> list[tuple[bool, datetime]]:
    rows = session.execute(
        select(Player.is_tester, MessageLog.created_at).join(Player, Player.id == MessageLog.player_id)
        .where(MessageLog.direction == "out", MessageLog.kind == KIND_ASK_NUMBER))
    return [(bool(is_tester), as_utc(created_at)) for is_tester, created_at in rows]


def by_period(texts: list[AnswerText], asks: list[tuple[bool, datetime]], change_at: datetime) -> dict[str, Any]:
    """Answer texts and ASK_NUMBER replies before `change_at` and at/after it (what players actually got)."""
    out: dict[str, Any] = {}
    for name, keep in (("before", lambda at: at < change_at), ("after", lambda at: at >= change_at)):
        n_texts = sum(1 for t in texts if keep(t.at))
        n_asks = sum(1 for at in (a for _, a in asks) if keep(at))
        out[name] = {"answer_texts": n_texts, "ask_number_sent": n_asks, "ask_rate": _rate(n_asks, n_texts)}
    return out


def usage_metrics(session: Session, now: datetime, change_at: datetime | None = None) -> dict[str, Any]:
    """The usage document behind `GET /admin/export/usage` and `scripts/usage_metrics.py` (aggregates only)."""
    texts = answer_texts(session)
    asks = _asks(session) if change_at is not None else []
    cohorts: dict[str, Any] = {}
    for cohort in COHORTS:
        tester = cohort == "testers"
        mine = [t for t in texts if t.is_tester == tester]
        cohorts[cohort] = reread(mine)
        if change_at is not None:
            cohorts[cohort]["by_period"] = by_period(mine, [a for a in asks if a[0] == tester], as_utc(change_at))
    return {
        "generated_at": iso_utc(now),
        "source": "usage data: text answers in message_log + webhook_events",
        "definition": "an answer text is an inbound text to a question its sender hadn't locked yet; "
                      "a parse error is one that didn't give a chance from 0 to 100",
        "change_at": iso_utc(as_utc(change_at)) if change_at is not None else None,
        "cohorts": cohorts,
    }

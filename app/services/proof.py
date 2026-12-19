"""Data for `/proof` (SPEC §6.1). T12: the Linq craft list — what the text bot does beyond sending text, each with a
live count from `message_log` / `webhook_events` / `app_kv`. T18 adds the anonymized live feed and the Nebius part.

Only aggregate counts: no phone numbers, chat ids, message text or numbers of open questions (I1, I4).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AppKV, MessageLog, WebhookEvent

SENT = "sent"


@dataclass(frozen=True)
class CraftItem:
    """One texting feature: what it is, where it shows, and how often it ran (`None` = a rule, not an action)."""

    name: str
    what: str
    where: str
    count: int | None = None
    count_label: str = ""


def _count(session: Session, *where: object, model: type = MessageLog) -> int:
    return int(session.scalar(select(func.count()).select_from(model).where(*where)) or 0)


def linq_craft(session: Session) -> list[CraftItem]:
    """The craft list with live counts (LINQ-4, LINQ-5, LINQ-6 floor, LINQ-10)."""
    typing = _count(session, MessageLog.direction == "out", MessageLog.kind == "typing", MessageLog.status == SENT)
    tapbacks = _count(session, MessageLog.direction == "out", MessageLog.kind == "tapback", MessageLog.status == SENT)
    keyed = _count(session, MessageLog.direction == "out", MessageLog.idempotency_key.is_not(None),
                   MessageLog.status == SENT)
    verified = _count(session, WebhookEvent.status == "done", model=WebhookEvent)
    groups = _count(session, AppKV.key.like("linq_group:%"), model=AppKV)
    return [
        CraftItem("Typing indicator", "Starts the moment your answer locks, while the reveal is put together.",
                  "iMessage (accepted silently on RCS and SMS)", typing, "typing indicators"),
        CraftItem("Tapback on your answer", "A \u201clike\u201d on the text that locked your forecast.",
                  "iMessage and RCS; skipped on SMS, where it would arrive as an extra text", tapbacks, "tapbacks"),
        CraftItem("Signed webhooks", "Every incoming text is checked (Standard Webhooks HMAC-SHA256, 5-minute window); "
                  "repeats are dropped and the answer's arrival time is its lock time.", "every text", verified,
                  "texts verified and handled"),
        CraftItem("No double texts", "Every reply carries an idempotency key, so a retry after a timeout can't send it "
                  "twice. Results texts wait for 7:30 AM ET instead of arriving at night.", "every text", keyed,
                  "messages sent with a key"),
        CraftItem("Blind until you lock", "The baseline, raw simulations, AI picks and crowd stay hidden until your "
                  "first answer locks.", "every text"),
        CraftItem("STOP works at once", "STOP gets one confirmation, then silence until you text PLAY again.",
                  "every text"),
        CraftItem("Group-chat guard", "In a group chat the bot answers once, asking people to text 1-on-1 so forecasts "
                  "stay blind.", "group chats", groups, "group chats answered once"),
    ]

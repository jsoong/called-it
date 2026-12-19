"""Data for `/proof` (SPEC §6.1). T12: the Linq craft list — what the text bot does beyond sending text, each with a
live count from `message_log` / `webhook_events` / `app_kv`. T08: the Nebius part (MOD-5, MOD-6) — model IDs, family,
release date, price, calls, answers, median response time and one real logged request/response. T18 adds the
anonymized live feed.

Only aggregate counts: no phone numbers, chat ids, message text or numbers of open questions (I1, I4). The Nebius
sample shows a model's answer only once its question settled; before that the answer is masked (blind until lock).
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core import model_prompt as mp
from app.data.nebius import read_completion
from app.models import AppKV, MessageLog, ModelSnapshot, Question, WebhookEvent
from app.services.slate import STATUS_SETTLED
from app.timeutil import as_utc

SENT = "sent"
INVALID_PREFIX = "invalid answer"  # same marker as services/models_llm.INVALID_PREFIX (kept import-free of it)
MASK = "hidden until this question settles"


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


# ================================================================================================== Nebius
@dataclass(frozen=True)
class ModelProof:
    """One configured Nebius model on `/proof`: identity, catalog facts and live call statistics."""

    model_id: str
    name: str
    family: str
    developer: str
    release_date: date | None
    license: str
    price_in_per_m: float | None
    price_out_per_m: float | None
    card_url: str
    calls: int
    answers: int
    no_forecast: int
    p50_latency_ms: int | None
    avg_cost_usd: float | None
    last_answer_at: datetime | None


@dataclass(frozen=True)
class SampleCall:
    """One logged call, as sent and as answered (`answer` masked until the question settles)."""

    model_id: str
    name: str
    at: datetime
    latency_ms: int | None
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None
    request: str
    answer: str
    masked: bool
    prompt_hash: str | None
    input_hash: str


@dataclass(frozen=True)
class NebiusProof:
    """The Nebius section of `/proof`: `models` in display order, totals and one sample call."""

    configured: bool
    models: list[ModelProof]
    total_calls: int
    sample: SampleCall | None


def _answered(row: ModelSnapshot) -> bool:
    return row.p is not None or (row.error or "").startswith(INVALID_PREFIX)


def model_proof(session: Session, model_id: str, name: str) -> ModelProof:
    """Catalog facts plus counts over every logged call of one model (latency = median over answered calls)."""
    card = mp.card_for(model_id)
    rows = list(session.scalars(select(ModelSnapshot).where(ModelSnapshot.model_id == model_id)))
    answered = [r for r in rows if _answered(r)]
    latencies = [r.latency_ms for r in answered if r.latency_ms is not None]
    costs = [r.cost_usd for r in rows if r.cost_usd is not None]
    valid = [r for r in rows if r.p is not None]
    return ModelProof(
        model_id=model_id, name=name, family=card.family, developer=card.developer, release_date=card.release_date,
        license=card.license, price_in_per_m=card.price_in_per_m if card.known else None,
        price_out_per_m=card.price_out_per_m if card.known else None, card_url=card.card_url, calls=len(rows),
        answers=len(valid), no_forecast=len(answered) - len(valid),
        p50_latency_ms=round(statistics.median(latencies)) if latencies else None,
        avg_cost_usd=statistics.fmean(costs) if costs else None,
        last_answer_at=as_utc(max(r.model_ts for r in valid)) if valid else None)


def _pretty(text: str | None) -> str:
    if text is None:
        return ""
    try:
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False)
    except ValueError:
        return text


def sample_call(session: Session, names: dict[str, str]) -> SampleCall | None:
    """The newest logged call with a valid answer and a stored request: from a settled question when there is one
    (answer shown), else the newest overall with the answer masked — its question may still be open (I1)."""
    base = (select(ModelSnapshot).join(Question, Question.id == ModelSnapshot.question_id)
            .where(ModelSnapshot.p.is_not(None), ModelSnapshot.request_body.is_not(None),
                   ModelSnapshot.model_id.in_(list(names)), Question.is_shadow.is_(False))
            .order_by(ModelSnapshot.model_ts.desc(), ModelSnapshot.id.desc()).limit(1))
    row = session.scalars(base.where(Question.status == STATUS_SETTLED)).first()
    masked = row is None
    if row is None:
        row = session.scalars(base).first()
    if row is None:
        return None
    content = read_completion(row.raw_response or "")[0]
    answer = '{"probability": "' + MASK + '"}' if masked else _pretty(content)
    return SampleCall(model_id=row.model_id, name=names.get(row.model_id, row.model_id), at=as_utc(row.model_ts),
                      latency_ms=row.latency_ms, tokens_in=row.tokens_in, tokens_out=row.tokens_out,
                      cost_usd=row.cost_usd, request=_pretty(row.request_body), answer=answer, masked=masked,
                      prompt_hash=row.prompt_hash, input_hash=row.input_hash)


def nebius_proof(session: Session, settings: Settings) -> NebiusProof:
    """Everything `/proof` and `/proof.json` show about the Nebius models (MOD-5, MOD-6)."""
    pairs = settings.nebius_model_list
    names = dict(pairs)
    total = int(session.scalar(select(func.count(ModelSnapshot.id))) or 0)
    return NebiusProof(configured=bool(pairs), models=[model_proof(session, mid, name) for mid, name in pairs],
                       total_calls=total, sample=sample_call(session, names) if names else None)

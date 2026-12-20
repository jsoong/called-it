"""Data for `/proof` (SPEC §6.1). T12: the Linq craft list — what the text bot does beyond sending text, each with a
live count from `message_log` / `webhook_events` / `app_kv`. T18: the anonymized live text feed (WEB-7: the last 10
round trips with channel, question code, typing, tapback and reply time; also `/api/turns`) and the sender counts.
T08: the Nebius part (MOD-5, MOD-6) — model IDs, family, release date, price, calls, answers, median response time and
one real logged request/response (also `/proof.json`).

Only metadata and aggregate counts: no phone numbers, chat ids or message text. The text feed shows no probabilities
at all — not even after settlement (I1, I4). The Nebius sample shows a model's answer only once its question settled
(where the blind rule ends, as on the leaderboard); before that the answer is masked.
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
from app.services.models_llm import is_final, is_no_forecast
from app.services.players import contact_counts
from app.services.slate import STATUS_SETTLED
from app.timeutil import as_utc, iso_utc

SENT = "sent"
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


def model_proof(session: Session, model_id: str, name: str) -> ModelProof:
    """Catalog facts plus counts over every logged call of one model (latency = median over answered calls)."""
    card = mp.card_for(model_id)
    rows = list(session.scalars(select(ModelSnapshot).where(ModelSnapshot.model_id == model_id)))
    answered = [r for r in rows if is_final(r)]  # the model replied (valid, or malformed): its response time counts
    latencies = [r.latency_ms for r in answered if r.latency_ms is not None]
    costs = [r.cost_usd for r in rows if r.cost_usd is not None]
    valid = [r for r in rows if r.p is not None]
    return ModelProof(
        model_id=model_id, name=name, family=card.family, developer=card.developer, release_date=card.release_date,
        license=card.license, price_in_per_m=card.price_in_per_m if card.known else None,
        price_out_per_m=card.price_out_per_m if card.known else None, card_url=card.card_url, calls=len(rows),
        answers=len(valid), no_forecast=sum(1 for r in rows if is_no_forecast(r)),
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


# ============================================================================================ live text feed
FEED_SIZE = 10  # WEB-7: the last 10 round trips
FEED_SCAN = 80  # inbound rows looked at to find them (texts that got no reply, e.g. after STOP, are skipped)
CHANNELS = {"iMessage": "iMessage", "RCS": "RCS", "SMS": "SMS"}
KIND_REVEAL = "reveal"
REPLY_LABELS = {  # what the first reply to a text was → what the feed says happened
    KIND_REVEAL: "Answer locked, reveal sent",
    "consent": "First text: welcome + question",
    "question": "Question sent",
    "next": "Next step sent",
    "ask_number": "Asked for one number",
    "stands": "Already locked: first answer stands",
    "closed": "Question had closed: next one sent",
    "help": "HELP answered",
    "rules": "RULES answered",
    "score": "SCORE: own stats sent",
    "web": "WEB link sent",
    "feedback": "FEEDBACK noted",
    "stop": "STOP confirmed",
    "group": "Group chat: asked to text 1-on-1",
    "capped": "Line full: web round offered",
}
WAITING = "waiting for the official reading"
RESULT_LABELS = {"open": WAITING, "closed": WAITING, "settled": "settled", "void": "void (no official reading)"}


@dataclass(frozen=True)
class FeedRow:
    """One text round trip, anonymized (WEB-7): no player, chat, number, message text or probability."""

    at: datetime  # when the text reached the app (`webhook_events.received_at`)
    channel: str  # iMessage | RCS | SMS | text (unknown)
    what: str
    question_code: str | None
    typing: bool | None  # None: not an answer lock (or no call recorded)
    tapback: bool | None  # None: not an answer lock, or SMS (a tapback would arrive there as an extra text)
    reply_ms: int | None  # arrival → first reply sent (for an answer lock, that reply is the reveal)
    replies: int  # messages sent back (≤ 3)
    result: str  # the question's state now: waiting / settled / void, or "" without a question
    is_lock: bool = False  # this text locked an answer (its first reply is the reveal)


@dataclass(frozen=True)
class TextFeed:
    """The feed plus who has texted the line (USR-2: testers counted apart, never in the outside total)."""

    rows: tuple[FeedRow, ...]
    outside_senders: int
    tester_senders: int
    capped_senders: int


def _service_by_message(session: Session, message_ids: list[str]) -> dict[str, str]:
    """Linq's `data.service` of each inbound message, from the stored (sanitized) webhook payload."""
    if not message_ids:
        return {}
    query = select(WebhookEvent.message_id, WebhookEvent.payload).where(
        WebhookEvent.event_type == "message.received", WebhookEvent.message_id.in_(message_ids))
    services: dict[str, str] = {}
    for message_id, payload in session.execute(query):
        data = payload.get("data") if isinstance(payload, dict) else None
        service = data.get("service") if isinstance(data, dict) else None
        if message_id and isinstance(service, str):
            services[message_id] = service
    return services


def _calls_by_answer(session: Session, player_ids: set[int]) -> dict[tuple[int, int, str], bool]:
    """`(player, question, typing|tapback) → ok` for these players' typing and tapback calls (one lock per player and
    question, so the pair names the answer a call belongs to)."""
    if not player_ids:
        return {}
    query = select(MessageLog.player_id, MessageLog.question_id, MessageLog.kind, MessageLog.ok).where(
        MessageLog.direction == "out", MessageLog.kind.in_(("typing", "tapback")),
        MessageLog.player_id.in_(player_ids))
    calls: dict[tuple[int, int, str], bool] = {}
    for player_id, question_id, kind, ok in session.execute(query):
        if player_id is None or question_id is None:
            continue
        key = (int(player_id), int(question_id), str(kind))
        calls[key] = calls.get(key, False) or bool(ok)
    return calls


def _ms_between(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None:
        return None
    return max(0, round((as_utc(end) - as_utc(start)).total_seconds() * 1000))


def text_feed(session: Session, cap: int, limit: int = FEED_SIZE) -> TextFeed:
    """The last `limit` text round trips (an inbound text that got at least one reply sent), newest first: channel,
    question code, typing and tapback (answer locks only), reply time and the question's state; plus sender counts.

    Never shown: phone numbers, chat ids, players, message text, or any probability (a locked answer stays private
    even after settlement). Texts about a shadow question (S0) are left out entirely (I15)."""
    from app.channels.linq.bot import reply_key  # the key rule lives with the bot that writes the rows

    inbound = list(session.scalars(
        select(MessageLog).where(MessageLog.direction == "in", MessageLog.linq_message_id.is_not(None))
        .order_by(MessageLog.created_at.desc(), MessageLog.id.desc()).limit(FEED_SCAN)))
    keys = {row.id: [reply_key(row.linq_message_id or "", n) for n in (1, 2, 3)] for row in inbound}
    all_keys = [key for group in keys.values() for key in group]
    replies = {row.idempotency_key: row for row in session.scalars(
        select(MessageLog).where(MessageLog.idempotency_key.in_(all_keys)))} if all_keys else {}
    services = _service_by_message(session, [row.linq_message_id for row in inbound if row.linq_message_id])
    calls = _calls_by_answer(session, {row.player_id for row in inbound if row.player_id is not None})
    question_ids = {row.question_id for row in inbound} | {r.question_id for r in replies.values()}
    question_ids.discard(None)
    questions = ({q.id: q for q in session.scalars(select(Question).where(Question.id.in_(question_ids)))}
                 if question_ids else {})

    rows: list[FeedRow] = []
    for row in inbound:
        sent = [replies[k] for k in keys[row.id] if k in replies and replies[k].status == SENT]
        if not sent:
            continue  # nothing went out (STOP silence, an unhealthy chat, a failed send): not a round trip
        first = sent[0]
        question = questions.get(row.question_id or first.question_id or 0)
        if question is not None and question.is_shadow:
            continue
        is_lock = first.kind == KIND_REVEAL and question is not None and row.player_id is not None
        answer = (int(row.player_id or 0), question.id if question is not None else 0)
        rows.append(FeedRow(
            at=as_utc(row.created_at), channel=CHANNELS.get(services.get(row.linq_message_id or "", ""), "text"),
            what=REPLY_LABELS.get(first.kind, "Reply sent"),
            question_code=question.code if question is not None else None,
            typing=calls.get((*answer, "typing")) if is_lock else None,
            tapback=calls.get((*answer, "tapback")) if is_lock else None,
            reply_ms=_ms_between(row.created_at, first.sent_at), replies=len(sent),
            result=RESULT_LABELS.get(question.status, "") if question is not None else "", is_lock=is_lock))
        if len(rows) >= limit:
            break
    counts = contact_counts(session, cap)
    return TextFeed(rows=tuple(rows), outside_senders=counts.public, tester_senders=counts.testers,
                    capped_senders=counts.capped)


def feed_json(feed: TextFeed) -> dict[str, object]:
    """The feed as JSON (`/api/turns`, the Linq brief's redacted recent turns): the same fields as the page."""
    return {
        "turns": [{"at": iso_utc(r.at), "channel": r.channel, "what": r.what, "question": r.question_code,
                   "typing": r.typing, "tapback": r.tapback, "reply_ms": r.reply_ms, "replies": r.replies,
                   "result": r.result} for r in feed.rows],
        "senders": {"outside": feed.outside_senders, "testers_excluded": feed.tester_senders,
                    "capped": feed.capped_senders},
        "redacted": "no phone numbers, chat ids, names, message text or probabilities",
    }

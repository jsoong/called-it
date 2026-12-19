"""The text bot (SPEC §6.2 "Inbound message handling"; LINQ-2, -3, -5, -6 floor, -8, -10; I9, I10, I11, I16).

`LinqBot.process_event(id)` handles one stored webhook event (`webhooks.py` stored it and answered 200):

1. **Claim** the row (`pending` → `working`, one worker wins), holding a per-chat lock so one chat's texts are
   handled in arrival order. `process_webhooks` (every minute) sweeps rows left `pending` after a restart, `working`
   rows whose worker died, and `error` rows (up to 5 attempts).
2. **Decide** in one database transaction (`plan_inbound`): find or create the player (by chat id, else by the salted
   phone hash), apply keywords (case-insensitive first word), onboarding, the public cap, the judge keyword, STOP, or
   lock an answer with `lock_ts = webhook_events.received_at` through `services/play.py`. Every reply is written to
   `message_log` (no bodies) with its idempotency key `in-{inbound message id}-{n}` before anything is sent.
3. **Act**: typing indicator → tapback ("like", iMessage/RCS only, D-030) → Msg 1 → Msg 2 (≤ 3 messages), each
   send carrying its key in the body. 403 / 2024 → the player is stopped; other 403s and 409 / 2013 → the chat is
   marked unhealthy; 429 waits `Retry-After` (in the client). Nothing is sent to a `CRITICAL` or blocked chat except
   the one STOP confirmation.

Group chats get the GROUP copy once and then silence (LINQ-10). A stopped player gets silence until PLAY/START (I9).
Re-processing an event is safe: its keys are the same, so Linq sends nothing twice, and a lock made by this very
event (same `lock_ts`) is answered with the same reveal.

`LinqNotifier` is the settlement-text transport for `services/notify.py` (quiet hours and once-per-player live there).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.channels import formatting
from app.channels.linq import messages as copy
from app.channels.linq.client import LinqClient, LinqResult
from app.channels.linq.webhooks import WEBHOOK_VERSION, scrub_text
from app.config import Settings
from app.core.parser import REASON_AMBIGUOUS, REASON_OUT_OF_RANGE, Parsed, parse_probability
from app.db import session_scope, utcnow
from app.models import AppKV, Feedback, Forecast, MessageLog, Player, Question, WebhookEvent
from app.services import leaderboard, notify, play, players
from app.services.notify import SendOutcome, SettlementNotice
from app.stations import get_station
from app.timeutil import as_utc, iso_utc

log = logging.getLogger(__name__)

EVENT_RECEIVED, EVENT_FAILED, EVENT_DELIVERED = "message.received", "message.failed", "message.delivered"
PENDING, WORKING, DONE, SKIPPED, ERROR = "pending", "working", "done", "skipped", "error"
SWEEP_PENDING_AFTER = timedelta(seconds=30)  # leave fresh rows to the background task that is about to run them
SWEEP_WORKING_AFTER = timedelta(minutes=5)  # a claimed row this old means its worker died
MAX_ATTEMPTS = 5
SWEEP_BATCH = 200

TAPBACK_SERVICES = frozenset({"iMessage", "RCS"})  # SMS turns a tapback into an extra text (D-030)
STATUS_ACTIVE, STATUS_STOPPED, STATUS_CAPPED = "active", "stopped", players.STATUS_CAPPED
STOP_FIRST_WORDS = frozenset({"STOP", "STOPALL", "UNSUBSCRIBE"})  # SPEC: first word
STOP_WHOLE_MESSAGES = frozenset({"CANCEL", "END", "QUIT", "OPTOUT", "OPT OUT", "OPT-OUT"})  # Linq's own block list
PLAY_WORDS = frozenset({"PLAY", "START"})
PROMPT_KINDS = (copy.KIND_CONSENT, copy.KIND_QUESTION, copy.KIND_NEXT, copy.KIND_CLOSED, copy.KIND_STANDS)
_WORD = re.compile(r"[A-Za-z]+")
_KEY_SAFE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
FEEDBACK_MAX_CHARS = 1000


class RetryLater(RuntimeError):
    """The event can't be handled yet (e.g. the group lookup failed); it is marked `error` for the sweep."""


# ===================================================================================================== inbound
@dataclass(frozen=True)
class Inbound:
    """The fields of a `message.received` event the bot uses (from the sanitized payload)."""

    event_id: int
    received_at: datetime  # webhook_events.received_at: the lock_ts (SPEC §5.6)
    chat_id: str
    message_id: str
    is_group: bool | None
    health: str | None
    service: str | None
    sender_hash: str | None  # salted hash of the sender's handle (never the number)
    text: str


@dataclass(frozen=True)
class Command:
    """The keyword view of a text: its first word (letters only, upper case), the rest, and the whole message."""

    word: str
    rest: str
    whole: str

    @property
    def is_stop(self) -> bool:
        """STOP/UNSUBSCRIBE as the first word, or one of Linq's opt-out words as the whole message (D-031)."""
        return self.word in STOP_FIRST_WORDS or self.whole in STOP_WHOLE_MESSAGES


def command_of(text: str) -> Command:
    """Split a text into its keyword parts (`"play nyu"` → `PLAY` + `"nyu"`)."""
    trimmed = " ".join((text or "").split())
    match = _WORD.match(trimmed)
    word = match.group(0).upper() if match else ""
    rest = trimmed[match.end():].strip() if match else trimmed
    return Command(word=word, rest=rest, whole=trimmed.upper().rstrip(".!"))


def tries_an_answer(parsed: Parsed) -> bool:
    """True when a text reads as an attempt to give a chance: a usable number, several numbers, or one out of range.
    Chatter ("thanks", "ok", a bare yes/no) is not, so it never earns a "your first answer stands" note."""
    return parsed.ok or parsed.reason in (REASON_AMBIGUOUS, REASON_OUT_OF_RANGE)


def reply_key(message_id: str, n: int) -> str:
    """`in-{inbound message id}-{n}` (SPEC §6.2); an id outside the key charset is replaced by its hash."""
    seed = message_id if _KEY_SAFE.fullmatch(message_id or "") else hashlib.sha256(
        (message_id or "").encode()).hexdigest()[:32]
    return f"in-{seed}-{n}"


def _get(obj: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def parse_inbound(event_id: int, received: datetime, payload: dict[str, Any]) -> Inbound | str:
    """The inbound text in a stored `message.received` payload, or why it is skipped."""
    data = payload.get("data")
    if not isinstance(data, dict):
        return "no data object"
    if data.get("direction") not in (None, "inbound"):
        return "not an inbound message"
    chat_id, message_id = _get(data, "chat", "id"), data.get("id")
    if not chat_id or not message_id:
        return "missing chat or message id"
    is_group = _get(data, "chat", "is_group")
    handle = _get(data, "sender_handle", "handle")
    texts = [str(p.get("value")) for p in data.get("parts") or []
             if isinstance(p, dict) and p.get("type") == "text" and p.get("value")]
    return Inbound(event_id=event_id, received_at=as_utc(received), chat_id=str(chat_id), message_id=str(message_id),
                   is_group=is_group if isinstance(is_group, bool) else None,
                   health=_get(data, "chat", "health_status", "status"), service=data.get("service"),
                   sender_hash=handle if isinstance(handle, str) and re.fullmatch(r"[0-9a-f]{64}", handle) else None,
                   text=" ".join(texts))


# ======================================================================================================== plan
@dataclass
class Plan:
    """What one inbound text leads to: the player, up to 3 replies, and whether to show typing and a tapback."""

    player_id: int | None
    messages: list[copy.Outgoing] = field(default_factory=list)
    typing: bool = False
    tapback: bool = False
    first_outbound: bool = False
    inbound_kind: str = "text"
    question_id: int | None = None


@dataclass(frozen=True)
class Claimed:
    """A webhook row this worker claimed (detached copy of the fields it needs)."""

    id: int
    event_type: str
    received_at: datetime
    payload: dict[str, Any]


def _unhealthy(health: str | None) -> bool:
    return (health or "").upper() in notify.UNHEALTHY_CHAT


class LinqBot:
    """Handles stored Linq webhook events (see the module docstring). One per process."""

    def __init__(self, factory: sessionmaker[Session], settings: Settings, client: LinqClient | Any | None,
                 clock: Any = utcnow) -> None:
        self.factory = factory
        self.settings = settings
        self.client = client
        self.clock = clock
        self.quiet = notify.quiet_hours_from(settings.sms_quiet_hours)
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------------------------------------- events
    def _chat_lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    def _chat_of(self, event_id: int) -> str | None:
        with session_scope(self.factory) as session:
            row = session.get(WebhookEvent, event_id)
            return str(_get(row.payload, "data", "chat", "id") or _get(row.payload, "data", "chat_id") or "") \
                if row is not None and isinstance(row.payload, dict) else None

    def _claim(self, event_id: int, now: datetime, from_sweep: bool) -> Claimed | None:
        """Atomically mark the row `working` if it is claimable; `None` when another worker has it or it's done."""
        claimable = WebhookEvent.status == PENDING
        if from_sweep:
            claimable = or_(
                (WebhookEvent.status == PENDING) & (WebhookEvent.received_at <= now - SWEEP_PENDING_AFTER),
                (WebhookEvent.status == WORKING) & (WebhookEvent.processed_at <= now - SWEEP_WORKING_AFTER),
                (WebhookEvent.status == ERROR) & (func.coalesce(WebhookEvent.attempts, 0) < MAX_ATTEMPTS))
        with session_scope(self.factory) as session:
            result = session.execute(
                update(WebhookEvent).where(WebhookEvent.id == event_id, claimable)
                .values(status=WORKING, processed_at=now, attempts=func.coalesce(WebhookEvent.attempts, 0) + 1)
                .execution_options(synchronize_session=False))
            if result.rowcount != 1:
                return None
            row = session.get(WebhookEvent, event_id)
            assert row is not None
            return Claimed(row.id, row.event_type, row.received_at, dict(row.payload or {}))

    def _finish(self, event_id: int, status: str, note: str | None, now: datetime) -> None:
        with session_scope(self.factory) as session:
            row = session.get(WebhookEvent, event_id)
            if row is not None:
                row.status, row.error, row.processed_at = status, (note or None) and note[:500], now

    async def process_event(self, event_id: int, *, from_sweep: bool = False) -> str | None:
        """Handle stored event `event_id` once (see the module docstring). Returns the final status, or `None` when
        the row wasn't claimable (done already, or another worker has it). Never raises."""
        try:
            chat = await asyncio.to_thread(self._chat_of, event_id)
        except Exception as exc:  # the database is down: the sweep will retry
            log.error("linq event %s: could not load: %s", event_id, type(exc).__name__)
            return None
        async with self._chat_lock(chat or f"event-{event_id}"):
            now = self.clock()
            claimed = await asyncio.to_thread(self._claim, event_id, now, from_sweep)
            if claimed is None:
                return None
            try:
                status, note = await self._handle(claimed)
            except RetryLater as exc:
                status, note = ERROR, str(exc)
            except Exception as exc:  # one bad event must not stop the others
                log.exception("linq event %s failed", event_id)
                status, note = ERROR, f"{type(exc).__name__}: {exc}"[:300]
            await asyncio.to_thread(self._finish, event_id, status, note, self.clock())
            return status

    def _sweep_ids(self, now: datetime) -> list[int]:
        with session_scope(self.factory) as session:
            query = (select(WebhookEvent.id).where(or_(
                (WebhookEvent.status == PENDING) & (WebhookEvent.received_at <= now - SWEEP_PENDING_AFTER),
                (WebhookEvent.status == WORKING) & (WebhookEvent.processed_at <= now - SWEEP_WORKING_AFTER),
                (WebhookEvent.status == ERROR) & (func.coalesce(WebhookEvent.attempts, 0) < MAX_ATTEMPTS)))
                .order_by(WebhookEvent.received_at, WebhookEvent.id).limit(SWEEP_BATCH))
            return list(session.scalars(query))

    async def sweep(self) -> dict[str, int]:
        """Process leftover events (the `process_webhooks` job): returns counts by final status."""
        counts: dict[str, int] = {}
        for event_id in await asyncio.to_thread(self._sweep_ids, self.clock()):
            status = await self.process_event(event_id, from_sweep=True)
            if status is not None:
                counts[status] = counts.get(status, 0) + 1
        return counts

    async def _handle(self, event: Claimed) -> tuple[str, str | None]:
        version = event.payload.get("webhook_version")
        if version != WEBHOOK_VERSION:
            log.warning("linq event %s: payload version %r is not %s; ignored", event.id, version, WEBHOOK_VERSION)
            return SKIPPED, f"unsupported webhook_version {version!r}"
        if event.event_type == EVENT_RECEIVED:
            return await self._handle_inbound(event)
        if event.event_type == EVENT_FAILED:
            await asyncio.to_thread(self._mark_failed, event.payload)
            return DONE, None
        if event.event_type == EVENT_DELIVERED:
            return DONE, None
        return SKIPPED, f"event type {event.event_type} is not used"

    def _mark_failed(self, payload: dict[str, Any]) -> None:
        message_id, code = _get(payload, "data", "message_id"), _get(payload, "data", "code")
        if not message_id:
            return
        with session_scope(self.factory) as session:
            for row in session.scalars(select(MessageLog).where(MessageLog.direction == "out",
                                                                MessageLog.linq_message_id == str(message_id))):
                row.status, row.ok, row.error = notify.STATUS_FAILED, False, f"Linq delivery failed (code {code})"

    # ------------------------------------------------------------------------------------------------ inbound
    async def _handle_inbound(self, event: Claimed) -> tuple[str, str | None]:
        inbound = parse_inbound(event.id, event.received_at, event.payload)
        if isinstance(inbound, str):
            return SKIPPED, inbound
        is_group = inbound.is_group
        if is_group is None:  # nullable in the schema: ask Linq, never guess (D-030)
            is_group = await self._lookup_group(inbound.chat_id)
        if is_group:
            return DONE, await self._handle_group(inbound)
        plan = await asyncio.to_thread(self._plan_in_session, inbound)
        await self._execute(inbound, plan)
        return DONE, None

    async def _lookup_group(self, chat_id: str) -> bool:
        if self.client is None:
            raise RetryLater("chat.is_group is null and no Linq client is configured to look it up")
        result = await self.client.get_chat(chat_id)
        value = result.data.get("is_group") if result.ok and isinstance(result.data, dict) else None
        if not isinstance(value, bool):
            raise RetryLater(f"chat.is_group is null and the chat lookup failed ({result.error or 'no is_group'})")
        return value

    # ------------------------------------------------------------------------------------------------- groups
    def _group_kv_key(self, chat_id: str) -> str:
        return "linq_group:" + hashlib.sha256(chat_id.encode()).hexdigest()[:32]

    def _claim_group_reply(self, chat_id: str, now: datetime) -> bool:
        with session_scope(self.factory) as session:
            try:
                with session.begin_nested():
                    session.add(AppKV(key=self._group_kv_key(chat_id), value={"replied_at": iso_utc(now)},
                                      updated_at=now))
                    session.flush()
            except IntegrityError:
                return False
            return True

    def _release_group_reply(self, chat_id: str) -> None:
        with session_scope(self.factory) as session:
            row = session.get(AppKV, self._group_kv_key(chat_id))
            if row is not None:
                session.delete(row)

    async def _handle_group(self, inbound: Inbound) -> str:
        """LINQ-10: the GROUP copy once per group chat, then silence (no player is created for a group)."""
        if _unhealthy(inbound.health):
            return "group chat unhealthy: silent"
        if not await asyncio.to_thread(self._claim_group_reply, inbound.chat_id, self.clock()):
            return "group chat: already answered once, silent"
        plan = Plan(player_id=None, messages=[copy.fixed(copy.KIND_GROUP, copy.GROUP)], inbound_kind="group")
        await asyncio.to_thread(self._record_plan, inbound, plan)
        sent = await self._send_all(inbound, plan)
        if not sent:
            await asyncio.to_thread(self._release_group_reply, inbound.chat_id)  # try again on their next text
        return "group chat: GROUP copy sent" if sent else "group chat: GROUP copy failed"

    # --------------------------------------------------------------------------------------------- decisions
    def _plan_in_session(self, inbound: Inbound) -> Plan:
        with session_scope(self.factory) as session:
            plan = self.plan_inbound(session, inbound, self.clock())
            problems = copy.check_batch(plan.messages, first_outbound=plan.first_outbound)
            if problems:
                raise copy.MessageRuleError("; ".join(problems))
            self._record_plan_rows(session, inbound, plan)
            return plan

    def plan_inbound(self, session: Session, inbound: Inbound, now: datetime) -> Plan:
        """Decide the replies to one 1:1 inbound text (and do the database work: player, lock, feedback)."""
        cmd = command_of(inbound.text)
        player = self._find_player(session, inbound)
        if player is None:
            return self._plan_new(session, inbound, cmd, now)
        player.last_seen_at = now
        if inbound.health:
            player.chat_health = str(inbound.health)[:32]
        if cmd.is_stop:
            if player.status == STATUS_STOPPED:
                return Plan(player.id, inbound_kind="stop")  # one confirmation only, then silence
            player.status, player.stopped_at = STATUS_STOPPED, now
            return Plan(player.id, [copy.stop_confirmation()], inbound_kind="stop")
        if player.status == STATUS_STOPPED:
            if cmd.word in PLAY_WORDS:
                return self._join(session, player, cmd, now, inbound_kind="rejoin")
            return Plan(player.id, inbound_kind="ignored")  # STOP is permanent until PLAY/START (I9)
        if player.status == STATUS_CAPPED:
            return self._plan_capped(session, player, cmd, now)
        if cmd.word in PLAY_WORDS:
            self._apply_play(player, cmd)
            step = play.next_step(session, player, now)
            kind = copy.KIND_QUESTION if step.prompt is not None else copy.KIND_NEXT
            return Plan(player.id, [copy.next_message(step, now, self.quiet, kind)], inbound_kind="play")
        keyword = self._keyword_reply(session, player, cmd, now)
        if keyword is not None:
            return Plan(player.id, [keyword], inbound_kind=keyword.kind)
        return self._plan_answer(session, player, inbound, now)

    def _find_player(self, session: Session, inbound: Inbound) -> Player | None:
        player = session.scalars(select(Player).where(Player.linq_chat_id == inbound.chat_id).limit(1)).first()
        if player is None and inbound.sender_hash:
            player = session.scalars(select(Player).where(Player.channel == players.CHANNEL_SMS,
                                                          Player.phone_hash == inbound.sender_hash)
                                     .order_by(Player.id).limit(1)).first()
            if player is not None:  # same person, new chat (e.g. SMS → iMessage): keep their status and calls
                player.linq_chat_id = inbound.chat_id
        return player

    def _is_judge(self, cmd: Command) -> bool:
        if cmd.word not in PLAY_WORDS or not cmd.rest:
            return False
        keyword = self.settings.judge_keyword.get_secret_value().strip().upper()
        supplied = cmd.rest.split()[0].upper()
        return bool(keyword) and hmac.compare_digest(supplied.encode(), keyword.encode())

    def _tag(self, cmd: Command) -> str | None:
        if cmd.word not in PLAY_WORDS or not cmd.rest or self._is_judge(cmd):
            return None  # the judge keyword is private: never stored as a source tag
        return players.clean_source_tag(cmd.rest.split()[0])

    def _apply_play(self, player: Player, cmd: Command) -> None:
        if self._is_judge(cmd):
            player.is_tester = True
        tag = self._tag(cmd)
        if tag and not player.source_tag:
            player.source_tag = tag

    def _plan_new(self, session: Session, inbound: Inbound, cmd: Command, now: datetime) -> Plan:
        """A first text from a chat we don't know: STOP → stopped + one confirmation; over the public cap (and not
        the judge keyword) → CAPPED; otherwise onboarding = CONSENT + first question in one message, no link."""
        player = Player(channel=players.CHANNEL_SMS, linq_chat_id=inbound.chat_id, phone_hash=inbound.sender_hash,
                        status=STATUS_ACTIVE, is_tester=False, created_at=now, last_seen_at=now,
                        chat_health=str(inbound.health)[:32] if inbound.health else None)
        if cmd.is_stop:
            player.status, player.stopped_at = STATUS_STOPPED, now
            session.add(player)
            session.flush()
            return Plan(player.id, [copy.stop_confirmation()], first_outbound=True, inbound_kind="stop")
        judge = self._is_judge(cmd)
        if not judge and players.contact_counts(session, self.settings.public_player_cap).public >= \
                self.settings.public_player_cap:
            player.status = STATUS_CAPPED
            session.add(player)
            session.flush()
            replies = [copy.fixed(copy.KIND_CAPPED, copy.CAPPED)]
            if cmd.word == "WEB":
                replies.append(copy.web_link(self.settings.public_base_url))
            return Plan(player.id, replies, first_outbound=True, inbound_kind="capped")
        session.add(player)
        session.flush()
        plan = self._join(session, player, cmd, now, inbound_kind="onboarding")
        plan.first_outbound = True
        extra = self._keyword_reply(session, player, cmd, now) if cmd.word not in PLAY_WORDS else None
        if extra is not None and extra.kind != copy.KIND_SCORE:
            plan.messages.append(extra)
        return plan

    def _join(self, session: Session, player: Player, cmd: Command, now: datetime, inbound_kind: str) -> Plan:
        """(Re)join: active, consent time now, judge → tester, invite tag; reply CONSENT + the first question."""
        self._apply_play(player, cmd)
        player.status, player.stopped_at, player.consent_at = STATUS_ACTIVE, None, now
        step = play.next_step(session, player, now)
        return Plan(player.id, [copy.consent(step, now)], inbound_kind=inbound_kind)

    def _plan_capped(self, session: Session, player: Player, cmd: Command, now: datetime) -> Plan:
        """A capped player: PLAY/START gets in if the judge keyword or a free place allows it; WEB works; anything
        else gets the CAPPED copy again (no link)."""
        if cmd.word in PLAY_WORDS:
            cap = self.settings.public_player_cap
            if self._is_judge(cmd) or players.contact_counts(session, cap).public < cap:
                return self._join(session, player, cmd, now, inbound_kind="rejoin")
        if cmd.word == "WEB":
            return Plan(player.id, [copy.web_link(self.settings.public_base_url)], inbound_kind="web")
        return Plan(player.id, [copy.fixed(copy.KIND_CAPPED, copy.CAPPED)], inbound_kind="capped")

    def _keyword_reply(self, session: Session, player: Player, cmd: Command, now: datetime) -> copy.Outgoing | None:
        if cmd.word == "HELP":
            return copy.fixed(copy.KIND_HELP, copy.HELP)
        if cmd.word == "RULES":
            return copy.fixed(copy.KIND_RULES, copy.RULES)
        if cmd.word == "WEB":
            return copy.web_link(self.settings.public_base_url)
        if cmd.word == "SCORE":
            row, n_players = leaderboard.player_standing(session, player)
            return copy.score(row, n_players, locked_count(session, player.id))
        if cmd.word == "FEEDBACK":
            text = scrub_text(cmd.rest)[:FEEDBACK_MAX_CHARS].strip()
            if not text:
                return copy.fixed(copy.KIND_FEEDBACK, copy.FEEDBACK_EMPTY)
            session.add(Feedback(player_id=player.id, channel=players.CHANNEL_SMS, text=text, consent_to_quote=False,
                                 created_at=now))
            return copy.fixed(copy.KIND_FEEDBACK, copy.FEEDBACK_THANKS)
        return None

    def _plan_answer(self, session: Session, player: Player, inbound: Inbound, now: datetime) -> Plan:
        """Anything else from an active player answers their active question (SPEC §6.2): a valid number locks at
        `received_at` → typing, tapback, REVEAL, NEXT; an invalid one → ASK_NUMBER once per question."""
        lock_ts = inbound.received_at
        own = session.scalars(select(Forecast).where(Forecast.player_id == player.id, Forecast.locked_at == lock_ts,
                                                     Forecast.channel == players.CHANNEL_SMS).limit(1)).first()
        if own is not None:  # this very text locked already (a re-run after a crash): the same reveal and next
            return self._lock_plan(session, player, own, inbound, now)
        question = session.get(Question, player.active_question_id) if player.active_question_id else None
        if question is None or question.is_shadow:
            step = play.next_step(session, player, now)
            return Plan(player.id, [copy.next_message(step, now, self.quiet, copy.KIND_QUESTION)],
                        inbound_kind="answer")
        parsed = parse_probability(inbound.text)
        existing = play.forecast_for(session, player.id, question.id)
        if existing is not None:
            if not tries_an_answer(parsed):  # "thanks", "hi" after the last lock: just where the round stands
                step = play.next_step(session, player, now)
                kind = copy.KIND_QUESTION if step.prompt is not None else copy.KIND_NEXT
                return Plan(player.id, [copy.next_message(step, now, self.quiet, kind)], inbound_kind="answer",
                            question_id=question.id)
            return self._stands(session, player, existing, now, question.id)
        if parsed.value is None:
            if self._asked_before(session, player.id, question.id, inbound.message_id):
                return Plan(player.id, inbound_kind="answer", question_id=question.id)  # asked once: stay quiet
            return Plan(player.id, [copy.fixed(copy.KIND_ASK_NUMBER, copy.ASK_NUMBER, question_id=question.id)],
                        inbound_kind="answer", question_id=question.id)
        if not self._prompt_seen(session, player.id, question.id, lock_ts):
            step = play.next_step(session, player, now)  # sent before this prompt went out: show the question
            return Plan(player.id, [copy.next_message(step, now, self.quiet, copy.KIND_QUESTION)],
                        inbound_kind="answer", question_id=question.id)
        result = play.lock(session, player=player, question=question, p=parsed.value, lock_ts=lock_ts,
                           prompt_snapshot_id=player.prompt_snapshot_id, channel=players.CHANNEL_SMS)
        if result.status == play.LOCKED and result.forecast_id is not None:
            forecast = session.get(Forecast, result.forecast_id)
            assert forecast is not None
            return self._lock_plan(session, player, forecast, inbound, now)
        if result.status == play.ALREADY_LOCKED and result.forecast_id is not None:
            forecast = session.get(Forecast, result.forecast_id)
            assert forecast is not None
            return self._stands(session, player, forecast, now, question.id)
        step = play.next_step(session, player, now)
        if result.status == play.CLOSED:
            message = copy.closed(question.lock_deadline, get_station(question.station).tz, step, now, self.quiet)
        else:
            message = copy.with_lead(copy.UNAVAILABLE_LINE, step, now, self.quiet, copy.KIND_CLOSED)
        return Plan(player.id, [message], inbound_kind="answer", question_id=question.id)

    def _lock_plan(self, session: Session, player: Player, forecast: Forecast, inbound: Inbound,
                   now: datetime) -> Plan:
        reveal = play.reveal(session, forecast, self.settings.nebius_model_list)
        step = play.next_step(session, player, now)
        return Plan(player.id, [copy.reveal(reveal), copy.next_message(step, now, self.quiet)], typing=True,
                    tapback=(inbound.service in TAPBACK_SERVICES), inbound_kind="answer",
                    question_id=forecast.question_id)

    def _stands(self, session: Session, player: Player, forecast: Forecast, now: datetime,
                question_id: int) -> Plan:
        step = play.next_step(session, player, now)
        lead = copy.STANDS_LINE.format(p=formatting.percent(forecast.p))
        return Plan(player.id, [copy.with_lead(lead, step, now, self.quiet, copy.KIND_STANDS)], inbound_kind="answer",
                    question_id=question_id)

    @staticmethod
    def _asked_before(session: Session, player_id: int, question_id: int, message_id: str) -> bool:
        own = reply_key(message_id, 0)[:-1]  # this inbound's own keys don't count (a re-run must ask again)
        query = select(MessageLog.idempotency_key).where(
            MessageLog.player_id == player_id, MessageLog.direction == "out", MessageLog.kind == copy.KIND_ASK_NUMBER,
            MessageLog.question_id == question_id)
        return any(not (key or "").startswith(own) for key in session.scalars(query))

    @staticmethod
    def _prompt_seen(session: Session, player_id: int, question_id: int, lock_ts: datetime) -> bool:
        """False only when every prompt we recorded for this question went out after the answer arrived (two texts
        in a row: the second was typed before the next question existed, so it must not lock that question)."""
        query = select(func.min(MessageLog.created_at)).where(
            MessageLog.player_id == player_id, MessageLog.direction == "out", MessageLog.question_id == question_id,
            MessageLog.kind.in_(PROMPT_KINDS))
        first = session.scalar(query)
        return first is None or as_utc(first) <= lock_ts

    # ------------------------------------------------------------------------------------------------ records
    def _record_plan(self, inbound: Inbound, plan: Plan) -> None:
        with session_scope(self.factory) as session:
            self._record_plan_rows(session, inbound, plan)

    def _record_plan_rows(self, session: Session, inbound: Inbound, plan: Plan) -> None:
        """One inbound row (once per Linq message id) and one `pending` outbound row per reply with its key."""
        exists = session.scalars(select(MessageLog.id).where(MessageLog.direction == "in",
                                                             MessageLog.linq_message_id == inbound.message_id)).first()
        question = session.get(Question, plan.question_id) if plan.question_id else None
        if exists is None:
            session.add(MessageLog(created_at=inbound.received_at, player_id=plan.player_id, direction="in",
                                   kind=plan.inbound_kind[:16], linq_message_id=inbound.message_id[:128],
                                   question_id=plan.question_id, question_code=question.code if question else None))
        now = self.clock()
        for n, message in enumerate(plan.messages, 1):
            key = reply_key(inbound.message_id, n)
            q = session.get(Question, message.question_id) if message.question_id else None
            row = session.scalars(select(MessageLog).where(MessageLog.idempotency_key == key).limit(1)).first()
            if row is None:
                row = MessageLog(created_at=now, idempotency_key=key, direction="out")
                session.add(row)
            row.player_id, row.kind, row.status = plan.player_id, message.kind, notify.STATUS_PENDING
            row.question_id, row.question_code = message.question_id, q.code if q else None
        session.flush()

    def _record_send(self, key: str, result: LinqResult) -> None:
        with session_scope(self.factory) as session:
            row = session.scalars(select(MessageLog).where(MessageLog.idempotency_key == key).limit(1)).first()
            if row is None:
                return
            row.ok, row.latency_ms = result.ok, result.latency_ms
            row.status = notify.STATUS_SENT if result.ok else notify.STATUS_FAILED
            row.linq_message_id = result.message_id
            row.error = None if result.ok else (result.error or "send failed")[:500]
            if result.ok:
                row.sent_at = self.clock()

    def _record_call(self, player_id: int | None, kind: str, result: LinqResult, question_id: int | None) -> None:
        """A typing or tapback call (no key: Linq has none for them), for the /proof craft counts."""
        with session_scope(self.factory) as session:
            session.add(MessageLog(created_at=self.clock(), player_id=player_id, direction="out", kind=kind,
                                   question_id=question_id, ok=result.ok, latency_ms=result.latency_ms,
                                   status=notify.STATUS_SENT if result.ok else notify.STATUS_FAILED,
                                   sent_at=self.clock() if result.ok else None,
                                   error=None if result.ok else (result.error or "failed")[:300]))

    def _mark_player(self, player_id: int | None, *, stopped: bool = False, blocked: bool = False) -> None:
        if player_id is None:
            return
        with session_scope(self.factory) as session:
            player = session.get(Player, player_id)
            if player is None:
                return
            if stopped and player.status != STATUS_STOPPED:
                player.status, player.stopped_at = STATUS_STOPPED, self.clock()
            if blocked:
                player.chat_health = notify.CHAT_BLOCKED

    def _skip_rows(self, keys: list[str], reason: str) -> None:
        with session_scope(self.factory) as session:
            for row in session.scalars(select(MessageLog).where(MessageLog.idempotency_key.in_(keys))):
                if row.status == notify.STATUS_PENDING:
                    row.status, row.ok, row.error = notify.STATUS_SKIPPED, False, reason

    # ------------------------------------------------------------------------------------------------ actions
    async def _execute(self, inbound: Inbound, plan: Plan) -> None:
        """Typing → tapback → the replies in order (SPEC §6.2), honoring chat health."""
        if not plan.messages:
            return
        stop_only = all(m.kind == copy.KIND_STOP for m in plan.messages)
        if _unhealthy(inbound.health) and not stop_only:
            keys = [reply_key(inbound.message_id, n) for n in range(1, len(plan.messages) + 1)]
            await asyncio.to_thread(self._skip_rows, keys, f"chat health {inbound.health}: not sending")
            return
        if self.client is not None and plan.typing:
            result = await self.client.start_typing(inbound.chat_id)
            await asyncio.to_thread(self._record_call, plan.player_id, "typing", result, plan.question_id)
        if self.client is not None and plan.tapback:
            result = await self.client.react(inbound.message_id)
            await asyncio.to_thread(self._record_call, plan.player_id, "tapback", result, plan.question_id)
        await self._send_all(inbound, plan)

    async def _send_all(self, inbound: Inbound, plan: Plan) -> bool:
        """Send the plan's messages in order with keys `in-{id}-1..3`; stop at the first failure. True if all sent."""
        for n, message in enumerate(plan.messages, 1):
            key = reply_key(inbound.message_id, n)
            if self.client is None:
                result = LinqResult(ok=False, error="LINQ_API_KEY is not set: nothing was sent")
            else:
                result = await self.client.send_message(inbound.chat_id, copy.send_body(message, key))
            await asyncio.to_thread(self._record_send, key, result)
            if result.ok:
                continue
            log.warning("linq send %s failed: %s", key, result.error)
            if result.opted_out and message.kind != copy.KIND_STOP:
                await asyncio.to_thread(self._mark_player, plan.player_id, stopped=True)
            elif result.chat_blocked:
                await asyncio.to_thread(self._mark_player, plan.player_id, blocked=True)
            rest = [reply_key(inbound.message_id, i) for i in range(n + 1, len(plan.messages) + 1)]
            if rest:
                await asyncio.to_thread(self._skip_rows, rest, "an earlier reply to this text failed")
            return False
        return True


def locked_count(session: Session, player_id: int) -> int:
    """How many live (non-shadow) questions the player has locked."""
    query = (select(func.count(Forecast.id)).join(Question, Question.id == Forecast.question_id)
             .where(Forecast.player_id == player_id, Question.is_shadow.is_(False),
                    Forecast.origin == play.ORIGIN_PLAYER))
    return int(session.scalar(query) or 0)


# ==================================================================================================== notifier
class LinqNotifier:
    """Settlement texts over Linq (`services/notify.Notifier`): SETTLEMENT copy from the scorecard, the stored key
    `settle-{question}-{player}` inside the message body. 403 / 2024 stops the player; other 403s mark the chat."""

    def __init__(self, client: LinqClient | Any | None, factory: sessionmaker[Session], clock: Any = utcnow) -> None:
        self.client = client
        self.factory = factory
        self.clock = clock

    async def send_settlement(self, notice: SettlementNotice) -> SendOutcome:
        """Send one settlement text; never raises for transport errors."""
        if self.client is None:
            return SendOutcome(ok=False, error="LINQ_API_KEY is not set: nothing was sent")
        body = copy.send_body(copy.settlement(notice.scorecard), notice.idempotency_key)
        result = await self.client.send_message(notice.chat_id, body)
        if not result.ok:
            if result.opted_out or result.chat_blocked:
                await asyncio.to_thread(self._mark, notice.player_id, result.opted_out)
            return SendOutcome(ok=False, error=result.error, latency_ms=result.latency_ms)
        return SendOutcome(ok=True, linq_message_id=result.message_id, latency_ms=result.latency_ms)

    def _mark(self, player_id: int, opted_out: bool) -> None:
        with session_scope(self.factory) as session:
            player = session.get(Player, player_id)
            if player is None:
                return
            if opted_out:
                player.status, player.stopped_at = STATUS_STOPPED, self.clock()
            else:
                player.chat_health = notify.CHAT_BLOCKED

"""Linq webhooks (SPEC §6.2 steps 1–3; LINQ-4, NFR-4, D-030) and the webhook subscription (SPEC §6.3).

`POST /webhooks/linq` (the subscription pins `?version=2026-02-03`; the route reads and ignores the query):

1. Read the **raw body** and verify the Standard Webhooks signature: `webhook-signature` holds space-separated
   `v1,<base64>` entries, each an HMAC-SHA256 over `"{webhook-id}.{webhook-timestamp}.{raw body}"` keyed with the
   base64-decoded secret (minus `whsec_`); constant-time compare; `webhook-timestamp` must be within 5 minutes of now
   (either side). Secrets: `LINQ_WEBHOOK_SECRET` and the one `ensure_webhook` stored in `app_kv`. Bad or missing
   signature, or no secret configured → 401.
2. Dedupe: the body's `event_id` goes in `webhook_events.webhook_id` (unique; the same on every Linq retry), and
   (`event_type`, Linq message id) is unique too. A duplicate gets 200 at once and is never processed again.
3. Store the **sanitized** payload (`pending`) with `received_at` = when the request reached the app — the SMS
   `lock_ts` (SPEC §5.6) — answer 200 right away and process in the background (`bot.LinqBot.process_event`); the
   1-minute `process_webhooks` sweep picks up anything left `pending` after a restart.

Sanitizing (NFR-4): every `handle` (the sender's phone or Apple ID email, our line) becomes a salted hash, chat
`display_name`s (they default to phone numbers) are dropped, any other phone- or email-shaped value is hashed, and
phone-like digit runs inside message text are replaced. Chat and message ids stay: the bot needs them to reply.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.channels.linq.client import LinqClient
from app.channels.web import received_at
from app.config import Settings
from app.core.privacy import normalize_e164
from app.db import session_scope
from app.models import AppKV, WebhookEvent
from app.services.players import phone_hash_for
from app.timeutil import as_utc, iso_utc

log = logging.getLogger(__name__)

WEBHOOK_VERSION = "2026-02-03"
WEBHOOK_PATH = "/webhooks/linq"
SUBSCRIBE_EVENTS = ("message.received", "message.failed", "message.delivered")
SIGNATURE_TOLERANCE_S = 300  # Linq: reject timestamps more than 5 minutes old (Standard Webhooks: or ahead, D-030)
KV_WEBHOOK = "linq_webhook"  # app_kv: {subscription_id, target_url, signing_secret, stored_at}
KV_LINE_CHECK = "linq_line_check"  # app_kv: {ok, number_hash (salted), checked_at}
STATUS_PENDING = "pending"

_PHONE_SHAPED = re.compile(r"^\+?[\d\s().-]+$")  # a whole value that is a phone number (10-15 digits)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_EMAIL_IN_TEXT = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_PHONE_IN_TEXT = re.compile(r"(?<![\w.])\+?\d(?:[\s().-]*\d){6,}")  # 7+ digits, with or without separators
_FREE_TEXT_KEYS = {"value", "subject", "reason", "text", "body"}

router = APIRouter()


# ==================================================================================================== signature
def decode_secret(secret: str) -> bytes | None:
    """The HMAC key for a `whsec_…` secret (base64 after the prefix), or `None` if it isn't valid base64."""
    raw = (secret or "").strip().removeprefix("whsec_")
    if not raw:
        return None
    try:
        return base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return None


def sign(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    """The base64 HMAC-SHA256 of `"{msg_id}.{timestamp}.{body}"` (no `v1,` prefix). Raises for an unusable secret."""
    key = decode_secret(secret)
    if key is None:
        raise ValueError("signing secret is not whsec_ + base64")
    return base64.b64encode(hmac.new(key, f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()).decode()


def verify_signature(secrets: Sequence[str], headers: Mapping[str, str], body: bytes, now: datetime) -> str | None:
    """`None` when `body` carries a valid Standard Webhooks signature from any of `secrets`, else why not."""
    msg_id = headers.get("webhook-id") or ""
    timestamp = headers.get("webhook-timestamp") or ""
    signature = headers.get("webhook-signature") or ""
    if not (msg_id and timestamp and signature):
        return "missing signature headers"
    try:
        sent_at = int(timestamp)
    except ValueError:
        return "webhook-timestamp is not a Unix time"
    if abs(as_utc(now).timestamp() - sent_at) > SIGNATURE_TOLERANCE_S:
        return "webhook-timestamp is more than 5 minutes away from now"
    offered = [entry.split(",", 1)[1] for entry in signature.split() if entry.startswith("v1,")]
    for secret in secrets:
        if decode_secret(secret) is None:
            log.error("a Linq signing secret is not whsec_ + base64; ignoring it")
            continue
        expected = sign(secret, msg_id, timestamp, body)
        if any(hmac.compare_digest(expected.encode(), candidate.encode()) for candidate in offered):
            return None
    return "signature does not match"


def signing_secrets(factory: sessionmaker[Session], settings: Settings) -> list[str]:
    """Every secret a webhook may be signed with: `LINQ_WEBHOOK_SECRET`, then the one stored by `ensure_webhook`."""
    found: list[str] = []
    if settings.linq_webhook_secret is not None and settings.linq_webhook_secret.get_secret_value().strip():
        found.append(settings.linq_webhook_secret.get_secret_value().strip())
    stored = stored_webhook(factory)
    if stored and isinstance(stored.get("signing_secret"), str) and stored["signing_secret"] not in found:
        found.append(stored["signing_secret"])
    return found


def stored_webhook(factory: sessionmaker[Session]) -> dict[str, Any] | None:
    """What `ensure_webhook` stored in `app_kv` (subscription id, target URL, signing secret), or `None`."""
    with session_scope(factory) as session:
        row = session.get(AppKV, KV_WEBHOOK)
        return dict(row.value) if row is not None and isinstance(row.value, dict) else None


# ==================================================================================================== sanitizing
def handle_hash(settings: Settings, handle: str) -> str | None:
    """Salted hash of a sender handle: the phone hash (`players.phone_hash`) for a number, a salted hash of the
    lower-cased address for an Apple ID email. `None` when `PHONE_HASH_SALT` is unset (we never store unsalted)."""
    salt = settings.phone_hash_salt.get_secret_value() if settings.phone_hash_salt else ""
    if not salt or not handle or not handle.strip():
        return None
    try:
        normalize_e164(handle)
        return phone_hash_for(settings, handle)
    except ValueError:
        return hashlib.sha256((salt + "handle:" + handle.strip().lower()).encode("utf-8")).hexdigest()


def scrub_text(text: str) -> str:
    """Free text (a message body) with emails and phone-like digit runs (7+ digits) replaced."""
    return _PHONE_IN_TEXT.sub("<number>", _EMAIL_IN_TEXT.sub("<email>", text))


def sanitize(payload: Any, hasher: Callable[[str], str | None]) -> Any:
    """A copy of a webhook payload that is safe to store (see the module docstring)."""

    def hashed(value: str) -> str:
        return hasher(value) or "<handle>"

    def walk(value: Any, key: str | None = None) -> Any:
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in value.items():
                if k == "display_name":
                    continue
                if k in ("handle", "from", "to") and isinstance(v, str):
                    out[k] = hashed(v)
                else:
                    out[k] = walk(v, k)
            return out
        if isinstance(value, list):
            return [walk(v, key) for v in value]
        if isinstance(value, str):
            stripped = value.strip()
            digits = sum(c.isdigit() for c in stripped)
            if _EMAIL.match(stripped) or (_PHONE_SHAPED.match(stripped) and 10 <= digits <= 15):
                return hashed(value)
            return scrub_text(value) if key in _FREE_TEXT_KEYS else value
        return value

    return walk(payload)


# ==================================================================================================== storage
@dataclass(frozen=True)
class StoredEvent:
    """A webhook delivery after the insert: its row id, or `duplicate=True` (already stored; nothing to do)."""

    id: int | None
    duplicate: bool


def event_message_id(payload: Mapping[str, Any]) -> str | None:
    """The Linq message id a `message.*` event is about (`data.id`, or `data.message_id` on `message.failed`)."""
    event_type = str(payload.get("event_type") or "")
    data = payload.get("data")
    if not event_type.startswith("message.") or not isinstance(data, Mapping):
        return None
    value = data.get("message_id") if "message_id" in data else data.get("id")
    return str(value)[:128] if value else None


def store_event(factory: sessionmaker[Session], payload: Mapping[str, Any], header_id: str, received: datetime,
                settings: Settings) -> StoredEvent:
    """Insert the sanitized event as `pending` (dedupe on `event_id` and on (type, message id))."""
    event_id = str(payload.get("event_id") or header_id)[:128]
    row = WebhookEvent(webhook_id=event_id, event_type=str(payload.get("event_type") or "unknown")[:64],
                       received_at=as_utc(received), status=STATUS_PENDING, attempts=0,
                       message_id=event_message_id(payload),
                       payload=sanitize(dict(payload), lambda handle: handle_hash(settings, handle)))
    with session_scope(factory) as session:
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError:
            return StoredEvent(id=None, duplicate=True)
        return StoredEvent(id=row.id, duplicate=False)


@router.post(WEBHOOK_PATH)
async def linq_webhook(request: Request, background: BackgroundTasks) -> JSONResponse:
    """Verify, dedupe, store and acknowledge a Linq webhook; the bot processes it after the response (SPEC §6.2)."""
    arrived = received_at(request)  # stamped by ReceivedAtMiddleware as the request came in: the SMS lock_ts
    body = await request.body()
    state = request.app.state
    secrets = await asyncio.to_thread(signing_secrets, state.session_factory, state.settings)
    if not secrets:
        log.error("Linq webhook refused: no signing secret (set LINQ_WEBHOOK_SECRET or run ensure-webhook)")
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    reason = verify_signature(secrets, request.headers, body, state.clock())
    if reason is not None:
        log.warning("Linq webhook refused: %s", reason)
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "body is not a JSON object"}, status_code=400)
    stored = await asyncio.to_thread(store_event, state.session_factory, payload,
                                     request.headers.get("webhook-id", ""), arrived, state.settings)
    if stored.duplicate:
        return JSONResponse({"ok": True, "duplicate": True})
    bot = getattr(state, "linq_bot", None)
    if bot is not None and stored.id is not None:
        background.add_task(bot.process_event, stored.id)
    return JSONResponse({"ok": True})


# ================================================================================================ subscription
def target_url(public_base_url: str) -> str:
    """`{PUBLIC_BASE_URL}/webhooks/linq?version=2026-02-03` (the payload version is pinned in the URL)."""
    return f"{public_base_url.strip().rstrip('/')}{WEBHOOK_PATH}?version={WEBHOOK_VERSION}"


def _store_secret(factory: sessionmaker[Session], subscription_id: str | None, target: str, secret: str,
                  now: datetime) -> None:
    with session_scope(factory) as session:
        value = {"subscription_id": subscription_id, "target_url": target, "signing_secret": secret,
                 "stored_at": iso_utc(now)}
        row = session.get(AppKV, KV_WEBHOOK)
        if row is None:
            session.add(AppKV(key=KV_WEBHOOK, value=value, updated_at=as_utc(now)))
        else:
            row.value = value
            row.updated_at = as_utc(now)


def _secret_source(factory: sessionmaker[Session], settings: Settings, subscription_id: str) -> str | None:
    stored = stored_webhook(factory)
    if stored and stored.get("subscription_id") == subscription_id and stored.get("signing_secret"):
        return "app_kv"
    if settings.linq_webhook_secret is not None and settings.linq_webhook_secret.get_secret_value().strip():
        return "env"
    return None


async def ensure_webhook(client: LinqClient, factory: sessionmaker[Session], settings: Settings,
                         now: datetime) -> tuple[int, dict[str, Any]]:
    """Create or verify our subscription (SPEC §6.3), idempotently. Returns `(http status, JSON body)`.

    Lists subscriptions; one with exactly our target URL is reused (each URL can exist once per account) and its
    secret must come from `LINQ_WEBHOOK_SECRET` or `app_kv`, else `{"warning": "missing_secret"}`. Otherwise creates
    one for `message.received`, `message.failed`, `message.delivered` and stores the creation-only `signing_secret`
    in `app_kv` at once. Subscriptions with other URLs (e.g. Linq's own) are never touched. Never returns a secret.
    """
    target = target_url(settings.public_base_url or "")
    listed = await client.list_webhook_subscriptions()
    if not listed.ok:
        return 502, {"ok": False, "step": "list", "error": listed.error}
    subscriptions = listed.data.get("subscriptions") if isinstance(listed.data, dict) else None
    ours = [s for s in subscriptions or [] if isinstance(s, dict) and s.get("target_url") == target]
    if ours:
        sub = ours[0]
        source = await asyncio.to_thread(_secret_source, factory, settings, str(sub.get("id")))
        body: dict[str, Any] = {"ok": True, "created": False, "subscription_id": sub.get("id"), "target_url": target,
                                "events": sub.get("subscribed_events"), "is_active": sub.get("is_active"),
                                "secret": source}
        missing = sorted(set(SUBSCRIBE_EVENTS) - set(sub.get("subscribed_events") or []))
        if missing:
            body["missing_events"] = missing
        if source is None:
            body["warning"] = "missing_secret"
            body["fix"] = ("Linq shows a signing secret only when a subscription is created. Set LINQ_WEBHOOK_SECRET "
                           "to it, or delete this subscription in the Linq dashboard and call ensure-webhook again.")
        return 200, body
    created = await client.create_webhook_subscription(target, list(SUBSCRIBE_EVENTS))
    if not created.ok:
        return 502, {"ok": False, "step": "create", "error": created.error}
    data = created.data if isinstance(created.data, dict) else {}
    secret = data.get("signing_secret")
    subscription_id = str(data.get("id")) if data.get("id") else None
    body = {"ok": True, "created": True, "subscription_id": subscription_id, "target_url": target,
            "events": data.get("subscribed_events"), "is_active": data.get("is_active")}
    if isinstance(secret, str) and secret:
        await asyncio.to_thread(_store_secret, factory, subscription_id, target, secret, now)  # before anything else
        body["secret"] = "app_kv"
    else:
        body["secret"] = None
        body["warning"] = "missing_secret"
    return 200, body


def pending_events(session: Session, limit: int = 100) -> list[WebhookEvent]:
    """Events not processed yet, oldest first (for the sweep and admin checks)."""
    query = (select(WebhookEvent).where(WebhookEvent.status == STATUS_PENDING)
             .order_by(WebhookEvent.received_at, WebhookEvent.id).limit(limit))
    return list(session.scalars(query))


# ================================================================================================== line check
def _configured_number_hash(settings: Settings) -> str | None:
    number = (settings.linq_phone_number or "").strip()
    if not number:
        return None
    try:
        return phone_hash_for(settings, number)
    except ValueError:  # not a number, or no salt: nothing to remember
        return None


async def check_line(client: LinqClient, factory: sessionmaker[Session], settings: Settings, now: datetime) -> str:
    """Is `LINQ_PHONE_NUMBER` (shown publicly with PLAY, the `sms:` link and the QR) really our Linq line?
    `ok` / `mismatch` / `unknown` (Linq didn't answer) / `unset`. The verdict is stored in `app_kv` with a salted hash
    of the configured number (never the number), so a restart keeps a wrong number hidden until it is changed."""
    configured = (settings.linq_phone_number or "").strip()
    if not configured:
        return "unset"
    try:
        wanted = normalize_e164(configured)
    except ValueError:
        return "mismatch"
    result = await client.list_phone_numbers()
    lines = result.data.get("phone_numbers") if result.ok and isinstance(result.data, dict) else None
    if not isinstance(lines, list):
        return "unknown"
    numbers = set()
    for line in lines:
        try:
            numbers.add(normalize_e164(str(line.get("phone_number") or "")))
        except (ValueError, AttributeError):
            continue
    ok = wanted in numbers
    fingerprint = _configured_number_hash(settings)
    if fingerprint is not None:
        def store() -> None:
            with session_scope(factory) as session:
                value = {"ok": ok, "number_hash": fingerprint, "checked_at": iso_utc(now)}
                row = session.get(AppKV, KV_LINE_CHECK)
                if row is None:
                    session.add(AppKV(key=KV_LINE_CHECK, value=value, updated_at=as_utc(now)))
                else:
                    row.value, row.updated_at = value, as_utc(now)

        await asyncio.to_thread(store)
    if not ok:
        log.error("LINQ_PHONE_NUMBER is not the Linq line: the play-by-text panel, sms: link and QR are hidden")
    return "ok" if ok else "mismatch"


def line_check_failed(factory: sessionmaker[Session], settings: Settings) -> bool:
    """True when the last line check found that the *currently configured* number is not our Linq line."""
    fingerprint = _configured_number_hash(settings)
    if fingerprint is None:
        return False
    with session_scope(factory) as session:
        row = session.get(AppKV, KV_LINE_CHECK)
        value = row.value if row is not None and isinstance(row.value, dict) else {}
    return value.get("ok") is False and value.get("number_hash") == fingerprint

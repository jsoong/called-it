"""T11 spike: confirm the Linq Partner API V3 contract with read-only calls; pure helpers for the recorded contract.

    python scripts/spike_linq.py             # local checks + read-only authenticated GETs, print PASS/FAIL
    python scripts/spike_linq.py --offline   # local checks only (settings, sandbox expiry, fixtures), no network

Network: **GET only**, to `LINQ_API_BASE` (default `https://api.linqapp.com/api/partner/v3`) with the bearer
`LINQ_API_KEY` from the settings. The script has no code path that sends a message, starts typing, reacts, shares a
contact card or creates/updates/deletes a webhook subscription (`tests/test_linq_fixtures.py` checks the source).
Output is status codes, counts, field names and enum values only: never phone numbers, chat ids, message text,
display names, target URLs or secrets. Exit status 1 if any check fails.

The `validate_*`, `idempotency_key_ok`, `standard_webhook_signature`, `redact` and `phone_free` helpers are pure;
`tests/test_linq_fixtures.py` runs them offline on `tests/fixtures/linq/`, so the contract written down in
`docs/api-notes/linq.md` stays checked. The production client, webhook route and bot are T12's (`app/channels/linq/`).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

FIXTURES = REPO / "tests" / "fixtures" / "linq"
USER_AGENT = "called-it-spike/1.0"

# ------------------------------------------------------------------------------------------------- the contract
API_BASE_SUFFIX = "/api/partner/v3"
WEBHOOK_VERSION = "2026-02-03"
WEBHOOK_PATH = "/webhooks/linq"
# What T12 subscribes to: inbound texts (the game), failures (mark message_log failed), deliveries (latency on /proof;
# iMessage only, SMS never sends one).
SUBSCRIBE_EVENTS = ("message.received", "message.failed", "message.delivered")
HEALTH_STATUSES = frozenset({"HEALTHY", "AT_RISK", "CRITICAL", "OPTED_OUT"})
SERVICES = frozenset({"iMessage", "RCS", "SMS"})
TAPBACKS = frozenset({"love", "like", "dislike", "laugh", "emphasize", "question"})
SCREEN_EFFECTS = frozenset({"confetti", "fireworks", "lasers", "sparkles", "celebration", "hearts", "love", "balloons",
                            "happy_birthday", "echo", "spotlight"})
BUBBLE_EFFECTS = frozenset({"slam", "loud", "gentle", "invisible"})
PART_TYPES = frozenset({"text", "media", "link", "app_clip", "imessage_app"})
SOLO_PART_TYPES = frozenset({"link", "app_clip", "imessage_app"})  # must be the only part in their message
TEXT_MAX = 10_000
LINK_MAX = 2_048
IDEMPOTENCY_MAX = 255
# Linq only caps the length (255). Our own rule (SPEC §6.2, I16) is stricter: letters, digits, `-`, `_`; no colons.
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
SIGNATURE_TOLERANCE_S = 300  # Linq: reject webhook timestamps more than 5 minutes old
SANDBOX_MUST_LAST_UNTIL = datetime(2026, 12, 23, 23, 59, tzinfo=UTC)  # REQUIREMENTS LINQ-1
ENVELOPE_KEYS = ("api_version", "webhook_version", "event_type", "event_id", "created_at", "trace_id", "partner_id",
                 "data")
ERROR_CODES = {  # the ones T12 branches on (docs: /channel/imessage/error)
    1007: "rate limited (429, honor Retry-After / error.retry_after)",
    2004: "unauthorized (401, bad or missing bearer)",
    2005: "access denied (403)",
    2008: "recipient not allowed (403, sandbox: they must text first)",
    2013: "chat unavailable (409)",
    2024: "recipient opted out (403, Linq-side STOP block)",
    2026: "recipient blocked (403)",
    2027: "line restricted by reputation (403)",
    4004: "service unavailable (503, retry after 30 s)",
}

# Phone-shaped text: `+` and 10-15 digits, or a 3-3-4 group with separators (same idea as check_invariants.py).
_PHONE_RE = re.compile(r"\+\d{10,15}|(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


# ------------------------------------------------------------------------------------------------ pure helpers
def idempotency_key_ok(key: object) -> bool:
    """True when `key` fits Linq's 255-char limit and our charset rule `/^[a-zA-Z0-9_-]+$/` (SPEC §6.2)."""
    return isinstance(key, str) and bool(IDEMPOTENCY_KEY_RE.fullmatch(key))


def standard_webhook_signature(secret: str, msg_id: str, timestamp: int | str, body: bytes) -> str:
    """The `v1,<base64>` signature Linq puts in `webhook-signature` (Standard Webhooks, HMAC-SHA256).

    Signed content is `"{webhook-id}.{webhook-timestamp}.{raw body}"`; the key is the base64-decoded secret after the
    `whsec_` prefix. A header may carry several space-separated signatures; any one matching is enough.
    """
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{msg_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def phone_free(value: Any) -> bool:
    """True when no string anywhere in `value` (nested JSON) looks like a phone number."""
    return not any(_PHONE_RE.search(s) for s in _strings(value))


def redact(text: str) -> str:
    """Replace phone numbers, emails and UUIDs (chat/message ids) so the text is safe to print."""
    text = _PHONE_RE.sub("<phone>", text)
    text = _EMAIL_RE.sub("<email>", text)
    return _UUID_RE.sub("<id>", text)


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(value, list | tuple):
        for v in value:
            yield from _strings(v)


def _get(obj: Any, path: str) -> Any:
    for key in path.split("."):
        if not isinstance(obj, Mapping) or key not in obj:
            return _MISSING
        obj = obj[key]
    return obj


_MISSING = object()


def validate_envelope(payload: Mapping[str, Any]) -> list[str]:
    """Problems with the shared webhook envelope (`event_id`, `event_type`, `webhook_version`, `data`, …)."""
    problems = [f"missing {k}" for k in ENVELOPE_KEYS if k not in payload]
    if payload.get("api_version") not in (None, "v3"):
        problems.append(f"api_version {payload.get('api_version')!r}")
    if not isinstance(payload.get("data"), Mapping):
        problems.append("data is not an object")
    return problems


def validate_message_received(payload: Mapping[str, Any]) -> list[str]:
    """Problems with a `message.received` event in the `2026-02-03` shape (the fields T12 reads)."""
    problems = validate_envelope(payload)
    if problems:
        return problems
    if payload["event_type"] != "message.received":
        problems.append(f"event_type {payload['event_type']!r}")
    if payload["webhook_version"] != WEBHOOK_VERSION:
        problems.append(f"webhook_version {payload['webhook_version']!r} (expected {WEBHOOK_VERSION})")
        return problems  # 2025-01-01 nests everything differently; nothing below applies
    data = payload["data"]
    for path in ("chat.id", "chat.health_status.status", "id", "direction", "sender_handle.handle", "parts",
                 "service"):
        if _get(data, path) is _MISSING:
            problems.append(f"missing data.{path}")
    if problems:
        return problems
    if "is_group" not in data["chat"]:
        problems.append("missing data.chat.is_group")  # nullable in the schema, but present
    elif data["chat"]["is_group"] not in (True, False, None):
        problems.append("data.chat.is_group is not a bool/null")
    if data["chat"]["health_status"]["status"] not in HEALTH_STATUSES:
        problems.append(f"health_status {data['chat']['health_status']['status']!r}")
    if data["direction"] != "inbound":
        problems.append(f"direction {data['direction']!r}")
    if data["service"] not in SERVICES:
        problems.append(f"service {data['service']!r}")
    if not isinstance(data["parts"], list):
        problems.append("parts is not a list")
    else:
        for i, part in enumerate(data["parts"]):
            if part.get("type") not in PART_TYPES:
                problems.append(f"parts[{i}].type {part.get('type')!r}")
            elif part["type"] == "text" and not isinstance(part.get("value"), str):
                problems.append(f"parts[{i}] text without a string value")
    return problems


def validate_message_failed(payload: Mapping[str, Any]) -> list[str]:
    """Problems with a `message.failed` event (both payload versions share this flat shape)."""
    problems = validate_envelope(payload)
    if problems:
        return problems
    if payload["event_type"] != "message.failed":
        problems.append(f"event_type {payload['event_type']!r}")
    for key in ("chat_id", "message_id", "code", "reason", "failed_at"):
        if key not in payload["data"]:
            problems.append(f"missing data.{key}")
    if "code" in payload["data"] and not isinstance(payload["data"]["code"], int):
        problems.append("data.code is not an int")
    return problems


def validate_send_body(body: Mapping[str, Any]) -> list[str]:
    """Problems with a `POST /v3/chats/{chatId}/messages` body as T12 will build it (SPEC §6.2 + Linq limits).

    Requires an `idempotency_key` inside `message` (I16) that matches our charset, and enforces Linq's part rules:
    1–100 parts, no two text parts in a row, `link`/`app_clip`/`imessage_app` alone, text ≤ 10,000 chars, link ≤ 2,048.
    """
    problems: list[str] = []
    message = body.get("message")
    if not isinstance(message, Mapping):
        return ["missing message object"]
    unknown = set(body) - {"message", "override_optout", "force_notify"}
    if unknown:
        problems.append(f"unknown top-level keys {sorted(unknown)}")
    if "idempotency_key" in body:
        problems.append("idempotency_key must sit inside message, not at the top level")
    key = message.get("idempotency_key")
    if key is None:
        problems.append("missing message.idempotency_key")
    elif not idempotency_key_ok(key):
        problems.append(f"idempotency_key {key!r} breaks /^[a-zA-Z0-9_-]+$/ or the 255-char limit")
    parts = message.get("parts")
    if not isinstance(parts, list) or not 1 <= len(parts) <= 100:
        return [*problems, "parts must be a list of 1-100 items"]
    types = [p.get("type") for p in parts]
    for i, (part, kind) in enumerate(zip(parts, types, strict=True)):
        if kind not in PART_TYPES:
            problems.append(f"parts[{i}].type {kind!r}")
        elif kind == "text" and not (isinstance(part.get("value"), str) and 0 < len(part["value"]) <= TEXT_MAX):
            problems.append(f"parts[{i}] text must be 1-{TEXT_MAX} chars")
        elif kind == "link" and not (isinstance(part.get("value"), str) and len(part["value"]) <= LINK_MAX):
            problems.append(f"parts[{i}] link must be a URL of at most {LINK_MAX} chars")
    if any(t in SOLO_PART_TYPES for t in types) and len(types) > 1:
        problems.append("a link/app_clip/imessage_app part must be the only part")
    if any(a == b == "text" for a, b in zip(types, types[1:])):
        problems.append("two text parts in a row")
    effect = message.get("effect")
    if effect is not None:
        allowed = {"screen": SCREEN_EFFECTS, "bubble": BUBBLE_EFFECTS}.get(effect.get("type"))
        if allowed is None or effect.get("name") not in allowed:
            problems.append(f"effect {effect!r}")
    return problems


def validate_reaction_body(body: Mapping[str, Any]) -> list[str]:
    """Problems with a `POST /v3/messages/{messageId}/reactions` body for a built-in tapback."""
    problems = []
    if body.get("operation") not in ("add", "remove"):
        problems.append(f"operation {body.get('operation')!r}")
    if body.get("type") not in TAPBACKS:
        problems.append(f"type {body.get('type')!r} is not a built-in tapback")
    return problems


def validate_error(payload: Mapping[str, Any], status: int | None = None) -> list[str]:
    """Problems with a Linq error body: `{"success": false, "error": {status, code, message, doc_url}, "trace_id"}`."""
    problems = []
    if payload.get("success") is not False:
        problems.append("success is not false")
    err = payload.get("error")
    if not isinstance(err, Mapping):
        return [*problems, "missing error object"]
    for key in ("status", "code", "message", "doc_url"):
        if key not in err:
            problems.append(f"missing error.{key}")
    if status is not None and err.get("status") != status:
        problems.append(f"error.status {err.get('status')!r} != HTTP {status}")
    if err.get("status") == 429 and not isinstance(err.get("retry_after"), int):
        problems.append("429 without an integer error.retry_after")
    return problems


def validate_subscription_list(payload: Mapping[str, Any]) -> list[str]:
    """Problems with `GET /v3/webhook-subscriptions`: the list never carries a `signing_secret`."""
    subs = payload.get("subscriptions")
    if not isinstance(subs, list):
        return ["missing subscriptions list"]
    problems = []
    for i, sub in enumerate(subs):
        for key in ("id", "target_url", "subscribed_events", "is_active"):
            if key not in sub:
                problems.append(f"subscriptions[{i}] missing {key}")
        if "signing_secret" in sub:
            problems.append(f"subscriptions[{i}] carries a signing_secret")
    return problems


def target_url_summary(url: str) -> dict[str, Any]:
    """What we may print about a subscription URL: Linq's own?, path is ours?, version pinned? (no host or query)."""
    from urllib.parse import parse_qs, urlsplit

    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return {"https": parts.scheme == "https", "linq_owned": host == "linqapp.com" or host.endswith(".linqapp.com"),
            "path_is_ours": parts.path.rstrip("/") == WEBHOOK_PATH,
            "version": (parse_qs(parts.query).get("version") or [None])[0]}


def sandbox_expiry_ok(raw: str | None) -> tuple[bool, str]:
    """`LINQ_SANDBOX_EXPIRES_AT` parses as an aware UTC instant at or after Dec 23 23:59 UTC (REQUIREMENTS LINQ-1)."""
    if not raw:
        return False, "LINQ_SANDBOX_EXPIRES_AT is not set"
    try:
        when = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return False, "LINQ_SANDBOX_EXPIRES_AT is not ISO 8601"
    if when.tzinfo is None:
        return False, "LINQ_SANDBOX_EXPIRES_AT has no UTC offset"
    when = when.astimezone(UTC)
    ok = when >= SANDBOX_MUST_LAST_UNTIL
    return ok, f"expires {when:%Y-%m-%d %H:%M}Z ({'>=' if ok else '<'} 2026-12-23 23:59Z)"


# ---------------------------------------------------------------------------------------------------- checks
@dataclass
class Check:
    name: str
    ok: bool
    detail: str


class ReadOnlyLinq:
    """A GET-only client for the spike. There is deliberately no method for any other HTTP verb."""

    def __init__(self, base: str, token: str | None) -> None:
        import httpx

        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(base_url=base.rstrip("/"), headers=headers,
                                    timeout=httpx.Timeout(20.0, connect=5.0))

    def get(self, path: str, **params: Any) -> tuple[int, Any, Mapping[str, str]]:
        response = self._client.get(path, params=params or None)
        try:
            body = response.json()
        except ValueError:
            body = None
        return response.status_code, body, response.headers

    def close(self) -> None:
        self._client.close()


def _error_summary(status: int, body: Any) -> str:
    if isinstance(body, Mapping) and isinstance(body.get("error"), Mapping):
        err = body["error"]
        return f"HTTP {status} code {err.get('code')} ({redact(str(err.get('message', '')))[:80]})"
    return f"HTTP {status}"


def _same_number(a: str | None, b: str | None) -> bool:
    digits = lambda s: re.sub(r"\D", "", s or "")  # noqa: E731
    return bool(digits(a)) and digits(a)[-10:] == digits(b)[-10:]


def local_checks(settings: Any) -> list[Check]:
    """Settings sanity (never printing values) and the sandbox expiry rule; no network."""
    checks = []
    base = settings.linq_api_base or ""
    checks.append(Check("settings.api_base", base.rstrip("/").endswith(API_BASE_SUFFIX),
                        f"LINQ_API_BASE ends with {API_BASE_SUFFIX}" if base.rstrip("/").endswith(API_BASE_SUFFIX)
                        else "LINQ_API_BASE should end with /api/partner/v3"))
    checks.append(Check("settings.api_key", settings.linq_api_key is not None, "LINQ_API_KEY is set"
                        if settings.linq_api_key is not None else "LINQ_API_KEY is missing"))
    number = settings.linq_phone_number or ""
    e164 = bool(re.fullmatch(r"\+[1-9]\d{7,14}", number))
    checks.append(Check("settings.phone_number", e164, "LINQ_PHONE_NUMBER is E.164" if e164
                        else "LINQ_PHONE_NUMBER is missing or not E.164 (+ and digits)"))
    ok, detail = sandbox_expiry_ok(settings.linq_sandbox_expires_at)
    checks.append(Check("settings.sandbox_expiry", ok, detail))
    return checks


def fixture_checks() -> list[Check]:
    """Every recorded fixture validates and is phone-free (the same checks the offline tests run)."""
    checks = []
    for path in sorted(FIXTURES.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        validator = FIXTURE_VALIDATORS.get(path.name)
        problems = validator(payload) if validator else []
        if not phone_free({k: v for k, v in payload.items() if k != "_fixture"}):
            problems.append("phone-shaped text")
        checks.append(Check(f"fixture.{path.stem}", not problems, "; ".join(problems) or "ok"))
    return checks


def live_checks(settings: Any) -> list[Check]:
    """Read-only authenticated GETs that confirm auth, the line, subscriptions, chats and the contact card."""
    if settings.linq_api_key is None:
        return [Check("live", False, "LINQ_API_KEY is missing; nothing to check")]
    base = settings.linq_api_base
    checks: list[Check] = []

    anon = ReadOnlyLinq(base, None)
    try:
        status, body, _ = anon.get("/webhook-events")
    finally:
        anon.close()
    code = body.get("error", {}).get("code") if isinstance(body, Mapping) else None
    checks.append(Check("auth.required", status == 401 and code == 2004, _error_summary(status, body)
                        + " without a bearer token"))

    api = ReadOnlyLinq(base, settings.linq_api_key.get_secret_value())
    try:
        checks.extend(_authenticated_checks(api, settings))
    finally:
        api.close()
    return checks


def _authenticated_checks(api: ReadOnlyLinq, settings: Any) -> list[Check]:
    checks: list[Check] = []

    status, body, headers = api.get("/webhook-events")
    events = set(body.get("events", [])) if status == 200 and isinstance(body, Mapping) else set()
    missing = [e for e in SUBSCRIBE_EVENTS if e not in events]
    checks.append(Check("auth.bearer", status == 200, f"HTTP {status} with the bearer token; X-Trace-ID header "
                        f"{'present' if 'x-trace-id' in headers else 'absent'}"))
    checks.append(Check("webhook_events", status == 200 and not missing,
                        f"{len(events)} event types; {'all of ' + ', '.join(SUBSCRIBE_EVENTS) if not missing else 'missing ' + ', '.join(missing)}"))

    status, body, _ = api.get("/phone_numbers")
    lines: list[Mapping[str, Any]] = []
    if status == 200 and isinstance(body, Mapping):
        lines = body.get("phone_numbers", [])
        described = [{"line_type": ln.get("line_type"), "line_status": ln.get("line_status"),
                      "reputation.state": (ln.get("reputation") or {}).get("state")} for ln in lines]
        checks.append(Check("phone_numbers", bool(lines), f"{len(lines)} line(s): {json.dumps(described)}"))
    else:
        checks.append(Check("phone_numbers", False, _error_summary(status, body)))

    status, body, _ = api.get("/webhook-subscriptions")
    if status == 200 and isinstance(body, Mapping):
        problems = validate_subscription_list(body)
        subs = body.get("subscriptions", [])
        described = [{**target_url_summary(s.get("target_url", "")), "active": s.get("is_active"),
                      "events": sorted(s.get("subscribed_events", []))} for s in subs]
        checks.append(Check("webhook_subscriptions", not problems,
                            f"{len(subs)} subscription(s), none carry signing_secret"
                            + (f": {json.dumps(described)}" if described else "") + ("; " + "; ".join(problems)
                                                                                         if problems else "")))
    else:
        checks.append(Check("webhook_subscriptions", False, _error_summary(status, body)))

    status, body, _ = api.get("/chats", limit=50)
    chats = body.get("chats", []) if status == 200 and isinstance(body, Mapping) else []
    if status == 200:
        keys = sorted({k for c in chats for k in c})
        missing_keys = [k for k in ("id", "is_group", "health_status", "handles") if chats and k not in keys]
        health = Counter(_get(c, "health_status.status") for c in chats)
        groups = Counter(bool(c.get("is_group")) for c in chats)
        services = Counter(c.get("service") for c in chats)
        checks.append(Check("chats", not missing_keys,
                            f"{len(chats)} chat(s) on page 1 (more: {body.get('next_cursor') is not None}); "
                            f"group {groups[True]}, direct {groups[False]}; health {dict(health)}; "
                            f"service {dict(services)}; keys {keys}"))
    else:
        checks.append(Check("chats", False, _error_summary(status, body)))

    # LINQ_PHONE_NUMBER drives the public "Play by text" panel, the sms: link and the QR (LINQ-9), so it must be the
    # Linq line itself. Say what it matches instead, without printing either number.
    env_number = settings.linq_phone_number
    is_line = any(_same_number(ln.get("phone_number"), env_number) for ln in lines)
    is_participant = any(_same_number(h.get("handle"), env_number)
                         for c in chats for h in c.get("handles") or [] if not h.get("is_me"))
    checks.append(Check("phone_number_is_the_line", is_line,
                        "LINQ_PHONE_NUMBER is the Linq line" if is_line else
                        "LINQ_PHONE_NUMBER is NOT the Linq line from GET /phone_numbers"
                        + ("; it equals a chat participant (someone who texted the line), so the web panel and QR "
                           "would show that person's phone" if is_participant else "")))

    if chats:
        status, body, _ = api.get(f"/chats/{chats[0]['id']}/messages", limit=20)
        if status == 200 and isinstance(body, Mapping):
            msgs = body.get("messages", [])
            keys = sorted({k for m in msgs for k in m})
            parts = Counter(p.get("type") for m in msgs for p in m.get("parts") or [])
            with_key = sum(1 for m in msgs if m.get("idempotency_key"))
            checks.append(Check("chat_messages", True, f"{len(msgs)} message(s) in the newest chat; part types "
                                f"{dict(parts)}; {with_key} with an idempotency_key; keys {keys}"))
        else:
            checks.append(Check("chat_messages", False, _error_summary(status, body)))

    status, body, _ = api.get("/contact_card")
    if status == 200 and isinstance(body, Mapping):
        cards = body.get("contact_cards", [])
        ours = [c for c in cards if any(_same_number(c.get("phone_number"), ln.get("phone_number")) for ln in lines)]
        detail = (f"{len(cards)} card(s); for our line: "
                  + (f"is_active {ours[0].get('is_active')}, first_name set {bool(ours[0].get('first_name'))}, "
                     f"image set {bool(ours[0].get('image_url'))}" if ours else "none (T17 sets one up first)"))
        checks.append(Check("contact_card", True, detail))
    else:
        checks.append(Check("contact_card", False, _error_summary(status, body)))
    return checks


FIXTURE_VALIDATORS: dict[str, Callable[[Mapping[str, Any]], list[str]]] = {
    "webhook_message_received.json": validate_message_received,
    "webhook_message_received_sms.json": validate_message_received,
    "webhook_message_received_group.json": validate_message_received,
    "webhook_message_received_v2025.json": validate_envelope,
    "webhook_message_failed.json": validate_message_failed,
    "send_message_request.json": validate_send_body,
    "send_message_confetti_request.json": validate_send_body,
    "send_message_link_request.json": validate_send_body,
    "send_message_stop_confirmation_request.json": validate_send_body,
    "reaction_request.json": validate_reaction_body,
    "error_401.json": lambda p: validate_error(p, 401),
    "error_403_opted_out.json": lambda p: validate_error(p, 403),
    "error_403_sandbox_recipient.json": lambda p: validate_error(p, 403),
    "error_409_chat_unavailable.json": lambda p: validate_error(p, 409),
    "error_429.json": lambda p: validate_error(p, 429),
    "webhook_subscriptions_list.json": validate_subscription_list,
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--offline", action="store_true", help="local checks only; no network")
    args = parser.parse_args(argv)

    from app.config import Settings

    settings = Settings()
    checks = local_checks(settings) + fixture_checks()
    if not args.offline:
        checks += live_checks(settings)
    for c in checks:
        print(f"{'PASS' if c.ok else 'FAIL'}  {c.name:<34} {redact(c.detail)}")
    failed = [c for c in checks if not c.ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

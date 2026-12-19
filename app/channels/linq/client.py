"""Linq Partner API V3 client (async; `docs/api-notes/linq.md`, D-030).

Every send is `POST /v3/chats/{chatId}/messages` with the idempotency key inside the message body (I16). Retries
reuse that body, key included, so Linq sends a message at most once:

- timeouts, connection errors and 5xx → retry with backoff (1 s, 2 s);
- 429 → wait `Retry-After` (header, else `error.retry_after`), at most 60 s, then retry;
- 409 / 2009 (chat still being created) → one retry after 3 s;
- anything else (401, 403, other 4xx) → no retry; the caller reads `opted_out` / `chat_blocked`.

Typing and tapbacks have no idempotency key, so they are retried at most once and only on 5xx/timeouts. A per-chat
limit keeps us under Linq's 30 messages per 60 s per pair (LINQ-5): the 30th send in a minute is refused locally.

The bearer token never appears in a log line, an error string or a result.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from app.config import Settings

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
USER_AGENT = "called-it/1.0"
SEND_LIMIT_PER_MINUTE = 29  # Linq allows 30 per 60 s per sender–recipient pair; stay strictly under it
SEND_WINDOW_S = 60.0
MAX_RETRY_AFTER_S = 60.0
CHAT_CREATING_WAIT_S = 3.0
BACKOFF_S = (1.0, 2.0, 4.0)
TAPBACK_LIKE = "like"
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class LinqResult:
    """What one API call came back with (after retries). `data` is the parsed JSON body when there is one."""

    ok: bool
    status: int | None = None  # HTTP status; None when the request never got an answer (or was refused locally)
    code: int | None = None  # Linq error code (`error.code`)
    data: Any = None
    retry_after: float | None = None
    error: str | None = None
    latency_ms: int | None = None
    attempts: int = 1

    @property
    def message_id(self) -> str | None:
        """Linq's id of a sent message (`message.id` in the 202 response)."""
        message = self.data.get("message") if isinstance(self.data, dict) else None
        value = message.get("id") if isinstance(message, dict) else None
        return str(value) if value else None

    @property
    def opted_out(self) -> bool:
        """403 / 2024: the person sent an opt-out keyword; every send is blocked (mark them stopped, never retry)."""
        return self.status == 403 and self.code == 2024

    @property
    def chat_blocked(self) -> bool:
        """Any other 403 (access denied, handle blocked, line restricted) or 409 / 2013 (chat unavailable): stop
        sending to this chat (SPEC §6.2: 403 → unhealthy)."""
        return (self.status == 403 and self.code != 2024) or (self.status == 409 and self.code == 2013)


def _retry_after(response: httpx.Response, error: dict[str, Any]) -> float | None:
    for value in (response.headers.get("retry-after"), error.get("retry_after")):
        try:
            if value is not None and float(value) >= 0:
                return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _result(response: httpx.Response, attempts: int) -> LinqResult:
    try:
        data = response.json() if response.content else None
    except ValueError:
        data = None
    if 200 <= response.status_code < 300:
        return LinqResult(ok=True, status=response.status_code, data=data, attempts=attempts)
    error = data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), dict) else {}
    code = error.get("code") if isinstance(error.get("code"), int) else None
    message = _PHONE.sub("<number>", str(error.get("message") or response.reason_phrase or "error"))[:160]
    trace = (data.get("trace_id") if isinstance(data, dict) else None) or response.headers.get("x-trace-id")
    text = f"HTTP {response.status_code}" + (f" code {code}" if code is not None else "") + f": {message}"
    if trace:
        text += f" (trace {str(trace)[:40]})"
    return LinqResult(ok=False, status=response.status_code, code=code, data=data,
                      retry_after=_retry_after(response, error), error=text, attempts=attempts)


class LinqClient:
    """Async client for the calls the bot makes. Create one per process (it holds the per-chat send counters)."""

    def __init__(self, api_key: str, base_url: str = "https://api.linqapp.com/api/partner/v3", *,
                 transport: httpx.AsyncBaseTransport | None = None, sleep: Sleep = asyncio.sleep,
                 monotonic: Callable[[], float] = time.monotonic, timeout: httpx.Timeout = DEFAULT_TIMEOUT,
                 max_retries: int = 2) -> None:
        if not api_key:
            raise ValueError("LINQ_API_KEY is required")
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self._transport = transport
        self._sleep = sleep
        self._monotonic = monotonic
        self._timeout = timeout
        self.max_retries = max_retries
        self._http: httpx.AsyncClient | None = None
        self._sends: dict[str, deque[float]] = {}

    @classmethod
    def from_settings(cls, settings: Settings, **kwargs: Any) -> LinqClient | None:
        """A client for `LINQ_API_KEY` / `LINQ_API_BASE`, or `None` when no key is set."""
        if settings.linq_api_key is None or not settings.linq_api_key.get_secret_value().strip():
            return None
        return cls(settings.linq_api_key.get_secret_value().strip(), settings.linq_api_base, **kwargs)

    def __repr__(self) -> str:  # never show the key
        return f"LinqClient(base_url={self.base_url!r})"

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.base_url, timeout=self._timeout, transport=self._transport,
                headers={"Authorization": f"Bearer {self._key}", "User-Agent": USER_AGENT,
                         "Accept": "application/json"})
        return self._http

    async def aclose(self) -> None:
        """Close the HTTP connection pool (app shutdown)."""
        if self._http is not None:
            client, self._http = self._http, None
            await client.aclose()

    async def _request(self, method: str, path: str, *, json: Any = None, retries: int = 0,
                       honor_retry_after: bool = False) -> LinqResult:
        started = time.perf_counter()
        attempts = 0
        while True:
            attempts += 1
            try:
                response = await self._client().request(method, path, json=json)
                result = _result(response, attempts)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                response = None
                result = LinqResult(ok=False, error=f"{type(exc).__name__} talking to Linq", attempts=attempts)
            if result.ok or attempts > retries:
                break
            wait = self._wait_before_retry(result, response, attempts, honor_retry_after)
            if wait is None:
                break
            log.info("linq %s %s: %s; retrying in %.0f s", method, path.split("/")[1], result.error, wait)
            await self._sleep(wait)
        latency = int((time.perf_counter() - started) * 1000)
        return LinqResult(result.ok, result.status, result.code, result.data, result.retry_after, result.error,
                          latency, attempts)

    @staticmethod
    def _wait_before_retry(result: LinqResult, response: httpx.Response | None, attempts: int,
                           honor_retry_after: bool) -> float | None:
        backoff = BACKOFF_S[min(attempts - 1, len(BACKOFF_S) - 1)]
        if response is None or (result.status is not None and result.status >= 500):
            return backoff
        if result.status == 429 and honor_retry_after:
            wait = result.retry_after if result.retry_after is not None else backoff
            return wait if wait <= MAX_RETRY_AFTER_S else None
        if result.status == 409 and result.code == 2009:
            return CHAT_CREATING_WAIT_S
        return None

    def _take_send_slot(self, chat_id: str) -> bool:
        now = self._monotonic()
        window = self._sends.setdefault(chat_id, deque())
        while window and now - window[0] >= SEND_WINDOW_S:
            window.popleft()
        if len(window) >= SEND_LIMIT_PER_MINUTE:
            return False
        window.append(now)
        return True

    # ------------------------------------------------------------------------------------------------ calls
    async def send_message(self, chat_id: str, body: dict[str, Any]) -> LinqResult:
        """Send one message (`body` from `messages.send_body`: parts + `message.idempotency_key`) to a chat. Retries
        reuse the same body, so the key travels with every attempt (I16)."""
        message = body.get("message") if isinstance(body, dict) else None
        if not isinstance(message, dict) or not message.get("idempotency_key"):
            raise ValueError("every send needs message.idempotency_key in the body")
        if not self._take_send_slot(chat_id):
            return LinqResult(ok=False, error=f"held back: {SEND_LIMIT_PER_MINUTE} messages to this chat in the last "
                                              "60 s (LINQ-5 limit)")
        return await self._request("POST", f"/chats/{quote(chat_id, safe='')}/messages", json=body,
                                   retries=self.max_retries, honor_retry_after=True)

    async def start_typing(self, chat_id: str) -> LinqResult:
        """Show the typing indicator in a chat (204; iMessage shows it, RCS/SMS accept and ignore it)."""
        return await self._request("POST", f"/chats/{quote(chat_id, safe='')}/typing", retries=1)

    async def react(self, message_id: str, kind: str = TAPBACK_LIKE) -> LinqResult:
        """Add a tapback (`like` by default) to a message, e.g. the player's answer."""
        return await self._request("POST", f"/messages/{quote(message_id, safe='')}/reactions",
                                   json={"operation": "add", "type": kind}, retries=1)

    async def get_chat(self, chat_id: str) -> LinqResult:
        """`GET /v3/chats/{chatId}` (used when a webhook's `chat.is_group` is null)."""
        return await self._request("GET", f"/chats/{quote(chat_id, safe='')}", retries=1)

    async def list_phone_numbers(self) -> LinqResult:
        """`GET /v3/phone_numbers`: the lines this token can send from (`{"phone_numbers": [{phone_number, …}]}`)."""
        return await self._request("GET", "/phone_numbers", retries=1)

    async def list_webhook_subscriptions(self) -> LinqResult:
        """`GET /v3/webhook-subscriptions` (never carries signing secrets)."""
        return await self._request("GET", "/webhook-subscriptions", retries=1)

    async def create_webhook_subscription(self, target_url: str, events: list[str]) -> LinqResult:
        """`POST /v3/webhook-subscriptions` → 201 with the creation-only `signing_secret`. Not retried: a lost
        response would leave a subscription whose secret we never saw (the caller reports it instead)."""
        return await self._request("POST", "/webhook-subscriptions",
                                   json={"target_url": target_url, "subscribed_events": events})

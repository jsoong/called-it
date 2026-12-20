"""Nebius Token Factory over HTTP (SPEC §5.9, §7): the OpenAI-compatible `POST /chat/completions` and `GET /models`.

`chat_completion` sends one request body and returns a `ChatResult` whatever happened: the raw body text, the
answer text (`choices[0].message.content`), token counts, latency and an error. It retries like the weather adapters
(2 retries with backoff on 5xx — incl. 529 "overloaded" — timeouts and dropped connections) and never on 4xx: a 402
(credits used up), 401 or 429 comes back at once and the next `refresh_models` run tries again. The bearer key goes
in the header only; it never appears in a result, an error or a log line.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from app.data.http import BACKOFF_SECONDS, RETRIES, RETRYABLE_ERRORS
from app.db import utcnow

# Reasoning models think before they answer; give them longer than the weather adapters' 20 s read timeout.
TIMEOUT = httpx.Timeout(45.0, connect=5.0)
MAX_ERROR_CHARS = 300

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]
Timer = Callable[[], float]


@dataclass(frozen=True)
class ChatResult:
    """One `/chat/completions` exchange as received (after any transport retries).

    `status` is `None` when no response arrived. `content` is the model's answer text (`None` if absent).
    `latency_ms` covers the last attempt only (request sent → body read), i.e. the model's actual response time."""

    status: int | None
    raw: str | None
    content: str | None
    tokens_in: int | None
    tokens_out: int | None
    latency_ms: int | None
    finished_at: datetime
    attempts: int = 1
    error: str | None = None

    @property
    def ok(self) -> bool:
        """True for a 2xx response whose body had a `choices[0].message` (the answer may still be malformed)."""
        return self.error is None and self.status is not None and 200 <= self.status < 300


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def _url(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + "/" + path.lstrip("/")


def _error_text(response_text: str, status: int) -> str:
    """A short, key-free description of an error body: `HTTP 402 credit_balance_exhausted: Payment Required…`."""
    detail = ""
    try:
        payload = json.loads(response_text)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = err.get("code") or err.get("type") or ""
            detail = f"{code}: {err.get('message') or ''}".strip(": ")
        elif payload.get("detail"):
            detail = str(payload["detail"])
    if not detail:
        detail = response_text.strip().replace("\n", " ")
    return f"HTTP {status} {detail}"[:MAX_ERROR_CHARS].rstrip()


def _int(value: Any) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def read_completion(text: str) -> tuple[str | None, int | None, int | None, str | None]:
    """`(content, prompt_tokens, completion_tokens, error)` from a 2xx `/chat/completions` body. A reasoning model's
    thinking (`message.reasoning` on Token Factory) is never read as the answer."""
    try:
        payload = json.loads(text)
    except ValueError:
        return None, None, None, "response body is not JSON"
    if not isinstance(payload, dict):
        return None, None, None, "response body is not a JSON object"
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    tokens_in, tokens_out = _int(usage.get("prompt_tokens")), _int(usage.get("completion_tokens"))
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, tokens_in, tokens_out, "response has no choices"
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None, tokens_in, tokens_out, "response has no message"
    content = message.get("content")
    return (content if isinstance(content, str) else None), tokens_in, tokens_out, None


async def chat_completion(client: httpx.AsyncClient, base_url: str, api_key: str, body: dict[str, Any], *,
                          clock: Clock = utcnow, sleep: Sleep = asyncio.sleep, timer: Timer = time.perf_counter,
                          retries: int = RETRIES, timeout: httpx.Timeout = TIMEOUT) -> ChatResult:
    """POST `body` to `/chat/completions`. Never raises for HTTP or network trouble: the result carries the error."""
    url = _url(base_url, "chat/completions")
    attempt = 0
    while True:
        attempt += 1
        started = timer()
        try:
            response = await client.post(url, json=body, headers=_headers(api_key), timeout=timeout)
        except RETRYABLE_ERRORS as exc:
            if attempt > retries:
                return ChatResult(None, None, None, None, None, None, clock(), attempt,
                                  f"{type(exc).__name__} after {attempt} attempts")
        except httpx.HTTPError as exc:
            return ChatResult(None, None, None, None, None, None, clock(), attempt, type(exc).__name__)
        else:
            latency_ms = max(0, round((timer() - started) * 1000))
            status = response.status_code
            if status < 500 or attempt > retries:
                text = response.text
                if not 200 <= status < 300:
                    return ChatResult(status, text, None, None, None, latency_ms, clock(), attempt,
                                      _error_text(text, status))
                content, tokens_in, tokens_out, error = read_completion(text)
                return ChatResult(status, text, content, tokens_in, tokens_out, latency_ms, clock(), attempt, error)
        await sleep(BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)])


async def list_models(client: httpx.AsyncClient, base_url: str, api_key: str, *, verbose: bool = False
                      ) -> list[dict[str, Any]]:
    """`GET /models` (read-only): the model entries Token Factory serves; `verbose` adds prices and features.
    Raises `httpx.HTTPStatusError` on a non-2xx answer."""
    params = {"verbose": "true"} if verbose else None
    response = await client.get(_url(base_url, "models"), params=params, headers=_headers(api_key), timeout=TIMEOUT)
    response.raise_for_status()
    data = response.json().get("data")
    return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []

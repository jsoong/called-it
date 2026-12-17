"""Shared HTTP plumbing for the weather adapters (SPEC §2 "HTTP", §7 rules).

One `httpx.AsyncClient` per process (`make_client`; the job context creates it lazily), explicit timeouts (connect
5 s, read 20 s) and `fetch()`: a GET with up to 2 retries with backoff on 5xx, timeouts and dropped connections,
never on 4xx. The result keeps the raw text, status, final URL and times, so callers persist it
(`app/data/raw_store.py:fetch_and_store`) before parsing. The wait between retries goes through an injectable
`sleep`, so tests never wait for real.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from app.db import utcnow

TIMEOUT = httpx.Timeout(20.0, connect=5.0)
RETRIES = 2
BACKOFF_SECONDS = (1.0, 3.0)  # wait before retry 1 and retry 2
DEFAULT_USER_AGENT = "called-it/1.0"
RETRYABLE_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]


def make_client(user_agent: str = DEFAULT_USER_AGENT, *,
                transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """The shared async client: SPEC timeouts, redirects followed, a plain `User-Agent` (NWS calls add their own)."""
    return httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": user_agent},
                             transport=transport)


@dataclass(frozen=True)
class FetchResult:
    """One HTTP response as received: final URL (with query), status, body text, headers and times (UTC)."""

    url: str
    status: int
    text: str
    started_at: datetime
    fetched_at: datetime
    headers: Mapping[str, str] = field(default_factory=dict)
    attempts: int = 1

    @property
    def ok(self) -> bool:
        """True for a 2xx status."""
        return 200 <= self.status < 300

    def json(self) -> Any:
        """The body parsed as JSON (`ValueError` when it isn't JSON)."""
        return json.loads(self.text)

    def header(self, name: str) -> str | None:
        """A response header, case-insensitively (`None` when absent)."""
        wanted = name.lower()
        return next((value for key, value in self.headers.items() if key.lower() == wanted), None)

    def raise_for_status(self) -> FetchResult:
        """Return `self` for a 2xx status, else raise `FetchError` carrying this result."""
        if not self.ok:
            raise FetchError(self.url, f"HTTP {self.status}", status=self.status, result=self,
                             attempts=self.attempts)
        return self


class FetchError(Exception):
    """A GET that gave no usable response: a network failure or timeout after the retries, or a non-2xx status."""

    def __init__(self, url: str, message: str, *, status: int | None = None, result: FetchResult | None = None,
                 attempts: int = 1) -> None:
        super().__init__(f"{message} for {url}")
        self.url = url
        self.status = status
        self.result = result
        self.attempts = attempts


async def fetch(client: httpx.AsyncClient, url: str, *, params: Mapping[str, Any] | None = None,
                headers: Mapping[str, str] | None = None, clock: Clock = utcnow, sleep: Sleep = asyncio.sleep,
                retries: int = RETRIES) -> FetchResult:
    """GET `url` and return the response whatever its status (5xx only after the retries are used up).

    Retries (with `BACKOFF_SECONDS`) on 5xx, timeouts and dropped connections; raises `FetchError` when no response
    arrived at all. 4xx answers come back at once as a `FetchResult` (call `.raise_for_status()`).
    """
    started_at = clock()
    attempt = 0
    while True:
        attempt += 1
        try:
            response = await client.get(url, params=params, headers=headers)
        except RETRYABLE_ERRORS as exc:
            if attempt > retries:
                raise FetchError(url, f"{type(exc).__name__} after {attempt} attempts", attempts=attempt) from exc
        except httpx.HTTPError as exc:  # bad URL, unsupported protocol…: retrying won't help
            raise FetchError(url, type(exc).__name__, attempts=attempt) from exc
        else:
            if response.status_code < 500 or attempt > retries:
                return FetchResult(url=str(response.url), status=response.status_code, text=response.text,
                                   started_at=started_at, fetched_at=clock(), headers=dict(response.headers),
                                   attempts=attempt)
        await sleep(BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)])

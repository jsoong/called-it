"""Raw payload store (DATA-5, SPEC §7): every external response is saved as received in `raw_payloads`.

Adapters call `fetch_and_store` (GET through `app/data/http.py`, then `store_raw_payload` in a worker thread) and
keep the returned id on the snapshot or settlement that used it (NFR-7: every number traces to stored data).
`latest_raw_payload` serves the per-15-minute caches (`max_age`). URLs and params must not carry credentials (keys
travel in headers): a credential-looking parameter raises.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.data.http import Clock, FetchResult, Sleep, fetch
from app.db import session_scope, utcnow
from app.models import RawPayload
from app.timeutil import as_utc

_CREDENTIAL_PARAM = re.compile(r"(api[_-]?key|apikey|token|secret|password|signature|auth)", re.IGNORECASE)


def params_hash(params: Mapping[str, Any] | None) -> str:
    """Stable sha256 of request params (sorted keys, compact JSON): the cache key for one logical request."""
    canonical = json.dumps(dict(params or {}), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _reject_credentials(url: str, params: Mapping[str, Any] | None) -> None:
    names = [name for name, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)]
    names += list((params or {}).keys())
    leaked = [n for n in names if _CREDENTIAL_PARAM.search(n)]
    if leaked:
        raise ValueError(f"refusing to store a payload whose request carries credentials: {sorted(set(leaked))}")


def store_raw_payload(
    session: Session,
    *,
    source: str,
    url: str,
    body: str | bytes | Mapping[str, Any] | list[Any],
    fetched_at: datetime,
    http_status: int | None = None,
    params: Mapping[str, Any] | None = None,
) -> RawPayload:
    """Add one `raw_payloads` row (flushed, so `.id` is set; the caller commits) and return it.

    `body` may be text, bytes (decoded as UTF-8, invalid bytes replaced) or parsed JSON (re-serialized compactly).
    `bytes` records the UTF-8 size of the stored text.
    """
    _reject_credentials(url, params)
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    elif isinstance(body, str):
        text = body
    else:
        text = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    row = RawPayload(
        source=source,
        url=url,
        params_hash=params_hash(params),
        fetched_at=as_utc(fetched_at),
        http_status=http_status,
        body=text,
        bytes=len(text.encode("utf-8")),
    )
    session.add(row)
    session.flush()
    return row


def latest_raw_payload(
    session: Session,
    source: str,
    params: Mapping[str, Any] | None = None,
    *,
    fetched_since: datetime | None = None,
    ok_only: bool = True,
) -> RawPayload | None:
    """Newest stored payload for (`source`, `params`), optionally no older than `fetched_since`; `None` if none.

    `ok_only` skips non-2xx responses so a cached error never stands in for data.
    """
    query = select(RawPayload).where(RawPayload.source == source, RawPayload.params_hash == params_hash(params))
    if fetched_since is not None:
        query = query.where(RawPayload.fetched_at >= as_utc(fetched_since))
    if ok_only:
        query = query.where(RawPayload.http_status >= 200, RawPayload.http_status < 300)
    return session.scalars(query.order_by(RawPayload.fetched_at.desc(), RawPayload.id.desc()).limit(1)).first()


def payload_json(row: RawPayload) -> Any:
    """The stored body parsed as JSON (raises `ValueError` when it isn't JSON)."""
    return json.loads(row.body)


# ------------------------------------------------------------------------------------------------ fetch + store
@dataclass(frozen=True)
class StoredFetch:
    """A response and the `raw_payloads` row that holds it. `from_cache` = served from a stored row, no request."""

    result: FetchResult
    raw_payload_id: int
    from_cache: bool = False

    def json(self) -> Any:
        """The body parsed as JSON."""
        return self.result.json()


def _store_result(factory: sessionmaker[Session], source: str, result: FetchResult,
                  params: Mapping[str, Any] | None) -> int:
    with session_scope(factory) as session:
        row = store_raw_payload(session, source=source, url=result.url, body=result.text,
                                fetched_at=result.fetched_at, http_status=result.status, params=params)
        return row.id


def _cached_result(factory: sessionmaker[Session], source: str, params: Mapping[str, Any] | None,
                   since: datetime) -> StoredFetch | None:
    with session_scope(factory) as session:
        row = latest_raw_payload(session, source, params, fetched_since=since)
        if row is None:
            return None
        result = FetchResult(url=row.url, status=row.http_status or 200, text=row.body, started_at=row.fetched_at,
                             fetched_at=row.fetched_at)
        return StoredFetch(result=result, raw_payload_id=row.id, from_cache=True)


async def fetch_and_store(client: httpx.AsyncClient, factory: sessionmaker[Session], *, source: str, url: str,
                          params: Mapping[str, Any] | None = None, headers: Mapping[str, str] | None = None,
                          clock: Clock = utcnow, sleep: Sleep = asyncio.sleep,
                          max_age: timedelta | None = None) -> StoredFetch:
    """GET `url` and store the response in `raw_payloads` (any status), returning both.

    With `max_age`, a stored 2xx response for the same (`source`, `params`) fetched within `max_age` is returned
    instead (no request). Raises `FetchError` when no response arrived; a non-2xx response is stored, then returned
    (callers check `result.ok` or call `result.raise_for_status()`). Database work runs in a worker thread.
    """
    if max_age is not None:
        cached = await asyncio.to_thread(_cached_result, factory, source, params, clock() - max_age)
        if cached is not None:
            return cached
    result = await fetch(client, url, params=params, headers=headers, clock=clock, sleep=sleep)
    raw_id = await asyncio.to_thread(_store_result, factory, source, result, params)
    return StoredFetch(result=result, raw_payload_id=raw_id)

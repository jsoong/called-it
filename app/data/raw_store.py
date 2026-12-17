"""Raw payload store (DATA-5, SPEC §7): every external response is saved as received in `raw_payloads`.

Adapters (T06+) call `store_raw_payload` right after a fetch and keep the returned id on the snapshot or settlement
that used it (NFR-7: every number traces to stored data). `latest_raw_payload` serves per-run/per-15-minute caches.
URLs and params must not carry credentials (keys travel in headers): a credential-looking parameter raises.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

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

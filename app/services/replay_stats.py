"""Blind Replay usage counter (stateless demo runs), kept in one `app_kv` record.

The Blind Replay creates no player and sets no cookie, so nobody who only plays it shows up in the player counts.
This counter says how much it is used: `{"answers", "completions", "last_played_at"}` under `app_kv["replay_stats"]`.
It counts runs, not people (one visitor replaying twice is two completions), and is always shown apart from the live
outside-player totals. Counting is best effort: a failed write is logged and never breaks the replay.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.models import AppKV
from app.timeutil import as_utc, iso_utc

log = logging.getLogger(__name__)

KEY = "replay_stats"


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _clean(value: Any) -> dict[str, Any]:
    current = value if isinstance(value, dict) else {}
    last = current.get("last_played_at")
    return {"answers": _count(current.get("answers")), "completions": _count(current.get("completions")),
            "last_played_at": last if isinstance(last, str) else None}


def read_stats(session: Session) -> dict[str, Any]:
    """The counter as `{"answers": int, "completions": int, "last_played_at": ISO UTC | None}` (zeros when unused)."""
    row = session.get(AppKV, KEY)
    return _clean(row.value if row is not None else None)


def record_answer(session: Session, now: datetime, completed: bool = False) -> dict[str, Any]:
    """Count one valid Blind Replay answer at `now` (and one completion when it was the last item); returns the
    updated counter. The caller commits."""
    row = session.get(AppKV, KEY, with_for_update=True)  # row lock on Postgres; SQLite serializes writers anyway
    value = _clean(row.value if row is not None else None)
    value["answers"] += 1
    if completed:
        value["completions"] += 1
    value["last_played_at"] = iso_utc(now)
    if row is None:
        session.add(AppKV(key=KEY, value=value, updated_at=as_utc(now)))
    else:
        row.value = value
        row.updated_at = as_utc(now)
    return value


def record_answer_safely(factory: sessionmaker[Session] | None, now: datetime, completed: bool = False) -> bool:
    """`record_answer` in its own short transaction, failing open: any error (no database, missing table, a lost
    race on the first insert) is logged and swallowed. Returns whether the count was stored."""
    if factory is None:
        return False
    try:
        session = factory()
        try:
            record_answer(session, now, completed)
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()
    except Exception as exc:
        log.warning("Blind Replay counter not updated: %s", type(exc).__name__)
        return False
    return True

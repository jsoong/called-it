"""Freshness bookkeeping for weather sources (SPEC §5.2 "Freshness and fallback", OPS-4) and the daily Open-Meteo
call counter, both kept in `app_kv` so they survive restarts and deploys.

`FetchState` = the last *successful* fetch (2xx and parsed) of one source for one station: when, which raw payload,
which model, the run/cycle it carried (when known) and, for an ensemble family, how many member columns it had.
`app/data/inputs.py` decides what to fetch and what is usable from these records; `/status` (T16) can list them.
Keys: `weather_state:<source>:<station>` (sources: `nbm`, `ens_ECMWF`, `ens_GEFS`, `iem_cli`, `iem_nbs`,
`nws_obs`, `awc_metar`, `acis`) and `openmeteo_calls:<YYYY-MM-DD>` (UTC day).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.db import session_scope
from app.models import AppKV
from app.timeutil import as_utc

STATE_PREFIX = "weather_state:"
CALLS_PREFIX = "openmeteo_calls:"


@dataclass(frozen=True)
class FetchState:
    """The last successful fetch of `source` for `station` (`station` may name several, e.g. `KNYC,KMDW`)."""

    source: str
    station: str
    fetched_at: datetime
    raw_payload_id: int
    model: str | None = None
    run_utc: datetime | None = None  # NBM run label (D-011) or ensemble cycle; None = unknown
    members: int | None = None  # ensemble member columns present in the payload

    @property
    def key(self) -> str:
        """The `app_kv` key of this record."""
        return state_key(self.source, self.station)

    def to_json(self) -> dict[str, Any]:
        """JSON-safe dict for `app_kv.value` (times as ISO strings with offset)."""
        return {
            "source": self.source,
            "station": self.station,
            "fetched_at": as_utc(self.fetched_at).isoformat(),
            "raw_payload_id": self.raw_payload_id,
            "model": self.model,
            "run_utc": as_utc(self.run_utc).isoformat() if self.run_utc is not None else None,
            "members": self.members,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> FetchState:
        """Inverse of `to_json` (raises `KeyError`/`ValueError` on a malformed record)."""
        run = data.get("run_utc")
        return cls(
            source=str(data["source"]),
            station=str(data["station"]),
            fetched_at=as_utc(datetime.fromisoformat(data["fetched_at"])),
            raw_payload_id=int(data["raw_payload_id"]),
            model=data.get("model"),
            run_utc=as_utc(datetime.fromisoformat(run)) if run else None,
            members=int(data["members"]) if data.get("members") is not None else None,
        )


def state_key(source: str, station: str) -> str:
    """`app_kv` key for the last successful fetch of `source` at `station`."""
    return f"{STATE_PREFIX}{source}:{station}"


def _put(session: Session, key: str, value: Any, now: datetime) -> None:
    row = session.get(AppKV, key)
    if row is None:
        session.add(AppKV(key=key, value=value, updated_at=as_utc(now)))
    else:
        row.value = value  # a new object, so the JSON change is detected
        row.updated_at = as_utc(now)
    session.flush()


def save_state(session: Session, state: FetchState, now: datetime) -> None:
    """Insert or replace the record for (`state.source`, `state.station`)."""
    _put(session, state.key, state.to_json(), now)


def load_state(session: Session, source: str, station: str) -> FetchState | None:
    """The last successful fetch of `source` at `station`, or `None` (never fetched, or an unreadable record)."""
    row = session.get(AppKV, state_key(source, station))
    if row is None or not isinstance(row.value, dict):
        return None
    try:
        return FetchState.from_json(row.value)
    except (KeyError, TypeError, ValueError):
        return None


def all_states(session: Session) -> list[FetchState]:
    """Every stored fetch record, sorted by key (for status pages and debugging)."""
    rows = session.scalars(select(AppKV).where(AppKV.key.like(STATE_PREFIX + "%")).order_by(AppKV.key)).all()
    states = []
    for row in rows:
        try:
            states.append(FetchState.from_json(row.value))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return states


async def remember_ok(factory: sessionmaker[Session], state: FetchState, now: datetime) -> None:
    """`save_state` in its own transaction, in a worker thread (for async adapters)."""

    def _save() -> None:
        with session_scope(factory) as session:
            save_state(session, state, now)

    await asyncio.to_thread(_save)


# ------------------------------------------------------------------------------------------ Open-Meteo calls
def calls_key(day: date) -> str:
    """`app_kv` key of the Open-Meteo counter for UTC day `day`."""
    return f"{CALLS_PREFIX}{day.isoformat()}"


def record_openmeteo_call(session: Session, at: datetime, weight: float, kind: str) -> dict[str, Any]:
    """Add one Open-Meteo call of `kind` (`forecast`/`ensemble`/`meta`) and its weighted cost to the UTC day's
    counter; returns the updated counter `{"calls", "weight", "by_kind": {kind: {"calls", "weight"}}}`."""
    key = calls_key(as_utc(at).date())
    row = session.get(AppKV, key)
    current = row.value if row is not None and isinstance(row.value, dict) else {}
    by_kind = {k: dict(v) for k, v in (current.get("by_kind") or {}).items()}
    entry = by_kind.setdefault(kind, {"calls": 0, "weight": 0.0})
    entry["calls"] += 1
    entry["weight"] = round(entry["weight"] + weight, 3)
    value = {
        "calls": int(current.get("calls", 0)) + 1,
        "weight": round(float(current.get("weight", 0.0)) + weight, 3),
        "by_kind": by_kind,
    }
    _put(session, key, value, at)
    return value


def openmeteo_usage(session: Session, day: date) -> dict[str, Any]:
    """The counter for UTC day `day` (zeros when nothing was called)."""
    row = session.get(AppKV, calls_key(day))
    if row is None or not isinstance(row.value, dict):
        return {"calls": 0, "weight": 0.0, "by_kind": {}}
    return row.value

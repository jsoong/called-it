"""NOAA RCC ACIS `StnData` daily max (`maxt`): the labeled fallback for daily-high settlement (SPEC §5.7, §7;
`docs/api-notes/acis.md`).

`GET https://data.rcc-acis.org/StnData?sid=KNYC&sdate=…&edate=…&elems=maxt&meta=name,sids,ll,uid&output=json` →
`{"meta": {...}, "data": [["2026-12-01", "49"], …]}`. Values are strings: an integer °F or `"M"` (missing; today stays
`"M"` until the day is over). An unknown station answers 200 with `{"error": "..."}`. ACIS has no issue timestamp,
so it can't prove a "final" value: settlement uses it only after IEM has been late for 6 h, labeled `acis`.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.data.freshness import FetchState, remember_ok
from app.data.http import Clock, Sleep
from app.data.raw_store import fetch_and_store
from app.db import utcnow

ACIS_URL = "https://data.rcc-acis.org/StnData"
RAW_SOURCE = "acis"
_VALUE = re.compile(r"^(-?\d+|M)$")


def stndata_params(station: str, start: date, end: date) -> dict[str, str]:
    """Query for daily `maxt` at `station` (ICAO id) from `start` to `end` (inclusive)."""
    if end < start:
        raise ValueError("ACIS: end date before start date")
    return {"sid": station, "sdate": start.isoformat(), "edate": end.isoformat(), "elems": "maxt",
            "meta": "name,sids,ll,uid", "output": "json"}


@dataclass(frozen=True)
class AcisMaxt:
    """Daily maximum temperatures (°F) for one station; `None` = ACIS says missing (`M`)."""

    station: str
    name: str | None
    values: Mapping[date, int | None] = field(default_factory=dict)

    def maxt(self, day: date) -> int | None:
        """The day's max °F, or `None` (missing or outside the requested range)."""
        return self.values.get(day)


def parse_maxt(payload: Any, station: str) -> AcisMaxt:
    """`AcisMaxt` from a `StnData` payload. `ValueError` on an `error` answer, another station or an odd row."""
    if not isinstance(payload, Mapping):
        raise ValueError("acis: not an object")
    if "error" in payload:
        raise ValueError(f"acis: error {payload['error']!r}")
    meta = payload.get("meta") or {}
    sids = [str(s).split()[0] for s in meta.get("sids") or []]
    if station not in sids:
        raise ValueError(f"acis: {station} is not among the station ids {sids}")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ValueError("acis: no data rows")
    values: dict[date, int | None] = {}
    for row in rows:
        if not (isinstance(row, list) and len(row) == 2 and isinstance(row[1], str) and _VALUE.match(row[1])):
            raise ValueError(f"acis: odd row {row!r}")
        values[date.fromisoformat(str(row[0]))] = None if row[1] == "M" else int(row[1])
    name = meta.get("name")
    return AcisMaxt(station=station, name=name if isinstance(name, str) else None, values=values)


@dataclass(frozen=True)
class AcisFetch:
    """Parsed values plus the stored raw payload they came from."""

    maxt: AcisMaxt
    raw_payload_id: int
    fetched_at: datetime


async def fetch_maxt(client: httpx.AsyncClient, factory: sessionmaker[Session], station: str, start: date,
                     end: date, *, clock: Clock = utcnow, sleep: Sleep = asyncio.sleep) -> AcisFetch:
    """GET `maxt` for `station` over `[start, end]`, store the raw payload, parse it.

    Raises `FetchError` (no answer or non-2xx; stored either way) or `ValueError` (error answer, unparsable).
    """
    stored = await fetch_and_store(client, factory, source=RAW_SOURCE, url=ACIS_URL,
                                   params=stndata_params(station, start, end), clock=clock, sleep=sleep)
    stored.result.raise_for_status()
    maxt = parse_maxt(stored.json(), station)
    fetched_at = stored.result.fetched_at
    await remember_ok(factory, FetchState(RAW_SOURCE, station, fetched_at, stored.raw_payload_id), fetched_at)
    return AcisFetch(maxt=maxt, raw_payload_id=stored.raw_payload_id, fetched_at=fetched_at)

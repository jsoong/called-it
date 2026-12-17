"""AviationWeather.gov METAR JSON (SPEC §7; D-014 makes it the first H1 source; `docs/api-notes/awc.md`).

`GET /api/data/metar?ids=KNYC&format=json&hours=3` returns a bare list, newest first, with `icaoId`, `obsTime` (Unix
seconds: the observation time; `reportTime` is rounded to the hour and never used), `receiptTime`, `metarType` and
`rawOb` (`METAR KNYC 171351Z …`). Limits: 100 requests/min; we poll every 5 min at most.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.data.freshness import FetchState, remember_ok
from app.data.http import Clock, Sleep
from app.data.metar import SOURCE_AWC, Metar, make_metar
from app.data.raw_store import fetch_and_store
from app.db import utcnow

AWC_METAR_URL = "https://aviationweather.gov/api/data/metar"
DEFAULT_HOURS = 3
RAW_SOURCE = "awc_metar"


def metar_params(stations: Sequence[str], hours: int = DEFAULT_HOURS) -> dict[str, Any]:
    """Query for the last `hours` of METAR/SPECI JSON for `stations`."""
    if not stations:
        raise ValueError("AWC: at least one station id")
    return {"ids": ",".join(s.strip().upper() for s in stations), "format": "json", "hours": hours}


def _receipt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def parse_metars(entries: Any) -> list[Metar]:
    """`Metar`s from the AWC JSON list, oldest first. `ValueError` if it isn't a list or an entry lacks an id or an
    integer `obsTime`."""
    if not isinstance(entries, list):
        raise ValueError("awc: expected a JSON list")
    reports = []
    for entry in entries:
        station, obs = (entry or {}).get("icaoId"), (entry or {}).get("obsTime")
        if not isinstance(station, str) or not isinstance(obs, int) or isinstance(obs, bool):
            raise ValueError("awc: entry without icaoId or integer obsTime")
        raw = entry.get("rawOb")
        reports.append(make_metar(station, datetime.fromtimestamp(obs, UTC), raw if isinstance(raw, str) else "",
                                  SOURCE_AWC, _receipt(entry.get("receiptTime"))))
    return sorted(reports, key=lambda m: (m.obs_time_utc, m.station))


@dataclass(frozen=True)
class MetarFetch:
    """Parsed reports plus the stored raw payload they came from."""

    reports: list[Metar]
    raw_payload_id: int
    fetched_at: datetime


async def fetch_metars(client: httpx.AsyncClient, factory: sessionmaker[Session], stations: Sequence[str],
                       hours: int = DEFAULT_HOURS, *, clock: Clock = utcnow,
                       sleep: Sleep = asyncio.sleep) -> MetarFetch:
    """GET the last `hours` of reports for `stations`, store the raw payload, parse it.

    Raises `FetchError` (no answer or non-2xx; stored either way) or `ValueError` (unparsable).
    """
    stored = await fetch_and_store(client, factory, source=RAW_SOURCE, url=AWC_METAR_URL,
                                   params=metar_params(stations, hours), clock=clock, sleep=sleep)
    stored.result.raise_for_status()
    reports = parse_metars(stored.json())
    fetched_at = stored.result.fetched_at
    key = ",".join(s.strip().upper() for s in stations)
    await remember_ok(factory, FetchState(RAW_SOURCE, key, fetched_at, stored.raw_payload_id), fetched_at)
    return MetarFetch(reports=reports, raw_payload_id=stored.raw_payload_id, fetched_at=fetched_at)

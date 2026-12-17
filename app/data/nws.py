"""NWS API (api.weather.gov) observations (SPEC §5.7, §7; D-012, D-014; `docs/api-notes/nws.md`).

Every request sends `NWS_USER_AGENT` (NWS answers 403 without a User-Agent) and asks for GeoJSON. Each feature
becomes a `Metar` from its `rawMessage` (no `METAR` prefix on NWS: routine = `SLP` group, D-012). `temperature.value`
is never used: NWS has shown it `null` while the T-group existed, and blanks raw text minutes later (D-014), so
`app/data/metar.py:merge_reports` prefers AWC text. One page covers the windows we ask for (≤ a few hours).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.data.freshness import FetchState, remember_ok
from app.data.http import Clock, Sleep
from app.data.metar import SOURCE_NWS, Metar, make_metar
from app.data.raw_store import fetch_and_store
from app.db import utcnow
from app.timeutil import as_utc, iso_utc

NWS_BASE = "https://api.weather.gov"
OBSERVATIONS_URL = NWS_BASE + "/stations/{station}/observations"
STATION_URL = NWS_BASE + "/stations/{station}"
ACCEPT = "application/geo+json"
RAW_SOURCE = "nws_obs"


def nws_headers(user_agent: str) -> dict[str, str]:
    """Headers for every NWS call: the identifying `User-Agent` (required) and GeoJSON."""
    if not user_agent.strip():
        raise ValueError("NWS requires a non-empty User-Agent (NWS_USER_AGENT)")
    return {"User-Agent": user_agent, "Accept": ACCEPT}


def observation_params(start: datetime, end: datetime) -> dict[str, str]:
    """`start`/`end` query for `/stations/<ID>/observations` (ISO UTC)."""
    return {"start": iso_utc(start), "end": iso_utc(end)}


def parse_observations(payload: Any) -> list[Metar]:
    """Every feature of an observations payload as a `Metar` (text-less rows kept with `raw=""`), oldest first.

    `ValueError` when the payload has no feature list or a feature lacks a station id or an aware timestamp.
    """
    if not isinstance(payload, Mapping) or not isinstance(payload.get("features"), list):
        raise ValueError("nws observations: no `features` list")
    reports = []
    for feature in payload["features"]:
        props = (feature or {}).get("properties") or {}
        station, stamp = props.get("stationId"), props.get("timestamp")
        if not isinstance(station, str) or not isinstance(stamp, str):
            raise ValueError("nws observations: feature without stationId/timestamp")
        moment = datetime.fromisoformat(stamp)
        if moment.tzinfo is None:
            raise ValueError(f"nws observations: naive timestamp {stamp!r}")
        raw = props.get("rawMessage")
        reports.append(make_metar(station, moment, raw if isinstance(raw, str) else "", SOURCE_NWS))
    return sorted(reports, key=lambda m: m.obs_time_utc)


@dataclass(frozen=True)
class ObservationFetch:
    """Parsed reports plus the stored raw payload they came from."""

    reports: list[Metar]
    raw_payload_id: int
    fetched_at: datetime


async def fetch_observations(client: httpx.AsyncClient, factory: sessionmaker[Session], station: str,
                             start: datetime, end: datetime, *, user_agent: str, clock: Clock = utcnow,
                             sleep: Sleep = asyncio.sleep) -> ObservationFetch:
    """GET observations for `station` in `[start, end]`, store the raw payload, parse it.

    Raises `FetchError` (no answer or non-2xx; the answer is stored either way) or `ValueError` (unparsable).
    """
    stored = await fetch_and_store(client, factory, source=RAW_SOURCE, url=OBSERVATIONS_URL.format(station=station),
                                   params=observation_params(as_utc(start), as_utc(end)),
                                   headers=nws_headers(user_agent), clock=clock, sleep=sleep)
    stored.result.raise_for_status()
    reports = parse_observations(stored.json())
    fetched_at = stored.result.fetched_at
    await remember_ok(factory, FetchState(RAW_SOURCE, station, fetched_at, stored.raw_payload_id), fetched_at)
    return ObservationFetch(reports=reports, raw_payload_id=stored.raw_payload_id, fetched_at=fetched_at)

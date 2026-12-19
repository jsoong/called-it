"""Offline stand-ins for the weather APIs (T06 tests): a mutable clock, a database, the recorded T01 fixtures, a fake
Open-Meteo server that answers from those fixtures, and fake METAR feeds (AWC + NWS observations, T15) — all routed
through `respx`, so no request leaves the process. `FakeOpenMeteo.mock()` also answers the METAR feeds (empty by
default, so tests about the daily slate don't open H1; pass `metars=FakeMetarFeeds.recorded()` for real reports)."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import respx

from app.data.http import make_client
from app.db import init_db, make_engine, make_session_factory
from app.stations import STATIONS

FIXTURES = Path(__file__).parent / "fixtures"
SPIKE_TIME = datetime(2026, 12, 17, 14, 38, 48, tzinfo=UTC)  # when T01 recorded the Open-Meteo fixtures


def load_fixture(rel: str) -> Any:
    """A recorded payload with its `_fixture` provenance block removed (AWC: the bare list)."""
    data = json.loads((FIXTURES / rel).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "response" in data and "_fixture" in data:
        return data["response"]
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k != "_fixture"}
    return data


def fixture_cost(rel: str) -> float | None:
    """The `X-RateLimit-Cost` recorded with a fixture."""
    data = json.loads((FIXTURES / rel).read_text(encoding="utf-8"))
    return (data.get("_fixture") or {}).get("x_ratelimit_cost")


class FakeClock:
    """A clock tests move by hand (`clock.now = …`, `clock.advance(minutes=20)`)."""

    def __init__(self, now: datetime = SPIKE_TIME) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now += timedelta(**kwargs)
        return self.now


async def no_sleep(_: float) -> None:
    """Backoff that never waits."""


def make_factory(tmp_path: Path, now: datetime = SPIKE_TIME):
    engine = make_engine(f"sqlite:///{(tmp_path / 'weather.db').as_posix()}")
    init_db(engine, now=now)
    return engine, make_session_factory(engine)


def run_async(fn: Callable[[httpx.AsyncClient], Coroutine[Any, Any, Any]]) -> Any:
    """Run `fn(client)` with a fresh shared-style client in a new event loop."""

    async def main() -> Any:
        async with make_client() as client:
            return await fn(client)

    return asyncio.run(main())


_LAT_TO_STATION = {str(s.lat): s.station_id for s in STATIONS.values()}
AWC_HOST = "aviationweather.gov"
NWS_HOST = "api.weather.gov"


def _iso_z(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


@dataclass
class FakeMetarFeeds:
    """Answers AWC `/api/data/metar` and NWS `/stations/<ID>/observations` like the real feeds: AWC returns reports
    observed in the last `hours` before the clock, NWS the reports in `[start, end]`, and neither ever returns a
    report observed after `clock()` (when a clock is given). Tests add reports (`add`), make a feed fail
    (`fail["awc"] = 503` or an exception) and read `calls` (`("awc", params)`, `("nws", params)`)."""

    awc: list[dict[str, Any]] = field(default_factory=list)  # AWC JSON entries
    nws: list[dict[str, Any]] = field(default_factory=list)  # NWS GeoJSON features
    clock: Any = None  # a callable returning the current time, or None (no time filter)
    fail: dict[str, Any] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, str]]] = field(default_factory=list)

    @classmethod
    def recorded(cls, clock: Any = None) -> FakeMetarFeeds:
        """The T01 recordings: AWC KNYC + KMDW (Dec 16 08:51Z → Dec 17 13:51Z) and NWS KNYC (blank texts included)."""
        return cls(awc=copy.deepcopy(load_fixture("awc/metar_KNYC_KMDW.json")),
                   nws=copy.deepcopy(load_fixture("nws/observations_KNYC.json")["features"]), clock=clock)

    def add(self, station: str, obs_time: datetime, body: str, *, kind: str = "METAR", feeds: str = "awc+nws",
            received_at: datetime | None = None) -> None:
        """One report on the chosen feeds: AWC text `"<kind> <station> <body>"`, NWS text `"<station> <body>"`."""
        if "awc" in feeds:
            self.awc.append({"icaoId": station, "obsTime": int(obs_time.timestamp()), "metarType": kind,
                             "receiptTime": _iso_z(received_at or obs_time + timedelta(minutes=3)),
                             "rawOb": f"{kind} {station} {body}"})
        if "nws" in feeds:
            self.nws.append({"properties": {"stationId": station, "timestamp": obs_time.astimezone(UTC).isoformat(),
                                            "rawMessage": f"{station} {body}"}})

    def count(self, feed: str) -> int:
        return sum(1 for name, _ in self.calls if name == feed)

    def _now(self) -> datetime | None:
        return self.clock() if self.clock is not None else None

    def _failure(self, feed: str) -> httpx.Response | None:
        failure = self.fail.get(feed)
        if failure is None:
            return None
        if isinstance(failure, Exception):
            raise failure
        return httpx.Response(int(failure), text="upstream trouble")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        now = self._now()
        if request.url.host == AWC_HOST:
            self.calls.append(("awc", params))
            failed = self._failure("awc")
            if failed is not None:
                return failed
            ids = set(params["ids"].split(","))
            oldest = now - timedelta(hours=int(params["hours"])) if now is not None else None
            rows = [e for e in self.awc if e["icaoId"] in ids
                    and (now is None or oldest.timestamp() <= e["obsTime"] <= now.timestamp())]
            return httpx.Response(200, json=sorted(rows, key=lambda e: -e["obsTime"]))
        station = unquote(request.url.path).split("/")[2]
        self.calls.append(("nws", params))
        failed = self._failure("nws")
        if failed is not None:
            return failed
        start = datetime.fromisoformat(params["start"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(params["end"].replace("Z", "+00:00"))
        features = []
        for feature in self.nws:
            props = feature["properties"]
            stamp = datetime.fromisoformat(props["timestamp"])
            if props["stationId"] == station and start <= stamp <= end and (now is None or stamp <= now):
                features.append(feature)
        features.sort(key=lambda f: f["properties"]["timestamp"], reverse=True)
        return httpx.Response(200, json={"type": "FeatureCollection", "features": features})

    def add_routes(self, router: respx.MockRouter) -> respx.MockRouter:
        """Route both feeds on `router` to this fake."""
        router.route(host=AWC_HOST, path="/api/data/metar").mock(side_effect=self)
        router.route(host=NWS_HOST, path__regex=r"^/stations/[A-Z0-9]+/observations$").mock(side_effect=self)
        return router

    def mock(self) -> respx.MockRouter:
        """`with feeds.mock():` routes both METAR feeds (and nothing else) to this fake."""
        return self.add_routes(respx.mock(assert_all_called=False))


@dataclass
class FakeOpenMeteo:
    """Answers meta.json, forecast and ensemble requests from the T01 fixtures.

    Tests change `metas` (payload per domain), `fail` (domain/model → HTTP status, or an exception instance to
    raise) or `ensemble_drop` (model → member columns to delete) and read `calls` (kind, key) afterwards.
    """

    metas: dict[str, dict[str, Any]] = field(default_factory=lambda: {
        domain: load_fixture(f"openmeteo/meta_{domain}.json")
        for domain in ("ncep_nbm_conus", "ecmwf_ifs025_ensemble", "ncep_gefs025")})
    fail: dict[str, Any] = field(default_factory=dict)
    ensemble_drop: dict[str, int] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    metars: FakeMetarFeeds = field(default_factory=FakeMetarFeeds)  # H1 feeds: empty unless a test fills them

    def count(self, kind: str, key: str | None = None) -> int:
        return sum(1 for k, v in self.calls if k == kind and (key is None or v == key))

    def _failure(self, key: str) -> httpx.Response | None:
        failure = self.fail.get(key)
        if failure is None:
            return None
        if isinstance(failure, Exception):
            raise failure
        return httpx.Response(int(failure), text="upstream trouble")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if path.endswith("/static/meta.json"):
            domain = path.split("/")[2]
            self.calls.append(("meta", domain))
            failed = self._failure(f"meta:{domain}")
            if failed is not None:
                return failed
            if domain not in self.metas:
                return httpx.Response(404, json={"reason": "not found"})
            return httpx.Response(200, json=self.metas[domain])
        station = _LAT_TO_STATION[params["latitude"]]
        model = params["models"]
        if path == "/v1/forecast":
            self.calls.append(("forecast", f"{station}:{model}"))
            failed = self._failure(f"forecast:{model}")
            if failed is not None:
                return failed
            rel = f"openmeteo/nbm_{station}.json" if model == "ncep_nbm_conus" \
                else f"openmeteo/fallback_{model}_{station}.json"
            return httpx.Response(200, json=load_fixture(rel), headers={"X-RateLimit-Cost": str(fixture_cost(rel))})
        if path == "/v1/ensemble":
            self.calls.append(("ensemble", f"{station}:{model}"))
            failed = self._failure(f"ensemble:{model}")
            if failed is not None:
                return failed
            rel = f"openmeteo/ensemble_{model}_{station}.json"
            payload = copy.deepcopy(load_fixture(rel))
            drop = self.ensemble_drop.get(model, 0)
            if drop:
                members = sorted(k for k in payload["hourly"] if k.startswith("temperature_2m_member"))
                for name in members[-drop:]:
                    del payload["hourly"][name]
            return httpx.Response(200, json=payload, headers={"X-RateLimit-Cost": str(fixture_cost(rel))})
        return httpx.Response(404)

    def mock(self) -> respx.MockRouter:
        """`with fake.mock():` routes every Open-Meteo request to this fake, and the METAR feeds to `self.metars`."""
        router = respx.mock(assert_all_called=False)
        router.route(host__regex=r"(api|ensemble-api)\.open-meteo\.com").mock(side_effect=self)
        return self.metars.add_routes(router)

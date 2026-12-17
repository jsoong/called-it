"""Offline stand-ins for the weather APIs (T06 tests): a mutable clock, a database, the recorded T01 fixtures, and a
fake Open-Meteo server that answers from those fixtures (routed through `respx`, so no request leaves the process)."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
        """`with fake.mock():` routes every Open-Meteo request to this fake."""
        router = respx.mock(assert_all_called=False)
        router.route(host__regex=r"(api|ensemble-api)\.open-meteo\.com").mock(side_effect=self)
        return router

"""Test helpers for settlement (T09): an offline IEM CLI + ACIS server built from the recorded fixtures (optionally
edited per test), a recording notifier, and a job context factory. No request ever leaves the process (`respx`)."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx
import respx

from app.config import Settings
from app.jobs import tasks
from app.jobs.scheduler import JobContext, LeaderLease, run_job
from app.services.notify import SendOutcome, SettlementNotice
from tests.weather_fakes import load_fixture

IEM_HOST = "mesonet.agron.iastate.edu"
ACIS_HOST = "data.rcc-acis.org"
DEC16_KNYC_PRELIM = "202612162156-KOKX-CDUS41-CLINYC"  # real afternoon preliminary (T01 afos list)
DEC16_KNYC_FINAL = "202612170618-KOKX-CDUS41-CLINYC"  # real overnight final, high 57 °F
DEC16_KMDW_PRELIM = "202612162234-KLOT-CDUS43-CLIMDW"
DEC16_KMDW_FINAL = "202612170639-KLOT-CDUS43-CLIMDW"  # high 32 °F


def cli_payload(station: str) -> dict[str, Any]:
    """The recorded whole-year CLI JSON for `station` (rows Dec 10–16), as a fresh copy."""
    return copy.deepcopy(load_fixture(f"iem/cli_{station}_2026.json"))


def set_cli_row(payload: dict[str, Any], valid: date, **fields: Any) -> dict[str, Any]:
    """Edit the row for `valid` (`high`, `product`, …); a missing row is cloned from the last one (a synthetic day,
    shaped exactly like the real rows)."""
    rows = payload["results"]
    row = next((r for r in rows if r["valid"] == valid.isoformat()), None)
    if row is None:
        row = copy.deepcopy(rows[-1])
        row["valid"] = valid.isoformat()
        rows.append(row)
    row.update(fields)
    return payload


def drop_cli_row(payload: dict[str, Any], valid: date) -> dict[str, Any]:
    payload["results"] = [r for r in payload["results"] if r["valid"] != valid.isoformat()]
    return payload


def acis_payload(station: str, values: dict[date, str] | None = None) -> dict[str, Any]:
    """The recorded ACIS `StnData` answer for `station` (Dec 1–17), with some days replaced (`"M"` = missing)."""
    payload = copy.deepcopy(load_fixture(f"acis/stndata_{station}_2026-12.json"))
    payload.pop("_fixture", None)
    for day, value in (values or {}).items():
        for row in payload["data"]:
            if row[0] == day.isoformat():
                row[1] = value
                break
        else:
            payload["data"].append([day.isoformat(), value])
    return payload


@dataclass
class FakeClimate:
    """Answers IEM CLI and ACIS requests. Tests edit `cli`/`acis` (station → payload) or `fail` (`cli:KNYC` →
    HTTP status) and read `calls` (`("cli", "KNYC")`, `("acis", "KNYC")`)."""

    cli: dict[str, Any] = field(default_factory=lambda: {s: cli_payload(s) for s in ("KNYC", "KMDW")})
    acis: dict[str, Any] = field(default_factory=lambda: {s: acis_payload(s) for s in ("KNYC", "KMDW")})
    fail: dict[str, int] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def count(self, kind: str, station: str | None = None) -> int:
        return sum(1 for k, s in self.calls if k == kind and (station is None or s == station))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if request.url.host == IEM_HOST:
            kind, station, source = "cli", params["station"], self.cli
        else:
            kind, station, source = "acis", params["sid"], self.acis
        self.calls.append((kind, station))
        if f"{kind}:{station}" in self.fail:
            return httpx.Response(self.fail[f"{kind}:{station}"], text="upstream trouble")
        return httpx.Response(200, json=source[station])

    def mock(self) -> respx.MockRouter:
        router = respx.mock(assert_all_called=False)
        router.route(host=IEM_HOST).mock(side_effect=self)
        router.route(host=ACIS_HOST).mock(side_effect=self)
        return router


class RecordingNotifier:
    """A notifier that records every notice (and succeeds unless `ok=False`)."""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[SettlementNotice] = []

    async def send_settlement(self, notice: SettlementNotice) -> SendOutcome:
        self.sent.append(notice)
        if self.ok:
            return SendOutcome(ok=True, linq_message_id=f"linq-{len(self.sent)}", latency_ms=5)
        return SendOutcome(ok=False, error="transport down", latency_ms=5)

    @property
    def keys(self) -> list[str]:
        return [n.idempotency_key for n in self.sent]


def job_ctx(factory, clock, notifier=None, **settings: Any) -> JobContext:
    """A leader `JobContext` on `factory` with a frozen clock and an optional notifier."""
    config = Settings(_env_file=None, database_url="sqlite://", **settings)
    lease = LeaderLease(factory.kw["bind"], "test")
    lease.heartbeat(clock())
    return JobContext(factory.kw["bind"], factory, config, lease, clock=clock, notifier=notifier)


def run(name: str, ctx: JobContext) -> str:
    """Run one registered job through `run_job` (bookkeeping included) in a fresh event loop."""

    async def main() -> str:
        try:
            return await run_job(tasks.REGISTRY.get(name), ctx)
        finally:
            await ctx.aclose()

    return asyncio.run(main())

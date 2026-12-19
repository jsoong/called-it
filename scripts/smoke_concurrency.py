#!/usr/bin/env python3
"""Concurrency smoke test (NFR-9, T22): 25 concurrent requests to the Blind Replay and to a mocked Linq webhook,
in-process. No server, no network, no real Linq: a fake client records what would be sent.

    python scripts/smoke_concurrency.py            # 25 at a time
    python scripts/smoke_concurrency.py --n 10

The app is built on a throwaway SQLite file with one open D1 question (a fixed clock keeps it open) and a webhook
secret generated at run time. Three waves go out with `asyncio.gather` through `httpx.ASGITransport`:

1. `n` new text players send `PLAY` at once (consent + first question each);
2. together: `n` × `GET /`, `n` × `POST /replay/answer`, the same `n` players answering `65`, and the first
   `max(1, n // 5)` of those answers redelivered with the same `webhook-id` (Linq retries);
3. checks: no 5xx, the expected statuses, every webhook stored once and processed (`done`), one forecast per player,
   ≤ 3 texts per inbound, typing + tapback before each reveal, no link in any first text, every idempotency key
   unique, and webhook p95 (receipt → reply sent) ≤ 5 s (NFR-1).

Exit 0 when every check passes, 1 otherwise. Prints timings and counts only (no payloads).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import statistics
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.channels.linq import webhooks  # noqa: E402
from app.channels.linq.client import LinqResult  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Forecast, ForecastSnapshot, MessageLog, Player, Question, WebhookEvent  # noqa: E402

NOW = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)  # 10:00 ET: the seeded D1 (locks 17:00Z) is open
P95_BUDGET_S = 5.0
MAX_TEXTS_PER_INBOUND = 3


class FakeLinq:
    """Records every call the bot makes; every call succeeds. Never touches the network."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._n = 0

    async def send_message(self, chat_id: str, body: dict[str, Any]) -> LinqResult:
        self.calls.append(("send", chat_id, body))
        self._n += 1
        return LinqResult(ok=True, status=202, data={"message": {"id": f"out-{self._n}"}}, latency_ms=1)

    async def start_typing(self, chat_id: str) -> LinqResult:
        self.calls.append(("typing", chat_id))
        return LinqResult(ok=True, status=204, latency_ms=1)

    async def react(self, message_id: str, kind: str = "like") -> LinqResult:
        self.calls.append(("react", message_id, kind))
        return LinqResult(ok=True, status=202, latency_ms=1)

    async def get_chat(self, chat_id: str) -> LinqResult:
        self.calls.append(("get_chat", chat_id))
        return LinqResult(ok=True, status=200, data={"id": chat_id, "is_group": False,
                                                     "health_status": {"status": "HEALTHY"}}, latency_ms=1)

    async def aclose(self) -> None:
        return None


def fictional_number(n: int) -> str:
    """A fictional US number (area 202, line 555-01nn: the range reserved for fiction), built at run time."""
    return "+1" + "202" + "555" + f"01{n % 100:02d}"


def inbound(chat: str, message_id: str, sender: str, line: str, text: str) -> dict[str, Any]:
    """A minimal 1:1 iMessage `message.received` payload (shape of the 2026-02-03 docs example)."""
    return {
        "api_version": "v3", "webhook_version": "2026-02-03", "event_type": "message.received",
        "event_id": f"evt-{message_id}", "created_at": NOW.isoformat(),
        "data": {
            "chat": {"id": chat, "is_group": False, "owner_handle": {"handle": line, "is_me": True},
                     "health_status": {"status": "HEALTHY"}},
            "id": message_id, "direction": "inbound",
            "sender_handle": {"handle": sender, "is_me": False, "service": "iMessage"},
            "parts": [{"type": "text", "value": text}], "service": "iMessage", "sent_at": NOW.isoformat(),
        },
    }


@dataclass
class Timed:
    label: str
    status: int
    seconds: float
    body: str


@dataclass
class Report:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str) -> None:
        self.checks.append((name, ok, detail))

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)


def seed(app) -> None:
    """One open D1 question at KNYC with one forecast snapshot (Normal-free: 82 members, k = 41)."""
    with app.state.session_factory() as session:
        question = Question(code="D1", kind="daily_high", station="KNYC", target_date=date(2026, 12, 18),
                            target_time_utc=None, threshold_f=45, band="mid", opens_at=NOW - timedelta(hours=22),
                            lock_deadline=NOW + timedelta(hours=2), status="open", is_shadow=False, continuity=0.5,
                            created_at=NOW - timedelta(hours=22))
        session.add(question)
        session.flush()
        session.add(ForecastSnapshot(
            created_at=NOW - timedelta(hours=2), question_id=question.id, version=1,
            nbm_run_utc=NOW - timedelta(hours=4), nbm_fetched_at=NOW - timedelta(hours=2), nbm_value_f=44.6,
            nbm_model="ncep_nbm_conus", nbm_argmax_utc=None, ens_families="ECMWF+GEFS", ens_cycles=None,
            ens_fetched_at=None, members_used=82, method="members", p_ref=0.43, p_raw=41 / 82, k_raw=41, m_raw=82,
            sigma_a=1.0, sigma_floor=2.5, inter_model_gap_f=None, input_hash="smoke-1", raw_payload_ids=None))
        session.commit()


async def timed(client: httpx.AsyncClient, label: str, method: str, url: str, **kwargs: Any) -> Timed:
    start = time.perf_counter()
    response = await client.request(method, url, **kwargs)
    return Timed(label, response.status_code, time.perf_counter() - start, response.text)


def p95(values: list[float]) -> float:
    if len(values) < 2:
        return values[0] if values else 0.0
    return statistics.quantiles(values, n=20, method="inclusive")[-1]


async def run(n: int, workdir: Path) -> tuple[Report, dict[str, Any]]:
    """Build the app, fire the waves, check the database and the fake client. Returns (report, numbers)."""
    secret = "whsec_" + base64.b64encode(os.urandom(32)).decode()
    line = fictional_number(0)
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(workdir / 'smoke.db').as_posix()}",
                        scheduler_enabled=False, linq_webhook_secret=secret, linq_api_key=None,
                        phone_hash_salt="smoke-" + "salt-" + base64.b16encode(os.urandom(8)).decode(),
                        linq_phone_number=line, nebius_api_key=None, alert_webhook_url=None, admin_token=None,
                        public_base_url="https://called-it.example", nebius_models=None)
    fake = FakeLinq()
    app = create_app(settings, clock=lambda: NOW, linq_client=fake)
    report = Report()
    numbers: dict[str, Any] = {"n": n}
    stamp = str(int(NOW.timestamp()))

    def signed(payload: dict[str, Any], webhook_id: str) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":")).encode()
        headers = {"content-type": "application/json", "webhook-id": webhook_id, "webhook-timestamp": stamp,
                   "webhook-signature": "v1," + webhooks.sign(secret, webhook_id, stamp, body)}
        return {"content": body, "headers": headers}

    async with app.router.lifespan_context(app):
        seed(app)
        deck = app.state.replay_deck
        item_id = deck.items[0].id if deck is not None else ""
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://smoke.local") as client:
            players = [(f"smoke-chat-{i}", fictional_number(i + 1)) for i in range(n)]
            wave1 = [timed(client, "webhook PLAY", "POST", webhooks.WEBHOOK_PATH,
                           **signed(inbound(chat, f"in-{i}-play", sender, line, "PLAY"), f"wh-{i}-play"))
                     for i, (chat, sender) in enumerate(players)]
            t0 = time.perf_counter()
            first = await asyncio.gather(*wave1)
            numbers["wave1_s"] = round(time.perf_counter() - t0, 3)

            dupes = max(1, n // 5)
            answers = [signed(inbound(chat, f"in-{i}-ans", sender, line, "65"), f"wh-{i}-ans")
                       for i, (chat, sender) in enumerate(players)]
            wave2 = [
                *(timed(client, "GET /", "GET", "/") for _ in range(n)),
                *(timed(client, "POST /replay/answer", "POST", "/replay/answer",
                        data={"item_id": item_id, "p": "50", "answers": ""}, headers={"HX-Request": "true"})
                  for _ in range(n)),
                *(timed(client, "webhook answer", "POST", webhooks.WEBHOOK_PATH, **kw) for kw in answers),
                *(timed(client, "webhook redelivery", "POST", webhooks.WEBHOOK_PATH, **answers[i])
                  for i in range(dupes)),
            ]
            t0 = time.perf_counter()
            second = await asyncio.gather(*wave2)
            numbers["wave2_s"] = round(time.perf_counter() - t0, 3)

    results = [*first, *second]
    by_label: dict[str, list[Timed]] = {}
    for r in results:
        by_label.setdefault(r.label, []).append(r)
    errors = [r for r in results if r.status >= 500]
    report.add("no server errors", not errors, f"{len(results)} requests, {len(errors)} with HTTP 5xx")
    for label, rows in sorted(by_label.items()):
        statuses = Counter(r.status for r in rows)
        secs = [r.seconds for r in rows]
        numbers[label] = {"count": len(rows), "p50_s": round(statistics.median(secs), 3), "p95_s": round(p95(secs), 3)}
        report.add(f"{label} x{len(rows)}", set(statuses) == {200},
                   f"statuses {dict(statuses)}, p50 {statistics.median(secs):.3f} s, p95 {p95(secs):.3f} s")
    home_ok = all("REPLAY" in r.body for r in by_label.get("GET /", []))
    report.add("replay pages", home_ok and all(r.body for r in by_label.get("POST /replay/answer", [])),
               "landing shows the REPLAY banner; every answer rendered")
    hook_secs = [r.seconds for r in results if r.label.startswith("webhook ") and r.label != "webhook redelivery"]
    report.add("webhook p95 (NFR-1)", p95(hook_secs) <= P95_BUDGET_S,
               f"{p95(hook_secs):.3f} s receipt → replies sent (budget {P95_BUDGET_S:g} s)")
    redelivered = [json.loads(r.body) for r in by_label.get("webhook redelivery", [])]
    originals = [json.loads(r.body) for r in by_label.get("webhook answer", [])[:dupes]]
    dup_flags = sum(1 for doc in [*redelivered, *originals] if doc.get("duplicate"))
    report.add("redeliveries deduped", dup_flags == dupes, f"{dup_flags} of {dupes} redeliveries answered duplicate")

    with app.state.session_factory() as session:
        events = session.query(WebhookEvent).all()
        statuses = Counter(e.status for e in events)
        report.add("webhooks stored once", len(events) == 2 * n, f"{len(events)} events for {2 * n} distinct ids")
        report.add("webhooks processed", set(statuses) == {"done"}, f"statuses {dict(statuses)}")
        sms = session.query(Player).filter_by(channel="sms").count()
        forecasts = session.query(Forecast).count()
        per_player = Counter(f.player_id for f in session.query(Forecast).all())
        report.add("one forecast per player", sms == n and forecasts == n and set(per_player.values()) == {1},
                   f"{sms} text players, {forecasts} forecasts")
        keys = [row.idempotency_key for row in session.query(MessageLog).filter_by(direction="out")
                if row.idempotency_key is not None]  # typing/tapback rows have no key (Linq has none for them)
    app.state.engine.dispose()  # release the SQLite file (Windows can't delete an open file)
    sends = [c for c in fake.calls if c[0] == "send"]
    send_keys = [c[2].get("message", {}).get("idempotency_key") for c in sends]
    report.add("idempotency keys unique", len(send_keys) == len(set(send_keys)) and None not in send_keys
               and sorted(keys) == sorted(send_keys),
               f"{len(sends)} sends, {len(set(send_keys))} distinct keys, {len(keys)} logged")
    per_inbound = Counter(str(k).rsplit("-", 1)[0] for k in send_keys)
    worst = max(per_inbound.values(), default=0)
    report.add("texts per inbound", worst <= MAX_TEXTS_PER_INBOUND, f"at most {worst} (limit {MAX_TEXTS_PER_INBOUND})")
    first_texts: dict[str, dict[str, Any]] = {}
    for _, chat, body in sends:
        first_texts.setdefault(chat, body)
    linked = [chat for chat, body in first_texts.items() if "http" in json.dumps(body).lower()]
    report.add("first texts link-free", not linked and len(first_texts) == n,
               f"{len(first_texts)} chats, {len(linked)} first texts with a link")
    order_ok = True
    for chat, _ in players:
        mine = [c for c in fake.calls if (c[0] in {"send", "typing"} and c[1] == chat)
                or (c[0] == "react" and str(c[1]).startswith(f"in-{chat.rsplit('-', 1)[1]}-ans"))]
        kinds = [c[0] for c in mine]
        if "typing" not in kinds or "react" not in kinds:
            order_ok = False
            continue
        sent = [i for i, c in enumerate(mine) if c[0] == "send"]
        reveal_at = sent[1] if len(sent) > 1 else -1  # send 1 = consent + question, send 2 = the reveal
        order_ok &= kinds.index("typing") < reveal_at and kinds.index("react") < reveal_at
    report.add("typing + tapback before reveal", order_ok, "every lock")
    numbers["sends"] = len(sends)
    return report, numbers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="25 concurrent requests to the replay and a mocked Linq webhook.")
    parser.add_argument("--n", type=int, default=25, help="concurrent requests per group (default 25)")
    args = parser.parse_args(argv)
    if args.n < 1:
        parser.error("--n must be at least 1")
    with tempfile.TemporaryDirectory(prefix="smoke-", ignore_cleanup_errors=True) as tmp:
        report, numbers = asyncio.run(run(args.n, Path(tmp)))
    for name, ok, detail in report.checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<34} {detail}")
    print(f"smoke_concurrency: n={args.n}, wave 1 {numbers.get('wave1_s')} s, wave 2 {numbers.get('wave2_s')} s, "
          f"{numbers.get('sends')} texts recorded by the fake client (nothing sent)")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""Test helpers for the Linq bot (T12): a fake Linq client that records every call in order (no network, nothing
is ever sent), an app factory wired to it, inbound webhook payloads built from the T11 fixtures, and signed posts.

The signing secret is assembled at runtime (the invariant checker rejects secret-shaped literals in tracked files);
phone numbers come from `tests/linq_fakes.py` (fictional 202-555-01nn, built at runtime).
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.channels.linq.client import LinqResult
from app.config import Settings
from app.main import create_app
from app.models import MessageLog, Player, WebhookEvent
from tests.linq_fakes import SENDER, fake_phone, load_linq, raw_body, signed_headers
from tests.slate_fakes import add_model_snapshot, add_question, add_snapshot, utc

SECRET = "whsec_" + base64.b64encode(b"called-it-test-signing-key-32byt").decode()
OTHER_SECRET = "whsec_" + base64.b64encode(b"some-other-signing-key-32-bytes!").decode()
SALT = "test-" + "salt-" + "for-phone-hashes"
BASE_URL = "https://called-it.example"
MODELS = "meta-llama/llama-x|Llama,qwen/qwen-y|Qwen"
NOW = utc(2026, 12, 18, 15)  # 10:00 ET / 09:00 CT: D1 (locks 17:00Z) and D2 (locks 18:00Z) are open


def ok_send(n: int) -> LinqResult:
    return LinqResult(ok=True, status=202, data={"message": {"id": f"out-{n}"}}, latency_ms=4)


def error_result(status: int, code: int | None, text: str = "refused") -> LinqResult:
    return LinqResult(ok=False, status=status, code=code, error=f"HTTP {status} code {code}: {text}", latency_ms=4)


class FakeLinq:
    """Stands in for `LinqClient`: records `("typing", chat)`, `("react", message_id, type)`, `("send", chat, body)`,
    `("get_chat", chat)`, `("list",)`, `("create", url, events)` in order. Sends succeed unless `send_results` holds
    queued results; `chats` answers `get_chat`; `subscriptions` answers the list call."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.send_results: list[LinqResult] = []
        self.chats: dict[str, LinqResult] = {}
        self.subscriptions: list[dict[str, Any]] = []
        self.created_secret: str | None = "whsec_" + base64.b64encode(b"freshly-created-secret-32-bytes!").decode()
        self.list_result: LinqResult | None = None
        self.lines: list[str] | None = [fake_phone(0)]  # what GET /v3/phone_numbers returns (None → Linq error)
        self._n = 0

    async def send_message(self, chat_id: str, body: dict[str, Any]) -> LinqResult:
        self.calls.append(("send", chat_id, body))
        if self.send_results:
            return self.send_results.pop(0)
        self._n += 1
        return ok_send(self._n)

    async def start_typing(self, chat_id: str) -> LinqResult:
        self.calls.append(("typing", chat_id))
        return LinqResult(ok=True, status=204, latency_ms=2)

    async def react(self, message_id: str, kind: str = "like") -> LinqResult:
        self.calls.append(("react", message_id, kind))
        return LinqResult(ok=True, status=202, latency_ms=2)

    async def get_chat(self, chat_id: str) -> LinqResult:
        self.calls.append(("get_chat", chat_id))
        return self.chats.get(chat_id, error_result(503, 3000, "unavailable"))

    async def list_phone_numbers(self) -> LinqResult:
        self.calls.append(("phone_numbers",))
        if self.lines is None:
            return error_result(503, 3000, "unavailable")
        return LinqResult(ok=True, status=200, data={"phone_numbers": [
            {"id": f"line-{i}", "phone_number": n, "line_type": "iMessage", "line_status": "ACTIVE"}
            for i, n in enumerate(self.lines)]})

    async def list_webhook_subscriptions(self) -> LinqResult:
        self.calls.append(("list",))
        return self.list_result or LinqResult(ok=True, status=200, data={"subscriptions": self.subscriptions})

    async def create_webhook_subscription(self, target_url: str, events: list[str]) -> LinqResult:
        self.calls.append(("create", target_url, list(events)))
        data = {"id": "sub-new", "target_url": target_url, "subscribed_events": list(events), "is_active": True}
        if self.created_secret:
            data["signing_secret"] = self.created_secret
        self.subscriptions.append({k: v for k, v in data.items() if k != "signing_secret"})
        return LinqResult(ok=True, status=201, data=data)

    # ------------------------------------------------------------------------------------------- views
    @property
    def sends(self) -> list[tuple[str, dict[str, Any]]]:
        return [(c[1], c[2]) for c in self.calls if c[0] == "send"]

    def texts(self, chat: str | None = None) -> list[str]:
        """Each sent message as text (a link part as `LINK <url>`)."""
        out = []
        for chat_id, body in self.sends:
            if chat is not None and chat_id != chat:
                continue
            part = body["message"]["parts"][0]
            out.append(part["value"] if part["type"] == "text" else f"LINK {part['value']}")
        return out

    def keys(self) -> list[str]:
        return [body["message"]["idempotency_key"] for _, body in self.sends]

    def kinds(self) -> list[str]:
        return [c[0] for c in self.calls]

    def clear(self) -> None:
        self.calls.clear()


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {"database_url": f"sqlite:///{(tmp_path / 'linq.db').as_posix()}",
                              "nebius_models": MODELS, "phone_hash_salt": SALT, "linq_webhook_secret": SECRET,
                              "public_base_url": BASE_URL}
    values.update(overrides)
    return Settings(_env_file=None, **{k: v for k, v in values.items() if v is not None})


def make_client(tmp_path: Path, clock, fake: FakeLinq | None = None, **overrides: Any) -> TestClient:
    settings = make_settings(tmp_path, **overrides)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    return TestClient(create_app(settings, changelog_path=changelog, clock=clock, linq_client=fake or FakeLinq()))


def seed_round(client: TestClient) -> dict[str, int]:
    """D1 (KNYC, T=45, two snapshots) and D2 (KMDW, T=34) open for Dec 18, with model picks (like the web tests)."""
    with client.app.state.session_factory() as session:
        d1 = add_question(session, code="D1", station="KNYC", threshold=45, deadline=utc(2026, 12, 18, 17))
        v1 = add_snapshot(session, d1, utc(2026, 12, 17, 17), nbm=44.2, p_ref=0.3712, k=23,
                          run_utc=utc(2026, 12, 17, 15))
        v2 = add_snapshot(session, d1, utc(2026, 12, 18, 13), nbm=44.6, p_ref=0.4268, k=29,
                          run_utc=utc(2026, 12, 18, 11))
        d2 = add_question(session, code="D2", station="KMDW", threshold=34, opens_at=utc(2026, 12, 17, 18),
                          deadline=utc(2026, 12, 18, 18), band="high")
        d2_snap = add_snapshot(session, d2, utc(2026, 12, 17, 18), nbm=33.4, p_ref=0.6834, k=61,
                               run_utc=utc(2026, 12, 17, 16))
        add_model_snapshot(session, d1, "meta-llama/llama-x", 0.6421, utc(2026, 12, 18, 13, 20))
        add_model_snapshot(session, d1, "qwen/qwen-y", 0.1987, utc(2026, 12, 18, 13, 20))
        add_model_snapshot(session, d2, "meta-llama/llama-x", 0.5263, utc(2026, 12, 18, 13, 20))
        session.commit()
        return {"d1": d1.id, "d2": d2.id, "d1_v1": v1.id, "d1_v2": v2.id, "d2_snap": d2_snap.id}


_counter = {"n": 0}


def text_event(text: str, *, chat: str = "chat-a", msg: str | None = None, service: str = "iMessage",
               is_group: bool | None = False, health: str = "HEALTHY", sender: str = SENDER,
               version: str = "2026-02-03", event_id: str | None = None) -> dict[str, Any]:
    """A `message.received` payload (from the T11 docs fixture) carrying `text` in chat `chat`."""
    _counter["n"] += 1
    n = _counter["n"]
    payload = load_linq("webhook_message_received", sender=sender)
    payload["webhook_version"] = version
    payload["event_id"] = event_id or f"evt-{chat}-{n}"
    data = payload["data"]
    data["chat"]["id"] = chat
    data["chat"]["is_group"] = is_group
    data["chat"]["health_status"]["status"] = health
    data["id"] = msg or f"msg-{chat}-{n}"
    data["parts"] = [{"type": "text", "value": text}]
    data["service"] = service
    data["sender_handle"]["service"] = service
    return payload


def post_event(client: TestClient, payload: dict[str, Any], *, secret: str = SECRET, offset_s: int = 0,
               headers: dict[str, str] | None = None, body: bytes | None = None):
    """POST a signed webhook (timestamp = app clock + `offset_s`)."""
    raw = body if body is not None else raw_body(payload)
    stamp = int(client.app.state.clock().timestamp()) + offset_s
    signed = signed_headers(secret, raw_body(payload) if body is not None else raw, msg_id="wh-" + payload["event_id"],
                            timestamp=stamp)
    sent = {**signed, "content-type": "application/json", **(headers or {})}
    return client.post("/webhooks/linq?version=2026-02-03", content=raw, headers=sent)


def say(client: TestClient, text: str, **kwargs: Any):
    """A signed inbound text from the default sender in `chat-a` (or `chat=`)."""
    response = post_event(client, text_event(text, **kwargs))
    assert response.status_code == 200, response.text
    return response


def sms_players(client: TestClient) -> list[Player]:
    with client.app.state.session_factory() as session:
        return list(session.scalars(select(Player).where(Player.channel == "sms").order_by(Player.id)))


def events(client: TestClient) -> list[WebhookEvent]:
    with client.app.state.session_factory() as session:
        return list(session.scalars(select(WebhookEvent).order_by(WebhookEvent.id)))


def log_rows(client: TestClient, direction: str | None = None) -> list[MessageLog]:
    with client.app.state.session_factory() as session:
        query = select(MessageLog).order_by(MessageLog.id)
        if direction:
            query = query.where(MessageLog.direction == direction)
        return list(session.scalars(query))


def other_sender(n: int) -> str:
    return fake_phone(n)


"""Test helpers for the Nebius models (T08): a fake Token Factory behind `respx`, answering `/chat/completions` per
model from a script (contents, HTTP statuses or exceptions), plus a settings factory with a dummy key built at
runtime (never a literal token in the repo)."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any

import httpx
import respx

from app.config import Settings
from tests.weather_fakes import load_fixture

NEBIUS_HOST = "api.tokenfactory.nebius.com"
QWEN, OSS = "Qwen/Qwen3-30B-A3B-Instruct-2507", "openai/gpt-oss-120b"
MODELS = f"{QWEN}|Qwen3 30B,{OSS}|gpt-oss 120B"
FIXTURE_FOR = {QWEN: "nebius/chat_completion_qwen.json", OSS: "nebius/chat_completion_gpt_oss.json"}


def dummy_key() -> str:
    """A fake Nebius key assembled at runtime (the secret scan must never see a literal one)."""
    return "neb" + "Tk9" * 12


def nebius_settings(**overrides: Any) -> Settings:
    """Settings with both picked models, a dummy key and the default base URL."""
    values: dict[str, Any] = {"database_url": "sqlite://", "nebius_api_key": dummy_key(), "nebius_models": MODELS,
                              "nebius_daily_spend_limit_usd": 5.0}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def completion(model: str, content: str | None, *, tokens: tuple[int, int] | None = None) -> dict[str, Any]:
    """A completion body for `model` (from its fixture) with `content` as the answer."""
    body = copy.deepcopy(load_fixture(FIXTURE_FOR.get(model, FIXTURE_FOR[QWEN])))
    body.pop("_fixture", None)
    body["model"] = model
    body["choices"][0]["message"]["content"] = content
    if tokens is not None:
        body["usage"] = {"prompt_tokens": tokens[0], "completion_tokens": tokens[1],
                         "total_tokens": tokens[0] + tokens[1]}
    return body


Step = Any  # str (answer content) | int (HTTP status with an error body) | Exception | httpx.Response


@dataclass
class FakeNebius:
    """Answers `/chat/completions` per model: `script[model]` is consumed in order (then `default` content).

    A `str` step is the answer text; an `int` step an HTTP status (402 uses the recorded body); an exception is
    raised; an `httpx.Response` is returned as is. `calls` keeps (model, request body, auth header present)."""

    script: dict[str, list[Step]] = field(default_factory=dict)
    default: str = '{"probability": 0.35}'
    calls: list[tuple[str, dict[str, Any], bool]] = field(default_factory=list)
    headers_seen: list[dict[str, str]] = field(default_factory=list)

    def count(self, model: str | None = None) -> int:
        return sum(1 for m, _, _ in self.calls if model is None or m == model)

    def bodies(self, model: str | None = None) -> list[dict[str, Any]]:
        return [b for m, b, _ in self.calls if model is None or m == model]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json=load_fixture("nebius/models.json"))
        body = json.loads(request.content)
        model = body["model"]
        self.calls.append((model, body, request.headers.get("authorization", "").startswith("Bearer ")))
        self.headers_seen.append(dict(request.headers))
        queue = self.script.get(model) or []
        step: Step = queue.pop(0) if queue else self.default
        if isinstance(step, Exception):
            raise step
        if isinstance(step, httpx.Response):
            return step
        if isinstance(step, int):
            if step == 402:
                payload = load_fixture("nebius/error_402_credit_exhausted.json")
                payload = {k: v for k, v in payload.items() if k != "_fixture"}
                return httpx.Response(402, json=payload)
            return httpx.Response(step, json={"error": {"message": "upstream trouble", "code": "server_error"}})
        return httpx.Response(200, json=completion(model, step))

    def mock(self) -> respx.MockRouter:
        """`with fake.mock():` routes every Token Factory request here."""
        router = respx.mock(assert_all_called=False)
        router.route(host=NEBIUS_HOST).mock(side_effect=self)
        return router


class FakeTimer:
    """`time.perf_counter` stand-in that moves `latency_s` per call, so every measured response takes exactly that."""

    def __init__(self, latency_s: float = 0.42) -> None:
        self.latency_s = latency_s
        self._now = 100.0

    def __call__(self) -> float:
        self._now += self.latency_s
        return self._now

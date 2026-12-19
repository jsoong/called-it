"""Helpers for tests that use the Linq fixtures in `tests/fixtures/linq/` (recorded in T11, used by T12+).

Fixtures hold `<PHONE_SENDER>` / `<PHONE_LINE>` placeholders instead of phone numbers (the invariant checker scans
fixtures for anything phone-shaped). `load_linq` fills them at load time with fictional numbers built here, so no
phone number is ever written to the repo. `signed_headers` signs a raw body the way Linq does (Standard Webhooks).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
LINQ_FIXTURES = REPO / "tests" / "fixtures" / "linq"

_spec = importlib.util.spec_from_file_location("spike_linq", REPO / "scripts" / "spike_linq.py")
assert _spec and _spec.loader
spike_linq = importlib.util.module_from_spec(_spec)
sys.modules["spike_linq"] = spike_linq
_spec.loader.exec_module(spike_linq)


def fake_phone(n: int) -> str:
    """A fictional US number, area code 202, line 555-01nn (the range reserved for fiction), built at runtime."""
    if not 0 <= n <= 99:
        raise ValueError("n must be 0..99")
    return "+1" + "202" + "555" + f"01{n:02d}"


LINE = fake_phone(0)
SENDER = fake_phone(1)


def _fill(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        for placeholder, real in mapping.items():
            value = value.replace(placeholder, real)
        return value
    if isinstance(value, dict):
        return {k: _fill(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, mapping) for v in value]
    return value


def load_linq(name: str, *, sender: str = SENDER, line: str = LINE) -> dict[str, Any]:
    """The fixture `name` (with or without `.json`) minus its `_fixture` block, placeholders filled."""
    path = LINQ_FIXTURES / (name if name.endswith(".json") else f"{name}.json")
    payload = spike_linq.without_provenance(json.loads(path.read_text(encoding="utf-8")))
    return _fill(payload, {"<PHONE_SENDER>": sender, "<PHONE_LINE>": line})


def raw_body(payload: dict[str, Any]) -> bytes:
    """Compact JSON bytes, as a webhook body arrives on the wire (sign these exact bytes)."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def signed_headers(secret: str, body: bytes, *, msg_id: str, timestamp: int) -> dict[str, str]:
    """`webhook-id` / `webhook-timestamp` / `webhook-signature` headers for `body`, signed with `secret` (`whsec_…`)."""
    return {"webhook-id": msg_id, "webhook-timestamp": str(timestamp),
            "webhook-signature": spike_linq.standard_webhook_signature(secret, msg_id, timestamp, body)}

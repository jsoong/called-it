"""`scripts/smoke_concurrency.py` (NFR-9, T22): the in-process smoke run passes on the real app with a fake Linq
client, and its checks fail when webhooks are refused. Small `n` keeps the suite fast; the script defaults to 25."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("smoke_concurrency", REPO / "scripts" / "smoke_concurrency.py")
assert _spec and _spec.loader
smoke = importlib.util.module_from_spec(_spec)
sys.modules["smoke_concurrency"] = smoke
_spec.loader.exec_module(smoke)


def test_smoke_run_passes_and_sends_nothing_real(tmp_path: Path, clean_env) -> None:
    report, numbers = asyncio.run(smoke.run(6, tmp_path))
    failed = [c for c in report.checks if not c[1]]
    assert failed == []
    names = {name for name, _, _ in report.checks}
    assert {"no server errors", "redeliveries deduped", "webhooks processed", "one forecast per player",
            "idempotency keys unique", "texts per inbound", "first texts link-free",
            "typing + tapback before reveal", "webhook p95 (NFR-1)"} <= names
    assert numbers["sends"] == 6 * 3  # consent + question, then reveal + next, per player


def test_smoke_checks_fail_when_webhooks_are_refused(tmp_path: Path, clean_env,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(smoke.webhooks, "verify_signature", lambda *args: "signature does not match")
    report, _ = asyncio.run(smoke.run(3, tmp_path))
    failed = {name for name, ok, _ in report.checks if not ok}
    assert {"webhooks stored once", "one forecast per player", "first texts link-free"} <= failed
    assert not report.ok


def test_main_prints_a_summary(clean_env, capsys: pytest.CaptureFixture[str]) -> None:
    assert smoke.main(["--n", "2"]) == 0
    out = capsys.readouterr().out
    assert "PASS  no server errors" in out and "nothing sent" in out


def test_fictional_numbers_are_built_at_run_time() -> None:
    assert smoke.fictional_number(1).endswith("5550101") and smoke.fictional_number(1).startswith("+1202")

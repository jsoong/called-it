"""Shared test fixtures: isolated settings (never the developer's `.env`) and a TestClient per test."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.version import SHA_ENV_VARS


@pytest.fixture(autouse=True)
def no_scheduler_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apps built in tests never start the background scheduler (SPEC T05) unless a test passes
    `scheduler_enabled=True` itself."""
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Remove every app setting and deploy SHA variable from the process environment for this test
    (except `SCHEDULER_ENABLED=false`, see `no_scheduler_in_tests`)."""
    for name in [*Settings.model_fields, *SHA_ENV_VARS]:
        if name != "scheduler_enabled":
            monkeypatch.delenv(name.upper(), raising=False)
    return monkeypatch


@pytest.fixture
def settings(tmp_path: Path, clean_env: pytest.MonkeyPatch) -> Settings:
    """Settings for tests: no `.env`, a throwaway SQLite file."""
    return Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}")


@pytest.fixture
def empty_changelog(tmp_path: Path) -> Path:
    path = tmp_path / "changelog.yaml"
    path.write_text("[]\n", encoding="utf-8")
    return path


@pytest.fixture
def client(settings: Settings, empty_changelog: Path) -> Iterator[TestClient]:
    """A TestClient running the app's lifespan, with an empty changelog and the v1 Blind Replay items only (the T04
    tests walk the v1 deck by id; `tests/test_replay_v2.py` covers the served v2 + v1 deck)."""
    from app.main import create_app

    with TestClient(create_app(settings, changelog_path=empty_changelog, replay_v2_path=None)) as test_client:
        yield test_client

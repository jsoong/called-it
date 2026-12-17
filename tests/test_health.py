"""`/healthz` checks the internal DB only; `/version` reports the deployed SHA (SPEC §2, §8.6)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.config import Settings
from app.db import make_engine
from app.main import create_app
from app.version import resolve_sha

V1_V2_CHANGELOG = """
- version: v1
  date: "2026-12-17 09:30 ET"
  title: "Blind Replay"
  tag_url: "<GITHUB_REPO_URL>/tree/v1"
  changes: []
- version: v2
  date: "2026-12-18 10:40 ET"
  title: "Live round"
  changes: []
"""


def test_healthz_ok_runs_select_1(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "db": "ok"}


def test_healthz_503_when_database_unreachable(settings: Settings, tmp_path: Path, empty_changelog: Path) -> None:
    # Since T05 the app refuses to boot without a database (below), so lose the database after startup instead.
    unreachable = tmp_path / "no-such-dir" / "x.db"  # SQLite can't create a file in a missing folder
    app = create_app(settings, changelog_path=empty_changelog)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        healthy_engine = app.state.engine
        app.state.engine = make_engine(f"sqlite:///{unreachable.as_posix()}")
        try:
            response = client.get("/healthz")
        finally:
            app.state.engine.dispose()
            app.state.engine = healthy_engine
    assert response.status_code == 503
    assert response.json()["ok"] is False


def test_startup_refuses_to_boot_when_database_unreachable(tmp_path: Path, clean_env, empty_changelog: Path) -> None:
    unreachable = tmp_path / "no-such-dir" / "x.db"
    settings = Settings(_env_file=None, database_url=f"sqlite:///{unreachable.as_posix()}")
    with pytest.raises(OperationalError):
        with TestClient(create_app(settings, changelog_path=empty_changelog)):
            pass


def test_version_picks_railway_sha(settings: Settings, clean_env, empty_changelog: Path) -> None:
    clean_env.setenv("RAILWAY_GIT_COMMIT_SHA", "abc1234def5678")
    clean_env.setenv("GIT_SHA", "should-not-win")
    started = datetime(2026, 12, 17, 13, 0, tzinfo=UTC)
    with TestClient(create_app(settings, now=started, changelog_path=empty_changelog)) as client:
        body = client.get("/version").json()
    assert body == {"sha": "abc1234def5678", "version": "dev", "started_at": "2026-12-17T13:00:00+00:00"}
    assert datetime.fromisoformat(body["started_at"]).tzinfo is not None


def test_version_unknown_without_sha(client: TestClient) -> None:
    assert client.get("/version").json()["sha"] == "unknown"


def test_version_reads_latest_changelog_entry(settings: Settings, tmp_path: Path) -> None:
    changelog = tmp_path / "cl.yaml"
    changelog.write_text(V1_V2_CHANGELOG, encoding="utf-8")
    with TestClient(create_app(settings, changelog_path=changelog)) as client:
        assert client.get("/version").json()["version"] == "v2"


def test_resolve_sha_fallback_order() -> None:
    assert resolve_sha({}) == "unknown"
    assert resolve_sha({"GIT_SHA": "g"}) == "g"
    assert resolve_sha({"SOURCE_VERSION": "s", "GIT_SHA": "g"}) == "s"
    assert resolve_sha({"RENDER_GIT_COMMIT": "r", "SOURCE_VERSION": "s"}) == "r"
    assert resolve_sha({"RAILWAY_GIT_COMMIT_SHA": "  ", "RENDER_GIT_COMMIT": "r"}) == "r"
    assert resolve_sha({"RAILWAY_GIT_COMMIT_SHA": "w", "RENDER_GIT_COMMIT": "r"}) == "w"

"""T05 `/status.json` (jobs + last success, no error text; the JSON behind T16's `/status` page) and the admin bearer guard
(401/200)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import session_scope
from app.jobs.tasks import REGISTRY
from app.main import create_app
from app.models import JobRun

T0 = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
ADMIN = "adm-" + "x7" * 16  # built here, never a real token


def _add_runs(client: TestClient, *runs: JobRun) -> None:
    with session_scope(client.app.state.session_factory) as session:
        session.add_all(runs)


@pytest.fixture
def admin_client(tmp_path: Path, clean_env, empty_changelog: Path) -> Iterator[TestClient]:
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'a.db').as_posix()}", admin_token=ADMIN)
    with TestClient(create_app(settings, changelog_path=empty_changelog)) as client:
        yield client


# --------------------------------------------------------------------------------------------------------- status
def test_status_lists_registered_jobs_before_any_run(client: TestClient) -> None:
    response = client.get("/status.json")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["now"].endswith("Z")
    assert body["scheduler"] == {"enabled": False, "running": False, "leader": False}
    assert REGISTRY.names()[0] == "lease_heartbeat"
    assert body["jobs"] == [{"job": name, "last_run_at": None, "last_ok": None, "last_success_at": None,
                             "consecutive_failures": 0} for name in REGISTRY.names()]  # every registered job, in order


def test_status_shows_last_success_and_failure_streak(client: TestClient) -> None:
    _add_runs(
        client,
        JobRun(job="lease_heartbeat", started_at=T0, finished_at=T0 + timedelta(seconds=1), ok=True),
        JobRun(job="retired_job", started_at=T0, finished_at=T0 + timedelta(seconds=3), ok=True),
        JobRun(job="retired_job", started_at=T0 + timedelta(minutes=15), finished_at=T0 + timedelta(minutes=16),
               ok=False, error="RuntimeError: IEM said 502 for https://example.invalid/x", consecutive_failures=1),
        JobRun(job="retired_job", started_at=T0 + timedelta(minutes=30), finished_at=T0 + timedelta(minutes=31),
               ok=False, error="RuntimeError: again", consecutive_failures=2),
        JobRun(job="retired_job", started_at=T0 + timedelta(minutes=45), ok=None),  # running now
    )
    response = client.get("/status.json")
    jobs = {job["job"]: job for job in response.json()["jobs"]}
    assert "retired_job" not in REGISTRY.names()
    assert list(jobs) == [*REGISTRY.names(), "retired_job"]  # registered first, then others seen in job_runs
    assert jobs["lease_heartbeat"] == {"job": "lease_heartbeat", "last_run_at": "2026-12-18T14:00:00Z", "last_ok": True,
                                       "last_success_at": "2026-12-18T14:00:01Z", "consecutive_failures": 0}
    assert jobs["retired_job"] == {"job": "retired_job", "last_run_at": "2026-12-18T14:45:00Z", "last_ok": False,
                                    "last_success_at": "2026-12-18T14:00:03Z", "consecutive_failures": 2}
    assert "IEM said" not in response.text and "again" not in response.text  # error text stays admin-only


def test_status_503_when_database_unreadable(client: TestClient, tmp_path: Path) -> None:
    from app.db import make_engine, make_session_factory

    state = client.app.state
    healthy = state.session_factory
    broken = make_engine(f"sqlite:///{(tmp_path / 'missing-dir' / 'x.db').as_posix()}")
    state.session_factory = make_session_factory(broken)
    try:
        response = client.get("/status.json")
    finally:
        state.session_factory = healthy
        broken.dispose()
    assert response.status_code == 503
    assert response.json()["ok"] is False and "jobs" not in response.json()


# ---------------------------------------------------------------------------------------------------------- admin
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Bearer {ADMIN}x"},
        {"Authorization": f"Basic {ADMIN}"},
        {"Authorization": ADMIN},
        {"Authorization": "Bearer "},
    ],
)
def test_admin_401_without_the_right_bearer_token(admin_client: TestClient, headers: dict[str, str]) -> None:
    response = admin_client.get("/admin/jobs", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert ADMIN not in response.text


def test_admin_200_with_the_bearer_token(admin_client: TestClient) -> None:
    _add_runs(admin_client, JobRun(job="settle_daily", started_at=T0, finished_at=T0 + timedelta(seconds=2),
                                   ok=False, error="RuntimeError: IEM said 502", consecutive_failures=1))
    response = admin_client.get("/admin/jobs", headers={"Authorization": f"Bearer {ADMIN}"})
    assert response.status_code == 200
    body = response.json()
    assert body["runs"] == [{"id": 1, "job": "settle_daily", "started_at": "2026-12-18T14:00:00Z",
                             "finished_at": "2026-12-18T14:00:02Z", "ok": False,
                             "error": "RuntimeError: IEM said 502", "consecutive_failures": 1}]
    assert body["lease"]["holder"] is None and body["lease"]["this_process_is_leader"] is False
    assert admin_client.get("/admin/jobs?limit=0", headers={"Authorization": f"Bearer {ADMIN}"}).status_code == 422


def test_admin_jobs_filters_by_job(admin_client: TestClient) -> None:
    _add_runs(admin_client, *(JobRun(job="lease_heartbeat", started_at=T0 + timedelta(seconds=30 * i), ok=True)
                              for i in range(5)),
              JobRun(job="roll_slate", started_at=T0, ok=True))
    auth = {"Authorization": f"Bearer {ADMIN}"}
    runs = admin_client.get("/admin/jobs?job=roll_slate", headers=auth).json()["runs"]
    assert [r["job"] for r in runs] == ["roll_slate"]
    latest = admin_client.get("/admin/jobs?limit=2", headers=auth).json()["runs"]
    assert [r["started_at"] for r in latest] == ["2026-12-18T14:02:00Z", "2026-12-18T14:01:30Z"]


def test_admin_scheme_is_case_insensitive(admin_client: TestClient) -> None:
    assert admin_client.get("/admin/jobs", headers={"Authorization": f"bearer {ADMIN}"}).status_code == 200


def test_admin_is_closed_when_no_token_is_configured(client: TestClient) -> None:
    assert client.app.state.settings.admin_token is None
    for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer None"}):
        assert client.get("/admin/jobs", headers=headers).status_code == 401


def test_admin_routes_are_not_linked_from_public_pages(client: TestClient) -> None:
    for path in ("/", "/about", "/changelog", "/proof", "/live", "/leaderboard"):
        assert "/admin" not in client.get(path).text, path

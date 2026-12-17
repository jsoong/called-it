"""T16 failure alerts (OPS-3, SPEC §8.3): two consecutive failures of a registered job → one ≤ 10-line post with the
job, error, streak and `/status` link; at most once per job per hour; failed posts retried; formats for Discord,
Slack and ntfy; error text cleaned of secrets and phone numbers; `POST /admin/alerts/test`.

Webhooks are served offline (`respx`); clocks are frozen and moved by hand."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.jobs.scheduler import record_finish
from app.main import create_app
from app.models import AppKV, JobRun
from app.ops import alerts
from app.ops.alerts import Alert, JobFailure
from tests.settle_fakes import job_ctx, run
from tests.slate_fakes import utc
from tests.weather_fakes import FakeClock, make_factory

T0 = utc(2026, 12, 18, 6, 0)  # 01:00 ET
BASE = "https://called-it.example.test"
NTFY = "https://ntfy.example.test/called-it-" + "q" * 12
DISCORD = "https://discord.com/api/webhooks/1234567890/" + "t" * 40
SLACK = "https://hooks.slack.com/services/T000/B000/" + "s" * 24
ADMIN = "adm-" + "z9" * 16
AUTH = {"Authorization": f"Bearer {ADMIN}"}


class Hook:
    """A fake webhook: records every request and answers `status` (or raises `error`)."""

    def __init__(self, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status)

    def mock(self, url: str) -> respx.MockRouter:
        router = respx.mock(assert_all_called=False)
        router.post(url).mock(side_effect=self)
        return router

    def lines(self, index: int = -1) -> list[str]:
        return self.requests[index].content.decode("utf-8").splitlines()


@pytest.fixture
def db(tmp_path: Path, clean_env) -> Iterator:
    engine, factory = make_factory(tmp_path, T0)
    yield factory
    engine.dispose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


def fail(factory, job: str, at, error: str = "RuntimeError: IEM said 502") -> None:
    record_finish(factory, None, job, at, at + timedelta(seconds=2), error)


def succeed(factory, job: str, at) -> None:
    record_finish(factory, None, job, at, at + timedelta(seconds=2), None)


def check(factory, clock: FakeClock, hook: Hook, url: str | None = NTFY, **settings) -> str:
    """Run the registered `alerts_check` job once at `clock.now` against `hook` (a fresh leader context each time)."""
    config = {"public_base_url": BASE, **settings}
    if url is not None:
        config["alert_webhook_url"] = url
    with hook.mock(url or NTFY):
        return run("alerts_check", job_ctx(factory, clock, **config))


def alert_runs(factory) -> list[JobRun]:
    with factory() as session:
        return list(session.scalars(select(JobRun).where(JobRun.job == "alerts_check").order_by(JobRun.id)))


# ================================================================================================ trigger + text
def test_one_failure_is_quiet_and_the_second_in_a_row_sends_one_alert(db, clock) -> None:
    hook = Hook()
    fail(db, "settle_daily", T0)
    clock.now = T0 + timedelta(minutes=1)
    assert check(db, clock, hook) == "ok"
    assert hook.requests == []

    fail(db, "settle_daily", T0 + timedelta(minutes=15), "SettlementNeedsAttention: KNYC 2026-12-17 late\n  (ACIS empty)")
    clock.now = T0 + timedelta(minutes=16)
    assert check(db, clock, hook) == "ok"
    (request,) = hook.requests
    assert str(request.url) == NTFY
    assert request.headers["Title"] == "Called It: settle_daily failed 2 times in a row"
    assert (request.headers["Priority"], request.headers["Tags"]) == ("4", "warning")
    lines = hook.lines()
    assert 1 + len(lines) <= alerts.MAX_LINES  # title header + body
    assert lines == [
        "Job: settle_daily",
        "Consecutive failures: 2",
        "Error: SettlementNeedsAttention: KNYC 2026-12-17 late (ACIS empty)",
        "Failing since: 2026-12-18 06:00 UTC (Fri Dec 18, 1:00 AM EST)",
        "Last success: never",
        f"Status: {BASE}/status",
        "Next reminder: not before 2026-12-18 07:16 UTC (Fri Dec 18, 2:16 AM EST) if it still fails",
    ]


def test_alert_names_the_last_success_and_the_start_of_the_streak(db, clock) -> None:
    hook = Hook()
    fail(db, "roll_slate", T0 - timedelta(minutes=30))
    succeed(db, "roll_slate", T0 - timedelta(minutes=10))
    fail(db, "roll_slate", T0)
    fail(db, "roll_slate", T0 + timedelta(minutes=5))
    clock.now = T0 + timedelta(minutes=6)
    check(db, clock, hook)
    lines = hook.lines()
    assert "Consecutive failures: 2" in lines
    assert "Failing since: 2026-12-18 06:00 UTC (Fri Dec 18, 1:00 AM EST)" in lines
    assert "Last success: 2026-12-18 05:50 UTC (Fri Dec 18, 12:50 AM EST)" in lines


def test_recovery_ends_the_alerting(db, clock) -> None:
    hook = Hook()
    fail(db, "settle_daily", T0)
    fail(db, "settle_daily", T0 + timedelta(minutes=15))
    succeed(db, "settle_daily", T0 + timedelta(minutes=30))
    fail(db, "settle_daily", T0 + timedelta(minutes=45))  # a new streak of 1
    clock.now = T0 + timedelta(minutes=46)
    check(db, clock, hook)
    assert hook.requests == []


def test_a_run_in_progress_does_not_hide_the_streak(db, clock) -> None:
    hook = Hook()
    fail(db, "settle_daily", T0)
    fail(db, "settle_daily", T0 + timedelta(minutes=15))
    with db() as session, session.begin():
        session.add(JobRun(job="settle_daily", started_at=T0 + timedelta(minutes=30), ok=None))
    clock.now = T0 + timedelta(minutes=31)
    check(db, clock, hook)
    assert len(hook.requests) == 1


def test_only_registered_jobs_alert(db, clock) -> None:
    hook = Hook()
    for minutes in (0, 5, 10):
        fail(db, "retired_job", T0 + timedelta(minutes=minutes))
    clock.now = T0 + timedelta(minutes=11)
    assert check(db, clock, hook) == "ok"
    assert hook.requests == []


# ==================================================================================================== rate limit
def test_once_per_job_per_hour_while_it_keeps_failing(db, clock) -> None:
    hook = Hook()
    fail(db, "settle_daily", T0)
    fail(db, "settle_daily", T0 + timedelta(minutes=15))
    clock.now = T0 + timedelta(minutes=16)
    check(db, clock, hook)
    assert len(hook.requests) == 1

    fail(db, "settle_daily", T0 + timedelta(minutes=30))
    for minutes in (31, 46, 75):  # +15, +30 and +59 min after the alert: held back
        clock.now = T0 + timedelta(minutes=minutes)
        check(db, clock, hook)
    assert len(hook.requests) == 1

    fail(db, "settle_daily", T0 + timedelta(minutes=45))
    clock.now = T0 + timedelta(minutes=76)  # exactly one hour after the first alert
    check(db, clock, hook)
    assert len(hook.requests) == 2
    assert "Consecutive failures: 4" in hook.lines()
    with db() as session:
        state = session.get(AppKV, alerts.state_key("settle_daily")).value
    assert state["count"] == 2 and state["consecutive_failures"] == 4
    assert state["last_sent_at"].startswith("2026-12-18T07:16")


def test_the_hourly_limit_is_per_job(db, clock) -> None:
    hook = Hook()
    fail(db, "settle_daily", T0)
    fail(db, "settle_daily", T0 + timedelta(minutes=15))
    clock.now = T0 + timedelta(minutes=16)
    check(db, clock, hook)
    fail(db, "roll_slate", T0 + timedelta(minutes=20))
    fail(db, "roll_slate", T0 + timedelta(minutes=25))
    clock.now = T0 + timedelta(minutes=26)
    check(db, clock, hook)
    titles = [r.headers["Title"] for r in hook.requests]
    assert titles == ["Called It: settle_daily failed 2 times in a row",
                      "Called It: roll_slate failed 2 times in a row"]


def test_two_jobs_failing_together_get_one_alert_each(db, clock) -> None:
    hook = Hook()
    for job in ("refresh_forecasts", "roll_slate"):
        fail(db, job, T0)
        fail(db, job, T0 + timedelta(minutes=5))
    clock.now = T0 + timedelta(minutes=6)
    check(db, clock, hook)
    assert sorted(r.headers["Title"].split()[2] for r in hook.requests) == ["refresh_forecasts", "roll_slate"]


# ====================================================================================================== delivery
def test_a_failed_post_fails_the_check_and_is_retried_at_the_next_one(db, clock) -> None:
    fail(db, "settle_daily", T0)
    fail(db, "settle_daily", T0 + timedelta(minutes=15))
    clock.now = T0 + timedelta(minutes=16)
    down = Hook(status=500)
    assert check(db, clock, down) == "failed"
    assert len(down.requests) == 1
    (run_row,) = alert_runs(db)
    assert run_row.ok is False and run_row.error == "AlertDeliveryFailed: settle_daily: webhook answered HTTP 500"
    with db() as session:
        assert session.get(AppKV, alerts.state_key("settle_daily")) is None  # the hour did not start

    up = Hook()
    clock.now = T0 + timedelta(minutes=21)
    assert check(db, clock, up) == "ok"
    assert len(up.requests) == 1


def test_a_network_error_never_leaks_the_webhook_url(db, clock) -> None:
    fail(db, "settle_daily", T0)
    fail(db, "settle_daily", T0 + timedelta(minutes=15))
    clock.now = T0 + timedelta(minutes=16)
    hook = Hook(error=httpx.ConnectError(f"cannot reach {DISCORD}"))
    assert check(db, clock, hook, url=DISCORD) == "failed"
    (run_row,) = alert_runs(db)
    assert "ConnectError: cannot reach ***" in run_row.error
    assert "t" * 40 not in run_row.error and "discord.com" not in run_row.error


def test_without_a_webhook_url_nothing_is_posted_and_the_check_stays_green(db, clock) -> None:
    fail(db, "settle_daily", T0)
    fail(db, "settle_daily", T0 + timedelta(minutes=15))
    clock.now = T0 + timedelta(minutes=16)
    hook = Hook()
    assert check(db, clock, hook, url=None) == "ok"
    assert hook.requests == []
    with db() as session:
        assert session.get(AppKV, alerts.state_key("settle_daily")) is None

    async def direct() -> alerts.AlertReport:
        async with httpx.AsyncClient() as client:
            return await alerts.check_and_alert(db, client, Settings(_env_file=None), ["settle_daily"], clock.now)

    import asyncio

    report = asyncio.run(direct())
    assert report.unconfigured == ["settle_daily"] and report.sent == [] and report.failed == {}


# ======================================================================================================= formats
def _failure(error: str | None = "RuntimeError: boom") -> JobFailure:
    return JobFailure(job="settle_daily", run_id=7, consecutive_failures=2, error=error,
                      last_failed_at=T0, failing_since=T0 - timedelta(minutes=15), last_success_at=None)


def test_discord_slack_and_ntfy_formats() -> None:
    settings = Settings(_env_file=None, public_base_url=BASE + "/")
    alert = alerts.job_alert(_failure(), T0, settings)
    assert f"Status: {BASE}/status" in alert.lines  # trailing slash dropped

    discord = alerts.webhook_request(DISCORD, alert)
    assert discord.format == "discord" and discord.headers == {"Content-Type": "application/json"}
    content = json.loads(discord.content)["content"]
    assert content.startswith("**Called It: settle_daily failed 2 times in a row**\nJob: settle_daily\n")
    assert len(content.splitlines()) <= 10

    slack = alerts.webhook_request(SLACK, alert)
    text = json.loads(slack.content)["text"]
    assert slack.format == "slack" and text.startswith("*Called It: settle_daily failed 2 times in a row*\n")
    assert len(text.splitlines()) <= 10

    ntfy = alerts.webhook_request(NTFY, alert)
    assert ntfy.format == "ntfy" and ntfy.content.decode("utf-8") == alert.body
    assert ntfy.headers["Title"] == alert.title and ntfy.headers["Priority"] == "4"

    test = alerts.webhook_request(NTFY, alerts.make_test_alert(T0, settings, "v2 (abc1234)"))
    assert (test.headers["Priority"], test.headers["Tags"]) == ("3", "white_check_mark")
    assert alerts.webhook_format("https://DISCORDAPP.com/api/webhooks/1/x") == "discord"


def test_ntfy_title_header_is_ascii() -> None:
    request = alerts.webhook_request(NTFY, Alert(title="Called It: café ≥ 2", lines=("x",)))
    assert request.headers["Title"] == "Called It: caf? ? 2"


def test_an_alert_never_exceeds_ten_lines() -> None:
    Alert(title="t", lines=tuple(str(i) for i in range(9)))
    with pytest.raises(ValueError):
        Alert(title="t", lines=tuple(str(i) for i in range(10)))
    with pytest.raises(ValueError):
        Alert(title="t", lines=("two\nlines",))
    long_multiline = "Traceback\n" + "\n".join(f"  frame {i}" for i in range(40))
    alert = alerts.job_alert(_failure(long_multiline), T0, Settings(_env_file=None))
    assert len(alert.text.splitlines()) <= 10


def test_error_text_is_one_short_line_without_secrets_or_phone_numbers() -> None:
    settings = Settings(_env_file=None, admin_token=ADMIN, alert_webhook_url=NTFY)
    us = "+1" + "212" + "555" + "0123"
    spaced = "(212) " + "555-" + "0123"
    raw = f"RuntimeError: token {ADMIN} url {NTFY}\nchat {us} and {spaced} at 1766000000"
    cleaned = alerts.clean_error(raw, settings)
    assert cleaned == "RuntimeError: token *** url *** chat [phone] and [phone] at 1766000000"
    assert alerts.clean_error(None) == "(no error text)" and alerts.clean_error("  \n ") == "(no error text)"
    long = alerts.clean_error("E: " + "x" * 1000)
    assert len(long) == alerts.MAX_ERROR_CHARS and long.endswith("…")


def test_status_link_without_a_public_base_url_is_relative() -> None:
    assert alerts.status_url(Settings(_env_file=None)) == "/status"


def test_rate_limit_rule() -> None:
    assert alerts.is_due(None, T0)
    assert not alerts.is_due(T0, T0 + timedelta(minutes=59, seconds=59))
    assert alerts.is_due(T0, T0 + timedelta(hours=1))


# ============================================================================================ /admin/alerts/test
@pytest.fixture
def admin_app(tmp_path: Path, clean_env, empty_changelog: Path):
    def build(**settings) -> TestClient:
        config = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'alerts.db').as_posix()}",
                          admin_token=ADMIN, public_base_url=BASE, **settings)
        return TestClient(create_app(config, changelog_path=empty_changelog, clock=FakeClock(T0)))

    return build


def test_admin_test_alert_needs_the_admin_token(admin_app) -> None:
    with admin_app(alert_webhook_url=NTFY) as client, Hook().mock(NTFY) as router:
        assert client.post("/admin/alerts/test").status_code == 401
        assert client.post("/admin/alerts/test", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert not router.calls


def test_admin_test_alert_without_a_webhook_is_409(admin_app) -> None:
    with admin_app() as client:
        response = client.post("/admin/alerts/test", headers=AUTH)
    assert response.status_code == 409 and "ALERT_WEBHOOK_URL" in response.text


def test_admin_test_alert_posts_once_and_shows_on_status(admin_app) -> None:
    hook = Hook()
    with admin_app(alert_webhook_url=NTFY) as client:
        with hook.mock(NTFY):
            response = client.post("/admin/alerts/test", headers=AUTH)
        page = client.get("/status").text
    assert response.status_code == 200
    body = response.json()
    assert body == {"sent": True, "format": "ntfy", "http_status": 200, "lines": 6, "at": "2026-12-18T06:00:00Z"}
    (request,) = hook.requests
    assert request.headers["Title"] == "Called It: test alert"
    lines = hook.lines()
    assert lines[0] == "Test alert: failure alerts reach this channel."
    assert "Sent: 2026-12-18 06:00 UTC (Fri Dec 18, 1:00 AM EST)" in lines
    assert f"Status: {BASE}/status" in lines and lines[-1].startswith("Deployed: ")
    assert "Failure alerts:</strong>" in page and "on. A job that fails twice in a row alerts the team" in page
    assert "Last test: Fri Dec 18, 1:00 AM EST, delivered" in page
    assert NTFY not in page


def test_admin_test_alert_reports_a_webhook_that_refuses(admin_app) -> None:
    hook = Hook(status=500)
    with admin_app(alert_webhook_url=DISCORD) as client:
        with hook.mock(DISCORD):
            response = client.post("/admin/alerts/test", headers=AUTH)
        page = client.get("/status").text
    assert response.status_code == 502
    assert response.json()["sent"] is False and response.json()["error"] == "webhook answered HTTP 500"
    assert response.json()["format"] == "discord"
    assert DISCORD not in response.text and "t" * 40 not in response.text
    assert json.loads(hook.requests[0].content)["content"].startswith("**Called It: test alert**")
    assert "Last test: Fri Dec 18, 1:00 AM EST, not delivered" in page


def test_a_delivered_alert_is_remembered_for_the_status_page(db, clock) -> None:
    hook = Hook()
    with db() as session:
        empty = alerts.alerts_overview(session, Settings(_env_file=None))
    assert (empty.configured, empty.last_sent_at, empty.last_sent_job, empty.last_test_at) == (False, None, None, None)
    fail(db, "settle_daily", T0)
    fail(db, "settle_daily", T0 + timedelta(minutes=15))
    clock.now = T0 + timedelta(minutes=16)
    check(db, clock, hook)
    with db() as session:
        overview = alerts.alerts_overview(session, Settings(_env_file=None, alert_webhook_url=NTFY))
    assert (overview.configured, overview.last_sent_job, overview.last_sent_at) == (True, "settle_daily", clock.now)


def test_status_page_names_the_last_alert(admin_app) -> None:
    failure = JobFailure(job="roll_slate", run_id=1, consecutive_failures=2, error=None, last_failed_at=T0,
                         failing_since=T0, last_success_at=None)
    with admin_app(alert_webhook_url=NTFY) as client:
        with client.app.state.session_factory() as session, session.begin():
            alerts.record_sent(session, failure, T0 - timedelta(minutes=20))
        page = client.get("/status").text
        body = client.get("/status.json").json()
    assert "Last alert: <code>roll_slate</code>, Fri Dec 18, 12:40 AM EST" in page
    assert body["alerts"]["last_sent_job"] == "roll_slate" and body["alerts"]["last_sent_at"] == "2026-12-18T05:40:00Z"

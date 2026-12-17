"""T16 public `/status` page (OPS-2, SPEC §6.1) and `/status.json`: last success per data source and station, the
Nebius models and the Linq webhook; every job's last success and failure streak (never its error text); the Linq
sandbox expiry; the contact count `X / 70` with 25 reserved; today's weighted Open-Meteo calls and Nebius spend; the
S0 settlement check without numbers; no login, nothing phone-shaped, 503 when the database is gone."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.channels.formatting import ago_label
from app.channels.web import NAV
from app.config import Settings
from app.data.freshness import FetchState, record_openmeteo_call, save_state
from app.db import session_scope
from app.jobs.scheduler import record_finish
from app.main import create_app
from app.models import Forecast, Score, Settlement, WebhookEvent
from app.ops import status
from app.services.players import contact_counts
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock

NOW = utc(2026, 12, 18, 15, 0)  # Fri Dec 18, 10:00 AM EST
BANNED = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)
PHONE = (re.compile(r"\+1\d{10}"), re.compile(r"(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"))
MODELS = "meta-llama/Llama-3.3-70B-Instruct|Llama 3.3 70B,Qwen/Qwen3-32B|Qwen3 32B"


@pytest.fixture
def make_client(tmp_path: Path, clean_env, empty_changelog: Path):
    def build(**settings) -> TestClient:
        config = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'status.db').as_posix()}",
                          **settings)
        return TestClient(create_app(config, changelog_path=empty_changelog, clock=FakeClock(NOW)))

    return build


@pytest.fixture
def client(make_client) -> Iterator[TestClient]:
    with make_client() as test_client:
        yield test_client


def write(client: TestClient):
    return session_scope(client.app.state.session_factory)


def text_of(html: str) -> str:
    """The page's main content as plain text (tags dropped, whitespace collapsed)."""
    main = html.split("<main>", 1)[1].split("</main>", 1)[0]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", main)).replace(" ,", ",").replace(" .", ".").replace(" ;", ";")


# =========================================================================================================== page
def test_status_page_loads_without_login_and_looks_like_the_site(client: TestClient) -> None:
    response = client.get("/status")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert "set-cookie" not in response.headers
    html = response.text
    for href, _label in NAV:
        assert f'href="{href}"' in html
    assert "https://creativecommons.org/licenses/by/4.0/" in html and "/static/site.css" in html
    for heading in ("Data sources", "Background jobs", "Text line", "Usage today", "Settlement check"):
        assert f"<h2>{heading}</h2>" in html
    assert not BANNED.search(html)
    page = text_of(html)
    assert "Checked: Fri Dec 18, 10:00 AM EST" in page
    assert "Background jobs: switched off on this server" in page
    assert "Failure alerts: not set up yet." in page


def test_every_page_links_to_status_in_the_footer(client: TestClient) -> None:
    for path in ("/", "/live", "/about", "/changelog", "/proof", "/status"):
        assert '<a href="/status">Status</a>' in client.get(path).text, path


def test_empty_database_explains_each_source(client: TestClient) -> None:
    page = text_of(client.get("/status").text)
    assert "Open-Meteo forecast (NBM) Not fetched yet" in page
    assert "Open-Meteo ensemble: ECMWF IFS, 51 members Not fetched yet" in page
    assert "IEM: official NWS climate reports (CLI) Not checked yet" in page
    assert "NOAA ACIS (backup when a climate report is late) Not needed so far" in page
    assert "Nebius AI forecasters Not running yet" in page
    assert "Linq text webhooks No texts received yet" in page
    assert "No settlement check has been set up yet." in page
    assert "IEM: NBM text guidance" not in page  # listed only once it has a record


# ======================================================================================================= sources
def test_sources_show_last_success_per_station(client: TestClient) -> None:
    with write(client) as session:
        save_state(session, FetchState("nbm", "KNYC", NOW - timedelta(minutes=12), 11, model="ncep_nbm_conus",
                                       run_utc=utc(2026, 12, 18, 12)), NOW)
        save_state(session, FetchState("nbm", "KMDW", NOW - timedelta(hours=3), 12, model="gfs_seamless"), NOW)
        save_state(session, FetchState("ens_ECMWF", "KNYC", NOW - timedelta(minutes=50), 13, model="ecmwf_ifs025",
                                       run_utc=utc(2026, 12, 18, 0), members=51), NOW)
        save_state(session, FetchState("iem_cli", "KNYC", utc(2026, 12, 18, 6, 30), 14), NOW)
        save_state(session, FetchState("iem_nbs", "KNYC,KMDW", NOW - timedelta(days=2), 15), NOW)
    page = text_of(client.get("/status").text)
    assert ("Open-Meteo forecast (NBM) KMDW Fri Dec 18, 7:00 AM EST (3 h ago; fallback model gfs_seamless) "
            "KNYC Fri Dec 18, 9:48 AM EST (12 min ago; run 12Z)") in page
    assert "ECMWF IFS, 51 members KNYC Fri Dec 18, 9:10 AM EST (50 min ago; cycle 00Z, 51 members)" in page
    assert "NOAA GEFS, 31 members Not fetched yet" in page
    assert "IEM: official NWS climate reports (CLI) KNYC Fri Dec 18, 1:30 AM EST (8 h ago)" in page
    assert "IEM: NBM text guidance (Blind Replay data) KNYC, KMDW Wed Dec 16, 10:00 AM EST (2 days ago)" in page

    body = client.get("/status.json").json()
    nbm = next(row for row in body["sources"] if row["source"] == "nbm")
    assert nbm["last_success"] == [
        {"where": "KMDW", "at": "2026-12-18T12:00:00Z", "detail": "fallback model gfs_seamless"},
        {"where": "KNYC", "at": "2026-12-18T14:48:00Z", "detail": "run 12Z"},
    ]


def test_nebius_rows_show_each_models_last_valid_answer(make_client) -> None:
    with make_client(nebius_models=MODELS) as client:
        with write(client) as session:
            question = add_question(session)
            add_model_snapshot(session, question, "meta-llama/Llama-3.3-70B-Instruct", 0.31, NOW - timedelta(hours=2))
            add_model_snapshot(session, question, "meta-llama/Llama-3.3-70B-Instruct", 0.33, NOW - timedelta(minutes=20))
            add_model_snapshot(session, question, "Qwen/Qwen3-32B", None, NOW - timedelta(minutes=5))  # no forecast
        page = text_of(client.get("/status").text)
    assert "Nebius AI forecasters Llama 3.3 70B Fri Dec 18, 9:40 AM EST (20 min ago)" in page
    assert "Qwen3 32B" not in page  # its only answer was "no forecast"
    assert "0.33" not in page and "33%" not in page


def test_linq_webhook_row_shows_the_last_processed_event(client: TestClient) -> None:
    with write(client) as session:
        session.add(WebhookEvent(webhook_id="w1", event_type="message.received", received_at=NOW - timedelta(minutes=3),
                                 status="done", payload={}))
        session.add(WebhookEvent(webhook_id="w2", event_type="message.received", received_at=NOW, status="pending",
                                 payload={}))
    page = text_of(client.get("/status").text)
    assert "Linq text webhooks text line Fri Dec 18, 9:57 AM EST (3 min ago)" in page


# ========================================================================================================== jobs
def test_jobs_show_state_interval_and_last_success_but_never_error_text(client: TestClient) -> None:
    factory = client.app.state.session_factory
    record_finish(factory, None, "roll_slate", NOW - timedelta(minutes=4), NOW - timedelta(minutes=4), None)
    record_finish(factory, None, "settle_daily", NOW - timedelta(minutes=60), NOW - timedelta(minutes=59), None)
    for minutes in (45, 30):
        record_finish(factory, None, "settle_daily", NOW - timedelta(minutes=minutes),
                      NOW - timedelta(minutes=minutes - 1), "RuntimeError: IEM said 502 for https://example.invalid/x")
    record_finish(factory, None, "flush_held_messages", NOW - timedelta(minutes=2), NOW - timedelta(minutes=2),
                  "SettlementTextsFailed: transport down")
    html = client.get("/status").text
    page = text_of(html)
    assert ("roll_slate Opens and closes questions on time every 5 min Fri Dec 18, 9:56 AM EST (4 min ago) OK"
            in page)
    assert ("settle_daily Settles daily highs from official reports every 15 min Fri Dec 18, 9:01 AM EST (59 min ago) "
            "Failed 2 times in a row") in page
    assert "flush_held_messages Sends results held during quiet hours every 5 min None yet Failed last run" in page
    assert "lease_heartbeat Keeps exactly one server in charge of the jobs every 30 s None yet Not run yet" in page
    assert "alerts_check Alerts the team when a job keeps failing every 5 min" in page
    assert 'class="state state-bad"' in html and 'class="state state-ok"' in html
    assert "IEM said" not in html and "transport down" not in html and "example.invalid" not in html


def test_job_state_and_interval_labels() -> None:
    summary = status.JobSummary("x", last_run_at=None, last_ok=None, last_success_at=None, consecutive_failures=0)
    assert status.job_state(summary) == ("wait", "Not run yet")
    running = status.JobSummary("x", last_run_at=NOW, last_ok=None, last_success_at=None, consecutive_failures=0)
    assert status.job_state(running) == ("wait", "Running its first run")
    assert status.every_label(timedelta(seconds=30)) == "every 30 s"
    assert status.every_label(timedelta(minutes=20)) == "every 20 min"
    assert status.every_label(timedelta(minutes=90)) == "every 90 min"
    assert status.every_label(timedelta(hours=2)) == "every 2 h"
    assert status.every_label(None) == "—"


def test_ago_labels() -> None:
    assert ago_label(NOW, NOW) == "just now" and ago_label(NOW + timedelta(minutes=5), NOW) == "just now"
    assert ago_label(NOW - timedelta(seconds=59), NOW) == "just now"
    assert ago_label(NOW - timedelta(minutes=1), NOW) == "1 min ago"
    assert ago_label(NOW - timedelta(minutes=59), NOW) == "59 min ago"
    assert ago_label(NOW - timedelta(hours=47), NOW) == "47 h ago"
    assert ago_label(NOW - timedelta(days=3), NOW) == "3 days ago"


# ===================================================================================================== text line
@pytest.mark.parametrize(
    ("raw", "at", "covers"),
    [
        ("2026-12-24T03:00:00Z", utc(2026, 12, 24, 3), True),
        ("2026-12-23T23:59:00+00:00", utc(2026, 12, 23, 23, 59), True),
        ("2026-12-23T18:00:00-05:00", utc(2026, 12, 23, 23), False),
        ("2026-12-22T12:00:00", utc(2026, 12, 22, 12), False),  # no offset → UTC
        ("2026-12-24", utc(2026, 12, 24, 23, 59), True),  # a bare date → end of that UTC day
    ],
)
def test_linq_expiry_parsing(raw: str, at, covers: bool) -> None:
    expiry = status.linq_expiry(Settings(_env_file=None, linq_sandbox_expires_at=raw))
    assert (expiry.configured, expiry.at, expiry.covers_judging) == (True, at, covers)


def test_linq_expiry_unset_or_unreadable() -> None:
    assert status.linq_expiry(Settings(_env_file=None)) == status.LinqExpiry(False, None, None)
    assert status.linq_expiry(Settings(_env_file=None, linq_sandbox_expires_at="next week")) == \
        status.LinqExpiry(True, None, None)


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("2026-12-24T03:00:00Z", "expires: Wed Dec 23, 10:00 PM EST, after judging ends (Dec 23, 11:59 PM UTC)"),
        ("2026-12-21T12:00:00Z", "expires: Mon Dec 21, 7:00 AM EST, before judging ends (Dec 23, 11:59 PM UTC)"),
        ("soon", "expires: set, but not a readable date"),
        (None, "expires: not set yet"),
    ],
)
def test_linq_expiry_on_the_page(make_client, raw: str | None, shown: str) -> None:
    with make_client(linq_sandbox_expires_at=raw) as client:
        page = text_of(client.get("/status").text)
    assert f"Text number (Linq sandbox) {shown}" in page


def _sms(session, *, tester: bool = False, state: str = "active", n: int) -> None:
    for i in range(n):
        player = add_player(session, channel="sms", tester=tester)
        player.status = state
        player.linq_chat_id = f"chat-{tester}-{state}-{i}-" + "c" * 12
        player.phone_hash = f"{i:02d}" + "f" * 62


def test_contact_count_against_the_public_cap(make_client) -> None:
    with make_client(public_player_cap=70) as client:
        with write(client) as session:
            _sms(session, n=3)
            _sms(session, state="stopped", n=1)  # a STOPped player still used a contact
            _sms(session, tester=True, n=2)
            _sms(session, state="capped", n=1)
            add_player(session, channel="web", token="web-token-0001")  # web players aren't contacts
            add_player(session, channel="web", tester=True)
            counts = contact_counts(session, 70)
        html = client.get("/status").text
        body = client.get("/status.json").json()
    assert (counts.public, counts.testers, counts.capped, counts.cap) == (4, 2, 1, 70)
    page = text_of(html)
    assert ("Players by text: 4 / 70 public places used; 25 more are reserved for judges and testers (2 used); "
            "1 sent to the web round after the line filled.") in page
    assert body["contacts"] == {"public": 4, "cap": 70, "testers": 2, "reserved": 25, "capped": 1}
    for text in (html, str(body)):  # no chat ids, hashes or anything phone-shaped
        assert "chat-" not in text and "f" * 62 not in text
        assert not any(pattern.search(text) for pattern in PHONE)


# ========================================================================================================= usage
def test_usage_today_counts_open_meteo_weight_and_nebius_spend(make_client) -> None:
    with make_client(nebius_daily_spend_limit_usd=3.0) as client:
        with write(client) as session:
            record_openmeteo_call(session, NOW - timedelta(hours=1), 1.0, "forecast")
            record_openmeteo_call(session, NOW - timedelta(minutes=30), 8.2, "ensemble")
            record_openmeteo_call(session, NOW - timedelta(days=1), 8.2, "ensemble")  # yesterday (UTC)
            question = add_question(session)
            for p, cost, at in ((0.4, 0.0123, NOW - timedelta(hours=1)), (None, 0.004, NOW - timedelta(minutes=5)),
                                (0.5, None, NOW - timedelta(minutes=1)), (0.6, 1.5, NOW - timedelta(days=1))):
                add_model_snapshot(session, question, "m", p, at).cost_usd = cost
        page = text_of(client.get("/status").text)
        body = client.get("/status.json").json()
    assert "UTC day 2026-12-18." in page
    assert "Open-Meteo: 2 calls, 9.2 weighted, of about 10,000 free per day." in page
    assert "Nebius AI: 3 calls, $0.02 of the $3.00 daily limit." in page
    assert body["usage"] == {"day_utc": "2026-12-18",
                             "openmeteo": {"calls": 2, "weight": 9.2, "free_per_day": 10000},
                             "nebius": {"calls": 3, "spend_usd": 0.0163, "limit_usd": 3.0}}


def test_usage_says_one_call_not_one_calls(client: TestClient) -> None:
    with write(client) as session:
        record_openmeteo_call(session, NOW, 1.0, "forecast")
        add_model_snapshot(session, add_question(session), "m", 0.4, NOW).cost_usd = 0.001
    page = text_of(client.get("/status").text)
    assert "Open-Meteo: 1 call, 1.0 weighted" in page and "Nebius AI: 1 call, $0.00 of the $5.00 daily limit." in page


# ============================================================================================================ S0
def _s0(session, *, target: date, settled: bool, scored: bool = True, source: str = "iem_cli") -> None:
    question = add_question(session, code="S0", target=target, status="settled" if settled else "closed",
                            shadow=True, band="shadow", threshold=44,
                            opens_at=utc(2026, 12, 17, 15), deadline=utc(2026, 12, 17, 15))
    snapshot = add_snapshot(session, question, utc(2026, 12, 17, 15), p_ref=0.4268, k=29)
    tester = add_player(session, tester=True)
    forecast = Forecast(player_id=tester.id, question_id=question.id, p=0.6, locked_at=utc(2026, 12, 17, 15),
                        channel="web", origin="admin_shadow", snapshot_id=snapshot.id)
    session.add(forecast)
    session.flush()
    if settled:
        session.add(Settlement(question_id=question.id, observed_f=47.0, outcome=1, source=source,
                               product_id="202612180611-KOKX-CDUS41-CLINYC", product_ts_utc=utc(2026, 12, 18, 6, 11),
                               settled_at=utc(2026, 12, 18, 6, 15)))
        if scored:
            session.add(Score(forecast_id=forecast.id, brier=0.16, brier_ref=0.3283, brier_raw=0.4,
                              edge=0.1683, brier_models={}))


def test_settlement_check_shows_progress_without_numbers(client: TestClient) -> None:
    with write(client) as session:
        _s0(session, target=date(2026, 12, 17), settled=True)
        _s0(session, target=date(2026, 12, 18), settled=False)
    html = client.get("/status").text
    page = text_of(html)
    assert ("KNYC daily high, Fri Dec 18, 2026: Waiting for the official reading, expected around "
            "Sat Dec 19, 1:15 AM EST; tester forecasts scored: 0 of 1.") in page
    assert ("KNYC daily high, Thu Dec 17, 2026: Settled Fri Dec 18, 1:15 AM EST from the official NWS climate "
            "report; tester forecasts scored: 1 of 1.") in page
    assert page.index("Fri Dec 18, 2026: Waiting") < page.index("Thu Dec 17, 2026: Settled")  # newest first
    for number in ("60%", "0.6", "43%", "0.4268", "29 of 82", "47", "0.16", "44°F", "≥ 44"):
        assert number not in page, number
    body = client.get("/status.json").json()
    assert body["shadow"][1] == {"station": "KNYC", "target_date": "2026-12-17", "state": "settled",
                                 "expected_at": "2026-12-18T06:15:00Z", "settled_at": "2026-12-18T06:15:00Z",
                                 "source": "the official NWS climate report", "testers_scored": 1,
                                 "testers_total": 1}


def test_settlement_check_labels_the_acis_backup(client: TestClient) -> None:
    with write(client) as session:
        _s0(session, target=date(2026, 12, 17), settled=True, scored=False, source="acis")
    page = text_of(client.get("/status").text)
    assert "Settled Fri Dec 18, 1:15 AM EST from NOAA ACIS (backup); tester forecasts scored: 0 of 1." in page


# ========================================================================================================== json
def test_status_json_has_every_section_and_no_secrets(make_client) -> None:
    admin = "adm-" + "k3" * 16
    hook = "https://ntfy.example.test/called-it-" + "w" * 12
    with make_client(admin_token=admin, alert_webhook_url=hook, linq_sandbox_expires_at="2026-12-24T03:00:00Z",
                     nebius_models=MODELS) as client:
        html = client.get("/status").text
        body = client.get("/status.json").json()
    assert set(body) == {"ok", "now", "scheduler", "jobs", "sources", "linq", "contacts", "usage", "alerts", "shadow"}
    assert body["ok"] is True and body["now"] == "2026-12-18T15:00:00Z"
    assert body["linq"] == {"expires_at": "2026-12-24T03:00:00Z", "configured": True, "covers_judging": True}
    assert body["alerts"]["configured"] is True and body["alerts"]["last_sent_at"] is None
    assert [row["source"] for row in body["sources"]][-2:] == ["nebius", "linq_webhook"]
    for text in (html, str(body)):
        assert admin not in text and hook not in text and "w" * 12 not in text


# =========================================================================================================== 503
def test_status_page_503_when_the_database_is_gone(client: TestClient, tmp_path: Path) -> None:
    from app.db import make_engine, make_session_factory

    state = client.app.state
    healthy = state.session_factory
    broken = make_engine(f"sqlite:///{(tmp_path / 'missing-dir' / 'x.db').as_posix()}")
    state.session_factory = make_session_factory(broken)
    try:
        response = client.get("/status")
    finally:
        state.session_factory = healthy
        broken.dispose()
    assert response.status_code == 503
    assert "Status is unavailable right now" in response.text and "Blind Replay keeps working" in response.text
    assert "<h2>Background jobs</h2>" not in response.text

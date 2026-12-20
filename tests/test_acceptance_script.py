"""`scripts/acceptance.py` (T22): passes against the real app (in-process, real changelog, a text line configured, a
webhook secret set) and fails each check for the reason it exists. Nothing leaves the process."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.changelog import CHANGELOG_PATH
from app.main import create_app
from tests.linq_bot_fakes import FakeLinq, make_settings
from tests.linq_fakes import LINE, fake_phone
from tests.test_blind_routes import NOW, seed_open_questions

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("acceptance", REPO / "scripts" / "acceptance.py")
assert _spec and _spec.loader
acc = importlib.util.module_from_spec(_spec)
sys.modules["acceptance"] = acc
_spec.loader.exec_module(acc)


@pytest.fixture
def site(tmp_path: Path, clean_env):
    settings = make_settings(tmp_path, linq_phone_number=LINE)
    app = create_app(settings, changelog_path=CHANGELOG_PATH, clock=lambda: NOW, linq_client=FakeLinq())
    with TestClient(app) as client:
        yield app, client


def by_name(checks) -> dict[str, object]:
    return {c.name: c for c in checks}


def test_the_app_passes_every_check_with_open_questions_and_a_text_line(site) -> None:
    app, client = site
    seed_open_questions(app)  # open questions with snapshots, model picks and a crowd: still blind for a visitor
    checks = acc.run_checks(client, max_seconds=30)
    failed = [str(c) for c in checks if not c.ok]
    assert failed == []
    names = {c.name for c in checks}
    assert {"page /", "page /live", "/version", "banner /", "banner /live", "blind /live (no cookie)",
            "blind /api/turns", "no phone numbers", "webhook unsigned", "webhook bad signature",
            "changelog versions", "attribution /about"} <= names
    assert "advertised text line is allowed" in by_name(checks)["no phone numbers"].detail
    with app.state.session_factory() as session:  # the refused webhooks stored nothing
        from app.models import WebhookEvent

        assert session.query(WebhookEvent).count() == 0


def test_the_webhook_check_needs_401_also_when_no_secret_is_set(tmp_path: Path, clean_env) -> None:
    settings = make_settings(tmp_path, linq_webhook_secret=None)
    with TestClient(create_app(settings, changelog_path=CHANGELOG_PATH, linq_client=FakeLinq())) as client:
        assert all(c.ok for c in acc.check_webhook(client))


def page(path: str, text: str, status: int = 200, seconds: float = 0.1):
    return acc.Page(path, status, seconds, text)


def test_slow_or_failing_pages_fail() -> None:
    checks = acc.check_pages({"/": page("/", "", 200, 3.5), "/me": page("/me", "", 500), "/about": page("/about", "")},
                             max_seconds=3.0)
    assert [c.ok for c in checks] == [False, False, True]


def test_timing_uses_the_injected_clock(site) -> None:
    _, client = site
    ticks = iter(range(0, 100, 5))
    assert acc.fetch(client, "/about", clock=lambda: next(ticks)).seconds == 5


def test_a_reveal_or_hidden_json_field_fails_the_blind_check() -> None:
    reveal = ('<section class="card replay-card live-reveal"><tr><th scope="row">Baseline <span class="muted">'
              '(NBM-centered)</span></th><td>43%</td></tr><th scope="row">Raw sims <span class="muted">(29 of 82)'
              '</span></th><th scope="row">Crowd <span class="muted">(n=4)</span></th>')
    pages = {"/live": page("/live", reveal), "/api/turns": page("/api/turns", '{"turns": [{"p_ref": 0.43}]}'),
             "/status.json": page("/status.json", "not json")}
    checks = by_name(acc.check_blind(pages))
    assert not checks["blind /live (no cookie)"].ok
    assert all(label in checks["blind /live (no cookie)"].detail
               for label in ("reveal card", "raw-sims row", "crowd row", "baseline row"))
    assert not checks["blind /api/turns"].ok and "turns[0].p_ref" in checks["blind /api/turns"].detail
    assert not checks["blind /status.json"].ok
    pre_lock = '<p class="muted small">Then you see the NBM-centered baseline, the physics simulations and the crowd.</p>'
    assert all(c.ok for c in acc.check_blind({"/live": page("/live", pre_lock),
                                              "/api/turns": page("/api/turns", '{"turns": [], "senders": {}}'),
                                              "/status.json": page("/status.json", '{"ok": true}')}))


def test_phone_numbers_fail_except_the_advertised_line_and_banned_words_fail() -> None:
    line = fake_phone(0)
    other = fake_phone(7)
    shown = f"({line[2:5]}) {line[5:8]}-{line[8:]}"
    about = ("Open-Meteo CC BY 4.0 https://creativecommons.org/licenses/by/4.0/ NOAA NWS "
             "Iowa Environmental Mesonet")
    ok_pages = {"/": page("/", f'<a href="sms:{line}&body=PLAY">{shown}</a>'), "/about": page("/about", about)}
    assert all(c.ok for c in acc.check_privacy_and_copy(ok_pages))
    bad_pages = {**ok_pages, "/proof": page("/proof", f"from {other} · the odds"), "/about": page("/about", "About")}
    checks = by_name(acc.check_privacy_and_copy(bad_pages))
    assert not checks["no phone numbers"].ok and "/proof (1)" in checks["no phone numbers"].detail
    assert other not in str(checks["no phone numbers"])
    assert not checks["forecasting language"].ok
    assert not checks["attribution /about"].ok
    no_line = {"/": page("/", shown), "/about": page("/about", about)}  # a number without its sms: link isn't the line
    assert not by_name(acc.check_privacy_and_copy(no_line))["no phone numbers"].ok


def test_changelog_needs_every_version_heading() -> None:
    text = '<h2 style="margin-top:0"><a href="https://x/tree/v2">v2</a></h2><h2>v1</h2><p>v3 is coming</p>'
    assert not acc.check_changelog({"/changelog": page("/changelog", text)}, ["v1", "v2", "v3"])[0].ok
    assert acc.check_changelog({"/changelog": page("/changelog", text)}, ["v1", "v2"])[0].ok


def test_version_and_health_shapes() -> None:
    good = {"/version": page("/version", '{"sha": "abc", "version": "v3", "started_at": "2026-12-19T00:00:00+00:00"}'),
            "/healthz": page("/healthz", '{"ok": true, "db": "ok"}')}
    assert all(c.ok for c in acc.check_version(good))
    bad = {"/version": page("/version", '{"sha": "", "version": "v3"}'), "/healthz": page("/healthz", '{"ok": false}')}
    assert not any(c.ok for c in acc.check_version(bad))


def test_a_webhook_that_accepts_unsigned_posts_fails() -> None:
    accepting = httpx.Client(base_url="https://site.invalid",
                             transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True})))
    assert not any(c.ok for c in acc.check_webhook(accepting))


def test_main_exit_codes(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    real_client = httpx.Client

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(acc.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(unreachable), **kw))
    assert acc.main(["--base-url", "https://site.invalid"]) == 2
    assert "unreachable" in capsys.readouterr().err
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setattr(acc, "default_base_url", lambda: None)
    assert acc.main([]) == 2


def test_default_base_url_reads_only_that_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    (tmp_path / ".env").write_text("ADMIN_TOKEN=x\nPUBLIC_BASE_URL='https://called-it.example'\n", encoding="utf-8")
    assert acc.default_base_url(tmp_path) == "https://called-it.example"
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://from-env.example")
    assert acc.default_base_url(tmp_path) == "https://from-env.example"

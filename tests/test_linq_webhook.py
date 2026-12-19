"""T12 webhook security and plumbing (SPEC §6.2 steps 1–3; LINQ-4, D-030): Standard Webhooks signatures (valid, bad,
stale, future, tampered, missing, several entries, secret from env or `app_kv`), dedupe, 200 without waiting for Linq,
sanitized storage, and `POST /admin/linq/ensure-webhook` (create + store the creation-only secret, reuse, warnings,
never touching other subscriptions, never returning a secret)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.channels.linq import webhooks
from app.models import AppKV
from tests.linq_bot_fakes import (
    NOW,
    OTHER_SECRET,
    SECRET,
    FakeLinq,
    events,
    make_client,
    post_event,
    seed_round,
    text_event,
)
from tests.linq_fakes import LINE, SENDER, raw_body, signed_headers, spike_linq
from tests.weather_fakes import FakeClock

ADMIN = "admin-" + "token-" + "for-tests"
AUTH = {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
def fake() -> FakeLinq:
    return FakeLinq()


@pytest.fixture
def client(tmp_path, clean_env, clock, fake):
    with make_client(tmp_path, clock, fake, admin_token=ADMIN) as test_client:
        yield test_client


# ================================================================================================ signatures
def test_signer_matches_the_t11_reference_signer() -> None:
    body = b'{"event_id":"e1"}'
    ours = webhooks.sign(SECRET, "msg_1", "1766000000", body)
    assert "v1," + ours == spike_linq.standard_webhook_signature(SECRET, "msg_1", 1766000000, body)


def test_valid_signature_is_accepted_and_answered_at_once(client, fake) -> None:
    seed_round(client)
    response = post_event(client, text_event("PLAY"))
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert len(events(client)) == 1 and len(fake.sends) == 1


@pytest.mark.parametrize("offset", [-301, 301, -3600])
def test_stale_or_future_timestamps_are_refused(client, fake, offset) -> None:
    response = post_event(client, text_event("PLAY"), offset_s=offset)
    assert response.status_code == 401 and events(client) == [] and fake.calls == []


@pytest.mark.parametrize("offset", [-300, 300, 0])
def test_timestamps_within_five_minutes_pass(client, offset) -> None:
    assert post_event(client, text_event("PLAY"), offset_s=offset).status_code == 200


def test_wrong_secret_tampered_body_and_missing_headers_are_refused(client, fake) -> None:
    payload = text_event("PLAY")
    assert post_event(client, payload, secret=OTHER_SECRET).status_code == 401
    tampered = raw_body(payload).replace(b'"PLAY"', b'"STOP"')
    assert post_event(client, payload, body=tampered).status_code == 401
    bare = client.post("/webhooks/linq", content=raw_body(payload), headers={"content-type": "application/json"})
    assert bare.status_code == 401
    good = signed_headers(SECRET, raw_body(payload), msg_id="wh-1", timestamp=int(NOW.timestamp()))
    for drop in ("webhook-id", "webhook-timestamp", "webhook-signature"):
        headers = {k: v for k, v in good.items() if k != drop}
        assert client.post("/webhooks/linq", content=raw_body(payload), headers=headers).status_code == 401
    wrong_id = {**good, "webhook-id": "wh-2"}  # the id is part of the signed content
    assert client.post("/webhooks/linq", content=raw_body(payload), headers=wrong_id).status_code == 401
    assert events(client) == [] and fake.calls == []


def test_any_matching_entry_in_a_multi_signature_header_passes(client) -> None:
    payload = text_event("PLAY")
    body = raw_body(payload)
    stamp = int(NOW.timestamp())
    good = signed_headers(SECRET, body, msg_id="wh-m", timestamp=stamp)
    other = signed_headers(OTHER_SECRET, body, msg_id="wh-m", timestamp=stamp)["webhook-signature"]
    headers = {**good, "webhook-signature": f"v1a,ignored {other} {good['webhook-signature']}"}
    assert client.post("/webhooks/linq", content=body, headers=headers).status_code == 200


def test_signature_over_the_raw_bytes_not_reserialized_json(client) -> None:
    payload = text_event("PLAY")
    spaced = b"{ " + raw_body(payload)[1:]  # same JSON, different bytes
    headers = signed_headers(SECRET, spaced, msg_id="wh-raw", timestamp=int(NOW.timestamp()))
    assert client.post("/webhooks/linq", content=spaced, headers=headers).status_code == 200


def test_no_secret_configured_refuses_everything(tmp_path, clean_env, clock) -> None:
    with make_client(tmp_path, clock, FakeLinq(), linq_webhook_secret=None) as client:
        assert post_event(client, text_event("PLAY")).status_code == 401


def test_secret_stored_by_ensure_webhook_verifies_without_the_env_var(tmp_path, clean_env, clock) -> None:
    with make_client(tmp_path, clock, FakeLinq(), linq_webhook_secret=None) as client:
        with client.app.state.session_factory() as session:
            session.add(AppKV(key=webhooks.KV_WEBHOOK, value={"signing_secret": OTHER_SECRET, "subscription_id": "s"},
                              updated_at=NOW))
            session.commit()
        assert post_event(client, text_event("PLAY"), secret=OTHER_SECRET).status_code == 200
        assert post_event(client, text_event("PLAY"), secret=SECRET).status_code == 401


def test_body_that_is_not_a_json_object_is_rejected_after_verification(client) -> None:
    body = b"[1, 2, 3]"
    headers = signed_headers(SECRET, body, msg_id="wh-list", timestamp=int(NOW.timestamp()))
    assert client.post("/webhooks/linq", content=body, headers=headers).status_code == 400


def test_version_query_parameter_is_accepted_and_ignored(client) -> None:
    payload = text_event("PLAY")
    body = raw_body(payload)
    headers = signed_headers(SECRET, body, msg_id="wh-q", timestamp=int(NOW.timestamp()))
    assert client.post("/webhooks/linq", content=body, headers=headers).status_code == 200
    payload2 = text_event("HELP")
    body2 = raw_body(payload2)
    headers2 = signed_headers(SECRET, body2, msg_id="wh-q2", timestamp=int(NOW.timestamp()))
    assert client.post("/webhooks/linq?version=2099-01-01", content=body2, headers=headers2).status_code == 200


def test_response_comes_back_even_when_processing_would_fail(client, fake, monkeypatch) -> None:
    """The 200 never depends on the bot: a crash in processing leaves the event `error` for the sweep."""
    seed_round(client)

    async def boom(*args, **kwargs):
        raise RuntimeError("linq is down")

    monkeypatch.setattr(fake, "send_message", boom)
    response = post_event(client, text_event("PLAY"))
    assert response.status_code == 200
    [event] = events(client)
    assert event.status == "error" and "linq is down" in event.error


# ================================================================================================ sanitizing
def test_sanitize_hashes_handles_drops_display_names_and_scrubs_text() -> None:
    from tests.linq_fakes import fake_phone

    spaced = " ".join((fake_phone(87)[2:5], fake_phone(87)[5:8], fake_phone(87)[8:]))  # built at runtime
    payload = {"data": {"chat": {"id": "chat-1", "display_name": SENDER, "owner_handle": {"handle": LINE}},
                        "sender_handle": {"handle": SENDER}, "id": "8f392755-6865-4b18-880a-227f9d8b458f",
                        "parts": [{"type": "text", "value": f"call me at {spaced} or a@b.co, 65"}],
                        "from": SENDER, "created_at": "2026-12-18T15:00:00Z", "list": [SENDER]}}
    clean = webhooks.sanitize(payload, lambda handle: "h" * 64)
    assert "display_name" not in clean["data"]["chat"]
    assert clean["data"]["sender_handle"]["handle"] == "h" * 64 == clean["data"]["chat"]["owner_handle"]["handle"]
    assert clean["data"]["from"] == "h" * 64 and clean["data"]["list"] == ["h" * 64]
    assert clean["data"]["parts"][0]["value"] == "call me at <number> or <email>, 65"
    assert clean["data"]["id"] == "8f392755-6865-4b18-880a-227f9d8b458f"  # ids survive
    assert clean["data"]["created_at"] == "2026-12-18T15:00:00Z"
    assert spike_linq.phone_free(clean)


def test_without_a_salt_handles_are_replaced_not_stored(tmp_path, clean_env, clock) -> None:
    with make_client(tmp_path, clock, FakeLinq(), phone_hash_salt=None) as client:
        seed_round(client)
        post_event(client, text_event("PLAY"))
        [event] = events(client)
        assert event.payload["data"]["sender_handle"]["handle"] == "<handle>"
        assert spike_linq.phone_free(event.payload)


# ============================================================================================ ensure-webhook
def test_ensure_webhook_needs_admin_https_base_url_and_a_key(tmp_path, clean_env, clock) -> None:
    with make_client(tmp_path, clock, FakeLinq(), admin_token=ADMIN) as client:
        assert client.post("/admin/linq/ensure-webhook").status_code == 401
    with make_client(tmp_path, clock, FakeLinq(), admin_token=ADMIN, public_base_url="http://plain.example") as c:
        assert c.post("/admin/linq/ensure-webhook", headers=AUTH).status_code == 409
    from fastapi.testclient import TestClient

    from app.main import create_app
    from tests.linq_bot_fakes import make_settings

    changelog = tmp_path / "cl.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    app = create_app(make_settings(tmp_path, admin_token=ADMIN), changelog_path=changelog, clock=clock)
    with TestClient(app) as c:  # no LINQ_API_KEY → no client
        response = c.post("/admin/linq/ensure-webhook", headers=AUTH)
        assert response.status_code == 409 and "LINQ_API_KEY" in response.text


def test_ensure_webhook_creates_once_and_stores_the_secret_without_returning_it(client, fake) -> None:
    from tests.linq_fakes import load_linq

    fake.subscriptions = [load_linq("webhook_subscriptions_list")["subscriptions"][0]]  # Linq's own one
    response = client.post("/admin/linq/ensure-webhook", headers=AUTH)
    body = response.json()
    assert response.status_code == 200 and body["created"] is True and body["secret"] == "app_kv"
    assert body["target_url"] == "https://called-it.example/webhooks/linq?version=2026-02-03"
    assert fake.calls[-1] == ("create", body["target_url"],
                              ["message.received", "message.failed", "message.delivered"])
    assert fake.created_secret not in response.text and "whsec_" not in response.text
    with client.app.state.session_factory() as session:
        stored = session.get(AppKV, webhooks.KV_WEBHOOK).value
    assert stored["signing_secret"] == fake.created_secret and stored["subscription_id"] == "sub-new"
    # Second call: reuses ours, creates nothing, still never returns the secret.
    again = client.post("/admin/linq/ensure-webhook", headers=AUTH).json()
    assert again["created"] is False and again["secret"] == "app_kv" and "warning" not in again
    assert [c[0] for c in fake.calls].count("create") == 1
    assert all(c[0] in ("list", "create", "phone_numbers") for c in fake.calls)  # Linq's own one is never touched
    # The stored secret now verifies webhooks (alongside the env one).
    assert post_event(client, text_event("PLAY"), secret=fake.created_secret).status_code == 200


def test_existing_subscription_without_a_known_secret_warns(tmp_path, clean_env, clock) -> None:
    fake = FakeLinq()
    fake.subscriptions = [{"id": "sub-old", "target_url": "https://called-it.example/webhooks/linq?version=2026-02-03",
                           "subscribed_events": ["message.received"], "is_active": True}]
    with make_client(tmp_path, clock, fake, admin_token=ADMIN, linq_webhook_secret=None) as client:
        body = client.post("/admin/linq/ensure-webhook", headers=AUTH).json()
    assert body["warning"] == "missing_secret" and body["created"] is False and body["secret"] is None
    assert body["missing_events"] == ["message.delivered", "message.failed"]
    assert [c[0] for c in fake.calls] == ["list"]  # LINQ_PHONE_NUMBER unset: no line check needed
    assert body["line_check"] == "unset"


def test_existing_subscription_with_the_env_secret_is_fine(client, fake) -> None:
    fake.subscriptions = [{"id": "sub-old", "target_url": "https://called-it.example/webhooks/linq?version=2026-02-03",
                           "subscribed_events": list(webhooks.SUBSCRIBE_EVENTS), "is_active": True}]
    body = client.post("/admin/linq/ensure-webhook", headers=AUTH).json()
    assert body["secret"] == "env" and "warning" not in body and "missing_events" not in body


def test_ensure_webhook_reports_linq_errors(client, fake) -> None:
    from tests.linq_bot_fakes import error_result

    fake.list_result = error_result(401, 2004, "Authorization header required")
    response = client.post("/admin/linq/ensure-webhook", headers=AUTH)
    assert response.status_code == 502 and response.json()["step"] == "list"


def test_app_kv_secret_is_never_shown_on_public_or_admin_pages(client, fake) -> None:
    client.post("/admin/linq/ensure-webhook", headers=AUTH)
    for path in ("/", "/live", "/status", "/status.json", "/proof", "/about"):
        assert fake.created_secret not in client.get(path).text
    for path in ("/admin/jobs", "/admin/shadow"):
        assert fake.created_secret not in client.get(path, headers=AUTH).text
    with client.app.state.session_factory() as session:
        assert session.scalars(select(AppKV)).first() is not None


# ================================================================================================ line check
def test_a_text_number_that_is_not_our_line_is_hidden_and_stays_hidden_after_a_restart(tmp_path, clean_env,
                                                                                      clock) -> None:
    from tests.linq_fakes import fake_phone

    personal = fake_phone(42)  # e.g. the phone that texted the line, put in the setting by mistake (T11 finding)
    fake = FakeLinq()
    with make_client(tmp_path, clock, fake, admin_token=ADMIN, linq_phone_number=personal) as client:
        assert "Play by text" in client.get("/live").text and client.get("/qr.svg").status_code == 200
        body = client.post("/admin/linq/ensure-webhook", headers=AUTH).json()
        assert body["line_check"] == "mismatch" and "line_warning" in body
        assert personal not in str(body)
        page = client.get("/live").text
        assert "Play by text" not in page and personal not in page and personal[2:] not in page
        assert client.get("/qr.svg").status_code == 404
        with client.app.state.session_factory() as session:
            stored = session.get(AppKV, webhooks.KV_LINE_CHECK).value
        assert stored["ok"] is False and personal not in str(stored) and len(stored["number_hash"]) == 64
    with make_client(tmp_path, clock, FakeLinq(), admin_token=ADMIN, linq_phone_number=personal) as client:
        assert "Play by text" not in client.get("/").text  # still hidden after a restart
    with make_client(tmp_path, clock, FakeLinq(), admin_token=ADMIN, linq_phone_number=fake_phone(0)) as client:
        assert "Play by text" in client.get("/").text  # fixed setting: shown again
        assert client.post("/admin/linq/ensure-webhook", headers=AUTH).json()["line_check"] == "ok"


def test_line_check_unknown_when_linq_does_not_answer_keeps_the_panel(tmp_path, clean_env, clock) -> None:
    from tests.linq_fakes import fake_phone

    fake = FakeLinq()
    fake.lines = None
    with make_client(tmp_path, clock, fake, admin_token=ADMIN, linq_phone_number=fake_phone(0)) as client:
        assert client.post("/admin/linq/ensure-webhook", headers=AUTH).json()["line_check"] == "unknown"
        assert "Play by text" in client.get("/live").text

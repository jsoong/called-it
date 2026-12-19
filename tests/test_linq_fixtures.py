"""T11: the recorded Linq V3 contract (fixtures + pure helpers of `scripts/spike_linq.py`), offline.

What these pin for T12: webhook payload fields (`2026-02-03`), Standard Webhooks signing, the send body with
`message.idempotency_key` and our key charset, part rules, tapbacks, effects, error envelopes, subscriptions without a
listed secret, and that the spike script itself can only ever GET. Notes: `docs/api-notes/linq.md`.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr

from tests.linq_fakes import LINE, LINQ_FIXTURES, REPO, SENDER, fake_phone, load_linq, raw_body, signed_headers
from tests.linq_fakes import spike_linq as sl

EXPECTED_FIXTURES = {
    "chat_retrieve.json", "error_401.json", "error_403_opted_out.json", "error_403_sandbox_recipient.json",
    "error_409_chat_unavailable.json", "error_429.json", "reaction_request.json", "reaction_response_202.json",
    "send_message_confetti_request.json", "send_message_link_request.json", "send_message_request.json",
    "send_message_response_202.json", "send_message_stop_confirmation_request.json", "webhook_message_failed.json",
    "webhook_message_received.json", "webhook_message_received_group.json", "webhook_message_received_sms.json",
    "webhook_message_received_v2025.json", "webhook_subscription_created_201.json", "webhook_subscriptions_list.json",
}
BASE = "https://api.linqapp.com/api/partner/v3"
# Standard Webhooks' published test vector (standard-webhooks repo, python tests `test_sign_function`).
SW_KEY = "MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
SW_MSG_ID = "msg_p5jXN8AQM9LWM0D4loKWxJek"
SW_TIMESTAMP = 1614265330
SW_BODY = b'{"test": 2432232314}'
SW_EXPECTED = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def secret(key: str = SW_KEY) -> str:
    return "whsec_" + key  # built at runtime: no literal secret-shaped string in the repo


# ----------------------------------------------------------------------------------------------------- hygiene
def test_fixture_set_is_complete_small_sourced_and_phone_free() -> None:
    paths = sorted(LINQ_FIXTURES.glob("*.json"))
    assert {p.name for p in paths} == EXPECTED_FIXTURES
    for path in paths:
        assert path.stat().st_size < 300_000, path.name
        text = path.read_text(encoding="utf-8")
        payload = json.loads(text)
        info = payload["_fixture"]
        assert info["source"].startswith(("https://docs.linqapp.com/", "https://cdn.linqapp.com/openapi/")), path.name
        assert info["copied"] == "2026-12-19" and info["notes"], path.name
        assert sl.phone_free(payload), path.name
        assert not re.search(r"whsec_[A-Za-z0-9+/=]{16,}|Bearer\s+\S{20,}", text), path.name


def test_every_fixture_validates() -> None:
    for check in sl.fixture_checks():
        assert check.ok, f"{check.name}: {check.detail}"
    assert set(sl.FIXTURE_VALIDATORS) <= EXPECTED_FIXTURES


def test_placeholders_are_filled_at_load_time_with_fictional_numbers() -> None:
    payload = load_linq("webhook_message_received")
    assert "<PHONE_" not in json.dumps(payload)
    assert payload["data"]["sender_handle"]["handle"] == SENDER
    assert payload["data"]["chat"]["owner_handle"]["handle"] == LINE
    assert re.fullmatch(r"\+1202555010\d", fake_phone(7)) and SENDER != LINE
    other = load_linq("webhook_message_received", sender=fake_phone(42))
    assert other["data"]["sender_handle"]["handle"] == fake_phone(42)
    with pytest.raises(ValueError):
        fake_phone(100)


# ----------------------------------------------------------------------------------------------------- webhooks
def test_message_received_has_every_field_t12_reads() -> None:
    p = load_linq("webhook_message_received")
    assert sl.validate_message_received(p) == []
    assert p["webhook_version"] == sl.WEBHOOK_VERSION and p["event_type"] == "message.received"
    data = p["data"]
    assert data["chat"]["id"] and data["chat"]["is_group"] is False
    assert data["chat"]["health_status"]["status"] == "HEALTHY"
    assert data["id"] != data["chat"]["id"]  # message id (tapback target, idempotency-key seed) is data.id
    assert data["direction"] == "inbound" and data["service"] == "iMessage"
    assert [part["value"] for part in data["parts"] if part["type"] == "text"] == ["Hello!"]
    assert set(p) >= set(sl.ENVELOPE_KEYS) and p["event_id"]


def test_group_and_sms_variants() -> None:
    group = load_linq("webhook_message_received_group")
    assert sl.validate_message_received(group) == [] and group["data"]["chat"]["is_group"] is True
    sms = load_linq("webhook_message_received_sms")
    assert sl.validate_message_received(sms) == []
    assert sms["data"]["service"] == "SMS" and "device_id" not in sms["data"]
    assert sms["data"]["parts"] == [{"type": "text", "value": "PLAY"}]
    assert len({group["event_id"], sms["event_id"], load_linq("webhook_message_received")["event_id"]}) == 3


def test_old_payload_version_is_recognised_not_parsed() -> None:
    old = load_linq("webhook_message_received_v2025")
    assert sl.validate_envelope(old) == []
    problems = sl.validate_message_received(old)
    assert problems == ["webhook_version '2025-01-01' (expected 2026-02-03)"]
    assert "chat" not in old["data"] and old["data"]["message"]["id"]  # fields live elsewhere in 2025-01-01


def test_message_received_validator_catches_broken_payloads() -> None:
    base = load_linq("webhook_message_received")
    cases: dict[str, Any] = {
        "missing data.chat.id": lambda d: d["chat"].pop("id"),
        "missing data.chat.is_group": lambda d: d["chat"].pop("is_group"),
        "health_status 'SICK'": lambda d: d["chat"]["health_status"].update(status="SICK"),
        "direction 'outbound'": lambda d: d.update(direction="outbound"),
        "service 'Fax'": lambda d: d.update(service="Fax"),
        "parts[0].type 'gif'": lambda d: d["parts"][0].update(type="gif"),
        "parts[0] text without a string value": lambda d: d["parts"][0].update(value=None),
    }
    for expected, mutate in cases.items():
        payload = json.loads(json.dumps(base))
        mutate(payload["data"])
        assert expected in sl.validate_message_received(payload), expected
    null_group = json.loads(json.dumps(base))
    null_group["data"]["chat"]["is_group"] = None  # nullable in the schema: allowed, T12 looks the chat up
    assert sl.validate_message_received(null_group) == []
    assert sl.validate_envelope({"data": []})[-1] == "data is not an object"


def test_message_failed_and_chat_fixtures() -> None:
    failed = load_linq("webhook_message_failed")
    assert sl.validate_message_failed(failed) == [] and failed["data"]["code"] == 4006
    broken = json.loads(json.dumps(failed))
    broken["data"].pop("message_id")
    assert "missing data.message_id" in sl.validate_message_failed(broken)
    chat = load_linq("chat_retrieve")
    assert chat["is_group"] is False and chat["health_status"]["status"] in sl.HEALTH_STATUSES
    assert chat["display_name"] == SENDER  # display_name is a phone number: never store or show it


# ------------------------------------------------------------------------------------------------- signatures
def test_signature_matches_the_published_standard_webhooks_vector() -> None:
    assert sl.standard_webhook_signature(secret(), SW_MSG_ID, SW_TIMESTAMP, SW_BODY) == SW_EXPECTED
    assert sl.standard_webhook_signature(secret(), SW_MSG_ID, str(SW_TIMESTAMP), SW_BODY) == SW_EXPECTED
    # the prefix is stripped before base64-decoding; without it the key is the same
    assert sl.standard_webhook_signature(SW_KEY, SW_MSG_ID, SW_TIMESTAMP, SW_BODY) == SW_EXPECTED


def test_signature_changes_with_body_id_timestamp_and_secret() -> None:
    changed = [
        sl.standard_webhook_signature(secret(), SW_MSG_ID, SW_TIMESTAMP, SW_BODY + b" "),
        sl.standard_webhook_signature(secret(), SW_MSG_ID + "x", SW_TIMESTAMP, SW_BODY),
        sl.standard_webhook_signature(secret(), SW_MSG_ID, SW_TIMESTAMP + 1, SW_BODY),
        sl.standard_webhook_signature(secret(SW_KEY[:-1] + "x"), SW_MSG_ID, SW_TIMESTAMP, SW_BODY),
    ]
    assert SW_EXPECTED not in changed and len(set(changed)) == 4


def test_signed_fixture_round_trip() -> None:
    payload = load_linq("webhook_message_received")
    body = raw_body(payload)
    headers = signed_headers(secret(), body, msg_id=payload["event_id"], timestamp=1766160000)
    assert headers["webhook-signature"].startswith("v1,")
    expected = sl.standard_webhook_signature(secret(), headers["webhook-id"], headers["webhook-timestamp"], body)
    assert expected in headers["webhook-signature"].split(" ")
    assert json.loads(body) == payload  # the raw bytes are the payload; verify before parsing


# ------------------------------------------------------------------------------------------------- sending
@pytest.mark.parametrize("key", ["in-89e3566e-1d13-49e5-a8ee-48490d5bfeb7-1", "settle-17-42", "card-42",
                                 "settle-17-42-r2", "a" * 255, "A_b-9"])
def test_idempotency_keys_we_use_are_valid(key: str) -> None:
    assert sl.idempotency_key_ok(key)


@pytest.mark.parametrize("key", ["", "in:abc:1", "in abc", "in/abc", "a" * 256, "café", None, 42, "in-abc\n"])
def test_idempotency_keys_outside_the_rule_are_rejected(key: object) -> None:
    assert not sl.idempotency_key_ok(key)


def test_send_fixtures_follow_the_contract() -> None:
    body = load_linq("send_message_request")
    assert sl.validate_send_body(body) == []
    assert "idempotency_key" in body["message"] and "idempotency_key" not in body
    reveal = body["message"]["parts"][0]["value"]
    assert len(reveal.splitlines()) <= 6  # LINQ-5
    confetti = load_linq("send_message_confetti_request")
    assert confetti["message"]["effect"] == {"type": "screen", "name": "confetti"}
    link = load_linq("send_message_link_request")
    assert [p["type"] for p in link["message"]["parts"]] == ["link"]
    stop = load_linq("send_message_stop_confirmation_request")
    assert stop["override_optout"] is True and sl.validate_send_body(stop) == []


def test_send_body_validator_catches_contract_breaks() -> None:
    good = load_linq("send_message_request")
    text = {"type": "text", "value": "hi"}
    link = {"type": "link", "value": "https://called-it.example/live"}

    def body(**message: Any) -> dict[str, Any]:
        return {"message": {**good["message"], **message}}

    cases = {
        "idempotency_key must sit inside message, not at the top level":
            {**good, "idempotency_key": "x"},
        "missing message.idempotency_key": {"message": {"parts": [text]}},
        "idempotency_key 'in:abc:1' breaks /^[a-zA-Z0-9_-]+$/ or the 255-char limit": body(idempotency_key="in:abc:1"),
        "a link/app_clip/imessage_app part must be the only part": body(parts=[text, {"type": "media", "url": "x"},
                                                                               link]),
        "two text parts in a row": body(parts=[text, text]),
        "parts must be a list of 1-100 items": body(parts=[]),
        f"parts[0] text must be 1-{sl.TEXT_MAX} chars": body(parts=[{"type": "text", "value": "x" * 10_001}]),
        "parts[0].type 'markdown'": body(parts=[{"type": "markdown", "value": "*hi*"}]),
        "unknown top-level keys ['from']": {**good, "from": "x"},
        "missing message object": {"parts": [text]},
    }
    for expected, candidate in cases.items():
        assert expected in sl.validate_send_body(candidate), expected
    assert sl.validate_send_body(body(parts=[text, {"type": "media", "url": "u"}, text])) == []
    assert any("parts must be" in p for p in sl.validate_send_body(body(parts=[text, {"type": "media", "url": "u"}]
                                                                        * 51)))
    bad_effect = sl.validate_send_body(body(effect={"type": "screen", "name": "slam"}))
    assert bad_effect and bad_effect[0].startswith("effect")
    assert sl.validate_send_body(body(effect={"type": "bubble", "name": "slam"})) == []


def test_tapback_values() -> None:
    assert sl.validate_reaction_body(load_linq("reaction_request")) == []
    assert sl.TAPBACKS == {"love", "like", "dislike", "laugh", "emphasize", "question"}
    assert sl.validate_reaction_body({"operation": "add", "type": "thumbs_up"}) == [
        "type 'thumbs_up' is not a built-in tapback"]
    assert sl.validate_reaction_body({"operation": "toggle", "type": "like"}) == ["operation 'toggle'"]
    assert "confetti" in sl.SCREEN_EFFECTS and "confetti" not in sl.BUBBLE_EFFECTS


def test_send_response_carries_the_message_id_we_store() -> None:
    response = load_linq("send_message_response_202")
    assert response["chat_id"] and response["message"]["id"]
    assert response["message"]["delivery_status"] == "pending"


# ------------------------------------------------------------------------------------------------- errors
@pytest.mark.parametrize(("name", "status", "code"), [
    ("error_401", 401, 2004), ("error_403_opted_out", 403, 2024), ("error_403_sandbox_recipient", 403, 2008),
    ("error_409_chat_unavailable", 409, 2013), ("error_429", 429, 1007)])
def test_error_fixtures(name: str, status: int, code: int) -> None:
    payload = load_linq(name)
    assert sl.validate_error(payload, status) == []
    assert payload["error"]["code"] == code and code in sl.ERROR_CODES
    assert payload["error"]["doc_url"].endswith(f"/{code}/")


def test_error_validator() -> None:
    no_retry = load_linq("error_429")
    no_retry["error"].pop("retry_after")
    assert sl.validate_error(no_retry, 429) == ["429 without an integer error.retry_after"]
    assert sl.validate_error(load_linq("error_401"), 403) == ["error.status 401 != HTTP 403"]
    assert sl.validate_error({"success": True}) == ["success is not false", "missing error object"]


# ------------------------------------------------------------------------------------------------- subscriptions
def test_subscription_fixtures() -> None:
    created = load_linq("webhook_subscription_created_201")
    assert created["signing_secret"].startswith("whsec_")
    assert sl.target_url_summary(created["target_url"]) == {"https": True, "linq_owned": False,
                                                            "path_is_ours": True, "version": "2026-02-03"}
    assert set(created["subscribed_events"]) == set(sl.SUBSCRIBE_EVENTS)
    listed = load_linq("webhook_subscriptions_list")
    assert sl.validate_subscription_list(listed) == []
    linq_owned, ours = listed["subscriptions"]
    assert sl.target_url_summary(linq_owned["target_url"])["linq_owned"] is True
    assert sl.target_url_summary(ours["target_url"])["path_is_ours"] is True
    leaked = json.loads(json.dumps(listed))
    leaked["subscriptions"][1]["signing_secret"] = "whsec_x"
    assert sl.validate_subscription_list(leaked) == ["subscriptions[1] carries a signing_secret"]
    assert sl.target_url_summary("https://evil.example/webhooks/linq/?version=2025-01-01") == {
        "https": True, "linq_owned": False, "path_is_ours": True, "version": "2025-01-01"}
    assert sl.target_url_summary("https://notlinqapp.com/x")["linq_owned"] is False


# ------------------------------------------------------------------------------------------------- redaction
def test_redact_and_phone_free() -> None:
    dashed = "212" + "-555-" + "0147"  # fictional, built at runtime
    text = f"mention target {SENDER} in chat 8f392755-6865-4b18-880a-227f9d8b458f by a@b.co or {dashed}"
    out = sl.redact(text)
    assert SENDER not in out and "8f392755" not in out and "a@b.co" not in out and "0147" not in out
    assert out.count("<phone>") == 2 and "<id>" in out and "<email>" in out
    assert not sl.phone_free({"a": [{"b": SENDER}]}) and not sl.phone_free([f"x {SENDER[2:5]}-555-0101"])
    assert sl.phone_free({"ts": 1766160000, "id": "8f392755-6865-4b18-880a-227f9d8b458f", "t": "65%"})


# ------------------------------------------------------------------------------------------------- the script
def test_spike_script_can_only_get() -> None:
    source = (REPO / "scripts" / "spike_linq.py").read_text(encoding="utf-8")
    assert not re.search(r"\.(post|put|patch|delete|request|stream|send)\(", source)
    assert not re.search(r"method\s*=", source)
    methods = {name for name in vars(sl.ReadOnlyLinq) if not name.startswith("__")}
    assert methods == {"get", "close"}


def settings(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {"linq_api_base": BASE, "linq_api_key": SecretStr("test-token"),
                              "linq_phone_number": LINE, "linq_sandbox_expires_at": "2026-12-26T15:00:00Z"}
    values.update(overrides)
    return SimpleNamespace(**values)


def test_local_checks() -> None:
    assert all(c.ok for c in sl.local_checks(settings()))
    bad = {c.name: c for c in sl.local_checks(settings(linq_api_base="https://api.linqapp.com/api/partner/v2",
                                                       linq_api_key=None, linq_phone_number="(202) " + "555-0100",
                                                       linq_sandbox_expires_at="2026-12-23T23:58:00Z"))}
    assert not any(c.ok for c in bad.values())
    assert "202" not in bad["settings.phone_number"].detail  # never echoes the value
    naive = {c.name: c for c in sl.local_checks(settings(linq_sandbox_expires_at="2026-12-24T03:00:00"))}
    assert naive["settings.sandbox_expiry"].ok  # no offset = UTC, as /status reads it
    unset = {c.name: c for c in sl.local_checks(settings(linq_sandbox_expires_at=None))}
    assert unset["settings.sandbox_expiry"].detail == "LINQ_SANDBOX_EXPIRES_AT is not set"


def _mock_linq(router: respx.MockRouter, *, env_is_participant: bool) -> None:
    chat_id = "8f392755-6865-4b18-880a-227f9d8b458f"

    def events(request: httpx.Request) -> httpx.Response:
        if "authorization" not in request.headers:
            return httpx.Response(401, json=load_linq("error_401"))
        return httpx.Response(200, json={"events": [*sl.SUBSCRIBE_EVENTS, "chat.created"]},
                              headers={"X-Trace-ID": "abc"})

    participant = LINE if env_is_participant else fake_phone(9)
    chat = load_linq("chat_retrieve", sender=participant, line=fake_phone(50))
    router.get(f"{BASE}/webhook-events").mock(side_effect=events)
    router.get(f"{BASE}/phone_numbers").mock(return_value=httpx.Response(200, json={"phone_numbers": [
        {"id": "x", "phone_number": fake_phone(50), "line_type": "iMessage", "line_status": "ACTIVE",
         "reputation": {"state": "HEALTHY"}}]}))
    router.get(f"{BASE}/webhook-subscriptions").mock(return_value=httpx.Response(
        200, json=load_linq("webhook_subscriptions_list")))
    router.get(f"{BASE}/chats").mock(return_value=httpx.Response(200, json={"chats": [chat], "next_cursor": None}))
    router.get(f"{BASE}/chats/{chat_id}/messages").mock(return_value=httpx.Response(200, json={"messages": [
        {"id": "m1", "parts": [{"type": "text", "value": "secret words"}], "idempotency_key": "in-x-1"}]}))
    router.get(f"{BASE}/contact_card").mock(return_value=httpx.Response(200, json={"contact_cards": [
        {"phone_number": fake_phone(50), "first_name": "", "is_active": False}]}))


def test_live_checks_offline_only_get_and_flag_a_wrong_phone_number() -> None:
    with respx.mock(assert_all_called=True) as router:
        _mock_linq(router, env_is_participant=True)
        checks = {c.name: c for c in sl.live_checks(settings())}
        assert {call.request.method for call in router.calls} == {"GET"}
    assert checks["auth.required"].ok and checks["auth.bearer"].ok and checks["webhook_events"].ok
    assert checks["webhook_subscriptions"].ok and checks["chats"].ok and checks["contact_card"].ok
    line_check = checks["phone_number_is_the_line"]
    assert not line_check.ok and "equals a chat participant" in line_check.detail
    printed = " ".join(c.detail for c in checks.values())  # raw details, before print-time redaction
    assert LINE not in printed and fake_phone(50) not in printed and "secret words" not in printed
    assert "8f392755" not in printed
    assert "1 with an idempotency_key" in checks["chat_messages"].detail
    assert "is_active False" in checks["contact_card"].detail


def test_live_checks_offline_pass_when_the_number_is_the_line() -> None:
    with respx.mock(assert_all_called=False) as router:
        _mock_linq(router, env_is_participant=False)
        checks = {c.name: c for c in sl.live_checks(settings(linq_phone_number=fake_phone(50)))}
    assert all(c.ok for c in checks.values()), [c for c in checks.values() if not c.ok]


def test_live_checks_without_a_key_fail_closed_without_network() -> None:
    with respx.mock(assert_all_called=False) as router:
        checks = sl.live_checks(settings(linq_api_key=None))
        assert not router.calls
    assert [(c.name, c.ok) for c in checks] == [("live", False)]


@pytest.mark.live
def test_live_linq_auth_and_reads() -> None:  # pragma: no cover - needs LINQ_API_KEY and network
    from app.config import Settings

    checks = {c.name: c for c in sl.live_checks(Settings())}
    for name in ("auth.required", "auth.bearer", "webhook_events", "phone_numbers", "webhook_subscriptions", "chats"):
        assert checks[name].ok, checks[name].detail

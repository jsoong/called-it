"""T12 Linq client and message rules (I11, I16; `docs/api-notes/linq.md`): every send carries its hyphenated key in
the body and a retry reuses it (5xx, timeout, 429 after `Retry-After`), 403/2024 vs other 403s, the per-chat limit,
no bearer token in errors; the message builder refuses anything off-limits. All offline (`respx`)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from app.channels.linq import messages as copy
from app.channels.linq.client import SEND_LIMIT_PER_MINUTE, LinqClient
from tests.linq_fakes import load_linq, spike_linq

BASE = "https://api.linqapp.com/api/partner/v3"
KEY = "test-" + "linq-" + "key-value"
CHAT = "8f392755-6865-4b18-880a-227f9d8b458f"


class Sleeps:
    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def run(coro):
    return asyncio.run(coro)


def make(sleeps: Sleeps | None = None, monotonic=None) -> LinqClient:
    kwargs = {"sleep": sleeps or Sleeps()}
    if monotonic is not None:
        kwargs["monotonic"] = monotonic
    return LinqClient(KEY, BASE, **kwargs)


def body(key: str = "in-89e3566e-1d13-49e5-a8ee-48490d5bfeb7-2", text: str = "Locked: you 65%") -> dict:
    return copy.send_body(copy.Outgoing(copy.KIND_REVEAL, text), key)


async def send(client: LinqClient, payload: dict):
    try:
        return await client.send_message(CHAT, payload)
    finally:
        await client.aclose()


def response_202() -> httpx.Response:
    return httpx.Response(202, json=load_linq("send_message_response_202"))


def error(name: str, status: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=load_linq(name), headers=headers or {})


# ================================================================================================== sends
@respx.mock(assert_all_called=True)
def test_send_posts_to_the_chat_with_bearer_and_key_in_the_body(respx_mock) -> None:
    route = respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(return_value=response_202())
    result = run(send(make(), body()))
    assert result.ok and result.status == 202 and result.message_id == "69a37c7d-af4f-4b5e-af42-e28e98ce873a"
    request = route.calls.last.request
    assert request.headers["authorization"] == f"Bearer {KEY}"
    sent = json.loads(request.content)
    assert sent["message"]["idempotency_key"] == "in-89e3566e-1d13-49e5-a8ee-48490d5bfeb7-2"
    assert "idempotency-key" not in request.headers
    assert spike_linq.validate_send_body(sent) == []


@respx.mock
def test_retry_after_5xx_and_timeout_reuses_the_same_key(respx_mock) -> None:
    route = respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(
        side_effect=[httpx.Response(503, json={"success": False, "error": {"status": 503, "code": 4004,
                                                                            "message": "busy", "doc_url": "x"}}),
                     httpx.ReadTimeout("slow"), response_202()])
    sleeps = Sleeps()
    result = run(send(make(sleeps), body("settle-12-34")))
    assert result.ok and result.attempts == 3 and sleeps.waits == [1.0, 2.0]
    keys = [json.loads(call.request.content)["message"]["idempotency_key"] for call in route.calls]
    assert keys == ["settle-12-34"] * 3


@respx.mock
def test_429_waits_retry_after_then_retries_with_the_same_key(respx_mock) -> None:
    route = respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(
        side_effect=[error("error_429", 429, {"Retry-After": "7"}), response_202()])
    sleeps = Sleeps()
    result = run(send(make(sleeps), body()))
    assert result.ok and sleeps.waits == [7.0]
    assert len({call.request.content for call in route.calls}) == 1  # byte-identical retry


@respx.mock
def test_429_with_only_the_body_retry_after_and_a_too_long_wait(respx_mock) -> None:
    respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(side_effect=[error("error_429", 429), response_202()])
    sleeps = Sleeps()
    assert run(send(make(sleeps), body())).ok and sleeps.waits == [45.0]  # error.retry_after
    respx_mock.reset()
    respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(return_value=error("error_429", 429, {"Retry-After": "600"}))
    sleeps = Sleeps()
    result = run(send(make(sleeps), body()))
    assert not result.ok and result.status == 429 and result.code == 1007 and sleeps.waits == []


@respx.mock
def test_403_opted_out_and_other_403_are_not_retried(respx_mock) -> None:
    route = respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(return_value=error("error_403_opted_out", 403))
    result = run(send(make(), body()))
    assert route.call_count == 1 and result.opted_out and not result.chat_blocked
    respx_mock.reset()
    respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(return_value=error("error_403_sandbox_recipient", 403))
    other = run(send(make(), body()))
    assert other.chat_blocked and not other.opted_out
    respx_mock.reset()
    respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(return_value=error("error_409_chat_unavailable", 409))
    assert run(send(make(), body())).chat_blocked


@respx.mock
def test_errors_never_carry_the_bearer_token(respx_mock) -> None:
    respx_mock.post(f"{BASE}/chats/{CHAT}/messages").mock(return_value=error("error_401", 401))
    result = run(send(make(), body()))
    assert not result.ok and result.code == 2004 and KEY not in (result.error or "") and KEY not in repr(make())


def test_a_send_without_a_key_in_the_body_is_refused() -> None:
    with pytest.raises(ValueError):
        run(send(make(), {"message": {"parts": [{"type": "text", "value": "hi"}]}}))


def test_per_chat_limit_holds_back_the_30th_message_in_a_minute() -> None:
    now = {"t": 1000.0}
    client = make(monotonic=lambda: now["t"])
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return response_202()

    async def main() -> list[bool]:
        with respx.mock:
            respx.post(f"{BASE}/chats/{CHAT}/messages").mock(side_effect=handler)
            respx.post(f"{BASE}/chats/other/messages").mock(side_effect=handler)
            results = [(await client.send_message(CHAT, body(f"k-{i}"))).ok for i in range(SEND_LIMIT_PER_MINUTE + 1)]
            results.append((await client.send_message("other", body("k-other"))).ok)  # other chats unaffected
            now["t"] += 60
            results.append((await client.send_message(CHAT, body("k-later"))).ok)
            await client.aclose()
            return results

    results = run(main())
    assert results[:SEND_LIMIT_PER_MINUTE] == [True] * SEND_LIMIT_PER_MINUTE
    assert results[SEND_LIMIT_PER_MINUTE] is False and results[-2:] == [True, True]
    assert calls["n"] == SEND_LIMIT_PER_MINUTE + 2


@respx.mock
def test_typing_reaction_and_chat_lookup_endpoints(respx_mock) -> None:
    typing = respx_mock.post(f"{BASE}/chats/{CHAT}/typing").mock(return_value=httpx.Response(204))
    react = respx_mock.post(f"{BASE}/messages/msg-1/reactions").mock(
        return_value=httpx.Response(202, json=load_linq("reaction_response_202")))
    chat = respx_mock.get(f"{BASE}/chats/{CHAT}").mock(return_value=httpx.Response(200, json=load_linq("chat_retrieve")))
    client = make()

    async def main():
        try:
            return (await client.start_typing(CHAT), await client.react("msg-1"), await client.get_chat(CHAT))
        finally:
            await client.aclose()

    t, r, c = run(main())
    assert t.ok and t.status == 204 and r.ok and c.data["is_group"] is False
    assert json.loads(react.calls.last.request.content) == {"operation": "add", "type": "like"}
    assert spike_linq.validate_reaction_body(json.loads(react.calls.last.request.content)) == []
    assert typing.call_count == 1 and chat.call_count == 1


@respx.mock
def test_typing_is_retried_once_at_most(respx_mock) -> None:
    route = respx_mock.post(f"{BASE}/chats/{CHAT}/typing").mock(return_value=httpx.Response(500))
    client = make()

    async def main():
        try:
            return await client.start_typing(CHAT)
        finally:
            await client.aclose()

    assert not run(main()).ok and route.call_count == 2


@respx.mock
def test_subscription_create_is_never_retried(respx_mock) -> None:
    route = respx_mock.post(f"{BASE}/webhook-subscriptions").mock(return_value=httpx.Response(502))
    client = make()

    async def main():
        try:
            return await client.create_webhook_subscription("https://x.example/webhooks/linq?version=2026-02-03",
                                                            ["message.received"])
        finally:
            await client.aclose()

    assert not run(main()).ok and route.call_count == 1


def test_from_settings_needs_a_key() -> None:
    from app.config import Settings

    assert LinqClient.from_settings(Settings(_env_file=None)) is None
    assert LinqClient.from_settings(Settings(_env_file=None, linq_api_key=KEY)) is not None


# ============================================================================================ message rules
def test_send_body_refuses_rule_breakers() -> None:
    seven = copy.Outgoing(copy.KIND_REVEAL, "\n".join(["line"] * 7))
    with pytest.raises(copy.MessageRuleError):
        copy.send_body(seven, "in-x-1")
    for bad_key in ("in:x:1", "", "a" * 256, "in x 1"):
        with pytest.raises(copy.MessageRuleError):
            copy.send_body(copy.Outgoing(copy.KIND_HELP, copy.HELP), bad_key)
    for text in ("**bold**", "see [this](https://x.example)", "# heading", "better odds today", "place a bet"):
        assert copy.check(copy.Outgoing(copy.KIND_HELP, text)), text
    assert copy.check(copy.Outgoing(copy.KIND_HELP, "better forecasts")) == []  # "better" is fine
    assert copy.check(copy.Outgoing(copy.KIND_WEB, link="https://x.example/live")) == []
    assert copy.check(copy.Outgoing(copy.KIND_WEB, text="hi", link="https://x.example/live"))
    assert copy.check(copy.Outgoing(copy.KIND_HELP, "hi", override_optout=True))  # only STOP may override
    assert copy.check(copy.stop_confirmation()) == []


def test_batch_rules_three_per_inbound_and_no_link_first() -> None:
    text = copy.Outgoing(copy.KIND_HELP, copy.HELP)
    link = copy.Outgoing(copy.KIND_WEB, link="https://x.example/live")
    assert copy.check_batch([text, text, link], first_outbound=True) == []
    assert copy.check_batch([text] * 4, first_outbound=False)
    assert copy.check_batch([link], first_outbound=True)
    assert copy.check_batch([link], first_outbound=False) == []


def test_link_message_body_is_a_single_link_part() -> None:
    sent = copy.send_body(copy.web_link("https://called-it.example/"), "in-abc-1")
    assert sent["message"]["parts"] == [{"type": "link", "value": "https://called-it.example/live"}]
    assert spike_linq.validate_send_body(sent) == []
    assert copy.web_link(None).text == copy.WEB_UNSET


def test_stop_body_carries_override_optout_like_the_fixture() -> None:
    sent = copy.send_body(copy.stop_confirmation(), "in-89e3566e-1d13-49e5-a8ee-48490d5bfeb7-1")
    expected = load_linq("send_message_stop_confirmation_request")
    assert sent == expected


def test_every_fixed_copy_line_meets_the_rules() -> None:
    for name in ("ASK_NUMBER", "HELP", "RULES", "STOP", "GROUP", "CAPPED", "FEEDBACK_THANKS", "PAUSED",
                 "FEEDBACK_PROMPT", "WEB_UNSET", "FEEDBACK_EMPTY", "ROUND_DONE_NO_ETA", "CONSENT_LINE"):
        assert copy.check(copy.Outgoing(copy.KIND_HELP, getattr(copy, name))) == [], name
        assert len(getattr(copy, name).splitlines()) == 1

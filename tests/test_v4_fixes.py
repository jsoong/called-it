"""T21 (v4) fix and metric. No outside-user feedback and no production usage data were reachable, so the fix comes
from own testing (D-038): a text answer written as a ratio ("7 out of 10", "1 in 3", "3/4") or in words ("seventy",
"sixty-five percent") now locks instead of getting "Reply with one chance from 0 to 100". The metric (PROG-4) is the
share of answer texts that couldn't be read, re-read from the event log by the v3 and v4 parsers
(`services/usage.py`, `GET /admin/export/usage`, `scripts/usage_metrics.py`).
"""

from __future__ import annotations

import json
import random
import re
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from app.changelog import load_changelog
from app.channels.linq import bot as linq_bot
from app.channels.linq import messages as copy
from app.core.parser import Parsed, parse_probability
from app.models import Forecast
from app.services import usage
from scripts import usage_metrics as script
from tests.linq_bot_fakes import FakeLinq, make_client, say, seed_round
from tests.linq_fakes import fake_phone
from tests.test_pages import BANNED
from tests.slate_fakes import utc
from tests.weather_fakes import FakeClock

NOW = utc(2026, 12, 18, 15)  # 10:00 ET: D1 (locks 17:00Z) and D2 (locks 18:00Z) are open
TOKEN = "t21-" + "admin-" + "token"
TESTER = fake_phone(9)
PHONE_SHAPE = re.compile(r"\+?1?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")


# =================================================================================================== the parser
@pytest.mark.parametrize(("text", "expected"), [
    ("7 out of 10", 0.70), ("7 OUT OF 10 chance", 0.70), ("1 in 3", 1 / 3), ("about 1 in 4", 0.25),
    ("3/4", 0.75), ("7/10 maybe", 0.70), ("65/100", 0.65), ("1/2", 0.50), ("0 out of 10", 0.0),
    ("10 out of 10", 1.0), ("45F? 3 in 10", 0.30),
])
def test_one_ratio_reads_as_its_chance(text: str, expected: float) -> None:
    parsed = parse_probability(text)
    assert parsed.value == pytest.approx(expected, abs=1e-12) and parsed.reason == "ratio"


@pytest.mark.parametrize(("text", "expected"), [
    ("seventy", 0.70), ("Seventy percent", 0.70), ("sixty-five", 0.65), ("sixty five%", 0.65),
    ("I'd say seventy", 0.70), ("about forty-ish", 0.40), ("fourteen", 0.14), ("ninety nine", 0.99),
    ("a hundred", 1.0), ("one hundred percent", 1.0), ("zero chance", 0.0), ("five", 0.05), ("One.", 0.01),
    ("five percent", 0.05), ("forty F? twenty", 0.20), ("seventy, no one knows", 0.70),
])
def test_one_number_in_words_reads_as_a_percent(text: str, expected: float) -> None:
    parsed = parse_probability(text)
    assert parsed.value == pytest.approx(expected, abs=1e-12) and parsed.reason == "words"


@pytest.mark.parametrize(("text", "reason"), [
    ("12/19", "ambiguous"),  # a date, not a chance: "/" needs M in 2, 3, 4, 5, 10, 100
    ("11 out of 10", "ambiguous"), ("7 out of 10, 80", "ambiguous"), ("1 in 3 or 1 in 4", "ambiguous"),
    ("150/500", "ambiguous"), ("I think 70, maybe 75", "ambiguous"), ("70-80", "ambiguous"),
    ("forty or fifty", "ambiguous"), ("seventy five or eighty", "ambiguous"),
    ("no one knows", "no_number"), ("five more minutes", "no_number"), ("ten degrees", "no_number"),
    ("none", "no_number"), ("often", "no_number"), ("hi there", "no_number"), ("lol", "no_number"),
    ("yes", "yes_no"), ("nope", "yes_no"),
])
def test_what_still_doesnt_lock(text: str, reason: str) -> None:
    assert parse_probability(text) == Parsed(None, reason)


@pytest.mark.parametrize("text", ["7 out of 10", "1 in 3", "3/4", "seventy", "sixty-five percent", "a hundred"])
def test_v3_parser_didnt_read_them(text: str) -> None:
    assert parse_probability(text, extended=False).value is None
    assert parse_probability(text).value is not None


def test_every_text_v3_reads_keeps_its_value() -> None:
    rng = random.Random(20261219)
    alphabet = "0123456789.%-/ °FCfcpetrnyso,!?x"
    words = ["seventy", "one", " in ", " out of ", "percent", "hundred", "a ", "five", "chance", "/", " ", "10"]
    for _ in range(5000):
        text = "".join(rng.choice(alphabet) if rng.random() < 0.7 else rng.choice(words)
                       for _ in range(rng.randint(0, 10)))
        old, new = parse_probability(text, extended=False), parse_probability(text)
        if old.ok:
            assert new == old, text
        if new.value is not None:
            assert 0.0 <= new.value <= 1.0, text


# ====================================================================================================== the bot
@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
def fake() -> FakeLinq:
    return FakeLinq()


@pytest.fixture
def client(tmp_path, clean_env, clock, fake):
    with make_client(tmp_path, clock, fake, admin_token=TOKEN) as test_client:
        yield test_client


def locked(client) -> list[tuple[str, float]]:
    with client.app.state.session_factory() as session:
        rows = session.scalars(select(Forecast).order_by(Forecast.id))
        return [(f"q{f.question_id}", f.p) for f in rows]


def test_seventy_and_one_in_three_lock_by_text(client, fake, clock) -> None:
    ids = seed_round(client)
    say(client, "PLAY")
    clock.advance(seconds=30)
    fake.clear()
    say(client, "seventy")
    texts = fake.texts()
    assert texts[0].startswith("Locked: you 70%") and copy.ASK_NUMBER not in texts
    clock.advance(seconds=30)
    fake.clear()
    say(client, "1 in 3")
    assert fake.texts()[0].startswith("Locked: you 33%")
    assert locked(client) == [(f"q{ids['d1']}", 0.70), (f"q{ids['d2']}", pytest.approx(1 / 3))]


def test_before_the_fix_the_same_text_got_the_ask_for_a_number(client, fake, clock, monkeypatch) -> None:
    seed_round(client)
    monkeypatch.setattr(linq_bot, "parse_probability", lambda text: parse_probability(text, extended=False))
    say(client, "PLAY")
    clock.advance(seconds=30)
    fake.clear()
    say(client, "seventy")
    assert fake.texts() == [copy.ASK_NUMBER] and locked(client) == []


def test_chatter_after_the_last_lock_still_isnt_an_answer(client, fake, clock) -> None:
    seed_round(client)
    for text in ("PLAY", "seventy", "3/4"):
        say(client, text)
        clock.advance(seconds=30)
    fake.clear()
    say(client, "no one knows")  # not a number: just where the round stands
    assert len(fake.texts()) == 1 and "Your first answer stands" not in fake.texts()[0]
    say(client, "eighty")  # a number for a locked question: the first answer stands
    assert "Your first answer stands" in fake.texts()[-1]


# ===================================================================================================== the metric
def play_logged_round(client, clock) -> Any:
    """Outside player: "yes" (asked for a number), then — after the change time — "seventy" and "1 in 3" lock, then
    "thanks" (not an answer text). Tester: "65" locks. Returns the change time."""
    seed_round(client)
    say(client, "PLAY")
    clock.advance(seconds=30)
    say(client, "yes")
    clock.advance(seconds=30)
    change_at = clock()
    for text in ("seventy", "1 in 3", "thanks"):
        say(client, text)
        clock.advance(seconds=30)
    say(client, "PLAY JUDGE", chat="chat-t", sender=TESTER)
    clock.advance(seconds=30)
    say(client, "65", chat="chat-t", sender=TESTER)
    return change_at


def test_usage_rereads_the_same_answer_texts_with_both_parsers(client, clock) -> None:
    change_at = play_logged_round(client, clock)
    with client.app.state.session_factory() as session:
        doc = usage.usage_metrics(session, clock(), change_at)
    outside, testers = doc["cohorts"]["outside"], doc["cohorts"]["testers"]
    assert outside["answer_texts"] == 3  # "yes", "seventy", "1 in 3"; not PLAY or the "thanks" after the last lock
    assert (outside["parse_errors_v3"], outside["parse_error_rate_v3"]) == (3, 1.0)
    assert (outside["parse_errors_v4"], outside["parse_error_rate_v4"]) == (1, 0.3333)
    assert outside["newly_read"] == {"ratio": 1, "words": 1}
    assert outside["unread_reasons_v4"] == {"yes_no": 1}
    assert outside["by_period"] == {
        "before": {"answer_texts": 1, "ask_number_sent": 1, "ask_rate": 1.0},
        "after": {"answer_texts": 2, "ask_number_sent": 0, "ask_rate": 0.0},
    }
    assert (testers["answer_texts"], testers["parse_errors_v3"], testers["parse_errors_v4"]) == (1, 0, 0)
    assert doc["source"].startswith("usage data")


def test_usage_shows_no_text_ids_or_phone_numbers(client, clock) -> None:
    play_logged_round(client, clock)
    with client.app.state.session_factory() as session:
        dumped = json.dumps(usage.usage_metrics(session, clock(), clock()))
    for leak in ("seventy", "1 in 3", "thanks", "chat-a", "chat-t", "msg-", "evt-", "JUDGE"):
        assert leak not in dumped
    assert not PHONE_SHAPE.search(dumped)


def test_admin_usage_export_needs_the_token_and_a_zoned_time(client, clock) -> None:
    play_logged_round(client, clock)
    assert client.get("/admin/export/usage").status_code == 401
    auth = {"Authorization": f"Bearer {TOKEN}"}
    plain = client.get("/admin/export/usage", headers=auth)
    assert plain.status_code == 200 and plain.json()["cohorts"]["outside"]["parse_errors_v4"] == 1
    assert "by_period" not in plain.json()["cohorts"]["outside"]
    split = client.get("/admin/export/usage", params={"change_at": "2026-12-18T15:01:00Z"}, headers=auth)
    assert split.json()["cohorts"]["outside"]["by_period"]["after"]["answer_texts"] == 2
    assert client.get("/admin/export/usage", params={"change_at": "2026-12-18T15:01:00"},
                      headers=auth).status_code == 422


def test_script_reads_the_database_and_prints_before_and_after(client, clock, capsys) -> None:
    change_at = play_logged_round(client, clock)
    url = client.app.state.settings.database_url
    assert script.main(["--database-url", url, "--change-at", change_at.strftime("%Y-%m-%dT%H:%M:%SZ")]) == script.OK
    out = capsys.readouterr().out
    assert "Outside players: 3 answer text(s). Couldn't be read: v3 parser 3 (100.0%) -> v4 parser 1 (33.3%)" in out
    assert "newly read: 1 ratio(s), 1 in words" in out and "still unread: yes_no 1" in out
    assert "after 2026-12-18T15:01:00Z: 2 answer text(s), 0 ask-for-a-number repl(ies) (0.0%)" in out
    assert "Testers: 1 answer text(s)" in out and "seventy" not in out


def test_script_says_when_the_log_has_no_answer_texts_yet(client, capsys) -> None:
    assert script.main(["--database-url", client.app.state.settings.database_url]) == script.NOTHING_YET
    assert "Outside players: 0 answer text(s)" in capsys.readouterr().out


def script_settings(**overrides: Any):
    from app.config import Settings

    values: dict[str, Any] = {"admin_token": TOKEN, "public_base_url": "https://called-it.example", **overrides}
    return Settings(_env_file=None, database_url="sqlite://", **values)


@respx.mock
def test_script_gets_the_export_with_the_bearer_token_and_never_prints_it(client, clock, capsys) -> None:
    play_logged_round(client, clock)
    document = client.get("/admin/export/usage", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    route = respx.get("https://called-it.example/admin/export/usage").mock(
        return_value=httpx.Response(200, json=document))
    assert script.main(["--change-at", "2026-12-18T15:01:00Z"], settings=script_settings()) == script.OK
    request = route.calls.last.request
    assert request.method == "GET" and request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.url.params["change_at"] == "2026-12-18T15:01:00Z"
    printed = capsys.readouterr()
    assert "v4 parser 1 (33.3%)" in printed.out and TOKEN not in printed.out + printed.err


@respx.mock
@pytest.mark.parametrize(("status", "words"), [(401, "refused the admin token"), (404, "deploy T21 first"),
                                               (502, "HTTP 502")])
def test_script_fails_cleanly_when_the_app_refuses(capsys, status: int, words: str) -> None:
    respx.get("https://called-it.example/admin/export/usage").mock(return_value=httpx.Response(status))
    assert script.main([], settings=script_settings()) == script.FAILED
    printed = capsys.readouterr()
    assert words in printed.err and TOKEN not in printed.out + printed.err


@respx.mock
def test_script_without_a_token_url_or_zone_does_nothing(capsys) -> None:
    assert script.main([], settings=script_settings(admin_token=None)) == script.FAILED
    assert script.main([], settings=script_settings(public_base_url=None)) == script.FAILED
    assert "ADMIN_TOKEN is not set" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        script.main(["--change-at", "2026-12-18T15:01:00"], settings=script_settings())
    assert not respx.calls


def test_script_reads_a_saved_export(tmp_path, capsys) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text('{"items": []}', encoding="utf-8")
    assert script.main(["--from-json", str(bad)]) == script.FAILED
    good = tmp_path / "good.json"
    empty = usage.reread([])
    good.write_text(json.dumps({"generated_at": "x", "cohorts": {"outside": empty, "testers": empty}}),
                    encoding="utf-8")
    assert script.main(["--from-json", str(good)]) == script.NOTHING_YET


# ==================================================================================================== changelog
def test_v4_changelog_names_the_fix_its_source_and_evidence() -> None:
    entries = {entry.version: entry for entry in load_changelog()}
    versions = [e.version for e in load_changelog()]  # newest first; Platform v2 and v3 sit above v4
    assert "v4" in entries and versions.index("v4") < versions.index("v3")
    changes = entries["v4"].changes
    fix = [c for c in changes if "7 out of 10" in c.what]
    assert fix and fix[0].source and fix[0].evidence and "before" in fix[0].evidence
    assert "usage_metrics.py" in fix[0].evidence
    assert not BANNED.search(" ".join(f"{entries['v4'].title} {c.what} {c.source} {c.evidence}" for c in changes))

"""T18 1-tap copy/share block (WEB-8): after a Blind Replay and after a live round, never mid-round; text with no
personal data, no call to vote, and after a live round no probability at all (the questions are still open for the
reader, I1); link from `PUBLIC_BASE_URL`; works without JavaScript (a read-only text box) and `share.js` is served."""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.channels import share
from app.config import Settings
from app.main import create_app
from app.services.replay import ReplaySummary, load_deck
from tests.slate_fakes import add_model_snapshot, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock

NOW = utc(2026, 12, 18, 15)
DECK = load_deck()
HTMX = {"HX-Request": "true"}
BASE = "https://called-it.example"
VOTE = re.compile(r"\bvot(e|es|ed|ing)\b", re.IGNORECASE)
PHONE_SHAPE = re.compile(r"\+1\d{10}|\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}")


def make_client(tmp_path: Path, **overrides) -> TestClient:
    values = {"database_url": f"sqlite:///{(tmp_path / 'share.db').as_posix()}",
              "nebius_models": "meta-llama/llama-x|Llama,qwen/qwen-y|Qwen"}
    values.update(overrides)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    return TestClient(create_app(Settings(_env_file=None, **values), changelog_path=changelog,
                                 clock=FakeClock(NOW)))


@pytest.fixture
def client(tmp_path: Path, clean_env):
    with make_client(tmp_path, public_base_url=BASE) as test_client:
        yield test_client


def share_text(html: str) -> str:
    match = re.search(r"<textarea[^>]*data-share-text>(.*?)</textarea>", html, re.S)
    assert match, "share block with its text box"
    return html_lib.unescape(match.group(1))


def finish_replay(client: TestClient, picks: tuple[str, ...] = ("90", "10", "50")) -> str:
    answers = ""
    html = ""
    for item, pick in zip(DECK.items, picks):
        html = client.post("/replay/answer", data={"item_id": item.id, "p": pick, "answers": answers},
                           headers=HTMX).text
        found = re.search(r'name="answers" value="([^"]*)"', html)
        answers = html_lib.unescape(found.group(1)) if found else answers
    return html


def seed_live(client: TestClient) -> dict[str, int]:
    with client.app.state.session_factory() as session:
        d1 = add_question(session, code="D1", station="KNYC", threshold=45, deadline=utc(2026, 12, 18, 17))
        add_snapshot(session, d1, utc(2026, 12, 18, 13), nbm=44.6, p_ref=0.4268, k=29, run_utc=utc(2026, 12, 18, 11))
        d2 = add_question(session, code="D2", station="KMDW", threshold=34, opens_at=utc(2026, 12, 17, 18),
                          deadline=utc(2026, 12, 18, 18), band="high")
        add_snapshot(session, d2, utc(2026, 12, 17, 18), nbm=33.4, p_ref=0.6834, k=61, run_utc=utc(2026, 12, 17, 16))
        add_model_snapshot(session, d1, "meta-llama/llama-x", 0.6421, utc(2026, 12, 18, 13, 20))
        session.commit()
        return {"d1": d1.id, "d2": d2.id}


# ======================================================================================================= text
def summary(beat: int, total: int, edge: float) -> ReplaySummary:
    reveal = DECK.items[0]
    return ReplaySummary(reveals=(reveal,) * total, mean_brier=0.1, mean_brier_ref=0.1, mean_edge=edge,
                         beat_count=beat)


def test_replay_share_text_says_how_you_did_with_the_link() -> None:
    block = share.replay_share(summary(2, 3, 0.0414), BASE)
    assert block.text == ("I beat the weather-model baseline on 2 of 3 settled days in the Called It Blind Replay "
                          "(mean edge +0.041). Can you call it better? https://called-it.example/")
    assert block.url == "https://called-it.example/"
    assert "\u22120.120" in share.replay_share(summary(0, 3, -0.12), BASE).text
    assert "on 1 of 1 settled day " in share.replay_share(summary(1, 1, 0.1), BASE + "/").text


def test_live_share_text_has_no_numbers_but_the_link() -> None:
    block = share.live_share(BASE)
    assert block.url == "https://called-it.example/live?ref=share"
    assert block.text.endswith(" https://called-it.example/live?ref=share")
    assert not re.search(r"\d", block.text.replace(block.url, ""))  # no chance, no baseline, no count
    assert "%" not in block.text


@pytest.mark.parametrize("block", [share.replay_share(summary(3, 3, 0.2), BASE), share.live_share(BASE)])
def test_share_text_has_no_vote_prompt_no_phone_and_no_trading_words(block: share.ShareBlock) -> None:
    assert not VOTE.search(block.text) and not PHONE_SHAPE.search(block.text)
    assert not re.search(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", block.text, re.IGNORECASE)


def test_share_url_joins_cleanly() -> None:
    assert share.share_url("https://x.example", "/live?ref=share") == "https://x.example/live?ref=share"
    assert share.share_url("https://x.example/", "/") == "https://x.example/"
    assert share.share_url("http://testserver/", "/live?ref=share") == "http://testserver/live?ref=share"


# ===================================================================================================== replay
def test_share_block_appears_after_the_replay_summary_only(client: TestClient) -> None:
    first = client.post("/replay/answer", data={"item_id": DECK.items[0].id, "p": "50", "answers": ""},
                        headers=HTMX).text
    assert "data-share" not in first  # mid-replay: no share block
    html = finish_replay(client)
    assert "Your Blind Replay" in html and "data-share" in html and "Share your replay" in html
    text = share_text(html)
    found = re.search(r"You beat the baseline on <strong>(\d) of 3</strong>", html)
    assert found and f"on {found.group(1)} of 3 settled days" in text
    assert text.endswith(" https://called-it.example/")
    assert "data-share-copy" in html and "data-share-native" in html and "readonly" in html
    assert "Play the live round" in html and "opens in v2" not in html


def test_full_page_replay_carries_the_share_script(client: TestClient) -> None:
    assert '<script src="/static/share.js" defer></script>' in client.get("/").text
    script = client.get("/static/share.js")
    assert script.status_code == 200
    assert "navigator.clipboard" in script.text and "navigator.share" in script.text
    assert "execCommand" in script.text  # fallback for browsers without the clipboard API
    assert "htmx:afterSettle" in script.text  # the block arrives by htmx swap


# ======================================================================================================= live
def test_share_block_appears_when_the_live_round_is_done_and_never_mid_round(client: TestClient) -> None:
    ids = seed_live(client)
    first = client.post("/live/answer", data={"question_id": str(ids["d1"]), "p": "65"}, headers=HTMX).text
    assert "Next question" in first and "data-share" not in first
    done = client.post("/live/answer", data={"question_id": str(ids["d2"]), "p": "35"}, headers=HTMX).text
    assert "Round done" in done and "Invite a friend" in done
    text = share_text(done)
    assert text == share.live_share(BASE).text
    for leak in ("65", "35", "43%", "29 of 82", "68%", "64%"):  # nothing that is still blind for the reader
        assert leak not in text
    page = client.get("/live").text  # coming back later: still round done, still the block
    assert "Round done" in page and share_text(page) == text
    assert '<script src="/static/share.js" defer></script>' in page


def test_share_text_never_carries_the_nickname(client: TestClient) -> None:
    ids = seed_live(client)
    client.post("/live/answer", data={"question_id": str(ids["d1"]), "p": "65"})
    client.post("/me/nickname", data={"nickname": "Stormy", "next": "/live"})
    done = client.post("/live/answer", data={"question_id": str(ids["d2"]), "p": "35"}).text
    assert "Stormy" in done  # the nickname form shows it to its owner…
    assert "Stormy" not in share_text(done)  # …but it never goes into the share text


def test_paused_round_offers_no_share_block(client: TestClient) -> None:
    html = client.get("/live").text
    assert "Live round paused" in html and "data-share" not in html


def test_link_falls_back_to_the_request_address_without_public_base_url(tmp_path: Path, clean_env) -> None:
    with make_client(tmp_path) as plain:
        html = finish_replay(plain)
        assert share_text(html).endswith(" http://testserver/")

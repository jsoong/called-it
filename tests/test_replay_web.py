"""Blind Replay on the web (T04 "Done when", SPEC §5.10, §6.1, WEB-2, I1, I13).

- `GET /` contains "Blind Replay" and item 1's city;
- pre-answer HTML holds no item's date, outcome, observed high or baseline (blind test);
- answering returns the reveal with both Brier scores; a summary after 3; a reload starts fresh.
"""

from __future__ import annotations

import html as html_lib
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.channels.formatting import MINUS, brier_text, percent, signed
from app.config import Settings
from app.main import create_app
from app.services.replay import MSG_EMPTY, MSG_NOT_WHOLE, MSG_RESTART, REPLAY_V1_PATH, ReplayItem, load_deck

DECK = load_deck()
HTMX = {"HX-Request": "true"}
BANNED = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)
PHONE = re.compile(r"\+1\d{10}|(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
QUESTION_SECTION = re.compile(r'<section class="card replay-card replay-question".*?</section>', re.DOTALL)
# Markup and copy that only a reveal or summary may contain.
REVEAL_MARKERS = ("replay-reveal", "replay-outcome", "replay-summary", "Official high", "it reached", "stayed below",
                  "is-yes", "is-no", "Your edge:", "Mean Brier")


def leak_strings(item: ReplayItem, shown: set[float] = frozenset()) -> list[str]:
    """Strings that would reveal `item`'s hidden fields (date, baseline, observed high, outcome, sources).

    `shown` holds the numbers the visible prompt legitimately prints (NBM, threshold); an observed high equal to one
    of them can't be told apart in text, so it is skipped (the reveal markers still catch a leak).
    """
    d = item.date
    strings = [
        d.isoformat(), f"{d:%Y%m%d}", f"{d:%b} {d.day},", f"{d:%B} {d.day}", f"{d:%A}", f"{d:%a} {d:%b}",
        f"{d.month}/{d.day}", percent(item.p_ref), f"{item.p_ref:.2f}", f"{item.p_ref:.3f}", repr(item.p_ref)[:7],
        brier_text(item.p_ref**2), brier_text((1 - item.p_ref) ** 2), item.cli_product,
        item.sources.nbm_mos, html_lib.escape(item.sources.nbm_mos), item.sources.cli_text,
        "p_ref", "observed_high", '"outcome"',
    ]
    if item.observed_high_f not in shown:
        strings.append(f"{item.observed_high_f}°F")
    return strings


def assert_blind(fragment: str, items: list[ReplayItem], shown: set[float]) -> None:
    for item in items:
        for leak in leak_strings(item, shown):
            assert leak not in fragment, f"pre-answer HTML leaks {leak!r} of {item.id}"
    for marker in REVEAL_MARKERS:
        assert marker not in fragment, f"pre-answer HTML contains reveal markup {marker!r}"


def question_section(html: str) -> str:
    sections = QUESTION_SECTION.findall(html)
    assert len(sections) == 1, "exactly one question card"
    return sections[0]


def hidden_answers(html: str) -> str:
    match = re.search(r'name="answers" value="([^"]*)"', html)
    assert match, "question form carries the answers so far"
    return html_lib.unescape(match.group(1))


def post_answer(client: TestClient, item_id: str, p: str, answers: str, htmx: bool = True):
    return client.post("/replay/answer", data={"item_id": item_id, "p": p, "answers": answers},
                       headers=HTMX if htmx else {})


# --------------------------------------------------------------------------------------------- landing + blind


def test_landing_is_the_blind_replay_with_item_one(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    first = DECK.items[0]
    assert "Blind Replay" in html
    assert first.city in html and first.station_name in html and first.station in html
    assert "Question 1 of 3" in html
    assert f"{first.threshold_f}°F or higher" in html and f"NBM high {first.nbm_f:g}°F" in html
    assert first.nbm_run_label in html
    # REPLAY banner and the 5–8 word precomputed label (NFR-3, I13)
    assert 'class="banner banner-replay"' in html and ">REPLAY<" in html
    assert DECK.badge in question_section(html)
    # 0–100 input: slider + number + 10/30/50/70/90 quick picks + Lock (SPEC §6.1)
    assert 'type="range"' in html and 'name="p" type="number"' in html
    for pick in (10, 30, 50, 70, 90):
        assert f'data-chance-pick="{pick}"' in html
    assert "Lock it in" in html
    assert 'hx-post="/replay/answer"' in html and 'action="/replay/answer"' in html  # htmx, plus no-JS fallback
    assert "/static/replay.js" in html


def test_landing_html_is_blind_for_every_item(client: TestClient) -> None:
    html = client.get("/").text
    first = DECK.items[0]
    assert_blind(html, list(DECK.items), shown={first.nbm_f, first.threshold_f})
    assert hidden_answers(html) == ""


def test_next_question_card_is_blind_after_each_reveal(client: TestClient) -> None:
    answers = ""
    for index, item in enumerate(DECK.items[:-1]):
        html = post_answer(client, item.id, "50", answers).text
        nxt = DECK.items[index + 1]
        card = question_section(html)
        assert nxt.city in card and f"Question {index + 2} of 3" in card
        assert_blind(card, list(DECK.items[index + 1:]), shown={nxt.nbm_f, nxt.threshold_f})
        answers = hidden_answers(html)


# ------------------------------------------------------------------------------------------------- reveal


def test_answer_reveals_both_brier_scores_and_the_outcome(client: TestClient) -> None:
    item = DECK.items[0]  # KNYC Dec 14: T 66, high 65 → no; p_ref 27%
    response = post_answer(client, item.id, "30", "")
    assert response.status_code == 200
    html = response.text
    assert "<html" not in html  # htmx gets the partial only
    assert "Answer 1 of 3" in html
    assert "Mon Dec 14, 2026" in html
    assert "Official high 65°F" in html and "stayed below 66°F" in html
    assert "<td>30%</td><td>0.090</td>" in html  # you: (0.30 − 0)² = 0.090
    assert f"<td>{percent(item.p_ref)}</td><td>{brier_text(item.p_ref ** 2)}</td>" in html  # baseline: 27%, 0.075
    assert "<td>27%</td><td>0.075</td>" in html
    # Platform v2 (PN-2): the sign is said in words right after the number
    assert f'Your edge: <strong>{MINUS}0.015</strong> <span class="edge-status edge-bad">(behind baseline)</span>' in html
    assert "Edge = Baseline Brier − Yours; positive is better." in html
    assert html_lib.escape(item.sources.nbm_mos) in html and item.sources.cli_text in html
    assert DECK.badge in html
    # ...followed by the next question
    assert "Question 2 of 3" in html and DECK.items[1].city in html
    assert hidden_answers(html) == "v1-1:30"


def test_beating_the_baseline_is_called_out(client: TestClient) -> None:
    html = post_answer(client, "v1-1", "10", "").text  # outcome 0: 0.010 vs the baseline's 0.075
    assert "<td>10%</td><td>0.010</td>" in html
    assert 'Your edge: <strong>+0.065</strong> <span class="edge-status edge-good">(beat baseline)</span>' in html


def test_summary_after_three_answers(client: TestClient) -> None:
    assert "Question 1 of 3" in client.get("/").text
    answers = ""
    html = ""
    for item, p in zip(DECK.items, ("30", "60", "70")):
        html = post_answer(client, item.id, p, answers).text
        if item is not DECK.items[-1]:
            answers = hidden_answers(html)
    assert answers == "v1-1:30,v1-2:60"
    assert "Answer 3 of 3" in html and "Tue Dec 15, 2026" in html and "yes, it reached 33°F" in html
    assert "Your Blind Replay" in html and "replay-summary" in html
    assert "You beat the baseline on <strong>0 of 3</strong>" in html
    ref = [DECK.items[0].p_ref ** 2, DECK.items[1].p_ref ** 2, (1 - DECK.items[2].p_ref) ** 2]
    you = [0.09, 0.36, 0.09]
    assert f"you {brier_text(sum(you) / 3)}" in html and "you 0.180" in html
    assert f"baseline {brier_text(sum(ref) / 3)}" in html
    assert f"mean edge <strong>{signed((sum(ref) - sum(you)) / 3)}</strong>" in html
    for item in DECK.items:
        assert f"{item.city}, {item.date:%b} {item.date.day}" in html
    assert "replay-question" not in html and 'name="p"' not in html  # no fourth question
    assert 'href="/"' in html and "Play again" in html


def test_reload_resets_to_a_fresh_replay(client: TestClient) -> None:
    first = client.get("/").text
    post_answer(client, "v1-1", "30", "")
    post_answer(client, "v1-2", "60", "v1-1:30")
    again = client.get("/").text
    assert again == first
    assert "Question 1 of 3" in again and hidden_answers(again) == ""
    assert "replay-reveal" not in again


def test_plain_form_post_gets_the_full_page(client: TestClient) -> None:
    """Without JavaScript (htmx blocked), the form still works and returns the whole page."""
    response = post_answer(client, "v1-1", "30", "", htmx=False)
    assert response.status_code == 200
    html = response.text
    assert html.lstrip().lower().startswith("<!doctype html>")
    assert 'class="banner banner-replay"' in html and "Answer 1 of 3" in html and "Question 2 of 3" in html
    assert '<a href="/" aria-current="page">' in html  # Replay stays highlighted in the nav


def test_get_on_the_answer_url_starts_over(client: TestClient) -> None:
    response = client.get("/replay/answer", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/"


# ---------------------------------------------------------------------------------------------- bad input


@pytest.mark.parametrize(("p", "message"), [("", MSG_EMPTY), ("150", MSG_NOT_WHOLE), ("abc", MSG_NOT_WHOLE),
                                            ("65.5", MSG_NOT_WHOLE), ("-5", MSG_NOT_WHOLE)])
def test_bad_percent_shows_the_same_question_with_a_hint(client: TestClient, p: str, message: str) -> None:
    response = post_answer(client, "v1-2", p, "v1-1:30")
    assert response.status_code == 200  # htmx only swaps 2xx responses
    html = response.text
    assert html_lib.escape(message) in html or message in html
    assert "replay-reveal" not in html and "Question 2 of 3" in html
    assert hidden_answers(html) == "v1-1:30"
    assert_blind(question_section(html), list(DECK.items[1:]), shown={DECK.items[1].nbm_f, DECK.items[1].threshold_f})


@pytest.mark.parametrize(("item_id", "answers"), [("v1-3", ""), ("v1-2", "v1-2:40"), ("zzz", ""),
                                                  ("v1-1", "v1-1:30,v1-2:60,v1-3:70")])
def test_out_of_step_post_restarts_blind(client: TestClient, item_id: str, answers: str) -> None:
    html = post_answer(client, item_id, "50", answers).text
    assert "starts again from question 1" in html and MSG_RESTART.startswith("That replay")
    assert "Question 1 of 3" in html and "replay-reveal" not in html
    assert hidden_answers(html) == ""


def test_missing_form_fields_do_not_error(client: TestClient) -> None:
    response = client.post("/replay/answer", data={}, headers=HTMX)
    assert response.status_code == 200 and "Question 1 of 3" in response.text


# ----------------------------------------------------------------------------------------- fail closed + copy


@pytest.mark.parametrize("contents", [None, "{broken", "LEAKY"])
def test_broken_replay_data_pauses_instead_of_inventing_numbers(
    tmp_path: Path, settings: Settings, empty_changelog: Path, contents: str | None
) -> None:
    path = tmp_path / "replay.json"
    if contents == "LEAKY":
        doc = json.loads(REPLAY_V1_PATH.read_text(encoding="utf-8"))
        doc["visible_before_answer"].append("p_ref")
        path.write_text(json.dumps(doc), encoding="utf-8")
    elif contents is not None:
        path.write_text(contents, encoding="utf-8")
    with TestClient(create_app(settings, changelog_path=empty_changelog, replay_path=path,
                               replay_v2_path=None)) as client:
        landing = client.get("/")
        answered = post_answer(client, "v1-1", "30", "")
        health = client.get("/healthz")
    for response in (landing, answered):
        assert response.status_code == 200
        assert "Blind Replay is paused" in response.text
        assert "Question 1" not in response.text and "°F" not in response.text
    assert 'class="banner banner-replay"' in landing.text
    assert health.status_code == 200  # the rest of the site keeps serving


def test_replay_copy_has_no_trading_words_or_phone_numbers(client: TestClient) -> None:
    pages = [client.get("/").text]
    answers = ""
    for item in DECK.items:
        html = post_answer(client, item.id, "50", answers).text
        pages.append(html)
        if item is not DECK.items[-1]:
            answers = hidden_answers(html)
    pages.append(post_answer(client, "v1-1", "", "").text)
    for html in pages:
        assert not BANNED.search(html)
        assert not PHONE.search(html)


def test_replay_script_is_served(client: TestClient) -> None:
    response = client.get("/static/replay.js")
    assert response.status_code == 200
    assert "data-chance-pick" in response.text and "data-chance-slider" in response.text

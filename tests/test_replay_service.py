"""Blind Replay service (SPEC §5.10, WEB-2): deck validation, the blind prompt, scoring, stateless history."""

from __future__ import annotations

import copy
import json
from dataclasses import fields
from datetime import date
from typing import Any

import pytest

from app.core.scoring import brier
from app.services import replay
from app.services.replay import (
    HIDDEN_UNTIL_ANSWER,
    MSG_EMPTY,
    MSG_NOT_WHOLE,
    MSG_RESTART,
    REPLAY_V1_PATH,
    ReplayDataError,
    ReplayInputError,
    ReplayPrompt,
    answer,
    first_step,
    load_deck,
    parse_answers,
    parse_deck,
    parse_percent,
    prompt_for,
    reveal_for,
    serialize_answers,
    summarize,
)


@pytest.fixture(scope="module")
def raw_doc() -> dict[str, Any]:
    return json.loads(REPLAY_V1_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def deck() -> replay.ReplayDeck:
    return load_deck()


# ------------------------------------------------------------------------------------------------ loading


def test_committed_deck_loads_three_items_from_both_cities(deck: replay.ReplayDeck) -> None:
    assert deck.version == "v1"
    assert deck.badge == "Dec 14–16 settled NWS highs; NBM MOS"
    assert [item.id for item in deck.items] == ["v1-1", "v1-2", "v1-3"]
    assert {item.station for item in deck.items} == {"KNYC", "KMDW"}
    first = deck.items[0]
    assert (first.city, first.station_name, first.nbm_f, first.threshold_f) == ("New York", "Central Park", 64, 66)
    assert (first.observed_high_f, first.outcome, first.date) == (65, 0, date(2026, 12, 14))


def test_precomputed_label_is_five_to_eight_words(deck: replay.ReplayDeck) -> None:
    assert 5 <= len(deck.badge.split()) <= 8  # NFR-3 / I13


def _broken(raw_doc: dict[str, Any], change) -> dict[str, Any]:
    doc = copy.deepcopy(raw_doc)
    change(doc)
    return doc


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda d: d.pop("badge"), id="no-badge"),
        pytest.param(lambda d: d["visible_before_answer"].append("p_ref"), id="visible-leaks-p_ref"),
        pytest.param(lambda d: d["visible_before_answer"].append("date"), id="visible-leaks-date"),
        pytest.param(lambda d: d["visible_before_answer"].remove("threshold_f"), id="visible-misses-threshold"),
        pytest.param(lambda d: d.update(items=[]), id="no-items"),
        pytest.param(lambda d: d["items"][1].update(id="v1-1"), id="duplicate-id"),
        pytest.param(lambda d: d["items"][0].update(id="v1,1"), id="id-with-comma"),
        pytest.param(lambda d: d["items"][0].update(outcome=1), id="outcome-disagrees-with-high"),
        pytest.param(lambda d: d["items"][0].update(outcome=2), id="outcome-not-binary"),
        pytest.param(lambda d: d["items"][0].update(p_ref=1.2), id="p_ref-out-of-range"),
        pytest.param(lambda d: d["items"][0].update(p_ref=float("nan")), id="p_ref-nan"),
        pytest.param(lambda d: d["items"][0].update(date="Dec 14"), id="bad-date"),
        pytest.param(lambda d: d["items"][0].update(threshold_f=True), id="bool-threshold"),
        pytest.param(lambda d: d["items"][0].update(threshold_f=66.5), id="float-threshold"),
        pytest.param(lambda d: d["items"][0].pop("city"), id="no-city"),
        pytest.param(lambda d: d["items"][0]["sources"].pop("cli_text"), id="no-source"),
    ],
)
def test_parse_deck_fails_closed(raw_doc: dict[str, Any], change) -> None:
    with pytest.raises(ReplayDataError):
        parse_deck(_broken(raw_doc, change))


@pytest.mark.parametrize("raw", [None, [], "deck"])
def test_parse_deck_rejects_non_objects(raw: Any) -> None:
    with pytest.raises(ReplayDataError):
        parse_deck(raw)


def test_load_deck_missing_or_invalid_file(tmp_path) -> None:
    with pytest.raises(ReplayDataError):
        load_deck(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ReplayDataError):
        load_deck(bad)


# ------------------------------------------------------------------------------------------- blind prompt


def test_prompt_carries_no_hidden_field() -> None:
    names = {f.name for f in fields(ReplayPrompt)}
    assert not names & HIDDEN_UNTIL_ANSWER
    # badge + anchor name are labels (the precomputed badge, "NBM"/"GFS"), never a hidden number (T19)
    assert names == set(replay.PROMPT_ITEM_FIELDS) | {"number", "total", "badge", "anchor_name"}
    assert set(replay.prompt_field_names()) == names


def test_prompt_for_each_item_holds_only_visible_values(deck: replay.ReplayDeck) -> None:
    for index, item in enumerate(deck.items):
        prompt = prompt_for(deck, index)
        assert (prompt.number, prompt.total) == (index + 1, 3)
        assert (prompt.id, prompt.city, prompt.station, prompt.threshold_f) == (
            item.id, item.city, item.station, item.threshold_f)
        values = {repr(getattr(prompt, f.name)) for f in fields(prompt)}
        assert repr(item.date) not in values and repr(item.p_ref) not in values


def test_first_step_is_question_one_with_no_history(deck: replay.ReplayDeck) -> None:
    step = first_step(deck)
    assert step.prompt == prompt_for(deck, 0)
    assert (step.reveal, step.summary, step.answers, step.error) == (None, None, "", None)


# ------------------------------------------------------------------------------------------------ input


@pytest.mark.parametrize(
    ("text", "value"),
    [("65", 65), (" 65 ", 65), ("65%", 65), ("0", 0), ("100", 100), ("007", 7), ("100 %", 100)],
)
def test_parse_percent_accepts_whole_percents(text: str, value: int) -> None:
    assert parse_percent(text) == value


@pytest.mark.parametrize(
    ("text", "message"),
    [("", MSG_EMPTY), ("   ", MSG_EMPTY), (None, MSG_EMPTY), ("%", MSG_EMPTY), ("101", MSG_NOT_WHOLE),
     ("-5", MSG_NOT_WHOLE), ("65.5", MSG_NOT_WHOLE), ("0.65", MSG_NOT_WHOLE), ("abc", MSG_NOT_WHOLE),
     ("1000", MSG_NOT_WHOLE), ("6 5", MSG_NOT_WHOLE), ("６５", MSG_NOT_WHOLE)],
)
def test_parse_percent_rejects_everything_else(text: str | None, message: str) -> None:
    with pytest.raises(ReplayInputError) as info:
        parse_percent(text)
    assert info.value.message == message


def test_answers_round_trip(deck: replay.ReplayDeck) -> None:
    history = [(deck.items[0], 30), (deck.items[1], 0)]
    text = serialize_answers(history)
    assert text == "v1-1:30,v1-2:0"
    assert parse_answers(deck, text) == history
    assert parse_answers(deck, "") == [] and parse_answers(deck, None) == []


@pytest.mark.parametrize(
    "text",
    ["v1-2:30", "v1-1:30,v1-3:40", "v1-1", "v1-1:", "v1-1:101", "v1-1:30,v1-2:40,v1-3:50,v1-1:60", "x" * 300,
     "v1-1:30,"],
)
def test_parse_answers_rejects_tampered_history(deck: replay.ReplayDeck, text: str) -> None:
    with pytest.raises(ReplayInputError):
        parse_answers(deck, text)


# ------------------------------------------------------------------------------------------- scoring + flow


def test_reveal_scores_against_the_stored_baseline(deck: replay.ReplayDeck) -> None:
    item = deck.items[0]  # KNYC Dec 14: T 66, high 65 → outcome 0, p_ref 0.27425…
    reveal = reveal_for(item, 30, 0, 3)
    assert reveal.p == pytest.approx(0.30)
    assert reveal.p_ref == item.p_ref
    assert reveal.brier == pytest.approx(0.09)
    assert reveal.brier_ref == pytest.approx(item.p_ref**2)
    assert reveal.brier_ref == pytest.approx(0.0752148, abs=1e-6)
    assert reveal.edge == pytest.approx(item.p_ref**2 - 0.09)
    assert not reveal.beat_baseline and not reveal.tied_baseline
    assert (reveal.date, reveal.observed_high_f, reveal.outcome) == (date(2026, 12, 14), 65, 0)


def test_reveal_extremes_and_a_win(deck: replay.ReplayDeck) -> None:
    item = deck.items[2]  # KMDW Dec 15: T 33, high 33 → outcome 1
    assert reveal_for(item, 100, 2, 3).brier == 0.0
    assert reveal_for(item, 0, 2, 3).brier == 1.0
    win = reveal_for(item, 90, 2, 3)
    assert win.edge == pytest.approx(brier(item.p_ref, 1) - 0.01)
    assert win.beat_baseline


def test_summary_means_by_hand(deck: replay.ReplayDeck) -> None:
    reveals = [reveal_for(deck.items[i], pc, i, 3) for i, pc in enumerate((30, 60, 70))]
    summary = summarize(reveals)
    p1, p2, p3 = (item.p_ref for item in deck.items)
    ref = [p1**2, p2**2, (1 - p3) ** 2]  # outcomes 0, 0, 1
    you = [0.09, 0.36, 0.09]
    assert summary.mean_brier == pytest.approx(sum(you) / 3)
    assert summary.mean_brier_ref == pytest.approx(sum(ref) / 3)
    assert summary.mean_edge == pytest.approx((sum(ref) - sum(you)) / 3)
    assert summary.beat_count == 0 and summary.total == 3
    with pytest.raises(ValueError):
        summarize([])


def test_answer_walks_the_deck_to_a_summary(deck: replay.ReplayDeck) -> None:
    step1 = answer(deck, "v1-1", "30", "")
    assert step1.reveal and step1.reveal.id == "v1-1"
    assert step1.prompt and step1.prompt.id == "v1-2" and step1.summary is None
    assert step1.answers == "v1-1:30"

    step2 = answer(deck, "v1-2", "60", step1.answers)
    assert step2.reveal and step2.reveal.id == "v1-2" and step2.prompt and step2.prompt.id == "v1-3"

    step3 = answer(deck, "v1-3", "70", step2.answers)
    assert step3.reveal and step3.reveal.id == "v1-3"
    assert step3.prompt is None and step3.summary is not None
    assert [r.id for r in step3.summary.reveals] == ["v1-1", "v1-2", "v1-3"]
    assert step3.answers == "v1-1:30,v1-2:60,v1-3:70"
    assert step3.badge == deck.badge


def test_bad_percent_reasks_the_same_question_and_keeps_history(deck: replay.ReplayDeck) -> None:
    step = answer(deck, "v1-2", "150", "v1-1:30")
    assert step.error == MSG_NOT_WHOLE
    assert step.reveal is None and step.prompt and step.prompt.id == "v1-2"
    assert step.answers == "v1-1:30"


@pytest.mark.parametrize(
    ("item_id", "answers"),
    [("v1-2", ""), ("v1-1", "v1-1:30"), ("nope", ""), (None, ""), ("v1-3", "v1-2:30"),
     ("v1-1", "v1-1:30,v1-2:60,v1-3:70")],
)
def test_out_of_step_answers_restart_at_question_one(deck: replay.ReplayDeck, item_id, answers: str) -> None:
    step = answer(deck, item_id, "50", answers)
    assert step.error == MSG_RESTART
    assert step.prompt == prompt_for(deck, 0)
    assert (step.reveal, step.summary, step.answers) == (None, None, "")

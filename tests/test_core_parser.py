"""Probability parser (SPEC §5.5, CORE-3): the 30-case table, the four extra cases, a property test, and edge cases
for temperature exclusion, unique-% preference, ambiguity, % precedence and negatives."""

from __future__ import annotations

import math
import random

import pytest

from app.core.parser import Parsed, parse_probability

# SPEC §5.5 table, verbatim: (input, value or None, reason when the spec names one)
SPEC_TABLE: list[tuple[str, float | None, str | None]] = [
    ("65", 0.65, None),
    ("65%", 0.65, None),
    (".65", 0.65, None),
    ("0.65", 0.65, None),
    ("65 feels warmer", 0.65, None),
    ("50/50", 0.50, None),
    ("coin flip", 0.50, None),
    ("65 percent", 0.65, None),
    ("PLAY", None, None),
    ("150", None, None),
    ("lol", None, None),
    ("30pct", 0.30, None),
    ("9", 0.09, None),
    ("fifty fifty", 0.50, None),
    ("99.9", 0.999, None),
    ("I think 70, maybe 75", None, "ambiguous"),
    ("100", 1.00, None),
    ("0", 0.00, None),
    ("1", 0.01, None),
    ("1.0", 1.00, None),
    ("65.5", 0.655, None),
    ("  42 %  ", 0.42, None),
    ("yes", None, "yes_no"),
    ("no", None, "yes_no"),
    ("-5", None, None),
    ("", None, None),
    ("Toss up", 0.50, None),
    ("0.9", 0.90, None),
    ("100%", 1.00, None),
    (".5", 0.50, None),
]

SPEC_EXTRAS: list[tuple[str, float]] = [
    ("45F? I'd say 30", 0.30),
    ("45°F? I'd say 30%", 0.30),
    ("70for sure", 0.70),
    ("0.5%", 0.005),
]


def test_spec_table_has_thirty_cases():
    assert len(SPEC_TABLE) == 30
    assert len({text for text, _, _ in SPEC_TABLE}) == 30


@pytest.mark.parametrize(("text", "expected", "reason"), SPEC_TABLE)
def test_spec_table(text, expected, reason):
    parsed = parse_probability(text)
    if expected is None:
        assert parsed.value is None
        assert not parsed.ok
    else:
        assert parsed.value == pytest.approx(expected, abs=1e-12)
        assert parsed.ok
    if reason is not None:
        assert parsed.reason == reason


@pytest.mark.parametrize(("text", "expected"), SPEC_EXTRAS)
def test_spec_extras(text, expected):
    assert parse_probability(text).value == pytest.approx(expected, abs=1e-12)


def test_every_integer_is_a_percent():
    for n in range(101):
        assert parse_probability(str(n)).value == n / 100, n
        assert parse_probability(f"{n}%").value == n / 100, n
        assert parse_probability(f"I'd say {n} percent").value == n / 100, n


def test_values_are_exact_decimal_conversions():
    # Decimal arithmetic: the stored float is the nearest double to the decimal the player typed
    assert parse_probability("99.9").value == 0.999
    assert parse_probability("65.5").value == 0.655
    assert parse_probability("0.5%").value == 0.005


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("PLAY", "no_number"),
        ("lol", "no_number"),
        ("150", "out_of_range"),
        ("-5", "out_of_range"),
        ("I think 70, maybe 75", "ambiguous"),
        ("yes", "yes_no"),
    ],
)
def test_failure_reasons(text, reason):
    assert parse_probability(text) == Parsed(None, reason)


def test_none_input_is_empty():
    assert parse_probability(None) == Parsed(None, "empty")


def test_success_reasons():
    assert parse_probability("65").reason == "percent"
    assert parse_probability("65%").reason == "percent"
    assert parse_probability(".65").reason == "fraction"
    assert parse_probability("coin flip").reason == "phrase"


# --- temperature exclusion (word-bounded °[FC]? | [FC]\b) ------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("45F? I'd say 30", 0.30),
        ("45f 60", 0.60),
        ("42°F, maybe 55", 0.55),
        ("38.5°F so 40%", 0.40),
        ("it said 41° — 35", 0.35),
        ("7C or so, 20", 0.20),
        ("45 degrees? 70", 0.70),
        ("70for sure", 0.70),  # "F" inside a word is not a temperature unit
        ("70 for sure", 0.70),
        ("65 chance", 0.65),
    ],
)
def test_temperatures_are_ignored(text, expected):
    assert parse_probability(text).value == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize("text", ["45F", "42°F", "38.5°F", "45 degrees", "high of 41F?"])
def test_only_a_temperature_is_no_number(text):
    assert parse_probability(text) == Parsed(None, "no_number")


# --- unique % preference, ambiguity, % precedence, negatives ---------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("NBM says 44 but I'd go 60%", 0.60),
        ("3 days of rain, 25 pct", 0.25),
        ("80 percent, 2 layers on", 0.80),
        ("65-70%", 0.70),  # the hyphen is a dash, not a minus sign
    ],
)
def test_unique_percent_token_wins(text, expected):
    assert parse_probability(text).value == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize("text", ["60% or 70%", "70 or 80", "between 0.6 and 0.7", "70-80", "Q2: 70"])
def test_several_numbers_without_a_unique_percent_are_ambiguous(text):
    assert parse_probability(text) == Parsed(None, "ambiguous")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("0.5%", 0.005), ("1.0%", 0.01), (".9%", 0.009), ("0.65", 0.65), ("1.5", 0.015), ("100.0", 1.0)],
)
def test_percent_marker_beats_decimal_fraction(text, expected):
    assert parse_probability(text).value == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize("text", ["-5", "-0.5", "-5%", "-.5", "it's -10"])
def test_negatives_are_rejected(text):
    assert parse_probability(text) == Parsed(None, "out_of_range")


@pytest.mark.parametrize("text", ["150", "100.1", "101%", "1000 percent"])
def test_above_one_hundred_is_rejected(text):
    assert parse_probability(text) == Parsed(None, "out_of_range")


def test_minus_zero_is_plain_zero():
    value = parse_probability("-0").value
    assert value == 0.0 and math.copysign(1.0, value) == 1.0


# --- special phrases and yes/no --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["50/50", "50-50", "50 / 50", "fifty fifty", "Fifty-Fifty", "coin flip", "coinflip", "COIN-FLIP", "toss up",
     "toss-up", "it's a coin flip", "Toss up?", "toss up, 45F", "coin flip so 50%"],
)
def test_special_phrases_mean_one_half(text):
    assert parse_probability(text) == Parsed(0.5, "phrase")


@pytest.mark.parametrize("text", ["not a coin flip, 70", "toss up, maybe 60%", "50/50 or 30"])
def test_phrase_with_a_different_number_is_ambiguous(text):
    # D-005: a permanent lock must not pick between "0.5" and another number the player typed
    assert parse_probability(text) == Parsed(None, "ambiguous")


@pytest.mark.parametrize("text", ["150/500", "350-505"])
def test_fifty_inside_bigger_numbers_is_not_a_phrase(text):
    assert parse_probability(text).reason != "phrase"


@pytest.mark.parametrize("text", ["yes", "no", "Y", "n", "YES!", "no.", " yeah ", "nope", "nah", "yep"])
def test_bare_yes_no(text):
    assert parse_probability(text) == Parsed(None, "yes_no")


def test_yes_with_a_number_is_a_number():
    assert parse_probability("yes 70").value == pytest.approx(0.70)
    assert parse_probability("no way, 10%").value == pytest.approx(0.10)


def test_random_text_never_crashes_and_stays_in_range():
    rng = random.Random(20261217)
    alphabet = "0123456789.%-/ °FCfcpetrnyso,!?x"
    for _ in range(5000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 14)))
        parsed = parse_probability(text)
        assert parsed.ok == (parsed.value is not None)
        if parsed.value is not None:
            assert 0.0 <= parsed.value <= 1.0, text

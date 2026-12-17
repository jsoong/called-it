"""Nickname rules (SPEC §6.1 `POST /me/nickname`): ≤ 24 characters, a light word filter, nothing phone- or
email-shaped, whitespace tidied, empty clears."""

from __future__ import annotations

import pytest

from app.core.nickname import (
    ERROR_BLOCKED,
    ERROR_CHARACTERS,
    ERROR_CONTACT,
    ERROR_TOO_LONG,
    NICKNAME_MAX,
    clean_nickname,
    is_blocked,
)

DIGITS7 = "212" + "5550"  # seven digits, assembled so no phone-shaped literal sits in the repo


@pytest.mark.parametrize(("text", "value"), [
    ("Storm Chaser", "Storm Chaser"),
    ("  Storm \t  Chaser  ", "Storm Chaser"),
    ("Zoë", "Zoë"),
    ("O'Brien-2", "O'Brien-2"),
    ("j.doe_99", "j.doe_99"),
    ("Team 123456", "Team 123456"),  # six digits are fine
    ("x" * NICKNAME_MAX, "x" * NICKNAME_MAX),
    ("Better Forecaster", "Better Forecaster"),  # "bet" only as a whole word
    ("Hancock", "Hancock"),
    ("Cocktail Clouds", "Cocktail Clouds"),
])
def test_allowed(text: str, value: str) -> None:
    check = clean_nickname(text)
    assert check.ok and check.value == value and check.message is None


@pytest.mark.parametrize("text", [None, "", "   ", "\n\t"])
def test_empty_clears(text) -> None:
    check = clean_nickname(text)
    assert check.ok and check.value is None


@pytest.mark.parametrize(("text", "error"), [
    ("x" * (NICKNAME_MAX + 1), ERROR_TOO_LONG),
    (f"call {DIGITS7}", ERROR_CONTACT),
    (f"{DIGITS7[:3]}-{DIGITS7[3:]}", ERROR_CONTACT),
    ("me@example.com", ERROR_CONTACT),
    ("@handle", ERROR_CONTACT),
    ("<script>", ERROR_CHARACTERS),
    ("rain ☔", ERROR_CHARACTERS),
    ("http://x.co", ERROR_CHARACTERS),
    ("Baseline", ERROR_BLOCKED),
    ("the crowd", ERROR_BLOCKED),
    ("Raw Sims", ERROR_BLOCKED),
    ("odds maker", ERROR_BLOCKED),
    ("B3T king", ERROR_BLOCKED),
    ("sh1t storm", ERROR_BLOCKED),
    ("Admin", ERROR_BLOCKED),
])
def test_rejected(text: str, error: str) -> None:
    check = clean_nickname(text)
    assert not check.ok and check.error == error and check.value is None and check.message


def test_blocked_fragments_catch_words_glued_together() -> None:
    assert is_blocked("xxSHITxx") and not is_blocked("Sunny Side")

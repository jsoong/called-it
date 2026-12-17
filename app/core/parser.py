"""Probability parser for player answers (SPEC §5.5, CORE-3). Regex only, zero LLM.

`parse_probability(text)` returns `Parsed(value, reason)`. `value` is a float in [0, 1] or `None`; `reason` says why,
so the bot and web form can ask once, politely, for a 0–100% number. Rules, in order:

1. Empty text → `None` (`empty`).
2. Special phrases (`50/50`, `50-50`, `fifty fifty`, `coin flip`, `coinflip`, `toss up`, case-insensitive) → 0.50,
   unless the rest of the message names a different probability, which is `ambiguous` (see D-005).
3. Bare yes/no (`yes`, `no`, `y`, `n`, and `yeah`/`yep`/`yup`/`nope`/`nah`) → `None` (`yes_no`).
4. Numeric tokens, ignoring temperatures (`45F`, `42°F`, `38.5°F`, `45 degrees`):
   a unique `%`/`pct`/`percent` token wins; else exactly one token is needed (more → `ambiguous`, none → `no_number`).
5. The chosen token: `< 0` or `> 100` → `out_of_range`. Marked percent → `/100`. A decimal `≤ 1.0` → fraction.
   Anything else → `/100`.

Values are computed with `Decimal` so `"99.9"` gives exactly `float("0.999")`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

REASON_PHRASE = "phrase"
REASON_PERCENT = "percent"
REASON_FRACTION = "fraction"
REASON_EMPTY = "empty"
REASON_YES_NO = "yes_no"
REASON_NO_NUMBER = "no_number"
REASON_AMBIGUOUS = "ambiguous"
REASON_OUT_OF_RANGE = "out_of_range"

_PHRASE = re.compile(
    r"(?<![0-9.])50\s*[/-]\s*50(?![0-9])"
    r"|\bfifty[\s-]*fifty\b"
    r"|\bcoin[\s-]*flip\b"
    r"|\btoss[\s-]*up\b",
    re.IGNORECASE,
)
_YES_NO = re.compile(r"^\s*(?:yes|yeah|yep|yup|y|no|nope|nah|n)\s*[.!?]*\s*$", re.IGNORECASE)
# A minus sign counts only at the start of a token (so "65-70%" reads as 65 and 70%, not 65 and -70).
_NUMBER = re.compile(r"(?:(?<![\w.])-)?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
# Temperatures quoted back from the prompt: "45F", "42°F", "38.5°F", "45° F", "45 degrees".
_TEMPERATURE_SUFFIX = re.compile(r"\s*[°º]\s*[FC]?|[FC]\b|\s*deg(?:ree)?s?\b", re.IGNORECASE)
_PERCENT_SUFFIX = re.compile(r"\s*(?:[%％]|pct\b|per\s?cent\b)", re.IGNORECASE)

_HUNDRED = Decimal(100)


@dataclass(frozen=True)
class Parsed:
    """Parser result: `value` in [0, 1] (unclipped, never rounded) or `None`, plus the `reason`."""

    value: float | None
    reason: str

    @property
    def ok(self) -> bool:
        """True when the text gave a usable probability."""
        return self.value is not None


@dataclass(frozen=True)
class _Token:
    text: str
    percent: bool


def parse_probability(text: str | None) -> Parsed:
    """Read a probability from a player's message (SPEC §5.5). Deterministic; never guesses between numbers."""
    if text is None or not text.strip():
        return Parsed(None, REASON_EMPTY)

    if _PHRASE.search(text):
        rest = _parse_numbers(_PHRASE.sub(" ", text))
        if rest.reason == REASON_NO_NUMBER or rest.value == 0.5:
            return Parsed(0.5, REASON_PHRASE)
        return Parsed(None, REASON_AMBIGUOUS)

    if _YES_NO.match(text):
        return Parsed(None, REASON_YES_NO)

    return _parse_numbers(text)


def _parse_numbers(text: str) -> Parsed:
    candidates = _candidate_tokens(text)
    if not candidates:
        return Parsed(None, REASON_NO_NUMBER)
    marked = [token for token in candidates if token.percent]
    if len(marked) == 1:
        chosen = marked[0]
    elif len(candidates) == 1:
        chosen = candidates[0]
    else:
        return Parsed(None, REASON_AMBIGUOUS)
    return _convert(chosen)


def _candidate_tokens(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    for match in _NUMBER.finditer(text):
        if _TEMPERATURE_SUFFIX.match(text, match.end()):
            continue
        tokens.append(_Token(match.group(), percent=bool(_PERCENT_SUFFIX.match(text, match.end()))))
    return tokens


def _convert(token: _Token) -> Parsed:
    value = Decimal(token.text) + 0  # "+ 0" turns "-0" into 0, so no -0.0 is ever stored
    if value < 0 or value > _HUNDRED:
        return Parsed(None, REASON_OUT_OF_RANGE)
    if token.percent:
        return Parsed(float(value / _HUNDRED), REASON_PERCENT)
    if "." in token.text and value <= 1:
        return Parsed(float(value), REASON_FRACTION)
    return Parsed(float(value / _HUNDRED), REASON_PERCENT)

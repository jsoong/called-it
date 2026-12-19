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
6. v4 (T21, D-038), only when rules 4–5 found no usable number (`ambiguous` or `no_number`), so every text the
   rules above read keeps exactly its value:
   - one chance written as a ratio, `7 out of 10`, `1 in 3`, `3/4`, `65/100` → N / M (`ratio`): N ≤ M, M from 2 to
     100 (`/` only with M in 2, 3, 4, 5, 10, 100, so a date like `12/19` never reads as a chance), and no other
     number in the text;
   - one number written in words, `seventy`, `sixty-five percent`, `a hundred`, `zero chance` → `/100` (`words`).
     A tens/teens/hundred word counts anywhere; a single digit word (`one`, `five`) only with `%`/`percent`/`chance`
     after it or as the whole text, so "no one knows" stays `no_number`. Two such words → `ambiguous`.
   `parse_probability(text, extended=False)` is the v3 parser (rules 1–5), kept for the before/after usage metric.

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
REASON_RATIO = "ratio"  # v4 (T21): "7 out of 10", "1 in 3", "3/4"
REASON_WORDS = "words"  # v4 (T21): "seventy", "sixty-five percent"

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

# v4 (T21, D-038): one chance written as a ratio or in words, tried only when the digit rules found no usable number.
_RATIO = re.compile(
    r"(?<![\w.])(?P<n>[0-9]{1,3})\s*(?:(?P<slash>/)|\bout\s+of\b|\bin\b)\s*(?P<m>[0-9]{1,3})(?![\w.%％°º])",
    re.IGNORECASE,
)
_SLASH_DENOMINATORS = frozenset({2, 3, 4, 5, 10, 100})
_RATIO_DENOMINATORS = range(2, 101)
_UNIT_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
               "nine": 9}
_TEEN_WORDS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
               "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS_WORDS = {"twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
               "eighty": 80, "ninety": 90}
_UNITS_1_9 = "one|two|three|four|five|six|seven|eight|nine"
_WORD_NUMBER = re.compile(
    r"\b(?:(?P<hundred>(?:(?:one|a)[\s-]+)?hundred)"
    rf"|(?P<tens>{'|'.join(_TENS_WORDS)})(?:[\s-]*(?P<tens_unit>{_UNITS_1_9}))?"
    rf"|(?P<teen>{'|'.join(_TEEN_WORDS)})"
    rf"|(?P<unit>{'|'.join(_UNIT_WORDS)}))\b",
    re.IGNORECASE,
)
# A temperature in words may have a space before the unit ("forty F"): "forty for sure" still has no unit.
_WORD_TEMPERATURE_SUFFIX = re.compile(r"\s*(?:[°º]\s*[FC]?|[FC]\b|deg(?:ree)?s?\b)", re.IGNORECASE)
_WORD_MARK_SUFFIX = re.compile(r"\s*(?:[%％]|pct\b|per\s?cent\b|chance\b)", re.IGNORECASE)
_ALNUM = re.compile(r"[A-Za-z0-9]")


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


def parse_probability(text: str | None, *, extended: bool = True) -> Parsed:
    """Read a probability from a player's message (SPEC §5.5). Deterministic; never guesses between numbers.

    `extended=False` is the v3 parser (no ratios, no number words); the default adds them (rule 6, D-038) only where
    v3 found no usable number, so a text v3 reads always gets the same value."""
    if text is None or not text.strip():
        return Parsed(None, REASON_EMPTY)

    if _PHRASE.search(text):
        rest = _parse_numbers(_PHRASE.sub(" ", text))
        if rest.reason == REASON_NO_NUMBER or rest.value == 0.5:
            return Parsed(0.5, REASON_PHRASE)
        return Parsed(None, REASON_AMBIGUOUS)

    if _YES_NO.match(text):
        return Parsed(None, REASON_YES_NO)

    parsed = _parse_numbers(text)
    if extended and parsed.reason == REASON_AMBIGUOUS:
        return _parse_ratio(text) or parsed
    if extended and parsed.reason == REASON_NO_NUMBER:
        return _parse_words(text) or parsed
    return parsed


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


def _parse_ratio(text: str) -> Parsed | None:
    """One ratio ("7 out of 10", "1 in 3", "3/4") and no other number → N / M; anything else → `None`."""
    matches = list(_RATIO.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    if _candidate_tokens(text[:match.start()] + " " + text[match.end():]):
        return None
    numerator, denominator = int(match["n"]), int(match["m"])
    allowed = _SLASH_DENOMINATORS if match["slash"] else _RATIO_DENOMINATORS
    if denominator not in allowed or numerator > denominator:
        return None
    return Parsed(float(Decimal(numerator) / Decimal(denominator)), REASON_RATIO)


def _parse_words(text: str) -> Parsed | None:
    """One number written in words → `/100`; two → `ambiguous`; none (or only prose like "no one") → `None`."""
    found: list[tuple[int, bool]] = []  # (value, marked with %/percent/chance)
    for match in _WORD_NUMBER.finditer(text):
        if _WORD_TEMPERATURE_SUFFIX.match(text, match.end()):
            continue
        marked = bool(_WORD_MARK_SUFFIX.match(text, match.end()))
        alone = not _ALNUM.search(text[:match.start()] + text[match.end():])
        if match["unit"] is not None and not (marked or alone):
            continue  # "no one knows", "five more minutes": a digit word in prose isn't an answer
        found.append((_word_value(match), marked))
    marked_values = [value for value, marked in found if marked]
    if len(marked_values) == 1:
        value = marked_values[0]
    elif len(found) == 1:
        value = found[0][0]
    elif found:
        return Parsed(None, REASON_AMBIGUOUS)
    else:
        return None
    return Parsed(float(Decimal(value) / _HUNDRED), REASON_WORDS)


def _word_value(match: re.Match[str]) -> int:
    if match["hundred"] is not None:
        return 100
    if match["tens"] is not None:
        unit = match["tens_unit"]
        return _TENS_WORDS[match["tens"].lower()] + (_UNIT_WORDS[unit.lower()] if unit else 0)
    if match["teen"] is not None:
        return _TEEN_WORDS[match["teen"].lower()]
    return _UNIT_WORDS[match["unit"].lower()]

"""Nickname rules for the optional web nickname (SPEC §6.1 `POST /me/nickname`). Pure, no I/O.

`clean_nickname(text)` returns `NicknameCheck(value, error)`:
- whitespace is trimmed and collapsed; an empty result clears the nickname (`value=None`, no error);
- at most 24 characters; letters (any script), digits, spaces and `. _ - '` only;
- nothing phone-shaped (7 or more digits in total) and nothing email-shaped (`@`), so a nickname can't carry contact
  details onto the leaderboard (NFR-4);
- a light word filter: a short list of slurs and obscenities, the names of the non-human leaderboard rows (so nobody
  poses as the baseline or an AI model) and the trading words the product never uses (NFR-5), matched on the
  lowercased text with common digit swaps undone (`0→o`, `1→i`, `3→e`, `4→a`, `5→s`, `7→t`, `@→a`, `$→s`).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

NICKNAME_MAX = 24
MAX_DIGITS = 6  # 7+ digits could be a phone number

ERROR_TOO_LONG = "too_long"
ERROR_CHARACTERS = "characters"
ERROR_CONTACT = "contact"
ERROR_BLOCKED = "blocked"

MESSAGES: dict[str, str] = {
    ERROR_TOO_LONG: f"Keep it to {NICKNAME_MAX} characters or fewer.",
    ERROR_CHARACTERS: "Use letters, numbers, spaces, dots, dashes, underscores or apostrophes.",
    ERROR_CONTACT: "No phone numbers or email addresses, please. Nicknames show on the leaderboard.",
    ERROR_BLOCKED: "Please pick a different nickname.",
}

_ALLOWED = re.compile(r"^[\w .'\-]+$")  # \w covers letters of any script, digits and "_"
_SPACES = re.compile(r"\s+")
_SWAPS = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
# Whole-word matches on the normalized text (letters only, single spaces).
_BLOCKED_WORDS = (
    # trading words (NFR-5) and the non-human leaderboard rows (no impersonation)
    "bet", "bets", "betting", "odds", "wager", "wagers", "wagering", "baseline", "crowd", "raw sims", "admin",
    "autopilot", "called it", "nws", "nebius", "llama", "qwen",
    # a light list of slurs and obscenities
    "fuck", "fucker", "shit", "cunt", "bitch", "asshole", "dick", "cock", "pussy", "nigger", "nigga", "faggot", "fag",
    "retard", "whore", "slut", "nazi", "hitler",
)
# Substrings that are blocked even inside other words (no innocent English word contains them).
_BLOCKED_FRAGMENTS = ("fuck", "cunt", "nigg", "fagg", "shit")


@dataclass(frozen=True)
class NicknameCheck:
    """`value` to store (None clears it) when `error` is None; otherwise an `ERROR_*` code and nothing to store."""

    value: str | None
    error: str | None = None

    @property
    def ok(self) -> bool:
        """True when the nickname can be stored (or cleared)."""
        return self.error is None

    @property
    def message(self) -> str | None:
        """What to tell the player when it can't be stored."""
        return MESSAGES.get(self.error) if self.error else None


def _normalized_words(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text.lower().translate(_SWAPS))
    letters = "".join(ch if ch.isalpha() else " " for ch in folded if not unicodedata.combining(ch))
    return _SPACES.sub(" ", letters).strip()


def is_blocked(text: str) -> bool:
    """True when `text` contains a blocked word (whole word, digit swaps undone) or a blocked fragment."""
    words = _normalized_words(text)
    squashed = words.replace(" ", "")
    if any(fragment in squashed for fragment in _BLOCKED_FRAGMENTS):
        return True
    return any(re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", words) for word in _BLOCKED_WORDS)


def clean_nickname(text: str | None) -> NicknameCheck:
    """Validate a nickname (see the module docstring). Empty → clear it."""
    value = _SPACES.sub(" ", unicodedata.normalize("NFC", text or "")).strip()
    if not value:
        return NicknameCheck(None)
    if len(value) > NICKNAME_MAX:
        return NicknameCheck(None, ERROR_TOO_LONG)
    if "@" in value or sum(ch.isdigit() for ch in value) > MAX_DIGITS:
        return NicknameCheck(None, ERROR_CONTACT)
    if not _ALLOWED.fullmatch(value):
        return NicknameCheck(None, ERROR_CHARACTERS)
    if is_blocked(value):
        return NicknameCheck(None, ERROR_BLOCKED)
    return NicknameCheck(value)

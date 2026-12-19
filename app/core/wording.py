"""Words players must never see (NFR-5, I5): trading language. Pure; used by the SMS message builder to refuse a text
before it goes out (the invariant checker scans the copy files themselves, so the pattern lives here)."""

from __future__ import annotations

import re

BANNED_WORDS = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)


def has_banned_word(text: str) -> bool:
    """True when `text` contains a banned word on word boundaries ("better" is fine)."""
    return bool(BANNED_WORDS.search(text or ""))

"""Phone privacy (NFR-4): normalize a number to E.164 and hash it with a secret salt. Pure, no I/O.

`players` stores only `sha256(salt + E.164)`, never the number. The salt is `PHONE_HASH_SALT`; without it we refuse
to hash (an unsalted hash of a 10-digit number is trivially reversible).
"""

from __future__ import annotations

import hashlib
import re

_SEPARATORS = re.compile(r"[\s().\-]")
_DIGITS = re.compile(r"\d+")


def normalize_e164(phone: str) -> str:
    """`phone` as E.164 (`+` and 8–15 digits). US numbers without a country code get `+1`.

    Accepts spaces, dots, dashes and parentheses. Raises `ValueError` for anything else (letters, too short/long).
    """
    compact = _SEPARATORS.sub("", phone.strip())
    has_plus = compact.startswith("+")
    digits = compact[1:] if has_plus else compact
    if not _DIGITS.fullmatch(digits or "x"):
        raise ValueError("not a phone number")
    if not has_plus:
        if len(digits) == 10:
            digits = "1" + digits
        elif not (len(digits) == 11 and digits.startswith("1")):
            raise ValueError("not a phone number: add the country code")
    if not 8 <= len(digits) <= 15 or digits.startswith("0"):
        raise ValueError("not a phone number")
    return "+" + digits


def phone_hash(phone: str, salt: str) -> str:
    """Hex `sha256(salt + E.164)` of `phone` — the only phone-derived value we store (`players.phone_hash`).

    Raises `ValueError` when `salt` is empty or `phone` isn't a phone number.
    """
    if not salt:
        raise ValueError("PHONE_HASH_SALT is not set: refusing to store an unsalted phone hash")
    return hashlib.sha256((salt + normalize_e164(phone)).encode("utf-8")).hexdigest()

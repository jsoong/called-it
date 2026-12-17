"""Player helpers that need settings. More player logic (web cookie, SMS opt-in) arrives with T07/T12."""

from __future__ import annotations

from app.config import Settings
from app.core.privacy import phone_hash


def phone_hash_for(settings: Settings, phone: str) -> str:
    """Salted hash of `phone` with `PHONE_HASH_SALT` (SPEC §4 `players.phone_hash`).

    Raises `ValueError` when the salt is unset (fail closed: no unsalted hashes) or `phone` is not a number.
    """
    salt = settings.phone_hash_salt.get_secret_value() if settings.phone_hash_salt else ""
    return phone_hash(phone, salt)

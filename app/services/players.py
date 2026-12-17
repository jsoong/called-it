"""Player identity: the salted phone hash (SMS, T12) and the anonymous web cookie (T10, WEB-3).

Web identity (SPEC §6.1): a random 128-bit token in the `ci_player` cookie maps to `players.web_token`. A browser
without a known token is anonymous until it does something worth remembering (locks an answer or saves a nickname);
only then is a player row created, always with a token minted here — a token the browser made up is never adopted,
so nobody can pick another visitor's identity in advance.

SMS contact budget (LINQ-8, `/status`): `contact_counts` is the one rule for "how many public players hold a place
under `PUBLIC_PLAYER_CAP`" — non-tester SMS players who are not `capped` (a STOPped player still used a contact).
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.nickname import NicknameCheck, clean_nickname
from app.core.privacy import phone_hash
from app.models import Player
from app.timeutil import as_utc

WEB_COOKIE = "ci_player"
WEB_COOKIE_MAX_AGE_S = 30 * 24 * 3600  # 30 days (SPEC §6.1)
CHANNEL_WEB = "web"
CHANNEL_SMS = "sms"
STATUS_CAPPED = "capped"
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SOURCE_TAG = re.compile(r"[A-Za-z0-9_-]{1,32}")


def phone_hash_for(settings: Settings, phone: str) -> str:
    """Salted hash of `phone` with `PHONE_HASH_SALT` (SPEC §4 `players.phone_hash`).

    Raises `ValueError` when the salt is unset (fail closed: no unsalted hashes) or `phone` is not a number.
    """
    salt = settings.phone_hash_salt.get_secret_value() if settings.phone_hash_salt else ""
    return phone_hash(phone, salt)


def new_web_token() -> str:
    """A fresh cookie token: 128 random bits, URL-safe (22 characters)."""
    return secrets.token_urlsafe(16)


def clean_source_tag(text: str | None) -> str | None:
    """A `?ref=` invite tag (USR-3) as stored: letters, digits, `-`, `_`, at most 32 characters, uppercased; else
    `None`."""
    value = (text or "").strip()
    return value.upper() if _SOURCE_TAG.fullmatch(value) else None


def web_player(session: Session, token: str | None) -> Player | None:
    """The web player holding cookie `token`, or `None` (no cookie, a malformed one, or one we never issued)."""
    if not token or not _TOKEN.fullmatch(token):
        return None
    query = select(Player).where(Player.web_token == token, Player.channel == CHANNEL_WEB)
    return session.scalars(query.limit(1)).first()


def ensure_web_player(session: Session, token: str | None, now: datetime,
                      source_tag: str | None = None) -> tuple[Player, bool]:
    """`(player, created)`: the player behind `token`, or a new anonymous web player with a freshly minted token
    (and the cleaned `source_tag`). `last_seen_at` is set to `now` either way."""
    player = web_player(session, token)
    created = player is None
    if player is None:
        player = Player(channel=CHANNEL_WEB, web_token=new_web_token(), status="active", is_tester=False,
                        source_tag=clean_source_tag(source_tag), created_at=as_utc(now))
        session.add(player)
    player.last_seen_at = as_utc(now)
    session.flush()
    return player, created


def set_nickname(player: Player, text: str | None) -> NicknameCheck:
    """Validate `text` (`app.core.nickname`) and store it on `player` when allowed (empty clears it)."""
    check = clean_nickname(text)
    if check.ok:
        player.nickname = check.value
    return check


@dataclass(frozen=True)
class ContactCounts:
    """SMS contacts by kind: `public` toward the cap, `testers` (judges/testers, outside the cap), `capped` (turned
    away to the web), and the `cap` itself (`PUBLIC_PLAYER_CAP`)."""

    public: int
    testers: int
    capped: int
    cap: int


def contact_counts(session: Session, cap: int) -> ContactCounts:
    """Count SMS players: public = not a tester and not capped (active or stopped); testers; capped."""

    def count(*where: object) -> int:
        return int(session.scalar(select(func.count(Player.id)).where(Player.channel == CHANNEL_SMS, *where)) or 0)

    return ContactCounts(
        public=count(Player.is_tester.is_(False), Player.status != STATUS_CAPPED),
        testers=count(Player.is_tester.is_(True)),
        capped=count(Player.is_tester.is_(False), Player.status == STATUS_CAPPED),
        cap=cap,
    )

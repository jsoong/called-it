"""T22 hardening: the blind and privacy scans the earlier cards left open.

- Blind (I1) on **POST routes**: every form a visitor can post (bad answers, a wrong or closed question id, a
  nickname, a replay answer) answers without a hidden number of an open question. POST routes are enumerated, so a
  new one must be added here.
- Blind (I1) on **texts**: a text player who hasn't locked gets no hidden number in any reply (HELP, RULES, SCORE,
  WEB, PLAY, chatter, yes/no); after locking D1, the reveal shows D1's numbers but nothing of D2.
- Privacy (I4) on **every GET route, admin included** (with the bearer token): after real texters played through the
  bot, no page, JSON or export shows a sender's phone number in any format, a chat id or a phone hash.
"""

from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import select

from app.models import Player
from app.services import play
from tests.linq_bot_fakes import FakeLinq, make_client, say, seed_round
from tests.linq_fakes import fake_phone
from tests.slate_fakes import add_player, utc
from tests.test_blind_routes import (  # noqa: F401  (blind_app is a fixture)
    VIEWER_TOKEN,
    blind_app,
    count_patterns,
    find_leaks,
    get_routes,
    hidden_patterns,
    iter_routes,
    probability_patterns,
    seed_open_questions,
)
from tests.weather_fakes import FakeClock

ADMIN = "admin-" + "token-" + "for-hardening-scans"
PHONE_SHAPES = (re.compile(r"\+1\d{10}"),
                re.compile(r"(?<!\d)(?:\+?1[-.\s])?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"))


# ================================================================================================ POST routes (I1)
POSTS_SCANNED = {"/live/answer", "/me/nickname", "/replay/answer"}
POSTS_NOT_FOR_VISITORS = {"/webhooks/linq"}  # signed Linq traffic only (unsigned → 401, tested in test_linq_webhook)


def test_every_visitor_post_route_is_in_the_blind_scan(blind_app) -> None:  # noqa: F811
    app, _ = blind_app
    posts = {path for path, methods in iter_routes(app.routes) if "POST" in methods and not path.startswith("/admin")}
    assert posts == POSTS_SCANNED | POSTS_NOT_FOR_VISITORS, "add new POST routes to the blind scan"


def test_no_post_answer_leaks_an_open_questions_numbers(blind_app) -> None:  # noqa: F811
    app, client = blind_app
    ids = seed_open_questions(app)
    hidden = hidden_patterns()
    deck = app.state.replay_deck
    forms = [
        ("/live/answer", {"question_id": str(ids["d1"]), "p": "lol"}),
        ("/live/answer", {"question_id": str(ids["d1"]), "p": "yes"}),
        ("/live/answer", {"question_id": str(ids["d1"]), "p": "70 or 80"}),
        ("/live/answer", {"question_id": str(ids["d2"]), "p": "150"}),
        ("/live/answer", {"question_id": "999999", "p": "50"}),
        ("/live/answer", {"question_id": "", "p": ""}),
        ("/live/answer", {"question_id": str(ids["d1"]), "prompt_snapshot_id": "999999", "p": "abc"}),
        ("/me/nickname", {"nickname": "Sky Watcher", "next": "/live"}),
        ("/me/nickname", {"nickname": "call " + fake_phone(3), "next": "/me"}),
        ("/replay/answer", {"item_id": deck.items[0].id if deck else "", "p": "50", "answers": ""}),
    ]
    leaks: list[str] = []
    for path, form in forms:
        for headers in ({}, {"HX-Request": "true"}):
            for cookies in ({"ci_player": VIEWER_TOKEN}, {}):
                client.cookies.clear()
                for name, value in cookies.items():
                    client.cookies.set(name, value)
                response = client.post(path, data=form, headers=headers, follow_redirects=True)
                assert response.status_code < 500, (path, form, response.status_code)
                leaks += [f"{path} {form} {headers} {cookies}: {leak}" for leak in find_leaks(response.text, hidden)]
    assert leaks == [], "\n".join(leaks)
    with app.state.session_factory() as session:  # none of those posts locked anything for the viewer
        from app.models import Forecast

        assert session.scalars(select(Forecast).where(Forecast.player_id == ids["viewer"])).first() is None


# ======================================================================================================= texts (I1)
ROUND_PS = {"d1": (0.3712, 0.4268), "d2": (0.6834,), "models_d1": (0.6421, 0.1987), "models_d2": (0.5263,)}
ROUND_K = {"d1": (23, 29), "d2": (61,)}
CROWD = (0.55, 0.62, 0.71)


def round_hidden(which: str) -> dict[str, list[re.Pattern[str]]]:
    """Hidden-number patterns of `seed_round`'s D1 or D2 (baseline, raw sims, model picks, D1's crowd)."""
    hidden: dict[str, list[re.Pattern[str]]] = {}
    for p in ROUND_PS[which]:
        hidden[f"{which} p_ref {p}"] = probability_patterns(p)
    for k in ROUND_K[which]:
        hidden[f"{which} raw {k}/82"] = probability_patterns(k / 82) + count_patterns(k, 82)
    for p in ROUND_PS[f"models_{which}"]:
        hidden[f"{which} model {p}"] = probability_patterns(p)
    if which == "d1":
        hidden["d1 crowd"] = probability_patterns(sum(CROWD) / len(CROWD))
    return hidden


def texts_to(fake: FakeLinq, chat: str) -> list[str]:
    return fake.texts(chat)


def test_no_text_before_a_lock_carries_a_hidden_number(tmp_path: Path, clean_env) -> None:
    clock = FakeClock(utc(2026, 12, 18, 15))
    fake = FakeLinq()
    with make_client(tmp_path, clock, fake) as client:
        ids = seed_round(client)
        with client.app.state.session_factory() as session:  # a crowd on D1 (web players)
            from app.models import Question

            d1 = session.get(Question, ids["d1"])
            for i, p in enumerate(CROWD):
                assert play.lock(session, player=add_player(session, token=f"crowd-{i}"), question=d1, p=p,
                                 lock_ts=utc(2026, 12, 18, 14, i)).ok
            session.commit()
        hidden = {**round_hidden("d1"), **round_hidden("d2")}
        for text in ("PLAY", "HELP", "RULES", "SCORE", "WEB", "lol", "yes", "70 or 80", "what is the baseline?"):
            clock.advance(seconds=30)
            say(client, text, chat="chat-blind")
        before = texts_to(fake, "chat-blind")
        assert len(before) >= 6 and "Reply" in before[0]  # chatter gets ASK_NUMBER once, then quiet (§6.2)
        assert [leak for text in before for leak in find_leaks(text, hidden)] == []

        clock.advance(seconds=30)
        say(client, "65", chat="chat-blind")
        after = texts_to(fake, "chat-blind")[len(before):]
        assert find_leaks("\n".join(after), {"d1 p_ref 0.4268": probability_patterns(0.4268)})  # the reveal
        assert [leak for text in after for leak in find_leaks(text, round_hidden("d2"))] == []  # NEXT: D2 prompt


# ============================================================================================ privacy (I4), all GETs
def phone_variants(number: str) -> list[str]:
    digits = number[2:]
    a, b, c = digits[:3], digits[3:6], digits[6:]
    return [digits, f"({a}) {b}-{c}", f"{a}-{b}-{c}", f"{a}.{b}.{c}", f"{a} {b} {c}"]


def test_no_route_shows_a_texters_number_chat_id_or_hash(tmp_path: Path, clean_env) -> None:
    clock = FakeClock(utc(2026, 12, 18, 15))
    fake = FakeLinq()
    senders = {f"chat-priv-{i}": fake_phone(10 + i) for i in range(3)}
    with make_client(tmp_path, clock, fake, admin_token=ADMIN) as client:
        seed_round(client)
        for chat, sender in senders.items():
            for text in ("PLAY", "65", "40", "FEEDBACK more cities please, text me at " + sender, "SCORE"):
                clock.advance(seconds=20)
                say(client, text, chat=chat, sender=sender)
        with client.app.state.session_factory() as session:
            texters = list(session.scalars(select(Player).where(Player.channel == "sms")))
            secrets = {p.linq_chat_id for p in texters} | {p.phone_hash for p in texters if p.phone_hash}
        assert len(texters) == 3 and all(p.phone_hash for p in texters)
        app = client.app
        ids = {"default": 1, "question_id": 1, "id": 1, "player_id": texters[0].id}
        routes = get_routes(app, ids) + ["/admin/export/replay?date=2026-12-18", "/leaderboard?cohort=testers"]
        leaks: list[str] = []
        seen = 0
        for path in routes:
            for headers in ({}, {"Authorization": f"Bearer {ADMIN}"}, {"HX-Request": "true"}):
                response = client.get(path, headers=headers)
                assert response.status_code < 500, (path, response.status_code)
                seen += 1
                text = response.text
                for sender in senders.values():
                    leaks += [f"{path}: a sender's number" for v in phone_variants(sender) if v in text]
                leaks += [f"{path}: a chat id or phone hash" for s in secrets if s and s in text]
                leaks += [f"{path}: phone-shaped text" for pattern in PHONE_SHAPES if pattern.search(text)]
        assert leaks == [], "\n".join(sorted(set(leaks)))
        assert seen >= 3 * 15
        assert {"/admin/jobs", "/admin/shadow", "/proof", "/api/turns", "/status.json", "/leaderboard"} <= {
            r.split("?")[0] for r in routes}

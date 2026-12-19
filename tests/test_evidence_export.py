"""T23 outside-user evidence (USR-1…USR-4, SPEC §6.3 `GET /admin/export/evidence`): outside totals with the excluded
testers beside each, the daily new/active table on Eastern dates, invite tags for outside players only, text
contacts, consented quotes only (scrubbed), de-identified player records, shadow questions never counted, and
`scripts/evidence_summary.py`. Questions are settled directly (no network); nothing is sent anywhere."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import session_scope
from app.main import create_app
from app.models import Feedback, Forecast, Player
from app.services import evidence, play, settlement
from scripts import evidence_summary as script
from tests.slate_fakes import add_player, add_question, add_snapshot, utc

TOKEN = "t23-" + "admin-" + "token"
CHAT_CANARY = "chat-canary-" + "e7d1"
HASH_CANARY = "f" * 12 + "e" * 52
DIGITS = "212" + "555" + "0143"  # a phone-shaped run built here, never a real number
PHONE_SHAPE = re.compile(r"\+?1?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
NOW = utc(2026, 12, 20, 15)


def question_on(session, day: date, *, shadow: bool = False, code: str = "D1"):
    opens = utc(day.year, day.month, day.day) - timedelta(hours=7)
    question = add_question(session, code=code, target=day, threshold=50, opens_at=opens,
                            deadline=utc(day.year, day.month, day.day, 17), status="closed", shadow=shadow)
    add_snapshot(session, question, opens, p_ref=0.5, k=41)
    return question


def lock(session, player, question, p: float) -> None:
    # opens_at + 14 h = 07:00 UTC on the target day = 02:00 ET, so the Eastern lock date is the target day
    result = play.lock(session, player=player, question=question, p=p,
                       lock_ts=question.opens_at + timedelta(hours=14))
    assert result.ok, result


def settle(session, question, observed: int) -> None:
    day = question.target_date
    settlement.settle_question(session, question, settlement.Reading(observed, "iem_cli", "p", None, None),
                               utc(day.year, day.month, day.day) + timedelta(hours=30))


def sms_player(session, *, tester: bool = False, status: str = "active", tag: str | None = None,
               chat: str | None = None) -> Player:
    player = Player(channel="sms", is_tester=tester, status=status, source_tag=tag, linq_chat_id=chat,
                    phone_hash=HASH_CANARY if chat else None)
    session.add(player)
    session.flush()
    return player


def seed(session) -> dict[str, Any]:
    """Two outside players (web with tag NYU on 2 days, text), one tester, a shadow question, feedback rows."""
    dec18, dec19 = question_on(session, date(2026, 12, 18)), question_on(session, date(2026, 12, 19))
    web = add_player(session)
    web.source_tag = "NYU"
    text = sms_player(session, tag="FAM", chat=CHAT_CANARY)
    tester = sms_player(session, tester=True)
    lock(session, web, dec18, 0.7)
    lock(session, text, dec18, 0.4)
    lock(session, tester, dec18, 0.5)
    settle(session, dec18, observed=55)
    lock(session, web, dec19, 0.6)  # still unsettled
    shadow_q = question_on(session, date(2026, 12, 18), shadow=True, code="S0")
    for player, origin in ((tester, "admin_shadow"), (text, "player")):  # shadow rows never count, whatever origin
        session.add(Forecast(player_id=player.id, question_id=shadow_q.id, p=0.5, locked_at=shadow_q.opens_at,
                             channel="sms", origin=origin, snapshot_id=1))
    sms_player(session, status="stopped")  # texted, then STOP, never answered
    sms_player(session, status="capped")  # pointed to the web
    session.add_all([
        Feedback(player_id=text.id, channel="sms", text=f"More cities please, text me at {DIGITS}",
                 consent_to_quote=True, created_at=utc(2026, 12, 19, 14)),
        Feedback(player_id=web.id, channel="web", text="private thought", consent_to_quote=False,
                 created_at=utc(2026, 12, 19, 15)),
        Feedback(player_id=tester.id, channel="sms", text="tester note", consent_to_quote=True,
                 created_at=utc(2026, 12, 19, 16)),
    ])
    session.flush()
    return {"web": web, "text": text, "tester": tester}


@pytest.fixture
def app_client(tmp_path: Path, clean_env, empty_changelog: Path) -> Iterator[TestClient]:
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'e.db').as_posix()}",
                        admin_token=TOKEN)
    with TestClient(create_app(settings, changelog_path=empty_changelog)) as client:
        yield client


@pytest.fixture
def document(app_client) -> dict[str, Any]:
    with session_scope(app_client.app.state.session_factory) as session:
        seed(session)
    response = app_client.get("/admin/export/evidence", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    return response.json()


# ====================================================================================================== service
def test_outside_totals_put_the_excluded_testers_beside_them(document) -> None:
    assert document["totals"]["outside"] == {
        "players": 2, "web_players": 1, "text_players": 1, "answers": 3, "settled_answers": 2,
        "players_with_settled_answer": 2, "players_active_2plus_days": 1}
    assert document["totals"]["testers_excluded"] == {
        "players": 1, "web_players": 0, "text_players": 1, "answers": 1, "settled_answers": 1,
        "players_with_settled_answer": 1, "players_active_2plus_days": 0}


def test_daily_table_counts_new_and_active_outside_players_on_eastern_dates(document) -> None:
    assert document["day_zone"] == "America/New_York"
    assert document["daily"] == [
        {"date": "2026-12-18", "outside": {"new_players": 2, "active_players": 2, "answers": 2, "settled_answers": 2},
         "testers_excluded": {"active_players": 1, "answers": 1}},
        {"date": "2026-12-19", "outside": {"new_players": 0, "active_players": 1, "answers": 1, "settled_answers": 0},
         "testers_excluded": {"active_players": 0, "answers": 0}},
    ]


def test_invite_tags_cover_outside_players_only(document) -> None:
    assert document["sources"] == [{"tag": "FAM", "players": 1, "answers": 1},
                                   {"tag": "NYU", "players": 1, "answers": 2}]


def test_text_contacts_count_people_who_texted_without_answering(document) -> None:
    assert document["text_contacts"] == {"outside": 2, "outside_stopped": 1, "testers_excluded": 1,
                                         "pointed_to_web_at_cap": 1, "public_cap": 70}


def test_only_consented_outside_quotes_appear_and_digit_runs_are_scrubbed(document) -> None:
    feedback = document["feedback"]
    assert (feedback["outside"], feedback["testers_excluded"], feedback["consented_to_quote"]) == (2, 1, 1)
    assert feedback["quotes"] == [{"text": "More cities please, text me at <number>", "channel": "text",
                                   "date": "2026-12-19"}]


def test_player_records_are_de_identified(document) -> None:
    records = document["player_records"]
    assert [(r["channel"], r["answers"], r["settled_answers"], r["active_days"], r["source_tag"], r["tester"])
            for r in records] == [("web", 2, 1, 2, "NYU", False), ("text", 1, 1, 1, "FAM", False),
                                  ("text", 1, 1, 1, None, True)]
    assert all(set(r) == {"channel", "first_answer_date", "answers", "settled_answers", "active_days",
                          "source_tag", "tester"} for r in records)


def test_export_shows_no_ids_chat_ids_hashes_or_phone_numbers(document) -> None:
    text = json.dumps(document)
    assert CHAT_CANARY not in text and HASH_CANARY not in text and DIGITS not in text
    assert not PHONE_SHAPE.search(text)
    assert '"player_id"' not in text and '"nickname"' not in text


def test_an_empty_database_gives_zero_totals(tmp_path) -> None:
    from tests.weather_fakes import make_factory

    engine, factory = make_factory(tmp_path)
    try:
        with session_scope(factory) as session:
            document = evidence.evidence_export(session, NOW, 70)
    finally:
        engine.dispose()
    assert document["totals"]["outside"]["players"] == 0 and document["daily"] == []
    assert document["feedback"]["quotes"] == [] and document["generated_at"] == "2026-12-20T15:00:00Z"


# ======================================================================================================== route
def test_route_needs_the_admin_token(app_client) -> None:
    assert app_client.get("/admin/export/evidence").status_code == 401
    assert app_client.get("/admin/export/evidence", headers={"Authorization": "Bearer nope"}).status_code == 401


# ======================================================================================================= script
def script_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"admin_token": TOKEN, "public_base_url": "https://called-it.example", **overrides}
    return Settings(_env_file=None, database_url="sqlite://", **values)


def test_summary_lines_carry_the_totals_and_the_exclusions(document) -> None:
    text = "\n".join(script.describe(document))
    assert "Outside players: **2** (1 web, 1 by text); testers excluded: 1" in text
    assert "settled against an official NWS reading: **2**" in text
    assert "active on 2+ days: **1**" in text
    assert "| 2026-12-18 | 2 | 2 | 2 | 2 | 1 / 1 |" in text
    assert "FAM 1 player(s), NYU 1 player(s)" in text
    assert '> "More cities please, text me at <number>" (text, 2026-12-19)' in text


@respx.mock
def test_script_gets_the_export_with_the_bearer_token_and_never_prints_it(document, capsys) -> None:
    route = respx.get("https://called-it.example/admin/export/evidence").mock(
        return_value=httpx.Response(200, json=document))
    assert script.main([], settings=script_settings()) == script.OK
    assert route.calls.last.request.headers["authorization"] == f"Bearer {TOKEN}"
    printed = capsys.readouterr()
    assert "Outside players: **2**" in printed.out and TOKEN not in printed.out + printed.err


@respx.mock
@pytest.mark.parametrize(("status", "words"), [(401, "refused the admin token"), (404, "deploy T23 first"),
                                               (502, "HTTP 502")])
def test_script_fails_cleanly_when_the_app_refuses(capsys, status: int, words: str) -> None:
    respx.get("https://called-it.example/admin/export/evidence").mock(return_value=httpx.Response(status))
    assert script.main([], settings=script_settings()) == script.FAILED
    printed = capsys.readouterr()
    assert words in printed.err and TOKEN not in printed.out + printed.err


@respx.mock
def test_script_without_a_token_or_url_does_nothing(capsys) -> None:
    assert script.main([], settings=script_settings(admin_token=None)) == script.FAILED
    assert script.main([], settings=script_settings(public_base_url=None)) == script.FAILED
    assert "ADMIN_TOKEN is not set" in capsys.readouterr().err
    assert not respx.calls


def test_script_reads_a_database_directly(tmp_path, capsys) -> None:
    from tests.weather_fakes import make_factory

    engine, factory = make_factory(tmp_path)
    with session_scope(factory) as session:
        seed(session)
    engine.dispose()
    url = f"sqlite:///{(tmp_path / 'weather.db').as_posix()}"
    assert script.main(["--database-url", url], settings=script_settings()) == script.OK
    assert "Outside players: **2**" in capsys.readouterr().out


def test_script_reads_a_saved_export_and_says_when_nothing_is_in_yet(tmp_path, capsys) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text('{"cohorts": {}}', encoding="utf-8")
    assert script.main(["--from-json", str(bad)]) == script.FAILED
    zero = {"players": 0, "web_players": 0, "text_players": 0, "answers": 0, "settled_answers": 0,
            "players_with_settled_answer": 0, "players_active_2plus_days": 0}
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"generated_at": "x", "totals": {"outside": zero, "testers_excluded": zero}}),
                    encoding="utf-8")
    assert script.main(["--from-json", str(good)]) == script.NOTHING_YET

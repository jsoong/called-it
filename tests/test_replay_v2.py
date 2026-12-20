"""Blind Replay v2 (T19 "Done when", SPEC §5.10 v3, WEB-2, I1, I6, I12).

- the export takes Friday's settled D1/D2 live questions with their as-issued snapshot (the last one before the lock:
  baseline, raw sims `k of M` and the family label) and each model's last pick before the lock with its time; a
  configured model without a pick is listed as "no forecast"; nothing open, void, shadow, H1 or about players;
- the replay works with either file: v2 items first then v1 up to 3, v1 alone without (or with a broken) v2, v2 alone
  without v1, paused with neither;
- v2 reveals show the baseline, the raw sims and each model's pick ("no forecast" without one); pre-answer HTML stays
  blind for v2 items too;
- `GET /admin/export/replay` (bearer only, read-only) and `scripts/build_replay_v2.py` (GET / database / file,
  `--check`, nothing written unless the document passes, the token never printed).
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.channels.formatting import brier_text, percent
from app.config import Settings
from app.main import create_app, load_replay_deck
from app.models import Forecast, Question
from app.services import play, replay, replay_export, settlement
from app.services.replay import REPLAY_V1_PATH, REPLAY_V2_PATH, ReplayDataError, combine_decks, load_deck, parse_deck
from scripts import build_replay_v2 as build
from tests.slate_fakes import DEC18, add_model_snapshot, add_player, add_question, add_snapshot, utc
from tests.test_replay_web import REVEAL_MARKERS, hidden_answers, post_answer, question_section

TOKEN = "t19-admin-token-" + "y" * 16
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MODELS = "meta-llama/Llama-3.3-70B-Instruct|Llama 3.3 70B,Qwen/Qwen3-32B|Qwen3 32B,google/gemma-3-27b-it|Gemma 3 27B"
NOW = utc(2026, 12, 19, 14)  # Sat 09:00 ET: Friday's highs are settled
D1_LOCK, D2_LOCK = utc(2026, 12, 18, 17), utc(2026, 12, 18, 18)  # noon ET / noon CT
PLAYER_P = 0.8137  # a player's locked answer: must never reach the export
V1 = load_deck()


# ------------------------------------------------------------------------------------------------------ seeding
def seed_friday(session) -> dict[str, int]:
    """Friday Dec 18: settled D1 (KNYC, both families, CLI) and D2 (KMDW, GEFS only, ACIS), plus things the export
    must leave out: snapshots and model picks after the lock, a settled H1, a settled shadow S0, a Saturday D1."""
    d1 = add_question(session, code="D1", station="KNYC", target=DEC18, threshold=46, deadline=D1_LOCK,
                      status="closed", band="mid")
    add_snapshot(session, d1, utc(2026, 12, 18, 11), nbm=44.0, p_ref=0.41, k=30, run_utc=utc(2026, 12, 18, 6))
    as_issued = add_snapshot(session, d1, utc(2026, 12, 18, 16, 30), nbm=45.0, p_ref=0.4472, k=35,
                             run_utc=utc(2026, 12, 18, 12))
    add_snapshot(session, d1, utc(2026, 12, 18, 17, 30), nbm=49.0, p_ref=0.93, k=80)  # after the lock
    add_model_snapshot(session, d1, "meta-llama/Llama-3.3-70B-Instruct", 0.52, utc(2026, 12, 18, 15))
    add_model_snapshot(session, d1, "meta-llama/Llama-3.3-70B-Instruct", 0.6, utc(2026, 12, 18, 16, 50))
    add_model_snapshot(session, d1, "meta-llama/Llama-3.3-70B-Instruct", 0.99, utc(2026, 12, 18, 17, 20))
    add_model_snapshot(session, d1, "Qwen/Qwen3-32B", None, utc(2026, 12, 18, 16))  # invalid JSON → no forecast
    # Gemma never answered for D1: listed as "no forecast" all the same
    player = add_player(session, token="friday-player")
    assert play.lock(session, player=player, question=d1, p=PLAYER_P, lock_ts=utc(2026, 12, 18, 16, 40)).ok
    settlement.settle_question(session, d1, settlement.Reading(47, "iem_cli", "202612190641-KOKX-CDUS41-CLINYC",
                                                               utc(2026, 12, 19, 6, 41), None), NOW)

    d2 = add_question(session, code="D2", station="KMDW", target=DEC18, threshold=33, deadline=D2_LOCK,
                      status="closed", band="high")
    add_snapshot(session, d2, utc(2026, 12, 18, 15), nbm=31.5, p_ref=0.2611, k=10, m=31, families="GEFS",
                 run_utc=None, model="gfs_seamless")
    add_model_snapshot(session, d2, "Qwen/Qwen3-32B", 0.35, utc(2026, 12, 18, 17, 45))
    settlement.settle_question(session, d2, settlement.Reading(30, "acis", None, None, None), NOW)

    h1 = Question(code="H1", kind="hourly_temp", station="KNYC", target_date=DEC18,
                  target_time_utc=utc(2026, 12, 18, 20), threshold_f=40, band="low", opens_at=utc(2026, 12, 18, 12),
                  lock_deadline=utc(2026, 12, 18, 18), status="settled", is_shadow=False, continuity=0.0,
                  created_at=utc(2026, 12, 18, 12))
    s0 = add_question(session, code="S0", target=DEC18, threshold=44, status="settled", shadow=True)
    saturday = add_question(session, code="D1", target=date(2026, 12, 19), threshold=40,
                            opens_at=utc(2026, 12, 18, 17), deadline=utc(2026, 12, 19, 17), status="open")
    session.add(h1)
    session.flush()
    for question in (h1, s0, saturday):
        add_snapshot(session, question, question.opens_at, p_ref=0.7777, k=64)
    session.commit()
    return {"d1": d1.id, "d2": d2.id, "as_issued": as_issued.id, "h1": h1.id, "s0": s0.id, "sat": saturday.id}


@pytest.fixture
def app_db(tmp_path: Path, clean_env, empty_changelog: Path):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'replay2.db').as_posix()}",
                        admin_token=TOKEN, nebius_models=MODELS)
    app = create_app(settings, changelog_path=empty_changelog, clock=lambda: NOW, replay_v2_path=None)
    with TestClient(app) as client:
        with app.state.session_factory() as session:
            ids = seed_friday(session)
        yield app, client, ids


def export(app, day: date = DEC18) -> dict[str, Any]:
    with app.state.session_factory() as session:
        return replay_export.export_replay(session, day, app.state.settings.nebius_model_list, NOW)


@pytest.fixture
def v2_file(app_db, tmp_path: Path) -> Path:
    app, _, _ = app_db
    path = tmp_path / "blind_replay_v2.json"
    build.write_document(export(app), path)
    return path


def script_settings(**overrides: Any) -> Settings:
    """Settings for the script under test: never the developer's `.env` (no real token or URL reaches a test)."""
    values: dict[str, Any] = {"admin_token": TOKEN, "nebius_models": MODELS,
                              "public_base_url": "https://called-it.example", **overrides}
    return Settings(_env_file=None, database_url="sqlite://", **values)


def replay_client(tmp_path: Path, settings: Settings, changelog: Path, v1: Path, v2: Path | None) -> TestClient:
    return TestClient(create_app(settings, changelog_path=changelog, replay_path=v1, replay_v2_path=v2))


# ------------------------------------------------------------------------------------------------------- export
def test_export_takes_the_as_issued_snapshot_and_each_models_last_pick_before_the_lock(app_db) -> None:
    app, _, ids = app_db
    doc = export(app)
    assert [i["id"] for i in doc["items"]] == ["v2-1", "v2-2"]
    nyc, chi = doc["items"]
    assert (nyc["question_id"], nyc["code"], nyc["city"], nyc["station_name"]) == (ids["d1"], "D1", "New York",
                                                                                   "Central Park")
    assert nyc["snapshot"]["id"] == ids["as_issued"]  # 16:30Z, not the 17:30Z one after the lock
    assert (nyc["nbm_f"], nyc["nbm_run_label"], nyc["anchor_name"], nyc["p_ref"]) == (45.0, "run 12Z", "NBM", 0.4472)
    assert nyc["raw_sims"] == {"k": 35, "m": 82, "p": 35 / 82, "families": "ECMWF+GEFS"}
    assert nyc["models"] == [
        {"model_id": "meta-llama/Llama-3.3-70B-Instruct", "name": "Llama 3.3 70B", "p": 0.6,
         "model_ts": "2026-12-18T16:50:00Z"},  # the 0.99 at 17:20Z came after the lock
        {"model_id": "Qwen/Qwen3-32B", "name": "Qwen3 32B", "p": None, "model_ts": "2026-12-18T16:00:00Z"},
        {"model_id": "google/gemma-3-27b-it", "name": "Gemma 3 27B", "p": None, "model_ts": None},
    ]
    assert (nyc["observed_high_f"], nyc["outcome"], nyc["date"]) == (47, 1, "2026-12-18")
    assert (nyc["settlement_source"], nyc["cli_product"]) == ("iem_cli", "202612190641-KOKX-CDUS41-CLINYC")
    assert nyc["lock_deadline"] == "2026-12-18T17:00:00Z"
    assert nyc["sources"]["cli_text"].endswith("/api/1/nwstext/202612190641-KOKX-CDUS41-CLINYC")
    assert nyc["sources"]["nbm"].startswith("https://api.open-meteo.com/")

    assert (chi["code"], chi["city"], chi["anchor_name"]) == ("D2", "Chicago", "GFS")
    assert chi["nbm_run_label"] == "latest (fetched 15:00Z)"
    assert chi["raw_sims"] == {"k": 10, "m": 31, "p": 10 / 31, "families": "GEFS"}
    # D2 locks at noon Central (18:00Z), so Qwen's 17:45Z pick counts for Chicago; the others never answered
    assert [(m["p"], m["model_ts"]) for m in chi["models"]] == [(None, None), (0.35, "2026-12-18T17:45:00Z"),
                                                                (None, None)]
    assert (chi["settlement_source"], chi["cli_product"], chi["observed_high_f"], chi["outcome"]) == ("acis", None,
                                                                                                      30, 0)
    assert chi["sources"]["acis"] == "https://data.rcc-acis.org/StnData" and "cli_text" not in chi["sources"]


def test_export_leaves_out_open_void_h1_shadow_and_player_data(app_db) -> None:
    app, _, ids = app_db
    doc = export(app)
    assert {i["question_id"] for i in doc["items"]} == {ids["d1"], ids["d2"]}
    assert doc["skipped"] == []  # H1 and the shadow S0 aren't even considered (not "skipped")
    text = json.dumps(doc)
    assert "0.7777" not in text and "77.77" not in text  # H1 / S0 / Saturday's open question
    assert "0.8137" not in text and "81%" not in text and "friday-player" not in text  # no player data
    for key in ("player_id", "web_token", "nickname", "crowd_p", "crowd_n", "locked_at", "forecast_id", "edge"):
        assert key not in text, key
    sat = export(app, date(2026, 12, 19))
    assert sat["items"] == [] and not replay_export.is_export_ready(sat)
    assert [(s["question_id"], s["reason"]) for s in sat["skipped"]] == [(ids["sat"], "not settled yet (status open)")]


def test_export_skips_a_void_question_with_its_reason(app_db) -> None:
    app, _, _ = app_db
    with app.state.session_factory() as session:
        q = add_question(session, code="D1", target=date(2026, 12, 17), threshold=50, status="closed",
                         deadline=utc(2026, 12, 17, 17))
        add_snapshot(session, q, utc(2026, 12, 17, 12))
        settlement.void_question(session, q, NOW, "no CLI and no ACIS")
        session.commit()
    doc = export(app, date(2026, 12, 17))
    assert doc["items"] == []
    assert doc["skipped"][0]["reason"] == "void: no CLI and no ACIS"


def test_export_document_passes_every_check_and_badge_hides_the_date(app_db) -> None:
    app, _, _ = app_db
    doc = export(app)
    deck = build.check_document(doc, DEC18)
    assert deck.version == "v2" and len(deck.items) == 2
    assert 5 <= len(deck.badge.split()) <= 8
    assert "Dec" not in deck.badge and "18" not in deck.badge
    assert all(item.date.isoformat() not in item.id for item in deck.items)


# ------------------------------------------------------------------------------------------- v2 parsing rules
def _v2_doc(app) -> dict[str, Any]:
    return json.loads(json.dumps(export(app)))


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda d: d["items"][0]["raw_sims"].update(p=0.9), id="raw-p-not-k-over-m"),
        pytest.param(lambda d: d["items"][0]["raw_sims"].update(k=90), id="raw-k-over-m"),
        pytest.param(lambda d: d["items"][0]["raw_sims"].update(families="ICON"), id="raw-unknown-family"),
        pytest.param(lambda d: d["items"][0]["models"][0].update(model_ts="2026-12-18T17:00:01Z"), id="pick-after-lock"),
        pytest.param(lambda d: d["items"][0]["models"][0].update(model_ts=None), id="pick-without-time"),
        pytest.param(lambda d: d["items"][0]["models"][0].update(p=1.5), id="pick-out-of-range"),
        pytest.param(lambda d: d["items"][0]["models"][0].update(model_ts="2026-12-18T16:50:00"), id="naive-time"),
        pytest.param(lambda d: d["items"][0].pop("lock_deadline"), id="models-without-lock"),
        pytest.param(lambda d: d["items"][0]["models"].append(dict(d["items"][0]["models"][0])), id="model-twice"),
        pytest.param(lambda d: d["visible_before_answer"].append("raw_sims"), id="visible-leaks-raw-sims"),
        pytest.param(lambda d: d["visible_before_answer"].append("models"), id="visible-leaks-models"),
        pytest.param(lambda d: d["items"][0].pop("cli_product"), id="cli-without-product"),
        pytest.param(lambda d: d["items"][1]["sources"].pop("acis"), id="acis-without-source"),
        pytest.param(lambda d: d["items"][0].update(settlement_source="nws_metar"), id="not-a-daily-source"),
        pytest.param(lambda d: [i["sources"].pop(k) for i in d["items"] for k in ("nbm",)], id="no-forecast-source"),
    ],
)
def test_v2_documents_fail_closed(app_db, change) -> None:
    app, _, _ = app_db
    doc = _v2_doc(app)
    parse_deck(doc)  # the untouched export is fine
    change(doc)
    with pytest.raises(ReplayDataError):
        parse_deck(doc)


def test_combine_serves_v2_first_then_v1_up_to_three(app_db) -> None:
    app, _, _ = app_db
    v2 = parse_deck(export(app))
    deck = combine_decks(v2, V1)
    assert [i.id for i in deck.items] == ["v2-1", "v2-2", "v1-1"]
    assert deck.version == "v2+v1"
    assert [i.badge for i in deck.items] == [v2.badge, v2.badge, V1.badge]
    assert [i.id for i in combine_decks(None, V1).items] == ["v1-1", "v1-2", "v1-3"]
    assert [i.id for i in combine_decks(v2, None).items] == ["v2-1", "v2-2"]
    assert combine_decks(None, None) is None
    assert [i.id for i in combine_decks(V1, V1).items] == ["v1-1", "v1-2", "v1-3"]  # only served items count
    with pytest.raises(ReplayDataError):
        combine_decks(V1, V1, length=6)


# ---------------------------------------------------------------------------------------- the web, either file
def _blind_strings(item: replay.ReplayItem) -> list[str]:
    d = item.date
    strings = [d.isoformat(), f"{d:%b} {d.day}", f"{d:%a} {d:%b}", f"{d.month}/{d.day}", percent(item.p_ref),
               f"{item.p_ref:.3f}", "Raw sims", "no forecast", "open AI", f"{item.observed_high_f}°F"]
    if item.raw_sims:
        strings += [f"{item.raw_sims.k} of {item.raw_sims.m}", percent(item.raw_sims.p)]
    for model in item.models or ():
        strings.append(model.name)
        if model.p is not None:
            strings.append(percent(model.p))
    return strings


def test_v2_items_play_first_with_raw_sims_and_each_model_pick(app_db, v2_file: Path, tmp_path: Path,
                                                               empty_changelog: Path) -> None:
    app, _, _ = app_db
    deck = load_replay_deck(REPLAY_V1_PATH, v2_file)
    nyc, chi = deck.items[0], deck.items[1]
    with replay_client(tmp_path, app.state.settings, empty_changelog, REPLAY_V1_PATH, v2_file) as client:
        landing = client.get("/").text
        card = question_section(landing)
        assert "New York" in card and "Central Park" in card and "NBM high 45°F" in card and "run 12Z" in card
        assert deck.items[0].badge in card
        for item in deck.items:  # the landing names nothing hidden of any item
            for leak in _blind_strings(item):
                assert leak not in card, f"pre-answer card leaks {leak!r} of {item.id}"
        for marker in REVEAL_MARKERS:
            assert marker not in card

        first = post_answer(client, "v2-1", "70", "").text
        assert "Official high 47°F" in first and "Fri Dec 18, 2026" in first
        assert "Raw sims" in first and "35 of 82" in first and percent(35 / 82) in first
        assert brier_text((35 / 82 - 1) ** 2) in first
        assert "Llama 3.3 70B" in first and "60%" in first and brier_text(0.16) in first and "11:50 AM EST" in first
        assert first.count("no forecast") == 2  # Qwen (invalid answer) and Gemma (never answered)
        assert "Baseline" in first and percent(0.4472) in first and brier_text((0.4472 - 1) ** 2) in first
        assert "NWS daily climate report" in first and "Open-Meteo NBM forecast" in first
        next_card = question_section(first)
        assert "Chicago" in next_card and "GFS high 31.5°F" in next_card
        for leak in _blind_strings(chi):
            assert leak not in next_card, f"next card leaks {leak!r}"

        second = post_answer(client, "v2-2", "20", "v2-1:70").text
        assert "Raw sims" in second and "10 of 31, GEFS only" in second and percent(10 / 31) in second
        assert "Qwen3 32B" in second and "35%" in second and "11:45 AM CST" in second
        assert second.count("no forecast") == 2
        assert "NOAA ACIS daily max" in second and "NWS daily climate report" not in second
        third_card = question_section(second)
        assert "New York" in third_card and V1.badge in third_card and "NBM high 64°F" in third_card
        assert hidden_answers(second) == "v2-1:70,v2-2:20"

        last = post_answer(client, "v1-1", "30", "v2-1:70,v2-2:20").text
        assert "Your Blind Replay" in last
        assert "Raw sims" not in last.split("replay-summary")[0]  # v1-1's reveal has no raw sims or AI line
        assert "Dec 18" in last and "Dec 14" in last  # the summary names every day once answered
    assert (nyc.id, chi.id) == ("v2-1", "v2-2")


def test_v1_items_never_show_raw_sims_or_ai_lines(client: TestClient) -> None:
    html = post_answer(client, "v1-1", "30", "").text
    reveal = html.split('class="card replay-card replay-question"')[0]
    assert "Raw sims" not in reveal and "no forecast" not in reveal and "open AI" not in reveal
    assert "NBM MOS run" in reveal


def test_replay_works_with_either_file(app_db, v2_file: Path, tmp_path: Path, empty_changelog: Path) -> None:
    app, _, _ = app_db
    settings = app.state.settings
    broken = tmp_path / "broken.json"
    broken.write_text("{nope", encoding="utf-8")
    missing = tmp_path / "missing.json"
    cases = {
        "v1 only (no v2 yet)": (REPLAY_V1_PATH, missing, "v1-1", 3),
        "v1 only (v2 broken)": (REPLAY_V1_PATH, broken, "v1-1", 3),
        "v2 only (v1 broken)": (broken, v2_file, "v2-1", 2),
        "v2 then v1": (REPLAY_V1_PATH, v2_file, "v2-1", 3),
    }
    for name, (v1, v2, first_id, total) in cases.items():
        with replay_client(tmp_path, settings, empty_changelog, v1, v2) as client:
            card = question_section(client.get("/").text)
            assert f'value="{first_id}"' in card, name
            assert f"Question 1 of {total}" in card, name
    with replay_client(tmp_path, settings, empty_changelog, broken, broken) as client:
        assert "Blind Replay is paused" in client.get("/").text


def test_v2_only_summary_comes_after_its_two_items(app_db, v2_file: Path, tmp_path: Path,
                                                   empty_changelog: Path) -> None:
    app, _, _ = app_db
    broken = tmp_path / "broken.json"
    broken.write_text("[]", encoding="utf-8")
    with replay_client(tmp_path, app.state.settings, empty_changelog, broken, v2_file) as client:
        post_answer(client, "v2-1", "70", "")
        html = post_answer(client, "v2-2", "20", "v2-1:70").text
    assert "Your Blind Replay" in html and "of 2</strong>" in html


def test_default_app_serves_the_committed_files(settings: Settings, empty_changelog: Path) -> None:
    """Whatever is committed: v2 items first when `blind_replay_v2.json` exists, else the v1 items."""
    expected = load_replay_deck(REPLAY_V1_PATH, REPLAY_V2_PATH)
    assert expected is not None
    if REPLAY_V2_PATH.exists():
        assert expected.items[0].id.startswith("v2-")
        assert build.main(["--check"]) == build.OK
    else:
        assert [i.id for i in expected.items] == ["v1-1", "v1-2", "v1-3"]
    with TestClient(create_app(settings, changelog_path=empty_changelog)) as client:
        card = question_section(client.get("/").text)
    assert f'value="{expected.items[0].id}"' in card


# ------------------------------------------------------------------------------------------------------ admin
def test_admin_export_needs_the_token(app_db) -> None:
    _, client, _ = app_db
    assert client.get("/admin/export/replay?date=2026-12-18").status_code == 401
    assert client.get("/admin/export/replay?date=2026-12-18",
                      headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_admin_export_returns_the_checked_document(app_db) -> None:
    _, client, ids = app_db
    body = client.get("/admin/export/replay?date=2026-12-18", headers=AUTH).json()
    assert body["ready"] is True and body["problem"] is None
    assert [i["question_id"] for i in body["document"]["items"]] == [ids["d1"], ids["d2"]]
    parse_deck(body["document"])
    saturday = client.get("/admin/export/replay?date=2026-12-19", headers=AUTH).json()
    assert saturday["ready"] is False and "no settled live question" in saturday["problem"]
    assert "0.7777" not in json.dumps(saturday)  # an open question's baseline stays hidden, even here
    assert client.get("/admin/export/replay", headers=AUTH).status_code == 422


def test_admin_export_writes_nothing(app_db) -> None:
    app, client, _ = app_db
    with app.state.session_factory() as session:
        before = (session.query(Question).count(), session.query(Forecast).count())
    client.get("/admin/export/replay?date=2026-12-18", headers=AUTH)
    with app.state.session_factory() as session:
        assert (session.query(Question).count(), session.query(Forecast).count()) == before


# ----------------------------------------------------------------------------------------------------- script
@respx.mock
def test_script_fetches_the_export_and_writes_the_file(app_db, tmp_path: Path, capsys) -> None:
    _, client, _ = app_db
    body = client.get("/admin/export/replay?date=2026-12-18", headers=AUTH).json()
    route = respx.get("https://called-it.example/admin/export/replay").mock(return_value=httpx.Response(200, json=body))
    out = tmp_path / "out.json"
    code = build.main(["--base-url", "https://called-it.example", "--output", str(out)], settings=script_settings())
    assert code == build.OK
    assert route.called and route.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert route.calls[0].request.url.params["date"] == "2026-12-18"
    assert route.calls[0].request.method == "GET"
    assert json.loads(out.read_text(encoding="utf-8")) == body["document"]
    printed = capsys.readouterr()
    assert TOKEN not in printed.out + printed.err
    assert "v2-1: New York" in printed.out
    assert build.main(["--check", "--output", str(out)]) == build.OK


@respx.mock
@pytest.mark.parametrize(("status", "words"), [(401, "refused the admin token"), (404, "deploy T19 first"),
                                               (502, "HTTP 502")])
def test_script_writes_nothing_when_the_app_refuses(tmp_path: Path, capsys, status: int, words: str) -> None:
    respx.get("https://called-it.example/admin/export/replay").mock(return_value=httpx.Response(status))
    out = tmp_path / "out.json"
    assert build.main(["--base-url", "https://called-it.example", "--output", str(out)],
                      settings=script_settings()) == build.FAILED
    printed = capsys.readouterr()
    assert words in printed.err and TOKEN not in printed.out + printed.err
    assert not out.exists()


@respx.mock
def test_script_without_a_token_or_url_fails_cleanly(tmp_path: Path, capsys) -> None:
    out = tmp_path / "out.json"
    no_token = script_settings(admin_token=None)
    assert build.main(["--base-url", "https://called-it.example", "--output", str(out)],
                      settings=no_token) == build.FAILED
    assert "ADMIN_TOKEN is not set" in capsys.readouterr().err
    assert build.main(["--output", str(out)], settings=script_settings(public_base_url=None)) == build.FAILED
    assert build.main(["--base-url", "ftp://x", "--output", str(out)], settings=script_settings()) == build.FAILED
    assert not out.exists() and not respx.calls


def test_script_reads_a_database_and_keeps_v1_when_nothing_is_settled(app_db, tmp_path: Path, capsys) -> None:
    app, _, _ = app_db
    url = app.state.settings.database_url
    out = tmp_path / "db.json"
    assert build.main(["--database-url", url, "--output", str(out)], settings=script_settings()) == build.OK
    assert [i["id"] for i in json.loads(out.read_text(encoding="utf-8"))["items"]] == ["v2-1", "v2-2"]
    later = tmp_path / "sat.json"
    assert build.main(["--database-url", url, "--date", "2026-12-19", "--output", str(later)],
                      settings=script_settings()) == build.NOTHING_YET
    assert "not settled yet" in capsys.readouterr().out and not later.exists()


def test_script_from_json_and_check_catch_a_tampered_file(app_db, tmp_path: Path) -> None:
    _, client, _ = app_db
    saved = tmp_path / "saved.json"
    saved.write_text(client.get("/admin/export/replay?date=2026-12-18", headers=AUTH).text, encoding="utf-8")
    out = tmp_path / "v2.json"
    assert build.main(["--from-json", str(saved), "--output", str(out)]) == build.OK
    doc = json.loads(out.read_text(encoding="utf-8"))
    doc["items"][0]["outcome"] = 0  # 47°F ≥ 46°F was a yes
    out.write_text(json.dumps(doc), encoding="utf-8")
    assert build.main(["--check", "--output", str(out)]) == build.FAILED
    doc["items"][0]["outcome"] = 1
    doc["badge"] = "Friday Dec 18 live rounds as issued"
    out.write_text(json.dumps(doc), encoding="utf-8")
    assert build.main(["--check", "--output", str(out)]) == build.FAILED  # the badge would name the date
    wrong_day = tmp_path / "wrong.json"
    assert build.main(["--from-json", str(saved), "--date", "2026-12-17", "--output", str(wrong_day)]) == build.FAILED
    assert not wrong_day.exists()


def test_script_check_without_a_file_is_the_fallback(tmp_path: Path, capsys) -> None:
    assert build.main(["--check", "--output", str(tmp_path / "none.json")]) == build.OK
    assert "serves the v1 items" in capsys.readouterr().out


def test_committed_data_has_no_phone_shapes_or_trading_words() -> None:
    banned = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)
    for path in (REPLAY_V1_PATH, REPLAY_V2_PATH):
        if path.exists():
            text = path.read_text(encoding="utf-8")
            assert not banned.search(text)
            assert not re.search(r"\+1\d{10}", text)
    assert not banned.search(replay_export.BADGE + json.dumps(replay_export.METHOD))


# --------------------------------------------------------------------------------------------- v3 changelog
def test_changelog_v3_is_newest_sourced_and_claims_only_shipped_work(clean_env) -> None:
    from app.changelog import load_changelog
    from app.version import resolve_version

    entries = load_changelog()
    versions = [e.version for e in entries]
    v3 = entries[versions.index("v3")]  # T21 starts v4 above it, Platform v2 above that (/version reports the newest)
    assert versions.index("v3") < versions.index("v2") and v3.date.endswith(" ET")
    assert resolve_version() == entries[0].version and versions[0] in ("v3", "v4", "Platform v2", "Platform v3")
    assert all(c.source == "own test" and c.evidence for c in v3.changes)  # every change names its source
    text = " ".join(c.what for c in v3.changes)
    for shipped in ("hourly question", "/status", "/leaderboard", "/proof", "share box", "/benchmark",
                    "replay settled live rounds", "no forecast"):
        assert shipped in text, shipped
    assert "contact card" not in text.lower() and "confetti" not in text.lower()  # T17 didn't ship
    assert "Friday Dec 18's rounds join the replay once they are exported" in text  # honest: not in the replay yet
    banned = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)
    settings = Settings(_env_file=None, database_url="sqlite://", github_repo_url="https://github.com/example/ci")
    with TestClient(create_app(settings, replay_v2_path=None)) as web:
        html = web.get("/changelog").text
    assert html.index("Hourly question, leaderboard") < html.index("Live round on the web and by text")
    assert 'href="https://github.com/example/ci/tree/v3"' in html
    assert not banned.search(html)

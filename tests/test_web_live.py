"""T10 web live round (WEB-3, WEB-4, OPS-4): cookie identity, lock → reveal → next on the web, the request-receipt
`lock_ts`, refusals, the paused notice, `/me` scorecards after a settlement on recorded CLI data, web and SMS scored
identically, the nickname rules, the play-by-text panel and `/qr.svg`."""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.channels import formatting, web
from app.config import Settings
from app.main import create_app
from app.models import Forecast, Player, Question, Score
from app.services import leaderboard, play, players
from tests.settle_fakes import FakeClimate, RecordingNotifier, job_ctx, run
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock

NOW = utc(2026, 12, 18, 15)  # 10:00 ET / 09:00 CT: D1 (locks 17:00Z) and D2 (locks 18:00Z) open
MODELS = "meta-llama/llama-x|Llama,qwen/qwen-y|Qwen"
# Fictional 555-01xx number, assembled at runtime so no phone-shaped literal sits in the repo.
GAME_NUMBER = "+1" + "212" + "555" + "01" + "42"
COOKIE = players.WEB_COOKIE


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


def make_client(tmp_path: Path, clock, **overrides) -> TestClient:
    values = {"database_url": f"sqlite:///{(tmp_path / 'live.db').as_posix()}", "nebius_models": MODELS}
    values.update(overrides)
    settings = Settings(_env_file=None, **values)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    return TestClient(create_app(settings, changelog_path=changelog, clock=clock))


@pytest.fixture
def app_client(tmp_path: Path, clean_env, clock):
    with make_client(tmp_path, clock) as client:
        yield client


def seed_round(client: TestClient) -> dict[str, int]:
    """D1 (KNYC, T=45, two snapshots) and D2 (KMDW, T=34) open for Dec 18, with model picks."""
    with client.app.state.session_factory() as session:
        d1 = add_question(session, code="D1", station="KNYC", threshold=45, deadline=utc(2026, 12, 18, 17))
        add_snapshot(session, d1, utc(2026, 12, 17, 17), nbm=44.2, p_ref=0.3712, k=23, run_utc=utc(2026, 12, 17, 15))
        v2 = add_snapshot(session, d1, utc(2026, 12, 18, 13), nbm=44.6, p_ref=0.4268, k=29,
                          run_utc=utc(2026, 12, 18, 11))
        d2 = add_question(session, code="D2", station="KMDW", threshold=34, opens_at=utc(2026, 12, 17, 18),
                          deadline=utc(2026, 12, 18, 18), band="high")
        d2_snap = add_snapshot(session, d2, utc(2026, 12, 17, 18), nbm=33.4, p_ref=0.6834, k=61,
                               run_utc=utc(2026, 12, 17, 16))
        add_model_snapshot(session, d1, "meta-llama/llama-x", 0.6421, utc(2026, 12, 18, 13, 20))
        add_model_snapshot(session, d1, "qwen/qwen-y", 0.1987, utc(2026, 12, 18, 13, 20))
        add_model_snapshot(session, d2, "meta-llama/llama-x", 0.5263, utc(2026, 12, 18, 13, 20))
        session.commit()
        return {"d1": d1.id, "d2": d2.id, "d1_snap": v2.id, "d2_snap": d2_snap.id}


def answer(client: TestClient, question_id: int, p: str, snapshot_id: int | None = None, htmx: bool = False,
           **extra: str):
    data = {"question_id": str(question_id), "p": p, **extra}
    if snapshot_id is not None:
        data["prompt_snapshot_id"] = str(snapshot_id)
    return client.post("/live/answer", data=data, headers={"HX-Request": "true"} if htmx else {})


def hidden_field(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match, name
    return match.group(1)


def forecasts(client: TestClient) -> list[Forecast]:
    with client.app.state.session_factory() as session:
        return list(session.scalars(select(Forecast).order_by(Forecast.id)))


def web_players(client: TestClient) -> list[Player]:
    with client.app.state.session_factory() as session:
        return list(session.scalars(select(Player).where(Player.channel == "web").order_by(Player.id)))


# ================================================================================================ live round
def test_live_shows_the_first_open_question_with_a_live_banner_and_no_cookie(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    response = app_client.get("/live")
    html = response.text
    assert response.status_code == 200
    assert "LIVE" in html and "banner-live" in html
    assert "New York · Central Park" in html and "(KNYC)" in html
    assert "Official high today, Fri Dec 18: will it reach 45°F or more?" in html
    assert "Morning NBM forecast: <strong>44.6°F</strong>" in html and "(run 11Z)" in html
    assert "Locks Fri Dec 18, 12:00 PM EST" in html
    assert hidden_field(html, "question_id") == str(ids["d1"])
    assert hidden_field(html, "prompt_snapshot_id") == str(ids["d1_snap"])  # the latest snapshot at now
    assert COOKIE not in response.headers.get("set-cookie", "")  # browsing alone creates no player
    assert web_players(app_client) == []
    for hidden in ("43%", "29 of 82", "64%", "Baseline <span"):
        assert hidden not in html


def test_first_lock_creates_the_cookie_player_and_reveals_then_offers_the_next(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    response = answer(app_client, ids["d1"], "65", ids["d1_snap"])
    html = response.text
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=") and "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "Max-Age=2592000" in cookie and "Path=/" in cookie and "Secure" not in cookie
    token = app_client.cookies.get(COOKIE)
    [player] = web_players(app_client)
    assert player.web_token == token and len(token) >= 22 and player.status == "active" and not player.is_tester
    [forecast] = forecasts(app_client)
    assert (forecast.player_id, forecast.question_id, forecast.p, forecast.channel) == (player.id, ids["d1"], 0.65,
                                                                                       "web")
    assert forecast.locked_at == NOW and forecast.prompt_snapshot_id == ids["d1_snap"]
    assert forecast.snapshot_id == ids["d1_snap"]
    # Reveal: You / Baseline / Raw sims / AI / facts, from the lock-time snapshot; no crowd below n = 3.
    assert "<th scope=\"row\">You</th><td>65%</td>" in html
    assert "Baseline <span class=\"muted\">(NBM-centered)</span></th><td>43%</td>" in html
    assert "(29 of 82)</span></th><td>35%</td>" in html
    assert "Llama <span class=\"muted\">(open AI, 8:20 AM EST)</span></th>" in html and "<td>64%</td>" in html
    assert "<td>20%</td>" in html  # Qwen 0.1987
    assert "Crowd" not in html
    assert "NBM 44.6°F, run 11Z · Central Park" in html
    # Next: D2 (Chicago), with its own prompt snapshot.
    assert "Next question" in html and "Chicago · Midway" in html
    assert hidden_field(html, "question_id") == str(ids["d2"])
    assert "Locks Fri Dec 18, 12:00 PM CST" in html


def test_cookie_is_secure_in_production(tmp_path: Path, clean_env, clock) -> None:
    with make_client(tmp_path, clock, app_env="prod") as client:
        ids = seed_round(client)
        response = answer(client, ids["d1"], "40")
    assert "Secure" in response.headers["set-cookie"]


def test_cookie_identity_carries_across_visits_and_browsers_stay_apart(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    answer(app_client, ids["d1"], "65")
    token = app_client.cookies.get(COOKIE)
    again = app_client.get("/live")
    assert hidden_field(again.text, "question_id") == str(ids["d2"])  # this browser already locked D1
    assert again.headers["set-cookie"].startswith(f"{COOKIE}={token}")  # refreshed for another 30 days

    app_client.cookies.clear()  # another browser
    assert hidden_field(app_client.get("/live").text, "question_id") == str(ids["d1"])

    app_client.cookies.clear()
    app_client.cookies.set(COOKIE, "made-up-token-0000000")  # a token we never issued is not adopted
    issued = answer(app_client, ids["d1"], "20").headers["set-cookie"]
    assert issued.startswith(f"{COOKIE}=")
    assert not issued.startswith(f"{COOKIE}=made-up-token") and not issued.startswith(f"{COOKIE}={token}")
    assert [f.p for f in forecasts(app_client)] == [0.65, 0.2] and len(web_players(app_client)) == 2


def test_htmx_lock_returns_the_partial_and_the_round_completes(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    first = answer(app_client, ids["d1"], "65", htmx=True)
    assert "<html" not in first.text and "Locked" in first.text and "Chicago" in first.text
    second = answer(app_client, ids["d2"], "30%", ids["d2_snap"], htmx=True)
    html = second.text
    assert "<html" not in html
    assert "Baseline <span class=\"muted\">(NBM-centered)</span></th><td>68%</td>" in html
    assert "Qwen <span class=\"muted\">(open AI)</span></th>" in html and "no forecast" in html
    assert "Round done" in html and "around Sat Dec 19, 1:15 AM EST" in html and 'href="/me"' in html
    assert [f.p for f in forecasts(app_client)] == [0.65, 0.3]
    assert "Round done" in app_client.get("/live").text


def test_answers_parse_like_text_answers(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    answer(app_client, ids["d1"], "72.5%")
    answer(app_client, ids["d2"], "0.4")  # a decimal ≤ 1 is a fraction, exactly as on SMS (SPEC §5.5)
    assert [f.p for f in forecasts(app_client)] == [0.725, 0.4]


def test_first_answer_stands(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    answer(app_client, ids["d1"], "65")
    html = answer(app_client, ids["d1"], "10").text
    assert "You already locked this one at 65%. Your first answer stands." in html
    assert "<th scope=\"row\">You</th><td>65%</td>" in html
    assert [f.p for f in forecasts(app_client)] == [0.65]


@pytest.mark.parametrize("text", ["", "yes", "55 or 60", "150", "abc"])
def test_a_bad_answer_asks_again_on_the_same_question_without_creating_a_player(app_client: TestClient,
                                                                                 text: str) -> None:
    ids = seed_round(app_client)
    response = answer(app_client, ids["d1"], text)
    assert response.status_code == 200
    assert "Enter one chance from 0 to 100 (like 65)." in response.text
    assert hidden_field(response.text, "question_id") == str(ids["d1"])
    assert forecasts(app_client) == [] and web_players(app_client) == []
    assert COOKIE not in response.headers.get("set-cookie", "")


def test_after_the_deadline_the_answer_is_refused_with_the_next_question(app_client: TestClient, clock) -> None:
    ids = seed_round(app_client)
    clock.now = utc(2026, 12, 18, 17, 30)  # D1 locked at 17:00Z; D2 still open until 18:00Z
    html = answer(app_client, ids["d1"], "65", ids["d1_snap"]).text
    assert "That one closed at 12:00 PM EST. Here&#39;s the next:" in html
    assert hidden_field(html, "question_id") == str(ids["d2"])
    assert forecasts(app_client) == []


def test_lock_ts_is_when_the_request_arrived(tmp_path: Path, clean_env) -> None:
    """A request that reaches the app one second before the deadline locks, even if the handler runs later."""
    deadline = utc(2026, 12, 18, 17)
    times = [deadline - timedelta(seconds=1)]

    def clock():
        return times.pop(0) if times else deadline + timedelta(minutes=2)

    with make_client(tmp_path, clock) as client:
        times.append(NOW)
        ids = seed_round(client)
        times[:] = [deadline - timedelta(seconds=1)]
        html = answer(client, ids["d1"], "65").text
        [forecast] = forecasts(client)
    assert "Locked" in html and forecast.locked_at == deadline - timedelta(seconds=1)


def test_reveal_uses_the_lock_time_snapshot_and_notes_nbm_drift(app_client: TestClient, clock) -> None:
    ids = seed_round(app_client)
    prompt_id = ids["d1_snap"]  # shown at 15:00Z: NBM 44.6 °F
    with app_client.app.state.session_factory() as session:
        newer = add_snapshot(session, session.get(Question, ids["d1"]), utc(2026, 12, 18, 15, 10), nbm=46.1,
                             p_ref=0.5812, k=47, run_utc=utc(2026, 12, 18, 14))
        session.commit()
        newer_id = newer.id
    clock.now = utc(2026, 12, 18, 15, 20)
    html = answer(app_client, ids["d1"], "65", prompt_id).text
    [forecast] = forecasts(app_client)
    assert forecast.snapshot_id == newer_id and forecast.prompt_snapshot_id == prompt_id
    assert "</th><td>58%</td>" in html and "(47 of 82)" in html
    assert "NBM 46.1°F (was 44.6°F at prompt), run 14Z · Central Park" in html


def test_paused_notice_when_no_live_question_is_open(app_client: TestClient) -> None:
    html = app_client.get("/live").text
    assert "Live round paused while we wait for fresh forecast data" in html
    assert "banner-live" in html and 'href="/"' in html
    assert "name=\"p\"" not in html


def test_shadow_and_unknown_questions_take_no_web_answers(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    with app_client.app.state.session_factory() as session:
        s0 = add_question(session, code="S0", station="KNYC", target=date(2026, 12, 17), threshold=40,
                          deadline=utc(2026, 12, 17, 17), status="closed", shadow=True, band="shadow")
        add_snapshot(session, s0, utc(2026, 12, 17, 14))
        session.commit()
        s0_id = s0.id
    for qid in (s0_id, 999_999):
        html = answer(app_client, qid, "60").text
        assert "That question isn&#39;t open any more" in html
        assert hidden_field(html, "question_id") == str(ids["d1"])
    assert forecasts(app_client) == []
    assert "S0" not in app_client.get("/live").text


def test_ref_tag_is_kept_on_the_new_player(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    html = app_client.get("/live?ref=club-7").text
    assert hidden_field(html, "ref") == "CLUB-7"
    answer(app_client, ids["d1"], "50", ref=hidden_field(html, "ref"))
    [player] = web_players(app_client)
    assert player.source_tag == "CLUB-7"
    assert 'name="ref"' not in app_client.get("/live?ref=<script>").text


def test_answer_url_get_goes_back_to_live(app_client: TestClient) -> None:
    response = app_client.get("/live/answer", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/live"


# ===================================================================================================== /me
def test_me_without_a_cookie_explains_what_appears_here(app_client: TestClient) -> None:
    html = app_client.get("/me").text
    assert "No calls from this browser yet" in html and 'href="/live"' in html and "banner-live" in html


def test_me_lists_locked_calls_waiting_for_the_reading(app_client: TestClient) -> None:
    ids = seed_round(app_client)
    answer(app_client, ids["d1"], "65", ids["d1_snap"])
    html = app_client.get("/me").text
    assert "Waiting for the official reading" in html and "1 locked call is waiting" in html
    assert "<th scope=\"row\">You</th><td>65%</td>" in html and "</th><td>43%</td>" in html
    assert "Result expected around Sat Dec 19, 1:15 AM EST." in html
    assert "No settled calls yet" in html


def settle_dec16_knyc(client: TestClient, clock, threshold: int = 56) -> dict[str, int]:
    """A D1 for Dec 16 (real final CLI: KNYC high 57 °F) and its snapshot, created while it was open."""
    with client.app.state.session_factory() as session:
        q = add_question(session, code="D1", station="KNYC", target=date(2026, 12, 16), threshold=threshold,
                         opens_at=utc(2026, 12, 15, 17), deadline=utc(2026, 12, 16, 17))
        snap = add_snapshot(session, q, utc(2026, 12, 16, 12), nbm=55.2, p_ref=0.4268, k=29,
                            run_utc=utc(2026, 12, 16, 11))
        add_model_snapshot(session, q, "meta-llama/llama-x", 0.6421, utc(2026, 12, 16, 12, 20))
        add_model_snapshot(session, q, "qwen/qwen-y", None, utc(2026, 12, 16, 12, 20))
        session.commit()
        return {"q": q.id, "snap": snap.id}


def run_settlement(client: TestClient, clock) -> None:
    clock.now = utc(2026, 12, 17, 7)  # 02:00 ET Dec 17: the real final CLI (202612170618) is in
    with FakeClimate().mock():
        assert run("settle_daily", job_ctx(client.app.state.session_factory, clock, RecordingNotifier())) == "ok"


def test_scorecard_after_settlement_on_recorded_cli(app_client: TestClient, clock) -> None:
    ids = settle_dec16_knyc(app_client, clock)
    clock.now = utc(2026, 12, 16, 15)
    html = answer(app_client, ids["q"], "70", ids["snap"]).text
    assert "Locked" in html
    run_settlement(app_client, clock)
    clock.now = utc(2026, 12, 17, 14)
    html = app_client.get("/me").text
    assert "Scorecards" in html and "Waiting for the official reading" not in html
    assert "Official high 57°F:" in html and "yes, it reached 56°F" in html
    # By hand: y = 1; you (0.7 − 1)² = 0.090; baseline (0.4268 − 1)² = 0.329; raw (29/82 − 1)² = 0.418;
    # Llama (0.6421 − 1)² = 0.128; edge 0.32856 − 0.09 = +0.239.
    assert "<th scope=\"row\">You</th><td>70%</td><td>0.090</td>" in html
    assert "</th><td>43%</td><td>0.329</td>" in html
    assert "(29 of 82)</span></th><td>35%</td><td>0.418</td>" in html
    assert "<td>64%</td>\n        <td>0.128</td>" in html
    assert "no forecast" in html
    assert 'Your edge: <strong>+0.239</strong> <span class="edge-status edge-good">(beat baseline)</span>' in html
    assert ('1 settled · mean edge <strong>+0.239</strong> <span class="edge-status edge-good">(beat baseline)</span>'
            ' · mean Brier 0.090') in html
    assert "Rank 1 of 1" in html and "Provisional" in html


def test_web_and_text_answers_score_identically(app_client: TestClient, clock) -> None:
    """WEB-3: the same answer at the same moment scores the same on the web and by text (one shared service)."""
    ids = settle_dec16_knyc(app_client, clock)
    clock.now = utc(2026, 12, 16, 15)
    answer(app_client, ids["q"], "70", ids["snap"])
    with app_client.app.state.session_factory() as session:
        sms = add_player(session, channel="sms")
        sms.linq_chat_id = "chat-web-vs-sms"
        result = play.lock(session, player=sms, question=session.get(Question, ids["q"]), p=0.7,
                           lock_ts=utc(2026, 12, 16, 15), prompt_snapshot_id=ids["snap"])
        assert result.ok
        session.commit()
    run_settlement(app_client, clock)
    with app_client.app.state.session_factory() as session:
        rows = session.execute(select(Forecast, Score).join(Score, Score.forecast_id == Forecast.id)
                               .order_by(Forecast.id)).all()
        assert [f.channel for f, _ in rows] == ["web", "sms"]
        (_, web_score), (_, sms_score) = rows
        for field in ("brier", "brier_ref", "brier_raw", "edge", "brier_models"):
            assert getattr(web_score, field) == getattr(sms_score, field), field
        cards = [leaderboard.scorecard(session, f, [("meta-llama/llama-x", "Llama")]) for f, _ in rows]
        assert cards[0].hidden.p_ref == cards[1].hidden.p_ref and cards[0].edge == cards[1].edge
        assert cards[0].observed_f == cards[1].observed_f == 57.0


@pytest.mark.parametrize("origin", ["admin_shadow", "player"])
def test_me_shows_no_shadow_question(app_client: TestClient, origin: str) -> None:
    """I15: neither a tester's `admin_shadow` forecast nor (defense in depth) a player-origin row on S0 shows."""
    seed_round(app_client)
    with app_client.app.state.session_factory() as session:
        player = add_player(session, token="shadow-viewer-token-01", tester=True)
        s0 = add_question(session, code="S0", station="KNYC", target=date(2026, 12, 17), threshold=40,
                          deadline=utc(2026, 12, 17, 17), status="closed", shadow=True, band="shadow")
        snap = add_snapshot(session, s0, utc(2026, 12, 17, 14))
        session.add(Forecast(player_id=player.id, question_id=s0.id, p=0.6, locked_at=utc(2026, 12, 17, 14),
                             channel="web", origin=origin, snapshot_id=snap.id, prompt_snapshot_id=snap.id))
        session.commit()
    app_client.cookies.set(COOKIE, "shadow-viewer-token-01")
    html = app_client.get("/me").text
    assert "No calls from this browser yet" in html and "S0" not in html and "Dec 17" not in html


# ================================================================================================= nickname
def test_nickname_saved_with_a_plain_form_post(app_client: TestClient) -> None:
    response = app_client.post("/me/nickname", data={"nickname": "  Storm   Chaser ", "next": "/live"},
                               follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/live?nick=saved"
    assert COOKIE in response.headers["set-cookie"]
    [player] = web_players(app_client)
    assert player.nickname == "Storm Chaser"
    html = app_client.get("/live?nick=saved").text
    assert "Nickname saved." in html and 'value="Storm Chaser"' in html


def test_nickname_via_htmx_returns_the_form_with_a_note(app_client: TestClient) -> None:
    ok = app_client.post("/me/nickname", data={"nickname": "Rainy Day", "next": "/me"}, headers={"HX-Request": "true"})
    assert ok.status_code == 200 and "<html" not in ok.text
    assert "Nickname saved." in ok.text and 'value="Rainy Day"' in ok.text
    bad = app_client.post("/me/nickname", data={"nickname": "x" * 25}, headers={"HX-Request": "true"})
    assert bad.status_code == 200 and "Keep it to 24 characters or fewer." in bad.text
    assert [p.nickname for p in web_players(app_client)] == ["Rainy Day"]
    cleared = app_client.post("/me/nickname", data={"nickname": ""}, headers={"HX-Request": "true"})
    assert "Nickname cleared." in cleared.text
    assert [p.nickname for p in web_players(app_client)] == [None]


@pytest.mark.parametrize(("nickname", "code"), [
    ("x" * 25, "too_long"),
    ("call " + "212" + "555" + "0142", "contact"),
    ("me@example.com", "contact"),
    ("Baseline", "blocked"),
    ("<b>hi</b>", "characters"),
])
def test_rejected_nicknames_create_nothing(app_client: TestClient, nickname: str, code: str) -> None:
    response = app_client.post("/me/nickname", data={"nickname": nickname}, follow_redirects=False)
    assert response.headers["location"] == f"/me?nick={code}"
    assert web_players(app_client) == []
    assert "set-cookie" not in response.headers


def test_nickname_never_redirects_off_site_and_clearing_alone_creates_nobody(app_client: TestClient) -> None:
    response = app_client.post("/me/nickname", data={"nickname": "", "next": "https://example.com/"},
                               follow_redirects=False)
    assert response.headers["location"] == "/me?nick=cleared"
    assert web_players(app_client) == []


# ======================================================================================= play-by-text + QR
def test_text_panel_and_qr_when_the_number_is_set(tmp_path: Path, clean_env, clock) -> None:
    with make_client(tmp_path, clock, linq_phone_number=GAME_NUMBER) as client:
        seed_round(client)
        for path in ("/", "/live", "/me"):
            html = client.get(path).text
            assert "Play by text" in html, path
            assert f'href="sms:{GAME_NUMBER}?&amp;body=PLAY"' in html
            assert formatting.phone_display(GAME_NUMBER) in html and "<strong>PLAY</strong>" in html
            assert 'src="/qr.svg"' in html
        response = client.get("/qr.svg")
        settings = client.app.state.settings
    assert response.status_code == 200 and response.headers["content-type"] == "image/svg+xml"
    assert response.text.startswith("<svg") and "</svg>" in response.text
    panel = web.text_panel_for(settings)
    assert panel.sms_href == f"sms:{GAME_NUMBER}?&body=PLAY"
    assert response.content == web.qr_svg(panel)


@pytest.mark.parametrize("number", [None, "", "not a number"])
def test_text_panel_hidden_without_a_usable_number(tmp_path: Path, clean_env, clock, number) -> None:
    with make_client(tmp_path, clock, linq_phone_number=number) as client:
        for path in ("/", "/live", "/me"):
            html = client.get(path).text
            assert "Play by text" not in html and "/qr.svg" not in html and "sms:" not in html
        assert client.get("/qr.svg").status_code == 404


def test_received_at_is_stamped_before_the_handler_runs(tmp_path: Path, clean_env) -> None:
    """The middleware reads the clock as the request arrives; anything the handler does later can't move lock_ts."""
    ticks = iter([utc(2026, 12, 18, 16, 59, 59), utc(2026, 12, 18, 17, 5)])
    with make_client(tmp_path, lambda: next(ticks)) as client:
        def probe(request: Request) -> dict[str, str]:
            later = request.app.state.clock()
            return {"received": web.received_at(request).isoformat(), "later": later.isoformat()}

        client.app.add_api_route("/probe", probe, methods=["GET"])
        body = client.get("/probe").json()
    assert body == {"received": "2026-12-18T16:59:59+00:00", "later": "2026-12-18T17:05:00+00:00"}

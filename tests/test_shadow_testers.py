"""T09 S0 proof (SPEC §5.1, §6.3; I15): `tester_p` on seed-shadow (the `autopilot-tester` forecast), the fallback
snapshot case scored after settlement, `attach-testers` scoring at once when S0 is already settled, `admin_shadow`
refused on non-shadow questions, and `/admin/settlements/{id}/resend` (404/409, forced tester resend)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.main import create_app
from app.models import Forecast, MessageLog, Player, Question, Score
from app.services import leaderboard, play, shadow
from tests.settle_fakes import FakeClimate, RecordingNotifier, job_ctx, run, set_cli_row
from tests.slate_fakes import add_player, add_question, add_snapshot, utc
from tests.weather_fakes import FakeClock

TOKEN = "admin-test-token-" + "y" * 16
AUTH = {"Authorization": f"Bearer {TOKEN}"}
DEC17 = date(2026, 12, 17)
SEED_AT = utc(2026, 12, 17, 15)  # 10:00 ET Dec 17 (late in the day for "today's" NBM: no weather stored here)
SETTLE_AT = utc(2026, 12, 18, 12, 45)  # 07:45 ET Dec 18: outside quiet hours
DEC17_FINAL = "202612180611-KOKX-CDUS41-CLINYC"  # synthetic Dec 17 final, shaped like the real rows


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(SEED_AT)


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


@pytest.fixture
def admin(tmp_path: Path, clean_env, empty_changelog: Path, clock: FakeClock, notifier: RecordingNotifier):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'admin.db').as_posix()}",
                        admin_token=TOKEN)
    app = create_app(settings, changelog_path=empty_changelog, clock=clock, notifier=notifier)
    with TestClient(app) as client:
        yield app, client


def seed(client: TestClient, **params):
    return client.post("/admin/seed-shadow", params={"station": "KNYC", "date": "2026-12-17", **params},
                       headers=AUTH)


def settle_s0(app, clock: FakeClock, high: int, notifier=None) -> str:
    """Run `settle_daily` with a final Dec 17 KNYC CLI row of `high` °F."""
    fake = FakeClimate()
    set_cli_row(fake.cli["KNYC"], DEC17, high=high, product=DEC17_FINAL)
    clock.now = SETTLE_AT
    with fake.mock():
        return run("settle_daily", job_ctx(app.state.session_factory, clock, notifier))


# ===================================================================================================== tester_p
def test_seed_shadow_with_tester_p_adds_the_autopilot_tester_forecast(admin) -> None:
    app, client = admin
    body = seed(client, tester_p=0.6).json()
    tester = body["tester_forecast"]
    assert tester["status"] == "added" and tester["p"] == 0.6 and tester["score_id"] is None
    (forecast,) = body["forecasts"]
    assert (forecast["origin"], forecast["p"], forecast["snapshot_id"]) == ("admin_shadow", 0.6, body["snapshot"]["id"])
    with app.state.session_factory() as session:
        player = session.get(Player, forecast["player_id"])
        assert (player.channel, player.is_tester, player.web_token, player.source_tag) == \
            ("web", True, None, "autopilot-tester")
    again = seed(client, tester_p=0.9).json()  # idempotent: the first forecast stands
    assert again["created"] is False and again["tester_forecast"]["status"] == "exists"
    assert [f["p"] for f in again["forecasts"]] == [0.6]
    with app.state.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Player)) == 1


@pytest.mark.parametrize("bad", ["1.5", "-0.1", "sixty"])
def test_seed_shadow_rejects_a_bad_tester_p(admin, bad) -> None:
    _, client = admin
    assert seed(client, tester_p=bad).status_code == 422


def test_fallback_snapshot_s0_is_settled_and_its_tester_forecast_scored(admin, clock, notifier) -> None:
    app, client = admin
    body = seed(client, tester_p=0.6).json()
    assert body["snapshot"]["anchor"] == "threshold" and body["snapshot"]["ens_families"] == "NONE"
    p_ref = body["snapshot"]["p_ref"]  # Normal form anchored at T = 40 °F (≈ 0.579)
    assert settle_s0(app, clock, high=44, notifier=notifier) == "ok"
    shown = client.get("/admin/shadow", headers=AUTH).json()["shadow"][0]
    assert shown["question"]["status"] == "settled"
    assert (shown["settlement"]["observed_f"], shown["settlement"]["outcome"], shown["settlement"]["source"],
            shown["settlement"]["product_id"]) == (44.0, 1, "iem_cli", DEC17_FINAL)
    score = shown["forecasts"][0]["score"]
    assert score["brier"] == pytest.approx(0.16) and score["brier_ref"] == pytest.approx((p_ref - 1) ** 2)
    assert score["brier_raw"] is None and score["edge"] == pytest.approx((p_ref - 1) ** 2 - 0.16)
    assert notifier.sent == []  # the autopilot tester is a web player: no text
    with app.state.session_factory() as session:
        assert leaderboard.player_rows(session, "testers") == () and leaderboard.reference_rows(session) == ()


# ================================================================================================ attach-testers
def test_attach_testers_after_settlement_scores_at_once(admin, clock) -> None:
    app, client = admin
    seed(client)
    assert settle_s0(app, clock, high=38) == "ok"  # T = 40 → NO
    with app.state.session_factory() as session:
        jason = add_player(session, channel="sms", tester=True)
        jason.linq_chat_id = "chat-jason"
        add_player(session)  # an outside player never gets a shadow forecast
        session.commit()
        jason_id = jason.id
    response = client.post("/admin/shadow/attach-testers", params={"date": "2026-12-17", "p": 0.25}, headers=AUTH)
    assert response.status_code == 200
    (attached,) = response.json()["attached"]
    assert attached["player_id"] == jason_id and attached["status"] == "added" and attached["score_id"] is not None
    with app.state.session_factory() as session:
        score = session.get(Score, attached["score_id"])
        assert score.brier == pytest.approx(0.0625)  # (0.25 − 0)²
    second = client.post("/admin/shadow/attach-testers", params={"date": "2026-12-17", "p": 0.25}, headers=AUTH)
    assert second.json()["attached"] == []
    missing = client.post("/admin/shadow/attach-testers", params={"date": "2026-12-19", "p": 0.25}, headers=AUTH)
    assert missing.status_code == 404
    assert client.post("/admin/shadow/attach-testers", params={"date": "2026-12-17", "p": 2}).status_code == 401


def test_forced_resend_sends_the_tester_their_s0_scorecard(admin, clock, notifier) -> None:
    app, client = admin
    seed(client)
    settle_s0(app, clock, high=41)
    with app.state.session_factory() as session:
        jason = add_player(session, channel="sms", tester=True)
        jason.linq_chat_id = "chat-jason"
        session.commit()
        jason_id = jason.id
    client.post("/admin/shadow/attach-testers", params={"date": "2026-12-17", "p": 0.6}, headers=AUTH)
    qid = client.get("/admin/shadow", headers=AUTH).json()["shadow"][0]["question"]["id"]
    body = client.post(f"/admin/settlements/{qid}/resend", params={"force": 1}, headers=AUTH).json()
    assert body["queued"] == [f"settle-{qid}-{jason_id}-r1"] and body["dispatch"]["sent"] == 1
    card = notifier.sent[0].scorecard
    assert (card.is_shadow, card.observed_f, card.outcome, card.p) == (True, 41.0, 1, 0.6)
    assert card.rank is None and card.provisional  # S0 is in no leaderboard
    plain = client.post(f"/admin/settlements/{qid}/resend", headers=AUTH).json()
    assert plain["queued"] == [f"settle-{qid}-{jason_id}"]  # never had the plain key yet
    again = client.post(f"/admin/settlements/{qid}/resend", headers=AUTH).json()
    assert again["queued"] == [] and again["already"] == [f"settle-{qid}-{jason_id}"]
    shown = client.get("/admin/shadow", headers=AUTH).json()["shadow"][0]
    assert [t["status"] for t in shown["texts"]] == ["sent", "sent"]


def test_resend_holds_in_quiet_hours(admin, clock, notifier) -> None:
    app, client = admin
    seed(client)
    settle_s0(app, clock, high=41)
    with app.state.session_factory() as session:
        tester = add_player(session, channel="sms", tester=True)
        tester.linq_chat_id = "chat-t"
        session.commit()
    client.post("/admin/shadow/attach-testers", params={"date": "2026-12-17", "p": 0.6}, headers=AUTH)
    qid = client.get("/admin/shadow", headers=AUTH).json()["shadow"][0]["question"]["id"]
    clock.now = utc(2026, 12, 19, 5)  # midnight ET
    body = client.post(f"/admin/settlements/{qid}/resend", params={"force": 1}, headers=AUTH).json()
    assert body["quiet_hours"]["now_quiet"] and body["quiet_hours"]["release_at"] == "2026-12-19T12:30:00Z"
    assert body["dispatch"]["sent"] == 0 and body["dispatch"]["held"] == 1 and notifier.sent == []


def test_resend_needs_a_settled_question(admin) -> None:
    app, client = admin
    seed(client)
    qid = client.get("/admin/shadow", headers=AUTH).json()["shadow"][0]["question"]["id"]
    assert client.post(f"/admin/settlements/{qid}/resend", headers=AUTH).status_code == 409
    assert client.post("/admin/settlements/999/resend", headers=AUTH).status_code == 404
    assert client.post(f"/admin/settlements/{qid}/resend").status_code == 401


# ====================================================================================================== refusals
def test_admin_shadow_forecasts_are_refused_on_live_questions(admin) -> None:
    app, _ = admin
    with app.state.session_factory() as session:
        d1 = add_question(session, status="closed")
        add_snapshot(session, d1, utc(2026, 12, 17, 17))
        tester = add_player(session, tester=True)
        result = shadow.add_shadow_forecast(session, d1, tester, 0.6, utc(2026, 12, 19))
        assert result.status == "refused" and "shadow questions only" in result.reason
        assert session.scalar(select(func.count()).select_from(Forecast)) == 0
        # …and players can't lock it after its deadline either (I15: no forecast after lock but admin_shadow)
        late = play.lock(session, player=tester, question=d1, p=0.6, lock_ts=utc(2026, 12, 19))
        assert late.status == "closed"
        session.rollback()


def test_admin_shadow_needs_a_tester_and_a_probability(admin, clock) -> None:
    app, client = admin
    seed(client)
    with app.state.session_factory() as session:
        s0 = session.scalars(select(Question).where(Question.is_shadow.is_(True))).one()
        outsider = add_player(session)
        assert shadow.add_shadow_forecast(session, s0, outsider, 0.6, clock.now).status == "refused"
        with pytest.raises(ValueError):
            shadow.add_shadow_forecast(session, s0, add_player(session, tester=True), 1.2, clock.now)
        s0.status = "void"
        assert shadow.add_shadow_forecast(session, s0, add_player(session, tester=True), 0.5,
                                          clock.now).reason == "question is void"
        session.rollback()


def test_shadow_texts_list_carries_no_bodies(admin, clock) -> None:
    app, client = admin
    seed(client)
    settle_s0(app, clock, high=41)
    with app.state.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(MessageLog)) == 0
    shown = client.get("/admin/shadow", headers=AUTH).json()["shadow"][0]
    assert shown["texts"] == [] and clock.now - SEED_AT > timedelta(hours=12)

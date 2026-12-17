"""T07 S0 shadow question (SPEC §5.1, §6.3): `POST /admin/seed-shadow` (idempotent, always with a snapshot — live
NBM/ensembles when usable, else the Normal form anchored at T) and `GET /admin/shadow`; shadow questions never reach
players. `tester_p` arrives with T09."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.core.reference import p_ref_normal
from app.main import create_app
from app.models import ForecastSnapshot, Question
from app.services import play, slate
from tests.slate_fakes import DEC17, DEC18, add_player, seed_all, utc
from tests.weather_fakes import FakeClock

TOKEN = "admin-test-token-" + "x" * 16
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(utc(2026, 12, 17, 15))  # 10:00 ET Dec 17


@pytest.fixture
def admin(tmp_path: Path, clean_env, empty_changelog: Path, clock: FakeClock):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'admin.db').as_posix()}",
                        admin_token=TOKEN)
    app = create_app(settings, changelog_path=empty_changelog, clock=clock)
    with TestClient(app) as client:
        yield app, client


def seed_shadow(client: TestClient, **params):
    return client.post("/admin/seed-shadow", params={"station": "KNYC", "date": "2026-12-17", **params},
                       headers=AUTH)


def test_admin_shadow_routes_need_the_token(admin) -> None:
    _, client = admin
    assert client.post("/admin/seed-shadow", params={"station": "KNYC", "date": "2026-12-17"}).status_code == 401
    assert client.get("/admin/shadow").status_code == 401
    assert client.get("/admin/shadow", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_seed_shadow_without_weather_uses_the_threshold_anchored_fallback(admin, clock) -> None:
    app, client = admin
    response = seed_shadow(client)
    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    question = body["question"]
    assert (question["code"], question["station"], question["target_date"]) == ("S0", "KNYC", "2026-12-17")
    assert (question["threshold_f"], question["status"], question["is_shadow"]) == (40, "closed", True)
    assert question["lock_deadline"] == "2026-12-17T17:00:00Z"
    snap = body["snapshot"]
    assert (snap["anchor"], snap["nbm_value_f"], snap["ens_families"], snap["members_used"], snap["method"]) == \
        ("threshold", 40.0, "NONE", 0, "normal")
    assert snap["p_ref"] == pytest.approx(p_ref_normal(40, 40, 2.5, 0.5))  # 1 − Φ(−0.2) ≈ 0.579
    assert snap["p_raw"] is None and snap["created_at"] == "2026-12-17T15:00:00Z"
    assert body["settlement"] is None and body["forecasts"] == []


def test_seed_shadow_is_idempotent(admin) -> None:
    app, client = admin
    first = seed_shadow(client).json()
    second = seed_shadow(client).json()
    assert second["created"] is False and second["question"]["id"] == first["question"]["id"]
    with app.state.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(Question)) == 1
        assert session.scalar(select(func.count()).select_from(ForecastSnapshot)) == 1
    other_day = seed_shadow(client, date="2026-12-18").json()
    assert other_day["created"] is True and other_day["question"]["id"] != first["question"]["id"]


def test_seed_shadow_uses_live_nbm_and_ensembles_when_usable(admin, clock) -> None:
    app, client = admin
    with app.state.session_factory() as session:
        seed_all(session, clock.now - timedelta(minutes=30))
        session.commit()
    body = seed_shadow(client).json()
    assert body["question"]["threshold_f"] == 43  # NBM daily max 43.1 °F for KNYC Dec 17, rounded
    snap = body["snapshot"]
    assert (snap["anchor"], snap["nbm_value_f"], snap["ens_families"], snap["members_used"]) == \
        ("ncep_nbm_conus", 43.1, "ECMWF+GEFS", 82)
    assert snap["method"] == "members" and snap["k_raw"] is not None


def test_seed_shadow_rounds_halves_up() -> None:
    assert slate.round_half_up(42.5) == 43 and slate.round_half_up(-0.5) == 0


def test_seed_shadow_rejects_unknown_stations_and_bad_dates(admin) -> None:
    _, client = admin
    assert seed_shadow(client, station="KXYZ").status_code == 400
    assert seed_shadow(client, date="2026-13-40").status_code == 422
    assert client.post("/admin/seed-shadow", params={"station": "KNYC"}, headers=AUTH).status_code == 422


def test_admin_shadow_lists_seeded_questions(admin) -> None:
    _, client = admin
    seed_shadow(client)
    seed_shadow(client, station="KMDW", date="2026-12-18")
    body = client.get("/admin/shadow", headers=AUTH).json()
    assert body["now"] == "2026-12-17T15:00:00Z"
    assert [(s["question"]["station"], s["question"]["target_date"]) for s in body["shadow"]] == \
        [("KMDW", "2026-12-18"), ("KNYC", "2026-12-17")]
    assert all(s["snapshot"] is not None for s in body["shadow"])


def test_shadow_questions_never_reach_players(admin, clock) -> None:
    app, client = admin
    seed_shadow(client)
    with app.state.session_factory() as session:
        question = session.scalars(select(Question).where(Question.is_shadow.is_(True))).one()
        question.status = "open"  # even if someone flipped it open by hand
        player = add_player(session, tester=True)
        assert play.open_round(session, player, clock.now) == []
        assert slate.open_questions(session, clock.now) == []
        assert play.prompt(session, question, player, clock.now) is None
        assert play.lock(session, player=player, question=question, p=0.6, lock_ts=clock.now).status == "unavailable"
        assert play.visible_numbers(session, question, player) is None
        assert play.next_step(session, player, clock.now).paused
        session.rollback()


def test_seeding_shadow_does_not_disturb_the_live_slate(admin, clock) -> None:
    app, client = admin
    with app.state.session_factory() as session:
        seed_all(session, clock.now)
        session.commit()
    with slate.slate_transaction(app.state.session_factory) as session:
        slate.roll(session, clock.now)
    seed_shadow(client, date=DEC17.isoformat())
    with slate.slate_transaction(app.state.session_factory) as session:
        report = slate.roll(session, clock.now + timedelta(minutes=5))
        assert report.opened == [] and set(report.open_now) == {"D1", "D2"}
        codes = sorted(q.code for q in session.scalars(select(Question)))
    assert codes == ["D1", "D2", "S0"] and DEC18 > DEC17

"""Blind invariant (SPEC §5.6, §9 I1; CORE-4): with open questions that have snapshots, model snapshots and a crowd,
no GET route — page, partial, JSON, admin without a token — shows a non-locked player any hidden number in any
formatting. Routes are enumerated from the app, so routes added by later cards are scanned automatically.
The same scan covers what `services/play.py` hands to channels before a lock (prompt, next step)."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.channels.formatting import percent
from app.config import Settings
from app.main import create_app
from app.services import play
from tests.slate_fakes import add_model_snapshot, add_player, add_question, add_snapshot, utc

NOW = utc(2026, 12, 18, 15)  # 10:00 ET: both questions open
VIEWER_TOKEN = "viewer-web-token-0001"
MODELS = "meta-llama/llama-x|Llama,qwen/qwen-y|Qwen"

D1_SNAPSHOTS = [  # (created, nbm, p_ref, k): v1 then v2
    (utc(2026, 12, 17, 17), 44.2, 0.3712, 23),
    (utc(2026, 12, 18, 13), 44.6, 0.4268, 29),
]
D2_SNAPSHOT = (utc(2026, 12, 17, 18), 33.4, 0.6834, 61)
MODEL_PS = {"meta-llama/llama-x": 0.6421, "qwen/qwen-y": 0.1987}
D2_MODEL_P = 0.5263
CROWD_PS = (0.55, 0.62, 0.71, 0.48)  # other players' locked forecasts on D1 (mean 0.59)
TESTER_P = 0.93


def probability_patterns(value: float) -> list[re.Pattern[str]]:
    """Every way a hidden probability could be written: whole/one-decimal percent, 2–4 decimals, repr."""
    whole = int(percent(value).rstrip("%"))
    texts = {f"{value:.2f}", f"{value:.3f}", f"{value:.4f}", repr(value)}
    # "0.43" and ".43", but not inside "10.43" or "0.431"
    patterns = [re.compile(rf"(?<![\d.])0?{re.escape(t[t.index('.'):])}(?!\d)") for t in texts]
    patterns.append(re.compile(rf"(?<![\d.]){whole}\s*(?:%|&#37;|&percnt;|\\u0025|percent|pct)", re.IGNORECASE))
    patterns.append(re.compile(rf"(?<![\d.]){value * 100:.1f}\s*%"))
    return patterns


def count_patterns(k: int, m: int) -> list[re.Pattern[str]]:
    """"23 of 82", "23/82", JSON `"k_raw": 23`."""
    return [re.compile(rf"(?<!\d){k}\s*(?:of|/)\s*{m}(?!\d)"), re.compile(rf'"k_raw"\s*:\s*{k}(?!\d)')]


def hidden_patterns() -> dict[str, list[re.Pattern[str]]]:
    hidden: dict[str, list[re.Pattern[str]]] = {}
    for _, _, p_ref, k in [*D1_SNAPSHOTS, D2_SNAPSHOT]:
        hidden[f"p_ref {p_ref}"] = probability_patterns(p_ref)
        hidden[f"p_raw {k}/82"] = probability_patterns(k / 82) + count_patterns(k, 82)
    for model, p in [*MODEL_PS.items(), ("d2-model", D2_MODEL_P)]:
        hidden[f"model {model}"] = probability_patterns(p)
    hidden["crowd mean"] = probability_patterns(sum(CROWD_PS) / len(CROWD_PS))
    for p in (*CROWD_PS, TESTER_P):
        hidden[f"other player's p {p}"] = probability_patterns(p)
    return hidden


def find_leaks(text: str, hidden: dict[str, list[re.Pattern[str]]]) -> list[str]:
    return [f"{name}: {m.group(0)!r}" for name, patterns in hidden.items() for pattern in patterns
            for m in [pattern.search(text)] if m]


def iter_routes(routes, prefix: str = ""):
    """`(path, methods)` of every route, walking into included routers (FastAPI ≥ 0.16x wraps them lazily)."""
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            extra = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            yield from iter_routes(inner.routes, prefix + extra)
            continue
        path, methods = getattr(route, "path", None), getattr(route, "methods", None)
        if path and methods:
            yield prefix + path, methods


def get_routes(app, ids: dict[str, int]) -> list[str]:
    """Every GET route path of the app, with `{param}` placeholders filled with real ids."""
    paths = []
    for path, methods in iter_routes(app.routes):
        if "GET" not in methods:
            continue
        paths.append(re.sub(r"\{([^}:]+)(?::[^}]*)?\}", lambda m: str(ids.get(m.group(1), ids["default"])), path))
    return sorted(set(paths))


@pytest.fixture
def blind_app(tmp_path: Path, clean_env, empty_changelog: Path):
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'blind.db').as_posix()}",
                        nebius_models=MODELS, linq_phone_number=None)
    app = create_app(settings, changelog_path=empty_changelog, clock=lambda: NOW)
    with TestClient(app) as client:
        yield app, client


def seed_open_questions(app) -> dict[str, int]:
    with app.state.session_factory() as session:
        d1 = add_question(session, code="D1", station="KNYC", threshold=45, opens_at=utc(2026, 12, 17, 17),
                          deadline=utc(2026, 12, 18, 17))
        for created, nbm, p_ref, k in D1_SNAPSHOTS:
            add_snapshot(session, d1, created, nbm=nbm, p_ref=p_ref, k=k, run_utc=created - timedelta(hours=2))
        d2 = add_question(session, code="D2", station="KMDW", threshold=34, opens_at=utc(2026, 12, 17, 18),
                          deadline=utc(2026, 12, 18, 18), band="high")
        created, nbm, p_ref, k = D2_SNAPSHOT
        add_snapshot(session, d2, created, nbm=nbm, p_ref=p_ref, k=k)
        for model, p in MODEL_PS.items():
            add_model_snapshot(session, d1, model, p, utc(2026, 12, 18, 13, 20))
        add_model_snapshot(session, d2, "meta-llama/llama-x", D2_MODEL_P, utc(2026, 12, 18, 13, 20))
        add_model_snapshot(session, d2, "qwen/qwen-y", None, utc(2026, 12, 18, 13, 20))
        for i, p in enumerate(CROWD_PS):
            locker = add_player(session, token=f"locker-{i}")
            assert play.lock(session, player=locker, question=d1, p=p, lock_ts=utc(2026, 12, 18, 13, 30 + i)).ok
        tester = add_player(session, tester=True, token="tester-token")
        assert play.lock(session, player=tester, question=d1, p=TESTER_P, lock_ts=utc(2026, 12, 18, 14)).ok
        viewer = add_player(session, token=VIEWER_TOKEN)
        session.commit()
        return {"d1": d1.id, "d2": d2.id, "viewer": viewer.id}


def scan_all_routes(app, client: TestClient, ids: dict[str, int]) -> tuple[list[str], list[str]]:
    hidden = hidden_patterns()
    leaks, seen = [], []
    route_ids = {"default": ids.get("d1", 1), "question_id": ids.get("d1", 1), "id": ids.get("d1", 1),
                 "player_id": ids.get("viewer", 1)}
    for path in get_routes(app, route_ids):
        for headers in ({}, {"HX-Request": "true"}):
            for cookies in ({"ci_player": VIEWER_TOKEN}, {}):
                client.cookies.clear()
                for name, value in cookies.items():
                    client.cookies.set(name, value)
                response = client.get(path, headers=headers)
                assert response.status_code < 500, (path, response.status_code)
                seen.append(path)
                leaks += [f"{path} {headers} {cookies}: {leak}" for leak in find_leaks(response.text, hidden)]
    return sorted(set(seen)), leaks


def test_scanner_catches_every_format_of_an_injected_leak() -> None:
    hidden = hidden_patterns()
    for text in ("Baseline 43%", "baseline 43 %", "43&#37;", '{"p_ref": 0.4268}', "p=0.427", "0.43", ".43",
                 "42.7%", "Raw sims: 29 of 82", "29/82 sims", '"k_raw": 29', "Llama 64%", "Qwen 0.1987",
                 "Crowd 59% (n=4)", "someone said 71%", "tester 93%"):
        assert find_leaks(text, hidden), text
    for text in ("NBM 44.6°F, run 13Z", "≥ 45°F", "10.43", "143%", "0.4269", "Dec 18 2026", "82 sims"):
        assert not find_leaks(text, hidden), (text, find_leaks(text, hidden))


def test_control_pages_carry_none_of_the_hidden_tokens(blind_app) -> None:
    app, client = blind_app
    seen, leaks = scan_all_routes(app, client, {})
    assert leaks == [], "pick other hidden values: these appear on pages without any question\n" + "\n".join(leaks)
    assert {"/", "/live", "/leaderboard", "/proof", "/about", "/changelog", "/status", "/healthz", "/version",
            "/admin/jobs", "/admin/shadow"} <= set(seen)


def test_no_get_route_leaks_hidden_numbers_to_a_non_locked_player(blind_app) -> None:
    app, client = blind_app
    ids = seed_open_questions(app)
    with app.state.session_factory() as session:  # the numbers exist and the gate opens them for a locker
        from app.models import Player, Question

        locker = session.query(Player).filter_by(web_token="locker-3").one()
        numbers = play.visible_numbers(session, session.get(Question, ids["d1"]), locker,
                                       app.state.settings.nebius_model_list)
        assert numbers.p_ref == 0.4268 and numbers.raw.k == 29 and numbers.models[0].p == 0.6421
        assert numbers.crowd.n == 3
    seen, leaks = scan_all_routes(app, client, ids)
    assert leaks == [], "\n".join(leaks)
    assert len(seen) >= 11


def test_scan_reports_a_route_that_bypasses_the_gate(blind_app) -> None:
    app, client = blind_app
    ids = seed_open_questions(app)

    def leaky_page() -> dict[str, str]:  # reads the snapshot directly instead of asking visible_numbers
        with app.state.session_factory() as session:
            from app.services import slate

            snapshot = slate.latest_snapshot(session, ids["d1"])
            return {"text": f"Baseline {percent(snapshot.p_ref)} · {snapshot.k_raw} of {snapshot.m_raw} sims"}

    app.add_api_route("/leaky/{question_id}", leaky_page, methods=["GET"])
    seen, leaks = scan_all_routes(app, client, ids)
    assert any(path.startswith("/leaky/") for path in seen)
    assert any("p_ref 0.4268" in leak for leak in leaks) and any("p_raw 29/82" in leak for leak in leaks)


def test_pre_lock_service_output_carries_no_hidden_numbers(blind_app) -> None:
    app, _ = blind_app
    ids = seed_open_questions(app)
    hidden = hidden_patterns()
    with app.state.session_factory() as session:
        from app.models import Player, Question

        viewer = session.get(Player, ids["viewer"])
        outputs = [play.next_step(session, viewer, NOW), play.next_step(session, None, NOW)]
        for qid in (ids["d1"], ids["d2"]):
            question = session.get(Question, qid)
            outputs.append(play.prompt(session, question, viewer, NOW))
            assert play.visible_numbers(session, question, viewer) is None
        sms = add_player(session, channel="sms")
        outputs.append(play.next_step(session, sms, NOW))
        for out in outputs:
            assert out is not None
            assert find_leaks(repr(out), hidden) == [], repr(out)
        session.rollback()

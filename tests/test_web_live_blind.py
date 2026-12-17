"""Blind invariant after a web lock (SPEC §5.6, I1): once a browser locks one question through `POST /live/answer`,
its reveal opens for that browser only. Every GET route is scanned again: the other open question's hidden numbers
appear nowhere for anyone, and the locked question's numbers appear nowhere for other browsers."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.test_blind_routes import (
    D1_SNAPSHOTS,
    D2_MODEL_P,
    D2_SNAPSHOT,
    VIEWER_TOKEN,
    blind_app,  # noqa: F401  (fixture)
    count_patterns,
    find_leaks,
    get_routes,
    hidden_patterns,
    probability_patterns,
    seed_open_questions,
)

VIEWER_P = "81"  # collides with no hidden value of either question


def d2_patterns():
    _, _, p_ref, k = D2_SNAPSHOT
    return {"D2 p_ref": probability_patterns(p_ref), "D2 raw": probability_patterns(k / 82) + count_patterns(k, 82),
            "D2 model": probability_patterns(D2_MODEL_P)}


def without_d2(hidden):
    _, _, p_ref, k = D2_SNAPSHOT
    return {name: patterns for name, patterns in hidden.items()
            if name not in (f"p_ref {p_ref}", f"p_raw {k}/82", "model d2-model")}


def scan(app, client: TestClient, ids, cookie: str | None, hidden) -> tuple[list[str], list[str]]:
    route_ids = {"default": ids["d1"], "question_id": ids["d1"], "id": ids["d1"], "player_id": ids["viewer"]}
    leaks, seen = [], []
    for path in get_routes(app, route_ids):
        for headers in ({}, {"HX-Request": "true"}):
            client.cookies.clear()
            if cookie:
                client.cookies.set("ci_player", cookie)
            response = client.get(path, headers=headers)
            assert response.status_code < 500, (path, response.status_code)
            seen.append(path)
            leaks += [f"{path} {headers} cookie={bool(cookie)}: {leak}" for leak in find_leaks(response.text, hidden)]
    return sorted(set(seen)), leaks


def test_a_web_lock_opens_only_that_question_for_that_browser(blind_app) -> None:  # noqa: F811
    app, client = blind_app
    ids = seed_open_questions(app)
    client.cookies.set("ci_player", VIEWER_TOKEN)
    locked = client.post("/live/answer", data={"question_id": str(ids["d2"]), "p": VIEWER_P})
    assert "Locked" in locked.text and "</th><td>68%</td>" in locked.text  # positive control: D2 opened for them
    assert find_leaks(locked.text, without_d2(hidden_patterns())) == []  # and D1 (the next prompt) stays blind
    me = client.get("/me").text
    assert "</th><td>68%</td>" in me and "(61 of 82)" in me

    seen, leaks = scan(app, client, ids, VIEWER_TOKEN, without_d2(hidden_patterns()))
    assert leaks == [], "\n".join(leaks)
    assert {"/live", "/me", "/qr.svg"} <= set(seen)
    viewer_only = {**d2_patterns(), "viewer p": probability_patterns(int(VIEWER_P) / 100)}
    _, leaks = scan(app, client, ids, None, {**hidden_patterns(), **viewer_only})  # a fresh browser: nothing
    assert leaks == [], "\n".join(leaks)
    # locker-0 locked D1 (their own D1 reveal may show D1's numbers) but never D2's or the viewer's answer.
    _, leaks = scan(app, client, ids, "locker-0", viewer_only)
    assert leaks == [], "\n".join(leaks)
    assert D1_SNAPSHOTS  # D1's hidden values are part of the viewer and fresh-browser scans

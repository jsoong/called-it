"""Platform v2 = internal v4 plus the peer-review fixes (templates, CSS and client-side JS only; no change to scoring,
settlement, the schema or the Linq webhook):

- PN-1: a typed box beside the five presets; any whole number 0–100 locks as exactly that percent, on the Blind Replay
  and on the live round.
- PN-2: a °F | °C display switch (pages are still served in °F, the switch is hidden until its script runs), and every
  edge labeled "(beat baseline)" / "(behind baseline)" with the "Edge = Baseline Brier − Yours" caption.
- PN-3: the one-line opener first on `/` and `/live`.
- Probability bars on reveal cards, drawn from the percent the table shows and never before a lock; no font size below
  16 px; the Platform v2 changelog entry.
- Post-T08 safety checks: the Open-Meteo ensemble request asks for °F (a °C payload fails closed), and `/proof` never
  shows an open question's AI pick, even when a settled question's pick sits beside it.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.changelog import load_changelog
from app.channels import web
from app.config import Settings
from app.core.parser import parse_probability
from app.core.scoring import brier
from app.data import openmeteo as om
from app.main import create_app
from app.models import ModelSnapshot
from app.services.replay import load_deck, parse_percent
from app.stations import get_station
from tests.nebius_fakes import MODELS as NEBIUS_MODELS
from tests.nebius_fakes import OSS, QWEN, completion, dummy_key
from tests.slate_fakes import add_question, add_snapshot, utc
from tests.test_blind_routes import find_leaks, probability_patterns
from tests.test_leaderboard_page import MODELS as BOARD_MODELS
from tests.test_leaderboard_page import NOW as BOARD_NOW
from tests.test_leaderboard_page import board_rows_html, seed_board
from tests.test_pages import BANNED
from tests.test_web_live import answer, forecasts, make_client, run_settlement, seed_round, settle_dec16_knyc
from tests.weather_fakes import FakeClock, load_fixture

REPO = Path(__file__).resolve().parent.parent
DECK = load_deck()
HTMX = {"HX-Request": "true"}
OPENER = ("Beat the forecast: call the temperature against weather models and open-weight AI, and we score your "
          "Brier edge automatically.")
HINT = "Type any whole number from 0 to 100, or tap a preset."
CAPTION = "Edge = Baseline Brier − Yours; positive is better."
GOOD = '<span class="edge-status edge-good">(beat baseline)</span>'
BAD = '<span class="edge-status edge-bad">(behind baseline)</span>'
LEVEL = '<span class="edge-status edge-level">(level with baseline)</span>'
# One reveal row: its bar's `--p` and the percent its Chance cell shows.
BAR_ROW = re.compile(r'<tr class="row-(\w+)" style="--p: (\d+)%"><th scope="row">.*?</th>\s*<td>(\d+)%</td>', re.S)


@pytest.fixture
def live(tmp_path: Path, clean_env):
    clock = FakeClock(utc(2026, 12, 18, 15))
    with make_client(tmp_path, clock) as client:
        yield client, clock


def replay_answer(client: TestClient, item_id: str, p: str, answers: str = ""):
    return client.post("/replay/answer", data={"item_id": item_id, "p": p, "answers": answers}, headers=HTMX)


def hidden_answers(html: str) -> str:
    return re.search(r'name="answers" value="([^"]*)"', html).group(1)


def section(html: str, css_class: str) -> str:
    match = re.search(rf'<section class="card replay-card {css_class}".*?</section>', html, re.S)
    assert match, css_class
    return match.group(0)


def bars(html: str) -> list[tuple[str, int, int]]:
    return [(kind, int(bar), int(shown)) for kind, bar, shown in BAR_ROW.findall(html)]


# ================================================================================================ PN-1 type any chance
def test_every_whole_number_locks_as_exactly_that_percent_on_both_forms() -> None:
    for n in range(101):
        assert parse_percent(str(n)) == n  # Blind Replay form
        assert parse_probability(str(n)).value == pytest.approx(n / 100)  # live round form (same rules as SMS)


@pytest.mark.parametrize("path", ["/", "/live"])
def test_the_typed_box_sits_beside_the_five_presets(path: str, client: TestClient, live) -> None:
    live_client, _ = live
    if path == "/live":
        seed_round(live_client)
    html = (client if path == "/" else live_client).get(path).text
    entry = re.search(r'<div class="chance-entry">.*?</div>\s*</div>', html, re.S).group(0)
    box = entry.index('name="p" type="number" min="0" max="100" step="1"')
    picks = [entry.index(f'data-chance-pick="{v}"') for v in (10, 30, 50, 70, 90)]
    assert box < min(picks)  # one row: the box, then the presets
    hint_id = re.search(r'<p class="chance-hint small muted" id="([^"]+)">' + re.escape(HINT), html).group(1)
    assert f'aria-describedby="{hint_id}"' in entry
    assert "data-chance-slider" not in entry and html.index(entry) < html.index("data-chance-slider")  # slider: 3rd way


def test_typing_35_on_the_replay_reveals_35_percent(client: TestClient) -> None:
    html = replay_answer(client, DECK.items[0].id, "35").text
    assert "<th scope=\"row\">You</th><td>35%</td>" in html
    assert hidden_answers(html) == f"{DECK.items[0].id}:35"


def test_typing_35_on_the_live_round_locks_35_percent(live) -> None:
    client, _ = live
    ids = seed_round(client)
    html = answer(client, ids["d1"], "35", ids["d1_snap"]).text
    assert "<th scope=\"row\">You</th><td>35%</td>" in html
    assert [f.p for f in forecasts(client)] == [0.35]


# ================================================================================================ PN-3 opener
@pytest.mark.parametrize("path", ["/", "/live"])
def test_the_opener_is_the_first_line_of_the_page(path: str, client: TestClient, live) -> None:
    live_client, _ = live
    html = (client if path == "/" else live_client).get(path).text
    main = html[html.index("<main>"):]
    first = re.search(r"<(p|h1|h2|section|div)\b[^>]*>", main[main.index('<section class="hero">') + 1:])
    assert first.group(0) == '<p class="opener">'
    assert f'<p class="opener">{OPENER}</p>' in html and main.index(OPENER) < main.index("<h1")
    assert not BANNED.search(OPENER)


# =========================================================================================== PN-2 °F | °C switch
def test_unit_switch_is_display_only_and_hidden_until_its_script_runs(client: TestClient, live) -> None:
    first = DECK.items[0]
    landing = client.get("/").text
    assert '<div class="unit-toggle" role="group" aria-label="Temperature units" data-unit-toggle hidden>' in landing
    assert 'data-unit="F" aria-pressed="true">°F</button>' in landing
    assert 'data-unit="C" aria-pressed="false">°C</button>' in landing
    assert '<div id="replay" class="replay" aria-live="polite" data-temps>' in landing
    assert '<script src="/static/units.js" defer></script>' in landing
    # served in °F: the question reads in °F and nothing on the page is a converted reading
    assert f"{first.threshold_f}°F or higher" in landing and f"NBM high {first.nbm_f:g}°F" in landing
    assert not re.search(r"\d\s*°C", landing)
    reveal = replay_answer(client, first.id, "30").text
    assert f"Official high {first.observed_high_f}°F" in reveal and not re.search(r"\d\s*°C", reveal)

    live_client, _ = live
    ids = seed_round(live_client)
    for html in (live_client.get("/live").text, answer(live_client, ids["d1"], "65", ids["d1_snap"]).text):
        assert "data-unit-toggle hidden" in html and '<div id="live" class="replay" aria-live="polite" data-temps>' in html
        assert "°F" in html and not re.search(r"\d\s*°C", html)
    me = live_client.get("/me").text  # with a locked call, My calls shows the switch around its cards
    assert "data-unit-toggle hidden" in me and "<div data-temps>" in me and "/static/units.js" in me


def test_units_script_is_served_and_converts_on_screen_only(client: TestClient) -> None:
    script = client.get("/static/units.js")
    assert script.status_code == 200
    text = script.text
    for needle in ("(f - 32) * 5 / 9", "[data-temps]", "data-temp-f", "localStorage", "htmx:afterSwap",
                   "decimalsFor"):
        assert needle in text, needle
    assert "fetch(" not in text and "XMLHttpRequest" not in text  # never sends anything anywhere
    assert not BANNED.search(text)


# =============================================================================================== PN-2 edge labels
@pytest.mark.parametrize(("value", "expected"), [
    (0.019, GOOD), (-0.019, BAD), (0.0, LEVEL), (1e-15, LEVEL), (-1e-15, LEVEL),
    (0.0002, GOOD),  # shows as "0.000" but did beat it, as the replay's "beat the baseline on N of 3" counts it
    (-0.0002, BAD),
])
def test_edge_label_wording(value: float, expected: str) -> None:
    env = web.make_templates(Settings(_env_file=None, database_url="sqlite://"), {"version": "dev"}).env
    template = env.from_string('{% from "partials/macros.html" import edge_status, edge_caption %}'
                               "{{ edge_status(v) }}|{{ edge_status(v, 'zero line') }}|{{ edge_caption() }}")
    label, zero, caption = template.render(v=value).split("|")
    assert label == expected
    assert zero == (expected if expected != LEVEL else '<span class="edge-status edge-level">(zero line)</span>')
    assert caption == f'<span class="edge-caption">{CAPTION}</span>'


def test_replay_reveals_and_summary_label_every_edge(client: TestClient) -> None:
    picks = ("10", "60", "70")
    edges = [brier(item.p_ref, item.outcome) - brier(int(p) / 100, item.outcome) for item, p in zip(DECK.items, picks)]
    assert edges[0] > 0 and edges[1] < 0 and edges[2] < 0  # one ahead, two behind
    answers, html = "", ""
    for item, p in zip(DECK.items, picks):
        html = replay_answer(client, item.id, p, answers).text
        if item is DECK.items[0]:
            reveal = section(html, "replay-reveal")
            assert f"Your edge: <strong>+0.065</strong> {GOOD}" in reveal and CAPTION in reveal
        if item is not DECK.items[-1]:
            answers = hidden_answers(html)
    summary = section(html, "replay-summary")
    rows = re.findall(r"<tr>\s*<th scope=\"row\">.*?</tr>", summary, re.S)
    assert [GOOD in row for row in rows] == [True, False, False]
    assert [BAD in row for row in rows] == [False, True, True]
    mean_label = GOOD if sum(edges) > 0 else BAD
    assert re.search(r"mean edge <strong>[^<]+</strong> " + re.escape(mean_label), summary)
    assert "You beat the baseline on <strong>1 of 3</strong>" in summary and CAPTION in summary


def test_scorecard_and_my_calls_label_the_edge_and_draw_the_bars(live) -> None:
    client, clock = live
    ids = settle_dec16_knyc(client, clock)
    clock.now = utc(2026, 12, 16, 15)
    answer(client, ids["q"], "70", ids["snap"])
    run_settlement(client, clock)
    clock.now = utc(2026, 12, 17, 14)
    html = client.get("/me").text
    card = section(html, "scorecard")
    assert f"Your edge: <strong>+0.239</strong> {GOOD}" in card and CAPTION in card
    assert "Bars show each chance. It happened, so a longer bar was closer." in card
    assert bars(card) == [("you", 70, 70), ("base", 43, 43), ("raw", 35, 35), ("ai", 64, 64)]
    assert '<tr class="row-ai"><th scope="row">Qwen' in card  # "no forecast": no bar
    assert f"mean edge <strong>+0.239</strong> {GOOD} · mean Brier 0.090" in html and CAPTION in html


def test_leaderboard_labels_each_mean_edge_beside_it(tmp_path: Path, clean_env) -> None:
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'board.db').as_posix()}",
                        nebius_models=BOARD_MODELS)
    changelog = tmp_path / "changelog.yaml"
    changelog.write_text("[]\n", encoding="utf-8")
    with TestClient(create_app(settings, changelog_path=changelog, clock=FakeClock(BOARD_NOW))) as client:
        seed_board(client)
        html = client.get("/leaderboard").text
    rows = board_rows_html(html)  # Alice, Dave, Llama, Crowd, Baseline, Bob, Raw 82 sims, Carol
    cell = '<td class="edge-cell">{}</td>'
    assert re.search(r"<td>\+0\.240</td>\s*" + re.escape(cell.format(GOOD)), rows[0])
    assert cell.format('<span class="edge-status edge-level">(zero line)</span>') in rows[4]  # the baseline itself
    assert cell.format(LEVEL) in rows[5] and cell.format(LEVEL) in rows[6]  # Bob and the raw sims: exactly 0
    assert re.search("<td>\u22120\\.240</td>\\s*" + re.escape(cell.format(BAD)), rows[7])
    assert '<th scope="col" colspan="2">Mean edge</th>' in html
    assert "Edge = Baseline Brier − each row&#39;s Brier; positive is better." in html


# ====================================================================================================== bars + polish
def test_reveal_bars_show_the_tables_percents_and_never_appear_before_a_lock(client: TestClient, live) -> None:
    landing = client.get("/").text
    assert "--p:" not in landing
    html = replay_answer(client, DECK.items[0].id, "30").text
    assert bars(section(html, "replay-reveal")) == [("you", 30, 30), ("base", 27, 27)]
    assert "--p:" not in section(html, "replay-question")  # the next question is still blind

    live_client, _ = live
    ids = seed_round(live_client)
    assert "--p:" not in live_client.get("/live").text
    html = answer(live_client, ids["d1"], "65", ids["d1_snap"]).text
    assert bars(section(html, "live-reveal")) == [("you", 65, 65), ("base", 43, 43), ("raw", 35, 35),
                                                  ("ai", 64, 64), ("ai", 20, 20)]
    assert "--p:" not in section(html, "live-question")


def test_no_font_size_in_the_stylesheet_is_below_16px_on_a_phone() -> None:
    """NFR-11 / "≥ 16 px body": every size, read at the 17 px phone root, is 16 px or more (`max(16px, …)` counts)."""
    css = (REPO / "app" / "static" / "site.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    sizes = re.findall(r"(?<![\w-])font-size:\s*([^;}]+)", css)
    assert len(sizes) > 20
    for raw in sizes:
        value = raw.strip()
        if value in ("18px", "17px"):  # the root sizes themselves
            continue
        if value.startswith("max(16px,"):
            continue
        number = float(re.fullmatch(r"([\d.]+)(px|rem)", value).group(1))
        px = number if value.endswith("px") else number * 17
        assert px >= 16, f"font-size {value} is {px:.1f} px on a phone"


# ===================================================================================================== changelog
def test_platform_v2_is_the_newest_changelog_entry_and_cites_each_peer_note(clean_env, tmp_path: Path) -> None:
    entries = load_changelog(repo_url="https://github.com/example/ci")
    v2, v4 = entries[0], next(e for e in entries if e.version == "v4")
    assert v2.version == "Platform v2" and "internal v4" in v2.title
    assert v2.date.endswith(" ET") and v2.date > v4.date
    sources = [c.source for c in v2.changes]
    for note in ("peer note PN-1 (@valentin)", "peer note PN-2 (@eliot)", "peer note PN-3 (@ilya-fayerman)"):
        assert note in sources, note
    assert all(c.source and c.evidence for c in v2.changes)
    text = " ".join(f"{v2.title} {c.what} {c.source} {c.evidence}" for c in v2.changes)
    assert not BANNED.search(text)
    assert "35" in text and "°C" in text and "(beat baseline)" in text and "Beat the forecast" in text
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'cl.db').as_posix()}",
                        github_repo_url="https://github.com/example/ci")
    with TestClient(create_app(settings)) as client:
        page = client.get("/changelog").text
        version = client.get("/version").json()["version"]  # the newest changelog entry is the release label
    assert page.index("Platform v2") < page.index('href="https://github.com/example/ci/tree/v4"')
    assert version == "Platform v2"
    assert not BANNED.search(page)


# ========================================================================================== post-T08 safety checks
@pytest.mark.parametrize("station", ["KNYC", "KMDW"])
def test_every_open_meteo_request_asks_for_fahrenheit(station: str) -> None:
    """"0 of 82 sims" is not a unit bug: both ensemble families and the NBM anchor are requested in °F, and a
    payload whose member column isn't °F is refused (no snapshot, no question) instead of being read as °F."""
    where = get_station(station)
    for family in om.FAMILIES:
        assert om.ensemble_params(where, family)["temperature_unit"] == "fahrenheit"
    for model in (om.NBM_MODEL, om.NBM_FALLBACK_MODEL):
        assert om.forecast_params(where, model)["temperature_unit"] == "fahrenheit"
    payload = load_fixture("openmeteo/ensemble_ecmwf_ifs025_KNYC.json")
    payload["hourly_units"] = {**payload["hourly_units"], "temperature_2m_member03": "°C"}
    with pytest.raises(ValueError):
        om.parse_ensemble(payload, tz="America/New_York", families=[om.ECMWF])


def _logged_call(session, question, model: str, p: float, at) -> None:
    body = {"model": model, "temperature": 0, "messages": [{"role": "user", "content": "facts players see"}]}
    session.add(ModelSnapshot(question_id=question.id, model_id=model, input_hash=f"h-{question.id}-{model}", p=p,
                              model_ts=at, created_at=at, latency_ms=420, request_body=json.dumps(body),
                              raw_response=json.dumps(completion(model, json.dumps({"probability": p})))))


def test_proof_never_shows_an_open_questions_ai_pick_even_beside_a_settled_one(tmp_path: Path, clean_env,
                                                                              empty_changelog: Path) -> None:
    open_p, settled_p = 0.4269, 0.6421
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'proof.db').as_posix()}",
                        nebius_models=NEBIUS_MODELS, nebius_api_key=dummy_key())
    now = utc(2026, 12, 18, 15)
    app = create_app(settings, changelog_path=empty_changelog, clock=lambda: now)
    with TestClient(app) as client:
        with app.state.session_factory() as session:
            done = add_question(session, code="D1", target=date(2026, 12, 16), threshold=56,
                                opens_at=utc(2026, 12, 15, 17), deadline=utc(2026, 12, 16, 17), status="settled")
            add_snapshot(session, done, utc(2026, 12, 15, 17))
            _logged_call(session, done, QWEN, settled_p, utc(2026, 12, 16, 12))
            still_open = add_question(session, code="D1", threshold=45)  # Dec 18, open until 17:00Z
            add_snapshot(session, still_open, utc(2026, 12, 18, 11))
            for model in (QWEN, OSS):  # newer than the settled call: the newest call overall is an open one
                _logged_call(session, still_open, model, open_p, now - timedelta(minutes=30))
            session.commit()
        page = client.get("/proof").text
        data = client.get("/proof.json").json()["nebius"]
    assert find_leaks(page, {"open AI pick": probability_patterns(open_p)}) == []
    assert find_leaks(json.dumps(data), {"open AI pick": probability_patterns(open_p)}) == []
    sample = data["sample"]  # the sample is the settled question's call, shown in full
    assert sample["answer_masked"] is False and json.loads(sample["answer"]) == {"probability": settled_p}
    assert "&#34;probability&#34;: 0.6421" in page
    assert {m["model_id"]: m["answers"] for m in data["models"]} == {QWEN: 2, OSS: 1}  # counts only, no numbers

"""Platform v3 = Platform v2 plus a second round of peer-review fixes (templates, CSS and client-side JS only; no
change to scoring, settlement, the schema or the Linq webhook):

- @zhijian, @donaldjoker2025: the chance box is wide enough for its "0–100" placeholder, and "Your pick" beside the
  slider shows the chosen percent (empty until the player chooses, so nothing number-shaped is added before a lock).
- @klready: the Lock button says "Locking…" while the htmx request is in flight; a failed, unsent or timed-out request
  shows an inline error beside the button and an "Open full site in new tab" link (also shown when embedded).
- `/benchmark`: the unrun Nebius cells say "Offline backfill pending" in neutral styling and link to `/live` and
  `/proof`; no red badge and no "Missing".
- The Platform v3 changelog entry is the newest, so `/version` reports it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.changelog import load_changelog
from app.config import Settings
from app.main import create_app
from app.services.replay import load_deck
from tests.slate_fakes import utc
from tests.test_pages import BANNED
from tests.test_web_live import make_client, seed_round
from tests.weather_fakes import FakeClock

REPO = Path(__file__).resolve().parent.parent
CSS = re.sub(r"/\*.*?\*/", "", (REPO / "app" / "static" / "site.css").read_text(encoding="utf-8"), flags=re.S)
SCRIPT = (REPO / "app" / "static" / "replay.js").read_text(encoding="utf-8")
DECK = load_deck()
HTMX = {"HX-Request": "true"}
TAG_URL = "https://github.com/jsoong/called-it/tree/platform-v3"
PAGES = [("/", "/replay/answer"), ("/live", "/live/answer")]
READOUT = re.compile(
    r'<div class="chance-slider-row">\s*<input class="chance-slider untouched" type="range"[^>]*data-chance-slider>\s*'
    r'<span class="chance-readout" aria-hidden="true">Your pick: <strong data-chance-readout>([^<]*)</strong></span>'
    r"\s*</div>")


@pytest.fixture
def live(tmp_path: Path, clean_env):
    with make_client(tmp_path, FakeClock(utc(2026, 12, 18, 15))) as client:
        seed_round(client)
        yield client


def rule(selector: str) -> str:
    """The declarations of the one CSS rule with exactly this selector."""
    found = re.findall(r"(?:^|\})\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    assert len(found) == 1, selector
    return found[0]


def question_form(html: str, action: str) -> str:
    match = re.search(rf'<form class="replay-form" method="post" action="{action}".*?</form>', html, re.S)
    assert match, action
    return match.group(0)


def page(path: str, client: TestClient, live_client: TestClient) -> str:
    return (client if path == "/" else live_client).get(path).text


# ============================================================================ @zhijian, @donaldjoker2025: chance box
def test_the_chance_box_is_wide_enough_for_its_placeholder() -> None:
    """"0–100" at 1.6 rem needs about 2.9 em of text plus padding, border and the spinner arrows: about 7 rem. The old
    6 rem box clipped it to "0–10"."""
    box = rule(".chance-input")
    assert "box-sizing: border-box" in box and "min-width: 9ch" in box
    width = re.search(r"(?<![\w-])width:\s*([\d.]+)rem", box)
    assert width and float(width.group(1)) >= 8
    assert "font-size: 1.6rem" in box and "padding: 0.3rem 0.5rem" in box  # what the width above was sized for


@pytest.mark.parametrize(("path", "action"), PAGES)
def test_placeholder_and_your_pick_readout_sit_on_both_forms(path: str, action: str, client: TestClient,
                                                             live: TestClient) -> None:
    form = question_form(page(path, client, live), action)
    assert 'placeholder="0–100"' in form
    readout = READOUT.search(form)
    assert readout, "the readout shares a row with the slider"
    assert readout.group(1) == "—"  # nothing picked yet: no number before the player chooses one
    assert form.index("</div>\n    </div>") < readout.start() < form.index('class="lock-button"')  # box, slider, Lock


def test_the_readout_follows_the_slider_the_presets_and_the_typed_box() -> None:
    assert 'form.querySelector("[data-chance-readout]")' in SCRIPT
    set_chance = SCRIPT[SCRIPT.index("function setChance("):SCRIPT.index('document.addEventListener("input"')]
    assert 'setReadout(form, v + "%");' in set_chance  # the one place slider, presets and box all go through
    assert "setReadout(t.form, NO_PICK)" in SCRIPT and "aria-valuetext" in SCRIPT  # cleared box; slider says it too
    assert rule(".chance-slider-row").count("flex") >= 2 and "white-space: nowrap" in rule(".chance-readout")


# ========================================================================================== @klready: Lock button
@pytest.mark.parametrize(("path", "action"), PAGES)
def test_lock_button_has_a_loading_label_an_error_line_and_a_new_tab_link(path: str, action: str, client: TestClient,
                                                                          live: TestClient) -> None:
    form = question_form(page(path, client, live), action)
    opening = form[:form.index(">") + 1]
    assert f'hx-post="{action}"' in opening and "data-lock-form" in opening
    assert """hx-disabled-elt="find button[type='submit']\"""" in opening  # no double submit while it is in flight
    assert """hx-request='{"timeout": 20000}'""" in opening  # without a limit htmx never fires htmx:timeout
    row = re.search(r'<div class="lock-row">(.*?)</div>', form, re.S).group(1)
    assert ('<button type="submit" class="lock-button"><span class="lock-idle">Lock it in</span>'
            '<span class="lock-busy">Locking…</span></button>') in row
    error = re.search(r'<p class="lock-error" role="alert" data-lock-error hidden>([^<]+)</p>', row)
    assert error and error.group(1).startswith("That didn't go through. Tap Lock it in to try again")
    assert (f'<p class="lock-fallback small muted" data-lock-fallback hidden>Embedded preview not loading? '
            f'<a href="{path}" target="_blank" rel="noopener">Open full site in new tab</a>.</p>') in form
    assert not BANNED.search(form)


def test_the_next_question_swapped_in_by_htmx_carries_the_same_lock_markup(client: TestClient) -> None:
    html = client.post("/replay/answer", data={"item_id": DECK.items[0].id, "p": "35", "answers": ""},
                       headers=HTMX).text
    form = question_form(html, "/replay/answer")
    assert "data-lock-form" in form and "data-lock-error hidden" in form and "data-lock-fallback hidden" in form
    assert READOUT.search(form).group(1) == "—"


def test_locking_label_is_css_only_and_shows_while_htmx_has_the_request() -> None:
    assert rule(".lock-busy").strip() == "display: none;"
    assert rule(".htmx-request .lock-busy").strip() == "display: inline;"
    assert rule(".htmx-request .lock-idle").strip() == "display: none;"
    assert "display: none" in rule(".lock-error[hidden], .lock-fallback[hidden]")
    assert "cursor: wait" in rule(".lock-button[disabled]")


def test_page_script_reports_failed_unsent_and_timed_out_requests(client: TestClient) -> None:
    served = client.get("/static/replay.js")
    assert served.status_code == 200 and served.text.replace("\r\n", "\n") == SCRIPT.replace("\r\n", "\n")
    assert '["htmx:responseError", "htmx:sendError", "htmx:timeout"].forEach' in SCRIPT
    for needle in ('closest("[data-lock-form]")', '"[data-lock-error]", true', '"[data-lock-fallback]", true',
                   '"htmx:beforeRequest"', '"[data-lock-error]", false', "window.self !== window.top",
                   '"htmx:afterSwap", offerFullSite'):
        assert needle in SCRIPT, needle
    assert "fetch(" not in SCRIPT and "XMLHttpRequest" not in SCRIPT  # it only shows and hides what the page has
    assert not BANNED.search(SCRIPT)


# ===================================================================================================== /benchmark
def test_benchmark_unrun_model_cells_are_neutral_and_link_to_the_live_picks(client: TestClient) -> None:
    html = client.get("/benchmark").text
    pending = '<span class="state state-pending">Offline backfill pending</span>'
    assert html.count(pending) == 4  # No-Info and Info-Parity model cells, and their two comparisons
    assert "state-bad" not in html and "Missing" not in html
    table = html[html.index("<h2>Results</h2>"):html.index("<h2>Comparisons</h2>")]
    assert table.count('Live picks: <a href="/live">Live round</a> · <a href="/proof">Proof</a>') == 2
    note = re.search(r'<p class="bench-pending-note">.*?</p>', table, re.S).group(0)
    assert "Qwen3 30B and gpt-oss 120B" in note and 'href="/live"' in note and 'href="/proof"' in note
    assert "Not run yet: no Nebius model has answered these city-days." in table  # the reason stays in words
    assert not BANNED.search(html)


def test_pending_badge_is_not_red() -> None:
    pending, bad = rule(".state-pending"), rule(".state-bad")
    assert "#fee2e2" in bad and "#7f1d1d" in bad  # the red pair stays for real faults (/status)
    assert "#fee2e2" not in pending and "#7f1d1d" not in pending and "var(--muted)" in pending


# ====================================================================================================== changelog
def test_platform_v3_is_the_newest_changelog_entry_and_cites_each_peer(clean_env, tmp_path: Path) -> None:
    entries = load_changelog(repo_url="https://github.com/example/ci")
    v3, v2 = entries[0], entries[1]
    assert (v3.version, v2.version) == ("Platform v3", "Platform v2")
    assert v3.date.endswith(" ET") and v3.date > v2.date
    assert v3.tag_url == TAG_URL
    sources = " | ".join(c.source for c in v3.changes)
    for handle in ("@klready", "@zhijian", "@donaldjoker2025"):
        assert handle in sources, handle
    assert all(c.source and c.evidence and "before:" in c.evidence and "after:" in c.evidence for c in v3.changes)
    text = " ".join(f"{v3.title} {c.what} {c.source} {c.evidence}" for c in v3.changes)
    assert not BANNED.search(text)
    for shipped in ("0–100", "Your pick", "Locking…", "Open full site in new tab", "/benchmark",
                    "Offline backfill pending"):
        assert shipped in text, shipped
    settings = Settings(_env_file=None, database_url=f"sqlite:///{(tmp_path / 'cl.db').as_posix()}",
                        github_repo_url="https://github.com/example/ci")
    with TestClient(create_app(settings)) as client:
        changelog = client.get("/changelog").text
        version = client.get("/version").json()["version"]  # the newest changelog entry is the release label
        footer = client.get("/").text
    assert version == "Platform v3" and "Version Platform v3" in footer
    assert changelog.index("Platform v3") < changelog.index("Platform v2") and f'href="{TAG_URL}"' in changelog
    assert not BANNED.search(changelog)

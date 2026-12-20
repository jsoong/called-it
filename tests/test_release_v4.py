"""T23 release v4: the START button next to PLAY (Linq brief), `/about` brought up to date (text play live, Nebius
not running yet, what we store), the completed v4 changelog entry, the acceptance script expecting v1–v4, and
`docs/SUBMISSION.md` (every section the card asks for, placeholders instead of the private judge keyword, no
internal strategy, no banned words or phone numbers). Nothing is sent anywhere (fake Linq client)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.changelog import load_changelog
from app.channels import formatting, web
from scripts import acceptance
from tests.linq_bot_fakes import FakeLinq, make_client, say, seed_round
from tests.slate_fakes import utc
from tests.test_pages import BANNED
from tests.weather_fakes import FakeClock

REPO = Path(__file__).resolve().parent.parent
SUBMISSION = REPO / "docs" / "SUBMISSION.md"
GAME_NUMBER = "+1" + "555" + "0100" + "199"  # fictional 555-01xx line, built here
PHONE_SHAPE = re.compile(r"\+?1?[\s.-]?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
NOW = utc(2026, 12, 18, 15)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


# ================================================================================================= START button
def test_start_button_sits_next_to_play_on_every_panel_page(tmp_path: Path, clean_env, clock) -> None:
    with make_client(tmp_path, clock, linq_phone_number=GAME_NUMBER) as client:
        seed_round(client)
        for path in ("/", "/live", "/me"):
            html = client.get(path).text
            assert f'href="sms:{GAME_NUMBER}?&amp;body=PLAY"' in html, path
            assert f'href="sms:{GAME_NUMBER}?&amp;body=START"' in html, path
            assert ">START</a>" in html and "PLAY and START both start the game" in html, path
        settings = client.app.state.settings
    panel = web.text_panel_for(settings)
    assert panel.start_href == formatting.sms_uri(GAME_NUMBER, "START")
    assert panel.sms_href.endswith("body=PLAY")  # the QR keeps opening PLAY


@pytest.mark.parametrize("number", [None, ""])
def test_no_start_button_without_a_game_number(tmp_path: Path, clean_env, clock, number) -> None:
    with make_client(tmp_path, clock, linq_phone_number=number) as client:
        html = client.get("/").text
    assert "body=START" not in html and ">START</a>" not in html


def test_texting_start_gets_the_same_first_question_as_play(tmp_path: Path, clean_env, clock) -> None:
    first: dict[str, list[str]] = {}
    for word in ("PLAY", "START"):
        fake = FakeLinq()
        (tmp_path / word).mkdir()
        with make_client(tmp_path / word, clock, fake) as client:
            seed_round(client)
            say(client, word)
            first[word] = fake.texts()
    assert first["START"] == first["PLAY"] and len(first["START"]) == 1
    assert "http" not in first["START"][0]  # the first outbound has no link


# ======================================================================================================= /about
def test_about_says_what_is_live_in_v4_and_what_is_not(tmp_path: Path, clean_env, clock) -> None:
    with make_client(tmp_path, clock) as client:
        html = client.get("/about").text
    for text in ("Live now (Platform v3)", "by text (iMessage or SMS through Linq)", "PLAY (or START)",
                 "7 out of 10", "answer every live question from a background job", "no forecast",
                 "What we store", "salted hash",
                 "leave out testers"):
        assert text in html, text
    assert "not running yet" not in html  # true until T08 merged; the models run now
    assert "joins the same live round next" not in html
    assert "make their own forecasts from the same facts players see; they never" not in html
    assert not BANNED.search(html)


# ==================================================================================================== changelog
def test_v4_entry_is_complete_and_every_change_names_a_source() -> None:
    """v4 stays complete under Platform v2 and Platform v3, the newest entry (`tests/test_platform_v3.py`)."""
    entries = load_changelog(repo_url="https://github.com/example/ci")
    assert [e.version for e in entries] == ["Platform v3", "Platform v2", "v4", "v3", "v2", "v1"]
    v4 = entries[2]
    assert v4.date.endswith(" ET") and v4.tag_url and v4.tag_url.endswith("/tree/v4")
    assert len(v4.changes) >= 3 and all(c.source and c.evidence for c in v4.changes)
    whats = " ".join(c.what for c in v4.changes)
    assert "START" in whats and "About" in whats and "7 out of 10" in whats
    assert not BANNED.search(" ".join(f"{v4.title} {c.what} {c.source} {c.evidence}" for c in v4.changes))


def test_changelog_dates_are_eastern_times_in_release_order() -> None:
    """v3 and v4 once carried UTC clock times labeled ET; dates now read in Eastern time and in release order."""
    dates = {e.version: e.date for e in load_changelog()}
    assert dates["v3"] == "2026-12-19 14:20 ET"
    assert dates["v1"] < dates["v2"] < dates["v3"] < dates["v4"]


def test_acceptance_script_expects_v1_to_v4() -> None:
    assert acceptance.DEFAULT_VERSIONS == ("v1", "v2", "v3", "v4")


# =================================================================================================== submission
def submission() -> str:
    return SUBMISSION.read_text(encoding="utf-8")


def test_submission_has_every_section_the_card_asks_for() -> None:
    text = submission()
    for heading in ("## Title", "## Retell line", "## Hook", "## Links", "## How judges play",
                    "## Linq proof", "## Nebius proof", "## AI tools used", "## Built from scratch",
                    "## Outside-user evidence", "## 60-second video script", "## Q&A cheat sheet"):
        assert heading in text, heading
    assert "The text game where you forecast today's weather against weather models and open-weight AI" in text
    assert "PLAY <JUDGE_KEYWORD>" in text and "Dec 17" in text
    assert "scripts/evidence_summary.py" in text and "/admin/export/evidence" in text
    assert len(re.findall(r"^\d\. \*\*", text, flags=re.MULTILINE)) >= 7  # the 7-question cheat sheet


def test_submission_keeps_private_and_internal_things_out() -> None:
    text = submission()
    assert not BANNED.search(text)
    assert not PHONE_SHAPE.search(text)
    assert "PLAY JUDGE" not in text.upper().replace("PLAY <JUDGE_KEYWORD>", "")
    for internal in ("rubric", "scoring map", "voting strategy", "resume", "people's choice"):
        assert internal not in text.lower(), internal

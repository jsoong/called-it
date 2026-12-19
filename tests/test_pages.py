"""Placeholder pages look intentional: nav, attribution, no empty states, no trading words (SPEC §6.1, §9)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.channels.web import NAV
from app.config import Settings
from app.main import create_app

PAGES = ["/", "/live", "/me", "/leaderboard", "/proof", "/benchmark", "/about", "/changelog"]
BANNED = re.compile(r"\b(bet|bets|betting|odds|wager|wagers|wagering)\b", re.IGNORECASE)
TWO_ENTRIES = """
- version: v1
  date: "2026-12-17 09:30 ET"
  title: "Blind Replay"
  tag_url: "<GITHUB_REPO_URL>/tree/v1"
  changes:
    - what: "Play three settled days blind"
      source: "own test"
      evidence: "stranger finished in 41 s"
- version: v2
  date: "2026-12-18 10:40 ET"
  title: "Live round on web and by text"
  tag_url: "<GITHUB_REPO_URL>/tree/v2"
  changes: []
"""


@pytest.mark.parametrize("path", PAGES)
def test_page_renders_with_nav_and_attribution(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    html = response.text
    for href, _label in NAV:
        assert f'href="{href}"' in html
    assert 'aria-current="page"' in html
    assert "https://creativecommons.org/licenses/by/4.0/" in html  # Open-Meteo CC BY 4.0 (G11)
    assert "Open-Meteo" in html and "National Weather Service" in html and "Iowa Environmental Mesonet" in html
    assert "/static/site.css" in html
    assert not BANNED.search(html)


def test_home_introduces_blind_replay(client: TestClient) -> None:
    html = client.get("/").text
    assert "Blind Replay" in html
    assert "forecast today's weather against weather models and open-weight AI" in html


def test_about_lists_sources_stations_and_ai_tools(client: TestClient) -> None:
    html = client.get("/about").text
    for text in ("What's real, precomputed or mocked", "KNYC", "KMDW", "Open-Meteo", "CC BY 4.0",
                 "NOAA / National Weather Service", "Iowa Environmental Mesonet", "Claude Code", "Nebius"):
        assert text in html


def test_about_explains_the_replay_math_and_what_is_not_live(client: TestClient) -> None:
    """SPEC §6.1 `/about`: real vs precomputed, replay sources, math incl. why H1 has no continuity correction."""
    html = client.get("/about").text
    for text in ("Precomputed", "Dec 14–16 settled NWS highs; NBM MOS", "Not in v1", "NBS", "06Z",
                 "final report issued after local midnight", "Outcomes are never used to choose",
                 "Continuity correction", "c = 0.5", "c = 0", "0.1 °C", "Brier", "edge", "Provisional",
                 "σ = 2.5 °F", "priors", 'href="https://creativecommons.org/licenses/by/4.0/"',
                 "No AI runs in the Blind Replay"):
        assert text in html, text


def test_about_links_hand_check_notes_when_repo_is_known(tmp_path: Path, clean_env, empty_changelog: Path) -> None:
    settings = Settings(_env_file=None, database_url="sqlite://", github_repo_url="https://github.com/example/ci/")
    with TestClient(create_app(settings, changelog_path=empty_changelog)) as client:
        html = client.get("/about").text
    assert 'href="https://github.com/example/ci/blob/main/docs/replay_v1_handcheck.md"' in html


def test_committed_changelog_has_the_v1_release(clean_env, tmp_path: Path) -> None:
    """T04 adds the v1 entry (source: own test); `/changelog` renders it and `/version` reports a release."""
    settings = Settings(_env_file=None, database_url="sqlite://", github_repo_url="https://github.com/example/ci")
    with TestClient(create_app(settings)) as client:
        html = client.get("/changelog").text
        version = client.get("/version").json()["version"]
    assert "Blind Replay: three settled days, played blind" in html
    assert 'href="https://github.com/example/ci/tree/v1"' in html
    assert "source: own test" in html
    assert "First release on its way" not in html
    assert version != "dev"
    assert not BANNED.search(html)


def test_changelog_empty_state_explains_what_is_coming(client: TestClient) -> None:
    html = client.get("/changelog").text
    assert "First release on its way" in html


def test_changelog_renders_newest_first_with_tag_links(tmp_path: Path, clean_env) -> None:
    changelog = tmp_path / "cl.yaml"
    changelog.write_text(TWO_ENTRIES, encoding="utf-8")
    settings = Settings(_env_file=None, database_url="sqlite://", github_repo_url="https://github.com/example/called-it/")
    with TestClient(create_app(settings, changelog_path=changelog)) as client:
        html = client.get("/changelog").text
    assert html.index("Live round on web and by text") < html.index("Blind Replay")
    assert 'href="https://github.com/example/called-it/tree/v2"' in html
    assert "Play three settled days blind" in html and "own test" in html and "41 s" in html
    assert "<GITHUB_REPO_URL>" not in html


def test_changelog_without_repo_url_drops_tag_links(tmp_path: Path, clean_env) -> None:
    changelog = tmp_path / "cl.yaml"
    changelog.write_text(TWO_ENTRIES, encoding="utf-8")
    settings = Settings(_env_file=None, database_url="sqlite://")
    with TestClient(create_app(settings, changelog_path=changelog)) as client:
        html = client.get("/changelog").text
    assert "/tree/v1" not in html and "GITHUB_REPO_URL" not in html
    assert "Blind Replay" in html


def test_static_css_sets_legible_base_font(client: TestClient) -> None:
    css = client.get("/static/site.css")
    assert css.status_code == 200
    size = re.search(r"html\s*\{\s*font-size:\s*(\d+)px", css.text)
    assert size and int(size.group(1)) >= 16  # NFR-11: body text >= 16 px


def test_api_docs_are_not_public(client: TestClient) -> None:
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404

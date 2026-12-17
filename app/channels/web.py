"""Web pages. Channels only render: game numbers come from `app/services/` (SPEC §3).

T00 ships intentional placeholder pages; T04 (Blind Replay, about, changelog), T10 (live), T18 (leaderboard,
proof) replace them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.changelog import load_changelog
from app.config import Settings

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

NAV: tuple[tuple[str, str], ...] = (
    ("/", "Replay"),
    ("/live", "Live"),
    ("/leaderboard", "Leaderboard"),
    ("/proof", "Proof"),
    ("/about", "About"),
    ("/changelog", "Changelog"),
)

router = APIRouter()


def make_templates(settings: Settings, version_info: dict[str, str]) -> Jinja2Templates:
    """Jinja environment with the site-wide values every page needs (nav, repo link, version)."""
    templates = Jinja2Templates(directory=TEMPLATES_DIR)
    templates.env.globals.update(
        nav=NAV,
        github_repo_url=settings.github_repo_url,
        site_version=version_info.get("version", "dev"),
    )
    return templates


def render(request: Request, template: str, **context: Any) -> HTMLResponse:
    """Render `template` with the current path (for nav highlighting) plus `context`."""
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(request, template, {"path": request.url.path, **context})


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    """Landing page. Becomes the Blind Replay in T04."""
    return render(request, "index.html")


@router.get("/live", response_class=HTMLResponse)
def live(request: Request) -> HTMLResponse:
    """Live round placeholder until T10."""
    return render(
        request,
        "coming_soon.html",
        title="Live round",
        lede="Call today's real high temperatures in New York and Chicago, then get scored by the official NWS reading.",
        when="Opens with v2.",
        points=[
            "You see the city, the threshold and the morning forecast.",
            "You call the chance from 0 to 100%. Your first answer locks.",
            "Then you see the weather-model baseline, 82 physics simulations, open-weight AI picks and the crowd.",
            "The next morning, the official reading settles it and your scorecard updates.",
        ],
    )


@router.get("/leaderboard", response_class=HTMLResponse)
def leaderboard(request: Request) -> HTMLResponse:
    """Leaderboard placeholder until T18."""
    return render(
        request,
        "coming_soon.html",
        title="Leaderboard",
        lede="Who beat the weather models? Ranked by average edge over the baseline once forecasts settle.",
        when="Appears after the first live questions settle.",
        points=[
            "Every settled forecast gets a Brier score (lower is better).",
            "Edge = the baseline's Brier score minus yours. Positive means you beat it.",
            "Players with fewer than 10 settled forecasts are marked Provisional.",
        ],
    )


@router.get("/proof", response_class=HTMLResponse)
def proof(request: Request) -> HTMLResponse:
    """Proof page placeholder (Linq craft, anonymized SMS feed, Nebius calls) until T18."""
    return render(request, "proof.html")


@router.get("/about", response_class=HTMLResponse)
def about(request: Request) -> HTMLResponse:
    """What's real vs precomputed vs mocked, data sources and attribution, AI tools."""
    return render(request, "about.html")


@router.get("/changelog", response_class=HTMLResponse)
def changelog(request: Request) -> HTMLResponse:
    """Public changelog rendered from `data/changelog.yaml`, newest first (PROG-1)."""
    settings: Settings = request.app.state.settings
    entries = load_changelog(request.app.state.changelog_path, repo_url=settings.github_repo_url)
    return render(request, "changelog.html", entries=entries)

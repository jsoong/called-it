"""Web pages. Channels only render: game numbers come from `app/services/` (SPEC §3).

`/` is the Blind Replay (T04, `app/services/replay.py`); `/about` and `/changelog` are real pages. `/live` (T10),
`/leaderboard` and `/proof` (T18) are still intentional placeholders.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.changelog import load_changelog
from app.channels import formatting
from app.config import Settings
from app.services import replay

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
        github_repo_url=(settings.github_repo_url or "").rstrip("/") or None,
        site_version=version_info.get("version", "dev"),
        quick_picks=replay.QUICK_PICKS,
    )
    templates.env.filters.update(
        pct=formatting.percent,
        brier=formatting.brier_text,
        signed=formatting.signed,
        temp=formatting.temp_f,
        day=formatting.day_label,
        shortday=formatting.short_day,
    )
    return templates


def render(request: Request, template: str, **context: Any) -> HTMLResponse:
    """Render `template` with the current path (for nav highlighting) plus `context`."""
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(request, template, {"path": request.url.path, **context})


def is_htmx(request: Request) -> bool:
    """True for requests htmx sends (they get a partial; plain form posts get the full page)."""
    return request.headers.get("HX-Request", "").lower() == "true"


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    """Blind Replay landing (WEB-2): question 1 of a fresh replay on every load, or a paused notice."""
    deck: replay.ReplayDeck | None = request.app.state.replay_deck
    step = replay.first_step(deck) if deck else None
    return render(request, "index.html", step=step)


@router.post("/replay/answer", response_class=HTMLResponse)
def replay_answer(
    request: Request,
    item_id: str = Form(""),
    p: str = Form(""),
    answers: str = Form(""),
) -> HTMLResponse:
    """Reveal one Blind Replay answer plus the next question or the summary (htmx partial; full page without JS)."""
    deck: replay.ReplayDeck | None = request.app.state.replay_deck
    step = replay.answer(deck, item_id, p, answers) if deck else None
    if is_htmx(request):
        return render(request, "partials/replay_body.html", step=step)
    return render(request, "index.html", step=step, path="/")


@router.get("/replay/answer")
def replay_answer_get() -> RedirectResponse:
    """A bookmarked or reloaded answer URL starts a fresh replay."""
    return RedirectResponse("/", status_code=303)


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

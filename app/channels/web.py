"""Web pages. Channels only render: game numbers come from `app/services/` (SPEC §3).

`/` is the Blind Replay (T04, `app/services/replay.py`); `/live` + `POST /live/answer` are the web live round and
`/me` + `POST /me/nickname` the returning visitor's calls (T10, WEB-3) on top of `services/play.py`,
`services/history.py` and `services/players.py` (cookie identity); `/qr.svg` and the play-by-text panel are WEB-4;
`/about`, `/changelog` and `/benchmark` (T20, behind the BENCH-5 gate in `services/benchmark.py`) are real pages.
T18: `/leaderboard` (WEB-6, `services/leaderboard.board_page`), the anonymized text feed on `/proof` and at
`/api/turns` (WEB-7, `services/proof.text_feed`), and the share block after a replay and a live round (WEB-8,
`channels/share.py`). T08: the Nebius models on `/proof` and at `/proof.json` (MOD-5, MOD-6, `services/proof.nebius_proof`).
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import segno
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Receive, Scope, Send

from app.changelog import load_changelog
from app.channels import formatting, share
from app.config import Settings
from app.core.nickname import MESSAGES as NICKNAME_MESSAGES
from app.core.nickname import clean_nickname
from app.core.parser import parse_probability
from app.db import session_scope
from app.models import Forecast, Player, Question
from app.services import benchmark, history, leaderboard as boards, play, players, proof, replay, replay_stats
from app.stations import get_station
from app.timeutil import as_utc

log = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

NAV: tuple[tuple[str, str], ...] = (
    ("/", "Replay"),
    ("/live", "Live"),
    ("/me", "My calls"),
    ("/leaderboard", "Leaderboard"),
    ("/proof", "Proof"),
    ("/benchmark", "Benchmark"),
    ("/about", "About"),
    ("/changelog", "Changelog"),
)

SITE_TZ = "America/New_York"  # times not tied to one station (results ETA) are shown in ET
TEXT_KEYWORD = "PLAY"
START_KEYWORD = "START"  # the Linq brief's START button; the bot takes START like PLAY (`linq/bot.py`)
NEXT_PAGES = ("/live", "/me")  # where the nickname form may send people back to (no open redirects)

router = APIRouter()


# ============================================================================================ play-by-text panel
@dataclass(frozen=True)
class TextPanel:
    """The play-by-text panel (WEB-4): the game number, the keyword, an `sms:` link and the QR code, plus the Linq
    brief's START button (an `sms:` link with START filled in)."""

    number_e164: str
    number_display: str
    keyword: str
    sms_href: str
    start_keyword: str = START_KEYWORD
    start_href: str = ""


def text_panel_for(settings: Settings) -> TextPanel | None:
    """The panel for `LINQ_PHONE_NUMBER`, or `None` (panel hidden) when it is unset or not a phone number."""
    number = formatting.game_number(settings.linq_phone_number)
    if number is None:
        if settings.linq_phone_number:
            log.warning("LINQ_PHONE_NUMBER is not a phone number; the play-by-text panel stays hidden")
        return None
    return TextPanel(number_e164=number, number_display=formatting.phone_display(number), keyword=TEXT_KEYWORD,
                     sms_href=formatting.sms_uri(number, TEXT_KEYWORD),
                     start_href=formatting.sms_uri(number, START_KEYWORD))


def qr_svg(panel: TextPanel) -> bytes:
    """An SVG QR code that opens a message to the game number with `PLAY` filled in."""
    buffer = io.BytesIO()
    segno.make(panel.sms_href, error="m").save(buffer, kind="svg", scale=8, border=2, xmldecl=False,
                                               title=f"Text {panel.keyword} to {panel.number_display}")
    return buffer.getvalue()


def hide_text_panel(app: Any) -> None:
    """Hide the play-by-text panel, the `sms:` link and `/qr.svg` (the configured number isn't our Linq line, so it
    must never be shown publicly; T12 line check)."""
    app.state.templates.env.globals["text_panel"] = None
    app.state.qr_svg = None


def share_base_for(settings: Settings) -> Callable[[Request], str]:
    """The site's public address for share links: `PUBLIC_BASE_URL`, else the address this request came in on."""

    def share_base(request: Request) -> str:
        return (settings.public_base_url or "").strip() or str(request.base_url)

    return share_base


def make_templates(settings: Settings, version_info: dict[str, str]) -> Jinja2Templates:
    """Jinja environment with the site-wide values every page needs (nav, repo link, version, text panel)."""
    templates = Jinja2Templates(directory=TEMPLATES_DIR)
    templates.env.filters["targethour"] = formatting.target_hour_label  # H1 target: "3 PM EST today" (T15)
    templates.env.globals.update(
        nav=NAV,
        github_repo_url=(settings.github_repo_url or "").rstrip("/") or None,
        site_version=version_info.get("version", "dev"),
        quick_picks=replay.QUICK_PICKS,
        text_panel=text_panel_for(settings),
        site_tz=SITE_TZ,
        share_base=share_base_for(settings),  # share block (WEB-8, T18)
        replay_share=share.replay_share,
        live_share=share.live_share,
    )
    templates.env.filters.update(
        pct=formatting.percent,
        brier=formatting.brier_text,
        signed=formatting.signed,
        temp=formatting.temp_f,
        day=formatting.day_label,
        shortday=formatting.short_day,
        runlabel=formatting.nbm_run_label,
        clock=formatting.clock_label,
        when=formatting.when_label,
        targetday=formatting.target_day_label,
        ago=formatting.ago_label,
        latency=formatting.latency_label,
        waiting=formatting.waiting_label,
    )
    return templates


# ================================================================================================ request time
class ReceivedAtMiddleware:
    """Stamps every HTTP request with the app clock as it arrives (`request.state.received_at`): the web `lock_ts`
    is the request receipt time (SPEC §5.6), not the moment the handler gets to run."""

    def __init__(self, app: ASGIApp, clock: Callable[[], datetime]) -> None:
        self.app = app
        self.clock = clock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope.setdefault("state", {})["received_at"] = self.clock()
        await self.app(scope, receive, send)


def received_at(request: Request) -> datetime:
    """When the request reached the app (falls back to the app clock if the middleware isn't installed)."""
    stamp = getattr(request.state, "received_at", None)
    return as_utc(stamp if stamp is not None else request.app.state.clock())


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
    if step is not None and step.reveal is not None:  # a valid answer: count the demo run (never a player, no cookie)
        replay_stats.record_answer_safely(getattr(request.app.state, "session_factory", None), received_at(request),
                                          completed=step.summary is not None)
    if is_htmx(request):
        return render(request, "partials/replay_body.html", step=step)
    return render(request, "index.html", step=step, path="/")


@router.get("/replay/answer")
def replay_answer_get() -> RedirectResponse:
    """A bookmarked or reloaded answer URL starts a fresh replay."""
    return RedirectResponse("/", status_code=303)


# ================================================================================================ live round
MSG_ASK_NUMBER = "Enter one chance from 0 to 100 (like 65). Yes/no or several numbers won't lock."
MSG_GONE = "That question isn't open any more. Here's what is:"
MSG_UNAVAILABLE = "That question can't take answers right now. Here's what is open:"


@dataclass(frozen=True)
class Notice:
    """A one-line note above the live round (closed, already locked, bad input). `kind` styles it."""

    text: str
    kind: str = "info"  # info | error


@dataclass(frozen=True)
class LiveStep:
    """One render of the live round: an optional note, the reveal just locked, then the next step."""

    next: play.NextStep
    now: datetime
    reveal: play.Reveal | None = None
    notice: Notice | None = None
    ref: str | None = None


def _models(request: Request) -> play.ModelNames:
    settings: Settings = request.app.state.settings
    return settings.nebius_model_list


def _cookie_token(request: Request) -> str | None:
    return request.cookies.get(players.WEB_COOKIE)


def set_player_cookie(request: Request, response: Response, player: Player | None) -> None:
    """(Re)issue the `ci_player` cookie for `player`: HttpOnly, SameSite=Lax, Secure in prod, 30 days."""
    if player is None or not player.web_token:
        return
    settings: Settings = request.app.state.settings
    response.set_cookie(players.WEB_COOKIE, player.web_token, max_age=players.WEB_COOKIE_MAX_AGE_S, path="/",
                        httponly=True, samesite="lax", secure=settings.is_prod)


def _known_player(session: Session, request: Request, now: datetime) -> Player | None:
    player = players.web_player(session, _cookie_token(request))
    if player is not None:
        player.last_seen_at = now
    return player


def _int(text: str | None) -> int | None:
    try:
        return int((text or "").strip())
    except ValueError:
        return None


def _render_live(request: Request, step: LiveStep, player: Player | None) -> HTMLResponse:
    """The live-round step as an htmx partial, or the full page for a plain form post (always 200: htmx doesn't swap
    error responses, and a bad answer is shown as a note on the same question)."""
    if is_htmx(request):
        response = render(request, "partials/live_body.html", step=step, now=step.now)
    else:
        response = render(request, "live.html", step=step, now=step.now, path="/live", player=player,
                          nickname_note=None)
    set_player_cookie(request, response, player)
    return response


@router.get("/live", response_class=HTMLResponse)
def live(request: Request, ref: str | None = None) -> HTMLResponse:
    """Live round (WEB-3): the next open question this browser hasn't locked, round complete, or paused (OPS-4)."""
    now = received_at(request)
    with session_scope(request.app.state.session_factory) as session:
        player = _known_player(session, request, now)
        step = LiveStep(next=play.next_step(session, player, now), now=now, ref=players.clean_source_tag(ref))
        session.commit()
        response = render(request, "live.html", step=step, now=now, player=player,
                          nickname_note=_nickname_note(request.query_params.get("nick")))
        set_player_cookie(request, response, player)
        return response


@router.post("/live/answer", response_class=HTMLResponse)
def live_answer(
    request: Request,
    question_id: str = Form(""),
    prompt_snapshot_id: str = Form(""),
    p: str = Form(""),
    ref: str = Form(""),
) -> HTMLResponse:
    """Lock + reveal + next (htmx partial; full page without JS). `lock_ts` = when the request reached the app."""
    lock_ts = received_at(request)
    source_tag = players.clean_source_tag(ref)
    with session_scope(request.app.state.session_factory) as session:
        question = session.get(Question, _int(question_id) or 0)
        known = _known_player(session, request, lock_ts)
        if question is None or question.is_shadow:
            step = LiveStep(next=play.next_step(session, known, lock_ts), now=lock_ts, ref=source_tag,
                            notice=Notice(MSG_GONE))
            session.commit()
            return _render_live(request, step, known)
        parsed = parse_probability(p)
        if parsed.value is None:  # ask again on the same question (no player is created for a typo)
            shown = play.prompt(session, question, known, lock_ts)
            nxt = play.NextStep(prompt=shown, paused=False) if shown else play.next_step(session, known, lock_ts)
            step = LiveStep(next=nxt, now=lock_ts, ref=source_tag,
                            notice=Notice(MSG_ASK_NUMBER if shown else MSG_GONE, "error" if shown else "info"))
            session.commit()
            return _render_live(request, step, known)
        player, _ = players.ensure_web_player(session, _cookie_token(request), lock_ts, source_tag)
        result = play.lock(session, player=player, question=question, p=parsed.value, lock_ts=lock_ts,
                           prompt_snapshot_id=_int(prompt_snapshot_id), channel=players.CHANNEL_WEB)
        reveal, notice = None, None
        if result.status in (play.LOCKED, play.ALREADY_LOCKED) and result.forecast_id is not None:
            forecast = session.get(Forecast, result.forecast_id)
            assert forecast is not None
            reveal = play.reveal(session, forecast, _models(request))
            if result.status == play.ALREADY_LOCKED:
                notice = Notice(f"You already locked this one at {formatting.percent(forecast.p)}. "
                                "Your first answer stands.")
        elif result.status == play.CLOSED:
            tz = get_station(question.station).tz
            notice = Notice(f"That one closed at {formatting.clock_label(question.lock_deadline, tz)}. "
                            "Here's the next:")
        else:
            notice = Notice(MSG_UNAVAILABLE)
        step = LiveStep(next=play.next_step(session, player, lock_ts), now=lock_ts, reveal=reveal, notice=notice,
                        ref=source_tag)
        session.commit()
        return _render_live(request, step, player)


@router.get("/live/answer")
def live_answer_get() -> RedirectResponse:
    """A bookmarked or reloaded answer URL goes back to the live round."""
    return RedirectResponse("/live", status_code=303)


# ===================================================================================================== my calls
def _nickname_note(code: str | None) -> Notice | None:
    if not code:
        return None
    if code == "saved":
        return Notice("Nickname saved.")
    if code == "cleared":
        return Notice("Nickname cleared. You show as Player and a number.")
    if code in NICKNAME_MESSAGES:
        return Notice(NICKNAME_MESSAGES[code], "error")
    return None


@router.get("/me", response_class=HTMLResponse)
def me(request: Request) -> HTMLResponse:
    """Returning visitor (WEB-3): this browser's locked calls, settled scorecards and standing."""
    now = received_at(request)
    with session_scope(request.app.state.session_factory) as session:
        player = _known_player(session, request, now)
        mine = history.player_history(session, player, _models(request)) if player is not None else None
        session.commit()
        response = render(request, "me.html", history=mine, player=player, now=now,
                          nickname_note=_nickname_note(request.query_params.get("nick")))
        set_player_cookie(request, response, player)
        return response


@router.post("/me/nickname", response_class=HTMLResponse)
def me_nickname(request: Request, nickname: str = Form(""), next_page: str = Form("/me", alias="next")) -> Response:
    """Save (or clear) the optional nickname: ≤ 24 characters, a light word filter, nothing phone- or email-shaped.
    htmx gets the form back with a note; a plain form post is redirected to `next` (`/live` or `/me`)."""
    now = received_at(request)
    target = next_page if next_page in NEXT_PAGES else "/me"
    with session_scope(request.app.state.session_factory) as session:
        player = players.web_player(session, _cookie_token(request))
        check = clean_nickname(nickname)
        if check.ok and (player is not None or check.value is not None):  # clearing needs no new player
            player, _ = players.ensure_web_player(session, _cookie_token(request), now)
            players.set_nickname(player, nickname)
        code = check.error or ("saved" if check.value else "cleared")
        session.commit()
        if is_htmx(request):
            response: Response = render(request, "partials/nickname_form.html", player=player, next_page=target,
                                        nickname_note=_nickname_note(code))
        else:
            response = RedirectResponse(f"{target}?nick={code}", status_code=303)
        set_player_cookie(request, response, player)
        return response


@router.get("/qr.svg")
def qr_code(request: Request) -> Response:
    """QR code for `sms:<LINQ_PHONE_NUMBER>` with `PLAY` filled in (WEB-4); 404 when no number is configured."""
    svg: bytes | None = request.app.state.qr_svg
    if svg is None:
        return Response("No text number is configured.", status_code=404, media_type="text/plain")
    return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})


@router.get("/leaderboard", response_class=HTMLResponse)
def leaderboard(request: Request, cohort: str = boards.COHORT_OUTSIDE) -> HTMLResponse:
    """Leaderboard (WEB-6): players and the Baseline / Raw sims / AI / Crowd rows ranked together by mean edge, with
    Provisional badges and the cohort counters. `?cohort=testers` shows the testers, who never count as outside."""
    chosen = cohort if cohort in (boards.COHORT_OUTSIDE, boards.COHORT_TESTERS) else boards.COHORT_OUTSIDE
    with session_scope(request.app.state.session_factory) as session:
        page = boards.board_page(session, _models(request), chosen)
        demos = replay_stats.read_stats(session)
    return render(request, "leaderboard.html", board=page, replay_stats=demos)


def _text_feed(request: Request) -> proof.TextFeed:
    settings: Settings = request.app.state.settings
    with session_scope(request.app.state.session_factory) as session:
        return proof.text_feed(session, settings.public_player_cap)


@router.get("/proof", response_class=HTMLResponse)
def proof_page(request: Request) -> HTMLResponse:
    """Proof page: the Linq craft list with live counts (T12), the anonymized live text feed (T18, WEB-7) and the
    Nebius models with their logged calls (T08, MOD-5/MOD-6; a model's answer stays masked until its question settles)."""
    with session_scope(request.app.state.session_factory) as session:
        craft = proof.linq_craft(session)
        nebius = proof.nebius_proof(session, request.app.state.settings)
    return render(request, "proof.html", craft=craft, feed=_text_feed(request), models=_models(request),
                  nebius=nebius, now=received_at(request))


@router.get("/api/turns")
def api_turns(request: Request) -> JSONResponse:
    """The anonymized text feed as JSON (the Linq brief's redacted recent turns): no phone numbers, chat ids, names,
    message text or probabilities."""
    return JSONResponse(proof.feed_json(_text_feed(request)))


def _iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat() if value is not None else None


@router.get("/proof.json")
def proof_json(request: Request) -> JSONResponse:
    """The Nebius proof as JSON (MOD-5; Nebius brief "server responses"): model ids, calls, median response time,
    one sample request/response (answer masked until its question settles)."""
    with session_scope(request.app.state.session_factory) as session:
        nebius = proof.nebius_proof(session, request.app.state.settings)
    models = [{"model_id": m.model_id, "name": m.name, "family": m.family, "developer": m.developer,
               "release_date": m.release_date.isoformat() if m.release_date else None, "license": m.license,
               "price_usd_per_million_tokens": ({"input": m.price_in_per_m, "output": m.price_out_per_m}
                                                if m.price_in_per_m is not None else None),
               "calls": m.calls, "answers": m.answers, "no_forecast": m.no_forecast,
               "median_response_ms": m.p50_latency_ms, "avg_cost_usd_per_call": m.avg_cost_usd,
               "last_answer_at": _iso(m.last_answer_at)} for m in nebius.models]
    sample = None
    if nebius.sample is not None:
        s = nebius.sample
        sample = {"model_id": s.model_id, "name": s.name, "at": _iso(s.at), "response_ms": s.latency_ms,
                  "tokens_in": s.tokens_in, "tokens_out": s.tokens_out, "cost_usd": s.cost_usd,
                  "request": s.request, "answer": s.answer, "answer_masked": s.masked, "prompt_hash": s.prompt_hash,
                  "input_hash": s.input_hash}
    return JSONResponse({"nebius": {"base_url": request.app.state.settings.nebius_base_url,
                                    "configured": nebius.configured, "total_calls": nebius.total_calls,
                                    "models": models, "sample": sample}})


@router.get("/about", response_class=HTMLResponse)
def about(request: Request) -> HTMLResponse:
    """What's real vs precomputed vs mocked, data sources and attribution, AI tools."""
    return render(request, "about.html")


@router.get("/benchmark", response_class=HTMLResponse)
def benchmark_page(request: Request) -> HTMLResponse:
    """Preliminary benchmark tab (WEB-9): precomputed results when the BENCH-5 gate passed, else "In progress"."""
    page: benchmark.BenchmarkPage = request.app.state.benchmark
    grid = benchmark.arm_grid(page.doc) if page.published and page.doc is not None else {}
    return render(request, "benchmark.html", page=page, grid=grid)


@router.get("/changelog", response_class=HTMLResponse)
def changelog(request: Request) -> HTMLResponse:
    """Public changelog rendered from `data/changelog.yaml`, newest first (PROG-1)."""
    settings: Settings = request.app.state.settings
    entries = load_changelog(request.app.state.changelog_path, repo_url=settings.github_repo_url)
    return render(request, "changelog.html", entries=entries)

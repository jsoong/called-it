"""Every word the text bot sends (SPEC §6.2 copy templates) and the limits each message must meet (LINQ-5, I11).

Builders render the channel-agnostic dataclasses of `services/play.py` (`Prompt`, `Reveal`, `NextStep`) and
`services/leaderboard.py` (`Scorecard`, `PlayerRow`); they never compute a game number. `send_body` refuses any
message that breaks a rule, so nothing off-limits can reach Linq:

- plain text only (no markdown), at most 6 lines per message, a `link` part alone in its message;
- at most 3 messages per inbound text, and the first outbound in a new chat carries no link (`check_batch`);
- the idempotency key sits inside the message body and matches `/^[a-zA-Z0-9_-]+$/` (≤ 255 chars, I16);
- `override_optout` only on the one STOP confirmation (D-030);
- forecasting words only: never the banned trading words (I5).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from app.channels import formatting
from app.core.quiet_hours import QuietHours
from app.core.wording import has_banned_word
from app.services.leaderboard import PlayerRow, Scorecard
from app.services.play import ModelPick, NextStep, Prompt, Reveal

MAX_LINES = 6
MAX_PER_INBOUND = 3
TEXT_MAX_CHARS = 10_000  # Linq's limit per text part
LINK_MAX_CHARS = 2_048
SITE_TZ = "America/New_York"  # results ETA and other times not tied to one station
SHORT_PLACE = {"KNYC": "NYC"}  # QUESTION (H1) copy says "NYC (Central Park)" (SPEC §6.2)
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
_MARKDOWN = re.compile(r"\*\*|__|`|\]\(|^\s*#", re.MULTILINE)

# message_log.kind values (String(16))
KIND_CONSENT = "consent"  # CONSENT+Q: the first outbound in a chat (no link, no effect)
KIND_QUESTION = "question"
KIND_REVEAL = "reveal"
KIND_NEXT = "next"
KIND_SETTLEMENT = "settlement"
KIND_HELP = "help"
KIND_RULES = "rules"
KIND_SCORE = "score"
KIND_STOP = "stop"
KIND_GROUP = "group"
KIND_CAPPED = "capped"
KIND_WEB = "web"
KIND_FEEDBACK = "feedback"
KIND_ASK_NUMBER = "ask_number"
KIND_CLOSED = "closed"
KIND_STANDS = "stands"  # a number for a question that is already locked: the first answer stands

# ---------------------------------------------------------------------------------------- fixed copy (SPEC §6.2)
CONSENT_LINE = ("Called It: call today's weather vs weather models + open AI. We store your chat ID and answers to "
                "score you. Text STOP anytime.")
ASK_NUMBER = "Reply with one chance from 0 to 100 (like 65%). Yes/no or multiple numbers won't lock."
HELP = ("Called It: reply a number 0-100 to answer. SCORE = your stats. RULES = scoring. WEB = play on the web. "
        "STOP = quit.")
RULES = ("You give a % chance. Brier score = (chance - outcome)^2, lower is better. Edge = baseline's Brier minus "
         "yours. Your first answer locks. Hidden numbers show after you lock. Official NWS readings settle it.")
STOP = "You're unsubscribed from Called It. No more texts."
GROUP = "Called It works 1-on-1 so forecasts stay blind. Text this number directly to play."
CAPPED = "Called It's text line is full right now. Reply WEB to play the same live round on the web."
FEEDBACK_THANKS = "Thanks, noted."
FEEDBACK_EMPTY = "Reply FEEDBACK + your idea, all in one text."
CLOSED_LINE = "That one closed at {lock_label}. Here's the next:"
UNAVAILABLE_LINE = "That question can't take answers right now. Here's what's open:"
STANDS_LINE = "Your first answer stands: you {p}."
ROUND_DONE = "Round done. Results text after the official NWS reading ({eta_label}). Text SCORE anytime."
ROUND_DONE_NO_ETA = "Round done. Text SCORE anytime."
WAITING_LINE = "{waiting}: we open a question only once fresh forecast data is in. Text PLAY later."
PAUSED = "The live round is paused while we wait for fresh forecast data. Text PLAY to check again."
FEEDBACK_PROMPT = "What would make you play tomorrow? Reply FEEDBACK + your idea."
WEB_UNSET = "The web version isn't set up yet. Reply with a number to keep playing here."


# ================================================================================================ outgoing
@dataclass(frozen=True)
class Outgoing:
    """One message to send: exactly one of `text` (plain, ≤ 6 lines) or `link` (alone in its message)."""

    kind: str
    text: str | None = None
    link: str | None = None
    question_id: int | None = None  # the question a prompt, reveal or note is about (message_log.question_id)
    override_optout: bool = False  # only the STOP confirmation (D-030)

    def parts(self) -> list[dict[str, str]]:
        """Linq message parts: one `link` part, or one `text` part."""
        if self.link is not None:
            return [{"type": "link", "value": self.link}]
        return [{"type": "text", "value": self.text or ""}]


class MessageRuleError(ValueError):
    """A message (or a batch) breaks the SMS limits; it must not be sent."""


def check(message: Outgoing) -> list[str]:
    """Problems with one message: text vs link, line count, plain text, banned words, sizes, opt-out override."""
    problems: list[str] = []
    if (message.text is None) == (message.link is None):
        return ["a message needs exactly one of text or link"]
    if message.text is not None:
        text = message.text
        if not text.strip():
            problems.append("empty text")
        if len(text.splitlines()) > MAX_LINES:
            problems.append(f"{len(text.splitlines())} lines (max {MAX_LINES})")
        if len(text) > TEXT_MAX_CHARS:
            problems.append("text too long")
        if _MARKDOWN.search(text):
            problems.append("markdown in a plain-text message")
        if has_banned_word(text):
            problems.append("banned word")
    else:
        link = message.link or ""
        if not link.startswith(("https://", "http://")) or any(c.isspace() for c in link):
            problems.append("link must be a bare URL")
        if len(link) > LINK_MAX_CHARS:
            problems.append("link too long")
    if message.override_optout and message.kind != KIND_STOP:
        problems.append("override_optout is only for the STOP confirmation")
    return problems


def check_batch(messages: Sequence[Outgoing], *, first_outbound: bool) -> list[str]:
    """Problems with the replies to one inbound text: at most 3 messages, each valid, and — in a chat we have never
    written to — no link in the first message."""
    problems = [f"#{i + 1}: {p}" for i, m in enumerate(messages) for p in check(m)]
    if len(messages) > MAX_PER_INBOUND:
        problems.append(f"{len(messages)} messages for one inbound (max {MAX_PER_INBOUND})")
    if first_outbound and messages and messages[0].link is not None:
        problems.append("the first outbound in a chat can't carry a link")
    return problems


def key_ok(key: str) -> bool:
    """True when `key` is a valid idempotency key: letters, digits, `-`, `_`, 1–255 chars (I16)."""
    return bool(KEY_PATTERN.fullmatch(key or ""))


def send_body(message: Outgoing, key: str) -> dict[str, Any]:
    """The `POST /v3/chats/{chatId}/messages` body: parts plus `message.idempotency_key` (and `override_optout` for
    the STOP confirmation only). Raises `MessageRuleError` for a message or key that breaks the rules."""
    problems = check(message)
    if not key_ok(key):
        problems.append(f"bad idempotency key {key!r}")
    if problems:
        raise MessageRuleError("; ".join(problems))
    body: dict[str, Any] = {"message": {"parts": message.parts(), "idempotency_key": key}}
    if message.override_optout:
        body["override_optout"] = True
    return body


# ================================================================================================ helpers
def ascii_signed(value: float) -> str:
    """An edge with an ASCII sign for texts: `+0.015`, `-0.015`, `0.000` (web uses a typographic minus)."""
    return formatting.signed(value).replace(formatting.MINUS, "-")


def short_date(day: date) -> str:
    """`Fri Dec 18` (no year: texts are about this week)."""
    return f"{day:%a} {formatting.short_day(day)}"


def place_label(station: str, city: str) -> str:
    """The short place name in H1 copy: `NYC` for Central Park, else the city."""
    return SHORT_PLACE.get(station, city)


def _anchor_label(prompt: Prompt) -> str:
    return prompt.anchor_name  # "NBM", or "GFS" when the fallback gave the value (never call it NBM)


def question_lines(prompt: Prompt, now: datetime, *, first: bool) -> list[str]:
    """The QUESTION block (3 lines): city, target and `T`; the morning forecast and its run; how to reply. `first`
    uses the CONSENT+Q wording ("will it reach …", "Reply with a chance from 0 to 100.")."""
    threshold = formatting.temp_f(prompt.threshold_f)
    nbm = formatting.temp_f(prompt.nbm_value_f)
    run = formatting.nbm_run_label(prompt.nbm_run_utc, prompt.nbm_fetched_at)
    ask = f"will it reach {threshold} or more?" if first else f"{threshold} or more?"
    reply = "Reply with a chance from 0 to 100." if first else "Reply 0-100."
    if prompt.kind == "hourly_temp" and prompt.target_time_utc is not None:
        target = formatting.target_hour_label(prompt.target_time_utc, now, prompt.tz)
        obs = ""
        if prompt.obs_temp_f is not None and prompt.obs_time_utc is not None:
            obs = (f" · Latest obs: {formatting.temp_f(prompt.obs_temp_f)} at "
                   f"{formatting.clock_label(prompt.obs_time_utc, prompt.tz)}")
        return [f"{place_label(prompt.station, prompt.city)} ({prompt.station_label}) at {target}: {ask}",
                f"{_anchor_label(prompt)}: {nbm} for that hour ({run}){obs}",
                f"{reply} Locks at {formatting.clock_label(prompt.lock_deadline, prompt.tz)}."]
    day = formatting.target_day_label(prompt.target_date, now, prompt.tz)
    return [f"{prompt.city} high {day}: {ask}",
            f"Morning {_anchor_label(prompt)} forecast: {nbm} ({run})",
            reply]


def _results_eta_label(eta: datetime, quiet: QuietHours | None) -> str:
    """When the results text should arrive: the expected settlement, moved to the end of quiet hours if it falls
    inside them (settlement texts are held until 07:30 ET)."""
    text_at = quiet.release_at(eta) if quiet is not None else eta
    return "expected " + formatting.when_label(text_at, SITE_TZ)


def next_lines(step: NextStep, now: datetime, quiet: QuietHours | None) -> list[str]:
    """NEXT (≤ 4 lines): the next QUESTION, or round done with when results arrive (plus a line naming any city whose
    question isn't open yet), or the paused notice."""
    if step.prompt is not None:
        return question_lines(step.prompt, now, first=False)
    if step.paused:
        return [PAUSED]
    if step.results_eta_utc is None:
        lines = [ROUND_DONE_NO_ETA]
    else:
        lines = [ROUND_DONE.format(eta_label=_results_eta_label(step.results_eta_utc, quiet))]
    if step.waiting_cities:
        lines.append(WAITING_LINE.format(waiting=formatting.waiting_label(step.waiting_cities)))
    return lines


# ================================================================================================ builders
def consent(step: NextStep, now: datetime) -> Outgoing:
    """CONSENT+Q: the first outbound in a chat — consent line plus the first question, one message, no link."""
    if step.prompt is not None:
        lines = [CONSENT_LINE, *question_lines(step.prompt, now, first=True)]
        return Outgoing(KIND_CONSENT, "\n".join(lines), question_id=step.prompt.question_id)
    return Outgoing(KIND_CONSENT, "\n".join([CONSENT_LINE, PAUSED if step.paused else ROUND_DONE_NO_ETA]))


def next_message(step: NextStep, now: datetime, quiet: QuietHours | None, kind: str = KIND_NEXT) -> Outgoing:
    """Msg 2 after a reveal (or the reply to PLAY from a playing player): the next question or round done."""
    question_id = step.prompt.question_id if step.prompt is not None else None
    return Outgoing(kind, "\n".join(next_lines(step, now, quiet)), question_id=question_id)


def with_lead(lead: str, step: NextStep, now: datetime, quiet: QuietHours | None, kind: str) -> Outgoing:
    """A one-line note (closed, unavailable, first answer stands) followed by the next step, in one message."""
    question_id = step.prompt.question_id if step.prompt is not None else None
    return Outgoing(kind, "\n".join([lead, *next_lines(step, now, quiet)]), question_id=question_id)


def closed(lock_deadline: datetime, tz: str, step: NextStep, now: datetime, quiet: QuietHours | None) -> Outgoing:
    """CLOSED: "That one closed at {lock_label}. Here's the next:" plus the next step."""
    lead = CLOSED_LINE.format(lock_label=formatting.clock_label(lock_deadline, tz))
    if step.prompt is None:
        lead = f"That one closed at {formatting.clock_label(lock_deadline, tz)}."
    return with_lead(lead, step, now, quiet, KIND_CLOSED)


def ai_line(models: Sequence[ModelPick], tz: str) -> str:
    """`AI: Llama 52% in 420 ms · Qwen 70% in 1.8 s (6:20 AM EST)`; a model without a pick shows "no forecast";
    each pick carries its model's response time when stored (Nebius brief); one shared time at the end, or each
    pick's own time when they differ."""
    if not models:
        return "AI: not running yet"
    times = {m.model_ts for m in models if m.p is not None and m.model_ts is not None}
    shared = len(times) == 1
    parts = []
    for m in models:
        if m.p is None:
            parts.append(f"{m.name} no forecast")
            continue
        part = f"{m.name} {formatting.percent(m.p)}"
        if m.latency_ms is not None:
            part += f" in {formatting.latency_label(m.latency_ms)}"
        if not shared and m.model_ts is not None:
            part += f" ({formatting.clock_label(m.model_ts, tz)})"
        parts.append(part)
    line = "AI: " + " · ".join(parts)
    if shared:
        line += f" ({formatting.clock_label(next(iter(times)), tz)})"
    return line


def reveal(reveal_: Reveal) -> Outgoing:
    """REVEAL (Msg 1, ≤ 6 lines): You, Baseline, Raw sims, AI, Crowd (n ≥ 3), and the facts line — every number
    from `play.reveal`, aligned to the lock. No narrative text."""
    hidden, facts = reveal_.hidden, reveal_.facts
    lines = [f"Locked: you {formatting.percent(reveal_.p)}", f"Baseline: {formatting.percent(hidden.p_ref)}"]
    if hidden.raw is not None:
        note = f" ({hidden.raw.family_note})" if hidden.raw.family_note else ""
        lines.append(f"Raw sims: {hidden.raw.k} of {hidden.raw.m} ({formatting.percent(hidden.raw.p)}){note}")
    lines.append(ai_line(hidden.models, reveal_.tz))
    if hidden.crowd is not None:
        prov = ", prov." if hidden.crowd.provisional else ""
        lines.append(f"Crowd: {formatting.percent(hidden.crowd.p)} (n={hidden.crowd.n}{prov})")
    was = (f" (was {formatting.temp_f(facts.prompt_nbm_value_f)} at prompt)"
           if facts.prompt_nbm_value_f is not None else "")
    lines.append(f"{facts.anchor_name} {formatting.temp_f(facts.nbm_value_f)}{was}, "
                 f"{formatting.nbm_run_label(facts.nbm_run_utc, facts.nbm_fetched_at)} · {facts.station_label}")
    return Outgoing(KIND_REVEAL, "\n".join(lines), question_id=reveal_.question_id)


def settlement(card: Scorecard) -> Outgoing:
    """SETTLEMENT (≤ 5 lines): official reading and outcome, your Brier and edge, the reference picks at your lock,
    your rank, and — after a player's first settlement only — the feedback prompt."""
    outcome = "YES" if card.outcome else "NO"
    observed = formatting.temp_f(card.observed_f)
    if card.kind == "hourly_temp" and card.target_time_utc is not None:  # H1: the reading at the target hour
        what = (f"{place_label(card.station, card.city)} {formatting.hour_label(card.target_time_utc, card.tz)} "
                f"{short_date(card.target_date)}")
    else:
        what = f"{card.city} high {short_date(card.target_date)}"
    lines = [f"Settled: {what} = {observed} ({card.source_label}) -> {outcome}",
             f"You {formatting.percent(card.p)} · Brier {formatting.brier_text(card.brier)} · "
             f"Edge {ascii_signed(card.edge)}"]
    refs = [f"Baseline {formatting.percent(card.hidden.p_ref)}"]
    if card.hidden.raw is not None:
        refs.append(f"Sims {formatting.percent(card.hidden.raw.p)}")
    for m in card.hidden.models:
        refs.append(f"{m.name} {formatting.percent(m.p)}" if m.p is not None else f"{m.name} no forecast")
    lines.append(" · ".join(refs))
    if card.rank is not None:
        lines.append(f"Rank {card.rank} of {card.n_players}" + (" (provisional)" if card.provisional else ""))
    if card.first_settlement:
        lines.append(FEEDBACK_PROMPT)
    return Outgoing(KIND_SETTLEMENT, "\n".join(lines), question_id=card.question_id)


def score(row: PlayerRow | None, n_players: int, locked: int) -> Outgoing:
    """SCORE: your calls so far, mean Brier and edge, and your rank (from `leaderboard.player_standing`)."""
    if row is None:
        noun = "call" if locked == 1 else "calls"
        return Outgoing(KIND_SCORE, f"You have {locked} locked {noun}, none settled yet.\n"
                                    "Results text after the official NWS reading.")
    lines = [f"Your calls: {locked} locked, {row.n} settled",
             f"Mean Brier {formatting.brier_text(row.mean_brier)} · Mean edge {ascii_signed(row.mean_edge)}",
             f"Rank {row.rank} of {n_players}" + (" (provisional)" if row.provisional else "")]
    return Outgoing(KIND_SCORE, "\n".join(lines))


def web_link(public_base_url: str | None) -> Outgoing:
    """WEB (own message): `{PUBLIC_BASE_URL}/live` as a single `link` part; a short text when no URL is set."""
    base = (public_base_url or "").strip().rstrip("/")
    if not base.startswith(("https://", "http://")):
        return Outgoing(KIND_WEB, WEB_UNSET)
    return Outgoing(KIND_WEB, link=f"{base}/live")


def fixed(kind: str, text: str, *, question_id: int | None = None) -> Outgoing:
    """A fixed-copy message (HELP, RULES, GROUP, CAPPED, FEEDBACK, ASK_NUMBER)."""
    return Outgoing(kind, text, question_id=question_id)


def stop_confirmation() -> Outgoing:
    """The one STOP confirmation: sent with `override_optout` because Linq blocks sends after an opt-out keyword."""
    return Outgoing(KIND_STOP, STOP, override_optout=True)

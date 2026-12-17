"""Blind Replay (SPEC §5.10, WEB-2): settled days played blind, served from static, verified JSON.

The deck is `data/replay/blind_replay_v1.json`, built and checked offline by `scripts/build_replay_v1.py` (T03).
Every number shown comes from that file; scores use `app.core.scoring` on the stored baseline (I12).

Blind rule: `prompt_for()` is the only way to show an item before it is answered. It copies just the fields the
document lists in `visible_before_answer` (city, station, NBM forecast and run, threshold), so the date, baseline,
observed high and outcome cannot reach a pre-answer page (I1). `load_deck()` refuses a document whose visible list
names a hidden field.

Stateless: the page carries the player's own answers so far (opaque item ids and whole percents) in a hidden field.
The server recomputes everything from the deck on each answer, so a reload always starts fresh and a tampered or
out-of-order history simply restarts the replay.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, fields
from datetime import date
from pathlib import Path
from typing import Any

from app.core.scoring import score_forecast

REPLAY_V1_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "replay" / "blind_replay_v1.json"

# Fields a page may never show before the answer, whatever the document says.
HIDDEN_UNTIL_ANSWER = frozenset(
    {"date", "p_ref", "observed_high_f", "observed_high_time", "outcome", "cli_product", "cli_product_utc",
     "nbm_run_utc", "sources", "band", "sigma_floor", "continuity", "nbs_xnd_f"}
)
# Item fields `ReplayPrompt` is built from; all must be listed in the document's `visible_before_answer`.
PROMPT_ITEM_FIELDS = ("id", "station", "city", "station_name", "nbm_f", "nbm_run_label", "threshold_f")

QUICK_PICKS = (10, 30, 50, 70, 90)
MAX_ANSWERS_TEXT = 200  # a 3-item history is ~25 chars; anything longer is not from our form

MSG_EMPTY = "Pick a chance from 0 to 100 first."
MSG_NOT_WHOLE = "Use a whole number from 0 to 100."
MSG_RESTART = "That replay got out of step, so it starts again from question 1."

_PERCENT_RE = re.compile(r"[0-9]{1,3}")  # ASCII digits only, like the SMS parser (D-005)
_EDGE_EPSILON = 1e-12


class ReplayDataError(ValueError):
    """The replay document is missing or malformed. Callers fail closed (no replay rather than invented numbers)."""


class ReplayInputError(ValueError):
    """A player's answer can't be used. `message` is short, friendly copy for the page."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class ReplaySources:
    """Public URLs behind one item: the NBM MOS run, the CLI JSON and the raw CLI bulletin."""

    nbm_mos: str
    cli_json: str
    cli_text: str


@dataclass(frozen=True)
class ReplayItem:
    """One settled city-day, as stored in the replay document (SPEC §5.10 item JSON)."""

    id: str
    station: str
    city: str
    station_name: str
    nbm_f: float
    nbm_run_label: str
    threshold_f: int
    p_ref: float
    observed_high_f: int
    outcome: int
    date: date
    cli_product: str
    sources: ReplaySources


@dataclass(frozen=True)
class ReplayDeck:
    """A whole replay document: label, items in play order, and which item fields are visible before answering."""

    version: str
    badge: str
    items: tuple[ReplayItem, ...]
    visible_before_answer: tuple[str, ...]


@dataclass(frozen=True)
class ReplayPrompt:
    """What a player sees before answering one item. Holds no date, baseline, observed high or outcome."""

    id: str
    station: str
    city: str
    station_name: str
    nbm_f: float
    nbm_run_label: str
    threshold_f: int
    number: int  # 1-based position in the deck
    total: int


@dataclass(frozen=True)
class ReplayReveal:
    """One answered item: the player's chance vs the stored baseline, the official high, Brier scores and edge."""

    id: str
    number: int
    total: int
    station: str
    city: str
    station_name: str
    date: date
    nbm_f: float
    nbm_run_label: str
    threshold_f: int
    p: float
    p_ref: float
    observed_high_f: int
    outcome: int
    brier: float
    brier_ref: float
    edge: float
    cli_product: str
    sources: ReplaySources

    @property
    def beat_baseline(self) -> bool:
        """True when the player's Brier score is lower than the baseline's (positive edge)."""
        return self.edge > _EDGE_EPSILON

    @property
    def tied_baseline(self) -> bool:
        """True when the player and the baseline scored the same (edge 0 up to float noise)."""
        return abs(self.edge) <= _EDGE_EPSILON


@dataclass(frozen=True)
class ReplaySummary:
    """After the last item: every reveal plus mean Brier (player and baseline) and mean edge."""

    reveals: tuple[ReplayReveal, ...]
    mean_brier: float
    mean_brier_ref: float
    mean_edge: float
    beat_count: int

    @property
    def total(self) -> int:
        """Number of items played."""
        return len(self.reveals)


@dataclass(frozen=True)
class ReplayStep:
    """What the page shows next: an optional reveal, then either the next prompt or the summary.

    `answers` is the serialized history the page must send back with the next answer; `error` is friendly copy
    when the last input couldn't be used.
    """

    badge: str
    prompt: ReplayPrompt | None = None
    reveal: ReplayReveal | None = None
    summary: ReplaySummary | None = None
    answers: str = ""
    error: str | None = None


# --------------------------------------------------------------------------------------------- loading the deck


def load_deck(path: Path = REPLAY_V1_PATH) -> ReplayDeck:
    """Read and validate a replay document. Raises `ReplayDataError` on anything that doesn't add up (fail closed).

    Checks: required fields and types, unique ids, probabilities in [0, 1], outcome = 1[observed ≥ T], and that
    `visible_before_answer` covers the prompt fields without naming any hidden field.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReplayDataError(f"can't read replay document {path.name}: {exc}") from exc
    return parse_deck(raw)


def parse_deck(raw: Any) -> ReplayDeck:
    """Validate an already-decoded replay document (see `load_deck`)."""
    if not isinstance(raw, dict):
        raise ReplayDataError("replay document must be a JSON object")
    version = _require_str(raw, "version", "document")
    badge = _require_str(raw, "badge", "document")

    visible = raw.get("visible_before_answer")
    if not isinstance(visible, list) or not all(isinstance(v, str) for v in visible):
        raise ReplayDataError("visible_before_answer must be a list of field names")
    leaked = sorted(set(visible) & HIDDEN_UNTIL_ANSWER)
    if leaked:
        raise ReplayDataError(f"visible_before_answer names hidden fields: {leaked}")
    missing = [f for f in PROMPT_ITEM_FIELDS if f not in visible]
    if missing:
        raise ReplayDataError(f"visible_before_answer must include {missing}")

    raw_items = raw.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ReplayDataError("replay document needs a non-empty items list")
    items = tuple(_parse_item(item, index) for index, item in enumerate(raw_items))
    ids = [item.id for item in items]
    if len(set(ids)) != len(ids):
        raise ReplayDataError("item ids must be unique")
    return ReplayDeck(version=version, badge=badge, items=items, visible_before_answer=tuple(visible))


def _parse_item(raw: Any, index: int) -> ReplayItem:
    where = f"item {index}"
    if not isinstance(raw, dict):
        raise ReplayDataError(f"{where} must be an object")
    item_id = _require_str(raw, "id", where)
    if "," in item_id or ":" in item_id:
        raise ReplayDataError(f"{where} id must not contain ',' or ':'")
    threshold = _require_int(raw, "threshold_f", where)
    observed = _require_int(raw, "observed_high_f", where)
    outcome = _require_int(raw, "outcome", where)
    if outcome not in (0, 1):
        raise ReplayDataError(f"{where} outcome must be 0 or 1")
    if outcome != int(observed >= threshold):
        raise ReplayDataError(f"{where} outcome disagrees with observed high vs threshold")
    p_ref = _require_number(raw, "p_ref", where)
    if not 0.0 <= p_ref <= 1.0:
        raise ReplayDataError(f"{where} p_ref must be in [0, 1]")
    try:
        day = date.fromisoformat(_require_str(raw, "date", where))
    except ValueError as exc:
        raise ReplayDataError(f"{where} date must be YYYY-MM-DD") from exc
    sources = raw.get("sources")
    if not isinstance(sources, dict):
        raise ReplayDataError(f"{where} sources must be an object")
    return ReplayItem(
        id=item_id,
        station=_require_str(raw, "station", where),
        city=_require_str(raw, "city", where),
        station_name=_require_str(raw, "station_name", where),
        nbm_f=_require_number(raw, "nbm_f", where),
        nbm_run_label=_require_str(raw, "nbm_run_label", where),
        threshold_f=threshold,
        p_ref=p_ref,
        observed_high_f=observed,
        outcome=outcome,
        date=day,
        cli_product=_require_str(raw, "cli_product", where),
        sources=ReplaySources(
            nbm_mos=_require_str(sources, "nbm_mos", f"{where} sources"),
            cli_json=_require_str(sources, "cli_json", f"{where} sources"),
            cli_text=_require_str(sources, "cli_text", f"{where} sources"),
        ),
    )


def _require_str(raw: dict[str, Any], key: str, where: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ReplayDataError(f"{where} needs a non-empty string {key!r}")
    return value


def _require_int(raw: dict[str, Any], key: str, where: str) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReplayDataError(f"{where} needs an integer {key!r}")
    return value


def _require_number(raw: dict[str, Any], key: str, where: str) -> float:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ReplayDataError(f"{where} needs a finite number {key!r}")
    return float(value)


# ------------------------------------------------------------------------------------------------- playing it


def prompt_for(deck: ReplayDeck, index: int) -> ReplayPrompt:
    """The pre-answer view of item `index` (0-based): only `PROMPT_ITEM_FIELDS`, all listed as visible."""
    item = deck.items[index]
    visible = {name: getattr(item, name) for name in PROMPT_ITEM_FIELDS if name in deck.visible_before_answer}
    return ReplayPrompt(**visible, number=index + 1, total=len(deck.items))


def first_step(deck: ReplayDeck) -> ReplayStep:
    """A fresh replay: question 1, no answers yet (what every page load shows)."""
    return ReplayStep(badge=deck.badge, prompt=prompt_for(deck, 0))


def parse_percent(text: str | None) -> int:
    """A whole percent 0–100 from the web form (`"65"`, `" 65 "`, `"65%"`). Raises `ReplayInputError` otherwise."""
    cleaned = (text or "").strip().removesuffix("%").strip()
    if not cleaned:
        raise ReplayInputError(MSG_EMPTY)
    if not _PERCENT_RE.fullmatch(cleaned) or int(cleaned) > 100:
        raise ReplayInputError(MSG_NOT_WHOLE)
    return int(cleaned)


def parse_answers(deck: ReplayDeck, text: str | None) -> list[tuple[ReplayItem, int]]:
    """Decode the hidden history (`"v1-1:30,v1-2:55"`). It must answer the deck's first items, in order.

    Raises `ReplayInputError` for anything else (tampered, reordered, too long, more answers than items).
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) > MAX_ANSWERS_TEXT:
        raise ReplayInputError(MSG_RESTART)
    parts = text.split(",")
    if len(parts) > len(deck.items):
        raise ReplayInputError(MSG_RESTART)
    history: list[tuple[ReplayItem, int]] = []
    for index, part in enumerate(parts):
        item_id, sep, percent_text = part.partition(":")
        if not sep or item_id != deck.items[index].id:
            raise ReplayInputError(MSG_RESTART)
        try:
            percent = parse_percent(percent_text)
        except ReplayInputError as exc:
            raise ReplayInputError(MSG_RESTART) from exc
        history.append((deck.items[index], percent))
    return history


def serialize_answers(history: list[tuple[ReplayItem, int]]) -> str:
    """Encode a history for the page's hidden field (inverse of `parse_answers`)."""
    return ",".join(f"{item.id}:{percent}" for item, percent in history)


def reveal_for(item: ReplayItem, percent: int, index: int, total: int) -> ReplayReveal:
    """Score one answer against the item's stored baseline and official outcome (SPEC §5.8: edge = BS_ref − BS)."""
    p = percent / 100
    score = score_forecast(p, item.outcome, item.p_ref)
    return ReplayReveal(
        id=item.id,
        number=index + 1,
        total=total,
        station=item.station,
        city=item.city,
        station_name=item.station_name,
        date=item.date,
        nbm_f=item.nbm_f,
        nbm_run_label=item.nbm_run_label,
        threshold_f=item.threshold_f,
        p=p,
        p_ref=item.p_ref,
        observed_high_f=item.observed_high_f,
        outcome=item.outcome,
        brier=score.brier,
        brier_ref=score.brier_ref,
        edge=score.edge,
        cli_product=item.cli_product,
        sources=item.sources,
    )


def summarize(reveals: list[ReplayReveal]) -> ReplaySummary:
    """Mean Brier (player and baseline), mean edge, and how many items beat the baseline."""
    if not reveals:
        raise ValueError("nothing to summarize")
    n = len(reveals)
    return ReplaySummary(
        reveals=tuple(reveals),
        mean_brier=sum(r.brier for r in reveals) / n,
        mean_brier_ref=sum(r.brier_ref for r in reveals) / n,
        mean_edge=sum(r.edge for r in reveals) / n,
        beat_count=sum(1 for r in reveals if r.beat_baseline),
    )


def answer(deck: ReplayDeck, item_id: str | None, percent_text: str | None, answers_text: str | None) -> ReplayStep:
    """Handle one answer: reveal it, then show the next question, or the summary after the last one.

    A bad percent re-shows the same question with a friendly error (nothing locks). A history or item id that
    doesn't match the deck order restarts the replay at question 1.
    """
    try:
        history = parse_answers(deck, answers_text)
    except ReplayInputError:
        return _restart(deck)
    index = len(history)
    if index >= len(deck.items) or deck.items[index].id != (item_id or "").strip():
        return _restart(deck)

    try:
        percent = parse_percent(percent_text)
    except ReplayInputError as exc:
        return ReplayStep(
            badge=deck.badge, prompt=prompt_for(deck, index), answers=serialize_answers(history), error=exc.message
        )

    item = deck.items[index]
    history.append((item, percent))
    total = len(deck.items)
    reveal = reveal_for(item, percent, index, total)
    if index + 1 < total:
        return ReplayStep(
            badge=deck.badge, reveal=reveal, prompt=prompt_for(deck, index + 1), answers=serialize_answers(history)
        )
    reveals = [reveal_for(it, pc, i, total) for i, (it, pc) in enumerate(history)]
    return ReplayStep(
        badge=deck.badge, reveal=reveal, summary=summarize(reveals), answers=serialize_answers(history)
    )


def _restart(deck: ReplayDeck) -> ReplayStep:
    return ReplayStep(badge=deck.badge, prompt=prompt_for(deck, 0), error=MSG_RESTART)


def prompt_field_names() -> tuple[str, ...]:
    """Every attribute a `ReplayPrompt` carries (tests use it to prove no hidden field is among them)."""
    return tuple(f.name for f in fields(ReplayPrompt))

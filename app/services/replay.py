"""Blind Replay (SPEC §5.10, WEB-2): settled days played blind, served from static, verified JSON.

Two documents, both static and checked offline:
- `data/replay/blind_replay_v1.json` (T03, `scripts/build_replay_v1.py`): Dec 14–16 highs, NBM MOS + Normal baseline.
- `data/replay/blind_replay_v2.json` (T19, `scripts/build_replay_v2.py`): frozen, settled live rounds exported from
  the production database, each with its as-issued snapshot (baseline, raw sims `k of M` and the family label) and
  every Nebius model's pick (the last model snapshot before the lock, with its time; `null` = "no forecast").
`combine_decks` serves v2 items first and fills up to `REPLAY_LENGTH` with v1 items; without a valid v2 file the
replay is exactly v1 (fallback). Every number shown comes from those files; scores use `app.core.scoring` on the
stored numbers (I12).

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
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.core.scoring import brier as brier_score, score_forecast

REPLAY_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "replay"
REPLAY_V1_PATH = REPLAY_DIR / "blind_replay_v1.json"
REPLAY_V2_PATH = REPLAY_DIR / "blind_replay_v2.json"
REPLAY_LENGTH = 3  # SPEC §5.10: summary after 3 (the 45-second target)
SETTLED_BY_CLI, SETTLED_BY_ACIS = "iem_cli", "acis"
DEFAULT_TZ = "America/New_York"
_POINT_IN_TIME_SLACK = 1e-9

# Fields a page may never show before the answer, whatever the document says.
HIDDEN_UNTIL_ANSWER = frozenset(
    {"date", "p_ref", "observed_high_f", "observed_high_time", "outcome", "cli_product", "cli_product_utc",
     "nbm_run_utc", "sources", "band", "sigma_floor", "continuity", "nbs_xnd_f",
     # v2 (live rounds): everything that was hidden until lock on the day stays hidden until the answer here
     "raw_sims", "models", "lock_deadline", "snapshot", "settlement_source", "settlement_product_utc",
     "raw_payload_ids", "question_id", "code", "tz"}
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
    """Public URLs behind one item. v1: the NBM MOS run, the CLI JSON and the raw CLI bulletin. v2 (live rounds): the
    Open-Meteo NBM and ensemble requests the snapshot was built from, then the CLI (or ACIS when it settled there)."""

    nbm_mos: str | None = None
    cli_json: str | None = None
    cli_text: str | None = None
    nbm: str | None = None
    ensemble: str | None = None
    acis: str | None = None

    @property
    def links(self) -> tuple[tuple[str, str], ...]:
        """`(label, url)` pairs in reading order: forecast first, then the official reading."""
        labeled = (("NBM MOS run", self.nbm_mos), ("Open-Meteo NBM forecast", self.nbm),
                   ("Open-Meteo ensembles", self.ensemble), ("NWS daily climate report", self.cli_text),
                   ("NOAA ACIS daily max", self.acis))
        return tuple((label, url) for label, url in labeled if url)


@dataclass(frozen=True)
class ReplayRawSims:
    """"k of M sims" from the untouched ensemble members of the as-issued snapshot (SPEC §5.3 step 5)."""

    k: int
    m: int
    p: float
    families: str  # ECMWF+GEFS | ECMWF | GEFS

    @property
    def family_note(self) -> str | None:
        """`"GEFS only"` / `"ECMWF only"` when one family carried the snapshot (SPEC §5.2), else `None`."""
        return f"{self.families} only" if self.families in ("ECMWF", "GEFS") else None


@dataclass(frozen=True)
class ReplayModelPick:
    """One Nebius model's pick for a live round: its last snapshot before the lock (`p=None` → "no forecast")."""

    model_id: str
    name: str
    p: float | None
    model_ts: datetime | None


@dataclass(frozen=True)
class ReplayModelLine:
    """A model's pick in the reveal, with its Brier score when it made one."""

    name: str
    p: float | None
    model_ts: datetime | None
    brier: float | None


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
    cli_product: str | None  # None only when a live round settled from ACIS (no CLI bulletin)
    sources: ReplaySources
    badge: str = ""  # the document's precomputed label (NFR-3), shown on this item's cards
    anchor_name: str = "NBM"  # "GFS" when a live snapshot used the gfs_seamless fallback (D-019)
    tz: str = DEFAULT_TZ  # station time zone, for the model pick times
    raw_sims: ReplayRawSims | None = None  # v2 only
    models: tuple[ReplayModelPick, ...] | None = None  # v2 only (None = the item predates the AI line)
    lock_deadline: datetime | None = None  # v2 only
    settlement_source: str = SETTLED_BY_CLI


@dataclass(frozen=True)
class ReplayDeck:
    """A whole replay document: label, items in play order, and which item fields are visible before answering."""

    version: str
    badge: str
    items: tuple[ReplayItem, ...]
    visible_before_answer: tuple[str, ...]


@dataclass(frozen=True)
class ReplayPrompt:
    """What a player sees before answering one item. Holds no date, baseline, raw sims, model pick, observed high or
    outcome."""

    id: str
    station: str
    city: str
    station_name: str
    nbm_f: float
    nbm_run_label: str
    threshold_f: int
    number: int  # 1-based position in the deck
    total: int
    badge: str = ""
    anchor_name: str = "NBM"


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
    cli_product: str | None
    sources: ReplaySources
    badge: str = ""
    anchor_name: str = "NBM"
    tz: str = DEFAULT_TZ
    raw_sims: ReplayRawSims | None = None
    brier_raw: float | None = None
    models: tuple[ReplayModelLine, ...] | None = None  # None: no AI line for this item (v1)
    settlement_source: str = SETTLED_BY_CLI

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
    `visible_before_answer` covers the prompt fields without naming any hidden field. v2 items also need raw sims
    with p = k / M and model picks timed at or before the lock (point in time, I6).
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
    items = tuple(_parse_item(item, index, badge) for index, item in enumerate(raw_items))
    ids = [item.id for item in items]
    if len(set(ids)) != len(ids):
        raise ReplayDataError("item ids must be unique")
    return ReplayDeck(version=version, badge=badge, items=items, visible_before_answer=tuple(visible))


def combine_decks(first: ReplayDeck | None, fallback: ReplayDeck | None,
                  length: int = REPLAY_LENGTH) -> ReplayDeck | None:
    """The deck the site serves (SPEC §5.10 v3): `first`'s items (v2, the frozen live rounds), then `fallback`'s (v1)
    to fill up to `length` items. Either deck may be missing; with neither there is no replay (paused notice).

    Each item keeps its own document's badge; the combined deck takes `first`'s badge and version label.
    """
    decks = [deck for deck in (first, fallback) if deck is not None]
    if not decks:
        return None
    items = tuple(item for deck in decks for item in deck.items)[:length]
    ids = [item.id for item in items]
    if len(set(ids)) != len(ids):
        raise ReplayDataError("item ids must be unique across replay documents")
    used = {item.id for item in items}
    versions = [deck.version for deck in decks if any(item.id in used for item in deck.items)]
    return ReplayDeck(version="+".join(versions), badge=decks[0].badge, items=items,
                      visible_before_answer=PROMPT_ITEM_FIELDS)


def _parse_item(raw: Any, index: int, badge: str = "") -> ReplayItem:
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
    p_ref = _require_probability(raw, "p_ref", where)
    try:
        day = date.fromisoformat(_require_str(raw, "date", where))
    except ValueError as exc:
        raise ReplayDataError(f"{where} date must be YYYY-MM-DD") from exc
    settled_by = raw.get("settlement_source", SETTLED_BY_CLI)
    if settled_by not in (SETTLED_BY_CLI, SETTLED_BY_ACIS):
        raise ReplayDataError(f"{where} settlement_source must be {SETTLED_BY_CLI!r} or {SETTLED_BY_ACIS!r}")
    cli_product = _require_str(raw, "cli_product", where) if settled_by == SETTLED_BY_CLI \
        else _optional_str(raw, "cli_product", where)
    lock_deadline = _optional_time(raw, "lock_deadline", where)
    models = _parse_models(raw, where, lock_deadline)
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
        cli_product=cli_product,
        sources=_parse_sources(raw.get("sources"), where, settled_by),
        badge=badge,
        anchor_name=_optional_str(raw, "anchor_name", where) or "NBM",
        tz=_optional_str(raw, "tz", where) or DEFAULT_TZ,
        raw_sims=_parse_raw_sims(raw, where),
        models=models,
        lock_deadline=lock_deadline,
        settlement_source=settled_by,
    )


def _parse_sources(raw: Any, where: str, settled_by: str) -> ReplaySources:
    where = f"{where} sources"
    if not isinstance(raw, dict):
        raise ReplayDataError(f"{where} must be an object")
    known = {name: _optional_str(raw, name, where)
             for name in ("nbm_mos", "cli_json", "cli_text", "nbm", "ensemble", "acis")}
    if not (known["nbm_mos"] or known["nbm"]):
        raise ReplayDataError(f"{where} need the forecast source ('nbm_mos' or 'nbm')")
    needed = ("cli_json", "cli_text") if settled_by == SETTLED_BY_CLI else ("acis",)
    for name in needed:
        if not known[name]:
            raise ReplayDataError(f"{where} need a non-empty string {name!r}")
    return ReplaySources(**known)


def _parse_raw_sims(raw: dict[str, Any], where: str) -> ReplayRawSims | None:
    value = raw.get("raw_sims")
    if value is None:
        return None
    where = f"{where} raw_sims"
    if not isinstance(value, dict):
        raise ReplayDataError(f"{where} must be an object or null")
    k, m = _require_int(value, "k", where), _require_int(value, "m", where)
    if m <= 0 or not 0 <= k <= m:
        raise ReplayDataError(f"{where} needs 0 ≤ k ≤ M and M > 0")
    p = _require_probability(value, "p", where)
    if abs(p - k / m) > _POINT_IN_TIME_SLACK:
        raise ReplayDataError(f"{where} p must equal k / M")
    families = _require_str(value, "families", where)
    if families not in ("ECMWF+GEFS", "ECMWF", "GEFS"):
        raise ReplayDataError(f"{where} families must be ECMWF+GEFS, ECMWF or GEFS")
    return ReplayRawSims(k=k, m=m, p=p, families=families)


def _parse_models(raw: dict[str, Any], where: str, lock_deadline: datetime | None) -> tuple[ReplayModelPick, ...] | None:
    value = raw.get("models")
    if value is None:
        return None
    if not isinstance(value, list):
        raise ReplayDataError(f"{where} models must be a list or null")
    if lock_deadline is None:
        raise ReplayDataError(f"{where} model picks need the question's lock_deadline")
    picks = []
    for number, entry in enumerate(value):
        here = f"{where} model {number}"
        if not isinstance(entry, dict):
            raise ReplayDataError(f"{here} must be an object")
        p = entry.get("p")
        p = None if p is None else _require_probability(entry, "p", here)
        model_ts = _optional_time(entry, "model_ts", here)
        if p is not None and model_ts is None:
            raise ReplayDataError(f"{here} needs model_ts for its pick")
        if model_ts is not None and model_ts > lock_deadline:
            raise ReplayDataError(f"{here} was made after the lock (point in time)")
        picks.append(ReplayModelPick(model_id=_require_str(entry, "model_id", here),
                                     name=_require_str(entry, "name", here), p=p, model_ts=model_ts))
    if len({pick.model_id for pick in picks}) != len(picks):
        raise ReplayDataError(f"{where} lists a model twice")
    return tuple(picks)


def _optional_str(raw: dict[str, Any], key: str, where: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ReplayDataError(f"{where} {key!r} must be a non-empty string or absent")
    return value


def _optional_time(raw: dict[str, Any], key: str, where: str) -> datetime | None:
    value = _optional_str(raw, key, where)
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReplayDataError(f"{where} {key!r} must be an ISO time") from exc
    if moment.tzinfo is None:
        raise ReplayDataError(f"{where} {key!r} needs a UTC offset")
    return moment


def _require_probability(raw: dict[str, Any], key: str, where: str) -> float:
    value = _require_number(raw, key, where)
    if not 0.0 <= value <= 1.0:
        raise ReplayDataError(f"{where} {key} must be in [0, 1]")
    return value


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
    return ReplayPrompt(**visible, number=index + 1, total=len(deck.items), badge=item.badge or deck.badge,
                        anchor_name=item.anchor_name)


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
    """Score one answer against the item's stored baseline and official outcome (SPEC §5.8: edge = BS_ref − BS).

    A live-round item (v2) also gets the raw-sims line and each model's pick with their Brier scores; a model
    without a pick shows "no forecast" and no score.
    """
    p = percent / 100
    score = score_forecast(p, item.outcome, item.p_ref)
    models = None if item.models is None else tuple(
        ReplayModelLine(name=m.name, p=m.p, model_ts=m.model_ts,
                        brier=brier_score(m.p, item.outcome) if m.p is not None else None)
        for m in item.models)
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
        badge=item.badge,
        anchor_name=item.anchor_name,
        tz=item.tz,
        raw_sims=item.raw_sims,
        brier_raw=brier_score(item.raw_sims.p, item.outcome) if item.raw_sims is not None else None,
        models=models,
        settlement_source=item.settlement_source,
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

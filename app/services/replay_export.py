"""Blind Replay v2 export (SPEC §5.10 v3, T19): frozen, settled live rounds → the static replay document.

`export_replay(session, day, models, now)` turns the D1/D2 live questions of one target date into the document
`scripts/build_replay_v2.py` writes to `data/replay/blind_replay_v2.json` (also served read-only by
`GET /admin/export/replay?date=YYYY-MM-DD`). Each item carries what was hidden on the day, as issued:

- the snapshot a player locking at the deadline was bound to (the latest with `created_at ≤ lock_deadline`): NBM
  value and run, the NBM-centered baseline `p_ref`, the raw sims `k of M` with their family label;
- each Nebius model's pick: its last model snapshot with `model_ts ≤ lock_deadline`, with that time (`p = null` →
  "no forecast"; every configured model is listed, picked or not);
- the official reading it settled on (CLI product id, or the ACIS fallback) and the public source URLs.

Those numbers come from `play.visible_numbers(session, question, None, models)`, the single blind gate: it opens only
for a settled question, so an export can never carry a number that is still hidden for anyone (I1), and it aligns
the snapshot and model picks to the lock deadline exactly like the leaderboard's non-human rows (I6, SPEC §5.8).
No player data at all: no forecasts, no crowd, no player ids. Questions that can't be exported (not settled yet,
void, no snapshot before the lock, a reading that isn't a whole °F) are listed under `skipped` with the reason.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.channels.formatting import nbm_run_label
from app.data import acis, iem
from app.data.openmeteo import ENSEMBLE_URL, FORECAST_URL
from app.models import ForecastSnapshot, Question, RawPayload, Settlement
from app.services import play, slate
from app.services.replay import PROMPT_ITEM_FIELDS, SETTLED_BY_ACIS, SETTLED_BY_CLI
from app.stations import get_station
from app.timeutil import iso_utc

VERSION = "v2"
EXPORT_CODES = ("D1", "D2")  # the daily live questions (H1 asks about an hour, not the official high)
ITEM_PREFIX = "v2-"  # opaque ids: the page carries them before the answer, so they never name the date
BADGE = "Settled live rounds, numbers frozen at lock"  # NFR-3 / I13: 5–8 words, and no date before the answer
PUBLIC_SOURCE_HOSTS = {
    "nbm": ("api.open-meteo.com",),
    "ensemble": ("ensemble-api.open-meteo.com",),
}
METHOD = {
    "selection": "every settled D1/D2 live question of the target date (shadow questions never), D1 before D2; "
                 "outcomes are never used to choose",
    "snapshot": "the latest forecast snapshot with created_at ≤ lock_deadline (what a player locking at the deadline "
                "was scored against; SPEC §5.6, §5.8)",
    "baseline": "p_ref of that snapshot: 82 (or 51/31) ensemble members, demeaned per model, recentered on the NBM "
                "and floored at σ_floor (SPEC §5.3), continuity 0.5",
    "raw_sims": "k of M untouched members ≥ T − 0.5 in that snapshot (SPEC §5.3 step 5), with the family label",
    "models": "each Nebius model's last snapshot with model_ts ≤ lock_deadline (SPEC §5.6); p = null is shown as "
              "\"no forecast\"",
    "settlement": "the stored settlement: IEM CLI daily high from the final bulletin (or the labeled ACIS fallback)",
}


@dataclass(frozen=True)
class Skipped:
    """A live question of the export date that didn't make it into the document, and why."""

    question_id: int
    code: str
    station: str
    status: str
    reason: str


def export_replay(session: Session, day: date, models: Sequence[tuple[str, str]], now: datetime) -> dict[str, Any]:
    """The v2 replay document for the D1/D2 live questions targeting `day` (see the module docstring).

    `models` = configured (id, display name) pairs (`Settings.nebius_model_list`). `items` may be empty (nothing
    settled yet): callers then keep the v1 replay. Validate with `replay.parse_deck` before writing.
    """
    query = (select(Question)
             .where(Question.target_date == day, Question.code.in_(EXPORT_CODES), Question.is_shadow.is_(False),
                    Question.kind == slate.KIND_DAILY)
             .order_by(Question.code, Question.id))
    items: list[dict[str, Any]] = []
    skipped: list[Skipped] = []
    for question in session.scalars(query):
        item, reason = _item_for(session, question, models, f"{ITEM_PREFIX}{len(items) + 1}")
        if item is None:
            skipped.append(Skipped(question.id, question.code, question.station, question.status, reason))
        else:
            items.append(item)
    return {
        "version": VERSION,
        "badge": BADGE,
        "about": ("Settled live rounds, frozen as issued: the morning NBM forecast and the question first; the date, "
                  "the baseline, the raw sims, each open-weight AI model's pick and the official high stay hidden "
                  "until you answer."),
        "method": METHOD,
        "source_date": day.isoformat(),
        "exported_at": iso_utc(now),
        "visible_before_answer": list(PROMPT_ITEM_FIELDS),
        "items": items,
        "skipped": [asdict(s) for s in skipped],
    }


def _item_for(session: Session, question: Question, models: Sequence[tuple[str, str]],
              item_id: str) -> tuple[dict[str, Any] | None, str]:
    settlement = session.scalars(select(Settlement).where(Settlement.question_id == question.id)).first()
    if question.status == slate.STATUS_VOID:
        return None, f"void: {settlement.void_reason if settlement is not None and settlement.void_reason else '?'}"
    if question.status != slate.STATUS_SETTLED:
        return None, f"not settled yet (status {question.status})"
    if settlement is None or settlement.outcome is None or settlement.observed_f is None:
        return None, "settled without an official outcome"
    if settlement.source not in (SETTLED_BY_CLI, SETTLED_BY_ACIS):
        return None, f"settled from {settlement.source!r}, not a daily climate source"
    observed = float(settlement.observed_f)
    if not math.isfinite(observed) or observed != int(observed):
        return None, "the official high isn't a whole °F"
    hidden = play.visible_numbers(session, question, None, models)  # the blind gate: settled questions only
    if hidden is None:
        return None, "no forecast snapshot before the lock"
    snapshot = session.get(ForecastSnapshot, hidden.snapshot_id)
    if snapshot is None:  # visible_numbers just read it
        return None, "no forecast snapshot before the lock"
    station = get_station(question.station)
    raw_ids = dict(snapshot.raw_payload_ids or {})
    raw = None if hidden.raw is None else {"k": hidden.raw.k, "m": hidden.raw.m, "p": hidden.raw.p,
                                           "families": hidden.raw.families}
    item: dict[str, Any] = {
        "id": item_id,
        "question_id": question.id,
        "code": question.code,
        "station": station.station_id,
        "city": station.city,
        "station_name": station.label or station.name,
        "tz": station.tz,
        "anchor_name": play.anchor_name(snapshot.nbm_model),
        "nbm_f": snapshot.nbm_value_f,
        "nbm_run_label": nbm_run_label(snapshot.nbm_run_utc, snapshot.nbm_fetched_at),
        "threshold_f": question.threshold_f,
        "p_ref": hidden.p_ref,
        "sigma_floor": snapshot.sigma_floor,
        "continuity": question.continuity,
        "band": question.band,
        "raw_sims": raw,
        "models": [{"model_id": m.model_id, "name": m.name, "p": m.p,
                    "model_ts": iso_utc(m.model_ts) if m.model_ts is not None else None} for m in hidden.models],
        "lock_deadline": iso_utc(question.lock_deadline),
        "snapshot": _snapshot_json(snapshot),
        "observed_high_f": int(observed),
        "outcome": int(settlement.outcome),
        "date": question.target_date.isoformat(),
        "settlement_source": settlement.source,
        "cli_product": settlement.product_id,
        "settlement_product_utc": iso_utc(settlement.product_ts_utc) if settlement.product_ts_utc else None,
        "raw_payload_ids": {**raw_ids, "settlement": settlement.raw_payload_id},
        "sources": _sources(session, question, settlement, raw_ids),
    }
    return item, ""


def _snapshot_json(snapshot: ForecastSnapshot) -> dict[str, Any]:
    def when(value: datetime | None) -> str | None:
        return iso_utc(value) if value is not None else None

    return {
        "id": snapshot.id, "version": snapshot.version, "created_at": when(snapshot.created_at),
        "nbm_model": snapshot.nbm_model, "nbm_run_utc": when(snapshot.nbm_run_utc),
        "nbm_fetched_at": when(snapshot.nbm_fetched_at), "ens_families": snapshot.ens_families,
        "ens_cycles": snapshot.ens_cycles, "ens_fetched_at": when(snapshot.ens_fetched_at),
        "members_used": snapshot.members_used, "method": snapshot.method, "p_raw": snapshot.p_raw,
        "sigma_a": snapshot.sigma_a, "inter_model_gap_f": snapshot.inter_model_gap_f,
        "input_hash": snapshot.input_hash,
    }


def _sources(session: Session, question: Question, settlement: Settlement, raw_ids: dict[str, Any]) -> dict[str, str]:
    """Public URLs: the stored Open-Meteo requests behind the snapshot (only from the known public hosts, else the
    API endpoint), then the official reading (IEM CLI JSON + bulletin text, or the ACIS endpoint)."""
    family_ids = [raw_ids[key] for key in sorted(raw_ids) if str(key).startswith("ens_")]
    sources = {
        "nbm": _public_url(session, raw_ids.get("nbm"), "nbm") or FORECAST_URL,
        "ensemble": _public_url(session, family_ids[0] if family_ids else None, "ensemble") or ENSEMBLE_URL,
    }
    if settlement.source == SETTLED_BY_CLI:
        sources["cli_json"] = iem.CLI_JSON_URL.format(station=question.station, year=question.target_date.year)
        if settlement.product_id:
            sources["cli_text"] = iem.nwstext_url(settlement.product_id)
    else:
        sources["acis"] = acis.ACIS_URL
    return sources


def _public_url(session: Session, payload_id: Any, kind: str) -> str | None:
    if not isinstance(payload_id, int):
        return None
    row = session.get(RawPayload, payload_id)
    if row is None or not row.url:
        return None
    parts = urlsplit(row.url)
    if parts.scheme != "https" or parts.hostname not in PUBLIC_SOURCE_HOSTS[kind] or parts.username or parts.password:
        return None
    return row.url


def is_export_ready(document: dict[str, Any]) -> bool:
    """True when the document has at least one item (otherwise the replay keeps its v1 items)."""
    return bool(document.get("items"))

#!/usr/bin/env python3
"""Rebuild every score from stored data and compare it with what the app wrote (NFR-7, T22). Read-only.

    python scripts/replay_all.py                          # DATABASE_URL from env / .env (local SQLite by default)
    python scripts/replay_all.py --database-url <url>     # e.g. a Postgres copy; only SELECTs are run
    python scripts/replay_all.py --json                   # machine-readable summary

For every settled question it re-derives, from the database alone:

1. the official reading from its stored raw payload (IEM CLI: the final report's high and product time; ACIS: the
   `maxt`; METAR: the closest routine T-group report), with the same parsers settlement uses (§5.7);
2. the outcome from that reading and the threshold;
3. for each locked forecast: the snapshot bound at `lock_ts` (latest `created_at ≤ lock_ts`) and each model's
   latest snapshot with `model_ts ≤ lock_ts` (§5.6, I6); then BS, BS_ref, BS_raw, each model's BS and the edge
   (§5.8), compared with the stored `scores` row to 1e-12.

A void question must have no scores; a score must belong to a settled question. Prints one line per problem
(question/forecast/settlement ids only, never player data) and a summary. Exit 0 = every score rebuilt exactly,
1 = a problem was found, 2 = the database couldn't be read. No LLM, no network, nothing written.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.scoring import score_forecast  # noqa: E402
from app.data import acis, awc, iem, nws  # noqa: E402
from app.data.raw_store import payload_json  # noqa: E402
from app.db import make_engine, make_session_factory  # noqa: E402
from app.models import Forecast, ForecastSnapshot, Question, RawPayload, Score, Settlement  # noqa: E402
from app.services import play, slate  # noqa: E402
from app.services import settlement as settle  # noqa: E402
from app.timeutil import as_utc  # noqa: E402

TOLERANCE = 1e-12
ORIGIN_PLAYER = "player"


@dataclass
class Summary:
    """What the replay checked and what didn't match."""

    settled: int = 0
    void: int = 0
    readings_rebuilt: int = 0
    readings_untraced: int = 0
    forecasts: int = 0
    scores_rebuilt: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "settled_questions": self.settled, "void_questions": self.void,
                "readings_rebuilt_from_raw": self.readings_rebuilt, "readings_without_raw": self.readings_untraced,
                "forecasts": self.forecasts, "scores_rebuilt": self.scores_rebuilt, "problems": self.problems}


def _close(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return math.isfinite(a) and math.isfinite(b) and abs(a - b) <= TOLERANCE


def rebuild_reading(session: Session, question: Question, row: Settlement) -> tuple[settle.Reading | None, str]:
    """The official reading re-derived from the settlement's stored raw payload, or `(None, why not)`."""
    if row.raw_payload_id is None:
        return None, "no raw payload id"
    raw = session.get(RawPayload, row.raw_payload_id)
    if raw is None:
        return None, f"raw payload {row.raw_payload_id} is missing"
    payload = payload_json(raw)
    if row.source == settle.SOURCE_IEM_CLI:
        return settle.cli_reading(iem.parse_cli_payload(payload), question.station, question.target_date, raw.id)
    if row.source == settle.SOURCE_ACIS:
        return settle.acis_reading(acis.parse_maxt(payload, question.station), question.target_date, raw.id)
    if row.source in (awc.RAW_SOURCE, nws.RAW_SOURCE) and question.target_time_utc is not None:
        reports = awc.parse_metars(payload) if row.source == awc.RAW_SOURCE else nws.parse_observations(payload)
        return settle.h1_reading(reports, question.station, question.target_time_utc, {row.source: raw.id})
    return None, f"no rebuild rule for source {row.source!r}"


def check_reading(session: Session, question: Question, row: Settlement, summary: Summary) -> None:
    """Stored reading == the one re-derived from raw; stored outcome == outcome(reading, T)."""
    where = f"question {question.id} ({question.code} {question.station} {question.target_date})"
    reading, why = rebuild_reading(session, question, row)
    if reading is None:
        summary.readings_untraced += 1
        summary.problems.append(f"{where}: reading not rebuilt from raw data ({why})")
    else:
        summary.readings_rebuilt += 1
        same = (_close(float(reading.observed_f), row.observed_f) and reading.source == row.source
                and reading.product_id == row.product_id
                and (reading.product_ts_utc is None) == (row.product_ts_utc is None)
                and (reading.product_ts_utc is None or as_utc(reading.product_ts_utc) == as_utc(row.product_ts_utc)))
        if not same:
            summary.problems.append(f"{where}: stored reading {row.observed_f} ({row.product_id}) differs from the "
                                    f"raw payload's {reading.observed_f} ({reading.product_id})")
    observed: float | int | None = row.observed_f
    if question.kind == slate.KIND_DAILY and observed is not None and float(observed).is_integer():
        observed = int(observed)  # the CLI high is whole °F; the column stores it as a float
    stored = settle.Reading(observed_f=observed, source=row.source or "", product_id=row.product_id,
                            product_ts_utc=row.product_ts_utc, raw_payload_id=row.raw_payload_id)
    try:
        expected = settle.reading_outcome(question, stored)
    except (TypeError, ValueError) as exc:
        summary.problems.append(f"{where}: outcome can't be recomputed ({exc})")
        return
    if expected != row.outcome:
        summary.problems.append(f"{where}: stored outcome {row.outcome}, rule gives {expected}")


def check_forecast(session: Session, question: Question, outcome: int, forecast: Forecast, summary: Summary) -> None:
    """Lock-time bindings (snapshot, model snapshots) and the stored score, rebuilt from stored rows."""
    summary.forecasts += 1
    where = f"forecast {forecast.id} on question {question.id}"
    if forecast.origin == ORIGIN_PLAYER:  # admin_shadow tester forecasts are attached after the lock by design
        bound = slate.latest_snapshot(session, question.id, at=forecast.locked_at)
        if bound is None or bound.id != forecast.snapshot_id:
            summary.problems.append(f"{where}: bound to snapshot {forecast.snapshot_id}, latest at lock_ts is "
                                    f"{bound.id if bound else None}")
        models = {m.id for m in play.latest_model_snapshots(session, question.id, forecast.locked_at)}
        if models != {int(i) for i in (forecast.model_snapshot_ids or [])}:
            summary.problems.append(f"{where}: model snapshots {sorted(forecast.model_snapshot_ids or [])} differ "
                                    f"from the latest at lock_ts {sorted(models)}")
    snapshot = session.get(ForecastSnapshot, forecast.snapshot_id)
    score = settle.score_for(session, forecast.id)
    if snapshot is None or score is None:
        summary.problems.append(f"{where}: {'snapshot' if snapshot is None else 'score row'} missing")
        return
    try:
        rebuilt = score_forecast(forecast.p, outcome, snapshot.p_ref, snapshot.p_raw,
                                 settle.model_ps_at_lock(session, forecast))
    except ValueError as exc:
        summary.problems.append(f"{where}: can't rescore ({exc})")
        return
    stored_models = {k: (None if v is None else float(v)) for k, v in (score.brier_models or {}).items()}
    same = (_close(rebuilt.brier, score.brier) and _close(rebuilt.brier_ref, score.brier_ref)
            and _close(rebuilt.brier_raw, score.brier_raw) and _close(rebuilt.edge, score.edge)
            and set(rebuilt.brier_models) == set(stored_models)
            and all(_close(v, stored_models[k]) for k, v in rebuilt.brier_models.items()))
    if same:
        summary.scores_rebuilt += 1
    else:
        summary.problems.append(f"{where}: stored score (BS {score.brier}, ref {score.brier_ref}, edge {score.edge}) "
                                f"differs from rebuilt (BS {rebuilt.brier}, ref {rebuilt.brier_ref}, edge {rebuilt.edge})")


def replay(session: Session) -> Summary:
    """Check every settlement, forecast and score in the database."""
    summary = Summary()
    settled_ids: set[int] = set()
    rows = session.execute(select(Settlement, Question).join(Question, Question.id == Settlement.question_id)
                           .order_by(Settlement.question_id)).all()
    for row, question in rows:
        forecasts = list(session.scalars(select(Forecast).where(Forecast.question_id == question.id)
                                         .order_by(Forecast.id)))
        if row.outcome is None:  # void
            summary.void += 1
            scored = [f.id for f in forecasts if settle.score_for(session, f.id) is not None]
            if scored:
                summary.problems.append(f"question {question.id}: void but forecasts {scored} have scores")
            continue
        summary.settled += 1
        settled_ids.add(question.id)
        check_reading(session, question, row, summary)
        for forecast in forecasts:
            check_forecast(session, question, int(row.outcome), forecast, summary)
    orphans = session.execute(select(Score.id, Forecast.question_id).join(Forecast, Forecast.id == Score.forecast_id)
                              ).all()
    for score_id, question_id in orphans:
        if question_id not in settled_ids and not any(r.question_id == question_id for r, _ in rows):
            summary.problems.append(f"score {score_id}: question {question_id} has no settlement")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rebuild every score from stored data (read-only, NFR-7).")
    parser.add_argument("--database-url", help="database to read (default: DATABASE_URL from env / .env)")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = parser.parse_args(argv)
    url = args.database_url
    if not url:
        from app.config import Settings

        url = Settings().database_url
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            try:
                summary = replay(session)
            finally:
                session.rollback()  # nothing is ever written
    except SQLAlchemyError as exc:
        print(f"replay_all: can't read the database ({type(exc).__name__})", file=sys.stderr)
        return 2
    finally:
        engine.dispose()
    if args.json:
        print(json.dumps(summary.as_dict(), indent=2))
    else:
        for problem in summary.problems:
            print(f"PROBLEM  {problem}")
        print(f"replay_all: {summary.settled} settled + {summary.void} void questions, {summary.readings_rebuilt} "
              f"readings rebuilt from raw payloads, {summary.scores_rebuilt}/{summary.forecasts} scores rebuilt "
              f"exactly, {len(summary.problems)} problem(s)")
    return 0 if summary.ok else 1


if __name__ == "__main__":
    sys.exit(main())

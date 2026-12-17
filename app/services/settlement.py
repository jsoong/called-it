"""Settlement (SPEC §5.7; CORE-6, DATA-3, DATA-6, I7) and per-forecast scoring (SPEC §5.8; SCORE-1) of daily highs.

Daily highs (D1, D2 and the S0 shadow) settle only from official readings, never from forecasts:
- **IEM CLI JSON** (the whole year per station, cached ~15 min): the row whose `valid` date is the target date, and
  only when its `product` was issued at/after the local midnight that ends that day — the final CLI, never the
  afternoon preliminary. Value = the integer `high` (°F); missing → keep waiting. Outcome `y = 1[high ≥ T]`.
- Polling (`settle_daily`, every 15 min) starts at 01:00 local the day after the target. If no final value has
  arrived 6 h after the expected time (01:15 local), NOAA ACIS `StnData` `maxt` is tried as a labeled fallback
  (`source="acis"`), and the run reports the episode so the job fails and OPS-3 alerts fire (D-024).

After settling: one `settlements` row (unique per question), a `scores` row for every locked forecast — against the
snapshot bound at its `lock_ts` (`forecast.snapshot_id`) and the model snapshots bound at lock — the question marked
`settled`, and settlement texts queued for SMS players (`services/notify.py`, held in quiet hours). Everything is
idempotent: a second run, or a second process, can't settle or score twice (unique keys + savepoints).

No LLM anywhere here (I3; `scripts/check_invariants.py` checks the imports).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.quiet_hours import QuietHours
from app.core.scoring import daily_high_outcome, score_forecast
from app.data import acis, iem
from app.data.http import Clock, FetchError, Sleep
from app.db import utcnow
from app.models import Forecast, ForecastSnapshot, ModelSnapshot, Question, Score, Settlement
from app.services import notify, slate
from app.services.play import valid_probability
from app.stations import get_station
from app.timeutil import as_utc

log = logging.getLogger(__name__)

SOURCE_IEM_CLI = "iem_cli"
SOURCE_ACIS = "acis"
POLL_START_LOCAL = time(1, 0)  # DATA-6: poll from 01:00 local the day after the target
FALLBACK_AFTER = timedelta(hours=6)  # SPEC §5.7: ACIS after 6 h past the expected time (~01:15 local)
FALLBACK_ALERT_WINDOW = timedelta(hours=1)  # the job reports an ACIS settlement this long, so OPS-3 sees 2+ failures
# The job polls every 15 min; reading the CLI cache with a 14-min age makes each run fetch once per station instead
# of hitting a 15-min-old copy at the boundary (which would halve the polling rate). Politeness is unchanged.
CLI_MAX_AGE = timedelta(minutes=14)
SETTLEABLE_STATUSES = (slate.STATUS_OPEN, slate.STATUS_CLOSED)


# ================================================================================================== time rules
def poll_start_utc(question: Question) -> datetime:
    """01:00 local on the day after a daily question's target date (DATA-6), in UTC."""
    tz = get_station(question.station).tz
    return datetime.combine(question.target_date + timedelta(days=1), POLL_START_LOCAL,
                            tzinfo=ZoneInfo(tz)).astimezone(UTC)


def fallback_after_utc(question: Question) -> datetime:
    """When the ACIS fallback may be tried: 6 h after the expected settlement time (01:15 local + 6 h)."""
    return slate.expected_settlement_utc(question) + FALLBACK_AFTER


def due_daily_questions(session: Session, now: datetime) -> list[Question]:
    """Daily-high questions (live and shadow) that are unsettled, not void, and past their poll start at `now`."""
    now = as_utc(now)
    query = (select(Question)
             .where(Question.kind == slate.KIND_DAILY, Question.status.in_(SETTLEABLE_STATUSES))
             .order_by(Question.target_date, Question.id))
    settled = set(session.scalars(select(Settlement.question_id)))
    return [q for q in session.scalars(query) if q.id not in settled and poll_start_utc(q) <= now]


# ===================================================================================================== readings
@dataclass(frozen=True)
class Reading:
    """An official daily high ready to settle with, and where it came from (NFR-7: traceable to a raw payload)."""

    observed_f: int
    source: str  # iem_cli | acis
    product_id: str | None
    product_ts_utc: datetime | None
    raw_payload_id: int | None


def cli_reading(rows: Iterable[iem.CliRow], station: str, target_date: date,
                raw_payload_id: int | None) -> tuple[Reading | None, str]:
    """The final CLI high for `station` on climate day `target_date`, or `(None, why we wait)`.

    Waits when the day's row is missing, when its product is the afternoon preliminary (issued before the local
    midnight ending the day), or when `high` is missing (`"M"`).
    """
    tz = get_station(station).tz
    row = iem.find_cli_row(rows, station, target_date)
    if row is None:
        return None, f"no CLI row for {target_date} yet"
    if not row.is_final_for(target_date, tz):
        return None, f"only a preliminary CLI so far ({row.product_id})"
    if row.high is None:
        return None, f"final CLI {row.product_id} has no high yet"
    return Reading(observed_f=row.high, source=SOURCE_IEM_CLI, product_id=row.product_id,
                   product_ts_utc=row.product_ts_utc, raw_payload_id=raw_payload_id), "final CLI"


def acis_reading(maxt: acis.AcisMaxt, target_date: date, raw_payload_id: int | None) -> tuple[Reading | None, str]:
    """The ACIS `maxt` for `target_date` (labeled fallback; no product id or issue time), or `(None, why)`."""
    value = maxt.maxt(target_date)
    if value is None:
        return None, f"ACIS has no maxt for {target_date} yet"
    return Reading(observed_f=value, source=SOURCE_ACIS, product_id=None, product_ts_utc=None,
                   raw_payload_id=raw_payload_id), "ACIS fallback"


# ====================================================================================================== scoring
def model_ps_at_lock(session: Session, forecast: Forecast) -> dict[str, float | None]:
    """Each model's probability from the snapshots bound at the forecast's lock (`None` = "no forecast")."""
    ids = [int(i) for i in (forecast.model_snapshot_ids or [])]
    if not ids:
        return {}
    rows = session.scalars(select(ModelSnapshot).where(ModelSnapshot.id.in_(ids)).order_by(ModelSnapshot.model_id))
    return {row.model_id: valid_probability(row.p) for row in rows}


def score_for(session: Session, forecast_id: int) -> Score | None:
    """The stored score of a forecast, if any."""
    return session.scalars(select(Score).where(Score.forecast_id == forecast_id).limit(1)).first()


def score_forecast_row(session: Session, forecast: Forecast, outcome: int, now: datetime) -> Score | None:
    """Write (or return the existing) `scores` row of one forecast for a settled outcome (SPEC §5.8).

    `BS` from the forecast's `p`; `BS_ref`/`BS_raw` from the snapshot bound at its `lock_ts`; one `BS_model` per
    model snapshot bound at lock (`None` = "no forecast"); `edge = BS_ref − BS`. Fails closed (logged, `None`) when
    the snapshot is missing or a stored number isn't a probability.
    """
    existing = score_for(session, forecast.id)
    if existing is not None:
        return existing
    snapshot = session.get(ForecastSnapshot, forecast.snapshot_id)
    if snapshot is None:
        log.error("forecast %s: snapshot %s is missing; not scored", forecast.id, forecast.snapshot_id)
        return None
    try:
        result = score_forecast(forecast.p, outcome, snapshot.p_ref, snapshot.p_raw, model_ps_at_lock(session, forecast))
    except ValueError as exc:
        log.error("forecast %s: not scored (%s)", forecast.id, exc)
        return None
    score = Score(created_at=as_utc(now), forecast_id=forecast.id, brier=result.brier, brier_ref=result.brier_ref,
                  brier_raw=result.brier_raw, edge=result.edge, brier_models=dict(result.brier_models))
    try:
        with session.begin_nested():  # another process scored it first → keep theirs
            session.add(score)
            session.flush()
    except IntegrityError:
        return score_for(session, forecast.id)
    return score


def score_question(session: Session, question: Question, outcome: int, now: datetime) -> list[Score]:
    """Score every locked forecast on a settled question (players and, on shadow questions, testers)."""
    forecasts = session.scalars(select(Forecast).where(Forecast.question_id == question.id).order_by(Forecast.id))
    scores = [score_forecast_row(session, forecast, outcome, now) for forecast in forecasts]
    return [s for s in scores if s is not None]


def settlement_for(session: Session, question_id: int) -> Settlement | None:
    """The question's settlement row, if any (unique per question)."""
    return session.scalars(select(Settlement).where(Settlement.question_id == question_id).limit(1)).first()


@dataclass(frozen=True)
class SettleResult:
    """What settling one question did."""

    question_id: int
    settlement_id: int
    created: bool  # False: it was already settled (nothing changed)
    outcome: int | None
    source: str | None
    scores: int = 0
    queued_messages: int = 0


def settle_question(session: Session, question: Question, reading: Reading, now: datetime,
                    quiet: QuietHours | None = None) -> SettleResult:
    """Settle `question` from an official `reading` at `now`: settlement row, scores, status `settled`, and the
    settlement texts queued for SMS players (held in quiet hours). Idempotent: an existing settlement wins."""
    now = as_utc(now)
    existing = settlement_for(session, question.id)
    if existing is not None:
        return SettleResult(question.id, existing.id, False, existing.outcome, existing.source)
    if question.kind != slate.KIND_DAILY:
        raise ValueError(f"question {question.id} is {question.kind}; only daily highs settle here")
    outcome = daily_high_outcome(reading.observed_f, question.threshold_f)
    settlement = Settlement(created_at=now, question_id=question.id, observed_f=float(reading.observed_f),
                            outcome=outcome, source=reading.source, product_id=reading.product_id,
                            product_ts_utc=reading.product_ts_utc, raw_payload_id=reading.raw_payload_id,
                            settled_at=now, void_reason=None)
    try:
        with session.begin_nested():
            session.add(settlement)
            session.flush()
    except IntegrityError:
        winner = settlement_for(session, question.id)
        if winner is None:
            raise
        return SettleResult(question.id, winner.id, False, winner.outcome, winner.source)
    question.status = slate.STATUS_SETTLED
    scores = score_question(session, question, outcome, now)
    queued = notify.queue_settlement(session, question, now, quiet)
    session.flush()
    log.info("settled %s %s %s: high %s°F vs T=%s → %s (%s %s), %d scores, %d texts queued", question.code,
             question.station, question.target_date, reading.observed_f, question.threshold_f,
             "YES" if outcome else "NO", reading.source, reading.product_id or "", len(scores), queued.created)
    return SettleResult(question.id, settlement.id, True, outcome, reading.source, len(scores), queued.created)


# ========================================================================================================= job
@dataclass(frozen=True)
class DueQuestion:
    """A due question, detached from its session (the job fetches between transactions)."""

    id: int
    code: str
    station: str
    target_date: date
    fallback_after: datetime

    @property
    def label(self) -> str:
        """`D1 KNYC 2026-12-18` for logs and job errors."""
        return f"{self.code} {self.station} {self.target_date}"


@dataclass
class SettleReport:
    """What one `settle_daily` pass did and what needs a human (`needs_attention` → the job fails → OPS-3)."""

    at: datetime
    due: list[str] = field(default_factory=list)
    settled: list[str] = field(default_factory=list)  # "D1 KNYC 2026-12-18: 44°F ≥ 43 → YES (iem_cli)"
    waiting: dict[str, str] = field(default_factory=dict)  # label → why
    late: dict[str, str] = field(default_factory=dict)  # past expected + 6 h and still unsettled
    recent_fallbacks: list[str] = field(default_factory=list)  # settled from ACIS within the alert window
    errors: list[str] = field(default_factory=list)

    @property
    def needs_attention(self) -> bool:
        """True when a source failed, a question is late, or the ACIS fallback settled something recently."""
        return bool(self.errors or self.late or self.recent_fallbacks)

    def attention_text(self) -> str:
        """One line for the job error (alerts quote it)."""
        parts = []
        if self.errors:
            parts.append("source errors: " + "; ".join(self.errors))
        if self.late:
            parts.append("late (no official high 6 h after expected): "
                         + "; ".join(f"{k} ({v})" for k, v in self.late.items()))
        if self.recent_fallbacks:
            parts.append("settled from the ACIS fallback: " + "; ".join(self.recent_fallbacks))
        return " | ".join(parts)

    def summary(self) -> str:
        """One log line."""
        text = f"due {len(self.due)}, settled {self.settled or 'none'}"
        if self.waiting:
            text += ", waiting: " + "; ".join(f"{k} ({v})" for k, v in self.waiting.items())
        return text + (f" | {self.attention_text()}" if self.needs_attention else "")


def _due(factory: sessionmaker[Session], now: datetime) -> list[DueQuestion]:
    with slate.slate_transaction(factory) as session:
        return [DueQuestion(q.id, q.code, q.station, q.target_date, fallback_after_utc(q))
                for q in due_daily_questions(session, now)]


def _settle_one(factory: sessionmaker[Session], question_id: int, reading: Reading, now: datetime,
                quiet: QuietHours | None) -> SettleResult | None:
    with slate.slate_transaction(factory) as session:
        question = session.get(Question, question_id)
        if question is None or question.status not in SETTLEABLE_STATUSES:
            return None
        return settle_question(session, question, reading, now, quiet)


def recent_fallback_labels(session: Session, now: datetime, window: timedelta = FALLBACK_ALERT_WINDOW) -> list[str]:
    """Questions settled from ACIS within `window` before `now` (the job keeps failing for them so OPS-3 alerts)."""
    query = (select(Settlement, Question).join(Question, Question.id == Settlement.question_id)
             .where(Settlement.source == SOURCE_ACIS, Settlement.settled_at >= as_utc(now) - window,
                    Settlement.settled_at <= as_utc(now))
             .order_by(Settlement.id))
    return [f"{q.code} {q.station} {q.target_date}" for _, q in session.execute(query)]


def _recent_fallbacks(factory: sessionmaker[Session], now: datetime) -> list[str]:
    with slate.slate_transaction(factory) as session:
        return recent_fallback_labels(session, now)


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


async def settle_daily(client: httpx.AsyncClient, factory: sessionmaker[Session], now: datetime, *,
                       quiet: QuietHours | None = None, clock: Clock = utcnow,
                       sleep: Sleep = asyncio.sleep) -> SettleReport:
    """One `settle_daily` pass (SPEC §5.7, §8.1): for each due daily question read the final IEM CLI high (one fetch
    per station and year, 14-min cache), settle what is final, and try ACIS for questions 6 h past their expected
    time. Never raises for one source or question; the report says what needs attention."""
    now = as_utc(now)
    report = SettleReport(at=now)
    due = await asyncio.to_thread(_due, factory, now)
    report.due = [d.label for d in due]
    fetched: dict[tuple[str, int], iem.CliFetch] = {}
    for station, year in sorted({(d.station, d.target_date.year) for d in due}):
        try:
            fetched[(station, year)] = await iem.fetch_cli_rows(client, factory, station, year, clock=clock,
                                                               sleep=sleep, max_age=CLI_MAX_AGE)
        except (FetchError, ValueError, KeyError, TypeError) as exc:
            report.errors.append(f"IEM CLI {station} {year}: {_error_text(exc)}")
    for item in due:
        cli = fetched.get((item.station, item.target_date.year))
        reading, why = (None, "IEM CLI unavailable") if cli is None else cli_reading(
            cli.rows, item.station, item.target_date, cli.raw_payload_id)
        if reading is None and now >= item.fallback_after:
            try:
                got = await acis.fetch_maxt(client, factory, item.station, item.target_date, item.target_date,
                                            clock=clock, sleep=sleep)
                reading, acis_why = acis_reading(got.maxt, item.target_date, got.raw_payload_id)
                why = f"{why}; {acis_why}" if reading is None else why
            except (FetchError, ValueError, KeyError, TypeError) as exc:
                report.errors.append(f"ACIS {item.station} {item.target_date}: {_error_text(exc)}")
                why = f"{why}; ACIS failed"
        if reading is None:
            report.waiting[item.label] = why
            if now >= item.fallback_after:
                report.late[item.label] = why
            continue
        try:
            result = await asyncio.to_thread(_settle_one, factory, item.id, reading, now, quiet)
        except Exception as exc:  # one broken question must not stop the others
            log.exception("settling %s failed", item.label)
            report.errors.append(f"settle {item.label}: {_error_text(exc)}")
            continue
        if result is not None and result.created:
            report.settled.append(f"{item.label}: {reading.observed_f}°F → {'YES' if result.outcome else 'NO'} "
                                  f"({reading.source})")
    report.recent_fallbacks = await asyncio.to_thread(_recent_fallbacks, factory, now)
    return report


def describe_settlement(settlement: Settlement | None) -> Mapping[str, object] | None:
    """Admin JSON for a settlement row (no secrets, no player data)."""
    if settlement is None:
        return None
    return {"id": settlement.id, "observed_f": settlement.observed_f, "outcome": settlement.outcome,
            "source": settlement.source, "product_id": settlement.product_id,
            "product_ts_utc": as_utc(settlement.product_ts_utc).isoformat() if settlement.product_ts_utc else None,
            "raw_payload_id": settlement.raw_payload_id,
            "settled_at": as_utc(settlement.settled_at).isoformat(), "void_reason": settlement.void_reason}

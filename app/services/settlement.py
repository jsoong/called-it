"""Settlement (SPEC §5.7; CORE-6, DATA-3, DATA-6, I7) and per-forecast scoring (SPEC §5.8; SCORE-1) of daily highs
and of the H1 fixed-hour question.

Daily highs (D1, D2 and the S0 shadow) settle only from official readings, never from forecasts:
- **IEM CLI JSON** (the whole year per station, cached ~15 min): the row whose `valid` date is the target date, and
  only when its `product` was issued at/after the local midnight that ends that day — the final CLI, never the
  afternoon preliminary. Value = the integer `high` (°F); missing → keep waiting. Outcome `y = 1[high ≥ T]`.
- Polling (`settle_daily`, every 15 min) starts at 01:00 local the day after the target. If no final value has
  arrived 6 h after the expected time (01:15 local), NOAA ACIS `StnData` `maxt` is tried as a labeled fallback
  (`source="acis"`), and the run reports the episode so the job fails and OPS-3 alerts fire (D-024).

H1 (T15, D-014, D-034) settles only from a **routine** METAR (not a SPECI) with a T-group, read from AWC and NWS
together (AWC text wins, NWS fills gaps): the report closest to the target hour in `[target − 30 min, target + 5 min]`
(ties → the earlier one), temperature in decimal °F from the T-group, outcome `y = 1[temp_f ≥ T]` (no continuity
correction). `settle_h1` (every 5 min) starts once the window has closed plus a 5-min arrival grace (target + 10 min).
With no valid report it keeps waiting while `now < target + 90 min` (never void early on feed lag); at/after
`target + 90 min` it voids the question for everyone (settlement row with `outcome = NULL`, status `void`, no
scores) — but only when a feed answered: if both feeds are down it keeps waiting and the job fails (OPS-3).

After settling: one `settlements` row (unique per question), a `scores` row for every locked forecast — against the
snapshot bound at its `lock_ts` (`forecast.snapshot_id`) and the model snapshots bound at lock — the question marked
`settled`, and settlement texts queued for SMS players (`services/notify.py`, held in quiet hours). Everything is
idempotent: a second run, or a second process, can't settle or score twice (unique keys + savepoints).

No LLM anywhere here (I3; `scripts/check_invariants.py` checks the imports).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.quiet_hours import QuietHours
from app.core.scoring import daily_high_outcome, hourly_temp_outcome, score_forecast
from app.data import acis, iem, observations
from app.data.http import Clock, FetchError, Sleep
from app.data.metar import SETTLE_AFTER, SETTLE_BEFORE, Metar, closest_routine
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
H1_ARRIVAL_GRACE = timedelta(minutes=5)  # AWC receives a report ~3 min after it is observed (docs/api-notes/awc.md)
H1_SETTLE_FROM = SETTLE_AFTER + H1_ARRIVAL_GRACE  # target + 10 min: the window is closed and its reports are in
H1_VOID_AFTER = timedelta(minutes=90)  # SPEC §5.7: void only once now ≥ target + 90 min with no valid report
H1_VOID_ALERT_WINDOW = timedelta(minutes=15)  # settle_h1 fails this long after a void, so OPS-3 alerts once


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


def h1_settle_from_utc(question: Question) -> datetime:
    """When H1 may settle: its report window has closed and the reports in it have had time to arrive."""
    return _target_utc(question) + H1_SETTLE_FROM


def h1_void_at_utc(question: Question) -> datetime:
    """The H1 void deadline: target + 90 min (SPEC §5.7). Never void before it."""
    return _target_utc(question) + H1_VOID_AFTER


def _target_utc(question: Question) -> datetime:
    if question.kind != slate.KIND_HOURLY or question.target_time_utc is None:
        raise ValueError(f"question {question.id} is not an H1 question with a target time")
    return as_utc(question.target_time_utc)


def due_h1_questions(session: Session, now: datetime) -> list[Question]:
    """H1 questions that are unsettled, not void and at/after their settle time (target + 10 min) at `now`."""
    now = as_utc(now)
    query = (select(Question)
             .where(Question.kind == slate.KIND_HOURLY, Question.status.in_(SETTLEABLE_STATUSES),
                    Question.target_time_utc.is_not(None))
             .order_by(Question.target_time_utc, Question.id))
    settled = set(session.scalars(select(Settlement.question_id)))
    return [q for q in session.scalars(query) if q.id not in settled and h1_settle_from_utc(q) <= now]


# ===================================================================================================== readings
@dataclass(frozen=True)
class Reading:
    """An official reading ready to settle with, and where it came from (NFR-7: traceable to a raw payload). A daily
    high is a whole °F; an H1 reading is the METAR T-group in decimal °F."""

    observed_f: float
    source: str  # iem_cli | acis | awc_metar | nws_metar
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


def metar_product_id(report: Metar) -> str:
    """A short id for the report that settled an H1 question: `METAR KNYC 171351Z` (+ ` COR` for a correction). The
    full text stays in its raw payload."""
    cor = " COR" if " COR " in f" {report.raw} " else ""
    return f"{report.kind or 'METAR'} {report.station} {report.obs_time_utc:%d%H%M}Z{cor}"


def h1_reading(reports: Iterable[Metar], station: str, target_utc: datetime,
               raw_payload_ids: dict[str, int]) -> tuple[Reading | None, str]:
    """The routine METAR closest to `target_utc` within `[target − 30 min, target + 5 min]` (routine reports with a
    T-group only; ties → the earlier one), or `(None, why we wait)`."""
    report = closest_routine(reports, station, target_utc)
    if report is None:
        start, end = as_utc(target_utc) - SETTLE_BEFORE, as_utc(target_utc) + SETTLE_AFTER
        return None, f"no routine METAR with a temperature group between {start:%H:%M}Z and {end:%H:%M}Z yet"
    if report.temp_f is None:  # `closest_routine` only returns usable reports; kept for the type checker
        return None, "report without a temperature group"
    return Reading(observed_f=report.temp_f, source=report.source, product_id=metar_product_id(report),
                   product_ts_utc=report.obs_time_utc, raw_payload_id=raw_payload_ids.get(report.source)), \
        "routine METAR"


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


def reading_outcome(question: Question, reading: Reading) -> int:
    """`y` for a question from its official reading: `1[high ≥ T]` (whole °F) for a daily high, `1[temp_f ≥ T]`
    (decimal °F, no continuity correction) for H1. Unknown kinds raise `ValueError` (fail closed)."""
    if question.kind == slate.KIND_DAILY:
        return daily_high_outcome(reading.observed_f, question.threshold_f)  # type: ignore[arg-type]
    if question.kind == slate.KIND_HOURLY:
        return hourly_temp_outcome(reading.observed_f, question.threshold_f)
    raise ValueError(f"question {question.id}: no settlement rule for kind {question.kind!r}")


def _when(question: Question) -> str:
    if question.kind == slate.KIND_HOURLY and question.target_time_utc is not None:
        return f"{as_utc(question.target_time_utc):%Y-%m-%d %H:%MZ}"
    return str(question.target_date)


def void_question(session: Session, question: Question, now: datetime, reason: str) -> SettleResult:
    """Void `question` for everyone (SPEC §5.7 H1): a settlement row with no reading and `outcome = NULL`, status
    `void`, no scores and no texts. Idempotent: an existing settlement (or void) wins."""
    now = as_utc(now)
    existing = settlement_for(session, question.id)
    if existing is not None:
        return SettleResult(question.id, existing.id, False, existing.outcome, existing.source)
    row = Settlement(created_at=now, question_id=question.id, observed_f=None, outcome=None, source=None,
                     product_id=None, product_ts_utc=None, raw_payload_id=None, settled_at=now, void_reason=reason)
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        winner = settlement_for(session, question.id)
        if winner is None:
            raise
        return SettleResult(question.id, winner.id, False, winner.outcome, winner.source)
    question.status = slate.STATUS_VOID
    session.flush()
    log.warning("voided %s %s %s: %s", question.code, question.station, _when(question), reason)
    return SettleResult(question.id, row.id, True, None, None)


def settle_question(session: Session, question: Question, reading: Reading, now: datetime,
                    quiet: QuietHours | None = None) -> SettleResult:
    """Settle `question` from an official `reading` at `now`: settlement row, scores, status `settled`, and the
    settlement texts queued for SMS players (held in quiet hours). Idempotent: an existing settlement wins."""
    now = as_utc(now)
    existing = settlement_for(session, question.id)
    if existing is not None:
        return SettleResult(question.id, existing.id, False, existing.outcome, existing.source)
    outcome = reading_outcome(question, reading)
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
    log.info("settled %s %s %s: %s°F vs T=%s → %s (%s %s), %d scores, %d texts queued", question.code,
             question.station, _when(question), reading.observed_f, question.threshold_f,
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
    voided: list[str] = field(default_factory=list)  # H1 voided in this pass (no valid report by target + 90 min)
    recent_voids: list[str] = field(default_factory=list)  # H1 voided within the alert window
    warnings: list[str] = field(default_factory=list)  # degraded but working (one METAR feed down)

    @property
    def needs_attention(self) -> bool:
        """True when a source failed, a question is late, or the ACIS fallback settled (or an H1 was voided)
        recently."""
        return bool(self.errors or self.late or self.recent_fallbacks or self.recent_voids)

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
        if self.recent_voids:
            parts.append("voided (no routine METAR by target + 90 min): " + "; ".join(self.recent_voids))
        return " | ".join(parts)

    def summary(self) -> str:
        """One log line."""
        text = f"due {len(self.due)}, settled {self.settled or 'none'}"
        if self.waiting:
            text += ", waiting: " + "; ".join(f"{k} ({v})" for k, v in self.waiting.items())
        if self.voided:
            text += f", voided {self.voided}"
        if self.warnings:
            text += ", warnings: " + "; ".join(self.warnings)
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


# ===================================================================================================== H1 job
@dataclass(frozen=True)
class DueH1:
    """A due H1 question, detached from its session."""

    id: int
    station: str
    target_utc: datetime
    void_at: datetime

    @property
    def label(self) -> str:
        """`H1 KNYC 2026-12-17 20:00Z` for logs and job errors."""
        return f"H1 {self.station} {self.target_utc:%Y-%m-%d %H:%MZ}"


def _due_h1(factory: sessionmaker[Session], now: datetime) -> list[DueH1]:
    with slate.slate_transaction(factory) as session:
        return [DueH1(q.id, q.station, as_utc(q.target_time_utc), h1_void_at_utc(q))  # type: ignore[arg-type]
                for q in due_h1_questions(session, now)]


def _void_one(factory: sessionmaker[Session], question_id: int, now: datetime, reason: str) -> SettleResult | None:
    with slate.slate_transaction(factory) as session:
        question = session.get(Question, question_id)
        if question is None or question.status not in SETTLEABLE_STATUSES:
            return None
        return void_question(session, question, now, reason)


def recent_void_labels(session: Session, now: datetime, window: timedelta = H1_VOID_ALERT_WINDOW) -> list[str]:
    """H1 questions voided within `window` before `now` (settle_h1 keeps failing for them so OPS-3 alerts once)."""
    query = (select(Settlement, Question).join(Question, Question.id == Settlement.question_id)
             .where(Question.kind == slate.KIND_HOURLY, Settlement.outcome.is_(None),
                    Settlement.settled_at >= as_utc(now) - window, Settlement.settled_at <= as_utc(now))
             .order_by(Settlement.id))
    return [f"H1 {q.station} {_when(q)}" for _, q in session.execute(query)]


def _recent_voids(factory: sessionmaker[Session], now: datetime) -> list[str]:
    with slate.slate_transaction(factory) as session:
        return recent_void_labels(session, now)


async def settle_h1(client: httpx.AsyncClient, factory: sessionmaker[Session], now: datetime, *, user_agent: str,
                    quiet: QuietHours | None = None, clock: Clock = utcnow,
                    sleep: Sleep = asyncio.sleep) -> SettleReport:
    """One `settle_h1` pass (SPEC §5.7, §8.1): for each due H1 question read both METAR feeds over its window, settle
    from the closest routine T-group report, keep waiting before target + 90 min, and void at/after it when a feed
    answered without a valid report. Never raises for one feed or question; the report says what needs attention."""
    now = as_utc(now)
    report = SettleReport(at=now)
    due = await asyncio.to_thread(_due_h1, factory, now)
    report.due = [d.label for d in due]
    for station in sorted({d.station for d in due}):
        items = [d for d in due if d.station == station]
        start = min(d.target_utc for d in items) - SETTLE_BEFORE
        end = min(max(d.target_utc for d in items) + SETTLE_AFTER, now)
        fetched = await observations.fetch_reports(client, factory, station, start, end, user_agent=user_agent,
                                                   clock=clock, sleep=sleep)
        if not fetched.ok:
            report.errors.append(f"METAR feeds {station}: {fetched.failure_text()}")
        elif fetched.failures:
            report.warnings.append(f"METAR feed {station}: {fetched.failure_text()}")
        for item in items:
            await _settle_h1_item(factory, item, fetched, now, quiet, report)
    report.recent_voids = await asyncio.to_thread(_recent_voids, factory, now)
    return report


async def _settle_h1_item(factory: sessionmaker[Session], item: DueH1, fetched: observations.ReportsFetch,
                          now: datetime, quiet: QuietHours | None, report: SettleReport) -> None:
    if fetched.ok:
        reading, why = h1_reading(fetched.reports, item.station, item.target_utc, fetched.raw_payload_ids)
    else:
        reading, why = None, "no METAR feed answered"
    try:
        if reading is not None:
            result = await asyncio.to_thread(_settle_one, factory, item.id, reading, now, quiet)
            if result is not None and result.created:
                report.settled.append(f"{item.label}: {reading.observed_f:g}°F → "
                                      f"{'YES' if result.outcome else 'NO'} ({reading.source} {reading.product_id})")
            return
        if now >= item.void_at and fetched.ok:
            reason = (f"no routine METAR with a temperature group between {item.target_utc - SETTLE_BEFORE:%H:%M}Z "
                      f"and {item.target_utc + SETTLE_AFTER:%H:%M}Z by {item.void_at:%H:%M}Z")
            result = await asyncio.to_thread(_void_one, factory, item.id, now, reason)
            if result is not None and result.created:
                report.voided.append(item.label)
            return
    except Exception as exc:  # one broken question must not stop the others
        log.exception("settling %s failed", item.label)
        report.errors.append(f"settle {item.label}: {_error_text(exc)}")
        return
    report.waiting[item.label] = why
    if now >= item.void_at:  # past the void time but no feed answered: wait, and say so (the job fails)
        report.late[item.label] = why

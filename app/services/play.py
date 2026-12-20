"""Lock and reveal (SPEC §5.6; CORE-4, CORE-5, SCORE-1, I1, I6, I15): one implementation for every channel.

Web and SMS call these functions and only render the dataclasses they return; they never compute game numbers.

- `open_round(session, player, now)`: the open questions the player hasn't locked, in round order (H1, D1, D2).
- `prompt(session, question, player, now)`: what a player sees *before* locking — city, station, target, `T`, the
  NBM value and its run (H1 adds the latest routine observation) — from the latest snapshot at `now`. `Prompt` has
  no field for any hidden number. For SMS players it records `active_question_id` and `prompt_snapshot_id`.
- `lock(...)`: the first valid answer per (player, question) wins (unique pair, no edits). `lock_ts` (when the answer
  reached the app) must be ≤ `lock_deadline`; a queued pre-deadline SMS is accepted even after `roll_slate` closed
  the question, unless it is settled or void. Binds `snapshot_id` to the latest snapshot with `created_at ≤ lock_ts`,
  the model snapshots with `model_ts ≤ lock_ts`, and the crowd at `lock_ts`.
- `visible_numbers(session, question, player)`: **the single blind gate**. Baseline, raw sims, model picks and the
  crowd come out of this function only, and only once the player locked the question or it settled.
- `reveal(session, forecast)`: You / Baseline / Raw sims / AI / Crowd / facts, all from storage at `lock_ts`, plus
  the prompt-time NBM value when the NBM moved ≥ 1 °F between prompt and lock.
- `next_step(session, player, now)`: the next question, or "round complete" with when results arrive (and which
  cities have no open question right now, so a player isn't told the round is done while Chicago waits for data), or
  paused.

No LLM anywhere on these paths (I3; `scripts/check_invariants.py` checks the imports).
"""

from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.reference import FAMILY_ECMWF, FAMILY_GEFS
from app.data.openmeteo import NBM_FALLBACK_MODEL
from app.models import Forecast, ForecastSnapshot, ModelSnapshot, Player, Question
from app.services import slate
from app.stations import get_station
from app.timeutil import as_utc

log = logging.getLogger(__name__)

ROUND_ORDER: tuple[str, ...] = ("H1", "D1", "D2")  # SPEC §5.1 "Round order shown to a player"
CROWD_MIN_N = 3  # crowd line only when n ≥ 3 (CORE-5)
CROWD_PROVISIONAL_BELOW = 10  # "prov." while n < 10
NBM_DRIFT_NOTE_F = 1.0  # note "(was X°F at prompt)" when the NBM moved this much between prompt and lock
_DRIFT_EPSILON = 1e-9  # 32.3 − 31.3 is 0.9999999999999964 in floats
ORIGIN_PLAYER = "player"

LOCKED, ALREADY_LOCKED, CLOSED, UNAVAILABLE = "locked", "already_locked", "closed", "unavailable"

ModelNames = Sequence[tuple[str, str]]  # (model id, display name), e.g. `Settings.nebius_model_list`


# ================================================================================================= dataclasses
@dataclass(frozen=True)
class Prompt:
    """Everything shown before a player locks (SPEC §5.6 Prompt). Deliberately has no hidden-number field."""

    question_id: int
    snapshot_id: int  # the prompt snapshot: web puts it in a hidden field, SMS stores it on the player
    code: str
    kind: str
    station: str
    city: str
    station_label: str
    tz: str
    target_date: date
    target_time_utc: datetime | None
    threshold_f: int
    anchor_name: str  # "NBM"; "GFS" when the gfs_seamless fallback gave the value (never call that NBM)
    nbm_value_f: float
    nbm_run_utc: datetime | None  # None → "latest (fetched HH:MMZ)" with nbm_fetched_at
    nbm_fetched_at: datetime
    lock_deadline: datetime
    obs_time_utc: datetime | None = None  # H1 (T15): latest routine observation, shown to humans and models alike
    obs_temp_f: float | None = None


@dataclass(frozen=True)
class RawSims:
    """"k of M sims (p)" from the untouched ensemble members (SPEC §5.3 step 5)."""

    k: int
    m: int
    p: float
    families: str  # ECMWF+GEFS | ECMWF | GEFS

    @property
    def family_note(self) -> str | None:
        """`"GEFS only"` / `"ECMWF only"` when one family carried the snapshot (SPEC §5.2), else `None`."""
        return f"{self.families} only" if self.families in (FAMILY_ECMWF, FAMILY_GEFS) else None


@dataclass(frozen=True)
class ModelPick:
    """One Nebius model's probability at `model_ts` (`p=None` → "no forecast"), with the response time of the call
    that produced it (`latency_ms`, shown beside the pick: Nebius brief, D-032)."""

    model_id: str
    name: str
    p: float | None
    model_ts: datetime | None
    snapshot_id: int | None
    latency_ms: int | None = None


@dataclass(frozen=True)
class CrowdLine:
    """Mean of locked non-tester forecasts, shown only when n ≥ 3 ("Crowd 61% (n=7)", "prov." while n < 10)."""

    p: float
    n: int

    @property
    def provisional(self) -> bool:
        """True while fewer than 10 forecasts make up the crowd."""
        return self.n < CROWD_PROVISIONAL_BELOW


@dataclass(frozen=True)
class HiddenNumbers:
    """The numbers that stay hidden until lock or settlement (SPEC §5.6 blind invariant), aligned to `as_of`."""

    question_id: int
    as_of: datetime  # the player's lock_ts, or the lock deadline for a settled question they didn't lock
    snapshot_id: int
    p_ref: float
    raw: RawSims | None
    models: tuple[ModelPick, ...]
    crowd: CrowdLine | None


@dataclass(frozen=True)
class Facts:
    """The facts line: "NBM 41°F, run 06Z · Central Park", with the prompt-time value when it moved ≥ 1 °F."""

    anchor_name: str
    nbm_value_f: float
    nbm_run_utc: datetime | None
    nbm_fetched_at: datetime
    station_label: str
    prompt_nbm_value_f: float | None = None  # set only when |lock-time NBM − prompt-time NBM| ≥ 1 °F


@dataclass(frozen=True)
class Reveal:
    """Everything shown right after a lock (SPEC §5.6 Reveal); no narrative text, ever."""

    forecast_id: int
    question_id: int
    code: str
    kind: str
    station: str
    city: str
    tz: str
    target_date: date
    target_time_utc: datetime | None
    threshold_f: int
    p: float  # You
    locked_at: datetime
    hidden: HiddenNumbers  # Baseline, Raw sims, AI, Crowd
    facts: Facts


@dataclass(frozen=True)
class LockResult:
    """Outcome of `lock`: `locked`, `already_locked` (first answer stands; `p` is the stored one), `closed` (after the
    deadline, or settled/void: show the friendly closed copy and the next question) or `unavailable`."""

    status: str
    question_id: int
    forecast_id: int | None = None
    p: float | None = None
    lock_deadline: datetime | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        """True only for a new lock."""
        return self.status == LOCKED


@dataclass(frozen=True)
class NextStep:
    """What comes after a reveal (or on arrival): the next question, round complete, or the paused notice."""

    prompt: Prompt | None
    paused: bool  # no live question is open at all (OPS-4 paused notice)
    results_eta_utc: datetime | None = None  # earliest expected result among the player's unsettled locks
    waiting_cities: tuple[str, ...] = ()  # round complete only: daily-slate cities with no open question right now

    @property
    def round_complete(self) -> bool:
        """True when questions are open but the player has locked all of them."""
        return self.prompt is None and not self.paused


# ======================================================================================================= helpers
def anchor_name(model: str | None) -> str:
    """How a snapshot's anchor is named in copy: "NBM", or "GFS" for the `gfs_seamless` fallback (D-019, D-021)."""
    if slate.anchor_is_nbm(model):
        return "NBM"
    if model == NBM_FALLBACK_MODEL:
        return "GFS"
    return "Fallback"


def round_key(question: Question) -> tuple[int, datetime, int]:
    """Sort key for a round: H1, D1, D2, then by deadline."""
    rank = ROUND_ORDER.index(question.code) if question.code in ROUND_ORDER else len(ROUND_ORDER)
    return rank, question.lock_deadline, question.id


def forecast_for(session: Session, player_id: int, question_id: int) -> Forecast | None:
    """The player's forecast on a question (at most one: unique pair)."""
    query = select(Forecast).where(Forecast.player_id == player_id, Forecast.question_id == question_id)
    return session.scalars(query.limit(1)).first()


def _locked_ids(session: Session, player_id: int, question_ids: Sequence[int]) -> set[int]:
    if not question_ids:
        return set()
    query = select(Forecast.question_id).where(Forecast.player_id == player_id,
                                               Forecast.question_id.in_(list(question_ids)))
    return set(session.scalars(query))


def valid_probability(value: float | None) -> float | None:
    """`value` as a float when it is a finite probability in [0, 1] (not a bool); otherwise `None`."""
    if value is None or not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    value = float(value)
    return value if math.isfinite(value) and 0.0 <= value <= 1.0 else None


def latest_model_snapshots(session: Session, question_id: int, at: datetime) -> list[ModelSnapshot]:
    """Each model's latest snapshot with `model_ts ≤ at` for a question (SPEC §5.6 AI line), by model id."""
    query = (select(ModelSnapshot)
             .where(ModelSnapshot.question_id == question_id, ModelSnapshot.model_ts <= as_utc(at))
             .order_by(ModelSnapshot.model_id, ModelSnapshot.model_ts.desc(), ModelSnapshot.id.desc()))
    latest: dict[str, ModelSnapshot] = {}
    for row in session.scalars(query):
        latest.setdefault(row.model_id, row)
    return list(latest.values())


def crowd_stats(session: Session, question: Question, as_of: datetime,
                exclude_player_id: int | None = None) -> tuple[float | None, int]:
    """`(mean p, n)` of locked non-tester player forecasts on `question` with `locked_at ≤ as_of` (optionally without
    one player). Shadow questions never have a crowd (I15)."""
    if question.is_shadow:
        return None, 0
    query = (select(Forecast.p).join(Player, Player.id == Forecast.player_id)
             .where(Forecast.question_id == question.id, Forecast.origin == ORIGIN_PLAYER,
                    Player.is_tester.is_(False), Forecast.locked_at <= as_utc(as_of)))
    if exclude_player_id is not None:
        query = query.where(Forecast.player_id != exclude_player_id)
    values = [float(p) for p in session.scalars(query)]
    return (statistics.fmean(values) if values else None), len(values)


def crowd_line(p: float | None, n: int | None) -> CrowdLine | None:
    """The crowd line, or `None` below n = 3 (CORE-5: omitted, not zero)."""
    if p is None or n is None or n < CROWD_MIN_N:
        return None
    return CrowdLine(p=p, n=n)


def _raw_sims(snapshot: ForecastSnapshot) -> RawSims | None:
    if snapshot.k_raw is None or snapshot.p_raw is None or not snapshot.m_raw:
        return None
    return RawSims(k=snapshot.k_raw, m=snapshot.m_raw, p=snapshot.p_raw, families=snapshot.ens_families)


def _model_picks(snapshots: Sequence[ModelSnapshot], models: ModelNames) -> tuple[ModelPick, ...]:
    """Configured models in order (a model without a snapshot shows "no forecast"), then any other stored pick."""
    by_id = {s.model_id: s for s in snapshots}
    picks = []
    for model_id, name in models:
        row = by_id.get(model_id)
        picks.append(ModelPick(model_id, name, valid_probability(row.p) if row else None,
                               row.model_ts if row else None, row.id if row else None,
                               row.latency_ms if row else None))
    configured = {model_id for model_id, _ in models}
    for row in sorted(snapshots, key=lambda s: s.model_id):
        if row.model_id not in configured:
            picks.append(ModelPick(row.model_id, row.model_id, valid_probability(row.p), row.model_ts, row.id,
                                   row.latency_ms))
    return tuple(picks)


def nbm_moved(prompt_value_f: float, lock_value_f: float) -> bool:
    """True when the NBM value moved ≥ 1 °F between prompt and lock (SPEC §5.6 drift disclosure)."""
    return abs(lock_value_f - prompt_value_f) >= NBM_DRIFT_NOTE_F - _DRIFT_EPSILON


# ========================================================================================================= round
def open_round(session: Session, player: Player | None, now: datetime) -> list[Question]:
    """The open questions `player` hasn't locked, in round order (H1, D1, D2). Shadow questions never appear."""
    questions = slate.open_questions(session, now)
    locked = _locked_ids(session, player.id, [q.id for q in questions]) if player is not None else set()
    return sorted((q for q in questions if q.id not in locked), key=round_key)


def prompt(session: Session, question: Question, player: Player | None, now: datetime) -> Prompt | None:
    """The pre-lock prompt for an open question from its latest snapshot at `now`, or `None` (closed, shadow, or no
    snapshot yet). For an SMS player it records `active_question_id` and `prompt_snapshot_id` (SPEC §5.6)."""
    now = as_utc(now)
    if question.is_shadow or question.status != slate.STATUS_OPEN or now >= question.lock_deadline:
        return None
    snapshot = slate.latest_snapshot(session, question.id, at=now)
    if snapshot is None:
        return None
    station = get_station(question.station)
    if player is not None and player.channel == "sms":
        player.active_question_id = question.id
        player.prompt_snapshot_id = snapshot.id
    return Prompt(
        question_id=question.id, snapshot_id=snapshot.id, code=question.code, kind=question.kind,
        station=station.station_id, city=station.city, station_label=station.label, tz=station.tz,
        target_date=question.target_date, target_time_utc=question.target_time_utc, threshold_f=question.threshold_f,
        anchor_name=anchor_name(snapshot.nbm_model), nbm_value_f=snapshot.nbm_value_f,
        nbm_run_utc=snapshot.nbm_run_utc, nbm_fetched_at=snapshot.nbm_fetched_at,
        lock_deadline=question.lock_deadline, obs_time_utc=snapshot.obs_time_utc, obs_temp_f=snapshot.obs_temp_f)


def _checked_prompt_snapshot(session: Session, question: Question, snapshot_id: int | None,
                             lock_ts: datetime) -> int | None:
    """The prompt snapshot id if it belongs to `question` and existed at `lock_ts`; else `None` (logged): a forged or
    stale hidden field can't attach another question's numbers to this forecast."""
    if snapshot_id is None:
        return None
    snapshot = session.get(ForecastSnapshot, snapshot_id)
    if snapshot is None or snapshot.question_id != question.id or snapshot.created_at > lock_ts:
        log.warning("question %s: ignoring prompt snapshot %s (not this question's, or newer than the lock)",
                    question.id, snapshot_id)
        return None
    return snapshot.id


def lock(session: Session, *, player: Player, question: Question, p: float, lock_ts: datetime,
         prompt_snapshot_id: int | None = None, channel: str | None = None) -> LockResult:
    """Lock `p` for (player, question) at `lock_ts` (SPEC §5.6). See the module docstring for the rules.

    `p` must be a probability in [0, 1] (channels parse first; `ValueError` otherwise). `lock_ts` is when the answer
    reached the app: `webhook_events.received_at` on SMS, request receipt time on web.
    """
    value = valid_probability(p)
    if value is None:
        raise ValueError(f"p must be a probability in [0, 1], got {p!r}")
    lock_ts = as_utc(lock_ts)
    existing = forecast_for(session, player.id, question.id)
    if existing is not None:
        return LockResult(ALREADY_LOCKED, question.id, existing.id, existing.p, question.lock_deadline,
                          "first answer stands")
    if question.is_shadow:
        return LockResult(UNAVAILABLE, question.id, reason="shadow questions take no player forecasts")
    if question.status in (slate.STATUS_SETTLED, slate.STATUS_VOID):
        return LockResult(CLOSED, question.id, lock_deadline=question.lock_deadline,
                          reason=f"question is {question.status}")
    if lock_ts > question.lock_deadline:
        return LockResult(CLOSED, question.id, lock_deadline=question.lock_deadline,
                          reason="answer arrived after the lock deadline")
    snapshot = slate.latest_snapshot(session, question.id, at=lock_ts)
    if snapshot is None:
        return LockResult(UNAVAILABLE, question.id, lock_deadline=question.lock_deadline,
                          reason="no forecast snapshot existed at lock time")
    crowd_p, crowd_n = crowd_stats(session, question, lock_ts, exclude_player_id=player.id)
    forecast = Forecast(
        player_id=player.id, question_id=question.id, p=value, locked_at=lock_ts, channel=channel or player.channel,
        origin=ORIGIN_PLAYER, prompt_snapshot_id=_checked_prompt_snapshot(session, question, prompt_snapshot_id,
                                                                          lock_ts),
        snapshot_id=snapshot.id, model_snapshot_ids=[s.id for s in latest_model_snapshots(session, question.id,
                                                                                          lock_ts)],
        crowd_p_at_lock=crowd_p, crowd_n_at_lock=crowd_n)
    try:
        with session.begin_nested():  # a concurrent first answer wins the unique pair; this one then reports it
            session.add(forecast)
            session.flush()
    except IntegrityError:
        winner = forecast_for(session, player.id, question.id)
        if winner is None:
            raise
        return LockResult(ALREADY_LOCKED, question.id, winner.id, winner.p, question.lock_deadline,
                          "first answer stands")
    return LockResult(LOCKED, question.id, forecast.id, forecast.p, question.lock_deadline, "locked")


# ================================================================================================== blind gate
def visible_numbers(session: Session, question: Question, player: Player | None,
                    models: ModelNames = ()) -> HiddenNumbers | None:
    """THE blind gate (SPEC §5.6, I1): the hidden numbers of `question` for `player`, or `None` while they're hidden.

    Visible only when (a) `player` has locked the question — then aligned to their `lock_ts` (the snapshot, model
    snapshots and crowd bound at lock) — or (b) the question is settled — then as of its lock deadline. Every page,
    API, SMS builder, leaderboard and feed must get baseline, raw sims, model picks and crowd numbers from here.
    Shadow questions are only ever visible to a player holding a forecast on them (testers, I15).
    """
    forecast = forecast_for(session, player.id, question.id) if player is not None and player.id else None
    if forecast is not None:
        return _numbers_at_lock(session, question, forecast, models)
    if question.status == slate.STATUS_SETTLED and not question.is_shadow:
        return _numbers_at_deadline(session, question, models)
    return None


def _numbers_at_lock(session: Session, question: Question, forecast: Forecast, models: ModelNames) -> HiddenNumbers:
    snapshot = session.get(ForecastSnapshot, forecast.snapshot_id)
    if snapshot is None:  # NOT NULL + FK: only a broken database gets here
        raise LookupError(f"forecast {forecast.id}: snapshot {forecast.snapshot_id} is missing")
    ids = [int(i) for i in (forecast.model_snapshot_ids or [])]
    rows = list(session.scalars(select(ModelSnapshot).where(ModelSnapshot.id.in_(ids)))) if ids else []
    return HiddenNumbers(question_id=question.id, as_of=forecast.locked_at, snapshot_id=snapshot.id,
                         p_ref=snapshot.p_ref, raw=_raw_sims(snapshot), models=_model_picks(rows, models),
                         crowd=crowd_line(forecast.crowd_p_at_lock, forecast.crowd_n_at_lock))


def _numbers_at_deadline(session: Session, question: Question, models: ModelNames) -> HiddenNumbers | None:
    at = question.lock_deadline
    snapshot = slate.latest_snapshot(session, question.id, at=at)
    if snapshot is None:
        return None
    crowd_p, crowd_n = crowd_stats(session, question, at)
    return HiddenNumbers(question_id=question.id, as_of=at, snapshot_id=snapshot.id, p_ref=snapshot.p_ref,
                         raw=_raw_sims(snapshot), models=_model_picks(latest_model_snapshots(session, question.id, at),
                                                                      models),
                         crowd=crowd_line(crowd_p, crowd_n))


# ======================================================================================================== reveal
def reveal(session: Session, forecast: Forecast, models: ModelNames = ()) -> Reveal:
    """The reveal for a locked forecast (SPEC §5.6), every number from storage aligned to its `lock_ts`.

    `models` = configured (id, display name) pairs (`Settings.nebius_model_list`); each shows its pick or "no
    forecast". The facts line carries the prompt-time NBM value only when it differs by ≥ 1 °F.
    """
    question = session.get(Question, forecast.question_id)
    player = session.get(Player, forecast.player_id)
    if question is None or player is None:
        raise LookupError(f"forecast {forecast.id}: question or player is missing")
    hidden = visible_numbers(session, question, player, models)
    if hidden is None:  # the player holds this forecast, so the gate must open
        raise LookupError(f"forecast {forecast.id}: hidden numbers unavailable")
    snapshot = session.get(ForecastSnapshot, hidden.snapshot_id)
    assert snapshot is not None
    prompt_snapshot = session.get(ForecastSnapshot, forecast.prompt_snapshot_id) \
        if forecast.prompt_snapshot_id is not None else None
    was = None
    if prompt_snapshot is not None and nbm_moved(prompt_snapshot.nbm_value_f, snapshot.nbm_value_f):
        was = prompt_snapshot.nbm_value_f
    station = get_station(question.station)
    facts = Facts(anchor_name=anchor_name(snapshot.nbm_model), nbm_value_f=snapshot.nbm_value_f,
                  nbm_run_utc=snapshot.nbm_run_utc, nbm_fetched_at=snapshot.nbm_fetched_at,
                  station_label=station.label, prompt_nbm_value_f=was)
    return Reveal(forecast_id=forecast.id, question_id=question.id, code=question.code, kind=question.kind,
                  station=station.station_id, city=station.city, tz=station.tz, target_date=question.target_date,
                  target_time_utc=question.target_time_utc, threshold_f=question.threshold_f, p=forecast.p,
                  locked_at=forecast.locked_at, hidden=hidden, facts=facts)


# ===================================================================================================== next step
def results_eta(session: Session, player: Player) -> datetime | None:
    """Earliest expected settlement among the player's locked, unsettled (non-void) questions."""
    query = (select(Question).join(Forecast, Forecast.question_id == Question.id)
             .where(Forecast.player_id == player.id, Question.is_shadow.is_(False),
                    Question.status.in_((slate.STATUS_OPEN, slate.STATUS_CLOSED))))
    etas = [slate.expected_settlement_utc(q) for q in session.scalars(query)]
    return min(etas) if etas else None


def next_step(session: Session, player: Player | None, now: datetime) -> NextStep:
    """The next question in the player's round (and its recorded prompt), or round complete with the results ETA,
    or paused when no live question is open at all (OPS-4)."""
    now = as_utc(now)
    for question in open_round(session, player, now):
        shown = prompt(session, question, player, now)
        if shown is not None:
            return NextStep(prompt=shown, paused=False)
    open_now = slate.open_questions(session, now)
    if not open_now:
        return NextStep(prompt=None, paused=True, results_eta_utc=results_eta(session, player) if player else None)
    return NextStep(prompt=None, paused=False, results_eta_utc=results_eta(session, player) if player else None,
                    waiting_cities=waiting_cities(open_now))


def waiting_cities(open_now: Sequence[Question]) -> tuple[str, ...]:
    """Cities of the daily slate (D1 New York, D2 Chicago) with no open question in `open_now`: paused while their
    forecast data is stale, or between a noon close and the next `roll_slate` pass. In slate order."""
    open_codes = {question.code for question in open_now}
    return tuple(get_station(station).city for code, station in slate.DAILY_SLATE if code not in open_codes)

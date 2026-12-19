"""Live slate (SPEC §5.1–§5.4; CORE-1, CORE-2, NFR-2, OPS-4): rolling D1/D2 daily-high questions, the H1 fixed-hour
question, their versioned forecast snapshots, and the S0 shadow question.

Rules (SPEC §5.1):
- Each game station has exactly one open daily question at any moment: D1 = KNYC (band slot 0), D2 = KMDW (slot 1).
- Target = local **today** when `now_local < 12:00` **and** the NBM hourly maximum for today is at or after 12:00
  local (cold-front guard); otherwise local **tomorrow**. `lock_deadline` = 12:00 local on the target date.
- When the deadline passes the question becomes `closed` and the next one opens. If the guard trips for an open
  "today" question (the freshest NBM — usable now, else the latest snapshot's — puts today's maximum before noon),
  it closes at once and its `lock_deadline` moves up to that moment, so nobody can lock it with the morning's
  observations in hand (D-021).
- Opening needs a verified station, usable inputs (a usable NBM anchor and at least one usable ensemble family,
  §5.2, decided by `app.data.inputs.usable_inputs`) and a valid threshold (§5.4). Otherwise nothing opens: the
  reasons are logged and reported (the `roll_slate` job fails so alerts fire) and the live round shows a paused
  notice (OPS-4). A question already open keeps its last snapshot while inputs are unusable.
- `T` is fixed when the question opens; each later snapshot recomputes `P_ref(T)` for that `T` (§5.4). A new snapshot
  version is written only when the inputs changed (`input_hash`), stamped `created_at = now` so locks can bind to the
  latest snapshot at their `lock_ts` (§5.6).

H1 (T15, SPEC §5.1–§5.3, D-034): KNYC temperature at 09:00, 15:00 and 21:00 America/New_York, locking 2 h before. The
open H1 is the next target whose deadline is still ahead (19:00 ET onwards that is tomorrow 09:00); it opens on the
roll that closes the previous one. Anchor = the NBM value at the target hour, members = each usable family's value at
that hour, `σ_floor` 1.5 °F, no continuity correction (`c = 0`). It also needs a usable routine observation
(`app.data.observations`): the snapshot carries it (`obs_time_utc`, `obs_temp_f`) and its input hash includes it, so
players and models see the same latest observation and a new one makes a new snapshot version.

Every function takes `now` (aware UTC) from the caller; nothing here reads the clock. Mutating calls should run inside
`slate_transaction(...)`, which serializes them in this process (the leader runs the jobs; admin calls share it).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.reference import (
    FAMILIES_NONE,
    METHOD_NORMAL,
    Reference,
    continuity_for,
    p_ref,
    p_ref_normal,
    sigma_floor_for,
)
from app.core.thresholds import band_for, pick_threshold, question_slot
from app.data.inputs import Target, UsableInputs, usable_inputs
from app.data.observations import ObservationRecord, usable_observation
from app.data.openmeteo import NBM_MODEL
from app.db import session_scope
from app.models import ForecastSnapshot, Question
from app.stations import get_station
from app.timeutil import as_utc

log = logging.getLogger(__name__)

STATUS_OPEN, STATUS_CLOSED, STATUS_SETTLED, STATUS_VOID = "open", "closed", "settled", "void"
KIND_DAILY = "daily_high"
KIND_HOURLY = "hourly_temp"

# Rolling daily questions: (code, station). The code's band slot comes from `core.thresholds.question_slot`.
DAILY_SLATE: tuple[tuple[str, str], ...] = (("D1", "KNYC"), ("D2", "KMDW"))
LOCK_TIME_LOCAL = time(12, 0)  # SPEC §5.1: lock at local noon on the target date
SETTLEMENT_ETA_LOCAL = time(1, 15)  # SPEC §5.7: the final CLI usually lands ~01:15 local the next day
HOURLY_SETTLEMENT_ETA = timedelta(minutes=15)  # H1 (T15): routine METAR + feed latency after the target hour

H1_CODE = "H1"
H1_STATION = "KNYC"
H1_TARGET_HOURS: tuple[int, ...] = (9, 15, 21)  # local hours (station zone); index 0/1/2 → band slot 2/3/4 (§5.4)
H1_LOCK_BEFORE = timedelta(hours=2)  # SPEC §5.1: lock_deadline = target − 2 h

SHADOW_CODE = "S0"
SHADOW_BAND = "shadow"  # S0 has no band (SPEC §5.1 picks its threshold from the NBM max)
SHADOW_DEFAULT_THRESHOLD_F = 40
ANCHOR_THRESHOLD = "threshold"  # `nbm_model` of an S0 fallback snapshot: no forecast data, anchored at T

_SLATE_LOCK = threading.RLock()


# ================================================================================================== time rules
def local_time(now: datetime, tz: str) -> datetime:
    """`now` in the station's zone."""
    return as_utc(now).astimezone(ZoneInfo(tz))


def lock_deadline_for(day: date, tz: str) -> datetime:
    """12:00 local on `day` (the daily lock, SPEC §5.1), as a UTC instant."""
    return datetime.combine(day, LOCK_TIME_LOCAL, tzinfo=ZoneInfo(tz)).astimezone(UTC)


def expected_settlement_utc(question: Question) -> datetime:
    """When results should arrive: ~01:15 local the day after a daily target (SPEC §5.7), shortly after an H1 hour."""
    if question.kind == KIND_HOURLY and question.target_time_utc is not None:
        return as_utc(question.target_time_utc) + HOURLY_SETTLEMENT_ETA
    tz = get_station(question.station).tz
    return datetime.combine(question.target_date + timedelta(days=1), SETTLEMENT_ETA_LOCAL,
                            tzinfo=ZoneInfo(tz)).astimezone(UTC)


def choose_daily_target(now: datetime, tz: str, today_argmax_utc: datetime | None) -> tuple[date | None, str]:
    """The target date for a new daily question at `now` (SPEC §5.1), with the reason.

    Before local noon the target is today, unless the NBM maximum for today falls before noon (cold-front guard: the
    morning observations would give the answer away) — then tomorrow. From noon on it is tomorrow. Before noon
    without an NBM maximum for today the guard can't be checked, so the result is `None` (no question).
    """
    local = local_time(now, tz)
    today = local.date()
    if local.time() >= LOCK_TIME_LOCAL:
        return today + timedelta(days=1), "after local noon"
    if today_argmax_utc is None:
        return None, "no usable NBM maximum for today (cold-front guard can't be checked)"
    argmax_local = local_time(today_argmax_utc, tz)
    if argmax_local.time() < LOCK_TIME_LOCAL:
        return today + timedelta(days=1), f"cold-front guard: today's NBM maximum is at {argmax_local:%H:%M} local"
    return today, "before local noon"


def question_target(question: Question) -> Target:
    """What `usable_inputs` needs: the local date of a daily question, the UTC hour of an H1 question."""
    if question.kind == KIND_HOURLY and question.target_time_utc is not None:
        return as_utc(question.target_time_utc)
    return question.target_date


def targets_local_today(question: Question, now: datetime) -> bool:
    """True for a daily question whose target date is the station's local today, before local noon."""
    if question.kind != KIND_DAILY:
        return False
    local = local_time(now, get_station(question.station).tz)
    return question.target_date == local.date() and local.time() < LOCK_TIME_LOCAL


def guard_trips(question: Question, argmax_utc: datetime | None, now: datetime) -> bool:
    """True when an open daily question targets local today (before noon) and the NBM maximum for today falls before
    12:00 local: the cold-front guard closes it (SPEC §5.1). No known maximum → no trip."""
    if argmax_utc is None or not targets_local_today(question, now):
        return False
    return local_time(argmax_utc, get_station(question.station).tz).time() < LOCK_TIME_LOCAL


@dataclass(frozen=True)
class H1Target:
    """One H1 target hour: the UTC instant, its lock deadline (target − 2 h), its local date and hour index."""

    target_utc: datetime
    lock_deadline: datetime
    local_date: date
    index: int  # 0 = 9 AM, 1 = 3 PM, 2 = 9 PM local

    @property
    def label(self) -> str:
        """`H1 2026-12-17 15:00 local (20:00Z)` for logs."""
        return f"H1 {self.local_date} {H1_TARGET_HOURS[self.index]:02d}:00 local ({self.target_utc:%H:%MZ})"


def h1_targets_on(day: date, tz: str) -> list[H1Target]:
    """The three H1 targets of local date `day` (09:00, 15:00, 21:00 in `tz`), earliest first."""
    out = []
    for index, hour in enumerate(H1_TARGET_HOURS):
        target = datetime.combine(day, time(hour, 0), tzinfo=ZoneInfo(tz)).astimezone(UTC)
        out.append(H1Target(target_utc=target, lock_deadline=target - H1_LOCK_BEFORE, local_date=day, index=index))
    return out


def next_h1_target(now: datetime, tz: str) -> H1Target:
    """The next H1 target whose lock deadline is still ahead of `now` (SPEC §5.1): today's 9 AM / 3 PM / 9 PM local,
    else tomorrow's 9 AM. A deadline equal to `now` has passed (questions close when `now ≥ lock_deadline`)."""
    now = as_utc(now)
    today = local_time(now, tz).date()
    for day in (today, today + timedelta(days=1)):
        for target in h1_targets_on(day, tz):
            if target.lock_deadline > now:
                return target
    raise AssertionError("an H1 target within two days always exists")  # pragma: no cover


def h1_index(question: Question) -> int:
    """0/1/2 for an H1 question's 9 AM / 3 PM / 9 PM target (from its local target hour)."""
    if question.target_time_utc is None:
        raise ValueError(f"question {question.id} has no target time")
    hour = local_time(question.target_time_utc, get_station(question.station).tz).hour
    return H1_TARGET_HOURS.index(hour)


# ==================================================================================================== snapshots
def latest_snapshot(session: Session, question_id: int, at: datetime | None = None) -> ForecastSnapshot | None:
    """The newest snapshot of a question, or the newest with `created_at ≤ at` (point in time, SPEC §5.6)."""
    query = select(ForecastSnapshot).where(ForecastSnapshot.question_id == question_id)
    if at is not None:
        query = query.where(ForecastSnapshot.created_at <= as_utc(at))
    query = query.order_by(ForecastSnapshot.created_at.desc(), ForecastSnapshot.version.desc())
    return session.scalars(query.limit(1)).first()


def _iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat() if value is not None else None


def snapshot_input_hash(question: Question, inputs: UsableInputs, obs: ObservationRecord | None = None) -> str:
    """sha256 of the canonical inputs behind a snapshot: question, threshold, NBM model/run/value/argmax, every usable
    family's cycle and member values and, for H1, the observation shown (time + T-group temperature). Unchanged
    inputs → same hash → no new snapshot version. Daily questions hash exactly as before (no `obs` key)."""
    nbm = inputs.nbm
    payload: dict[str, Any] = {
        "question_id": question.id,
        "threshold_f": question.threshold_f,
        "kind": question.kind,
        "station": question.station,
        "target": question_target(question).isoformat(),
        "nbm": None if nbm is None else {"model": nbm.model, "run_utc": _iso(nbm.run_utc),
                                         "value_f": round(nbm.value_f, 3), "argmax_utc": _iso(nbm.argmax_utc)},
        "families": {f.family: {"cycle_utc": _iso(f.cycle_utc), "values": [round(v, 2) for v in f.values_f]}
                     for f in inputs.usable_families},
    }
    if obs is not None:
        payload["obs"] = {"time_utc": _iso(obs.obs_time_utc), "temp_c_tenths": obs.temp_c_tenths}
    return _sha256(payload)


def _sha256(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def reference_for(question: Question, inputs: UsableInputs) -> Reference:
    """`P_ref(T)` and its audit fields for the question's fixed `T`, from the usable inputs (SPEC §5.3): members of
    every usable family (82, 51 or 31), or the Normal form when none is usable (S0 only; live questions need one)."""
    if inputs.nbm is None:
        raise ValueError("no usable NBM anchor")
    return p_ref(inputs.nbm.value_f, question.threshold_f,
                 sigma_floor_f=sigma_floor_for(question.station, question.kind),
                 continuity=question.continuity, members=inputs.ensemble_members())


def build_snapshot(question: Question, inputs: UsableInputs, now: datetime, version: int,
                   obs: ObservationRecord | None = None) -> ForecastSnapshot:
    """A `forecast_snapshots` row (not added to the session) for `question` from `inputs`, stamped `now`. An H1
    snapshot needs the routine observation shown with it (`ValueError` without one: fail closed, D-034)."""
    nbm = inputs.nbm
    if nbm is None:
        raise ValueError("no usable NBM anchor")
    if question.kind == KIND_HOURLY and obs is None:
        raise ValueError("an H1 snapshot needs a usable routine observation")
    ref = reference_for(question, inputs)
    raw_ids = dict(inputs.raw_payload_ids)
    if obs is not None:
        raw_ids["obs"] = obs.raw_payload_id
    return ForecastSnapshot(
        created_at=as_utc(now),
        question_id=question.id,
        version=version,
        nbm_run_utc=nbm.run_utc,
        nbm_fetched_at=nbm.fetched_at,
        nbm_value_f=nbm.value_f,
        nbm_model=nbm.model,
        nbm_argmax_utc=nbm.argmax_utc,
        ens_families=ref.ens_families,
        ens_cycles=inputs.ens_cycles or None,
        ens_fetched_at=inputs.ens_fetched_at,
        members_used=ref.members_used,
        method=ref.method,
        p_ref=ref.p_ref,
        p_raw=ref.p_raw,
        k_raw=ref.k_raw,
        m_raw=ref.m_raw,
        sigma_a=ref.sigma_a,
        sigma_floor=ref.sigma_floor_f,
        inter_model_gap_f=ref.inter_model_gap_f,
        obs_time_utc=obs.obs_time_utc if obs is not None else None,
        obs_temp_f=obs.temp_f if obs is not None else None,
        input_hash=snapshot_input_hash(question, inputs, obs),
        raw_payload_ids=raw_ids or None,
    )


def write_snapshot_if_changed(session: Session, question: Question, inputs: UsableInputs, now: datetime,
                              obs: ObservationRecord | None = None) -> ForecastSnapshot | None:
    """Add the next snapshot version when the inputs (and, for H1, the observation) differ from the latest
    snapshot's; `None` when unchanged."""
    latest = latest_snapshot(session, question.id)
    if latest is not None and latest.input_hash == snapshot_input_hash(question, inputs, obs):
        return None
    snapshot = build_snapshot(question, inputs, now, version=(latest.version + 1) if latest else 1, obs=obs)
    session.add(snapshot)
    session.flush()
    if snapshot.members_used > 0 and snapshot.method == METHOD_NORMAL:
        log.warning("question %s snapshot v%s: %s members with no spread (flat payload?), Normal form used",
                    question.id, snapshot.version, snapshot.members_used)
    return snapshot


# ==================================================================================================== questions
def open_questions(session: Session, now: datetime | None = None) -> list[Question]:
    """Player-facing open questions (status `open`, not shadow; with `now`, only those still before their lock)."""
    query = select(Question).where(Question.status == STATUS_OPEN, Question.is_shadow.is_(False))
    if now is not None:
        query = query.where(Question.lock_deadline > as_utc(now))
    return list(session.scalars(query.order_by(Question.lock_deadline, Question.id)))


def _open_for_code(session: Session, code: str) -> Question | None:
    query = select(Question).where(Question.code == code, Question.status == STATUS_OPEN,
                                   Question.is_shadow.is_(False))
    return session.scalars(query.order_by(Question.id)).first()


def find_question(session: Session, code: str, target_date: date) -> Question | None:
    """The (non-shadow) question for `code` on `target_date`, in any status: one question per code and day."""
    query = select(Question).where(Question.code == code, Question.target_date == target_date,
                                   Question.is_shadow.is_(False))
    return session.scalars(query.order_by(Question.id)).first()


def close_question(question: Question, now: datetime, reason: str, *, early: bool = False) -> None:
    """Mark `question` closed. `early` (cold-front guard) also moves `lock_deadline` up to `now`, because the lock
    rule is `lock_ts ≤ lock_deadline` whatever the status (SPEC §5.6, D-021)."""
    question.status = STATUS_CLOSED
    if early and as_utc(now) < question.lock_deadline:
        question.lock_deadline = as_utc(now)
    log.info("question %s (%s %s %s) closed: %s", question.id, question.code, question.station,
             question.target_date, reason)


def close_due(session: Session, now: datetime) -> list[tuple[int, str]]:
    """Close every open question whose lock deadline has come (`now ≥ lock_deadline`)."""
    query = select(Question).where(Question.status == STATUS_OPEN, Question.lock_deadline <= as_utc(now))
    closed = []
    for question in session.scalars(query.order_by(Question.id)):
        close_question(question, now, "lock deadline passed")
        closed.append((question.id, "lock deadline passed"))
    session.flush()
    return closed


def todays_nbm_argmax(session: Session, question: Question, now: datetime) -> datetime | None:
    """The freshest known NBM maximum time for a question's target day: the usable NBM now (the guard is NBM-only, so
    it also works while the ensembles are stale and no new snapshot can be written), else the latest snapshot's."""
    nbm = usable_inputs(session, question.station, question.target_date, now).nbm
    if nbm is not None:
        return nbm.argmax_utc
    snapshot = latest_snapshot(session, question.id, at=now)
    return snapshot.nbm_argmax_utc if snapshot is not None else None


def apply_cold_front_guard(session: Session, now: datetime) -> list[tuple[int, str]]:
    """Close open "today" daily questions whose NBM maximum for today is before local noon (SPEC §5.1)."""
    closed = []
    for question in open_questions(session, now):
        if not targets_local_today(question, now):
            continue
        if guard_trips(question, todays_nbm_argmax(session, question, now), now):
            reason = "cold-front guard: NBM maximum before local noon"
            close_question(question, now, reason, early=True)
            closed.append((question.id, reason))
    session.flush()
    return closed


def open_daily_question(session: Session, code: str, station_id: str,
                        now: datetime) -> tuple[Question | None, list[str]]:
    """Open the next daily question for `code` at `station_id` (SPEC §5.1, §5.4) with snapshot v1, or explain why not.

    Fails closed: unknown station, no usable NBM or ensemble family for the target, or no threshold with `P_ref` in
    [0.15, 0.85] → `(None, reasons)`. Never opens a second question for the same code and day.
    """
    now = as_utc(now)
    try:
        station = get_station(station_id)
        sigma = sigma_floor_for(station.station_id, KIND_DAILY)
    except KeyError:
        return None, [f"{station_id}: not a verified station"]
    sid = station.station_id
    today = local_time(now, station.tz).date()
    today_inputs = usable_inputs(session, sid, today, now)
    argmax = today_inputs.nbm.argmax_utc if today_inputs.nbm is not None else None
    target, why = choose_daily_target(now, station.tz, argmax)
    if target is None:
        return None, [why, *today_inputs.reasons]
    if find_question(session, code, target) is not None:
        if target != today:
            return None, [f"{code} for {target} already exists"]
        target, why = today + timedelta(days=1), f"{code} for {today} already ran"
        if find_question(session, code, target) is not None:
            return None, [f"{code} for {target} already exists"]
    inputs = today_inputs if target == today else usable_inputs(session, sid, target, now)
    if not inputs.usable or inputs.nbm is None:
        return None, [f"forecast inputs for {target} are not usable", *inputs.reasons]
    band = band_for(target, question_slot(code))
    continuity = continuity_for(KIND_DAILY)
    anchor, members = inputs.nbm.value_f, inputs.ensemble_members()

    def p_of(threshold: int) -> float:
        return p_ref(anchor, threshold, sigma_floor_f=sigma, continuity=continuity, members=members).p_ref

    pick = pick_threshold(anchor, band, p_of)
    if pick is None:
        return None, [f"no threshold with a baseline in [15%, 85%] around {anchor:g}°F for {target} ({band} band)"]
    question = Question(created_at=now, code=code, kind=KIND_DAILY, station=sid, target_date=target,
                        target_time_utc=None, threshold_f=pick.threshold_f, band=band, opens_at=now,
                        lock_deadline=lock_deadline_for(target, station.tz), status=STATUS_OPEN, is_shadow=False,
                        continuity=continuity)
    session.add(question)
    session.flush()
    session.add(build_snapshot(question, inputs, now, version=1))
    session.flush()
    log.info("opened %s %s for %s (%s): T=%s°F, %s band, %s (%s)", code, sid, target, why, pick.threshold_f, band,
             inputs.ens_families, "fallback anchor " + inputs.nbm.model if inputs.nbm.is_fallback else "NBM")
    return question, []


def find_h1_question(session: Session, target_utc: datetime) -> Question | None:
    """The (non-shadow) H1 question for one target hour, in any status: one question per target."""
    query = select(Question).where(Question.code == H1_CODE, Question.target_time_utc == as_utc(target_utc),
                                   Question.is_shadow.is_(False))
    return session.scalars(query.order_by(Question.id)).first()


def open_h1_question(session: Session, now: datetime) -> tuple[Question | None, list[str]]:
    """Open H1 for the next target hour (SPEC §5.1, §5.4) with snapshot v1, or explain why not.

    Fails closed: no usable NBM value for the hour or no usable ensemble family (members at the hour), no usable
    routine observation (D-034), or no threshold with `P_ref` in [0.15, 0.85] → `(None, reasons)`. Never opens a
    second question for the same target hour.
    """
    now = as_utc(now)
    try:
        station = get_station(H1_STATION)
        sigma = sigma_floor_for(station.station_id, KIND_HOURLY)
    except KeyError:
        return None, [f"{H1_STATION}: not a verified station"]
    sid = station.station_id
    target = next_h1_target(now, station.tz)
    existing = find_h1_question(session, target.target_utc)
    if existing is not None:
        return None, [f"{target.label} already exists ({existing.status})"]
    inputs = usable_inputs(session, sid, target.target_utc, now)
    obs, obs_reason = usable_observation(session, sid, now)
    reasons: list[str] = []
    if not inputs.usable or inputs.nbm is None:
        reasons += [f"forecast inputs for {target.label} are not usable", *inputs.reasons]
    if obs is None:
        reasons.append(f"observation: {obs_reason}")
    if reasons or inputs.nbm is None:
        return None, reasons
    band = band_for(target.local_date, question_slot(H1_CODE, target.index))
    continuity = continuity_for(KIND_HOURLY)
    anchor, members = inputs.nbm.value_f, inputs.ensemble_members()

    def p_of(threshold: int) -> float:
        return p_ref(anchor, threshold, sigma_floor_f=sigma, continuity=continuity, members=members).p_ref

    pick = pick_threshold(anchor, band, p_of)
    if pick is None:
        return None, [f"no threshold with a baseline in [15%, 85%] around {anchor:g}°F for {target.label} "
                      f"({band} band)"]
    question = Question(created_at=now, code=H1_CODE, kind=KIND_HOURLY, station=sid, target_date=target.local_date,
                        target_time_utc=target.target_utc, threshold_f=pick.threshold_f, band=band, opens_at=now,
                        lock_deadline=target.lock_deadline, status=STATUS_OPEN, is_shadow=False,
                        continuity=continuity)
    session.add(question)
    session.flush()
    session.add(build_snapshot(question, inputs, now, version=1, obs=obs))
    session.flush()
    log.info("opened %s: T=%s°F, %s band, %s, obs %s°F at %s", target.label, pick.threshold_f, band,
             inputs.ens_families, obs.temp_f, f"{obs.obs_time_utc:%H:%MZ}")
    return question, []


def refresh_open_snapshots(session: Session, now: datetime) -> tuple[list[int], dict[int, list[str]]]:
    """Write a new snapshot for every open question whose inputs changed. Returns the question ids that got one, and
    the ids kept on their last snapshot because inputs are unusable right now (with reasons; SPEC §5.2)."""
    written: list[int] = []
    kept: dict[int, list[str]] = {}
    for question in open_questions(session, now):
        inputs = usable_inputs(session, question.station, question_target(question), now)
        if not inputs.usable:
            kept[question.id] = inputs.reasons or ["forecast inputs are not usable"]
            continue
        obs: ObservationRecord | None = None
        if question.kind == KIND_HOURLY:
            obs, why = usable_observation(session, question.station, now)
            if obs is None:
                kept[question.id] = [f"observation: {why}"]
                continue
        if write_snapshot_if_changed(session, question, inputs, now, obs=obs) is not None:
            written.append(question.id)
    return written, kept


@dataclass
class SlateReport:
    """What one slate pass did. `paused` (code → reasons) is non-empty when a code has no open question."""

    at: datetime
    opened: list[int] = field(default_factory=list)
    closed: list[tuple[int, str]] = field(default_factory=list)
    new_snapshots: list[int] = field(default_factory=list)  # question ids, incl. v1 of questions just opened
    kept: dict[int, list[str]] = field(default_factory=dict)  # open questions kept on their last snapshot
    open_now: dict[str, int] = field(default_factory=dict)  # code → open question id
    paused: dict[str, list[str]] = field(default_factory=dict)  # code → why nothing is open

    def paused_text(self) -> str:
        """`D2: reason; reason | D1: …` for logs and job errors."""
        return " | ".join(f"{code}: {'; '.join(reasons)}" for code, reasons in self.paused.items())

    def summary(self) -> str:
        """One log line."""
        text = (f"open {self.open_now}, opened {self.opened}, closed {[qid for qid, _ in self.closed]}, "
                f"new snapshots {self.new_snapshots}")
        if self.kept:
            text += f", kept on last snapshot {sorted(self.kept)}"
        return text + (f", paused: {self.paused_text()}" if self.paused else "")


def roll(session: Session, now: datetime) -> SlateReport:
    """`roll_slate` (SPEC §8.1): close past-deadline and guard-tripped questions, then open what's missing."""
    now = as_utc(now)
    report = SlateReport(at=now)
    report.closed += close_due(session, now)
    report.closed += apply_cold_front_guard(session, now)
    for code, station in DAILY_SLATE:
        current = _open_for_code(session, code)
        if current is not None:
            report.open_now[code] = current.id
            continue
        question, reasons = open_daily_question(session, code, station, now)
        if question is None:
            report.paused[code] = reasons
            log.warning("%s (%s) not opened: %s", code, station, "; ".join(reasons))
            continue
        report.opened.append(question.id)
        report.new_snapshots.append(question.id)
        report.open_now[code] = question.id
    _roll_h1(session, now, report)
    return report


def _roll_h1(session: Session, now: datetime, report: SlateReport) -> None:
    """Keep exactly one H1 open: the next target hour, opened on the roll that closed the previous one."""
    current = _open_for_code(session, H1_CODE)
    if current is not None:
        report.open_now[H1_CODE] = current.id
        return
    question, reasons = open_h1_question(session, now)
    if question is None:
        report.paused[H1_CODE] = reasons
        log.warning("%s (%s) not opened: %s", H1_CODE, H1_STATION, "; ".join(reasons))
        return
    report.opened.append(question.id)
    report.new_snapshots.append(question.id)
    report.open_now[H1_CODE] = question.id


def refresh_slate(session: Session, now: datetime) -> SlateReport:
    """`refresh_forecasts`' DB half: new snapshots for open questions whose inputs changed, then a `roll` (so the
    guard sees the newest NBM maximum and a question opens as soon as usable inputs arrive)."""
    written, kept = refresh_open_snapshots(session, now)
    report = roll(session, now)
    report.new_snapshots = written + [qid for qid in report.new_snapshots if qid not in written]
    report.kept = kept
    return report


@contextmanager
def slate_transaction(factory: sessionmaker[Session]) -> Iterator[Session]:
    """One serialized slate transaction: the process-wide slate lock is held until the commit, so two passes (the
    5-min roll and the 20-min refresh, or an admin seed) can never open the same question twice."""
    with _SLATE_LOCK:
        with session_scope(factory) as session:
            yield session


# ============================================================================================ S0 shadow question
def round_half_up(value: float) -> int:
    """Nearest integer, halves up (`40.5` → 41), unlike Python's banker's `round`."""
    return math.floor(value + 0.5)


def find_shadow(session: Session, station_id: str, day: date) -> Question | None:
    """The S0 shadow question for (station, day), if seeded."""
    query = select(Question).where(Question.code == SHADOW_CODE, Question.is_shadow.is_(True),
                                   Question.station == station_id, Question.target_date == day)
    return session.scalars(query.order_by(Question.id)).first()


def _shadow_snapshot(question: Question, inputs: UsableInputs, now: datetime) -> ForecastSnapshot:
    """S0's snapshot: live NBM (+ any usable families) when available, else the Normal form anchored at `T` with
    `σ_floor`, `ens_families="NONE"`, `members_used=0` and `nbm_model="threshold"` (SPEC §5.1), so scoring never
    fails for lack of a snapshot."""
    if inputs.nbm is not None:
        return build_snapshot(question, inputs, now, version=1)
    sigma = sigma_floor_for(question.station, question.kind)
    anchor = float(question.threshold_f)
    return ForecastSnapshot(
        created_at=as_utc(now), question_id=question.id, version=1, nbm_run_utc=None, nbm_fetched_at=as_utc(now),
        nbm_value_f=anchor, nbm_model=ANCHOR_THRESHOLD, nbm_argmax_utc=None, ens_families=FAMILIES_NONE,
        ens_cycles=None, ens_fetched_at=None, members_used=0, method=METHOD_NORMAL,
        p_ref=p_ref_normal(anchor, question.threshold_f, sigma, question.continuity), p_raw=None, k_raw=None, m_raw=0,
        sigma_a=None, sigma_floor=sigma, inter_model_gap_f=None, obs_time_utc=None, obs_temp_f=None,
        input_hash=_sha256({"question_id": question.id, "threshold_f": question.threshold_f, "anchor": "threshold"}),
        raw_payload_ids=None)


def seed_shadow(session: Session, station_id: str, day: date, now: datetime) -> tuple[Question, bool]:
    """Seed S0 for (station, day) — idempotent (SPEC §5.1, §6.3). Returns `(question, created)`.

    A `daily_high`, `is_shadow=True`, status `closed` question; threshold = the NBM daily max for `day` rounded
    (halves up) when usable NBM data covers it, else 40 °F; always with a snapshot (fallback above). Raises `KeyError`
    for an unknown station. Shadow questions never reach players (I15).
    """
    now = as_utc(now)
    station = get_station(station_id)
    existing = find_shadow(session, station.station_id, day)
    if existing is not None:
        if latest_snapshot(session, existing.id) is None:  # repair a half-seeded row: S0 always has a snapshot
            session.add(_shadow_snapshot(existing, usable_inputs(session, station.station_id, day, now), now))
            session.flush()
        return existing, False
    inputs = usable_inputs(session, station.station_id, day, now)
    threshold = round_half_up(inputs.nbm.value_f) if inputs.nbm is not None else SHADOW_DEFAULT_THRESHOLD_F
    question = Question(created_at=now, code=SHADOW_CODE, kind=KIND_DAILY, station=station.station_id,
                        target_date=day, target_time_utc=None, threshold_f=threshold, band=SHADOW_BAND, opens_at=now,
                        lock_deadline=lock_deadline_for(day, station.tz), status=STATUS_CLOSED, is_shadow=True,
                        continuity=continuity_for(KIND_DAILY))
    session.add(question)
    session.flush()
    session.add(_shadow_snapshot(question, inputs, now))
    session.flush()
    log.info("seeded S0 %s %s: T=%s°F (%s)", station.station_id, day, threshold,
             "NBM" if inputs.nbm is not None else "no usable NBM: fallback anchored at T")
    return question, True


def anchor_is_nbm(model: str | None) -> bool:
    """True when a snapshot's anchor came from NBM (`NULL` = written before migration 2, always NBM)."""
    return model in (None, NBM_MODEL)

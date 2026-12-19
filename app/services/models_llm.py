"""Nebius model snapshots (SPEC §5.9; MOD-1…MOD-4): input-hash-gated background calls, one row per call.

`refresh_models` runs from the `refresh_models` job (every 20 min) and right after `refresh_forecasts`/`roll_slate`
write a new forecast snapshot (`jobs/tasks.trigger_refresh_models`). For every open question and configured model it
builds the facts players see from the question's latest snapshot, hashes them (`core.model_prompt.input_hash`) and
calls Nebius only when that (question, model) has no answer for this hash yet. Nothing here runs on a user request:
locks and reveals read the stored rows (`play.latest_model_snapshots`, `model_ts ≤ lock_ts`).

Every HTTP call writes one `model_snapshots` row (MOD-4): model id, input and prompt hashes, the exact request (no
key), the raw response, latency, tokens, a cost estimate and its UTC time (`model_ts` = when the answer arrived).
Outcomes:
- a valid `{"probability": x}` → `p = x`;
- a malformed answer → one retry, then `p = None` ("no forecast") with `error` starting `invalid answer` — final for
  these facts (never a filler value; the model is asked again only when the facts change);
- no usable HTTP answer (402 credits, 429, 5xx after retries, timeout) → `p = None` with the HTTP error; the next
  run asks again, because no answer exists for the hash yet.
The daily spend cap (`NEBIUS_DAILY_SPEND_LIMIT_USD`, UTC day, summed like `/status`) skips calls once reached.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import weakref
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.core import model_prompt as mp
from app.data import nebius
from app.db import session_scope, utcnow
from app.models import ForecastSnapshot, ModelSnapshot, Question
from app.services import play, slate
from app.stations import get_station
from app.timeutil import as_utc

log = logging.getLogger(__name__)

INVALID_PREFIX = "invalid answer"  # `error` of a "no forecast" because the model answered, but not validly
RETRY_SUFFIX = " (retrying)"  # ends the `error` of a malformed first answer that got a retry
MAX_ATTEMPTS = 2  # first ask + one retry on malformed output (MOD-3)
MAX_CONCURRENT_CALLS = 4
MAX_RAW_CHARS = 50_000

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]


# ================================================================================================= config
@dataclass(frozen=True)
class ConfiguredModel:
    """A model from `NEBIUS_MODELS` with its catalog card."""

    model_id: str
    name: str
    card: mp.ModelCard


def configured_models(settings: Settings) -> list[ConfiguredModel]:
    """The models to ask, in display order (`Settings.nebius_model_list`)."""
    return [ConfiguredModel(model_id, name, mp.card_for(model_id)) for model_id, name in settings.nebius_model_list]


def api_key(settings: Settings) -> str:
    """The Nebius key at the point of use (empty when unset). Never log or store the result."""
    return settings.nebius_api_key.get_secret_value().strip() if settings.nebius_api_key else ""


# ================================================================================================== facts
def facts_for(question: Question, snapshot: ForecastSnapshot) -> mp.ModelFacts:
    """What players see before locking `question` when `snapshot` is its latest one (SPEC §5.6 Prompt)."""
    station = get_station(question.station)
    return mp.ModelFacts(
        question_id=question.id, kind=question.kind, station_id=station.station_id,
        station_label=station.label or station.name, city=station.city, tz=station.tz,
        target_date=question.target_date, target_time_utc=question.target_time_utc, threshold_f=question.threshold_f,
        anchor_name=play.anchor_name(snapshot.nbm_model), nbm_value_f=snapshot.nbm_value_f,
        nbm_run_utc=snapshot.nbm_run_utc, obs_time_utc=snapshot.obs_time_utc, obs_temp_f=snapshot.obs_temp_f)


# ================================================================================================== usage
def nebius_usage(session: Session, day: date) -> tuple[int, float]:
    """`(calls, spend in USD)` of Nebius calls whose `model_ts` falls on UTC day `day` (unknown costs count as 0).
    The spend cap and `/status` both count this way (D-028)."""
    start = datetime.combine(day, dtime(0, 0), tzinfo=UTC)
    window = (ModelSnapshot.model_ts >= start, ModelSnapshot.model_ts < start + timedelta(days=1))
    calls = session.scalar(select(func.count(ModelSnapshot.id)).where(*window)) or 0
    spend = session.scalar(select(func.coalesce(func.sum(ModelSnapshot.cost_usd), 0.0)).where(*window)) or 0.0
    return int(calls), float(spend)


def spend_cap_reached(session: Session, limit_usd: float, now: datetime) -> bool:
    """True once today's (UTC) Nebius spend is at or above `limit_usd` (a limit ≤ 0 stops all calls)."""
    _, spend = nebius_usage(session, as_utc(now).date())
    return spend >= limit_usd


# =================================================================================================== gate
def latest_call(session: Session, question_id: int, model_id: str) -> ModelSnapshot | None:
    """The newest row for (question, model): by `model_ts`, then id."""
    query = (select(ModelSnapshot)
             .where(ModelSnapshot.question_id == question_id, ModelSnapshot.model_id == model_id)
             .order_by(ModelSnapshot.model_ts.desc(), ModelSnapshot.id.desc()).limit(1))
    return session.scalars(query).first()


def is_final(row: ModelSnapshot) -> bool:
    """True when a row is the model's answer for its facts: a valid `p`, or a malformed answer after the retry."""
    return row.p is not None or (row.error or "").startswith(INVALID_PREFIX)


def is_no_forecast(row: ModelSnapshot) -> bool:
    """True for a final "no forecast" (malformed answer after the retry), not for a retried first attempt."""
    error = row.error or ""
    return row.p is None and error.startswith(INVALID_PREFIX) and not error.endswith(RETRY_SUFFIX)


def answered(session: Session, question_id: int, model_id: str, input_hash: str) -> bool:
    """The input-hash gate: True when the latest row for (question, model) answered exactly these facts."""
    row = latest_call(session, question_id, model_id)
    return row is not None and row.input_hash == input_hash and is_final(row)


@dataclass(frozen=True)
class PlannedCall:
    """One (question, model) whose facts have no answer yet."""

    question_id: int
    model: ConfiguredModel
    input_hash: str
    prompt: str


def plan_calls(session: Session, models: Sequence[ConfiguredModel], now: datetime,
               question_ids: Collection[int] | None = None) -> tuple[list[PlannedCall], int]:
    """`(calls to make, pairs skipped by the gate)` for open, non-shadow questions still before their lock (only
    `question_ids` when given) that have a forecast snapshot."""
    planned: list[PlannedCall] = []
    unchanged = 0
    for question in slate.open_questions(session, now):
        if question_ids is not None and question.id not in question_ids:
            continue
        snapshot = slate.latest_snapshot(session, question.id, at=now)
        if snapshot is None:
            continue
        facts = facts_for(question, snapshot)
        digest, prompt = mp.input_hash(facts), mp.build_prompt(facts)
        for model in models:
            if answered(session, question.id, model.model_id, digest):
                unchanged += 1
            else:
                planned.append(PlannedCall(question.id, model, digest, prompt))
    return planned, unchanged


# ================================================================================================= report
@dataclass
class ModelsReport:
    """What one `refresh_models` run did."""

    disabled: str | None = None  # why nothing ran (no models configured / no key)
    unchanged: int = 0  # (question, model) pairs skipped by the input-hash gate
    calls: int = 0  # HTTP calls made (= rows written)
    answers: int = 0  # valid probabilities stored
    invalid: int = 0  # pairs that ended "no forecast" after the retry (model's answer unusable)
    capped: int = 0  # pairs skipped because the daily spend cap was reached
    errors: list[str] = field(default_factory=list)  # pairs with no usable HTTP answer (retried next run)

    @property
    def needs_attention(self) -> bool:
        """True when a call failed at the HTTP level or the spend cap stopped calls (the job fails → alerts)."""
        return bool(self.errors) or self.capped > 0

    def summary(self) -> str:
        """One log line."""
        if self.disabled:
            return f"off ({self.disabled})"
        parts = [f"{self.calls} calls", f"{self.answers} answers", f"{self.unchanged} unchanged"]
        if self.invalid:
            parts.append(f"{self.invalid} no forecast (invalid answers)")
        if self.capped:
            parts.append(f"{self.capped} skipped (daily spend limit)")
        if self.errors:
            parts.append(f"{len(self.errors)} failed: " + "; ".join(self.errors))
        return ", ".join(parts)


# ================================================================================================= calling
_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _refresh_lock() -> asyncio.Lock:
    """One refresh at a time per event loop, so the 20-min job and a post-snapshot trigger never ask twice."""
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = asyncio.Lock()
    return lock


def _plan(factory: sessionmaker[Session], models: Sequence[ConfiguredModel], now: datetime,
          question_ids: Collection[int] | None) -> tuple[list[PlannedCall], int]:
    with session_scope(factory) as session:
        return plan_calls(session, models, now, question_ids)


def _capped(factory: sessionmaker[Session], limit_usd: float, now: datetime) -> bool:
    with session_scope(factory) as session:
        return spend_cap_reached(session, limit_usd, now)


def _store(factory: sessionmaker[Session], row: ModelSnapshot) -> int:
    with session_scope(factory) as session:
        session.add(row)
        session.flush()
        return row.id


def snapshot_row(call: PlannedCall, body: dict[str, object], result: nebius.ChatResult, p: float | None,
                 error: str | None) -> ModelSnapshot:
    """The `model_snapshots` row logging one call (MOD-4). `model_ts` = when the answer arrived."""
    at = as_utc(result.finished_at)
    raw = result.raw[:MAX_RAW_CHARS] if result.raw is not None else None
    return ModelSnapshot(
        created_at=at, question_id=call.question_id, model_id=call.model.model_id, input_hash=call.input_hash, p=p,
        model_ts=at, latency_ms=result.latency_ms, tokens_in=result.tokens_in, tokens_out=result.tokens_out,
        cost_usd=mp.estimate_cost_usd(call.model.card, result.tokens_in, result.tokens_out), raw_response=raw,
        prompt_hash=mp.sha256_text(call.prompt), request_body=json.dumps(body, ensure_ascii=False), error=error)


async def ask_model(client: httpx.AsyncClient, factory: sessionmaker[Session], settings: Settings, call: PlannedCall,
                    report: ModelsReport, *, clock: Clock, sleep: Sleep,
                    timer: Callable[[], float] = time.perf_counter) -> float | None:
    """Ask one model about one question's facts (one retry on a malformed answer); returns the stored `p`."""
    key = api_key(settings)
    body = mp.request_body(call.model.card, call.prompt)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if await asyncio.to_thread(_capped, factory, settings.nebius_daily_spend_limit_usd, clock()):
            report.capped += 1
            log.warning("refresh_models: daily Nebius spend limit (%.2f USD) reached; skipped %s on question %s",
                        settings.nebius_daily_spend_limit_usd, call.model.model_id, call.question_id)
            return None
        result = await nebius.chat_completion(client, settings.nebius_base_url, key, body, clock=clock, sleep=sleep,
                                              timer=timer)
        answered_http = result.status is not None and 200 <= result.status < 300
        if not answered_http:
            await asyncio.to_thread(_store, factory, snapshot_row(call, body, result, None, result.error))
            report.calls += 1
            report.errors.append(f"{call.model.name} q{call.question_id}: {result.error}")
            return None
        parsed = mp.parse_answer(result.content) if result.error is None else mp.ParsedAnswer(None, result.error)
        error = None if parsed.p is not None else f"{INVALID_PREFIX}: {parsed.reason}"
        if parsed.p is None and attempt < MAX_ATTEMPTS:
            error += RETRY_SUFFIX
        await asyncio.to_thread(_store, factory, snapshot_row(call, body, result, parsed.p, error))
        report.calls += 1
        if parsed.p is not None:
            report.answers += 1
            return parsed.p
    report.invalid += 1
    return None


async def refresh_models(client: httpx.AsyncClient, factory: sessionmaker[Session], settings: Settings, *,
                         clock: Clock = utcnow, question_ids: Collection[int] | None = None,
                         sleep: Sleep = asyncio.sleep, timer: Callable[[], float] = time.perf_counter) -> ModelsReport:
    """Ask every configured model about every open question whose facts changed (SPEC §5.9 input-hash gate).

    `question_ids` limits the run to those questions (the post-snapshot trigger). Without models or a key it does
    nothing and says why."""
    report = ModelsReport()
    models = configured_models(settings)
    if not models:
        report.disabled = "NEBIUS_MODELS is empty"
        return report
    if not api_key(settings):
        report.disabled = "NEBIUS_API_KEY is not set"
        return report
    async with _refresh_lock():
        planned, report.unchanged = await asyncio.to_thread(_plan, factory, models, clock(),
                                                            set(question_ids) if question_ids is not None else None)
        gate = asyncio.Semaphore(MAX_CONCURRENT_CALLS)

        async def one(call: PlannedCall) -> None:
            async with gate:
                await ask_model(client, factory, settings, call, report, clock=clock, sleep=sleep, timer=timer)

        await asyncio.gather(*(one(call) for call in planned))
    return report

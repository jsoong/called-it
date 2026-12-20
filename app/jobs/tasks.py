"""The app's job registry (SPEC §8.1). Later cards add their jobs here with `@REGISTRY.job(...)`.

Rules for every job: a plain function `job(ctx: JobContext)` (sync runs in a worker thread; `async def` is fine for
httpx work), idempotent (it may run again after a crash or a lease handover), takes time from `ctx.now()`, and lets
exceptions propagate — `run_job` records them in `job_runs` and keeps the process alive.

T07 jobs:
- `refresh_forecasts` (20 min, first run 30 s after start): `refresh_inputs` (Open-Meteo NBM + ensembles per run/
  cycle) → new snapshots for open questions whose inputs changed + a slate roll → the `refresh_models` hook for every
  question that got a new snapshot. Fails (after doing all of that) when a weather source failed, so alerts fire.
- `roll_slate` (5 min, database only): close past-deadline and cold-front-guard questions, open what's missing.
  Fails when a game station has no open question (paused, OPS-4), naming the reasons, so alerts fire (§5.4 "log +
  alert").

T09 jobs:
- `settle_daily` (15 min): settle due daily highs from the final IEM CLI (ACIS fallback 6 h after the expected
  time), score every locked forecast, queue settlement texts, then send what is due outside quiet hours. Fails when
  a source failed, a question is late, or the ACIS fallback settled something in the last hour (OPS-3, D-024).
- `flush_held_messages` (5 min): outside `SMS_QUIET_HOURS`, send held/pending settlement texts with their stored
  idempotency keys. Fails when a send failed.

T16 job:
- `alerts_check` (5 min): any registered job whose latest finished run failed 2+ times in a row → a ≤ 10-line post to
  `ALERT_WEBHOOK_URL`, at most once per job per hour (`app/ops/alerts.py`, OPS-3). Fails when a post failed.

T08 job:
- `refresh_models` (20 min, first run 60 s after start): input-hash-gated Nebius calls for every open question and
  configured model (`services/models_llm.py`, SPEC §5.9). Also triggered right after `refresh_forecasts`/`roll_slate`
  write a new snapshot (`trigger_refresh_models`, which logs but never fails the weather job). Fails when a call got no
  usable HTTP answer (402 credits, 429, 5xx, timeout) or the daily spend limit stopped calls, so alerts fire. Off (OK)
  without `NEBIUS_API_KEY` or models.

T12 job:
- `process_webhooks` (60 s): Linq webhook events left `pending` after a restart (≥ 30 s old), `working` rows whose
  worker died (≥ 5 min), and `error` rows (up to 5 attempts), oldest first, through the bot (`channels/linq/bot.py`).
  New events are handled right after their 200 response; this is the safety net. Fails when an event ended `error`.

T15 (H1):
- `refresh_forecasts` also reads the KNYC METAR feeds (AWC + NWS) and stores the latest routine observation, which H1
  snapshots carry (a new observation → a new snapshot version → the `refresh_models` hook). It fails when neither
  feed answered.
- `settle_h1` (5 min): settle due H1 questions from the routine METAR closest to the target hour (from target + 10
  min), wait while there is none before target + 90 min, void at/after it, score, queue and send texts. Fails when no
  feed answered, a question is past its void time unsettled, or an H1 was voided in the last 15 min (OPS-3).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import timedelta

from app.data.inputs import refresh_inputs
from app.data.observations import refresh_observation
from app.jobs.scheduler import HEARTBEAT_EVERY, JobContext, JobRegistry
from app.ops import alerts
from app.services import models_llm, notify, settlement, slate

log = logging.getLogger(__name__)

REGISTRY = JobRegistry()

REFRESH_FORECASTS_EVERY = timedelta(minutes=20)
REFRESH_FORECASTS_FIRST_RUN = timedelta(seconds=30)
ROLL_SLATE_EVERY = timedelta(minutes=5)
SETTLE_DAILY_EVERY = timedelta(minutes=15)
SETTLE_H1_EVERY = timedelta(minutes=5)  # SPEC §8.1
FLUSH_HELD_EVERY = timedelta(minutes=5)
ALERTS_CHECK_EVERY = timedelta(minutes=5)
REFRESH_MODELS_EVERY = timedelta(minutes=20)
REFRESH_MODELS_FIRST_RUN = timedelta(seconds=60)  # after refresh_forecasts' first run (30 s) on a fresh deploy


class WeatherRefreshError(RuntimeError):
    """At least one weather source failed during `refresh_forecasts` (the slate was still refreshed)."""


class SlatePaused(RuntimeError):
    """A game station has no open question: inputs unusable or no valid threshold (OPS-4 paused)."""


class SettlementNeedsAttention(RuntimeError):
    """`settle_daily` hit a source error, a late question, or a recent ACIS-fallback settlement (OPS-3)."""


class SettlementTextsFailed(RuntimeError):
    """At least one settlement text could not be sent (recorded on its `message_log` row)."""


class AlertDeliveryFailed(RuntimeError):
    """At least one due failure alert could not be posted to `ALERT_WEBHOOK_URL` (retried at the next check)."""


class ModelRefreshError(RuntimeError):
    """A Nebius call got no usable HTTP answer, or the daily spend limit stopped calls (the rest still ran)."""


class WebhookEventsFailed(RuntimeError):
    """At least one Linq webhook event ended `error` in the sweep (retried at the next one, up to 5 attempts)."""


PROCESS_WEBHOOKS_EVERY = timedelta(seconds=60)


@REGISTRY.job("lease_heartbeat", every=HEARTBEAT_EVERY, leader_only=False)
def lease_heartbeat(ctx: JobContext) -> None:
    """Acquire or renew the `scheduler` lease (TTL 90 s). Runs on every process; only the holder runs other jobs."""
    ctx.lease.heartbeat(ctx.now())


async def run_refresh_models(ctx: JobContext, question_ids: Sequence[int] | None = None) -> models_llm.ModelsReport:
    """Input-hash-gated Nebius calls (SPEC §5.9) for every open question, or only `question_ids`."""
    return await models_llm.refresh_models(ctx.http_client(), ctx.session_factory, ctx.settings, clock=ctx.clock,
                                           question_ids=question_ids)


async def trigger_refresh_models(ctx: JobContext, question_ids: Sequence[int]) -> None:
    """Hook called whenever questions get a new forecast snapshot (SPEC §5.9, §8.1: `refresh_models` runs right after
    `refresh_forecasts` writes one). Model trouble is logged here and reported by the `refresh_models` job, never as
    a failure of the weather job that called the hook."""
    if not question_ids:
        return
    try:
        report = await run_refresh_models(ctx, list(question_ids))
    except Exception as exc:  # the scheduled refresh_models job records failures; the weather job must not fail
        log.warning("refresh_models after new snapshots failed: %s", type(exc).__name__)
        return
    log.info("refresh_models after new snapshots for questions %s: %s", list(question_ids), report.summary())


def _refresh_slate(ctx: JobContext) -> slate.SlateReport:
    with slate.slate_transaction(ctx.session_factory) as session:
        return slate.refresh_slate(session, ctx.now())


def _roll(ctx: JobContext) -> slate.SlateReport:
    with slate.slate_transaction(ctx.session_factory) as session:
        return slate.roll(session, ctx.now())


@REGISTRY.job("refresh_forecasts", every=REFRESH_FORECASTS_EVERY, start_after=REFRESH_FORECASTS_FIRST_RUN)
async def refresh_forecasts(ctx: JobContext) -> None:
    """Fetch new NBM runs / ensemble cycles, write new snapshots for open questions, roll the slate, and trigger the
    `refresh_models` hook for questions with a new snapshot (SPEC §8.1)."""
    weather = await refresh_inputs(ctx.http_client(), ctx.session_factory, clock=ctx.clock)
    obs = await refresh_observation(ctx.http_client(), ctx.session_factory, slate.H1_STATION,
                                    user_agent=ctx.settings.nws_user_agent, clock=ctx.clock)
    report = await asyncio.to_thread(_refresh_slate, ctx)
    log.info("refresh_forecasts: %s; H1 observation: %s; slate: %s", weather.summary(), obs.summary(),
             report.summary())
    await trigger_refresh_models(ctx, report.new_snapshots)
    if not weather.ok or not obs.ok:
        raise WeatherRefreshError("; ".join(text for ok, text in ((weather.ok, weather.summary()),
                                                                   (obs.ok, obs.summary())) if not ok))


@REGISTRY.job("roll_slate", every=ROLL_SLATE_EVERY)
async def roll_slate(ctx: JobContext) -> None:
    """Close past-deadline and guard-tripped questions and open the next ones from stored inputs (SPEC §5.1, §8.1)."""
    report = await asyncio.to_thread(_roll, ctx)
    if report.opened or report.closed:
        log.info("roll_slate: %s", report.summary())
    await trigger_refresh_models(ctx, report.new_snapshots)
    if report.paused:
        raise SlatePaused(f"live round paused: {report.paused_text()}")


@REGISTRY.job("settle_daily", every=SETTLE_DAILY_EVERY)
async def settle_daily(ctx: JobContext) -> None:
    """Settle due daily highs from official readings, score them, and send or hold the settlement texts (SPEC §5.7,
    §8.1)."""
    quiet = notify.quiet_hours_from(ctx.settings.sms_quiet_hours)
    report = await settlement.settle_daily(ctx.http_client(), ctx.session_factory, ctx.now(), quiet=quiet,
                                           clock=ctx.clock)
    if report.due or report.needs_attention:
        log.info("settle_daily: %s", report.summary())
    sent = await notify.dispatch_due(ctx.session_factory, notify.notifier_from(ctx), ctx.now(), quiet,
                                     ctx.settings.nebius_model_list)
    if sent.sent or sent.failed or sent.held_back:
        log.info("settle_daily texts: sent %s, failed %s, skipped %s, held %s", sent.sent, sent.failed, sent.skipped,
                 sent.held_back)
    if report.needs_attention:
        raise SettlementNeedsAttention(report.attention_text())


@REGISTRY.job("settle_h1", every=SETTLE_H1_EVERY)
async def settle_h1(ctx: JobContext) -> None:
    """Settle due H1 questions from the routine METAR closest to the target hour, or void them at target + 90 min,
    then send or hold the settlement texts (SPEC §5.7, §8.1)."""
    quiet = notify.quiet_hours_from(ctx.settings.sms_quiet_hours)
    report = await settlement.settle_h1(ctx.http_client(), ctx.session_factory, ctx.now(),
                                        user_agent=ctx.settings.nws_user_agent, quiet=quiet, clock=ctx.clock)
    if report.due or report.needs_attention:
        log.info("settle_h1: %s", report.summary())
    sent = await notify.dispatch_due(ctx.session_factory, notify.notifier_from(ctx), ctx.now(), quiet,
                                     ctx.settings.nebius_model_list)
    if sent.sent or sent.failed or sent.held_back:
        log.info("settle_h1 texts: sent %s, failed %s, skipped %s, held %s", sent.sent, sent.failed, sent.skipped,
                 sent.held_back)
    if report.needs_attention:
        raise SettlementNeedsAttention(report.attention_text())


@REGISTRY.job("flush_held_messages", every=FLUSH_HELD_EVERY)
async def flush_held_messages(ctx: JobContext) -> None:
    """Outside quiet hours, send any held or pending settlement texts with their stored keys (SPEC §5.7, §8.1)."""
    quiet = notify.quiet_hours_from(ctx.settings.sms_quiet_hours)
    report = await notify.dispatch_due(ctx.session_factory, notify.notifier_from(ctx), ctx.now(), quiet,
                                       ctx.settings.nebius_model_list)
    if report.sent or report.failed or report.skipped:
        log.info("flush_held_messages: sent %s, failed %s, skipped %s", report.sent, report.failed, report.skipped)
    if report.failed:
        raise SettlementTextsFailed("; ".join(report.errors)[:400])


@REGISTRY.job("alerts_check", every=ALERTS_CHECK_EVERY)
async def alerts_check(ctx: JobContext) -> None:
    """Post a failure alert for every registered job that failed twice or more in a row, at most once per job per
    hour (SPEC §8.1, §8.3)."""
    report = await alerts.check_and_alert(ctx.session_factory, ctx.http_client(), ctx.settings, REGISTRY.names(),
                                          ctx.now())
    if report.sent or report.failed or report.unconfigured:
        log.info("alerts_check: %s", report.summary())
    if report.failed:
        raise AlertDeliveryFailed("; ".join(f"{job}: {error}" for job, error in sorted(report.failed.items()))[:400])


@REGISTRY.job("refresh_models", every=REFRESH_MODELS_EVERY, start_after=REFRESH_MODELS_FIRST_RUN)
async def refresh_models(ctx: JobContext) -> None:
    """Ask each configured Nebius model about each open question whose facts changed since its last answer (SPEC
    §5.9, §8.1). Never on a user request path."""
    report = await run_refresh_models(ctx)
    if report.calls or report.capped or report.disabled is None:
        log.info("refresh_models: %s", report.summary())
    if report.needs_attention:
        raise ModelRefreshError(report.summary()[:400])


@REGISTRY.job("process_webhooks", every=PROCESS_WEBHOOKS_EVERY)
async def process_webhooks(ctx: JobContext) -> None:
    """Handle Linq webhook events nobody finished: left `pending` by a restart, abandoned `working`, or `error`
    (SPEC §6.2 step 3, §8.1). New events are processed right after their 200; this job is the safety net."""
    bot = ctx.bot
    if bot is None:
        return
    counts = await bot.sweep()
    if counts:
        log.info("process_webhooks: %s", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if counts.get("error"):
        raise WebhookEventsFailed(f"{counts['error']} Linq webhook event(s) failed; see webhook_events.error")

"""ORM models for every SPEC §4 table. Every timestamp column is `UTCDateTime` (aware UTC in, aware UTC out).

Columns follow SPEC §4 names; the few deliberate differences are listed in docs/DECISIONS.md D-017
(`nbm_argmax_utc`, `raw_payload_ids`, `method`, `model_snapshots.error`, `app_kv.updated_at`, `schema_version`
living in `app/db.py`). Probabilities are floats in [0, 1], stored unclipped. Phone numbers are never stored:
players carry a Linq chat id and a salted hash (`app/core/privacy.py`).

Changing a column here on a live database needs an idempotent migration in `app/db.py` `MIGRATIONS`; the startup
drift check refuses to boot otherwise.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.db import UTCDateTime, utcnow


class Base(DeclarativeBase):
    """Declarative base; `Base.metadata` is what `init_db()` creates and checks."""

    type_annotation_map = {
        datetime: UTCDateTime(),
        dict[str, Any]: JSON(none_as_null=True),
        list[Any]: JSON(none_as_null=True),
    }


def _created_at() -> Mapped[datetime]:
    return mapped_column(UTCDateTime(), default=utcnow, nullable=False)


# -------------------------------------------------------------------------------------------------------- players
class Player(Base):
    """A web visitor (`web_token` cookie) or an SMS contact (`linq_chat_id` + salted `phone_hash`)."""

    __tablename__ = "players"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    channel: Mapped[str] = mapped_column(String(8))  # web | sms
    web_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    linq_chat_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    phone_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    nickname: Mapped[str | None] = mapped_column(String(32))
    source_tag: Mapped[str | None] = mapped_column(String(64))
    is_tester: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | stopped | capped
    consent_at: Mapped[datetime | None]
    stopped_at: Mapped[datetime | None]
    active_question_id: Mapped[int | None] = mapped_column(ForeignKey("questions.id"))
    prompt_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("forecast_snapshots.id"))
    last_seen_at: Mapped[datetime | None]
    chat_health: Mapped[str | None] = mapped_column(String(32))


# ------------------------------------------------------------------------------------------------------ questions
class Question(Base):
    """One forecast question (D1/D2 daily high, H1 fixed hour, S0 shadow)."""

    __tablename__ = "questions"
    __table_args__ = (Index("ix_questions_status_code", "status", "code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    code: Mapped[str] = mapped_column(String(4))  # D1 | D2 | H1 | S0
    kind: Mapped[str] = mapped_column(String(16))  # daily_high | hourly_temp
    station: Mapped[str] = mapped_column(String(8))
    target_date: Mapped[date] = mapped_column(Date)  # station-local date
    target_time_utc: Mapped[datetime | None]  # H1 only
    threshold_f: Mapped[int] = mapped_column(Integer)
    band: Mapped[str] = mapped_column(String(8))  # low | mid | high
    opens_at: Mapped[datetime]
    lock_deadline: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(8), default="open")  # open | closed | settled | void
    is_shadow: Mapped[bool] = mapped_column(Boolean, default=False)
    continuity: Mapped[float] = mapped_column(Float)  # 0.5 daily highs, 0 for H1


class ForecastSnapshot(Base):
    """What a question's baseline was built from at one moment (SPEC §5.2–§5.3); versions 1, 2, … per question."""

    __tablename__ = "forecast_snapshots"
    __table_args__ = (UniqueConstraint("question_id", "version", name="uq_forecast_snapshots_question_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id"))
    version: Mapped[int] = mapped_column(Integer)
    nbm_run_utc: Mapped[datetime | None]  # None → shown as "latest (fetched HH:MMZ)" (D-011)
    nbm_fetched_at: Mapped[datetime]
    nbm_value_f: Mapped[float] = mapped_column(Float)
    # Which model gave the anchor (T07, D-021): ncep_nbm_conus | gfs_seamless (fallback, never called "NBM") |
    # threshold (S0 fallback anchored at T, no forecast data). NULL on rows written before migration 2 = NBM.
    nbm_model: Mapped[str | None] = mapped_column(String(32))
    nbm_argmax_utc: Mapped[datetime | None]  # SPEC `nbm_argmax_local`: instant of the NBM daily max (daily only)
    ens_families: Mapped[str] = mapped_column(String(16))  # ECMWF+GEFS | GEFS | ECMWF | NONE
    ens_cycles: Mapped[dict[str, Any] | None]  # family → cycle UTC ISO string or None
    ens_fetched_at: Mapped[datetime | None]
    members_used: Mapped[int] = mapped_column(Integer, default=0)  # 82 | 51 | 31 | 0
    method: Mapped[str] = mapped_column(String(8))  # members | normal (core.reference.Reference.method)
    p_ref: Mapped[float] = mapped_column(Float)
    p_raw: Mapped[float | None] = mapped_column(Float)
    k_raw: Mapped[int | None] = mapped_column(Integer)
    m_raw: Mapped[int] = mapped_column(Integer, default=0)
    sigma_a: Mapped[float | None] = mapped_column(Float)
    sigma_floor: Mapped[float] = mapped_column(Float)
    inter_model_gap_f: Mapped[float | None] = mapped_column(Float)
    obs_time_utc: Mapped[datetime | None]  # H1: latest routine observation shown
    obs_temp_f: Mapped[float | None] = mapped_column(Float)
    input_hash: Mapped[str] = mapped_column(String(64))
    raw_payload_ids: Mapped[dict[str, Any] | None]  # source → raw_payloads.id


class ModelSnapshot(Base):
    """One Nebius model's probability for a question at `model_ts` (`p=None` means "no forecast")."""

    __tablename__ = "model_snapshots"
    __table_args__ = (Index("ix_model_snapshots_question_model_ts", "question_id", "model_id", "model_ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id"))
    model_id: Mapped[str] = mapped_column(String(128))
    input_hash: Mapped[str] = mapped_column(String(64))
    p: Mapped[float | None] = mapped_column(Float)
    model_ts: Mapped[datetime]
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    raw_response: Mapped[str | None] = mapped_column(Text)
    prompt_hash: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)  # why p is None (invalid JSON, timeout, spend cap…)
    request_body: Mapped[str | None] = mapped_column(Text)  # the exact JSON sent (never the key); T08, migration 5


class Forecast(Base):
    """A player's locked probability. The first answer per (player, question) locks (unique pair)."""

    __tablename__ = "forecasts"
    __table_args__ = (
        UniqueConstraint("player_id", "question_id", name="uq_forecasts_player_question"),
        Index("ix_forecasts_question_id", "question_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"))
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id"))
    p: Mapped[float] = mapped_column(Float)
    locked_at: Mapped[datetime]  # lock_ts (SPEC §5.6)
    channel: Mapped[str] = mapped_column(String(8))
    origin: Mapped[str] = mapped_column(String(16), default="player")  # player | admin_shadow
    prompt_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("forecast_snapshots.id"))
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("forecast_snapshots.id"))  # latest at lock_ts
    model_snapshot_ids: Mapped[list[Any] | None]
    crowd_p_at_lock: Mapped[float | None] = mapped_column(Float)
    crowd_n_at_lock: Mapped[int | None] = mapped_column(Integer)


class Settlement(Base):
    """The official reading that settled (or voided) a question (SPEC §5.7)."""

    __tablename__ = "settlements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    question_id: Mapped[int] = mapped_column(ForeignKey("questions.id"), unique=True)
    observed_f: Mapped[float | None] = mapped_column(Float)
    outcome: Mapped[int | None] = mapped_column(Integer)  # 0 | 1; None when void
    source: Mapped[str | None] = mapped_column(String(16))  # iem_cli | acis | nws_metar | awc_metar
    product_id: Mapped[str | None] = mapped_column(String(128))
    product_ts_utc: Mapped[datetime | None]
    raw_payload_id: Mapped[int | None] = mapped_column(ForeignKey("raw_payloads.id"))
    settled_at: Mapped[datetime]
    void_reason: Mapped[str | None] = mapped_column(Text)


class Score(Base):
    """Brier scores for one settled forecast (mirrors `core.scoring.ForecastScore`)."""

    __tablename__ = "scores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    forecast_id: Mapped[int] = mapped_column(ForeignKey("forecasts.id"), unique=True)
    brier: Mapped[float] = mapped_column(Float)
    brier_ref: Mapped[float] = mapped_column(Float)
    brier_raw: Mapped[float | None] = mapped_column(Float)
    edge: Mapped[float] = mapped_column(Float)  # brier_ref − brier
    brier_models: Mapped[dict[str, Any] | None]  # model_id → Brier or None ("no forecast")


# ------------------------------------------------------------------------------------------------- data and ops
class RawPayload(Base):
    """An external response exactly as received (DATA-5), written by `app/data/raw_store.py`."""

    __tablename__ = "raw_payloads"
    __table_args__ = (Index("ix_raw_payloads_source_params_fetched", "source", "params_hash", "fetched_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    source: Mapped[str] = mapped_column(String(32))
    url: Mapped[str] = mapped_column(Text)
    params_hash: Mapped[str] = mapped_column(String(64))
    fetched_at: Mapped[datetime]
    http_status: Mapped[int | None] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(Text)
    bytes: Mapped[int] = mapped_column(Integer)


class WebhookEvent(Base):
    """A Linq webhook delivery, deduplicated by `webhook_id` (the body's `event_id`, D-030) and by
    (`event_type`, `message_id`); payload sanitized (phones → hashes). `received_at` is the SMS `lock_ts`."""

    __tablename__ = "webhook_events"
    __table_args__ = (
        Index("ix_webhook_events_status", "status"),
        Index("uq_webhook_events_type_message", "event_type", "message_id", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    webhook_id: Mapped[str] = mapped_column(String(128), unique=True)
    event_type: Mapped[str] = mapped_column(String(64))
    received_at: Mapped[datetime]
    # pending | working (claimed by a worker) | done | skipped (ignored on purpose) | error (the sweep retries it)
    status: Mapped[str] = mapped_column(String(8), default="pending")
    payload: Mapped[dict[str, Any] | None]
    error: Mapped[str | None] = mapped_column(Text)
    processed_at: Mapped[datetime | None]
    # T12 (migration 4): the Linq message id the event is about (`data.id` / `data.message_id`), a second dedupe key,
    # and how many times a worker claimed the event (the sweep gives up after a few errors).
    message_id: Mapped[str | None] = mapped_column(String(128))
    attempts: Mapped[int | None] = mapped_column(Integer, default=0)


class MessageLog(Base):
    """One inbound or outbound message's metadata (never a body with a phone number)."""

    __tablename__ = "message_log"
    __table_args__ = (Index("ix_message_log_sent_at", "sent_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    player_id: Mapped[int | None] = mapped_column(ForeignKey("players.id"))
    direction: Mapped[str] = mapped_column(String(4))  # in | out
    kind: Mapped[str] = mapped_column(String(16))  # consent | question | reveal | next | settlement | help | …
    question_code: Mapped[str | None] = mapped_column(String(4))
    # The question a settlement text is about (T09, migration 3), so held texts are rebuilt from storage.
    question_id: Mapped[int | None] = mapped_column(ForeignKey("questions.id"))
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True)  # outbound only
    linq_message_id: Mapped[str | None] = mapped_column(String(128))
    # sent | held (quiet hours) | pending (due now, not yet dispatched) | failed | skipped (player stopped / no chat)
    status: Mapped[str | None] = mapped_column(String(8))
    sent_at: Mapped[datetime | None]
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    ok: Mapped[bool | None] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(Text)


class JobRun(Base):
    """One execution of a scheduled job (SPEC §8.1); `consecutive_failures` feeds alerts (T16) and /status."""

    __tablename__ = "job_runs"
    __table_args__ = (Index("ix_job_runs_job_started", "job", "started_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    job: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    ok: Mapped[bool | None] = mapped_column(Boolean)  # None while running
    error: Mapped[str | None] = mapped_column(Text)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)


class Lease(Base):
    """Named lease row (SPEC §8.2); `scheduler` makes one process the job leader. No id/created_at by design."""

    __tablename__ = "leases"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    holder: Mapped[str] = mapped_column(String(128))
    expires_at: Mapped[datetime]


class Feedback(Base):
    """Free-text feedback from a player; quoted publicly only with `consent_to_quote`."""

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = _created_at()
    player_id: Mapped[int | None] = mapped_column(ForeignKey("players.id"))
    channel: Mapped[str] = mapped_column(String(8))
    text: Mapped[str] = mapped_column(Text)
    consent_to_quote: Mapped[bool] = mapped_column(Boolean, default=False)


class AppKV(Base):
    """Small JSON settings the app writes itself (Linq subscription id/secret, alert state, call counters)."""

    __tablename__ = "app_kv"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)

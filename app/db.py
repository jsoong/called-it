"""Database engine, sessions, UTC timestamps, migrations, schema-drift check and the leader lease (SPEC §2, §4, §8.2).

SQLite locally and in tests; Postgres (psycopg 3) on Railway. `init_db()` runs at startup: `create_all()`, then the
ordered, idempotent migrations recorded in `schema_version`, then a drift check that refuses to boot when any ORM
table or column is missing from the live database (Railway then keeps the previous container serving).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    Column,
    Connection,
    DateTime,
    Engine,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    insert,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import TypeDecorator

log = logging.getLogger(__name__)

# Arbitrary constant: Postgres advisory-lock key that serializes `init_db()` across overlapping deploys.
_INIT_LOCK_KEY = 4_175_602_605


# ------------------------------------------------------------------------------------------------ engine + sessions
def normalize_database_url(url: str) -> str:
    """Point Postgres URLs at the psycopg 3 driver (`postgres://` and `postgresql://` → `postgresql+psycopg://`)."""
    url = url.strip()
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _is_memory_sqlite(url: str) -> bool:
    return url in ("sqlite://", "sqlite:///:memory:") or url.startswith("sqlite:///:memory:?")


def make_engine(url: str) -> Engine:
    """Create the engine for `url`.

    SQLite gets `check_same_thread=False` so FastAPI's threadpool and scheduler threads can share it; an in-memory
    SQLite URL also gets one shared connection (`StaticPool`), otherwise every thread would see its own empty database.
    """
    url = normalize_database_url(url)
    if url.startswith("sqlite"):
        if _is_memory_sqlite(url):
            return create_engine(url, connect_args={"check_same_thread": False}, poolclass=StaticPool)
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Session factory bound to `engine` (no autoflush surprises; objects stay readable after commit)."""
    return sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """One unit of work: yields a session, commits on success, rolls back on any exception, always closes."""
    session = factory()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def ping(engine: Engine) -> bool:
    """Run `SELECT 1` on the database; True when it answers 1. Raises if the database is unreachable."""
    with engine.connect() as conn:
        return conn.execute(text("SELECT 1")).scalar_one() == 1


def utcnow() -> datetime:
    """The current time as an aware UTC datetime (ORM `created_at` default; services should take `now` as input)."""
    return datetime.now(UTC)


# --------------------------------------------------------------------------------------------------------- UTC type
class UTCDateTime(TypeDecorator[datetime]):
    """`DateTime(timezone=True)` that always stores UTC and always returns aware UTC datetimes.

    Writes: aware values are converted to UTC; naive values raise `ValueError` (we never guess a zone).
    Reads: SQLite hands back naive text-parsed values (stored as UTC), Postgres hands back `timestamptz` in the
    session zone; both come out as `datetime(..., tzinfo=timezone.utc)`, so comparisons never mix naive and aware.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"UTCDateTime expects a datetime, got {type(value).__name__}")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("naive datetime: attach a tzinfo before storing (all stored times are UTC)")
        value = value.astimezone(UTC)
        if dialect.name == "sqlite":
            return value.replace(tzinfo=None)  # SQLite has no zone type: store the UTC wall time
        return value

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


# ------------------------------------------------------------------------------------------------------- migrations
@dataclass(frozen=True)
class Migration:
    """One ordered schema step. `apply` must be idempotent (check before altering): it runs inside the init
    transaction after `create_all()`, so on a fresh database the tables usually exist already."""

    version: int
    name: str
    apply: Callable[[Connection], None]


_version_meta = MetaData()
schema_version = Table(
    "schema_version",
    _version_meta,
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("name", String(128), nullable=False),
    Column("applied_at", UTCDateTime(), nullable=False),
)


def add_column_if_missing(conn: Connection, table: str, column: str, ddl_type: str) -> bool:
    """`ALTER TABLE <table> ADD COLUMN <column> <ddl_type>` unless the column exists. True when it was added.

    For migrations that add a nullable column (or one with a constant `DEFAULT`) to a table that already holds rows.
    """
    columns = {c["name"] for c in inspect(conn).get_columns(table)}
    if column in columns:
        return False
    conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl_type}'))
    return True


def create_index_if_missing(conn: Connection, name: str, table: str, columns: Sequence[str],
                            unique: bool = False) -> bool:
    """Create index `name` on `table(columns)` unless an index of that name exists. True when it was created.

    `create_all()` only builds indexes together with new tables; this adds a new index to an existing table.
    """
    existing = {ix["name"] for ix in inspect(conn).get_indexes(table)}
    if name in existing:
        return False
    cols = ", ".join(f'"{c}"' for c in columns)
    conn.execute(text(f'CREATE {"UNIQUE " if unique else ""}INDEX "{name}" ON "{table}" ({cols})'))
    return True


def _baseline(conn: Connection) -> None:
    """v1: the SPEC §4 tables, created by `create_all()` (nothing to alter on a fresh database)."""


def _snapshot_anchor_model(conn: Connection) -> None:
    """v2 (T07): `forecast_snapshots.nbm_model` says which model gave the anchor (NBM, `gfs_seamless`, S0 fallback)."""
    add_column_if_missing(conn, "forecast_snapshots", "nbm_model", "VARCHAR(32)")


def _message_log_question(conn: Connection) -> None:
    """v3 (T09): `message_log.question_id` names the question a settlement text is about, so a held text can be
    rebuilt from storage when quiet hours end (`question_code` alone is ambiguous across days)."""
    add_column_if_missing(conn, "message_log", "question_id", "INTEGER")


def _webhook_event_message(conn: Connection) -> None:
    """v4 (T12): `webhook_events.message_id` (second dedupe key: one event per type and Linq message, unique index)
    and `webhook_events.attempts` (how often a worker claimed the event; the sweep stops retrying errors)."""
    add_column_if_missing(conn, "webhook_events", "message_id", "VARCHAR(128)")
    add_column_if_missing(conn, "webhook_events", "attempts", "INTEGER")
    create_index_if_missing(conn, "uq_webhook_events_type_message", "webhook_events", ("event_type", "message_id"),
                            unique=True)


def _model_snapshot_request(conn: Connection) -> None:
    """v5 (T08): `model_snapshots.request_body`, the exact JSON sent to Nebius (no key), so every logged call shows
    its request beside its raw response (MOD-4) and `/proof` can print a real sample (MOD-5)."""
    add_column_if_missing(conn, "model_snapshots", "request_body", "TEXT")


# Append new steps here (never edit or reorder applied ones). Each must be idempotent.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline: SPEC §4 tables", _baseline),
    Migration(2, "forecast_snapshots.nbm_model", _snapshot_anchor_model),
    Migration(3, "message_log.question_id", _message_log_question),
    Migration(4, "webhook_events.message_id + attempts", _webhook_event_message),
    Migration(5, "model_snapshots.request_body", _model_snapshot_request),
)


def _check_migration_order(migrations: Sequence[Migration]) -> None:
    versions = [m.version for m in migrations]
    if versions != sorted(set(versions)) or any(v < 1 for v in versions):
        raise ValueError(f"migrations must have unique, increasing, positive versions: {versions}")


def applied_versions(conn: Connection) -> list[int]:
    """Versions recorded in `schema_version`, ascending (empty when the table doesn't exist yet)."""
    if not inspect(conn).has_table("schema_version"):
        return []
    return list(conn.execute(select(schema_version.c.version).order_by(schema_version.c.version)).scalars())


def run_migrations(conn: Connection, migrations: Sequence[Migration], now: datetime) -> list[int]:
    """Apply every migration newer than the recorded ones, in order, recording each. Returns the versions applied."""
    _check_migration_order(migrations)
    _version_meta.create_all(conn, checkfirst=True)
    done = set(applied_versions(conn))
    applied: list[int] = []
    for migration in migrations:
        if migration.version in done:
            continue
        migration.apply(conn)
        conn.execute(insert(schema_version).values(version=migration.version, name=migration.name, applied_at=now))
        applied.append(migration.version)
        log.info("schema migration %s applied: %s", migration.version, migration.name)
    return applied


class SchemaDriftError(RuntimeError):
    """The live database lacks tables or columns the ORM expects; the app must not start on it."""


def schema_drift(engine_or_conn: Engine | Connection, metadata: MetaData) -> list[str]:
    """Every ORM table or `table.column` in `metadata` that the live database lacks (empty list = no drift)."""
    inspector = inspect(engine_or_conn)
    live_tables = set(inspector.get_table_names())
    missing: list[str] = []
    for table in metadata.sorted_tables:
        if table.name not in live_tables:
            missing.append(table.name)
            continue
        live_columns = {c["name"] for c in inspector.get_columns(table.name)}
        missing.extend(f"{table.name}.{col.name}" for col in table.columns if col.name not in live_columns)
    return missing


def check_schema(engine_or_conn: Engine | Connection, metadata: MetaData) -> None:
    """Raise `SchemaDriftError` (a `RuntimeError`) naming every ORM table/column missing from the live database."""
    missing = schema_drift(engine_or_conn, metadata)
    if missing:
        raise SchemaDriftError(
            "database schema is behind the code; missing: " + ", ".join(missing)
            + ". Add an idempotent migration in app/db.py MIGRATIONS."
        )


def init_db(
    engine: Engine,
    metadata: MetaData | None = None,
    migrations: Sequence[Migration] | None = None,
    now: datetime | None = None,
) -> int:
    """Create missing tables, run pending migrations and verify the schema. Returns the schema version.

    Safe to call on every boot and twice in a row. On Postgres an advisory lock serializes concurrent callers
    (overlapping deploys). Raises `SchemaDriftError` when an ORM table or column is still missing afterwards.
    """
    if metadata is None:
        from app.models import Base  # local import: models import UTCDateTime from this module

        metadata = Base.metadata
    migrations = MIGRATIONS if migrations is None else migrations
    now = now or utcnow()
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS BIGINT))"), {"key": _INIT_LOCK_KEY})
        metadata.create_all(conn, checkfirst=True)
        run_migrations(conn, migrations, now)
        check_schema(conn, metadata)
        versions = applied_versions(conn)
    return versions[-1] if versions else 0


# --------------------------------------------------------------------------------------------------- leader lease
def _leases_table() -> Table:
    from app.models import Lease  # local import (see init_db)

    return Lease.__table__  # type: ignore[return-value]


def try_acquire_lease(engine: Engine, name: str, holder: str, now: datetime, ttl: timedelta) -> datetime | None:
    """Acquire or renew lease `name` for `holder` (SPEC §8.2). Returns the new expiry when held, else `None`.

    `UPDATE … SET holder, expires_at = now + ttl WHERE name AND (holder = me OR expires_at < now)`; if no row was
    updated, insert one (a primary-key clash means someone else holds it). Row locks make concurrent callers
    serialize, so at most one holder wins per expiry window.
    """
    leases = _leases_table()
    expires_at = now + ttl
    with engine.begin() as conn:
        result = conn.execute(
            update(leases)
            .where(leases.c.name == name, (leases.c.holder == holder) | (leases.c.expires_at < now))
            .values(holder=holder, expires_at=expires_at)
        )
        if result.rowcount == 1:
            return expires_at
        exists = conn.execute(select(leases.c.name).where(leases.c.name == name)).first() is not None
    if exists:
        return None
    try:
        with engine.begin() as conn:
            conn.execute(insert(leases).values(name=name, holder=holder, expires_at=expires_at))
    except IntegrityError:
        return None  # another process inserted it first
    return expires_at


def release_lease(engine: Engine, name: str, holder: str, now: datetime) -> bool:
    """Expire lease `name` now if `holder` holds it, so the next process takes over at its next heartbeat."""
    leases = _leases_table()
    with engine.begin() as conn:
        result = conn.execute(
            update(leases)
            .where(leases.c.name == name, leases.c.holder == holder)
            .values(expires_at=now - timedelta(microseconds=1))
        )
    return result.rowcount == 1


def lease_holder(engine: Engine, name: str, now: datetime) -> str | None:
    """Who holds lease `name` right now (`None` when nobody does or it has expired)."""
    leases = _leases_table()
    with engine.connect() as conn:
        row = conn.execute(select(leases.c.holder, leases.c.expires_at).where(leases.c.name == name)).first()
    if row is None or row.expires_at < now:
        return None
    return row.holder

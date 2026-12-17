"""T05 database backbone: `UTCDateTime`, SPEC §4 tables, migrations (idempotent), startup schema-drift check."""

from __future__ import annotations

import threading
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, String, Table, func, inspect, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex, CreateTable

from app.config import Settings
from app.db import (
    MIGRATIONS,
    Migration,
    SchemaDriftError,
    UTCDateTime,
    add_column_if_missing,
    applied_versions,
    check_schema,
    create_index_if_missing,
    init_db,
    make_engine,
    make_session_factory,
    schema_drift,
    schema_version,
    session_scope,
)
from app.main import create_app
from app.models import (
    AppKV,
    Base,
    Forecast,
    ForecastSnapshot,
    JobRun,
    Player,
    Question,
    Settlement,
)

NOW = datetime(2026, 12, 17, 15, 30, tzinfo=UTC)
NEW_YORK = ZoneInfo("America/New_York")

# SPEC §4: table → key columns the later cards rely on.
SPEC_TABLES = {
    "players": ["channel", "web_token", "linq_chat_id", "phone_hash", "nickname", "source_tag", "is_tester",
                "status", "consent_at", "stopped_at", "active_question_id", "prompt_snapshot_id", "last_seen_at",
                "chat_health"],
    "questions": ["code", "kind", "station", "target_date", "target_time_utc", "threshold_f", "band", "opens_at",
                  "lock_deadline", "status", "is_shadow", "continuity"],
    "forecast_snapshots": ["question_id", "version", "nbm_run_utc", "nbm_fetched_at", "nbm_value_f",
                           "nbm_argmax_utc", "ens_families", "ens_cycles", "ens_fetched_at", "members_used",
                           "p_ref", "p_raw", "k_raw", "m_raw", "sigma_a", "sigma_floor", "inter_model_gap_f",
                           "obs_time_utc", "obs_temp_f", "input_hash", "raw_payload_ids"],
    "model_snapshots": ["question_id", "model_id", "input_hash", "p", "model_ts", "latency_ms", "tokens_in",
                        "tokens_out", "cost_usd", "raw_response", "prompt_hash"],
    "forecasts": ["player_id", "question_id", "p", "locked_at", "channel", "origin", "prompt_snapshot_id",
                  "snapshot_id", "model_snapshot_ids", "crowd_p_at_lock", "crowd_n_at_lock"],
    "settlements": ["question_id", "observed_f", "outcome", "source", "product_id", "product_ts_utc",
                    "raw_payload_id", "settled_at", "void_reason"],
    "scores": ["forecast_id", "brier", "brier_ref", "brier_raw", "edge", "brier_models"],
    "raw_payloads": ["source", "url", "params_hash", "fetched_at", "http_status", "body", "bytes"],
    "webhook_events": ["webhook_id", "event_type", "received_at", "status", "payload", "error", "processed_at"],
    "message_log": ["player_id", "direction", "kind", "question_code", "idempotency_key", "linq_message_id",
                    "status", "sent_at", "latency_ms", "ok", "error"],
    "job_runs": ["job", "started_at", "finished_at", "ok", "error", "consecutive_failures"],
    "leases": ["name", "holder", "expires_at"],
    "feedback": ["player_id", "channel", "text", "created_at", "consent_to_quote"],
    "app_kv": ["key", "value"],
}


@pytest.fixture
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{(tmp_path / 'db.sqlite').as_posix()}")
    yield eng
    eng.dispose()


@pytest.fixture
def ready(engine):
    init_db(engine, now=NOW)
    return engine


def _question(**overrides) -> Question:
    values = dict(code="D1", kind="daily_high", station="KNYC", target_date=date(2026, 12, 18), threshold_f=46,
                  band="mid", opens_at=NOW, lock_deadline=NOW + timedelta(hours=20), continuity=0.5)
    values.update(overrides)
    return Question(**values)


# ------------------------------------------------------------------------------------------------- UTCDateTime
def test_utcdatetime_returns_utc_aware_on_sqlite(ready) -> None:
    factory = make_session_factory(ready)
    eastern = datetime(2026, 12, 17, 10, 0, tzinfo=NEW_YORK)  # 15:00 UTC
    with session_scope(factory) as session:
        session.add(JobRun(job="x", started_at=eastern, finished_at=datetime(2026, 12, 17, 15, 0, 1, 250, tzinfo=UTC)))
    with factory() as session:
        run = session.scalars(select(JobRun)).one()
    for value in (run.started_at, run.finished_at, run.created_at):
        assert value.tzinfo == timezone.utc
        assert value.utcoffset() == timedelta(0)
    assert run.started_at == datetime(2026, 12, 17, 15, 0, tzinfo=UTC)
    assert run.finished_at.microsecond == 250
    assert run.started_at < run.finished_at  # aware vs aware: no TypeError


def test_utcdatetime_stores_utc_wall_time_on_sqlite(ready) -> None:
    factory = make_session_factory(ready)
    with session_scope(factory) as session:
        session.add(JobRun(job="x", started_at=datetime(2026, 12, 17, 10, 0, tzinfo=NEW_YORK)))
    with ready.connect() as conn:
        raw = conn.execute(text("SELECT started_at FROM job_runs")).scalar_one()
    assert str(raw).startswith("2026-12-17 15:00:00")


def test_utcdatetime_rejects_naive_datetimes(ready) -> None:
    factory = make_session_factory(ready)
    with pytest.raises(Exception) as excinfo:
        with session_scope(factory) as session:
            session.add(JobRun(job="x", started_at=datetime(2026, 12, 17, 15, 0)))
    assert "naive" in str(excinfo.value)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(JobRun)) == 0


def test_utcdatetime_none_and_non_datetime() -> None:
    col = UTCDateTime()
    dialect = sqlite.dialect()
    assert col.process_bind_param(None, dialect) is None
    assert col.process_result_value(None, dialect) is None
    with pytest.raises(TypeError):
        col.process_bind_param("2026-12-17T15:00:00Z", dialect)  # type: ignore[arg-type]


def test_utcdatetime_postgres_keeps_aware_utc() -> None:
    col = UTCDateTime()
    dialect = postgresql.psycopg.dialect()
    bound = col.process_bind_param(datetime(2026, 12, 17, 10, 0, tzinfo=NEW_YORK), dialect)
    assert bound == datetime(2026, 12, 17, 15, 0, tzinfo=UTC) and bound.tzinfo == timezone.utc
    # psycopg returns timestamptz in the session zone; we always hand back UTC.
    read = col.process_result_value(datetime(2026, 12, 17, 10, 0, tzinfo=timezone(timedelta(hours=-5))), dialect)
    assert read == datetime(2026, 12, 17, 15, 0, tzinfo=UTC) and read.tzinfo == timezone.utc
    assert col.process_result_value(datetime(2026, 12, 17, 15, 0), dialect).tzinfo == timezone.utc


def test_every_orm_timestamp_column_uses_utcdatetime() -> None:
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if "DATETIME" in str(column.type.compile(dialect=sqlite.dialect())).upper():
                assert isinstance(column.type, UTCDateTime), f"{table.name}.{column.name}"


# ------------------------------------------------------------------------------------------------ tables (§4)
def test_init_db_creates_every_spec_table_and_column(ready) -> None:
    inspector = inspect(ready)
    tables = set(inspector.get_table_names())
    assert set(SPEC_TABLES) | {"schema_version"} <= tables
    for table, columns in SPEC_TABLES.items():
        live = {c["name"] for c in inspector.get_columns(table)}
        assert set(columns) <= live, (table, set(columns) - live)
        if table not in ("leases", "app_kv"):
            assert {"id", "created_at"} <= live, table


def test_spec_indexes_and_unique_keys_exist(ready) -> None:
    inspector = inspect(ready)

    def index_columns(table: str) -> list[list[str]]:
        cols = [ix["column_names"] for ix in inspector.get_indexes(table)]
        cols += [uc["column_names"] for uc in inspector.get_unique_constraints(table)]
        return cols

    assert ["question_id"] in index_columns("forecasts")
    assert ["player_id", "question_id"] in index_columns("forecasts")
    assert ["status", "code"] in index_columns("questions")
    assert ["question_id", "model_id", "model_ts"] in index_columns("model_snapshots")
    assert ["question_id", "version"] in index_columns("forecast_snapshots")
    assert ["sent_at"] in index_columns("message_log")
    assert ["webhook_id"] in index_columns("webhook_events")
    assert ["idempotency_key"] in index_columns("message_log")
    assert ["forecast_id"] in index_columns("scores")
    assert ["question_id"] in index_columns("settlements")


def test_first_answer_locks_unique_player_question(ready) -> None:
    factory = make_session_factory(ready)
    with session_scope(factory) as session:
        question = _question()
        player = Player(channel="web", web_token="t" * 32)
        session.add_all([question, player])
        session.flush()
        snap = ForecastSnapshot(question_id=question.id, version=1, nbm_fetched_at=NOW, nbm_value_f=45.0,
                                ens_families="NONE", method="normal", p_ref=0.4, sigma_floor=2.5, input_hash="h")
        session.add(snap)
        session.flush()
        session.add(Forecast(player_id=player.id, question_id=question.id, p=0.6, locked_at=NOW, channel="web",
                             snapshot_id=snap.id))
        ids = (player.id, question.id, snap.id)
    with pytest.raises(IntegrityError):
        with session_scope(factory) as session:
            session.add(Forecast(player_id=ids[0], question_id=ids[1], p=0.9, locked_at=NOW, channel="web",
                                 snapshot_id=ids[2]))
    with factory() as session:
        forecast = session.scalars(select(Forecast)).one()
        assert forecast.p == 0.6 and forecast.origin == "player"
        assert forecast.locked_at.tzinfo == timezone.utc


def test_model_defaults_and_json_round_trip(ready) -> None:
    factory = make_session_factory(ready)
    with session_scope(factory) as session:
        question = _question(target_time_utc=None)
        session.add(question)
        session.add(Player(channel="sms", linq_chat_id="chat-1"))
        session.add(AppKV(key="linq.subscription", value={"id": "sub_1", "events": ["message.received"]}))
        session.flush()
        session.add(Settlement(question_id=question.id, observed_f=47.0, outcome=1, source="iem_cli",
                               settled_at=NOW))
    with factory() as session:
        player = session.scalars(select(Player)).one()
        assert (player.status, player.is_tester, player.web_token, player.phone_hash) == ("active", False, None, None)
        question = session.scalars(select(Question)).one()
        assert (question.status, question.is_shadow, question.target_date) == ("open", False, date(2026, 12, 18))
        assert session.get(AppKV, "linq.subscription").value == {"id": "sub_1", "events": ["message.received"]}
        assert session.get(AppKV, "linq.subscription").updated_at.tzinfo == timezone.utc
        assert session.scalars(select(Settlement)).one().settled_at == NOW


def test_every_table_compiles_for_postgres() -> None:
    dialect = postgresql.psycopg.dialect()
    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=dialect))
        for column in table.columns:
            if isinstance(column.type, UTCDateTime):
                assert f"{column.name} TIMESTAMP WITH TIME ZONE" in ddl, f"{table.name}.{column.name}"
        for index in table.indexes:
            str(CreateIndex(index).compile(dialect=dialect))


# --------------------------------------------------------------------------------------------------- migrations
def test_init_db_twice_is_idempotent_and_keeps_data(engine) -> None:
    assert init_db(engine, now=NOW) == MIGRATIONS[-1].version
    factory = make_session_factory(engine)
    with session_scope(factory) as session:
        session.add(_question())
    assert init_db(engine, now=NOW + timedelta(hours=1)) == MIGRATIONS[-1].version
    with engine.connect() as conn:
        rows = conn.execute(select(schema_version)).all()
        assert [r.version for r in rows] == [m.version for m in MIGRATIONS]  # each recorded once
        assert all(r.applied_at == NOW for r in rows)  # not re-applied on the second boot
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Question)) == 1


def test_migration_adds_column_to_an_old_table_once(engine) -> None:
    metadata = MetaData()
    Table("things", metadata, Column("id", Integer, primary_key=True), Column("label", String(20)))
    with engine.begin() as conn:  # yesterday's schema: no `label`, one row
        conn.execute(text("CREATE TABLE things (id INTEGER PRIMARY KEY)"))
        conn.execute(text("INSERT INTO things (id) VALUES (7)"))
    calls: list[int] = []

    def add_label(conn) -> None:
        calls.append(1)
        add_column_if_missing(conn, "things", "label", "VARCHAR(20)")

    migrations = (Migration(1, "baseline", lambda conn: None), Migration(2, "things.label", add_label))
    assert init_db(engine, metadata=metadata, migrations=migrations, now=NOW) == 2
    assert init_db(engine, metadata=metadata, migrations=migrations, now=NOW) == 2
    assert calls == [1]  # recorded in schema_version, so never applied again
    with engine.connect() as conn:
        assert conn.execute(text("SELECT id, label FROM things")).all() == [(7, None)]
        assert applied_versions(conn) == [1, 2]


def test_migration_helpers_are_idempotent(ready) -> None:
    with ready.begin() as conn:
        assert add_column_if_missing(conn, "feedback", "extra_note", "TEXT") is True
        assert add_column_if_missing(conn, "feedback", "extra_note", "TEXT") is False
        assert create_index_if_missing(conn, "ix_feedback_channel", "feedback", ["channel"]) is True
        assert create_index_if_missing(conn, "ix_feedback_channel", "feedback", ["channel"]) is False
    assert "ix_feedback_channel" in {ix["name"] for ix in inspect(ready).get_indexes("feedback")}


@pytest.mark.parametrize("versions", [(2, 1), (1, 1), (0, 1)])
def test_migrations_must_be_ordered_and_unique(engine, versions) -> None:
    migrations = tuple(Migration(v, f"m{v}", lambda conn: None) for v in versions)
    with pytest.raises(ValueError):
        init_db(engine, migrations=migrations, now=NOW)


# ------------------------------------------------------------------------------------------- schema-drift check
def test_dropping_a_column_makes_init_db_raise(ready) -> None:
    with ready.begin() as conn:
        conn.execute(text("ALTER TABLE players DROP COLUMN nickname"))
    with pytest.raises(RuntimeError, match=r"players\.nickname"):
        init_db(ready, now=NOW)
    with pytest.raises(SchemaDriftError):
        check_schema(ready, Base.metadata)


def test_omitted_column_in_an_existing_table_makes_init_db_raise(engine) -> None:
    with engine.begin() as conn:  # a `leases` table from an older deploy, without `holder`
        conn.execute(text("CREATE TABLE leases (name VARCHAR(64) PRIMARY KEY, expires_at DATETIME)"))
    with pytest.raises(RuntimeError) as excinfo:
        init_db(engine, now=NOW)
    assert "leases.holder" in str(excinfo.value)
    assert "players" not in str(excinfo.value)  # missing tables are created, not reported


def test_schema_drift_lists_missing_tables_and_columns(engine) -> None:
    metadata = MetaData()
    Table("alpha", metadata, Column("id", Integer, primary_key=True), Column("a", Integer))
    Table("beta", metadata, Column("id", Integer, primary_key=True))
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE alpha (id INTEGER PRIMARY KEY)"))
    assert schema_drift(engine, metadata) == ["alpha.a", "beta"]
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE alpha ADD COLUMN a INTEGER"))
    assert schema_drift(engine, metadata) == []


def test_app_refuses_to_boot_on_a_drifted_database(tmp_path: Path, clean_env, empty_changelog: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'drift.db').as_posix()}"
    eng = make_engine(url)
    init_db(eng, now=NOW)
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE questions DROP COLUMN band"))
    eng.dispose()
    settings = Settings(_env_file=None, database_url=url)
    with pytest.raises(RuntimeError, match=r"questions\.band"):
        with TestClient(create_app(settings, changelog_path=empty_changelog)):
            pass


def test_app_startup_runs_init_db(client: TestClient) -> None:
    assert client.app.state.schema_version == MIGRATIONS[-1].version
    assert "questions" in inspect(client.app.state.engine).get_table_names()


# ------------------------------------------------------------------------------------------------------ sessions
def test_session_scope_commits_or_rolls_back(ready) -> None:
    factory = make_session_factory(ready)
    with session_scope(factory) as session:
        session.add(AppKV(key="a", value=1))
    with pytest.raises(ZeroDivisionError):
        with session_scope(factory) as session:
            session.add(AppKV(key="b", value=2))
            session.flush()
            1 / 0
    with factory() as session:
        assert [kv.key for kv in session.scalars(select(AppKV))] == ["a"]


def test_in_memory_sqlite_is_shared_across_threads() -> None:
    eng = make_engine("sqlite://")
    init_db(eng, now=NOW)
    seen: list[bool] = []
    worker = threading.Thread(target=lambda: seen.append("questions" in inspect(eng).get_table_names()))
    worker.start()
    worker.join()
    assert seen == [True]
    eng.dispose()

"""T12 migration 4 (`webhook_events.message_id` + `attempts` + the unique (event_type, message_id) index) on a
database deployed before T12: applied once, keeps old rows, and the drift check passes afterwards."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import delete, inspect, text

from app.db import MIGRATIONS, init_db, make_engine, schema_version

LATEST = MIGRATIONS[-1].version  # later cards add migrations after 4


def test_migration_4_upgrades_a_t11_database_once(tmp_path) -> None:
    engine = make_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    now = datetime(2026, 12, 19, 16, tzinfo=UTC)
    assert init_db(engine, now=now) == LATEST
    with engine.begin() as conn:  # turn it back into the T11 schema (v3) with one stored event
        conn.execute(text('DROP INDEX "uq_webhook_events_type_message"'))
        conn.execute(text('ALTER TABLE webhook_events DROP COLUMN message_id'))
        conn.execute(text('ALTER TABLE webhook_events DROP COLUMN attempts'))
        conn.execute(delete(schema_version).where(schema_version.c.version >= 4))
        conn.execute(text("INSERT INTO webhook_events (created_at, webhook_id, event_type, received_at, status) "
                          "VALUES ('2026-12-19 15:00:00', 'evt-old', 'message.received', '2026-12-19 15:00:00', "
                          "'done')"))
    assert "message_id" not in {c["name"] for c in inspect(engine).get_columns("webhook_events")}
    assert init_db(engine, now=now) == LATEST
    assert init_db(engine, now=now) == LATEST  # idempotent
    columns = {c["name"] for c in inspect(engine).get_columns("webhook_events")}
    assert {"message_id", "attempts"} <= columns
    indexes = {ix["name"]: ix for ix in inspect(engine).get_indexes("webhook_events")}
    assert indexes["uq_webhook_events_type_message"]["unique"]
    with engine.connect() as conn:
        assert conn.execute(text("SELECT webhook_id, message_id, attempts FROM webhook_events")).all() == [
            ("evt-old", None, None)]
    engine.dispose()

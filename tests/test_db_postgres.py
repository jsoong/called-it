"""Postgres check of the T05 backbone (marked `live`; skipped unless `TEST_POSTGRES_URL` is set).

Run by hand against a scratch database, e.g. a local Postgres:
    TEST_POSTGRES_URL=postgresql://user:pw@localhost:5432/scratch python -m pytest -m live tests/test_db_postgres.py
Everything happens in a throwaway schema that is dropped afterwards; nothing else in the database is touched.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import Engine, create_engine, select, text

from app.db import init_db, make_session_factory, normalize_database_url, session_scope, try_acquire_lease
from app.models import JobRun

pytestmark = pytest.mark.live
T0 = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)


@pytest.fixture
def pg_engine() -> Iterator[Engine]:
    url = os.environ.get("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL not set")
    schema = "called_it_test_" + secrets.token_hex(4)
    admin = create_engine(normalize_database_url(url))
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    # A non-UTC session zone proves reads come back in UTC whatever the server's setting.
    options = f"-csearch_path={schema} -ctimezone=America/New_York"
    engine = create_engine(normalize_database_url(url), connect_args={"options": options})
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_postgres_init_twice_utc_round_trip_lease_and_drift(pg_engine: Engine) -> None:
    version = init_db(pg_engine, now=T0)
    assert init_db(pg_engine, now=T0) == version
    factory = make_session_factory(pg_engine)
    with session_scope(factory) as session:
        session.add(JobRun(job="x", started_at=datetime(2026, 12, 18, 9, 0, tzinfo=timezone(timedelta(hours=-5)))))
    with factory() as session:
        run = session.scalars(select(JobRun)).one()
    assert run.started_at == T0 and run.started_at.tzinfo == timezone.utc
    assert try_acquire_lease(pg_engine, "scheduler", "A", T0, timedelta(seconds=90)) is not None
    assert try_acquire_lease(pg_engine, "scheduler", "B", T0, timedelta(seconds=90)) is None
    with pg_engine.begin() as conn:
        conn.execute(text("ALTER TABLE players DROP COLUMN nickname"))
    with pytest.raises(RuntimeError, match=r"players\.nickname"):
        init_db(pg_engine, now=T0)

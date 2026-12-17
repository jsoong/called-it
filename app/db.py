"""Database engine and sessions (SPEC §2). SQLite locally and in tests; Postgres (psycopg 3) on Railway.

T05 adds `UTCDateTime`, the ORM models, migrations and the schema-drift check here.
"""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker


def normalize_database_url(url: str) -> str:
    """Point Postgres URLs at the psycopg 3 driver (`postgres://` and `postgresql://` → `postgresql+psycopg://`)."""
    url = url.strip()
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def make_engine(url: str) -> Engine:
    """Create the engine for `url`. SQLite gets `check_same_thread=False` so FastAPI's threadpool can share it."""
    url = normalize_database_url(url)
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Session factory bound to `engine` (no autoflush surprises; objects stay readable after commit)."""
    return sessionmaker(bind=engine, expire_on_commit=False)


def ping(engine: Engine) -> bool:
    """Run `SELECT 1` on the database; True when it answers 1. Raises if the database is unreachable."""
    with engine.connect() as conn:
        return conn.execute(text("SELECT 1")).scalar_one() == 1

"""FastAPI dependencies shared by routers."""

from __future__ import annotations

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy.orm import Session

from app.db import session_scope


def db_session(request: Request) -> Iterator[Session]:
    """A session for one request: committed when the handler returns, rolled back if it raises."""
    with session_scope(request.app.state.session_factory) as session:
        yield session

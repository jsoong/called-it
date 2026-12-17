"""T05 leader lease (SPEC §8.2): one holder wins, renewals, expiry takeover, release, concurrent claims."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db import init_db, lease_holder, make_engine, make_session_factory, release_lease, try_acquire_lease
from app.jobs.scheduler import LEADER_MARGIN, LEASE_NAME, LEASE_TTL, LeaderLease, make_holder_id
from app.models import Lease

T0 = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
TTL = timedelta(seconds=90)


@pytest.fixture
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{(tmp_path / 'lease.db').as_posix()}")
    init_db(eng, now=T0)
    yield eng
    eng.dispose()


def _row(engine) -> Lease:
    with make_session_factory(engine)() as session:
        return session.scalars(select(Lease).where(Lease.name == LEASE_NAME)).one()


def test_spec_constants() -> None:
    assert LEASE_NAME == "scheduler"
    assert LEASE_TTL == timedelta(seconds=90)
    assert timedelta(0) < LEADER_MARGIN < LEASE_TTL


def test_two_holders_one_wins(engine) -> None:
    assert try_acquire_lease(engine, LEASE_NAME, "A", T0, TTL) == T0 + TTL  # inserts the row
    assert try_acquire_lease(engine, LEASE_NAME, "B", T0 + timedelta(seconds=1), TTL) is None
    row = _row(engine)
    assert (row.holder, row.expires_at) == ("A", T0 + TTL)
    assert lease_holder(engine, LEASE_NAME, T0 + timedelta(seconds=1)) == "A"


def test_holder_renews_and_keeps_it(engine) -> None:
    try_acquire_lease(engine, LEASE_NAME, "A", T0, TTL)
    for step in (30, 60, 90, 120):  # heartbeats every 30 s keep pushing the expiry
        now = T0 + timedelta(seconds=step)
        assert try_acquire_lease(engine, LEASE_NAME, "A", now, TTL) == now + TTL
        assert try_acquire_lease(engine, LEASE_NAME, "B", now + timedelta(seconds=1), TTL) is None
    assert _row(engine).expires_at == T0 + timedelta(seconds=210)


def test_expiry_takeover(engine) -> None:
    try_acquire_lease(engine, LEASE_NAME, "A", T0, TTL)  # A dies after this heartbeat
    assert try_acquire_lease(engine, LEASE_NAME, "B", T0 + TTL, TTL) is None  # not yet: expires_at < now is strict
    later = T0 + TTL + timedelta(seconds=1)
    assert try_acquire_lease(engine, LEASE_NAME, "B", later, TTL) == later + TTL
    assert _row(engine).holder == "B"
    assert try_acquire_lease(engine, LEASE_NAME, "A", later + timedelta(seconds=5), TTL) is None  # A came back late
    assert lease_holder(engine, LEASE_NAME, later) == "B"


def test_release_hands_over_immediately(engine) -> None:
    try_acquire_lease(engine, LEASE_NAME, "A", T0, TTL)
    assert release_lease(engine, LEASE_NAME, "B", T0) is False  # only the holder can release
    assert release_lease(engine, LEASE_NAME, "A", T0) is True
    assert lease_holder(engine, LEASE_NAME, T0) is None
    assert try_acquire_lease(engine, LEASE_NAME, "B", T0, TTL) == T0 + TTL


def test_lease_names_are_independent(engine) -> None:
    assert try_acquire_lease(engine, "scheduler", "A", T0, TTL) is not None
    assert try_acquire_lease(engine, "other", "B", T0, TTL) is not None
    assert lease_holder(engine, "missing", T0) is None


def test_concurrent_first_claims_have_exactly_one_winner(engine) -> None:
    contenders = 8
    barrier = threading.Barrier(contenders)
    results: dict[str, datetime | None] = {}

    def claim(holder: str) -> None:
        barrier.wait()
        results[holder] = try_acquire_lease(engine, LEASE_NAME, holder, T0, TTL)

    threads = [threading.Thread(target=claim, args=(f"P{i}",)) for i in range(contenders)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    winners = [holder for holder, expiry in results.items() if expiry is not None]
    assert len(results) == contenders
    assert len(winners) == 1
    assert _row(engine).holder == winners[0]


def test_leader_lease_object_tracks_leadership(engine) -> None:
    a = LeaderLease(engine, "A")
    b = LeaderLease(engine, "B")
    assert a.heartbeat(T0) is True and a.is_leader(T0)
    assert b.heartbeat(T0) is False and not b.is_leader(T0)
    # A stops acting as leader `margin` before its lease runs out, even before anyone else could take over.
    assert a.is_leader(T0 + TTL - LEADER_MARGIN - timedelta(seconds=1))
    assert not a.is_leader(T0 + TTL - LEADER_MARGIN)
    # A is gone; B takes over after expiry and A, back late, can't claim it.
    later = T0 + TTL + timedelta(seconds=1)
    assert b.heartbeat(later) is True and b.is_leader(later)
    assert a.heartbeat(later) is False and not a.is_leader(later)


def test_failed_heartbeat_keeps_known_expiry(engine, tmp_path: Path) -> None:
    lease = LeaderLease(engine, "A")
    assert lease.heartbeat(T0)
    lease.engine = make_engine(f"sqlite:///{(tmp_path / 'missing-dir' / 'x.db').as_posix()}")
    with pytest.raises(Exception):
        lease.heartbeat(T0 + timedelta(seconds=30))  # DB unreachable: the error surfaces to the job wrapper
    assert lease.expires_at == T0 + TTL
    assert lease.is_leader(T0 + timedelta(seconds=30))  # still ours until the known expiry (minus margin)
    assert not lease.is_leader(T0 + TTL - LEADER_MARGIN)
    lease.release(T0 + timedelta(seconds=31))  # never raises, even with the DB gone
    assert lease.expires_at is None and not lease.is_leader(T0 + timedelta(seconds=31))


def test_leader_lease_release_lets_the_next_process_in(engine) -> None:
    a, b = LeaderLease(engine, "A"), LeaderLease(engine, "B")
    a.heartbeat(T0)
    a.release(T0 + timedelta(seconds=5))
    assert not a.is_leader(T0 + timedelta(seconds=5))
    assert b.heartbeat(T0 + timedelta(seconds=6)) is True


def test_margin_must_be_shorter_than_ttl(engine) -> None:
    with pytest.raises(ValueError):
        LeaderLease(engine, "A", ttl=timedelta(seconds=10), margin=timedelta(seconds=10))


def test_holder_ids_are_unique_per_process_instance() -> None:
    first, second = make_holder_id(), make_holder_id()
    assert first != second
    assert len(first) <= 128 and first.count(":") >= 2

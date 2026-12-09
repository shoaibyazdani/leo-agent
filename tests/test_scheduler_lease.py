"""Single-instance scheduler lease: acquire, refuse, renew, take over, release."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.events import EventBus
from leo.schedules.clock import FrozenClock
from leo.schedules.lease import (
    LEASE_KEY,
    SchedulerLease,
    SchedulerLeaseHeld,
)
from leo.tasks import DurableTaskEngine, Scheduler

START = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
async def env(tmp_path):
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    clock = FrozenClock(START)
    settings = Settings()
    events = EventBus()
    engine = DurableTaskEngine(settings, events)
    return SimpleNamespace(
        settings=settings, events=events, engine=engine, clock=clock
    )


def _lease(clock: FrozenClock, owner: str, ttl: float = 30.0) -> SchedulerLease:
    return SchedulerLease(clock=clock, owner=owner, ttl_seconds=ttl)


async def test_acquire_writes_owner_and_expiry(env):
    lease = _lease(env.clock, "host-a:1:boot1")
    record = await lease.acquire()
    assert record.owner == "host-a:1:boot1"
    assert record.expires_at == START.timestamp() + 30.0

    stored = await lease.read()
    assert stored is not None and stored.owner == "host-a:1:boot1"

    status = await lease.status()
    assert status["held"] is True
    assert status["held_by_me"] is True
    assert status["stale"] is False


async def test_second_instance_is_refused(env):
    first = _lease(env.clock, "host-a:1:boot1")
    await first.acquire()

    second = _lease(env.clock, "host-b:2:boot2")
    with pytest.raises(SchedulerLeaseHeld) as excinfo:
        await second.acquire()
    assert "host-a:1:boot1" in str(excinfo.value)
    # The refusal must not have clobbered the holder's row.
    stored = await second.read()
    assert stored is not None and stored.owner == "host-a:1:boot1"


async def test_heartbeat_renewal_extends_expiry(env):
    lease = _lease(env.clock, "host-a:1:boot1")
    await lease.acquire()
    first_expiry = (await lease.read()).expires_at  # type: ignore[union-attr]

    env.clock.advance(seconds=20)
    assert await lease.renew() is True
    renewed = await lease.read()
    assert renewed is not None
    assert renewed.expires_at == env.clock.now().timestamp() + 30.0
    assert renewed.expires_at > first_expiry

    # A non-owner (or a released row) cannot renew someone else's lease.
    other = _lease(env.clock, "host-b:2:boot2")
    assert await other.renew() is False


async def test_stale_lease_is_taken_over_after_ttl(env):
    crashed = _lease(env.clock, "host-a:1:boot1")
    await crashed.acquire()  # ... then the process dies without releasing

    env.clock.advance(seconds=29)
    with pytest.raises(SchedulerLeaseHeld):
        await _lease(env.clock, "host-b:2:boot2").acquire()

    env.clock.advance(seconds=2)  # past the 30s TTL
    takeover = _lease(env.clock, "host-b:2:boot2")
    record = await takeover.acquire()
    assert record.owner == "host-b:2:boot2"
    stored = await takeover.read()
    assert stored is not None and stored.owner == "host-b:2:boot2"


async def test_release_frees_the_lease(env):
    lease = _lease(env.clock, "host-a:1:boot1")
    await lease.acquire()
    assert await lease.release() is True
    assert await lease.read() is None

    # Another instance may now acquire immediately, with no TTL wait.
    other = _lease(env.clock, "host-b:2:boot2")
    assert (await other.acquire()).owner == "host-b:2:boot2"


async def test_release_never_erases_a_takeover(env):
    old = _lease(env.clock, "host-a:1:boot1")
    await old.acquire()
    env.clock.advance(seconds=31)
    await _lease(env.clock, "host-b:2:boot2").acquire()

    # The old holder wakes up and tries to release: it no longer owns the row.
    assert await old.release() is False
    stored = await old.read()
    assert stored is not None and stored.owner == "host-b:2:boot2"


async def test_expired_owner_cannot_fire(env):
    lease = _lease(env.clock, "host-a:1:boot1")
    await lease.acquire()
    env.clock.advance(seconds=31)  # holder stalled past its TTL
    assert await lease.ensure_held() is False


async def test_no_double_fire_of_a_due_job(env):
    """One due job across a takeover: exactly one task is created."""
    first = Scheduler(
        env.engine, env.settings, env.events, clock=env.clock,
        lease=_lease(env.clock, "host-a:1:boot1"),
    )
    second = Scheduler(
        env.engine, env.settings, env.events, clock=env.clock,
        lease=_lease(env.clock, "host-b:2:boot2"),
    )
    await first.start_lease()
    # While the first holds the lease, the second cannot start at all.
    with pytest.raises(SchedulerLeaseHeld):
        await second.start_lease()

    await first.register_interval("ops", 60, "write report")
    await db.execute(
        "UPDATE schedules SET next_run_at=? WHERE name=?",
        (START.isoformat(), "ops"),
    )
    # The first scheduler stalls past its TTL: it no longer owns the lease,
    # so it must fire nothing even though the job is due.
    env.clock.advance(seconds=31)
    assert await first.tick(now=START + timedelta(seconds=31)) == []
    assert await db.fetchall("SELECT id FROM tasks") == []

    # The second takes over the stale lease and fires the due job exactly once.
    await second.start_lease()
    fired = await second.tick(now=START + timedelta(seconds=31))
    assert len(fired) == 1
    assert len(await db.fetchall("SELECT id FROM tasks")) == 1

    await first.stop_lease()
    await second.stop_lease()


async def test_tick_after_lease_loss_fires_nothing(env):
    scheduler = Scheduler(
        env.engine, env.settings, env.events, clock=env.clock,
        lease=_lease(env.clock, "host-a:1:boot1"),
    )
    await scheduler.start_lease()
    await scheduler.register_interval("ops", 60, "write report")
    await db.execute(
        "UPDATE schedules SET next_run_at=? WHERE name=?",
        (START.isoformat(), "ops"),
    )
    # Simulate a long stall: the lease expired under this instance.
    env.clock.advance(seconds=31)
    assert await scheduler.tick(now=START + timedelta(seconds=31)) == []
    assert await db.fetchall("SELECT id FROM tasks") == []
    await scheduler.stop_lease()


async def test_status_reports_stale_lease(env):
    lease = _lease(env.clock, "host-a:1:boot1")
    await lease.acquire()
    env.clock.advance(seconds=31)
    status = await lease.status()
    assert status["held"] is False
    assert status["stale"] is True
    assert status["owner"] == "host-a:1:boot1"


async def test_lease_row_lives_in_kv(env):
    await _lease(env.clock, "host-a:1:boot1").acquire()
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (LEASE_KEY,))
    assert row is not None

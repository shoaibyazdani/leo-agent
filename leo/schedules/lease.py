"""A database-backed single-instance lease for the scheduler.

The scheduler fires jobs from durable rows. Two schedulers pointed at the same
SQLite database would both see the same due row; the occurrence claim in
``Scheduler._claim_occurrence`` makes that fire once, but two loops still race
for every occurrence and double the work, and a second loop can adopt the
other's in-flight tasks. This module makes the second loop refuse to run.

The lease is one ``kv`` row (``scheduler.lease``) holding the owner identity,
the last heartbeat and a numeric UTC expiry epoch. Acquisition runs in the
normal ``BEGIN IMMEDIATE`` transaction, so two processes cannot both win. The
holder renews the expiry while it runs; a crashed holder stops renewing and
its lease becomes reclaimable after a bounded TTL instead of blocking forever.

This is a single-database guard, not a cluster membership service: it assumes
every scheduler shares the same database file and roughly the same wall clock
(SQLite itself is a single-host database). The owner id is
``host:pid:boot:nonce``: the boot id separates a reused pid across reboots and
the per-process nonce separates two processes that share a pid namespace.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import db
from .clock import Clock, SystemClock

LEASE_KEY = "scheduler.lease"
DEFAULT_LEASE_TTL_SECONDS = 30.0
# Renew comfortably before expiry: three heartbeats fit in one TTL.
HEARTBEAT_FRACTION = 3.0
# A stored expiry further out than this is treated as a clock jump/corruption,
# not as a live lease: honouring it could lock scheduling out for ages.
MAX_FUTURE_EXPIRY_SECONDS = 3600.0
# Renew once less than this fraction of the TTL remains (half, not every tick).
RENEW_BELOW_FRACTION = 0.5

# Unique per process: a pid alone can repeat inside a shared pid namespace.
_PROCESS_NONCE = secrets.token_hex(4)


def _boot_id() -> str:
    """A stable id for the current boot, best effort and dependency-free.

    Linux exposes a real boot id. Elsewhere the wall/monotonic offset is an
    excellent proxy: it is constant during one boot (both clocks advance
    together) and changes across a reboot. An empty value is still safe
    because the hostname and pid remain in the owner id.
    """
    try:
        text = Path("/proc/sys/kernel/random/boot_id").read_text(
            encoding="utf-8"
        ).strip()
        if text:
            return text
    except OSError:
        pass
    try:
        return str(int(time.time() - time.monotonic()))
    except (OverflowError, OSError):  # pragma: no cover - defensive
        return ""


def owner_id() -> str:
    """The identity written into the lease: host, pid, boot id and nonce.

    The nonce keeps two processes with the same pid (containers sharing a pid
    namespace) from being mistaken for one another.
    """
    host = ""
    try:
        host = socket.gethostname()
    except OSError:  # pragma: no cover - defensive
        host = "unknown"
    return f"{host}:{os.getpid()}:{_boot_id()}:{_PROCESS_NONCE}"


@dataclass(frozen=True)
class LeaseRecord:
    """One decoded lease row."""

    owner: str
    acquired_at: str
    heartbeat_at: str
    expires_at: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "acquired_at": self.acquired_at,
            "heartbeat_at": self.heartbeat_at,
            "expires_at": self.expires_at,
        }


def _parse_record(value: Any) -> LeaseRecord | None:
    """Decode a stored lease, or None when it is missing/malformed."""
    try:
        data = json.loads(value or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    owner = str(data.get("owner") or "")
    if not owner:
        return None
    try:
        expires_at = float(data.get("expires_at"))
    except (TypeError, ValueError):
        return None
    return LeaseRecord(
        owner=owner,
        acquired_at=str(data.get("acquired_at") or ""),
        heartbeat_at=str(data.get("heartbeat_at") or ""),
        expires_at=expires_at,
    )


class SchedulerLeaseHeld(RuntimeError):
    """Another live scheduler owns this database's lease."""

    def __init__(
        self, owner: str, expires_at: float, *, ttl_seconds: float, now: float
    ) -> None:
        self.owner = owner
        self.expires_at = expires_at
        self.ttl_seconds = ttl_seconds
        remaining = max(0.0, expires_at - now)
        super().__init__(
            f"another scheduler is already running on this database "
            f"({owner}); its lease expires in {remaining:.0f}s. "
            "Run one scheduler per database."
        )


class SchedulerLease:
    """Acquire, renew, inspect and release the one scheduler lease."""

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        owner: str | None = None,
        ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> None:
        self.clock = clock or SystemClock()
        self.owner = owner or owner_id()
        self.ttl_seconds = max(float(ttl_seconds), 1.0)
        self._heartbeat: asyncio.Task[None] | None = None
        self._lost = False

    # -- time helpers ---------------------------------------------------
    def _now(self) -> datetime:
        moment = self.clock.now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)

    def _epoch(self) -> float:
        return self._now().timestamp()

    @property
    def heartbeat_interval(self) -> float:
        return self.ttl_seconds / HEARTBEAT_FRACTION

    # -- durable operations --------------------------------------------
    async def read(self) -> LeaseRecord | None:
        row = await db.fetchone("SELECT value FROM kv WHERE key=?", (LEASE_KEY,))
        return _parse_record(row["value"]) if row is not None else None

    async def acquire(self) -> LeaseRecord:
        """Take the lease, or raise :class:`SchedulerLeaseHeld` if it is live.

        The read and the write share one immediate transaction, so two
        processes racing for the same empty/stale lease cannot both win.
        """
        now = self._epoch()
        moment = self._now().isoformat()
        record = LeaseRecord(
            owner=self.owner,
            acquired_at=moment,
            heartbeat_at=moment,
            expires_at=now + self.ttl_seconds,
        )
        async with db.transaction():
            row = await db.fetchone("SELECT value FROM kv WHERE key=?", (LEASE_KEY,))
            current = _parse_record(row["value"]) if row is not None else None
            if (
                current is not None
                and current.owner != self.owner
                and now < current.expires_at <= now + MAX_FUTURE_EXPIRY_SECONDS
            ):
                raise SchedulerLeaseHeld(
                    current.owner,
                    current.expires_at,
                    ttl_seconds=self.ttl_seconds,
                    now=now,
                )
            await db.execute(
                "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (LEASE_KEY, json.dumps(record.as_dict(), sort_keys=True), moment),
            )
        self._lost = False
        return record

    async def renew(self) -> bool:
        """Extend our lease; False when we no longer own it."""
        now = self._epoch()
        moment = self._now().isoformat()
        cursor = await db.execute(
            "UPDATE kv SET value=json_set(value,'$.expires_at',?,'$.heartbeat_at',?), "
            "updated_at=? WHERE key=? AND json_valid(value) "
            "AND json_extract(value,'$.owner')=?",
            (now + self.ttl_seconds, moment, moment, LEASE_KEY, self.owner),
        )
        return int(getattr(cursor, "rowcount", 0) or 0) >= 1

    async def ensure_held(self) -> bool:
        """Whether we may fire now, renewing only when the lease is getting old.

        The check is read-only unless less than half the TTL remains, so a
        once-a-second tick does not write the lease row every second; the
        background heartbeat is what normally keeps it fresh.

        A lease that expired under us (a long stall, or a frozen process) is
        *not* renewed: another scheduler may already have taken it over, and
        firing would double-run its jobs.
        """
        current = await self.read()
        if current is None or current.owner != self.owner:
            return False
        remaining = current.expires_at - self._epoch()
        if remaining <= 0:
            self._lost = True
            return False
        if remaining >= self.ttl_seconds * RENEW_BELOW_FRACTION:
            return True
        return await self.renew()

    async def release(self) -> bool:
        """Drop the lease if we still own it (a takeover is never erased)."""
        cursor = await db.execute(
            "DELETE FROM kv WHERE key=? AND json_valid(value) "
            "AND json_extract(value,'$.owner')=?",
            (LEASE_KEY, self.owner),
        )
        self._lost = False
        return int(getattr(cursor, "rowcount", 0) or 0) >= 1

    async def status(self) -> dict[str, Any]:
        """Operator-facing snapshot of the lease, honest about absence."""
        current = await self.read()
        now = self._epoch()
        if current is None:
            return {
                "key": LEASE_KEY,
                "held": False,
                "stale": False,
                "owner": None,
                "held_by_me": False,
                "ttl_seconds": self.ttl_seconds,
                "expires_at": None,
                "expires_in_seconds": None,
                "heartbeat_at": None,
                "acquired_at": None,
            }
        stale = current.expires_at <= now
        return {
            "key": LEASE_KEY,
            "held": not stale,
            "stale": stale,
            "owner": current.owner,
            "held_by_me": current.owner == self.owner,
            "ttl_seconds": self.ttl_seconds,
            "expires_at": datetime.fromtimestamp(
                current.expires_at, tz=timezone.utc
            ).isoformat(),
            "expires_in_seconds": max(0.0, current.expires_at - now),
            "heartbeat_at": current.heartbeat_at,
            "acquired_at": current.acquired_at,
        }

    # -- lifecycle ------------------------------------------------------
    async def start(self) -> LeaseRecord:
        """Acquire and begin heartbeating in the background."""
        record = await self.acquire()
        self._heartbeat = asyncio.create_task(
            self._heartbeat_loop(), name="leo-scheduler-lease"
        )
        return record

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_interval)
            try:
                if not await self.renew():
                    self._lost = True
                    return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a transient DB error retries
                continue

    async def stop(self) -> None:
        """Stop heartbeating and release the lease on clean shutdown."""
        heartbeat, self._heartbeat = self._heartbeat, None
        if heartbeat is not None:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await heartbeat
        with suppress(Exception):
            await self.release()


__all__ = [
    "DEFAULT_LEASE_TTL_SECONDS",
    "LEASE_KEY",
    "LeaseRecord",
    "SchedulerLease",
    "SchedulerLeaseHeld",
    "owner_id",
]

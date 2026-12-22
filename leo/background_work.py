"""Durable background-work records and restart recovery (issue #416).

Background processes (#412) and async delegations (#414) wake the
originating chat on completion, but their tracking used to live only in
memory: a LEO restart mid-run lost the watcher and the delivery intent,
and the user heard silence. Every spawn now writes one durable row here
first. On startup a recovery pass reconciles each undelivered row:

* a process whose wrapper recorded a real exit code delivers that code
  and its durable log tail;
* a process whose wrapper is verifiably still alive (pid + start-time +
  cmdline digest, so a reused pid is never claimed) is reattached and
  watched to exit;
* anything else is reported interrupted, honestly, exactly once.

Delivery is claimed atomically (``delivery_state`` pending -> claimed ->
delivered) so two boots sharing one database, or two restarts in a row,
cannot deliver twice. A claim abandoned by a crash becomes reclaimable
after :data:`CLAIM_STALE_SECONDS`; the gateway idempotency key is the
second line of defence for that window.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from typing import Any

from . import db
from .logging import get_logger

_LOG = get_logger("background_work")

CLAIM_STALE_SECONDS = 600.0
TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "exited", "interrupted"}
)

_TABLE = """
CREATE TABLE IF NOT EXISTS background_work (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT '{}', summary TEXT NOT NULL DEFAULT '',
  payload TEXT NOT NULL DEFAULT '{}',
  pid INTEGER, pgid INTEGER, proc_start TEXT, cmdline_digest TEXT,
  log_path TEXT, exit_path TEXT, exit_code INTEGER,
  delivery_state TEXT NOT NULL DEFAULT 'pending',
  claimed_at REAL, delivered_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
)
"""
_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_background_work_delivery "
    "ON background_work(delivery_state, created_at)"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def ensure_table() -> None:
    await db.execute(_TABLE)
    await db.execute(_INDEX)


def proc_identity(pid: int) -> tuple[str, str] | None:
    """(start-time ticks, cmdline digest) for a live pid, else None.

    Start time + cmdline together distinguish the spawned wrapper from a
    foreign process that later reused its pid after a reboot.
    """
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as fh:
            stat = fh.read()
        # comm may contain spaces/parens; fields after the last ')' are
        # state, ppid, ... starttime is field 22 overall, index 19 here.
        rest = stat.rsplit(b")", 1)[1].split()
        start_ticks = rest[19].decode()
        with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
            cmdline = fh.read()
    except (OSError, IndexError, ValueError):
        return None
    if not cmdline:
        return None
    return start_ticks, hashlib.sha256(cmdline).hexdigest()


def identity_matches(row: Any) -> bool:
    pid = row["pid"]
    if not pid:
        return False
    identity = proc_identity(int(pid))
    if identity is None:
        return False
    return (
        identity[0] == str(row["proc_start"] or "")
        and identity[1] == str(row["cmdline_digest"] or "")
    )


async def record_start(
    *, work_id: str, kind: str, origin: dict[str, Any], summary: str,
    payload: dict[str, Any] | None = None, pid: int | None = None,
    pgid: int | None = None, log_path: str = "", exit_path: str = "",
) -> bool:
    """Persist one spawn. Best effort: False means tracking is in-memory."""
    identity = proc_identity(pid) if pid else None
    try:
        await ensure_table()
        await db.execute(
            "INSERT OR REPLACE INTO background_work"
            "(id, kind, status, origin, summary, payload, pid, pgid,"
            " proc_start, cmdline_digest, log_path, exit_path,"
            " delivery_state, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?)",
            (
                work_id, kind, "running", json.dumps(origin or {}),
                summary[:2000], json.dumps(payload or {}, default=str),
                pid, pgid,
                identity[0] if identity else None,
                identity[1] if identity else None,
                log_path or None, exit_path or None, _now(), _now(),
            ),
        )
        return True
    except Exception as exc:  # noqa: BLE001 - spawn must not fail on tracking
        _LOG.warning("background work record failed",
                     extra={"work_id": work_id, "error": type(exc).__name__})
        return False


async def record_terminal(
    work_id: str, status: str, payload: dict[str, Any] | None = None,
    exit_code: int | None = None,
) -> None:
    """Mark a row terminal (before delivery) with its completion payload."""
    try:
        await ensure_table()
        await db.execute(
            "UPDATE background_work SET status=?, payload=?, exit_code=?,"
            " updated_at=? WHERE id=? AND status='running'",
            (status, json.dumps(payload or {}, default=str), exit_code,
             _now(), work_id),
        )
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("background work terminal record failed",
                     extra={"work_id": work_id, "error": type(exc).__name__})


async def claim_delivery(work_id: str) -> bool:
    """Atomically claim the one delivery. No row = legacy caller, allow."""
    try:
        await ensure_table()
        row = await db.fetchone(
            "SELECT delivery_state, claimed_at FROM background_work WHERE id=?",
            (work_id,),
        )
        if row is None:
            return True
        if row["delivery_state"] == "delivered":
            return False
        now = time.time()
        cursor = await db.execute(
            "UPDATE background_work SET delivery_state='claimed', claimed_at=?,"
            " updated_at=? WHERE id=? AND (delivery_state='pending'"
            " OR (delivery_state='claimed' AND claimed_at<?))",
            (now, _now(), work_id, now - CLAIM_STALE_SECONDS),
        )
        return cursor.rowcount == 1
    except Exception as exc:  # noqa: BLE001 - delivery beats bookkeeping
        _LOG.warning("background delivery claim failed",
                     extra={"work_id": work_id, "error": type(exc).__name__})
        return True


async def finish_delivery(work_id: str, success: bool) -> None:
    try:
        await ensure_table()
        if success:
            await db.execute(
                "UPDATE background_work SET delivery_state='delivered',"
                " delivered_at=?, updated_at=? WHERE id=?",
                (_now(), _now(), work_id),
            )
        else:
            await db.execute(
                "UPDATE background_work SET delivery_state='pending',"
                " claimed_at=NULL, updated_at=? WHERE id=?"
                " AND delivery_state='claimed'",
                (_now(), work_id),
            )
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("background delivery finish failed",
                     extra={"work_id": work_id, "error": type(exc).__name__})


async def deliver_once(work_id: str, handler: Any, payload: dict[str, Any]) -> bool:
    """Claim, deliver, mark. Returns True when this caller delivered."""
    if not await claim_delivery(work_id):
        return False
    try:
        await handler(payload)
    except BaseException:
        await finish_delivery(work_id, False)
        raise
    await finish_delivery(work_id, True)
    return True


async def undelivered() -> list[Any]:
    await ensure_table()
    return await db.fetchall(
        "SELECT * FROM background_work WHERE delivery_state!='delivered'"
        " ORDER BY created_at"
    )


async def get(work_id: str) -> Any:
    await ensure_table()
    return await db.fetchone(
        "SELECT * FROM background_work WHERE id=?", (work_id,)
    )


async def list_work(limit: int = 50) -> list[dict[str, Any]]:
    """User-visible running/interrupted/recent background work."""
    try:
        await ensure_table()
        rows = await db.fetchall(
            "SELECT id, kind, status, summary, exit_code, delivery_state,"
            " created_at, updated_at FROM background_work"
            " ORDER BY created_at DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        )
    except Exception:  # noqa: BLE001
        return []
    return [dict(row) for row in rows]


def row_payload(row: Any) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    return payload if isinstance(payload, dict) else {}


def row_origin(row: Any) -> dict[str, Any]:
    try:
        origin = json.loads(row["origin"] or "{}")
    except (TypeError, ValueError):
        origin = {}
    return origin if isinstance(origin, dict) else {}


def read_exit_code(exit_path: str | None) -> int | None:
    if not exit_path:
        return None
    try:
        with open(exit_path, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def read_log_tail(log_path: str | None, chars: int = 4000) -> str:
    if not log_path:
        return ""
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "rb") as fh:
            fh.seek(max(0, size - chars * 4))
            return fh.read().decode("utf-8", errors="replace")[-chars:]
    except OSError:
        return ""

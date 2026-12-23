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
after :data:`CLAIM_STALE_SECONDS`; a live claim is heartbeated while its
handler runs so a long wake turn is not reclaimed underneath itself, and
the gateway idempotency key is the second line of defence for that
window. If the tracking database itself fails during a claim, delivery
proceeds anyway (at-least-once in that degraded case) rather than
dropping the completion silently.

Process identity is portable: Linux reads ``/proc``, macOS reads ``ps``
start-time + command, Windows reads process creation time + image path.
Where identity cannot be verified but the wrapper is still alive, the
row is *not* consumed as interrupted: recovery polls the durable exit
file until the real exit (or verified death) instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any

from . import db
from .logging import get_logger

_LOG = get_logger("background_work")

CLAIM_STALE_SECONDS = 600.0
# Delivered rows and their log/exit files are pruned after this long.
RETENTION_SECONDS = 7 * 24 * 3600.0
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
    """(start-time, cmdline/image digest) for a live pid, else None.

    Start time + command together distinguish the spawned wrapper from a
    foreign process that later reused its pid after a reboot. Portable:
    Linux ``/proc``, macOS ``ps``, Windows process creation time + image
    path (the wrapper command line is not readable there without
    undocumented APIs, but creation time alone makes pid reuse
    distinguishable). None means "cannot tell", never "dead".
    """
    pid = int(pid)
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                stat = fh.read()
            # comm may contain spaces/parens; fields after the last ')'
            # are state, ppid, ... starttime is field 22, index 19 here.
            rest = stat.rsplit(b")", 1)[1].split()
            start_ticks = rest[19].decode()
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmdline = fh.read()
        except (OSError, IndexError, ValueError):
            return None
        if not cmdline:
            return None
        return start_ticks, hashlib.sha256(cmdline).hexdigest()
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["ps", "-ww", "-p", str(pid), "-o", "lstart=", "-o", "command="],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
        # lstart is five fields ("Mon Dec 22 23:00:00 2026"); the rest
        # is the full command line, which embeds the unique log path.
        parts = out.split(None, 5)
        if len(parts) < 6:
            return None
        return " ".join(parts[:5]), hashlib.sha256(
            parts[5].encode()).hexdigest()
    if sys.platform == "win32":
        return _windows_identity(pid)
    return None


def _windows_identity(pid: int) -> tuple[str, str] | None:
    """Creation FILETIME + image path digest via Win32, else None."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        process_query_limited = 0x1000
        handle = kernel32.OpenProcess(process_query_limited, False, pid)
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_time = wintypes.FILETIME()
            kernel_time = wintypes.FILETIME()
            user_time = wintypes.FILETIME()
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_time),
                ctypes.byref(kernel_time), ctypes.byref(user_time),
            ):
                return None
            start = str((creation.dwHighDateTime << 32)
                        | creation.dwLowDateTime)
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            image = ""
            if kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            ):
                image = buffer.value
            return start, hashlib.sha256(image.encode()).hexdigest()
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - identity is best effort off Linux
        return None


def pid_alive(pid: int | None) -> bool | None:
    """True/False when liveness is known, None when it cannot be told."""
    if not pid:
        return None
    pid = int(pid)
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                # ERROR_INVALID_PARAMETER (87) = no such process;
                # ERROR_ACCESS_DENIED (5) = exists but not ours to query.
                return kernel32.GetLastError() == 5
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(
                    handle, ctypes.byref(exit_code)
                ):
                    return exit_code.value == 259  # STILL_ACTIVE
                return None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _row_value(row: Any, key: str) -> Any:
    try:
        return row[key]
    except Exception:  # noqa: BLE001 - dict or sqlite Row
        return None


def resolve_spawn(row: Any) -> dict[str, Any]:
    """Row as a dict, with pid/pgid filled from the wrapper started file.

    The durable row is persisted before spawn and the pid attached after
    (``update_spawn``); a LEO death — or a failed update — in between
    leaves a pid-less row for a live wrapper. The wrapper writes its own
    pid (and the child's) to ``<exit_path>.started`` once the child
    exists, so recovery, status and stop all resolve the pid from there
    instead of reporting a live process as gone. The wrapper leads its
    own process group, so pgid defaults to the wrapper pid.
    """
    try:
        snapshot = dict(row)
    except (TypeError, ValueError):
        snapshot = {}
    if not snapshot.get("pid") and snapshot.get("exit_path"):
        try:
            with open(f"{snapshot['exit_path']}.started",
                      encoding="utf-8") as fh:
                snapshot["pid"] = int(fh.read().split()[0])
        except (OSError, ValueError, IndexError):
            pass
        else:
            snapshot.setdefault("pgid", snapshot["pid"])
            if not snapshot.get("pgid"):
                snapshot["pgid"] = snapshot["pid"]
    return snapshot


def _proc_cmdline(pid: int) -> str | None:
    """Live command line where the platform exposes it, else None."""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
                raw = fh.read()
        except OSError:
            return None
        return raw.replace(b"\0", b" ").decode("utf-8", errors="replace")
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["ps", "-ww", "-p", str(int(pid)), "-o", "command="],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
        return out or None
    return None


def identity_state(row: Any) -> str:
    """``match`` / ``mismatch`` / ``dead`` / ``unknown`` for a durable row.

    Only ``match`` may be reattached as ours and only
    ``mismatch``/``dead`` may be reported interrupted. ``unknown`` (live
    pid, identity unverifiable on this platform or unrecorded) must not
    consume the one delivery: the exit file is polled instead. A row
    whose pid came from the wrapper started file (no recorded identity)
    still matches when the live command line names this row's unique
    exit path — a reused pid cannot carry that.
    """
    pid = _row_value(row, "pid")
    if not pid:
        return "dead"
    identity = proc_identity(int(pid))
    recorded_start = str(_row_value(row, "proc_start") or "")
    recorded_digest = str(_row_value(row, "cmdline_digest") or "")
    if identity is not None and recorded_start and recorded_digest:
        if identity[0] == recorded_start and identity[1] == recorded_digest:
            return "match"
        return "mismatch"
    alive = pid_alive(int(pid))
    if alive is False:
        return "dead"
    exit_path = str(_row_value(row, "exit_path") or "")
    if exit_path:
        cmdline = _proc_cmdline(int(pid))
        if cmdline and exit_path in cmdline:
            return "match"
    return "unknown"


def identity_matches(row: Any) -> bool:
    return identity_state(row) == "match"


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


async def update_spawn(
    work_id: str, *, pid: int, pgid: int | None = None,
) -> bool:
    """Attach pid/pgid/identity to a row persisted before spawn."""
    identity = proc_identity(pid)
    try:
        await ensure_table()
        cursor = await db.execute(
            "UPDATE background_work SET pid=?, pgid=?, proc_start=?,"
            " cmdline_digest=?, updated_at=? WHERE id=?",
            (pid, pgid, identity[0] if identity else None,
             identity[1] if identity else None, _now(), work_id),
        )
        return cursor.rowcount == 1
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("background work spawn update failed",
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


async def _heartbeat_claim(work_id: str) -> None:
    """Keep a live claim fresh so a long wake turn is not reclaimed."""
    interval = max(0.05, min(60.0, CLAIM_STALE_SECONDS / 3))
    while True:
        await asyncio.sleep(interval)
        try:
            await db.execute(
                "UPDATE background_work SET claimed_at=?, updated_at=?"
                " WHERE id=? AND delivery_state='claimed'",
                (time.time(), _now(), work_id),
            )
        except Exception:  # noqa: BLE001 - claim staleness is the fallback
            pass


async def deliver_once(work_id: str, handler: Any, payload: dict[str, Any]) -> bool:
    """Claim, deliver, mark. Returns True when this caller delivered."""
    if not await claim_delivery(work_id):
        return False
    heartbeat = asyncio.create_task(_heartbeat_claim(work_id))
    try:
        await handler(payload)
    except BaseException:
        heartbeat.cancel()
        await finish_delivery(work_id, False)
        raise
    heartbeat.cancel()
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


async def prune_delivered(
    *, retention_seconds: float = RETENTION_SECONDS,
) -> int:
    """Drop delivered rows past retention, with their log/exit files.

    Undelivered rows are never pruned: they still owe the user a
    completion. Returns rows removed.
    """
    try:
        await ensure_table()
        cutoff = datetime.fromtimestamp(
            time.time() - retention_seconds, timezone.utc).isoformat()
        rows = await db.fetchall(
            "SELECT id, log_path, exit_path FROM background_work"
            " WHERE delivery_state='delivered' AND updated_at<?",
            (cutoff,),
        )
        for row in rows:
            for path in (row["log_path"], row["exit_path"]):
                if not path:
                    continue
                for candidate in (path, f"{path}.started", f"{path}.tmp"):
                    try:
                        os.unlink(candidate)
                    except OSError:
                        pass
            await db.execute(
                "DELETE FROM background_work WHERE id=?"
                " AND delivery_state='delivered'",
                (row["id"],),
            )
        return len(rows)
    except Exception as exc:  # noqa: BLE001 - retention is housekeeping
        _LOG.warning("background work prune failed",
                     extra={"error": type(exc).__name__})
        return 0

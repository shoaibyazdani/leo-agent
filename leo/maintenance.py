"""Durable-state maintenance: retention pruning, space reclamation and capping.

Every durable table here is append-only by design, so without a periodic pass
the database outgrows the conversations it holds. This module is the one
implementation of that pass:

* :func:`run_retention` deletes only terminal, old rows and keeps anything an
  open task, a pending delivery or a live goal still needs.
* :func:`reclaim_space` checkpoints the WAL and returns freed pages to the
  filesystem -- incrementally when ``auto_vacuum`` allows it, otherwise with a
  disk-space-guarded ``VACUUM``.
* :func:`storage_stats` reports the database size and largest tables so growth
  is visible in health/status before it hurts.
* :func:`cap_tool_outputs_sync` (and the durable pass behind it) bounds what
  old tool results cost in history: the newest turns stay verbatim, older
  large results are replaced by a short marker that still records the tool
  name, original size and digest.

Retention windows are per table (defaults, all configurable under ``storage``):

==========================  =========================  ============================================
Table                       Default window             What is removed
==========================  =========================  ============================================
``events``                  7 days (``event_days``)    Events no pending delivery/outbox references
``event_deliveries``        3 days (``delivery_days``)  Terminal deliveries only
``event_outbox``            3 days (``delivery_days``)  Processed/failed/cancelled rows
``agent_runs``              90 days (``agent_run_days``) Finished runs
``tasks``                   365 days                   Terminal rows with no agent run
                            (``task_retention_days``)
``tasks`` payloads          180 days (``task_days``)    plan/history/checkpoints/evidence/result
``messages``                365 days (``message_days``) Old rows (optional newest-N floor)
``messages`` tool output    30 days                    Tool results capped (``tool_content_days``)
``model_usage``             365 days (``usage_days``)   Counter rows
``context_breakdowns``      newest 20k rows            Older per-turn breakdowns
==========================  =========================  ============================================

Delivered events are deliberately short-lived audit noise (days); tasks,
agent runs and messages are memory-bearing and keep much longer windows. The
prune is idempotent: a second run over already-pruned state deletes and
rewrites nothing, so the nightly schedule and a manual ``leo maintenance`` can
run back to back without double counting or losing text twice.

Nothing here rewrites conversation text. Only ``tool`` rows are capped, old
whole rows are removed by the message retention window (optionally keeping the
newest rows of each conversation), and the transcript's recent
user/assistant turns are never touched.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

import aiosqlite

from . import db

# Task states that can still make progress or be resumed. A row in one of
# these states is never pruned, no matter how old it is.
LIVE_TASK_STATUSES: tuple[str, ...] = (
    "created", "planning", "ready", "running", "waiting", "blocked", "verifying",
)
# Delivery/outbox states that still have a consumer waiting for them.
PENDING_DELIVERY_STATUSES: tuple[str, ...] = ("pending", "retry", "in_progress")
# Terminal states whose payload may be compacted once they are old.
TERMINAL_DELIVERY_STATUSES: tuple[str, ...] = ("delivered", "processed", "failed", "cancelled")
# Agent-run states that are still executing; their rows are never pruned.
LIVE_AGENT_RUN_STATUSES: tuple[str, ...] = ("running", "pending", "queued")

#: Metadata keys a capped tool row carries so it can still be audited.
CAP_MARKER_KEY = "tool_output_capped"
DEFAULT_CAP_MARKER = "[tool output capped by retention]"

# SQLite auto_vacuum modes (PRAGMA auto_vacuum).
AUTO_VACUUM_NONE = 0
AUTO_VACUUM_FULL = 1
AUTO_VACUUM_INCREMENTAL = 2

# A full VACUUM writes a temporary copy of the database before replacing it.
# Requiring the database size plus this headroom keeps a prune from turning a
# nearly-full disk into a failed VACUUM (which would only grow the WAL).
VACUUM_HEADROOM_BYTES = 16 * 1024 * 1024
VACUUM_HEADROOM_RATIO = 0.10


def _iso(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def _in_clause(values: tuple[str, ...]) -> str:
    return ",".join("?" for _ in values)


def _mib(value: int) -> str:
    return f"{max(0, int(value)) / (1024 * 1024):.1f} MiB"


def _db_bytes(path: Any) -> int:
    """Main database plus WAL, i.e. what the file actually costs on disk."""
    main = path.stat().st_size if path.exists() else 0
    wal = path.with_name(path.name + "-wal")
    return main + (wal.stat().st_size if wal.exists() else 0)


def digest(text: str) -> str:
    """Short, stable content digest: enough to correlate, not to reconstruct."""
    return hashlib.sha256(str(text).encode("utf-8", "replace")).hexdigest()[:16]


def _capped_text(marker: str, name: str, content: str, content_digest: str, cap: int) -> str:
    """A marker line plus a body, with the whole result bounded by ``cap``.

    The marker is kept even when it alone fills the budget: the tool name,
    original size and digest are the audit trail, and the body is data.
    """
    cap = max(0, int(cap))
    header = f"{marker} tool={name} original_chars={len(content)} digest={content_digest}"
    if len(header) >= cap:
        return header[:cap]
    return header + "\n" + content[: cap - len(header) - 1]


@dataclass
class ReclaimReport:
    """What the space-reclamation step did (or deliberately refused to do)."""

    status: str = "skipped"
    message: str = ""
    auto_vacuum: int = AUTO_VACUUM_NONE
    checkpointed: bool = False
    db_bytes_before: int = 0
    db_bytes_after: int = 0
    free_bytes: int = 0
    required_bytes: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "reclaim_status": self.status,
            "reclaim_message": self.message,
            "auto_vacuum": self.auto_vacuum,
            "wal_checkpointed": self.checkpointed,
            "db_bytes_before": self.db_bytes_before,
            "db_bytes_after": self.db_bytes_after,
            "disk_free_bytes": self.free_bytes,
            "disk_required_bytes": self.required_bytes,
        }


@dataclass
class RetentionReport:
    """Counts deleted or rewritten per table, plus reclaimed page estimate."""

    counts: dict[str, int] = field(default_factory=dict)
    reclaimed_bytes: int = 0
    page_size: int = 0
    free_pages: int = 0
    reclaim: ReclaimReport = field(default_factory=ReclaimReport)

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.counts,
            "reclaimed_bytes": self.reclaimed_bytes,
            "page_size": self.page_size,
            "free_pages": self.free_pages,
            **self.reclaim.as_dict(),
        }


async def _pragma_int(conn: Any, name: str) -> int:
    row = await (await conn.execute(f"PRAGMA {name}")).fetchone()  # noqa: S608 - fixed names
    return int(row[0]) if row is not None and row[0] is not None else 0


async def _checkpoint_wal(conn: Any) -> bool:
    """TRUNCATE-checkpoint the WAL. False means it was busy or unavailable.

    Called before any VACUUM and again afterwards (including after a failed
    one): a truncated WAL is what keeps a failed rewrite from leaving the
    database larger than it started.
    """
    try:
        row = await (await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")).fetchone()
    except Exception:  # noqa: BLE001 - a checkpoint is best-effort maintenance
        return False
    return row is None or int(row[0] or 0) == 0


async def _reclaimable(conn: Any) -> tuple[int, int]:
    """(page_size, free_pages) so the caller can report reclaimable space."""
    try:
        page_size = await _pragma_int(conn, "page_size")
        free = await _pragma_int(conn, "freelist_count")
    except Exception:  # noqa: BLE001 - reporting must never fail the pass
        return 0, 0
    return page_size, free


async def reclaim_space(*, force: bool = False) -> ReclaimReport:
    """Return freed pages to the filesystem without risking the database.

    Order matters: checkpoint the WAL first, then either ``incremental_vacuum``
    (when ``auto_vacuum`` is INCREMENTAL) or a ``VACUUM`` guarded by a free-disk
    check against the current database size plus headroom. A refused or failed
    VACUUM leaves the database exactly as it was and the WAL is checkpointed
    again afterwards, so this can never make the disk situation worse.
    """
    report = ReclaimReport()
    if not db.database_path_configured():
        report.status = "unavailable"
        report.message = "database path is not configured"
        return report
    path = db.get_db_path()
    report.db_bytes_before = _db_bytes(path)
    conn: Any = None
    try:
        conn = await aiosqlite.connect(path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        await conn.execute("PRAGMA busy_timeout=5000")
        report.auto_vacuum = await _pragma_int(conn, "auto_vacuum")
        report.checkpointed = await _checkpoint_wal(conn)
        free_pages = await _pragma_int(conn, "freelist_count")

        if report.auto_vacuum == AUTO_VACUUM_INCREMENTAL:
            # incremental_vacuum returns one row per released page. The
            # cursor must be drained: an open statement keeps a read lock and
            # the following checkpoint would block (or never truncate).
            cursor = await conn.execute("PRAGMA incremental_vacuum")
            await cursor.fetchall()
            report.checkpointed = await _checkpoint_wal(conn) and report.checkpointed
            report.status = "incremental"
            report.message = f"incremental_vacuum released {free_pages} free page(s)"
        elif report.auto_vacuum == AUTO_VACUUM_FULL:
            # FULL moves freed pages to the end of the file and truncates them
            # at commit; an explicit VACUUM would only block writers.
            report.status = "auto"
            report.message = "auto_vacuum=FULL reclaims at commit; no VACUUM needed"
        elif free_pages <= 0 and not force:
            report.status = "clean"
            report.message = "no free pages to reclaim"
        else:
            db_bytes = _db_bytes(path)
            free = shutil.disk_usage(path.parent).free
            headroom = max(VACUUM_HEADROOM_BYTES, int(db_bytes * VACUUM_HEADROOM_RATIO))
            required = db_bytes + headroom
            report.free_bytes = free
            report.required_bytes = required
            if free < required:
                report.status = "refused"
                report.message = (
                    f"refusing VACUUM: {_mib(free)} free but about {_mib(required)} "
                    f"needed to rewrite a {_mib(db_bytes)} database safely; "
                    "free disk space and retry"
                )
            else:
                try:
                    await conn.execute("VACUUM")
                    report.status = "vacuumed"
                except Exception as exc:  # noqa: BLE001 - a failed VACUUM must not raise
                    report.status = "failed"
                    report.message = (
                        f"VACUUM failed ({type(exc).__name__}: {exc}); "
                        "the database was left unchanged"
                    )
                finally:
                    report.checkpointed = (
                        await _checkpoint_wal(conn) and report.checkpointed
                    )
    except Exception as exc:  # noqa: BLE001 - reclamation is best-effort maintenance
        report.status = "failed"
        report.message = f"space reclamation failed: {type(exc).__name__}: {exc}"
        if conn is not None:
            try:
                await _checkpoint_wal(conn)
            except Exception:  # noqa: BLE001 - never mask the original failure
                pass
    finally:
        if conn is not None:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001 - close is best-effort
                pass
    report.db_bytes_after = _db_bytes(path)
    if report.status in ("vacuumed", "incremental"):
        freed = max(0, report.db_bytes_before - report.db_bytes_after)
        verb = "VACUUM" if report.status == "vacuumed" else "incremental_vacuum"
        report.message = f"{verb} reclaimed {_mib(freed)}"
    return report


async def _table_sizes(conn: Any) -> list[dict[str, Any]]:
    """Per-table bytes including that table's indexes, largest first.

    ``dbstat`` is a SQLite virtual table that is present in normal builds but
    can be compiled out; an unavailable dbstat simply means no table breakdown
    (the file size is still reported).
    """
    try:
        await conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.leo_dbstat USING dbstat")
        rows = await (
            await conn.execute(
                "SELECT m.tbl_name AS name, SUM(d.pgsize) AS bytes "
                "FROM temp.leo_dbstat AS d "
                "JOIN sqlite_master AS m ON m.name = d.name "
                "WHERE m.type IN ('table','index') "
                "GROUP BY m.tbl_name ORDER BY bytes DESC"
            )
        ).fetchall()
    except Exception:  # noqa: BLE001 - optional diagnostic, never fail health
        return []
    return [
        {"name": str(row[0]), "bytes": int(row[1] or 0)}
        for row in rows
        if row[0] is not None
    ]


async def storage_stats(top: int = 5) -> dict[str, Any]:
    """Current database size, reclaimable pages and the largest tables.

    Read-only and resilient: a missing database or a build without dbstat
    still returns the file size instead of failing health.
    """
    if not db.database_path_configured():
        return {"available": False}
    path = db.get_db_path()
    main = path.stat().st_size if path.exists() else 0
    wal_path = path.with_name(path.name + "-wal")
    wal = wal_path.stat().st_size if wal_path.exists() else 0
    result: dict[str, Any] = {
        "available": True,
        "db": str(path),
        "db_bytes": main,
        "wal_bytes": wal,
        "total_bytes": main + wal,
        "page_size": 0,
        "page_count": 0,
        "free_pages": 0,
        "reclaimable_bytes": 0,
        "auto_vacuum": AUTO_VACUUM_NONE,
        "largest_tables": [],
    }
    try:
        async with db.connection() as conn:
            # dbstat and the page counters read the main database file; WAL
            # frames are invisible until checkpointed. PASSIVE never waits for
            # readers/writers and is best-effort, so a busy database may
            # under-report the breakdown while the file sizes stay exact.
            try:
                cursor = await conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                await cursor.fetchall()
            except Exception:  # noqa: BLE001 - diagnostics must not fail
                pass
            result["page_size"] = await _pragma_int(conn, "page_size")
            result["page_count"] = await _pragma_int(conn, "page_count")
            result["free_pages"] = await _pragma_int(conn, "freelist_count")
            result["reclaimable_bytes"] = result["page_size"] * result["free_pages"]
            result["auto_vacuum"] = await _pragma_int(conn, "auto_vacuum")
            tables = await _table_sizes(conn)
            result["largest_tables"] = tables[: max(1, int(top))]
    except Exception as exc:  # noqa: BLE001 - health must stay available
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


async def run_retention(settings: Any) -> RetentionReport:
    """Prune old terminal state, cap bulky payloads and reclaim pages.

    ``settings`` is ``Settings`` (only ``settings.storage`` is read). The
    per-table windows are documented in the module docstring; a table not
    listed there is untouched.
    """
    cfg = getattr(settings, "storage", None)
    if cfg is None:
        return RetentionReport()

    event_cutoff = _iso(int(cfg.event_days))
    delivery_cutoff = _iso(int(cfg.delivery_days))
    task_cutoff = _iso(int(cfg.task_days))
    task_retention_cutoff = _iso(int(getattr(cfg, "task_retention_days", 365)))
    agent_run_cutoff = _iso(int(getattr(cfg, "agent_run_days", 90)))
    message_cutoff = _iso(int(getattr(cfg, "message_days", 365)))
    keep_messages = int(getattr(cfg, "message_keep_recent", 0))
    tool_cutoff = _iso(int(cfg.tool_content_days))
    payload_cap = int(cfg.task_payload_chars)
    tool_cap = int(cfg.tool_content_chars)
    keep_recent_turns = int(getattr(cfg, "tool_keep_recent_turns", 40))
    counts = {
        "events": 0, "deliveries": 0, "outbox": 0, "tasks": 0, "tasks_deleted": 0,
        "agent_runs": 0, "messages": 0, "messages_deleted": 0, "usage": 0,
    }

    async with db.connection() as conn:
        # Deliveries: only terminal states, and only past the window. A pending
        # or retrying delivery may still be replayed, so it is kept forever.
        cursor = await conn.execute(
            f"DELETE FROM event_deliveries WHERE created_at < ? "
            f"AND status IN ({_in_clause(TERMINAL_DELIVERY_STATUSES)})",
            (delivery_cutoff, *TERMINAL_DELIVERY_STATUSES),
        )
        counts["deliveries"] = max(0, int(cursor.rowcount or 0))
        cursor = await conn.execute(
            "DELETE FROM event_outbox WHERE created_at < ? "
            "AND status IN ('processed','failed','cancelled')",
            (delivery_cutoff,),
        )
        counts["outbox"] = max(0, int(cursor.rowcount or 0))
        # An event is kept while any delivery/outbox row still references it,
        # so a pending or failed consumer can still replay it.
        cursor = await conn.execute(
            "DELETE FROM events WHERE created_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.event_id = events.id) "
            "AND NOT EXISTS (SELECT 1 FROM event_outbox o WHERE o.id = events.id)",
            (event_cutoff,),
        )
        counts["events"] = max(0, int(cursor.rowcount or 0))

        # Agent runs are execution evidence, not memory: finished runs go
        # before the tasks they point at, so an old task can be removed too.
        cursor = await conn.execute(
            f"DELETE FROM agent_runs "
            f"WHERE status NOT IN ({_in_clause(LIVE_AGENT_RUN_STATUSES)}) "
            "AND COALESCE(finished_at, started_at) < ?",
            (*LIVE_AGENT_RUN_STATUSES, agent_run_cutoff),
        )
        counts["agent_runs"] = max(0, int(cursor.rowcount or 0))

        # Tasks: keep the identity/audit row, compact the bulky JSON columns.
        # Only terminal rows past the window; a live task keeps everything.
        cursor = await conn.execute(
            "UPDATE tasks SET plan='[]', history='[]', checkpoints='[]', evidence='[]', "
            "result=CASE WHEN result IS NULL THEN NULL ELSE substr(result, 1, ?) END "
            f"WHERE status NOT IN ({_in_clause(LIVE_TASK_STATUSES)}) AND updated_at < ? "
            "AND (plan != '[]' OR history != '[]' OR checkpoints != '[]' "
            "OR evidence != '[]' OR length(result) > ?)",
            (payload_cap, *LIVE_TASK_STATUSES, task_cutoff, payload_cap),
        )
        counts["tasks"] = max(0, int(cursor.rowcount or 0))

        # Then the terminal row itself. A task still referenced by an agent run
        # is kept: the run may be recent even when the task is old.
        cursor = await conn.execute(
            f"DELETE FROM tasks WHERE status NOT IN ({_in_clause(LIVE_TASK_STATUSES)}) "
            "AND updated_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.task_id = tasks.id)",
            (*LIVE_TASK_STATUSES, task_retention_cutoff),
        )
        counts["tasks_deleted"] = max(0, int(cursor.rowcount or 0))

        # Messages: memory-bearing, so the window is long and the newest rows
        # of every conversation are always kept. This removes whole old rows
        # only; conversation text is never rewritten here.
        if keep_messages > 0:
            cursor = await conn.execute(
                "DELETE FROM messages WHERE created_at < ? AND id NOT IN ("
                "  SELECT id FROM ("
                "    SELECT id, ROW_NUMBER() OVER ("
                "      PARTITION BY conversation_id ORDER BY id DESC) AS rn"
                "    FROM messages"
                "  ) WHERE rn <= ?"
                ")",
                (message_cutoff, keep_messages),
            )
        else:
            cursor = await conn.execute(
                "DELETE FROM messages WHERE created_at < ?", (message_cutoff,)
            )
        counts["messages_deleted"] = max(0, int(cursor.rowcount or 0))

        # Model usage is a counter, not evidence: old rows only inflate the DB.
        usage_days = int(getattr(cfg, "usage_days", 0) or 0)
        if usage_days > 0:
            cursor = await conn.execute(
                "DELETE FROM model_usage WHERE ts < ?", (_iso(usage_days),)
            )
            counts["usage"] = max(0, int(cursor.rowcount or 0))

        # Tool output in durable history: the newest N turns stay verbatim.
        counts["messages"] = await _cap_tool_rows(
            conn, cutoff=tool_cutoff, cap=tool_cap, keep_recent_turns=keep_recent_turns,
            marker=DEFAULT_CAP_MARKER,
        )
        page_size, free_pages = await _reclaimable(conn)

    # Per-turn breakdowns are one small row per turn but append forever. This
    # lives in the single retention pass so the nightly schedule and the
    # operator's /maintenance retention both bound the table.
    from .models.breakdown import ContextBreakdownStore

    counts["context_breakdowns"] = await ContextBreakdownStore().prune(
        keep=int(getattr(cfg, "context_breakdown_rows", 20_000))
    )

    if getattr(cfg, "vacuum_enabled", True):
        reclaim = await reclaim_space()
    else:
        reclaim = ReclaimReport(
            status="disabled", message="storage.vacuum_enabled is false"
        )
    reclaimed = page_size * free_pages
    if reclaim.db_bytes_after:
        reclaimed = max(reclaimed, max(0, reclaim.db_bytes_before - reclaim.db_bytes_after))

    return RetentionReport(
        counts=counts, reclaimed_bytes=reclaimed,
        page_size=page_size, free_pages=free_pages, reclaim=reclaim,
    )


async def _cap_tool_rows(
    conn: Any, *, cutoff: str, cap: int, keep_recent_turns: int, marker: str,
) -> int:
    """Replace old, large tool rows with a bounded, auditable marker.

    A "turn" is one user/assistant opener plus the tool rows after it. The
    floor is the oldest opener among the newest ``keep_recent_turns`` turns
    *of that conversation*, and everything from that opener onward is left
    untouched, so a turn's tool results are kept together with the message
    that asked for them and a session being read right now never loses what
    it is about to reuse. The window is per ``conversation_id``: a busy
    conversation cannot push a quiet one past its floor.

    Each capped row keeps its ``metadata`` JSON and gains the tool name, the
    original size and a content digest; the marker is prefixed so a reader can
    tell a capped result from a real one. Already-capped rows are skipped --
    both by the metadata flag and by the marker prefix, so even a row whose
    metadata was lost is never re-capped (which would corrupt its digest).
    """
    cap = max(0, int(cap))
    if cap <= 0:
        return 0
    # floors[conversation_id] is the oldest opener among that conversation's
    # newest keep_recent_turns turns. A conversation with no opener has no
    # floor, so every old tool row in it is eligible.
    floors: dict[str, int] = {}
    if keep_recent_turns > 0:
        rows = await (
            await conn.execute(
                "SELECT conversation_id, id FROM ("
                "  SELECT conversation_id, id, ROW_NUMBER() OVER ("
                "    PARTITION BY conversation_id ORDER BY id DESC"
                "  ) AS rn FROM messages WHERE role IN ('user','assistant')"
                ") WHERE rn <= ?",
                (keep_recent_turns,),
            )
        ).fetchall()
        for conversation_id, row_id in rows:
            key = str(conversation_id or "")
            value = int(row_id)
            floors[key] = min(floors.get(key, value), value)

    rows = await (
        await conn.execute(
            "SELECT id, conversation_id, content, metadata FROM messages "
            "WHERE role='tool' AND created_at < ? AND length(content) > ? "
            f"AND COALESCE(CASE WHEN json_valid(metadata) "
            f"THEN json_extract(metadata,'$.{CAP_MARKER_KEY}') ELSE 0 END, 0) = 0 "
            "AND substr(content, 1, ?) != ? "
            "ORDER BY id",
            (cutoff, cap, len(marker), marker),
        )
    ).fetchall()

    capped = 0
    for row in rows:
        row_id, conversation_id = int(row[0]), str(row[1] or "")
        content = str(row[2] or "")
        if row_id >= floors.get(conversation_id, 2**63 - 1):
            # Inside this conversation's recent-turn floor: keep verbatim.
            continue
        try:
            metadata = json.loads(row[3] or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        name = str(metadata.get("name") or metadata.get("tool") or "tool")
        metadata.update({
            CAP_MARKER_KEY: True,
            "tool_name": name,
            "original_chars": len(content),
            "content_digest": digest(content),
            "capped_at": datetime.now(UTC).isoformat(),
        })
        text = _capped_text(marker, name, content, metadata["content_digest"], cap)
        await conn.execute(
            "UPDATE messages SET content=?, metadata=? WHERE id=?",
            (text, json.dumps(metadata, default=str), row_id),
        )
        capped += 1
    return capped


def cap_tool_outputs_sync(
    rows: list[Any], *, keep_recent: int, cap: int, marker: str = DEFAULT_CAP_MARKER,
) -> list[Any]:
    """Cap tool results in an in-memory replay list, newest ``keep_recent`` kept.

    Used by the replay path (which never writes back) and by tests. Returns new
    dict-like rows; the input is not mutated. Metadata carries the same audit
    fields as the durable cap so a replayed prompt is still traceable.
    """
    cap = max(0, int(cap))
    tool_positions = [i for i, row in enumerate(rows) if _role(row) == "tool"]
    keep = set(tool_positions[-keep_recent:]) if keep_recent > 0 else set()
    result: list[Any] = []
    for index, row in enumerate(rows):
        content = _content(row)
        if index in keep or cap <= 0 or len(content) <= cap:
            result.append(row)
            continue
        metadata = _metadata(row)
        name = str(metadata.get("name") or metadata.get("tool") or "tool")
        metadata.update({
            CAP_MARKER_KEY: True,
            "tool_name": name,
            "original_chars": len(content),
            "content_digest": digest(content),
        })
        text = _capped_text(marker, name, content, metadata["content_digest"], cap)
        result.append(_with(row, text, metadata))
    return result


# -- small row adapters ------------------------------------------------------
# Rows are either aiosqlite/sqlite3 Row (mapping) or a ChatMessage-like object.


def _role(row: Any) -> str:
    return str(_get(row, "role") or "")


def _content(row: Any) -> str:
    return str(_get(row, "content") or "")


def _metadata(row: Any) -> dict[str, Any]:
    raw = _get(row, "metadata")
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _get(row: Any, key: str) -> Any:
    if isinstance(row, Mapping):
        return row[key] if key in row.keys() else None
    return getattr(row, key, None)


def _with(row: Any, content: str, metadata: dict[str, Any]) -> Any:
    if isinstance(row, Mapping):
        updated = dict(row)
        updated["content"] = content
        updated["metadata"] = json.dumps(metadata, default=str)
        return updated
    copier = getattr(row, "model_copy", None)
    if callable(copier):
        return copier(update={"content": content})
    return row


__all__ = [
    "run_retention",
    "reclaim_space",
    "storage_stats",
    "cap_tool_outputs_sync",
    "RetentionReport",
    "ReclaimReport",
    "LIVE_TASK_STATUSES",
    "PENDING_DELIVERY_STATUSES",
    "TERMINAL_DELIVERY_STATUSES",
    "CAP_MARKER_KEY",
    "DEFAULT_CAP_MARKER",
    "AUTO_VACUUM_NONE",
    "AUTO_VACUUM_FULL",
    "AUTO_VACUUM_INCREMENTAL",
    "VACUUM_HEADROOM_BYTES",
    "digest",
]

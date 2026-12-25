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

Retention windows are per table (shipped defaults, all configurable under
``storage``). A window of ``0`` disables that deletion; an upgrade never
tightens a window on its own:

==========================  =========================  ============================================
Table                       Shipped default            What is removed
==========================  =========================  ============================================
``events``                  30 days (``event_days``)   Events no pending delivery/outbox references
``event_deliveries``        14 days (``delivery_days``) Delivered/processed/cancelled rows
``event_deliveries`` failed 30 days                    Failed/dead-letter rows
                            (``failed_delivery_days``)
``event_outbox``            14 days (``delivery_days``) Processed/cancelled rows
``event_outbox`` failed     30 days                    Failed (still retryable) rows
                            (``failed_delivery_days``)
``agent_runs``              0 = disabled               Finished runs (set ``agent_run_days``)
                            (``agent_run_days``)
``tasks``                   0 = disabled               Terminal rows with no agent run
                            (``task_retention_days``)
``tasks`` payloads          180 days (``task_days``)    plan/history/checkpoints/evidence/result
``messages``                0 = disabled               Whole old rows; ``message_keep_recent``
                            (``message_days``)         (default 200) always protects the newest
``messages`` tool output    30 days                    Tool results capped (``tool_content_days``)
``model_usage``             365 days (``usage_days``)   Counter rows
``context_breakdowns``      newest 20k rows            Older per-turn breakdowns
``inbound_updates``         14 days (``delivery_days``) Dedup bookkeeping, only if the table exists
``kv gateway:message:*``    14 days (``delivery_days``) Orphaned inbound-dedup keys
==========================  =========================  ============================================

Events and deliveries are audit/outbox noise; tasks, agent runs and messages
are memory-bearing, so their deletion is opt-in and keeps much longer windows
when enabled. The prune is idempotent: a second run over already-pruned state
deletes and rewrites nothing, so the nightly schedule and a manual
``leo maintenance`` can run back to back without double counting or losing
text twice.

Nothing here rewrites conversation text. Only ``tool`` rows are capped; whole
old rows are removed only when ``message_days`` is explicitly configured
(protecting the newest ``message_keep_recent`` rows per conversation); the
transcript's recent user/assistant turns are never touched.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import hashlib
import json
import shutil
import sqlite3
import time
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

# A checkpoint that cannot complete means a reader/writer is active. Refusing
# the rewrite is safer than queueing an exclusive lock behind it.
RECLAIM_BUSY_TIMEOUT_MS = 5_000

# Health is polled; a dbstat scan of a multi-GB file is not. Cache the report
# briefly so repeated /health calls stay cheap (status commands ask fresh).
STATS_CACHE_SECONDS = 30.0
_STATS_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}

GATEWAY_DEDUPE_PREFIX = "gateway:message:"
OPTIONAL_INBOUND_TABLE = "inbound_updates"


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
        await conn.execute(f"PRAGMA busy_timeout={int(RECLAIM_BUSY_TIMEOUT_MS)}")
        report.auto_vacuum = await _pragma_int(conn, "auto_vacuum")
        report.checkpointed = await _checkpoint_wal(conn)
        free_pages = await _pragma_int(conn, "freelist_count")

        if report.auto_vacuum == AUTO_VACUUM_FULL:
            # FULL moves freed pages to the end of the file and truncates them
            # at commit; an explicit VACUUM would only block writers.
            report.status = "auto"
            report.message = "auto_vacuum=FULL reclaims at commit; no VACUUM needed"
        elif free_pages <= 0 and not force:
            report.status = "clean"
            report.message = "no free pages to reclaim"
        elif not report.checkpointed:
            # A busy checkpoint means another reader/writer is active. Taking
            # the exclusive lock anyway would stall every writer on the 5s
            # busy timeout, so leave the database alone and say why.
            report.status = "busy"
            report.message = (
                "WAL checkpoint is busy (active reader/writer); refusing to "
                "reclaim space right now"
            )
        elif report.auto_vacuum == AUTO_VACUUM_INCREMENTAL:
            # incremental_vacuum returns one row per released page. The
            # cursor must be drained: an open statement keeps a read lock and
            # the following checkpoint would block (or never truncate).
            # Drain in bounded batches instead of materializing one Python row per page.
            cursor = await conn.execute("PRAGMA incremental_vacuum")
            while await cursor.fetchmany(1024):
                pass
            report.checkpointed = await _checkpoint_wal(conn) and report.checkpointed
            report.status = "incremental"
            report.message = f"incremental_vacuum released {free_pages} free page(s)"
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
                # A legacy database is auto_vacuum=0. The one expensive
                # rewrite is the right moment to switch it to INCREMENTAL:
                # afterwards every prune releases pages incrementally instead
                # of taking an exclusive lock again.
                convert = report.auto_vacuum == AUTO_VACUUM_NONE
                if convert:
                    try:
                        await conn.execute(
                            f"PRAGMA auto_vacuum={AUTO_VACUUM_INCREMENTAL}"
                        )
                    except Exception:  # noqa: BLE001 - keep the plain VACUUM path
                        convert = False
                try:
                    await conn.execute("VACUUM")
                    report.status = "vacuumed"
                    if convert:
                        report.auto_vacuum = await _pragma_int(conn, "auto_vacuum")
                        report.message = (
                            "VACUUM reclaimed space and enabled "
                            "auto_vacuum=INCREMENTAL for future prunes"
                        )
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
        suffix = (
            " and enabled auto_vacuum=INCREMENTAL"
            if report.status == "vacuumed"
            and report.auto_vacuum == AUTO_VACUUM_INCREMENTAL
            else ""
        )
        report.message = f"{verb} reclaimed {_mib(freed)}{suffix}"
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


def clear_storage_stats_cache() -> None:
    """Drop the health-report cache (tests and explicit status commands)."""
    _STATS_CACHE.clear()


async def storage_stats(top: int = 5, *, max_age: float | None = None) -> dict[str, Any]:
    """Current database size, reclaimable pages and the largest tables.

    Cached for :data:`STATS_CACHE_SECONDS` by default because health is
    polled and the table breakdown walks the database. Pass ``max_age=0`` for
    a fresh report. Read-only and resilient: a missing database or a build
    without dbstat still returns the file size instead of failing health.
    """
    if not db.database_path_configured():
        return {"available": False}
    ttl = STATS_CACHE_SECONDS if max_age is None else float(max_age)
    key = (str(db.get_db_path()), max(1, int(top)))
    if ttl > 0:
        cached = _STATS_CACHE.get(key)
        if cached is not None and time.monotonic() - cached[0] < ttl:
            return copy.deepcopy(cached[1])
    result = await _collect_storage_stats(top)
    if ttl > 0:
        _STATS_CACHE[key] = (time.monotonic(), copy.deepcopy(result))
    return result


async def _collect_storage_stats(top: int = 5) -> dict[str, Any]:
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
            if tables:
                sizes = {row["name"]: row["bytes"] for row in tables}
                result["conversation_bytes"] = sum(sizes.get(name, 0) for name in (
                    "messages", "conversations", "tool_payloads", "tool_payload_links",
                ))
                result["operational_bytes"] = sum(sizes.get(name, 0) for name in (
                    "tasks", "events", "event_deliveries", "event_outbox", "agent_runs",
                ))
            result.update(await storage_trend(conn, main + wal))
    except Exception as exc:  # noqa: BLE001 - health must stay available
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


async def storage_trend(conn: Any, database_bytes: int) -> dict[str, Any]:
    """Compare managed bytes to the oldest daily observation in the last week."""
    artifacts = (await (await conn.execute(
        "SELECT COALESCE(SUM(size), 0) FROM artifacts"
    )).fetchone())[0]
    total = database_bytes + artifacts
    now = int(time.time())
    samples = await (await conn.execute(
        "SELECT sampled_at, managed_bytes FROM storage_samples ORDER BY sampled_at DESC"
    )).fetchall()
    baseline = next((r for r in reversed(samples) if 3600 <= now - r[0] <= 7 * 86400), None)
    return {
        "artifact_bytes": artifacts, "managed_bytes": total,
        "last_retention_at": samples[0][0] if samples else None,
        "daily_growth_bytes": round((total - baseline[1]) * 86400 / (now - baseline[0]))
        if baseline else None,
    }


async def record_storage_sample() -> None:
    """One observation per UTC day, only after a real maintenance pass."""
    path = db.get_db_path()
    async with db.connection() as conn:
        size = _db_bytes(path)
        trend = await storage_trend(conn, size)
        await conn.execute(
            "INSERT OR REPLACE INTO storage_samples VALUES(date('now'), ?, ?)",
            (int(time.time()), trend["managed_bytes"]),
        )
        await conn.execute("DELETE FROM storage_samples WHERE day < date('now','-7 days')")
    clear_storage_stats_cache()


def budget_status(stats: dict[str, Any], cfg: Any) -> dict[str, Any]:
    thresholds = getattr(cfg, "budget_mib", (500, 1024, 2048, 5120))
    used = stats.get("managed_bytes", stats.get("total_bytes", 0))
    level = sum(used >= value * 2**20 for value in thresholds)
    limit = thresholds[-1] * 2**20
    rate = stats.get("daily_growth_bytes") or 0
    return {
        "pressure": ("normal", "watch", "compact", "reclaim", "critical")[level],
        "budget_bytes": limit,
        "budget_actions": getattr(cfg, "budget_actions", False),
        "days_to_budget": 0 if used >= limit else (
            round((limit - used) / rate, 1) if rate > 0 else None
        ),
    }


# Keep a valid, explicitly marked JSON preview even for quoted or escaped data.
# A JSON string character expands to at most six characters when escaped.
_RESULT_PREVIEW = """CASE WHEN length(result) > ? THEN
    json_object('compacted', json('true'), 'original_chars', length(result),
                'preview', substr(result, 1, ?)) ELSE result END"""


# A scheduled result can still be required after a restart. Match the
# scheduler's receipt test and fail closed for absent or malformed receipts.
def _delivery_safe_expr(column: str) -> str:
    """True only for non-scheduled rows or schedules with all receipts sent.

    Absent/malformed receipts and invalid metadata fail closed (NULL/false),
    so callers must treat anything but true as protected.
    """
    return f"""CASE WHEN json_valid({column}) THEN
    json_extract({column},'$.schedule') IS NULL OR (
        json_type({column},'$."task.delivery"')='object'
        AND EXISTS (SELECT 1 FROM json_each({column},'$."task.delivery"'))
        AND NOT EXISTS (
            SELECT 1 FROM json_each({column},'$."task.delivery"') AS receipt
            WHERE CASE WHEN receipt.type='object'
                THEN json_extract(receipt.value,'$.status') IS NOT 'sent' ELSE 1 END
        )
    ) END"""


_DELIVERY_SAFE = " AND (" + _delivery_safe_expr("metadata") + ") "


_LOG = logging.getLogger(__name__)
_WAL_CHECKPOINT_BYTES = 32 * 1024 * 1024


async def _commit_batch(conn: Any, table: str, changed: int, total: int) -> None:
    """Publish progress only after the commit. A retry re-evaluates eligibility."""
    await conn.commit()
    clear_storage_stats_cache()
    path = db.get_db_path()
    try:
        wal = path.with_name(path.name + "-wal").stat().st_size
    except FileNotFoundError:
        wal = 0
    except OSError:
        wal = -1
    _LOG.info("Retention batch committed table=%s changed=%d step_total=%d wal_bytes=%d",
              table, changed, total, wal)
    if wal >= _WAL_CHECKPOINT_BYTES:
        try:
            async with conn.execute("PRAGMA wal_checkpoint(PASSIVE)") as cursor:
                checkpoint = await cursor.fetchone()
            if checkpoint and (checkpoint[0] or checkpoint[1] > checkpoint[2]):
                _LOG.warning("Retention WAL checkpoint incomplete table=%s wal_bytes=%d", table, wal)
        except sqlite3.Error as exc:
            _LOG.warning("Retention WAL checkpoint unavailable: %s", exc)
    await asyncio.sleep(0)


async def run_retention(settings: Any, *, dry_run: bool = False) -> RetentionReport:
    """Prune old terminal state, cap bulky payloads and reclaim pages.

    ``settings`` is ``Settings`` (only ``settings.storage`` is read). The
    per-table windows are documented in the module docstring; a table not
    listed there is untouched. ``dry_run`` counts each step without writing
    anything (and never reclaims space). Counts are exact per step; where one
    step's deletions feed another (message deletion before tool capping) the
    later count is an upper bound. Event deletion already accounts for the
    deliveries/outbox rows this pass would remove.
    """
    cfg = getattr(settings, "storage", None)
    if cfg is None:
        return RetentionReport()

    batch_size = max(1, min(500, int(getattr(cfg, "retention_batch_size", 50))))
    compact = reclaim_due = False
    if getattr(cfg, "budget_actions", False):
        async with db.connection() as conn:
            stats = await storage_trend(conn, _db_bytes(db.get_db_path()))
        pressure = budget_status(stats, cfg)["pressure"]
        compact = pressure in ("compact", "reclaim", "critical")
        reclaim_due = pressure in ("reclaim", "critical")
        if compact:
            cfg = cfg.model_copy(update={
                "task_days": min(cfg.task_days, 7),
                "tool_content_days": min(cfg.tool_content_days, 7),
                "event_days": min(cfg.event_days, 7) if reclaim_due else cfg.event_days,
                "delivery_days": min(cfg.delivery_days, 3) if reclaim_due else cfg.delivery_days,
                "failed_delivery_days": min(cfg.failed_delivery_days, 14)
                if reclaim_due else cfg.failed_delivery_days,
            })
    event_cutoff = _iso(int(cfg.event_days))
    delivery_cutoff = _iso(int(cfg.delivery_days))
    failed_cutoff = _iso(int(getattr(cfg, "failed_delivery_days", 30)))
    task_cutoff = _iso(int(cfg.task_days))
    task_retention_days = int(getattr(cfg, "task_retention_days", 0) or 0)
    agent_run_days = int(getattr(cfg, "agent_run_days", 0) or 0)
    message_days = int(getattr(cfg, "message_days", 0) or 0)
    keep_messages = int(getattr(cfg, "message_keep_recent", 200))
    tool_cutoff = _iso(int(cfg.tool_content_days))
    payload_cap = int(cfg.task_payload_chars)
    tool_cap = int(cfg.tool_content_chars)
    keep_recent_turns = int(getattr(cfg, "tool_keep_recent_turns", 40))
    counts = {
        "events": 0, "deliveries": 0, "outbox": 0, "tasks": 0, "tasks_deleted": 0,
        "agent_runs": 0, "messages": 0, "messages_deleted": 0, "usage": 0,
        "inbound_updates": 0, "gateway_dedupe": 0,
        "large_task_outputs": 0, "orchestrator_caches": 0, "agent_results": 0,
    }

    async def step(
        conn: Any, table: str, where: str, params: tuple[Any, ...],
        *, set_clause: str | None = None, set_params: tuple[Any, ...] = (),
    ) -> int:
        """Run one delete/update, or just count it in a dry run."""
        if dry_run:
            row = await (
                await conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params)
            ).fetchone()
            return int(row[0] or 0) if row is not None else 0
        prefix = f"UPDATE {table} SET {set_clause} " if set_clause else f"DELETE FROM {table} "
        # Bound this pass even when new rows keep arriving. Select only keys,
        # then repeat the full predicate under SQLite's write lock: a task or
        # delivery can change state between the two statements.
        ceiling = (await (await conn.execute(f"SELECT MAX(rowid) FROM {table}")).fetchone())[0]
        last = None
        total = 0
        while ceiling is not None:
            lower = "" if last is None else "rowid > ? AND "
            bounds = (ceiling,) if last is None else (last, ceiling)
            async with conn.execute(
                f"SELECT rowid FROM {table} WHERE {lower}rowid <= ? AND ({where}) "
                "ORDER BY rowid LIMIT ?", (*bounds, *params, batch_size),
            ) as cursor:
                ids = [row[0] for row in await cursor.fetchall()]
            if not ids:
                break
            last = ids[-1]
            marks = ",".join("?" for _ in ids)
            async with conn.execute(
                prefix + f"WHERE rowid IN ({marks}) AND ({where})",
                (*set_params, *ids, *params),
            ) as cursor:
                changed = max(0, cursor.rowcount)
            total += changed
            await _commit_batch(conn, table, changed, total)
            if len(ids) < batch_size:
                break
        return total

    async with db.connection() as conn:
        # Deliveries: pending/retrying rows may still be replayed and are kept
        # forever. Successful terminal rows go first; failed/dead-letter rows
        # are replay evidence and keep a longer window.
        counts["deliveries"] = await step(
            conn, "event_deliveries",
            "created_at < ? AND status IN ('delivered','processed','cancelled')",
            (delivery_cutoff,),
        )
        counts["deliveries"] += await step(
            conn, "event_deliveries", "created_at < ? AND status='failed'",
            (failed_cutoff,),
        )
        counts["outbox"] = await step(
            conn, "event_outbox",
            "created_at < ? AND status IN ('processed','cancelled')",
            (delivery_cutoff,),
        )
        counts["outbox"] += await step(
            conn, "event_outbox", "created_at < ? AND status='failed'",
            (failed_cutoff,),
        )
        # An event is kept while any delivery/outbox row still references it,
        # so a pending or failed consumer can still replay it. A dry run must
        # count against the rows that would *remain* after this pass, not the
        # current ones, or an event whose only delivery is about to go would be
        # undercounted.
        if dry_run:
            row = await (
                await conn.execute(
                    "SELECT COUNT(*) FROM events e WHERE e.created_at < ? "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM event_deliveries d WHERE d.event_id = e.id "
                    "  AND NOT (d.created_at < ? AND d.status IN ('delivered','processed','cancelled')) "
                    "  AND NOT (d.created_at < ? AND d.status='failed')"
                    ") "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM event_outbox o WHERE o.id = e.id "
                    "  AND NOT (o.created_at < ? AND o.status IN ('processed','cancelled')) "
                    "  AND NOT (o.created_at < ? AND o.status='failed')"
                    ")",
                    (event_cutoff, delivery_cutoff, failed_cutoff,
                     delivery_cutoff, failed_cutoff),
                )
            ).fetchone()
            counts["events"] = int(row[0] or 0) if row is not None else 0
        else:
            counts["events"] = await step(
                conn, "events",
                "created_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM event_deliveries d WHERE d.event_id = events.id) "
                "AND NOT EXISTS (SELECT 1 FROM event_outbox o WHERE o.id = events.id)",
                (event_cutoff,),
            )

        # Agent runs are execution evidence, not memory: finished runs go
        # before the tasks they point at, so an old task can be removed too.
        # 0 keeps them forever.
        if agent_run_days > 0:
            counts["agent_runs"] = await step(
                conn, "agent_runs",
                f"status NOT IN ({_in_clause(LIVE_AGENT_RUN_STATUSES)}) "
                "AND COALESCE(finished_at, started_at) < ? "
                "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=agent_runs.task_id "
                "AND (t.status NOT IN ('completed','failed','cancelled') "
                "OR COALESCE((" + _delivery_safe_expr("t.metadata") + "), 0) = 0))",
                (*LIVE_AGENT_RUN_STATUSES, _iso(agent_run_days)),
            )

        preview_args = (payload_cap, max(0, (payload_cap - 100) // 6))
        hours = getattr(cfg, "large_output_hours", 0)
        if hours:
            # Only shorten oversized fields before ordinary retention. Leave
            # checkpoints, small evidence, delivery receipts and routing intact.
            cutoff = _iso(hours / 24)
            counts["large_task_outputs"] = await step(
                conn, "tasks",
                "status IN ('completed','failed') AND julianday(updated_at) < julianday(?) AND updated_at >= ? "
                "AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.task_id=tasks.id "
                "AND r.status IN ('running','pending','queued')) "
                "AND (length(result)>? OR length(history)>? OR length(evidence)>?)"
                + _DELIVERY_SAFE,
                (cutoff, task_cutoff, payload_cap, payload_cap, payload_cap),
                set_clause=(
                    "result=" + _RESULT_PREVIEW + ", "
                    "history=CASE WHEN length(history)>? THEN '[]' ELSE history END, "
                    "evidence=CASE WHEN length(evidence)>? THEN '[]' ELSE evidence END, "
                    "version=version+1"
                ),
                set_params=(*preview_args, payload_cap, payload_cap),
            )
            # Only the coordinator's generated result cache is redundant.
            # Preserve lineage, retry state, schedule configuration and receipts.
            counts["orchestrator_caches"] = await step(
                conn, "tasks",
                "owner_agent='orchestrator' AND status IN ('completed','failed') "
                "AND julianday(updated_at)<julianday(?) "
                "AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.task_id=tasks.id "
                "AND r.status IN ('running','pending','queued')) "
                "AND CASE WHEN json_valid(metadata) THEN "
                "json_type(metadata,'$.result_task_ids')='array' "
                "AND json_type(metadata,'$.shared_state.results')='object' "
                "AND length(json_extract(metadata,'$.shared_state.results')) > ? END"
                + _DELIVERY_SAFE,
                (cutoff, max(16384, payload_cap)),
                set_clause=(
                    "metadata=json_set(metadata,'$.shared_state.results',json('{}'),"
                    "'$.shared_state.results_compacted',json('true')),version=version+1"
                ),
            )
        if compact or hours:
            agent_days = min(30, hours / 24) if compact and hours else (hours / 24 or 30)
            counts["agent_results"] = await step(
                conn, "agent_runs",
                "status IN ('completed','failed','cancelled','succeeded') "
                "AND julianday(finished_at) < julianday(?) AND length(result) > ? "
                "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=agent_runs.task_id "
                "AND t.status NOT IN ('completed','failed','cancelled')) "
                # Budget/early compaction must not strip the result of a
                # scheduled task whose delivery has not been confirmed.
                "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=agent_runs.task_id "
                "AND COALESCE((" + _delivery_safe_expr("t.metadata") + "), 0) = 0)",
                (_iso(agent_days), payload_cap),
                set_clause="result=" + _RESULT_PREVIEW, set_params=preview_args,
            )

        # Tasks: keep the identity/audit row, compact the bulky JSON columns.
        # Only terminal rows past the window; a live task keeps everything.
        counts["tasks"] = await step(
            conn, "tasks",
            "status IN ('completed','failed','cancelled') AND updated_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.task_id=tasks.id "
            "AND r.status IN ('running','pending','queued')) "
            "AND (plan != '[]' OR history != '[]' OR checkpoints != '[]' "
            "OR evidence != '[]' OR length(result) > ?)"
            # Undelivered scheduled results stay intact regardless of the
            # opt-in early window; only sent receipts release them.
            + _DELIVERY_SAFE,
            (task_cutoff, payload_cap),
            set_clause=(
                "version=version+1, plan='[]', history='[]', checkpoints='[]', evidence='[]', "
                "result=" + _RESULT_PREVIEW
            ),
            set_params=preview_args,
        )

        # Then the terminal row itself, only when explicitly enabled. A task
        # still referenced by an agent run is kept.
        if task_retention_days > 0:
            counts["tasks_deleted"] = await step(
                conn, "tasks",
                f"status NOT IN ({_in_clause(LIVE_TASK_STATUSES)}) AND updated_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.task_id = tasks.id)"
                + _DELIVERY_SAFE,
                (*LIVE_TASK_STATUSES, _iso(task_retention_days)),
            )

        # Messages: whole-row deletion is opt-in (0 disables). When enabled,
        # the newest ``message_keep_recent`` rows of every conversation always
        # survive the age cutoff. Conversation text is never rewritten here.
        if message_days > 0:
            message_cutoff = _iso(message_days)
            if keep_messages > 0:
                counts["messages_deleted"] = await step(
                    conn, "messages",
                    "created_at < ? AND id NOT IN ("
                    "  SELECT id FROM ("
                    "    SELECT id, ROW_NUMBER() OVER ("
                    "      PARTITION BY conversation_id ORDER BY id DESC) AS rn"
                    "    FROM messages"
                    "  ) WHERE rn <= ?"
                    ")",
                    (message_cutoff, keep_messages),
                )
            else:
                counts["messages_deleted"] = await step(
                    conn, "messages", "created_at < ?", (message_cutoff,)
                )

        # Inbound dedupe bookkeeping is pure ephemera; the table belongs to a
        # sibling change, so it is pruned only when present.
        counts["inbound_updates"] = await _prune_optional_table(
            conn, OPTIONAL_INBOUND_TABLE, int(cfg.delivery_days), step=step
        )
        counts["gateway_dedupe"] = await _prune_gateway_dedupe(
            conn, delivery_cutoff, step=step
        )

        # Model usage is a counter, not evidence: old rows only inflate the DB.
        usage_days = int(getattr(cfg, "usage_days", 0) or 0)
        if usage_days > 0:
            counts["usage"] = await step(
                conn, "model_usage", "ts < ?", (_iso(usage_days),)
            )

        # Tool output in durable history: the newest N turns stay verbatim.
        counts["messages"] = await _cap_tool_rows(
            conn, cutoff=tool_cutoff, cap=tool_cap, keep_recent_turns=keep_recent_turns,
            marker=DEFAULT_CAP_MARKER, dry_run=dry_run, batch_size=batch_size,
        )
        keep = max(0, int(getattr(cfg, "context_breakdown_rows", 20_000)))
        counts["context_breakdowns"] = await step(
            conn, "context_breakdowns",
            "id <= (SELECT id FROM context_breakdowns ORDER BY id DESC LIMIT 1 OFFSET ?)",
            (keep,),
        )
        page_size, free_pages = await _reclaimable(conn)

    if dry_run:
        reclaim = ReclaimReport(status="dry-run", message="no changes made")
    elif reclaim_due or getattr(cfg, "vacuum_enabled", False):
        reclaim = await reclaim_space()
    else:
        reclaim = ReclaimReport(
            status="disabled", message="storage.vacuum_enabled is false"
        )
    if not dry_run:
        try:
            await record_storage_sample()
        except (OSError, sqlite3.Error) as exc:
            _LOG.warning("Storage sample unavailable: %s", exc)
    reclaimed = page_size * free_pages
    if reclaim.db_bytes_after:
        reclaimed = max(reclaimed, max(0, reclaim.db_bytes_before - reclaim.db_bytes_after))

    return RetentionReport(
        counts=counts, reclaimed_bytes=reclaimed,
        page_size=page_size, free_pages=free_pages, reclaim=reclaim,
    )


async def _table_exists(conn: Any, table: str) -> bool:
    row = await (
        await conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
        )
    ).fetchone()
    return row is not None


async def _prune_optional_table(
    conn: Any, table: str, days: int, *, step: Any,
) -> int:
    """Prune an optional sibling-owned table by its timestamp column.

    The table may not exist on this branch (it is added by another change), so
    nothing is assumed beyond a discoverable timestamp column. Both ISO text
    and numeric epoch (seconds/milliseconds/microseconds) values are handled.
    ``updated_at`` wins when present: a recently retried old claim must not be
    pruned just because its original ``created_at``/``received_at`` is old.
    """
    if days <= 0 or not await _table_exists(conn, table):
        return 0
    info = await (await conn.execute(f"PRAGMA table_info({table})")).fetchall()
    columns = {str(row[1]): str(row[2] or "") for row in info}
    activity = [
        name for name in ("updated_at", "received_at", "created_at", "ts")
        if name in columns
    ]
    if not activity:
        return 0
    # Newest activity per row: a recent retry wins over the original receipt,
    # and a NULL updated_at falls back instead of making the row immortal.
    column = activity[0] if len(activity) == 1 else f"COALESCE({', '.join(activity)})"
    cutoff = datetime.now(UTC) - timedelta(days=int(days))
    row = await (await conn.execute(f"SELECT MAX({column}) FROM {table}")).fetchone()
    maximum = row[0] if row is not None else None
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        # Match the stored epoch scale instead of comparing seconds to millis,
        # which would delete everything.
        if maximum > 10**14:
            value: Any = cutoff.timestamp() * 1_000_000
        elif maximum > 10**11:
            value = cutoff.timestamp() * 1_000
        else:
            value = cutoff.timestamp()
    elif maximum is not None:
        value = cutoff.isoformat()
    else:
        return 0
    return await step(conn, table, f"{column} < ?", (value,))


async def _prune_gateway_dedupe(conn: Any, cutoff: str, *, step: Any) -> int:
    """Drop old gateway deduplication keys in bounded transactions."""
    if not await _table_exists(conn, "kv"):
        return 0
    return await step(conn, "kv", "key LIKE ? AND updated_at < ?",
                      (GATEWAY_DEDUPE_PREFIX + "%", cutoff))


async def _cap_tool_rows(
    conn: Any, *, cutoff: str, cap: int, keep_recent_turns: int, marker: str,
    dry_run: bool = False, batch_size: int = 50,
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

    columns = "id, conversation_id" if dry_run else "id, conversation_id, content, metadata"
    capped = last = 0
    ceiling = (await (await conn.execute("SELECT MAX(id) FROM messages")).fetchone())[0]
    while ceiling is not None and last < ceiling:
        rows = await (
            await conn.execute(
                f"SELECT {columns} FROM messages "
                "WHERE role='tool' AND created_at < ? AND COALESCE((SELECT chars FROM tool_payload_links WHERE message_id=messages.id), length(content)) > ? "
                f"AND COALESCE(CASE WHEN json_valid(metadata) "
                f"THEN json_extract(metadata,'$.{CAP_MARKER_KEY}') ELSE 0 END, 0) = 0 "
                "AND substr(content, 1, ?) != ? "
                "AND id > ? AND id <= ? ORDER BY id LIMIT ?",
                (cutoff, cap, len(marker), marker, last, ceiling, batch_size),
            )
        ).fetchall()

        if not rows:
            break
        last = int(rows[-1][0])
        before = capped
        for row in rows:
            row_id, conversation_id = int(row[0]), str(row[1] or "")
            if row_id >= floors.get(conversation_id, 2**63 - 1):
                # Inside this conversation's recent-turn floor: keep verbatim.
                continue
            if dry_run:
                capped += 1
                continue
            content = str(row[2] or "")
            try:
                metadata = json.loads(row[3] or "{}")
            except (TypeError, ValueError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            link = await (await conn.execute(
                "SELECT digest, chars FROM tool_payload_links WHERE message_id=?", (row_id,)
            )).fetchone()
            name = str(metadata.get("name") or metadata.get("tool") or "tool")
            metadata.update({
                CAP_MARKER_KEY: True,
                "tool_name": name,
                "original_chars": link[1] if link else len(content),
                "content_digest": link[0][:16] if link else digest(content),
                "capped_at": datetime.now(UTC).isoformat(),
            })
            text = _capped_text(marker, name, content, metadata["content_digest"], cap)
            cursor = await conn.execute(
                "UPDATE messages SET content=?, metadata=? WHERE id=? AND role='tool' "
                "AND content=? AND metadata=? AND conversation_id=? AND created_at < ?",
                (text, json.dumps(metadata, default=str), row_id, row[2], row[3], conversation_id, cutoff),
            )
            capped += cursor.rowcount
        if not dry_run and conn.in_transaction:
            await _commit_batch(conn, "messages", capped - before, capped)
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

"""Durable-state maintenance: retention pruning and tool-output capping.

Every durable table here is append-only by design, so without a periodic pass
the database outgrows the conversations it holds. This module is the one
implementation of that pass:

* :func:`run_retention` deletes only terminal, old rows and keeps anything an
  open task, a pending delivery or a live goal still needs.
* :func:`cap_tool_outputs` bounds what old tool results cost in durable
  history: the newest turns stay verbatim, older large results are replaced by
  a short marker that still records the tool name, original size and digest.

Both are idempotent: a second run over already-pruned state deletes and
rewrites nothing, so the nightly schedule and a manual ``leo maintenance``
can run back to back without double counting or losing text twice.

Nothing here rewrites conversation text. Only ``tool`` rows are capped, and
the transcript's user/assistant turns are never touched.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping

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

#: Metadata keys a capped tool row carries so it can still be audited.
CAP_MARKER_KEY = "tool_output_capped"
DEFAULT_CAP_MARKER = "[tool output capped by retention]"


def _iso(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def _in_clause(values: tuple[str, ...]) -> str:
    return ",".join("?" for _ in values)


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
class RetentionReport:
    """Counts deleted or rewritten per table, plus reclaimed page estimate."""

    counts: dict[str, int] = field(default_factory=dict)
    reclaimed_bytes: int = 0
    page_size: int = 0
    free_pages: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.counts,
            "reclaimed_bytes": self.reclaimed_bytes,
            "page_size": self.page_size,
            "free_pages": self.free_pages,
        }


async def _reclaimable(conn: Any) -> tuple[int, int]:
    """(page_size, free_pages) so the caller can report reclaimable space.

    This codebase never runs VACUUM, so deleting rows only returns pages to
    SQLite's freelist. Reporting the free pages is honest; running a blocking
    VACUUM inside a live turn would not be.
    """
    page_size = 0
    free = 0
    try:
        row = await (await conn.execute("PRAGMA page_size")).fetchone()
        page_size = int(row[0]) if row else 0
        row = await (await conn.execute("PRAGMA freelist_count")).fetchone()
        free = int(row[0]) if row else 0
    except Exception:  # noqa: BLE001 - reporting must never fail the pass
        return 0, 0
    return page_size, free


async def run_retention(settings: Any) -> RetentionReport:
    """Prune old terminal state and cap bulky payloads.

    ``settings`` is ``Settings`` (only ``settings.storage`` is read). The
    defaults are conservative: 30 days of events, 14 of deliveries, 180 of
    terminal tasks, and tool output capped only after 30 days.
    """
    cfg = getattr(settings, "storage", None)
    if cfg is None:
        return RetentionReport()

    event_cutoff = _iso(int(cfg.event_days))
    delivery_cutoff = _iso(int(cfg.delivery_days))
    task_cutoff = _iso(int(cfg.task_days))
    tool_cutoff = _iso(int(cfg.tool_content_days))
    payload_cap = int(cfg.task_payload_chars)
    tool_cap = int(cfg.tool_content_chars)
    keep_recent_turns = int(getattr(cfg, "tool_keep_recent_turns", 40))
    counts = {
        "events": 0, "deliveries": 0, "outbox": 0, "tasks": 0,
        "messages": 0, "usage": 0,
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

    return RetentionReport(
        counts=counts, reclaimed_bytes=page_size * free_pages,
        page_size=page_size, free_pages=free_pages,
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
    "cap_tool_outputs_sync",
    "RetentionReport",
    "LIVE_TASK_STATUSES",
    "PENDING_DELIVERY_STATUSES",
    "TERMINAL_DELIVERY_STATUSES",
    "CAP_MARKER_KEY",
    "DEFAULT_CAP_MARKER",
    "digest",
]

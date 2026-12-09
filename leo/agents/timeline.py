"""One unified, bounded activity timeline over LEO's durable records.

The operator agent's activity view is a read-only projection over five
existing sources of truth: ``tasks``, ``agent_runs``, ``schedules``,
``approvals`` and ``audit_log``. Nothing is copied into a second table; every
entry keeps a stable id and ids back to its source row, and pagination is a
keyset cursor over ``(timestamp, kind, source id)`` so a page boundary can
never skip or repeat an entry.

Ordering uses the stored timestamp text (newest first). All LEO writers use
UTC ISO-8601 via :func:`leo.contracts.utcnow`, so text order is time order; a
missing timestamp falls back to the row's creation time inside SQL, exactly as
the Python projection does.
"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timezone
from typing import Any

from .. import db

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_CURSOR_CHARS = 512
MAX_TITLE_CHARS = 160
MAX_STATUS_CHARS = 80
# The five durable sources this projection reads, in stable display order.
KINDS: tuple[str, ...] = ("task", "agent_run", "schedule", "approval", "audit")


class ActivityCursorError(ValueError):
    """The opaque ``before`` cursor is malformed or from another shape."""


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _item(
    kind: str,
    source_id: Any,
    *,
    title: Any,
    status: Any,
    timestamp: Any,
    links: dict[str, Any],
    source_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One timeline entry: stable id, kind, title, status, time and links."""
    source = {"kind": kind, "id": str(source_id)}
    for key, value in (source_extra or {}).items():
        if value not in (None, ""):
            source[key] = value
    return {
        "id": f"{kind}:{source_id}",
        "kind": kind,
        "title": _clip(title, MAX_TITLE_CHARS),
        "status": _clip(status, MAX_STATUS_CHARS),
        "timestamp": "" if timestamp is None else str(timestamp),
        "links": {key: value for key, value in links.items() if value not in (None, "")},
        "source": source,
    }


def _sort_key(item: dict[str, Any]) -> tuple[str, str, str]:
    return (item["timestamp"], item["kind"], item["source"]["id"])


def _encode_cursor(item: dict[str, Any]) -> str:
    raw = json.dumps(
        {
            "ts": item["timestamp"],
            "kind": item["kind"],
            "id": item["source"]["id"],
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(value: str | None) -> tuple[str, str, str] | None:
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    if len(text) > MAX_CURSOR_CHARS:
        raise ActivityCursorError("before cursor is too long")
    try:
        padded = text + "=" * (-len(text) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, TypeError, UnicodeError):
        # Convenience form: an ISO-8601 instant means "strictly older than
        # this moment". The empty kind/id sort below every real entry at the
        # same instant, so entries at exactly that instant are excluded.
        instant = _iso_instant(text)
        if instant is None:
            raise ActivityCursorError(
                "before must be a cursor returned by this endpoint or an ISO timestamp"
            ) from None
        return instant, "", ""
    if not isinstance(data, dict):
        raise ActivityCursorError("before must be a cursor returned by this endpoint")
    ts, kind, source_id = data.get("ts"), data.get("kind"), data.get("id")
    if (
        not isinstance(ts, str)
        or kind not in KINDS
        or not isinstance(source_id, str)
        or not source_id
    ):
        raise ActivityCursorError("before must be a cursor returned by this endpoint")
    return ts, kind, source_id


def _iso_instant(value: str) -> str | None:
    """Normalize an ISO timestamp to the stored ``utcnow`` shape, or None."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _cursor_clause(
    timestamp_expr: str, id_expr: str, cursor: tuple[str, str, str] | None
) -> tuple[str, list[Any]]:
    """Exact keyset filter for one source (same tuple order as the merge)."""
    if cursor is None:
        return "", []
    timestamp, _kind, source_id = cursor
    return (
        f"WHERE ({timestamp_expr} < ? OR "
        f"({timestamp_expr} = ? AND {id_expr} < ?))",
        [timestamp, timestamp, source_id],
    )


async def _tasks(limit: int, cursor: tuple[str, str, str] | None) -> list[dict[str, Any]]:
    timestamp = "COALESCE(NULLIF(updated_at,''), created_at)"
    where, params = _cursor_clause(timestamp, "id", cursor)
    rows = await db.fetchall(
        "SELECT id, objective, status, owner_agent, created_at, updated_at "
        f"FROM tasks {where} ORDER BY {timestamp} DESC, id DESC LIMIT ?",
        [*params, limit],
    )
    return [
        _item(
            "task",
            row["id"],
            title=row["objective"] or "Task",
            status=row["status"],
            timestamp=row["updated_at"] or row["created_at"],
            links={"task_id": row["id"], "href": f"/tasks/{row['id']}"},
            source_extra={"owner_agent": row["owner_agent"]},
        )
        for row in rows
    ]


async def _agent_runs(
    limit: int, cursor: tuple[str, str, str] | None
) -> list[dict[str, Any]]:
    timestamp = "COALESCE(NULLIF(ar.finished_at,''), ar.started_at)"
    where, params = _cursor_clause(timestamp, "ar.id", cursor)
    rows = await db.fetchall(
        "SELECT ar.id, ar.agent_id, ar.task_id, ar.status, ar.started_at, "
        "ar.finished_at, t.objective AS task_objective "
        f"FROM agent_runs ar LEFT JOIN tasks t ON t.id = ar.task_id {where} "
        f"ORDER BY {timestamp} DESC, ar.id DESC LIMIT ?",
        [*params, limit],
    )
    return [
        _item(
            "agent_run",
            row["id"],
            title=row["task_objective"] or f"{row['agent_id']} run",
            status=row["status"],
            timestamp=row["finished_at"] or row["started_at"],
            links={
                "agent_run_id": row["id"],
                "agent_id": row["agent_id"],
                "task_id": row["task_id"],
            },
            source_extra={"agent_id": row["agent_id"]},
        )
        for row in rows
    ]


async def _schedules(
    limit: int, cursor: tuple[str, str, str] | None
) -> list[dict[str, Any]]:
    timestamp = "COALESCE(NULLIF(last_run_at,''), created_at)"
    where, params = _cursor_clause(timestamp, "id", cursor)
    rows = await db.fetchall(
        "SELECT id, name, kind, status, enabled, next_run_at, last_run_at, created_at "
        f"FROM schedules {where} ORDER BY {timestamp} DESC, id DESC LIMIT ?",
        [*params, limit],
    )
    return [
        _item(
            "schedule",
            row["id"],
            title=row["name"] or row["id"],
            status=row["status"] or ("active" if row["enabled"] else "paused"),
            timestamp=row["last_run_at"] or row["created_at"],
            links={"schedule_id": row["id"], "href": "/schedules"},
            source_extra={
                "schedule_type": row["kind"],
                "next_run_at": row["next_run_at"],
            },
        )
        for row in rows
    ]


async def _approvals(
    limit: int, cursor: tuple[str, str, str] | None
) -> list[dict[str, Any]]:
    timestamp = "COALESCE(NULLIF(resolved_at,''), created_at)"
    where, params = _cursor_clause(timestamp, "id", cursor)
    rows = await db.fetchall(
        "SELECT id, status, action, resource, risk, actor, requested_by, "
        "created_at, resolved_at "
        f"FROM approvals {where} ORDER BY {timestamp} DESC, id DESC LIMIT ?",
        [*params, limit],
    )
    return [
        _item(
            "approval",
            row["id"],
            title=(row["action"] or "Approval")
            + (f" · {row['resource']}" if row["resource"] else ""),
            status=row["status"],
            timestamp=row["resolved_at"] or row["created_at"],
            links={"approval_id": row["id"], "href": "/approvals"},
            source_extra={"action": row["action"], "risk": row["risk"]},
        )
        for row in rows
    ]


async def _audit(limit: int, cursor: tuple[str, str, str] | None) -> list[dict[str, Any]]:
    # audit ids are integers; the merged order compares stable ids as text, so
    # the SQL filter casts too or SQLite's type ordering would disagree.
    where, params = _cursor_clause("ts", "CAST(id AS TEXT)", cursor)
    rows = await db.fetchall(
        "SELECT id, ts, actor, action, resource, risk, decision "
        f"FROM audit_log {where} ORDER BY ts DESC, CAST(id AS TEXT) DESC LIMIT ?",
        [*params, limit],
    )
    return [
        _item(
            "audit",
            row["id"],
            title=(row["action"] or "Audit") + (f" · {row['resource']}" if row["resource"] else ""),
            status=row["decision"],
            timestamp=row["ts"],
            links={"audit_id": str(row["id"]), "href": "/audit"},
            source_extra={"actor": row["actor"], "risk": row["risk"]},
        )
        for row in rows
    ]


async def unified_activity(
    *, limit: int = DEFAULT_LIMIT, before: str | None = None
) -> dict[str, Any]:
    """Newest-first merged timeline, bounded and keyset-paginated.

    ``before`` is the opaque ``next_before`` cursor from a previous page.
    Each source is asked for at most ``limit + 1`` rows after the cursor, so
    the whole call reads at most ``5 * (limit + 1)`` rows and ``has_more`` is
    exact rather than a guess.
    """
    try:
        bounded = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit must be an integer") from exc
    if bounded < 1:
        raise ValueError("limit must be >= 1")
    bounded = min(bounded, MAX_LIMIT)
    cursor = _decode_cursor(before)
    fetch = bounded + 1
    groups = await asyncio.gather(
        _tasks(fetch, cursor),
        _agent_runs(fetch, cursor),
        _schedules(fetch, cursor),
        _approvals(fetch, cursor),
        _audit(fetch, cursor),
    )
    items = [item for group in groups for item in group]
    items.sort(key=_sort_key, reverse=True)
    if cursor is not None:
        # The SQL filter is exact per source; this repeats it on the merged
        # order so a future source mistake can never leak a repeated entry.
        items = [item for item in items if _sort_key(item) < cursor]
    page = items[:bounded]
    has_more = len(items) > bounded
    return {
        "items": page,
        "limit": bounded,
        "has_more": has_more,
        "next_before": _encode_cursor(page[-1]) if has_more and page else None,
        "kinds": list(KINDS),
    }

"""Mid-turn steering: durable operator corrections, applied at a safe boundary.

A running turn is the only thing that can apply a correction to itself. The
API and the ``/steer`` slash command therefore never touch the live request:
they write a ``turn_steers`` row, and the turn claims it right before its next
model call. The claim happens inside one ``BEGIN IMMEDIATE`` transaction, so
two workers racing for the same row cannot both apply it.

The boundary matters as much as the durability. A claim is only ever attempted
at the top of the model loop, after every tool call of the previous round has
its result appended: a steer can never land between a ``tool_use`` and its
``tool_result``, and existing tool results are never reordered.

If the run ends before a pending steer is claimed, the steer is marked
``cancelled``: no run remains that could apply it, and leaving it pending would
silently steer some later, unrelated turn.
"""

from __future__ import annotations

import json
from typing import Any

from .. import db
from ..contracts import new_id, utcnow

STEER_PENDING = "pending"
STEER_APPLIED = "applied"
STEER_CANCELLED = "cancelled"
# A follow-up the turn never reached: its parked turn is back on the queue.
STEER_RELEASED = "released"

# A plain follow-up is the same durable row with a different intent: the user
# wrote it mid-turn and it must join that turn instead of becoming a new one.
KIND_STEER = "steer"
KIND_FOLLOWUP = "followup"
KIND_BACKGROUND = "background"
# Kinds that belong to a message the user has no other copy of: they are never
# cancelled when a turn ends, so the next turn still handles them.
SURVIVES_TURN_END = (KIND_FOLLOWUP, KIND_BACKGROUND)


def steer_kind(item: Any) -> str:
    """The recorded kind of a steer row ('steer' unless marked follow-up)."""
    metadata = item.get("metadata") if isinstance(item, dict) else None
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata or "{}")
        except (TypeError, ValueError):
            metadata = {}
    kind = str((metadata or {}).get("kind") or "") if isinstance(metadata, dict) else ""
    return kind or KIND_STEER

# One model boundary consumes a bounded batch; a burst of corrections must not
# grow a single request without limit.
DEFAULT_CLAIM_LIMIT = 20
# A steer rides in every remaining request of its turn, so it is bounded like
# an ordinary chat message (the HTTP route declares the same cap).
MAX_STEER_CHARS = 8000


def _row(record: Any) -> dict[str, Any]:
    item = dict(record)
    raw = item.get("metadata")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "{}")
        except (TypeError, ValueError):
            parsed = {}
        item["metadata"] = parsed if isinstance(parsed, dict) else {}
    return item


async def enqueue_steer(
    conversation_id: str,
    content: str,
    *,
    run_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> str:
    """Record one operator correction. Returns its durable id.

    No turn has to be running: if none is, the next turn claims it before its
    first model call, which is the same "apply at a boundary" rule.
    """
    text = str(content or "").strip()
    if not text:
        raise ValueError("steer content must not be empty")
    if len(text) > MAX_STEER_CHARS:
        raise ValueError(f"steer content exceeds {MAX_STEER_CHARS} characters")
    conversation = str(conversation_id or "").strip()
    if not conversation:
        raise ValueError("steer needs a conversation id")
    steer_id = new_id("steer")
    await db.execute(
        "INSERT INTO turn_steers(id,conversation_id,run_id,created_at,content,status,metadata) "
        "VALUES(?,?,?,?,?,?,?)",
        (steer_id, conversation, run_id or None, utcnow(), text,
         STEER_PENDING, json.dumps(dict(metadata or {}), default=str)),
    )
    return steer_id


async def claim_pending_steers(
    conversation_id: str,
    *,
    run_id: str | None = None,
    limit: int = DEFAULT_CLAIM_LIMIT,
) -> list[dict[str, Any]]:
    """Atomically claim this conversation's pending steers, oldest first.

    The select and the status flip share one immediate write transaction, so
    concurrent claims serialize: exactly one caller receives any given row.
    """
    conversation = str(conversation_id or "").strip()
    if not conversation:
        return []
    bounded = max(1, min(int(limit), 100))
    now = utcnow()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT id,content,created_at,metadata FROM turn_steers "
            "WHERE conversation_id=? AND status=? "
            "ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (conversation, STEER_PENDING, bounded),
        )
        rows = list(await cursor.fetchall())
        if not rows:
            return []
        ids = [str(row["id"]) for row in rows]
        placeholders = ",".join("?" for _ in ids)
        await conn.execute(
            "UPDATE turn_steers SET status=?, applied_at=?, run_id=COALESCE(?, run_id) "
            f"WHERE id IN ({placeholders}) AND status=?",
            (STEER_APPLIED, now, run_id or None, *ids, STEER_PENDING),
        )
        return [_row(row) for row in rows]


async def cancel_pending_steers(conversation_id: str) -> int:
    """Mark unclaimed steers cancelled because their run is over.

    Returns how many rows moved. Only ``pending`` rows are touched: a steer the
    turn already applied is a fact of that run's request and stays applied.
    Follow-ups and background results are exempt: the user's message has no
    other copy waiting in the queue, so the next turn claims them before its
    first model call instead of losing them.
    """
    conversation = str(conversation_id or "").strip()
    if not conversation:
        return 0
    cursor = await db.execute(
        "UPDATE turn_steers SET status=? WHERE conversation_id=? AND status=? "
        "AND COALESCE(json_extract(metadata,'$.kind'),'') NOT IN (?,?)",
        (STEER_CANCELLED, conversation, STEER_PENDING, *SURVIVES_TURN_END),
    )
    return int(getattr(cursor, "rowcount", 0) or 0)


async def list_steers(
    conversation_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Recent steers for a conversation, newest first (bounded)."""
    bounded = max(1, min(int(limit), 100))
    rows = await db.fetchall(
        "SELECT id,conversation_id,run_id,created_at,content,status,applied_at,metadata "
        "FROM turn_steers WHERE conversation_id=? "
        "ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (str(conversation_id or ""), bounded),
    )
    return [_row(row) for row in rows]


async def pending_followups(
    conversation_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Follow-ups a finished turn never reached, oldest first."""
    return await _pending_of_kind(conversation_id, KIND_FOLLOWUP, limit=limit)


async def pending_background(
    conversation_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Background results a finished turn never reached, oldest first."""
    return await _pending_of_kind(conversation_id, KIND_BACKGROUND, limit=limit)


async def _pending_of_kind(
    conversation_id: str, kind: str, *, limit: int
) -> list[dict[str, Any]]:
    bounded = max(1, min(int(limit), 100))
    rows = await db.fetchall(
        "SELECT id,conversation_id,created_at,content,status,metadata "
        "FROM turn_steers WHERE conversation_id=? AND status=? "
        "AND json_extract(metadata,'$.kind')=? "
        "ORDER BY created_at ASC, rowid ASC LIMIT ?",
        (str(conversation_id or ""), STEER_PENDING, kind, bounded),
    )
    return [_row(row) for row in rows]


async def release_steer(steer_id: str) -> bool:
    """Atomically retire a steer whose turn fallback already handled it.

    Returns False when another turn already claimed it (status is no longer
    ``pending``), so only one path ever acts on the same row.
    """
    cursor = await db.execute(
        "UPDATE turn_steers SET status=?, applied_at=? WHERE id=? AND status=?",
        (STEER_RELEASED, utcnow(), str(steer_id), STEER_PENDING),
    )
    return int(getattr(cursor, "rowcount", 0) or 0) == 1

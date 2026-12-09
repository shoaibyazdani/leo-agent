"""SQLite persistence for standing goals.

The ``goals`` table is owned by this module (see :mod:`leo.db` for the schema).
A goal is either ``conversation``-scoped (one chat owns it and the post-turn
judge loop drives it) or ``operator``-scoped (one row in the global list, with
an optional conversation link used only for transcript context). Queries that
feed the chat loop are conversation-scoped so one chat can never read or mutate
another's goal. Rows are projected into :class:`leo.contracts.GoalRecord`
instead of leaking raw SQLite values to the service and tools.
"""

from __future__ import annotations

import json
from typing import Any

from .. import db
from ..contracts import GoalRecord, GoalStatus, utcnow

# Columns the service may change after creation. Identity and creation time are
# deliberately absent: a goal is never re-keyed or back-dated.
UPDATABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "text",
        "status",
        "criteria",
        "continuation_count",
        "max_continuations",
        "token_budget",
        "tokens_used",
        "last_reason",
        "last_confidence",
        "metadata",
        "updated_at",
        "completed_at",
    }
)

_JSON_COLUMNS = frozenset({"criteria", "metadata"})
_SELECT = (
    "SELECT id,conversation_id,scope,text,status,criteria,continuation_count,"
    "max_continuations,token_budget,tokens_used,last_reason,last_confidence,"
    "metadata,created_at,updated_at,completed_at FROM goals"
)


def _json_load(value: Any, fallback: Any) -> Any:
    if value is None or value == "":
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _record(row: Any) -> GoalRecord:
    data = dict(row)
    criteria = _json_load(data.get("criteria"), [])
    data["criteria"] = [str(item) for item in criteria] if isinstance(criteria, list) else []
    metadata = _json_load(data.get("metadata"), {})
    data["metadata"] = metadata if isinstance(metadata, dict) else {}
    return GoalRecord.model_validate(data)


def _encode(column: str, value: Any) -> Any:
    if column in _JSON_COLUMNS:
        return _json_dump(value)
    if column == "status" and isinstance(value, GoalStatus):
        return value.value
    if column == "scope":
        return getattr(value, "value", value)
    return value


class GoalStore:
    """CRUD over the durable ``goals`` table."""

    async def get(self, goal_id: str) -> GoalRecord | None:
        row = await db.fetchone(f"{_SELECT} WHERE id=?", (goal_id,))
        return _record(row) if row is not None else None

    async def current(self, conversation_id: str) -> GoalRecord | None:
        """The newest live (active or paused) conversation goal for one chat.

        Operator goals are excluded even when they link the conversation: they
        belong to the operator list and must never hijack a chat's judge loop.
        """
        row = await db.fetchone(
            f"{_SELECT} WHERE conversation_id=? AND scope='conversation' "
            "AND status IN (?,?) ORDER BY created_at DESC, id DESC LIMIT 1",
            (conversation_id, GoalStatus.ACTIVE.value, GoalStatus.PAUSED.value),
        )
        return _record(row) if row is not None else None

    async def latest(self, conversation_id: str) -> GoalRecord | None:
        """The newest conversation goal of any status, for status displays."""
        row = await db.fetchone(
            f"{_SELECT} WHERE conversation_id=? AND scope='conversation' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (conversation_id,),
        )
        return _record(row) if row is not None else None

    async def list(
        self,
        *,
        conversation_id: str | None = None,
        scope: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[GoalRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id=?")
            params.append(conversation_id)
        if scope:
            clauses.append("scope=?")
            params.append(str(scope))
        if status:
            clauses.append("status=?")
            params.append(str(status))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = await db.fetchall(
            f"{_SELECT}{where} ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, max(1, min(int(limit), 1000))),
        )
        return [_record(row) for row in rows]

    async def insert(self, goal: GoalRecord) -> GoalRecord:
        await db.execute(
            "INSERT INTO goals(id,conversation_id,text,scope,status,criteria,"
            "continuation_count,max_continuations,token_budget,tokens_used,"
            "last_reason,last_confidence,metadata,created_at,updated_at,completed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                goal.id, goal.conversation_id, goal.text,
                _encode("scope", goal.scope),
                _encode("status", goal.status), _encode("criteria", goal.criteria),
                goal.continuation_count, goal.max_continuations, goal.token_budget,
                goal.tokens_used, goal.last_reason, goal.last_confidence,
                _encode("metadata", goal.metadata), goal.created_at,
                goal.updated_at, goal.completed_at,
            ),
        )
        stored = await self.get(goal.id)
        if stored is None:  # pragma: no cover - insert just succeeded
            raise RuntimeError("goal row disappeared after insert")
        return stored

    async def update(self, goal_id: str, **changes: Any) -> GoalRecord | None:
        unknown = set(changes) - UPDATABLE_COLUMNS
        if unknown:
            raise ValueError(f"cannot update goal columns: {sorted(unknown)}")
        if not changes:
            return await self.get(goal_id)
        changes.setdefault("updated_at", utcnow())
        assignments = ", ".join(f"{column}=?" for column in changes)
        values = [_encode(column, value) for column, value in changes.items()]
        await db.execute(
            f"UPDATE goals SET {assignments} WHERE id=?", (*values, goal_id)
        )
        return await self.get(goal_id)

    async def recent_messages(
        self, conversation_id: str, *, limit: int = 12
    ) -> list[dict[str, str]]:
        """Bounded transcript tail used when a caller supplies no turn text.

        Read-only projection of the conversation's durable messages: the judge
        needs the actual exchange, not just the goal text, to decide anything.
        """
        rows = await db.fetchall(
            "SELECT role,content FROM messages WHERE conversation_id=? "
            "AND role IN ('user','assistant') ORDER BY id DESC LIMIT ?",
            (conversation_id, max(1, min(int(limit), 50))),
        )
        return [
            {"role": str(row["role"]), "content": str(row["content"])}
            for row in reversed(rows)
        ]


__all__ = ["GoalStore", "UPDATABLE_COLUMNS"]

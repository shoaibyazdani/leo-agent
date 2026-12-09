"""SQLite persistence for the Ideas inbox.

The ``ideas`` table is owned by this module (see :mod:`leo.db` for the schema).
Rows are projected into :class:`IdeaRecord` instead of leaking raw SQLite
values to the service and tools, and every mutation goes through one bounded
column allowlist.
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import Field

from .. import db
from ..contracts import BaseRecord, new_id, utcnow

# Lifecycle of one idea. ``new`` is the only open state: it is what the cap
# counts and what the inbox shows by default. ``accepted``, ``dismissed`` and
# ``snoozed`` are operator decisions and never come back as fresh suggestions.
STATUSES: tuple[str, ...] = ("new", "accepted", "dismissed", "snoozed")
OPEN_STATUSES: tuple[str, ...] = ("new",)

# Where an idea came from. Generation is limited to the read-only sources it
# is given (memory, goals, events); a chat tool may add one from the chat.
ORIGINS: frozenset[str] = frozenset(
    {"memory", "goal", "event", "schedule", "learning_review", "chat"}
)
GENERATION_ORIGINS: frozenset[str] = frozenset({"memory", "goal", "event"})

MAX_TITLE_CHARS = 160
MAX_PITCH_CHARS = 600
MAX_PROMPT_CHARS = 4_000
MAX_ORIGIN_CHARS = 40

# Columns the service may change after creation. Identity and creation time are
# deliberately absent: an idea is never re-keyed or back-dated.
UPDATABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "origin",
        "title",
        "pitch",
        "prompt",
        "status",
        "recurrence",
        "conversation_id",
        "metadata",
        "updated_at",
    }
)

_JSON_COLUMNS = frozenset({"metadata"})
_SELECT = (
    "SELECT id,created_at,updated_at,origin,title,pitch,prompt,status,"
    "recurrence,conversation_id,metadata FROM ideas"
)

_NORMALIZE = re.compile(r"[^a-z0-9]+")


def normalize_title(title: str) -> str:
    """Case/punctuation-insensitive key used for dedupe and preferences."""
    return _NORMALIZE.sub(" ", str(title or "").casefold()).strip()


class IdeaRecord(BaseRecord):
    """One durable inbox suggestion.

    ``prompt`` is the complete instruction an accept runs through the ordinary
    chat machinery; ``pitch`` is the one-line "why" shown on the card.
    ``conversation_id`` is set only after acceptance actually started a turn.
    """

    id: str = Field(default_factory=lambda: new_id("idea"))
    created_at: str = Field(default_factory=utcnow)
    updated_at: str = Field(default_factory=utcnow)
    origin: str = "memory"
    title: str = ""
    pitch: str = ""
    prompt: str = ""
    status: str = "new"
    recurrence: str | None = None
    conversation_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


def _json_load(value: Any, fallback: Any) -> Any:
    if value is None or value == "":
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _record(row: Any) -> IdeaRecord:
    data = dict(row)
    metadata = _json_load(data.get("metadata"), {})
    data["metadata"] = metadata if isinstance(metadata, dict) else {}
    return IdeaRecord.model_validate(data)


def _encode(column: str, value: Any) -> Any:
    if column in _JSON_COLUMNS:
        return _json_dump(value)
    return value


class IdeaStore:
    """CRUD over the durable ``ideas`` table."""

    async def get(self, idea_id: str) -> IdeaRecord | None:
        row = await db.fetchone(f"{_SELECT} WHERE id=?", (idea_id,))
        return _record(row) if row is not None else None

    async def list(
        self,
        *,
        status: str | None = None,
        origin: str | None = None,
        limit: int = 100,
    ) -> list[IdeaRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status=?")
            params.append(str(status))
        if origin:
            clauses.append("origin=?")
            params.append(str(origin))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = await db.fetchall(
            f"{_SELECT}{where} ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, max(1, min(int(limit), 500))),
        )
        return [_record(row) for row in rows]

    async def count_open(self) -> int:
        placeholders = ",".join("?" for _ in OPEN_STATUSES)
        row = await db.fetchone(
            f"SELECT COUNT(*) AS n FROM ideas WHERE status IN ({placeholders})",
            OPEN_STATUSES,
        )
        return int(row["n"]) if row is not None else 0

    async def title_keys(self) -> set[str]:
        """Normalized titles of every idea ever stored, any status.

        Accepted and dismissed ideas stay in the set on purpose: a preference
        must keep suppressing the same suggestion after the card is gone.
        """
        rows = await db.fetchall("SELECT title FROM ideas")
        return {normalize_title(str(row["title"])) for row in rows}

    async def insert(self, idea: IdeaRecord) -> IdeaRecord:
        await db.execute(
            "INSERT INTO ideas(id,created_at,updated_at,origin,title,pitch,prompt,"
            "status,recurrence,conversation_id,metadata) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                idea.id,
                idea.created_at,
                idea.updated_at,
                idea.origin,
                idea.title,
                idea.pitch,
                idea.prompt,
                idea.status,
                idea.recurrence,
                idea.conversation_id,
                _encode("metadata", idea.metadata),
            ),
        )
        stored = await self.get(idea.id)
        if stored is None:  # pragma: no cover - insert just succeeded
            raise RuntimeError("idea row disappeared after insert")
        return stored

    async def update(self, idea_id: str, **changes: Any) -> IdeaRecord | None:
        unknown = set(changes) - UPDATABLE_COLUMNS
        if unknown:
            raise ValueError(f"cannot update idea columns: {sorted(unknown)}")
        if not changes:
            return await self.get(idea_id)
        changes.setdefault("updated_at", utcnow())
        assignments = ", ".join(f"{column}=?" for column in changes)
        values = [_encode(column, value) for column, value in changes.items()]
        await db.execute(f"UPDATE ideas SET {assignments} WHERE id=?", (*values, idea_id))
        return await self.get(idea_id)

    async def delete(self, idea_id: str) -> bool:
        cursor = await db.execute("DELETE FROM ideas WHERE id=?", (idea_id,))
        return bool(cursor.rowcount)


__all__ = [
    "GENERATION_ORIGINS",
    "IdeaRecord",
    "IdeaStore",
    "MAX_ORIGIN_CHARS",
    "MAX_PITCH_CHARS",
    "MAX_PROMPT_CHARS",
    "MAX_TITLE_CHARS",
    "OPEN_STATUSES",
    "ORIGINS",
    "STATUSES",
    "UPDATABLE_COLUMNS",
    "normalize_title",
]

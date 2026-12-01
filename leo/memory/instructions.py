"""Standing instructions: durable "always/never" rules applied every turn.

Standing instructions are distinct from memories. A memory is a fact that may
be recalled; an instruction is an order that applies without being re-asked and
without an approval card. They live in their own table so the upkeep/merge pass
can never fold an instruction into a fact, and they are rendered above recalled
memories with explicit precedence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from .. import db
from ..contracts import new_id, utcnow
from ..events import EventBus
from .secrets import assert_memory_safe

INSTRUCTION_CHANGED = "memory.instruction_changed"

_MAX_CONTENT = 2000
_MAX_PROMPT_INSTRUCTIONS = 40


def _json_load(value: Any, fallback: Any) -> Any:
    if value is None or value == "":
        return fallback
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return fallback


@dataclass(slots=True)
class StandingInstruction:
    id: str
    content: str
    source: str | None = None
    conversation_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    active: bool = True
    created_at: str = ""
    updated_at: str = ""

    def model_dump(self, mode: str = "json") -> dict[str, Any]:
        return {
            "id": self.id,
            "content": self.content,
            "source": self.source,
            "conversation_id": self.conversation_id,
            "metadata": dict(self.metadata),
            "active": bool(self.active),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()


def _from_row(row: Mapping[str, Any]) -> StandingInstruction:
    return StandingInstruction(
        id=str(row["id"]),
        content=str(row["content"]),
        source=row["source"],
        conversation_id=row["conversation_id"],
        metadata=_json_load(row["metadata"], {}),
        active=bool(row["active"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class InstructionStore:
    """CRUD for durable standing instructions."""

    def __init__(self, events: EventBus | None = None, *, event_bus: EventBus | None = None) -> None:
        self.bus = events or event_bus or EventBus()
        self.event_bus = self.bus

    async def add(
        self,
        content: str,
        *,
        conversation_id: str | None = None,
        source: str | None = "user",
        metadata: Mapping[str, Any] | None = None,
        instruction_id: str | None = None,
    ) -> StandingInstruction:
        text = " ".join(str(content or "").split())[:_MAX_CONTENT]
        if not text:
            raise ValueError("an instruction needs non-empty content")
        assert_memory_safe(text, dict(metadata or {}))
        now = utcnow()
        instruction = StandingInstruction(
            id=instruction_id or new_id("ins"),
            content=text,
            source=source,
            conversation_id=(str(conversation_id).strip() or None) if conversation_id else None,
            metadata=dict(metadata or {}),
            active=True,
            created_at=now,
            updated_at=now,
        )
        await db.execute(
            "INSERT INTO standing_instructions"
            "(id,content,source,conversation_id,metadata,active,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                instruction.id,
                instruction.content,
                instruction.source,
                instruction.conversation_id,
                json.dumps(instruction.metadata, ensure_ascii=False, default=str),
                1,
                instruction.created_at,
                instruction.updated_at,
            ),
        )
        await self._emit("created", instruction)
        return instruction

    async def get(self, instruction_id: str) -> StandingInstruction | None:
        row = await db.fetchone(
            "SELECT * FROM standing_instructions WHERE id=?", (instruction_id,)
        )
        return _from_row(row) if row else None

    async def list(
        self, *, include_inactive: bool = False, limit: int = 200
    ) -> list[StandingInstruction]:
        sql = "SELECT * FROM standing_instructions"
        if not include_inactive:
            sql += " WHERE active=1"
        sql += " ORDER BY created_at, id LIMIT ?"
        rows = await db.fetchall(sql, (max(1, int(limit)),))
        return [_from_row(row) for row in rows]

    async def remove(self, instruction_id: str) -> bool:
        instruction = await self.get(instruction_id)
        if instruction is None:
            return False
        async with db.connection() as conn:
            await conn.execute(
                "DELETE FROM standing_instructions WHERE id=?", (instruction_id,)
            )
        instruction.active = False
        await self._emit("removed", instruction)
        return True

    async def remove_matching(self, text: str, *, limit: int = 1) -> list[str]:
        """Remove instructions whose content matches the words in ``text``.

        Matching is intentionally lexical and local (no model call): the user
        said "forget the instruction about EasyPaisa", so every instruction
        carrying those words is a candidate. The newest match wins when more
        than one exists.
        """
        from .search import tokenize

        stop = {
            "the", "a", "an", "my", "your", "this", "that", "of", "about",
            "for", "to", "please", "leo", "standing", "instruction",
            "instructions", "rule", "rules", "forget", "remove", "drop",
            "delete", "stop", "applying", "and", "or",
        }
        words = {word for word in tokenize(text) if word not in stop}
        if not words:
            return []
        removed: list[str] = []
        for instruction in reversed(await self.list()):
            content_words = set(tokenize(instruction.content))
            if words <= content_words:
                if await self.remove(instruction.id):
                    removed.append(instruction.id)
                    if len(removed) >= max(1, limit):
                        break
        return removed

    async def replace(self, instruction_id: str, content: str) -> StandingInstruction:
        instruction = await self.get(instruction_id)
        if instruction is None:
            raise KeyError(f"unknown instruction: {instruction_id}")
        text = " ".join(str(content or "").split())[:_MAX_CONTENT]
        if not text:
            raise ValueError("an instruction needs non-empty content")
        assert_memory_safe(text)
        now = utcnow()
        await db.execute(
            "UPDATE standing_instructions SET content=?, active=1, updated_at=? WHERE id=?",
            (text, now, instruction_id),
        )
        updated = await self.get(instruction_id)
        assert updated is not None
        await self._emit("updated", updated)
        return updated

    async def find_similar(self, content: str, threshold: float = 0.72) -> StandingInstruction | None:
        from .consolidation import content_similarity

        best: tuple[float, StandingInstruction] | None = None
        for instruction in await self.list():
            score = content_similarity(content, instruction.content)
            if best is None or score > best[0]:
                best = (score, instruction)
        if best is not None and best[0] >= threshold:
            return best[1]
        return None

    async def prompt_block(self, limit: int = _MAX_PROMPT_INSTRUCTIONS) -> str:
        """Render the instruction block included in every turn's system prompt.

        The wording states precedence explicitly: an instruction wins over a
        recalled memory when the two conflict.
        """
        instructions = await self.list(limit=limit)
        if not instructions:
            return ""
        lines = "\n".join(f"- {item.content}" for item in instructions)
        return (
            "STANDING INSTRUCTIONS (from the owner; apply in every chat without "
            "asking again. When one conflicts with a recalled memory, the "
            "instruction wins):\n" + lines
        )

    async def _emit(self, action: str, instruction: StandingInstruction) -> None:
        try:
            await self.bus.emit(
                INSTRUCTION_CHANGED,
                action=action,
                id=instruction.id,
                content=instruction.content,
                conversation_id=instruction.conversation_id,
                inactive=not instruction.active,
                timestamp=utcnow(),
            )
        except Exception:  # noqa: BLE001 - an audit event must not fail the write
            pass


__all__ = [
    "INSTRUCTION_CHANGED",
    "InstructionStore",
    "StandingInstruction",
]

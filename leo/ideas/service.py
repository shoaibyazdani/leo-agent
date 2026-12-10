"""Operator-facing lifecycle of the Ideas inbox.

The service is the only place an idea changes state. Generation may insert
rows, but accepting, dismissing and snoozing are operator decisions: the model
has no tool for them. Acceptance never runs its own chat loop - the host
supplies a ``start_conversation`` callable that routes the idea's prompt
through the ordinary chat machinery and returns the conversation id.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import db
from ..config import IdeasConfig
from ..contracts import utcnow
from ..logging import get_logger
from ..memory.secrets import contains_secret
from .store import (
    MAX_ORIGIN_CHARS,
    MAX_PITCH_CHARS,
    MAX_PROMPT_CHARS,
    MAX_TITLE_CHARS,
    OPEN_STATUSES,
    STATUSES,
    IdeaRecord,
    IdeaStore,
    normalize_title,
)

_LOG = get_logger("ideas")

StartConversation = Callable[[IdeaRecord], Awaitable[str]]

MAX_METADATA_ITEMS = 20
MAX_METADATA_CHARS = 500
MAX_SNOOZE_MINUTES = 60 * 24 * 30


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _clean_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep metadata small and flat: it rides on every row and event."""
    if not isinstance(metadata, Mapping):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in list(metadata.items())[:MAX_METADATA_ITEMS]:
        name = str(key)[:100]
        if isinstance(value, str):
            cleaned[name] = value[:MAX_METADATA_CHARS]
        elif isinstance(value, (int, float, bool)) or value is None:
            cleaned[name] = value
        else:
            cleaned[name] = str(value)[:MAX_METADATA_CHARS]
    return cleaned


class IdeaService:
    """List, add, accept, dismiss and snooze durable ideas."""

    def __init__(
        self,
        settings: Any,
        events: Any = None,
        *,
        store: IdeaStore | None = None,
        generator: Any = None,
    ) -> None:
        self.settings = settings
        self.events = events
        self.store = store or IdeaStore()
        self.generator = generator

    def _config(self) -> IdeasConfig:
        config = getattr(self.settings, "ideas", None)
        return config if isinstance(config, IdeasConfig) else IdeasConfig()

    # ------------------------------------------------------------------ events
    async def _emit(self, topic: str, **payload: Any) -> None:
        """Publish an idea event; observability never fails a state change."""
        emit = getattr(self.events, "emit", None)
        if not callable(emit):
            return
        try:
            await emit(topic, **payload)
        except Exception:  # noqa: BLE001 - the durable row is the authority
            _LOG.exception("idea event could not be published", extra={"event": topic})

    # ------------------------------------------------------------------- reads
    async def get(self, idea_id: str) -> IdeaRecord | None:
        return await self.store.get(str(idea_id))

    async def list(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[IdeaRecord]:
        if status is not None and status not in STATUSES:
            raise ValueError(f"status must be one of: {', '.join(STATUSES)}")
        return await self.store.list(status=status, limit=limit)

    async def open_count(self) -> int:
        return await self.store.count_open()

    # ------------------------------------------------------------------- write
    async def add(
        self,
        *,
        title: str,
        pitch: str,
        prompt: str,
        origin: str = "chat",
        recurrence: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> IdeaRecord:
        """Insert one idea under the same cap/dedupe rules as generation."""
        config = self._config()
        if not config.enabled:
            raise ValueError("the ideas inbox is disabled (ideas.enabled=false)")
        clean_title = " ".join(str(title or "").split())[:MAX_TITLE_CHARS]
        clean_pitch = " ".join(str(pitch or "").split())[:MAX_PITCH_CHARS]
        clean_prompt = str(prompt or "").strip()[:MAX_PROMPT_CHARS]
        clean_origin = str(origin or "chat").strip()[:MAX_ORIGIN_CHARS]
        if not clean_title or not clean_pitch or not clean_prompt:
            raise ValueError("title, pitch and prompt are required")
        if contains_secret(clean_title) or contains_secret(clean_pitch) or contains_secret(clean_prompt):
            raise ValueError("refusing to store a secret as an idea")
        key = normalize_title(clean_title)
        record = IdeaRecord(
            origin=clean_origin,
            title=clean_title,
            pitch=clean_pitch,
            prompt=clean_prompt,
            recurrence=str(recurrence)[:100] if recurrence else None,
            metadata=_clean_metadata(metadata),
        )
        # Cap and dedupe are re-checked under one write transaction so a
        # concurrent generation pass cannot both admit the last slot.
        async with db.transaction():
            if key in await self.store.title_keys():
                raise ValueError("a similar idea already exists")
            if await self.store.count_open() >= config.max_open:
                raise ValueError(
                    f"ideas inbox is full ({config.max_open} open); "
                    "accept or dismiss one first"
                )
            stored = await self.store.insert(record)
        await self._emit(
            "idea.created", idea_id=stored.id, origin=stored.origin,
            title=stored.title,
        )
        return stored

    async def accept(
        self, idea_id: str, start_conversation: StartConversation
    ) -> tuple[IdeaRecord, str]:
        """Route the idea's prompt through chat and mark it accepted.

        ``start_conversation`` is the host's ordinary chat entry point. It is
        called exactly once for a still-open idea; an already-accepted idea
        returns its stored conversation id instead of starting a second turn.
        """
        idea = await self.store.get(str(idea_id))
        if idea is None:
            raise LookupError(f"idea not found: {idea_id}")
        if idea.status == "accepted":
            return idea, str(idea.conversation_id or "")
        if idea.status not in OPEN_STATUSES + ("snoozed",):
            raise ValueError(f"idea is {idea.status}; only an open idea can be accepted")
        conversation_id = str(await start_conversation(idea) or "").strip()
        if not conversation_id:
            raise RuntimeError("chat machinery returned no conversation id")
        metadata = _clean_metadata(
            {**idea.metadata, "accepted_at": utcnow(), "conversation_id": conversation_id}
        )
        updated = await self.store.update(
            idea.id,
            status="accepted",
            conversation_id=conversation_id,
            metadata=metadata,
        )
        if updated is None:  # pragma: no cover - row cannot vanish mid-call
            raise RuntimeError(f"idea {idea.id} disappeared during accept")
        await self._emit(
            "idea.accepted", idea_id=updated.id,
            conversation_id=conversation_id, title=updated.title,
        )
        return updated, conversation_id

    async def dismiss(self, idea_id: str, reason: str = "") -> IdeaRecord:
        """Mark an idea not interested and record the preference.

        The normalized title is written into metadata as well as staying on the
        row, so generation keeps suppressing it even if the card is archived.
        """
        idea = await self.store.get(str(idea_id))
        if idea is None:
            raise LookupError(f"idea not found: {idea_id}")
        if idea.status == "dismissed":
            return idea
        if idea.status == "accepted":
            raise ValueError("an accepted idea cannot be dismissed")
        metadata = _clean_metadata(
            {
                **idea.metadata,
                "preference": "not_interested",
                "title_key": normalize_title(idea.title),
                "dismissed_at": utcnow(),
                "reason": str(reason or "")[:MAX_METADATA_CHARS],
            }
        )
        updated = await self.store.update(
            idea.id, status="dismissed", metadata=metadata
        )
        if updated is None:  # pragma: no cover
            raise RuntimeError(f"idea {idea.id} disappeared during dismiss")
        await self._emit(
            "idea.dismissed", idea_id=updated.id, title=updated.title,
            title_key=metadata["title_key"],
        )
        return updated

    async def snooze(self, idea_id: str, minutes: int = 60) -> IdeaRecord:
        """Park an idea for a bounded time without losing it."""
        idea = await self.store.get(str(idea_id))
        if idea is None:
            raise LookupError(f"idea not found: {idea_id}")
        if idea.status in ("accepted", "dismissed"):
            raise ValueError(f"idea is {idea.status}; it cannot be snoozed")
        span = _clamp(minutes, 1, MAX_SNOOZE_MINUTES, 60)
        until = (
            datetime.now(timezone.utc) + timedelta(minutes=span)
        ).isoformat()
        metadata = _clean_metadata(
            {**idea.metadata, "snoozed_until": until, "snooze_minutes": span}
        )
        updated = await self.store.update(
            idea.id, status="snoozed", metadata=metadata
        )
        if updated is None:  # pragma: no cover
            raise RuntimeError(f"idea {idea.id} disappeared during snooze")
        await self._emit(
            "idea.snoozed", idea_id=updated.id, until=until, minutes=span
        )
        return updated

    async def generate(self) -> dict[str, Any]:
        """Run the bounded generation pass when a generator is wired."""
        if self.generator is None:
            raise RuntimeError("idea generation is not wired for this service")
        return await self.generator.generate()


__all__ = ["IdeaService", "MAX_SNOOZE_MINUTES", "StartConversation"]

"""Recall answers with provenance: fact, when, where from, and confidence."""

from __future__ import annotations

from datetime import datetime
from typing import Sequence

from ..contracts import MemoryRecord, MemoryScope
from .secrets import redact_secrets


def _when(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return "an unknown date"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:10]
    return parsed.date().isoformat()


def _origin(record: MemoryRecord) -> str:
    if record.scope == MemoryScope.CONVERSATION:
        return f"chat {str(record.conversation_id or '')[:8]}"
    return "shared across your chats"


def provenance_line(record: MemoryRecord) -> str:
    """One line: the fact plus date, origin and stored confidence."""
    confidence = max(0.0, min(1.0, float(record.confidence)))
    return (
        f"- {redact_secrets(record.content)} (learned {_when(record.created_at)}; "
        f"from {_origin(record)}; confidence {confidence:.2f})"
    )


def format_recall(topic: str, records: Sequence[MemoryRecord]) -> str:
    """Render a real answer from the memory store, or say nothing is known."""
    topic = " ".join(str(topic or "").split())
    if not records:
        return f"I don't have anything stored about {topic}."
    header = (
        f"Here is what I remember about {topic}:"
        if len(records) > 1
        else f"Here is what I remember about {topic}:"
    )
    return "\n".join([header, *(provenance_line(record) for record in records)])


__all__ = ["format_recall", "provenance_line"]

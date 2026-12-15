"""Recall answers with provenance: fact, when, where from, and confidence."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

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


def provenance_line(record: MemoryRecord, *, details: Any = None) -> str:
    """One line: the fact plus date, origin and stored confidence.

    ``details`` optionally carries an authorized
    :class:`~leo.memory.provenance.MemoryProvenance`. When it proves the record
    is no longer available (or not available to this caller), only that
    content-free statement is rendered -- stale recall text is never repeated.
    An available record keeps the existing line and gains a bounded attribution
    suffix (source, scope, correction reference).
    """
    if details is not None and getattr(details, "available", None) is False:
        line = getattr(details, "line", None)
        if callable(line):
            return str(line())
    confidence = max(0.0, min(1.0, float(record.confidence)))
    text = (
        f"- {redact_secrets(record.content)} (learned {_when(record.created_at)}; "
        f"from {_origin(record)}; confidence {confidence:.2f})"
    )
    if details is not None:
        attributes = getattr(details, "attributes", None)
        if callable(attributes):
            text += str(attributes() or "")
    return text


def format_recall(
    topic: str,
    records: Sequence[MemoryRecord],
    *,
    details: Mapping[str, Any] | None = None,
) -> str:
    """Render a real answer from the memory store, or say nothing is known.

    ``details`` maps a memory id to its authorized provenance. Omitting it
    preserves the original output exactly.
    """
    topic = " ".join(str(topic or "").split())
    if not records:
        return f"I don't have anything stored about {topic}."
    header = f"Here is what I remember about {topic}:"
    attribution = details or {}
    return "\n".join(
        [
            header,
            *(
                provenance_line(record, details=attribution.get(record.id))
                for record in records
            ),
        ]
    )


__all__ = ["format_recall", "provenance_line"]

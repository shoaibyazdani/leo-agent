"""Per-request memory-recall control and its durable per-conversation setting.

Recall used to be unconditional: every turn searched durable memory and the
optimizer injected the result into the prompt. This module gives an operator a
way to skip that for one request, or to turn it off for one conversation,
without mutating any stored memory or any global setting.

Precedence, strongest first:

1. **request** -- a flag on the API request / turn options (``memory_recall``).
2. **conversation** -- a durable per-conversation setting, stored in the shared
   ``kv`` table under ``memory:recall:<conversation_id>``. It survives a
   restart and never leaks into another conversation.
3. **global** -- the config default (``context.recall_enabled``).

A request flag is ephemeral by construction: it lives on the turn context, is
read once when the turn assembles its prompt, and is never written back. That is
what makes "off for this request" not persist to the next one.

Every decision is reported as a metric (``leo.memory.recall_skipped`` when
recall is off, ``leo.memory.recall_used`` when it runs) and an event, so a
skipped recall is observable without appearing in the reply text -- the
response stays silent about it.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from .. import db
from ..contracts import utcnow
from ..logging import get_logger

_LOG = get_logger("memory.recall_state")

_PREFIX = "memory:recall:"
SOURCES: tuple[str, ...] = ("request", "conversation", "global")


def _key(conversation_id: str) -> str:
    return f"{_PREFIX}{conversation_id}"


def _bool_or_none(value: Any) -> bool | None:
    # bool is a subclass of int; only an actual bool is an explicit choice.
    return value if isinstance(value, bool) else None


def normalize(value: Any) -> bool | None:
    """Coerce a request/config value to an explicit bool or ``None`` (unset).

    A non-``None`` value that cannot be read as a boolean is treated as unset
    but logged: silently ignoring it (e.g. ``memory_recall: "maybe"``) would
    make a client believe it disabled something it did not.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on", "enable", "enabled"}:
            return True
        if text in {"0", "false", "no", "off", "disable", "disabled"}:
            return False
    result = _bool_or_none(value)
    if result is None:
        _LOG.warning(
            "ignoring unparseable memory-recall value",
            extra={"value": repr(value)[:80], "type": type(value).__name__},
        )
    return result


class RecallState:
    """Read/write the per-conversation recall setting and resolve the turn."""

    # ---- conversation scope ------------------------------------------------
    async def get(self, conversation_id: str | None) -> bool | None:
        """The stored per-conversation setting, or ``None`` when unset."""
        if not conversation_id:
            return None
        row = await db.fetchone(
            "SELECT value FROM kv WHERE key=?", (_key(str(conversation_id)),)
        )
        if not row:
            return None
        try:
            payload = json.loads(row["value"])
        except (TypeError, ValueError):
            return None
        if isinstance(payload, Mapping):
            return _bool_or_none(payload.get("enabled"))
        return _bool_or_none(payload)

    async def set(self, conversation_id: str, enabled: bool | None) -> bool | None:
        """Store (or clear with ``None``) the per-conversation setting."""
        if not conversation_id:
            raise ValueError("a conversation id is required for a recall setting")
        key = _key(str(conversation_id))
        if enabled is None:
            await db.execute("DELETE FROM kv WHERE key=?", (key,))
            return None
        value = normalize(enabled)
        if value is None:
            raise ValueError(
                f"recall setting must be a boolean or null, got {enabled!r}"
            )
        await db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps({"enabled": value}), utcnow()),
        )
        return value

    # ---- effective view ----------------------------------------------------
    async def resolve(
        self,
        conversation_id: str | None,
        *,
        request_value: Any = None,
        default: bool = True,
    ) -> dict[str, Any]:
        """Combine request > conversation > global default.

        ``enabled`` is the effective answer; ``source`` names which level
        decided it (``request``, ``conversation`` or ``global``) so status
        output can be truthful about where a value came from.
        """
        requested = normalize(request_value)
        stored = await self.get(conversation_id)
        if requested is not None:
            enabled, source = requested, "request"
        elif stored is not None:
            enabled, source = stored, "conversation"
        else:
            enabled, source = bool(default), "global"
        return {
            "enabled": enabled,
            "source": source,
            "request": requested,
            "conversation": stored,
            "global": bool(default),
            "conversation_id": conversation_id,
        }


async def record_decision(
    evaluation: Any,
    events: Any,
    *,
    enabled: bool,
    source: str,
    conversation_id: str | None,
    surface: str | None = None,
) -> None:
    """Record a recall decision as a metric and an event.

    Cosmetic/observability only: a broken metric or event sink is logged and
    never fails the turn that made the decision.
    """
    labels = {
        "source": source,
        "conversation_id": conversation_id,
        "surface": surface,
    }
    if evaluation is not None:
        try:
            await evaluation.record(
                "memory.recall_used" if enabled else "memory.recall_skipped",
                1.0,
                {key: value for key, value in labels.items() if value is not None},
            )
        except Exception as exc:  # noqa: BLE001 - observation never breaks a turn
            _LOG.warning("recall metric failed", extra={"error": str(exc)[:200]})
    if events is not None:
        try:
            await events.emit(
                "memory.recall_resolved",
                enabled=enabled,
                source=source,
                conversation_id=conversation_id,
                surface=surface,
            )
        except Exception as exc:  # noqa: BLE001 - an event must not fail a turn
            _LOG.warning("recall event failed", extra={"error": str(exc)[:200]})


__all__ = ["RecallState", "SOURCES", "normalize", "record_decision"]

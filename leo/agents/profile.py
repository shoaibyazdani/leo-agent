"""The operator agent's durable profile and pause/resume lifecycle.

LEO is one operator-facing agent. This module owns the single
``agent_profile`` row (id ``operator``): its display name, optional avatar and
the durable pause flag. The pause flag is not just stored here: every new turn
is admitted through :func:`require_active` (``LeoApp.ask``/``ask_stream`` and
the HTTP chat routes), so a paused agent refuses new work with a clear error
while already-running turns and tool calls continue untouched.

Only the operator row exists (the table's CHECK constraint enforces it), so
there is no multi-user identity model hiding in this module.
"""

from __future__ import annotations

import json
from typing import Any

from .. import db
from ..contracts import utcnow

OPERATOR_ID = "operator"
DEFAULT_NAME = "LEO"
MAX_NAME_CHARS = 80
MAX_AVATAR_CHARS = 512
EDITABLE_FIELDS = frozenset({"name", "avatar"})


class AgentProfileError(ValueError):
    """Invalid profile input (rejected before it reaches SQLite)."""


class AgentPausedError(RuntimeError):
    """A new turn was refused because the operator paused the agent.

    ``code`` is the stable identifier HTTP and stream boundaries can map to a
    409/error event. In-flight work is deliberately unaffected: only the
    admission of *new* turns raises this.
    """

    code = "agent_paused"

    def __init__(self, profile: dict[str, Any] | None = None) -> None:
        super().__init__(
            "The agent is paused by the operator. Resume it with "
            "POST /agent/profile/resume (or the dashboard pause control) "
            "before starting a new turn. Running work is not interrupted."
        )
        self.profile = profile or {}


def _row_to_profile(row: Any) -> dict[str, Any]:
    record = dict(row)
    try:
        metadata = json.loads(record.get("metadata") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    return {
        "id": record.get("id") or OPERATOR_ID,
        "name": record.get("name") or DEFAULT_NAME,
        "avatar": record.get("avatar"),
        "paused": bool(record.get("paused")),
        "created_at": record.get("created_at") or "",
        "updated_at": record.get("updated_at") or "",
        "metadata": metadata if isinstance(metadata, dict) else {},
    }


async def ensure_operator() -> dict[str, Any]:
    """Seed the one operator row idempotently and return it."""
    now = utcnow()
    await db.execute(
        "INSERT OR IGNORE INTO agent_profile"
        "(id,name,avatar,paused,created_at,updated_at,metadata) "
        "VALUES(?,?,NULL,0,?,?,'{}')",
        (OPERATOR_ID, DEFAULT_NAME, now, now),
    )
    row = await db.fetchone("SELECT * FROM agent_profile WHERE id=?", (OPERATOR_ID,))
    return _row_to_profile(row)


async def get_profile() -> dict[str, Any]:
    """The operator profile, seeding the default row on first access."""
    row = await db.fetchone("SELECT * FROM agent_profile WHERE id=?", (OPERATOR_ID,))
    if row is None:
        return await ensure_operator()
    return _row_to_profile(row)


async def is_paused() -> bool:
    """Read the durable pause flag (a missing row means not paused)."""
    row = await db.fetchone(
        "SELECT paused FROM agent_profile WHERE id=?", (OPERATOR_ID,)
    )
    return bool(row is not None and row["paused"])


async def require_active() -> None:
    """Refuse a new turn while the operator has paused the agent.

    This is the turn-admission guard: it runs once at the start of a turn,
    never inside the tool loop, so a pause can never interrupt a tool call
    mid-action. In-flight turns keep running and remain cancellable through
    the existing run/conversation stop endpoints.
    """
    row = await db.fetchone("SELECT * FROM agent_profile WHERE id=?", (OPERATOR_ID,))
    if row is not None and bool(row["paused"]):
        raise AgentPausedError(_row_to_profile(row))


def _bounded_text(
    value: Any, field: str, *, limit: int, allow_empty: bool = False
) -> str:
    if not isinstance(value, str):
        raise AgentProfileError(f"{field} must be text")
    text = value.strip()
    if not text and not allow_empty:
        raise AgentProfileError(f"{field} must not be empty")
    if len(text) > limit:
        raise AgentProfileError(f"{field} must be at most {limit} characters")
    if any(ord(char) < 32 and char not in "\n\t" for char in text):
        raise AgentProfileError(f"{field} contains control characters")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise AgentProfileError(f"{field} contains invalid unicode") from None
    return text


async def _audit(actor: str, action: str, detail: dict[str, Any]) -> None:
    """One durable audit row per profile/pause change (also feeds activity)."""
    await db.execute(
        "INSERT INTO audit_log"
        "(ts,actor,action,resource,risk,decision,reason,metadata) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            utcnow(),
            str(actor or "api"),
            action,
            f"agent:{OPERATOR_ID}",
            "low",
            "allowed",
            "",
            json.dumps(detail, default=str, sort_keys=True),
        ),
    )


async def update_profile(
    changes: dict[str, Any], *, actor: str = "api"
) -> dict[str, Any]:
    """Update display fields only (``name``/``avatar``); never the pause flag."""
    unknown = set(changes) - EDITABLE_FIELDS
    if unknown:
        raise AgentProfileError(
            "only name and avatar can be updated through the profile endpoint"
        )
    if not changes:
        return await get_profile()
    await ensure_operator()
    assignments: list[str] = []
    params: list[Any] = []
    if "name" in changes:
        assignments.append("name=?")
        params.append(_bounded_text(changes["name"], "name", limit=MAX_NAME_CHARS))
    if "avatar" in changes:
        avatar = changes["avatar"]
        if avatar is None:
            assignments.append("avatar=?")
            params.append(None)
        else:
            text = _bounded_text(
                avatar, "avatar", limit=MAX_AVATAR_CHARS, allow_empty=True
            )
            assignments.append("avatar=?")
            params.append(text or None)
    assignments.append("updated_at=?")
    params.append(utcnow())
    params.append(OPERATOR_ID)
    await db.execute(
        f"UPDATE agent_profile SET {', '.join(assignments)} WHERE id=?", params
    )
    await _audit(actor, "agent.profile.update", {"fields": sorted(changes)})
    return await get_profile()


async def set_paused(paused: bool, *, actor: str = "api") -> dict[str, Any]:
    """Pause or resume the operator agent; idempotent and audited on change."""
    current = await get_profile()
    desired = bool(paused)
    if current["paused"] == desired:
        return current
    await db.execute(
        "UPDATE agent_profile SET paused=?, updated_at=? WHERE id=?",
        (1 if desired else 0, utcnow(), OPERATOR_ID),
    )
    await _audit(
        actor, "agent.pause" if desired else "agent.resume", {"paused": desired}
    )
    return await get_profile()

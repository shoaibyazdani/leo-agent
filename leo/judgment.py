"""Judgment pass for proactive look and look-back (issue #426).

Deterministic signals are inputs, not the decision. A model reviews the
candidate items plus learned preferences and either stays silent or
writes one short natural message. Whatever the model returns is
sanitised before it can reach the user: no slash commands, no internal
identifiers, no command menus. Natural replies ("drop it", "not now",
"stop telling me about this") are recorded as durable preferences.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from typing import Any

from . import db
from .contracts import ChatMessage, ModelRequest
from .logging import get_logger

_LOG = get_logger("judgment")

_KV_KEY = "judgment:preferences"
_MAX_MESSAGE_CHARS = 600

_SLASH_COMMAND = re.compile(r"/[a-z][a-z0-9_-]*(?:\s+[a-z][a-z0-9_-]*){0,3}", re.I)
_INTERNAL_ID = re.compile(
    r"\b(?:deleg|task|run|goal|approval|conv|msg)_[0-9a-f]{6,}\b"
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.I,
)
_MENU_LINE = re.compile(
    r"^.*\b(?:dismiss|topic\s+\w+\s+off|stops?\s+(?:this|proactive|look))\b.*$",
    re.I | re.M,
)


def sanitize_user_text(text: Any) -> str:
    """Strip commands, internal ids and menu lines from user-facing text."""
    cleaned = _SLASH_COMMAND.sub("", str(text or ""))
    cleaned = _MENU_LINE.sub("", cleaned)
    cleaned = _INTERNAL_ID.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip(" \n\t-")
    return cleaned[:_MAX_MESSAGE_CHARS].strip()


# -- learned preferences ----------------------------------------------------

async def load_preferences() -> dict[str, Any]:
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (_KV_KEY,))
    try:
        loaded = json.loads(row["value"]) if row else {}
    except (TypeError, ValueError):
        loaded = {}
    if not isinstance(loaded, dict):
        loaded = {}
    loaded.setdefault("muted_topics", [])
    loaded.setdefault("dismissed", [])
    loaded.setdefault("engaged_topics", [])
    return loaded


async def _save_preferences(prefs: dict[str, Any], now: datetime) -> None:
    await db.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        "updated_at=excluded.updated_at",
        (_KV_KEY, json.dumps(prefs), now.astimezone(timezone.utc).isoformat()),
    )


_DROP = re.compile(
    r"\b(drop it|forget it|never ?mind|ignore (it|that)|dismiss|"
    r"not now|leave it|skip it|chor do|rehne do)\b", re.I)
_STOP_TOPIC = re.compile(
    r"\b(stop telling me|stop (this|that|these)|don'?t (tell|show|raise|"
    r"remind) me|no more of (this|these)|band karo)\b", re.I)
_ENGAGE = re.compile(
    r"\b(retry|do it|go ahead|yes|haan|kar do|start it|pick it up)\b", re.I)


def classify_natural_reply(text: Any) -> str | None:
    """'drop' | 'stop_topic' | 'engage' | None for a short natural reply."""
    body = " ".join(str(text or "").split())
    if not body or len(body) > 200 or body.startswith("/"):
        return None
    if _STOP_TOPIC.search(body):
        return "stop_topic"
    if _DROP.search(body):
        return "drop"
    if _ENGAGE.search(body):
        return "engage"
    return None


async def record_natural_reply(
    text: Any, *, topic: str | None, fingerprint: str | None,
    now: datetime | None = None,
) -> str | None:
    """Persist a natural reply as a preference; returns the action taken."""
    action = classify_natural_reply(text)
    if action is None:
        return None
    moment = now or datetime.now(timezone.utc)
    prefs = await load_preferences()
    if action in ("drop", "stop_topic") and fingerprint:
        if fingerprint not in prefs["dismissed"]:
            prefs["dismissed"].append(fingerprint)
    if action == "stop_topic" and topic:
        if topic not in prefs["muted_topics"]:
            prefs["muted_topics"].append(topic)
    if action == "engage" and topic:
        if topic in prefs["muted_topics"]:
            prefs["muted_topics"].remove(topic)
        if topic not in prefs["engaged_topics"]:
            prefs["engaged_topics"].append(topic)
    await _save_preferences(prefs, moment)
    return action


# -- model judgment -----------------------------------------------------------

_SYSTEM = (
    "You decide whether a personal assistant should proactively message "
    "its user. Silence is the default and the right answer most of the "
    "time. Surface an item only if a thoughtful assistant would interrupt "
    "for it now. If you surface one, write one short natural message with "
    "the prepared next step or the single decision needed. Never include "
    "slash commands, menus, buttons, internal ids, or instructions for "
    "managing notifications. Reply with only a JSON object: "
    '{"surface": "<item id or null>", "message": "<text or empty>"}'
)


class ModelJudge:
    """Bounded model judgment; any failure means silence."""

    def __init__(self, provider: Any, *, timeout: float = 30.0) -> None:
        self.provider = provider
        self.timeout = timeout

    async def __call__(
        self, items: list[dict[str, Any]], preferences: dict[str, Any],
    ) -> dict[str, Any] | None:
        if self.provider is None or not items:
            return None
        payload = json.dumps(
            {"items": items, "preferences": preferences}, default=str)[:8000]
        request = ModelRequest(
            messages=[
                ChatMessage(role="system", content=_SYSTEM),
                ChatMessage(role="user", content=payload),
            ],
            max_tokens=300, temperature=0.0, task_category="judgment",
        )
        try:
            response = await asyncio.wait_for(
                self.provider.complete(request), timeout=self.timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - judgment failure = silence
            _LOG.warning("judgment pass failed (%s)", type(exc).__name__)
            return None
        return parse_decision(getattr(response, "content", ""), items)


def parse_decision(
    raw: Any, items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Validate a judge reply; unknown ids and dirty text are rejected."""
    try:
        match = re.search(r"\{.*\}", str(raw or ""), re.S)
        decision = json.loads(match.group(0)) if match else {}
    except (TypeError, ValueError):
        return None
    surface = decision.get("surface")
    if not surface:
        return {"surface": None, "message": ""}
    if str(surface) not in {str(item.get("id")) for item in items}:
        return None
    message = sanitize_user_text(decision.get("message"))
    if not message:
        return None
    return {"surface": str(surface), "message": message}


__all__ = [
    "ModelJudge", "classify_natural_reply", "load_preferences",
    "parse_decision", "record_natural_reply", "sanitize_user_text",
]

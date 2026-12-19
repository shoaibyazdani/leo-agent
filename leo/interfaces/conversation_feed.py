"""Bounded, redacted conversation feed shared by HTTP and the TUI protocol.

Two surfaces read the same transcript: the dashboard's
``GET /conversations/{id}`` and the Ink frontend's ``session.resume`` /
``session.feed`` RPCs. Keeping the row bounds and the per-message redaction in
one module means a new transport cannot quietly ship unbounded tool output or
unredacted preview credentials.
"""

from __future__ import annotations

import json
from typing import Any

from .. import db
from ..tools.conversation_tools import redact_preview_content

#: The chat feed only renders a short excerpt per tool card, but a long
#: session stores multi-hundred-KB tool payloads -- a 2,688-message
#: conversation carried 8.8 MB of tool output, which made the endpoint (and
#: the redaction pass over it) take minutes. Tool rows are bounded here,
#: keeping the JSON shape the UI parses; the database and the export
#: endpoints retain the full result.
MAX_FEED_TOOL_RESULT_CHARS = 16_000
_BOUNDED_TOOL_FIELDS = ("result", "output", "text", "content", "data")


def bound_tool_feed_content(raw: Any) -> Any:
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
    if isinstance(raw, str) and len(text) <= MAX_FEED_TOOL_RESULT_CHARS:
        return raw  # small rows ship verbatim; no parse/serialize round-trip
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return text[:MAX_FEED_TOOL_RESULT_CHARS] + "… [truncated]" if len(text) > MAX_FEED_TOOL_RESULT_CHARS else raw
    if not isinstance(parsed, dict):
        if len(text) <= MAX_FEED_TOOL_RESULT_CHARS:
            return raw
        return json.dumps({
            "truncated": True,
            "preview": text[:MAX_FEED_TOOL_RESULT_CHARS] + "… [truncated]",
        }, ensure_ascii=False)
    changed = False
    for key in _BOUNDED_TOOL_FIELDS:
        value = parsed.get(key)
        if isinstance(value, str):
            if len(value) > MAX_FEED_TOOL_RESULT_CHARS:
                parsed[key] = value[:MAX_FEED_TOOL_RESULT_CHARS] + "… [truncated]"
                changed = True
            continue
        if isinstance(value, (dict, list)):
            serialized = json.dumps(value, ensure_ascii=False, default=str)
            if len(serialized) > MAX_FEED_TOOL_RESULT_CHARS:
                parsed[key] = {
                    "truncated": True,
                    "preview": serialized[:MAX_FEED_TOOL_RESULT_CHARS] + "… [truncated]",
                }
                changed = True
    if not changed:
        return raw
    parsed["truncated"] = True
    bounded = json.dumps(parsed, ensure_ascii=False)
    if len(bounded) > MAX_FEED_TOOL_RESULT_CHARS * 4:
        # Unknown shapes (lists of records, nested dumps) still must not
        # ship unbounded data to the feed.
        return json.dumps({
            "name": parsed.get("name") or parsed.get("tool"),
            "truncated": True,
            "preview": bounded[:MAX_FEED_TOOL_RESULT_CHARS] + "… [truncated]",
        }, ensure_ascii=False)
    return bounded


async def load_conversation_feed(
    conversation_id: str,
    after_id: int = 0,
    limit: int | None = None,
    *,
    newest: bool = False,
) -> dict[str, Any] | None:
    """One bounded page of a conversation, or ``None`` when it does not exist.

    ``after_id`` pages forward: an open client asks for rows newer than its
    cursor instead of re-downloading (and re-redacting) the whole history.
    ``latest_id`` is the highest row id at this instant, ``next_cursor`` the
    id to pass on the next call, and ``has_more`` says whether rows remain
    after this page.

    With ``limit``, rows are the *oldest* page after the cursor, which is what
    forward paging needs. ``newest=True`` flips that to the newest rows
    (still returned oldest-first) for a resumed TUI hydrating its tail.
    Omit ``limit`` for the full feed the dashboard uses.
    """
    meta = await db.fetchone(
        "SELECT id, channel, subject, created_at, updated_at FROM conversations WHERE id=?",
        (conversation_id,),
    )
    if not meta:
        return None
    cursor = max(0, int(after_id))
    if limit is None:
        rows = await db.fetchall(
            "SELECT id, role, content, created_at, metadata FROM messages "
            "WHERE conversation_id=? AND id>? ORDER BY id",
            (conversation_id, cursor),
        )
    else:
        bounded = max(1, min(int(limit), 2000))
        order = "DESC" if newest else "ASC"
        page = await db.fetchall(
            f"SELECT id, role, content, created_at, metadata FROM messages "
            f"WHERE conversation_id=? AND id>? ORDER BY id {order} LIMIT ?",
            (conversation_id, cursor, bounded),
        )
        rows = list(reversed(page)) if newest else page
    latest = await db.fetchone(
        "SELECT COALESCE(MAX(id), 0) AS latest_id FROM messages WHERE conversation_id=?",
        (conversation_id,),
    )
    messages = []
    for row in rows:
        record = dict(row)
        try:
            record["metadata"] = json.loads(record.get("metadata") or "{}")
        except (TypeError, ValueError):
            record["metadata"] = {}
        if record.get("role") == "tool":
            record["content"] = bound_tool_feed_content(record.get("content"))
        messages.append(record)
    next_cursor = int(messages[-1]["id"]) if messages else cursor
    has_more = False
    if limit is not None and messages:
        probe = await db.fetchone(
            "SELECT 1 FROM messages WHERE conversation_id=? AND id>? LIMIT 1",
            (conversation_id, next_cursor),
        )
        has_more = probe is not None
    return {
        "conversation_id": conversation_id,
        "channel": meta["channel"],
        "subject": meta["subject"],
        "created_at": meta["created_at"],
        "updated_at": meta["updated_at"],
        "latest_id": int(latest["latest_id"] if latest else 0),
        "next_cursor": next_cursor,
        "has_more": has_more,
        "messages": messages,
    }


def sanitize_conversation_feed(
    payload: dict[str, Any], principal: str
) -> dict[str, Any]:
    """Redact a chat feed one message at a time.

    The redactor collects candidate credentials per call and scrubs every
    candidate from every string it is given. Handing it a whole conversation
    made that quadratic: a 2,688-message session accumulated hundreds of
    candidates and the request took over a minute. Each message is
    self-contained for credential purposes (a token surfaced in one turn is
    detected, and scrubbed, within that turn's strings; live preview tokens
    are registered process-wide), so redacting per message keeps the
    guarantee and the cost linear.

    ``api-token`` is the fully authenticated local operator and reads the feed
    unredacted; every other principal gets preview credentials scrubbed.
    """
    if principal == "api-token":
        return payload
    messages = payload.get("messages")
    if isinstance(messages, list):
        payload = {
            **payload,
            "messages": [
                redact_preview_content(message) if isinstance(message, dict) else message
                for message in messages
            ],
        }
    meta = {key: value for key, value in payload.items() if key != "messages"}
    cleaned = redact_preview_content(meta)
    if isinstance(messages, list):
        cleaned = {**cleaned, "messages": payload["messages"]}
    return cleaned


__all__ = [
    "MAX_FEED_TOOL_RESULT_CHARS",
    "bound_tool_feed_content",
    "load_conversation_feed",
    "sanitize_conversation_feed",
]

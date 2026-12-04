"""Full-text search over the durable transcript.

One tool, ``conversation_search``: a ranked ``MATCH`` query against the
``messages_fts`` index that ``leo.db`` maintains with external content and
insert/update/delete triggers. The index stores tokens only; ``messages``
remains the single source of truth, so a result is a pointer into the
transcript the operator already owns, never a second copy of it.

This answers "what did we decide in October" — a question the memory search
cannot answer, because memory items are distilled notes while the transcript is
the verbatim record. Results are bounded and carry a snippet, the conversation
id, the role and the timestamp; nothing is redacted here beyond what the caller
already stored, and the usual secret/injection sanitizer applies to anything a
caller surfaces to a model, as it does for every other stored-content read.
"""

from __future__ import annotations

from typing import Any

from .. import db
from ..contracts import RiskLevel, ToolSpec

MAX_RESULTS = 50

_QUERY = {"type": "string", "minLength": 1, "maxLength": 400}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS}
_CONVERSATION = {"type": "string", "minLength": 1, "maxLength": 200}


def _schema(
    properties: dict[str, dict[str, Any]], required: tuple[str, ...] = ()
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


async def conversation_search(
    args: dict[str, Any], ctx: dict[str, Any]
) -> dict[str, Any]:
    """Search the durable transcript and return bounded, ranked pointers."""
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "invalid_query", "message": "query must be text."}
    raw_limit = args.get("limit")
    try:
        limit = MAX_RESULTS if raw_limit is None else int(raw_limit)
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid_limit", "message": "limit must be an integer."}
    limit = max(1, min(limit, MAX_RESULTS))
    conversation_id = str(args.get("conversation_id") or "").strip() or None
    try:
        rows = await db.search_messages(
            query, limit=limit, conversation_id=conversation_id
        )
    except Exception as exc:  # a corrupt index must not take the turn down
        return {
            "ok": False,
            "error": "search_failed",
            "message": f"transcript search failed: {type(exc).__name__}",
        }
    return {
        "ok": True,
        "query": query,
        "count": len(rows),
        "limit": limit,
        "conversation_id": conversation_id,
        "results": rows,
    }


_SPECS: list[tuple[ToolSpec, Any]] = [
    (
        ToolSpec(
            name="conversation_search",
            description=(
                "Full-text search over the durable conversation transcript; "
                "returns ranked message pointers with snippets, roles and "
                "timestamps. Use for verbatim history that memory notes "
                "distilled away."
            ),
            category="search",
            risk=RiskLevel.LOW,
            permissions=["search:read"],
            input_schema=_schema(
                {
                    "query": _QUERY,
                    "limit": _LIMIT,
                    "conversation_id": _CONVERSATION,
                },
                ("query",),
            ),
            resource_field="",  # logical records, not filesystem paths
        ),
        conversation_search,
    ),
]


def register(registry: Any, services: Any = None) -> list[str]:
    """Register the transcript-search toolset and return the registered names."""
    registered: list[str] = []
    for spec, implementation in _SPECS:
        try:
            registry.register(spec, implementation)
        except ValueError:  # preserve a caller's existing tool of the same name
            continue
        registered.append(spec.name)
    return registered


__all__ = ["register", "conversation_search", "TOOL_NAMES"]

TOOL_NAMES: tuple[str, ...] = ("conversation_search",)

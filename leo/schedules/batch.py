"""Round-scoped grouping for model-proposed schedule creates.

One assistant message may ask for several ``schedule_create`` calls. Each call
still reserves its own durable proposal and keeps its own argument-bound,
single-use digest; this module only groups their *presentation* onto one
approval card. The grouping travels on the trusted :class:`ToolCall` built by
the tool loop -- never in model arguments -- so a model payload cannot widen,
merge or replay a round.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

SCHEDULE_CREATE_TOOL = "schedule_create"


def _call_parts(call: Any) -> tuple[str, str, dict[str, Any]]:
    """(call id, tool name, parsed arguments) from one raw model tool call."""
    data = call if isinstance(call, Mapping) else {}
    function = data.get("function") if isinstance(data.get("function"), Mapping) else {}
    call_id = str(data.get("id") or data.get("tool_call_id") or "")
    name = str(data.get("name") or function.get("name") or "")
    raw = data.get("arguments") if data.get("arguments") is not None else function.get("arguments")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = {}
    else:
        parsed = raw
    return call_id, name, dict(parsed) if isinstance(parsed, Mapping) else {}


def schedule_round_tags(
    calls: Sequence[Any], call_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Round scope per executor call id, or ``{}`` when not a batch.

    ``call_ids`` are the ids the tool calls will actually run under (the loop
    generates them), one per entry of ``calls``. A round with a single create
    keeps today's one-job card exactly as it is. The returned scope is shared
    by every create in the round and lists them in execution order;
    ``request_key`` mirrors what the tool handler will use (the model's own
    key, else the call id) so a sibling can be reserved once.
    """
    entries: list[dict[str, Any]] = []
    for position, call in enumerate(calls):
        _raw_id, name, arguments = _call_parts(call)
        call_id = str(call_ids[position]) if position < len(call_ids) else ""
        if name != SCHEDULE_CREATE_TOOL or not call_id:
            continue
        payload = dict(arguments)
        requested = payload.pop("request_key", None)
        entries.append(
            {
                "call_id": call_id,
                "arguments": payload,
                "request_key": (
                    str(requested)
                    if isinstance(requested, str) and requested
                    else call_id
                ),
            }
        )
    if len(entries) < 2:
        return {}
    scope = {"id": f"round:{entries[0]['call_id']}", "entries": entries}
    return {str(entry["call_id"]): scope for entry in entries}


__all__ = ["SCHEDULE_CREATE_TOOL", "schedule_round_tags"]

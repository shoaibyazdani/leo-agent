"""Model-facing Ideas tools: idea_list and idea_add.

The inbox is the operator's decision surface. A model may read it and add a
suggestion, but accepting, dismissing and snoozing are deliberately absent
here (and from the whole model registry): those transitions belong to the
operator's API/CLI, never to the agent that proposed the idea.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import db
from ..contracts import RiskLevel, ToolSpec
from ..ideas import STATUSES, IdeaRecord, IdeaService

TOOL_NAMES = ("idea_list", "idea_add")


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required or []),
        "additionalProperties": False,
    }


def _idea_view(idea: IdeaRecord) -> dict[str, Any]:
    """Project the durable record; metadata stays out of model context."""
    return {
        "idea_id": idea.id,
        "title": idea.title,
        "pitch": idea.pitch,
        "prompt": idea.prompt,
        "origin": idea.origin,
        "status": idea.status,
        "recurrence": idea.recurrence,
        "conversation_id": idea.conversation_id,
        "created_at": idea.created_at,
        "updated_at": idea.updated_at,
    }


def _service(ctx: dict[str, Any]) -> IdeaService:
    services = ctx.get("services")
    if isinstance(services, Mapping):
        service = services.get("ideas")
        if service is not None:
            return service
    if not db.database_path_configured():
        raise RuntimeError(
            "idea service unavailable: no ideas service injected and no database initialized"
        )
    # Import fallback for hosts that initialized a database but did not inject
    # the service (mirrors goal_tools). No model provider is attached: these
    # tools never run generation.
    from ..config import Settings
    from ..events import EventBus

    settings = ctx.get("settings") or Settings()
    events = ctx.get("events") or EventBus()
    return IdeaService(settings, events)


async def idea_list(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """List inbox ideas, newest first, optionally filtered by status."""
    service = _service(ctx)
    status = args.get("status")
    limit = args.get("limit")
    ideas = await service.list(
        status=str(status) if status else None,
        limit=int(limit) if isinstance(limit, int) else 20,
    )
    return {
        "success": True,
        "ideas": [_idea_view(idea) for idea in ideas],
        "open": await service.open_count(),
    }


async def idea_add(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Add one suggestion to the operator's inbox under the cap/dedupe rules."""
    service = _service(ctx)
    idea = await service.add(
        title=str(args["title"]),
        pitch=str(args["pitch"]),
        prompt=str(args["prompt"]),
        origin="chat",
    )
    return {"success": True, "idea": _idea_view(idea)}


_TOOL_DEFS: list[tuple[ToolSpec, Any]] = [
    (
        ToolSpec(
            name="idea_list",
            description=(
                "Read the operator's Ideas inbox: proactive suggestions with their "
                "status. Use it before proposing something so you do not repeat an "
                "idea that is already there."
            ),
            category="ideas",
            risk=RiskLevel.LOW,
            permissions=["ideas:read"],
            input_schema=_schema(
                {
                    "status": {"type": "string", "enum": list(STATUSES)},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                }
            ),
            resource_field="",
        ),
        idea_list,
    ),
    (
        ToolSpec(
            name="idea_add",
            description=(
                "Add one concrete suggestion to the operator's Ideas inbox. The "
                "operator decides whether to accept, dismiss or snooze it; the "
                "inbox cap and title dedupe still apply."
            ),
            category="ideas",
            risk=RiskLevel.MEDIUM,
            permissions=["ideas:write"],
            input_schema=_schema(
                {
                    "title": {"type": "string", "minLength": 1, "maxLength": 160},
                    "pitch": {"type": "string", "minLength": 1, "maxLength": 600},
                    "prompt": {"type": "string", "minLength": 1, "maxLength": 4000},
                },
                ["title", "pitch", "prompt"],
            ),
            resource_field="",
        ),
        idea_add,
    ),
]


def register(registry: Any, services: Any = None) -> list[str]:
    """Register the idea tools; return their names in registration order."""
    registered: list[str] = []
    for spec, implementation in _TOOL_DEFS:

        async def handler(
            args: dict[str, Any], ctx: dict[str, Any], _impl=implementation
        ) -> Any:
            return await _impl(args, ctx)

        registry.register(spec, handler)
        registered.append(spec.name)
    return registered


__all__ = ["TOOL_NAMES", "register"]

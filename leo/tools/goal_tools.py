"""Model-facing standing-goal tools: get_goal, create_goal, update_goal.

Handlers resolve the real :class:`leo.goals.service.GoalService` from the
executor's live service map, so a tool call and a slash command mutate the same
durable rows. Goals are conversation-scoped: the conversation comes from the
trusted turn context (never from tool arguments), which is also why there is no
``goal_id`` parameter - a model cannot reach another chat's goal.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import db
from ..contracts import GoalRecord, RiskLevel, ToolSpec

TOOL_NAMES = ("get_goal", "create_goal", "update_goal")

_UPDATE_ACTIONS = (
    "pause", "resume", "clear", "complete", "set_text",
    "add_criteria", "remove_criteria", "clear_criteria",
)


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required or []),
        "additionalProperties": False,
    }


def _goal_view(goal: GoalRecord) -> dict[str, Any]:
    """Project the durable record; no field is invented."""
    return {
        "goal_id": goal.id,
        "conversation_id": goal.conversation_id,
        "text": goal.text,
        "status": goal.status.value,
        "terminal": goal.status.terminal,
        "criteria": list(goal.criteria),
        "continuation_count": goal.continuation_count,
        "max_continuations": goal.max_continuations,
        "token_budget": goal.token_budget,
        "tokens_used": goal.tokens_used,
        "last_reason": goal.last_reason,
        "last_confidence": goal.last_confidence,
        "created_at": goal.created_at,
        "updated_at": goal.updated_at,
        "completed_at": goal.completed_at,
    }


def _conversation(ctx: dict[str, Any]) -> str:
    """The trusted conversation of this turn, for scoping every goal operation.

    ``origin_context`` is built by the executor from the turn context. The
    correlation id is the documented fallback for direct executor callers
    (chat turns set it to the conversation id); tool arguments are never used.
    """
    origin = ctx.get("origin_context")
    if isinstance(origin, Mapping):
        value = str(origin.get("conversation_id") or "").strip()
        if value:
            return value
    value = str(ctx.get("correlation_id") or "").strip()
    if not value:
        raise ValueError(
            "goal tools are conversation-scoped: this turn has no conversation id"
        )
    return value


def _service(ctx: dict[str, Any]) -> Any:
    services = ctx.get("services")
    if isinstance(services, Mapping):
        service = services.get("goals")
        if service is not None:
            return service
    if not db.database_path_configured():
        raise RuntimeError(
            "goal service unavailable: no goals service injected and no database initialized"
        )
    # Import fallback for hosts that initialized a database but did not inject
    # the service (mirrors task_tools). No judge/provider is attached: tool
    # operations never run the judge loop.
    from ..config import Settings
    from ..events import EventBus
    from ..goals import GoalService

    settings = ctx.get("settings") or Settings()
    events = ctx.get("events") or EventBus()
    return GoalService(settings, events)


async def get_goal(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Read this conversation's current standing goal."""
    service = _service(ctx)
    goal = await service.status(_conversation(ctx))
    if goal is None:
        latest = await service.latest(_conversation(ctx))
        return {
            "success": True,
            "goal": _goal_view(latest) if latest is not None else None,
            "live": False,
            "message": (
                "no active standing goal"
                if latest is None
                else f"no active goal; latest is {latest.status.value}"
            ),
        }
    return {"success": True, "goal": _goal_view(goal), "live": True}


async def create_goal(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Create (or replace) this conversation's standing goal."""
    service = _service(ctx)
    origin = ctx.get("origin_context") if isinstance(ctx.get("origin_context"), Mapping) else {}
    goal = await service.create(
        _conversation(ctx),
        str(args["text"]),
        criteria=list(args.get("criteria") or []),
        max_continuations=args.get("max_continuations"),
        token_budget=args.get("token_budget"),
        metadata={
            "channel": str(origin.get("channel") or ""),
            "target": str(origin.get("target") or ""),
            "surface": str(ctx.get("surface") or ""),
            "source": str(ctx.get("source") or ""),
            "created_by": "tool",
        },
    )
    return {"success": True, "goal": _goal_view(goal)}


async def update_goal(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Mutate the current goal: lifecycle, text or acceptance criteria."""
    service = _service(ctx)
    conversation = _conversation(ctx)
    action = str(args["action"])
    text = args.get("text")
    criteria = list(args.get("criteria") or [])

    if action == "pause":
        goal = await service.pause(conversation, reason="paused by model")
    elif action == "resume":
        goal = await service.resume(conversation)
    elif action == "clear":
        goal = await service.clear(conversation, reason="cleared by model")
    elif action == "complete":
        goal = await service.complete(conversation, reason="completed by model")
    elif action == "set_text":
        if not isinstance(text, str) or not text.strip():
            raise ValueError("set_text requires non-empty text")
        goal = await service.set_text(conversation, text)
    elif action == "add_criteria":
        if not criteria and isinstance(text, str) and text.strip():
            criteria = [text]
        if not criteria:
            raise ValueError("add_criteria requires criteria or text")
        goal = await service.add_criteria(conversation, criteria)
    elif action == "remove_criteria":
        index = args.get("index")
        if index is None:
            raise ValueError("remove_criteria requires index")
        goal = await service.remove_criteria(conversation, int(index))
    elif action == "clear_criteria":
        goal = await service.clear_criteria(conversation)
    else:  # schema's enum already blocks this; keep handlers safe when called directly
        raise ValueError(f"unknown update_goal action: {action!r}")
    return {"success": True, "goal": _goal_view(goal)}


_CRITERIA = {
    "type": "array", "maxItems": 20,
    "items": {"type": "string", "minLength": 1, "maxLength": 500},
}

_TOOL_DEFS: list[tuple[ToolSpec, Any]] = [
    (
        ToolSpec(
            name="get_goal",
            description=(
                "Read this conversation's standing goal: objective, status, "
                "acceptance criteria and the continuation/token budget already used."
            ),
            category="goals",
            risk=RiskLevel.LOW,
            permissions=["goals:read"],
            input_schema=_schema({}),
            resource_field="",
        ),
        get_goal,
    ),
    (
        ToolSpec(
            name="create_goal",
            description=(
                "Create a durable standing goal for this conversation. After each "
                "turn a judge decides whether it is achieved and, while the budget "
                "lasts, continues with another turn. Replaces any existing live goal."
            ),
            category="goals",
            risk=RiskLevel.MEDIUM,
            permissions=["goals:write"],
            input_schema=_schema(
                {
                    "text": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "criteria": _CRITERIA,
                    "max_continuations": {"type": "integer", "minimum": 1, "maximum": 20},
                    "token_budget": {"type": "integer", "minimum": 1, "maximum": 1000000},
                },
                ["text"],
            ),
            resource_field="",
        ),
        create_goal,
    ),
    (
        ToolSpec(
            name="update_goal",
            description=(
                "Change this conversation's standing goal: pause/resume/clear/"
                "complete it, rewrite its text, or manage acceptance criteria."
            ),
            category="goals",
            risk=RiskLevel.MEDIUM,
            permissions=["goals:write"],
            input_schema=_schema(
                {
                    "action": {"type": "string", "enum": list(_UPDATE_ACTIONS)},
                    "text": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "criteria": _CRITERIA,
                    "index": {"type": "integer", "minimum": 1},
                },
                ["action"],
            ),
            resource_field="",
        ),
        update_goal,
    ),
]


def register(registry: Any, services: Any = None) -> list[str]:
    """Register the goal tools; return their names in registration order."""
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

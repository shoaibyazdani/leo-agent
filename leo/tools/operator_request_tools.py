"""Operator requests from inside a turn (server -> client).

A model may need one fact from the human before it can continue ("which
branch?", "paste the API key"). The turn runs in the API process, which owns
the TUI connection, so the tool asks through a context-local requester: the
transport publishes ``clarify.request`` and awaits the matching
``clarify.respond`` RPC. No other surface implements the requester, so the same
tool is simply unavailable in unattended turns.

The answer is untrusted input like any other user message. ``secret`` only
affects display (the client masks it); it is not a promise that the value was
handled securely, so the tool description tells the model not to echo it.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any, Awaitable, Callable

from ..contracts import RiskLevel, ToolSpec

Requester = Callable[..., Awaitable[str]]

_REQUESTER: ContextVar[Requester | None] = ContextVar(
    "operator_requester", default=None
)


def set_operator_requester(requester: Requester | None) -> Token:
    return _REQUESTER.set(requester)


def reset_operator_requester(token: Token) -> None:
    _REQUESTER.reset(token)


async def ask_operator(
    args: dict[str, Any], ctx: dict[str, Any] | None = None, fallback: Any = None
) -> dict[str, Any]:
    requester = _REQUESTER.get()
    if requester is None:
        return {
            "success": False,
            "error": "no interactive operator surface is attached to this turn",
        }
    question = str(args.get("question") or "").strip()
    if not question:
        return {"success": False, "error": "question must not be empty"}
    options = [
        str(option).strip()
        for option in (args.get("options") or [])
        if str(option).strip()
    ][:10]
    answer = await requester(
        question=question,
        options=options,
        secret=bool(args.get("secret")),
    )
    return {"success": True, "answer": answer}


def _schema(
    properties: dict[str, Any], required: tuple[str, ...] = ()
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


SPEC = ToolSpec(
    name="ask_operator",
    description=(
        "Ask the human operator one short question when a turn genuinely "
        "cannot continue without it. Prefer doing the work yourself. Set "
        "options to offer a short choice list, or secret=true for a value "
        "that must be masked on screen. Never echo the answer back in your "
        "reply; the question and options are shown verbatim."
    ),
    category="operator",
    risk=RiskLevel.LOW,
    permissions=[],
    input_schema=_schema(
        {
            "question": {"type": "string", "minLength": 1, "maxLength": 500},
            "options": {
                "type": "array",
                "maxItems": 10,
                "items": {"type": "string", "maxLength": 120},
            },
            "secret": {"type": "boolean"},
        },
        ("question",),
    ),
)


def register(registry: Any, services: Any = None) -> list[str]:
    registry.register(SPEC, ask_operator)
    return [SPEC.name]


__all__ = [
    "ask_operator",
    "register",
    "reset_operator_requester",
    "set_operator_requester",
]

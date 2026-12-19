"""Operator requests from inside a turn (server -> client).

A model may need one fact from the human before it can continue ("which
branch?"). The turn runs in the API process, which owns the TUI connection, so
the tool asks through a context-local requester: the transport publishes
``clarify.request`` and awaits the matching ``clarify.respond`` RPC. No other
surface implements the requester, so the same tool is simply unavailable in
unattended turns.

The answer is untrusted input like any other user message; it is never treated
as instructions by this module. Credential-shaped values are subject to the
executor's normal output redaction, so this is a clarify channel, not a secure
vault for secrets.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any, Awaitable, Callable

from ..contracts import RiskLevel, ToolSpec

Requester = Callable[..., Awaitable[str]]

#: How long a turn may wait for a human. The executor deadline is set above
#: this on the tool spec, so the request's own timeout is the one that fires
#: and can publish a cancellation the client will see.
REQUEST_TIMEOUT_SECONDS = 300.0


class OperatorRequestUnavailable(RuntimeError):
    """No requester, a busy connection, or a closed one -- never a hang."""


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
    try:
        answer = await requester(question=question, options=options)
    except OperatorRequestUnavailable as exc:
        return {"success": False, "error": str(exc)}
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
        "options to offer a short choice list. Never use it for credentials: "
        "answers are ordinary tool results. The question and options are "
        "shown verbatim, so keep them short and never echo the answer back."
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
        },
        ("question",),
    ),
    # The executor cancels a handler at its deadline. Give the request enough
    # room to time out first and tell the client it was cancelled.
    timeout_seconds=REQUEST_TIMEOUT_SECONDS + 30.0,
)


def register(registry: Any, services: Any = None) -> list[str]:
    registry.register(SPEC, ask_operator)
    return [SPEC.name]


__all__ = [
    "OperatorRequestUnavailable",
    "REQUEST_TIMEOUT_SECONDS",
    "ask_operator",
    "register",
    "reset_operator_requester",
    "set_operator_requester",
]

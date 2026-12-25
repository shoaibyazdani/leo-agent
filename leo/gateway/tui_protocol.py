"""Tier-2 TUI gateway protocol: one versioned envelope for the Ink frontend.

The full-screen TUI is a separate Node process. It never imports LEO; it is a
client of the local API, so every screen update and every operator action
crosses this protocol boundary:

* client -> server requests are :class:`TuiRequest` (``op`` + ``params``),
  answered by exactly one :class:`TuiReply` carrying the same ``id``;
* server -> client pushes are :class:`TuiEvent`, sequenced per connection.

The envelope is deliberately small and additive. Engine events keep their
existing names and payloads inside ``TuiEvent.data``; :func:`map_engine_event`
only renames the handful of turn events the transcript understands and wraps
everything else as ``event``. A frontend that does not know an op can ignore
it without losing the sequence.

This module is pure: no application import, no I/O, no framework. The HTTP
transport lives in :mod:`leo.interfaces.tui_routes`.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

#: Bumped only when an existing field changes meaning or disappears. New ops
#: and new optional fields are additive and keep the same version.
TUI_PROTOCOL_VERSION = "1"

#: SSE event name used by the transport; the JSON body is a TuiEvent.
TUI_STREAM_MEDIA_TYPE = "text/event-stream"


class TuiOp(str, Enum):
    """Client -> server operations understood by ``POST /tui/rpc``."""

    PING = "ping"
    PROMPT_SUBMIT = "prompt.submit"
    PROMPT_CANCEL = "prompt.cancel"
    APPROVAL_LIST = "approval.list"
    APPROVAL_RESOLVE = "approval.resolve"
    APPROVAL_TELL = "approval.tell"
    CLARIFY_RESPOND = "clarify.respond"
    SESSION_LIST = "session.list"
    SESSION_RESUME = "session.resume"
    SESSION_FEED = "session.feed"
    CHECKPOINT_LIST = "checkpoint.list"
    CHECKPOINT_SAVE = "checkpoint.save"
    CHECKPOINT_REWIND = "checkpoint.rewind"
    COMMANDS_CATALOG = "commands.catalog"
    MODELS_CATALOG = "models.catalog"
    MODELS_SELECT = "models.select"
    SKILLS_LIST = "skills.list"
    PLUGINS_LIST = "plugins.list"
    AGENTS_TREE = "agents.tree"
    TASKS_PLAN = "tasks.plan"
    COMPLETE_SLASH = "complete.slash"
    COMPLETE_PATH = "complete.path"


class TuiEventOp(str, Enum):
    """Server -> client pushes. ``event`` carries an unmapped engine event."""

    HELLO = "hello"
    STATUS = "status"
    RUN_STARTED = "run.started"
    MESSAGE_DELTA = "message.delta"
    MESSAGE_COMPLETE = "message.complete"
    THINKING_DELTA = "thinking.delta"
    TOOL_START = "tool.start"
    TOOL_COMPLETE = "tool.complete"
    APPROVAL_REQUEST = "approval.request"
    APPROVAL_RESOLVED = "approval.resolved"
    CLARIFY_REQUEST = "clarify.request"
    CLARIFY_CANCELLED = "clarify.cancelled"
    COMMAND_PROGRESS = "command.progress"
    COMPACTION_NOTICE = "compaction.notice"
    COMPACTION_PROGRESS = "compaction.progress"
    ERROR = "error"
    RUN_FINISHED = "run.finished"
    EVENT = "event"


#: Required non-empty params per op. Validation happens before any handler
#: runs so a malformed request never reaches the engine.
REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    TuiOp.PROMPT_SUBMIT.value: ("message",),
    TuiOp.PROMPT_CANCEL.value: ("run_id",),
    TuiOp.APPROVAL_RESOLVE.value: ("approval_id",),
    TuiOp.APPROVAL_TELL.value: ("approval_id", "instruction"),
    TuiOp.CLARIFY_RESPOND.value: ("request_id",),
    TuiOp.SESSION_RESUME.value: ("conversation_id",),
    TuiOp.SESSION_FEED.value: ("conversation_id",),
    TuiOp.CHECKPOINT_REWIND.value: ("checkpoint_id",),
    TuiOp.MODELS_SELECT.value: ("provider",),
    TuiOp.COMPLETE_SLASH.value: ("query",),
    TuiOp.COMPLETE_PATH.value: ("query",),
}

#: Engine event type -> protocol op. Everything not listed becomes ``event``.
ENGINE_EVENT_OPS: dict[str, str] = {
    "run.started": TuiEventOp.RUN_STARTED.value,
    "message.delta": TuiEventOp.MESSAGE_DELTA.value,
    "assistant.message": TuiEventOp.MESSAGE_COMPLETE.value,
    "thinking.delta": TuiEventOp.THINKING_DELTA.value,
    "tool.started": TuiEventOp.TOOL_START.value,
    "tool.finished": TuiEventOp.TOOL_COMPLETE.value,
    "approval.required": TuiEventOp.APPROVAL_REQUEST.value,
    "command.progress": TuiEventOp.COMMAND_PROGRESS.value,
    "compaction.notice": TuiEventOp.COMPACTION_NOTICE.value,
    "compaction.progress": TuiEventOp.COMPACTION_PROGRESS.value,
    "status": TuiEventOp.STATUS.value,
    "error": TuiEventOp.ERROR.value,
    "run.finished": TuiEventOp.RUN_FINISHED.value,
}


class TuiProtocolError(ValueError):
    """A request the protocol rejects; carries the wire error code."""

    def __init__(self, code: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def as_error(self) -> "TuiError":
        return TuiError(code=self.code, message=self.message, detail=self.detail)


class TuiRequest(BaseModel):
    """One client request. ``id`` is echoed on the reply, never reused."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    op: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    protocol: str = TUI_PROTOCOL_VERSION


class TuiError(BaseModel):
    code: str
    message: str
    detail: dict[str, Any] = Field(default_factory=dict)


class TuiReply(BaseModel):
    """Exactly one reply per request; ``ok`` is authoritative."""

    protocol: str = TUI_PROTOCOL_VERSION
    id: str
    ok: bool = True
    result: dict[str, Any] = Field(default_factory=dict)
    error: TuiError | None = None


class TuiEvent(BaseModel):
    """One sequenced server push on the SSE stream."""

    protocol: str = TUI_PROTOCOL_VERSION
    seq: int = Field(ge=1)
    op: str
    run_id: str | None = None
    conversation_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


def parse_request(payload: Mapping[str, Any]) -> TuiRequest:
    """Validate the envelope and op-specific required params.

    Raises :class:`TuiProtocolError` with a stable code the client can show.
    """
    try:
        request = TuiRequest.model_validate(dict(payload))
    except Exception as exc:  # pydantic's message is not a wire contract
        raise TuiProtocolError("invalid_request", "request envelope is invalid") from exc
    if request.protocol != TUI_PROTOCOL_VERSION:
        raise TuiProtocolError(
            "unsupported_protocol",
            f"this server speaks protocol {TUI_PROTOCOL_VERSION}",
            supported=[TUI_PROTOCOL_VERSION],
        )
    known = {op.value for op in TuiOp}
    if request.op not in known:
        raise TuiProtocolError("unknown_op", f"unknown op: {request.op}")
    missing = [
        name
        for name in REQUIRED_PARAMS.get(request.op, ())
        if request.params.get(name) is None
        or (isinstance(request.params.get(name), str) and not request.params[name].strip())
    ]
    if missing:
        raise TuiProtocolError(
            "missing_params", "missing required params", missing=missing
        )
    return request


def reply_ok(request: TuiRequest, result: Mapping[str, Any] | None = None) -> TuiReply:
    return TuiReply(id=request.id, result=dict(result or {}))


def reply_error(request: TuiRequest, error: TuiError) -> TuiReply:
    return TuiReply(id=request.id, ok=False, error=error)


def map_engine_event(
    event: Mapping[str, Any],
    *,
    seq: int,
    run_id: str | None = None,
    conversation_id: str | None = None,
) -> TuiEvent:
    """Wrap one engine stream event in the protocol envelope.

    The engine payload is preserved verbatim under ``data`` (minus ``type``),
    so no renderer depends on a re-encoded copy. Unknown event types are not
    dropped: they arrive as ``event`` with the original type in
    ``data["type"]``, which keeps forward compatibility honest.
    """
    payload = dict(event)
    kind = str(payload.pop("type", "") or "event")
    op = ENGINE_EVENT_OPS.get(kind, TuiEventOp.EVENT.value)
    if op == TuiEventOp.EVENT.value:
        payload.setdefault("type", kind)
    return TuiEvent(
        seq=seq,
        op=op,
        run_id=str(payload.get("run_id") or run_id or "") or None,
        conversation_id=str(
            payload.get("conversation_id") or conversation_id or ""
        )
        or None,
        data=payload,
    )


__all__ = [
    "TUI_PROTOCOL_VERSION",
    "TUI_STREAM_MEDIA_TYPE",
    "TuiOp",
    "TuiEventOp",
    "TuiProtocolError",
    "TuiRequest",
    "TuiReply",
    "TuiEvent",
    "TuiError",
    "map_engine_event",
    "parse_request",
    "reply_ok",
    "reply_error",
]

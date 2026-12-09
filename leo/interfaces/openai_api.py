"""OpenAI-compatible ``/v1`` surface for OpenAI-style chat clients.

Why this exists
---------------
Open WebUI, LibreChat, LobeChat and the openai-python SDK speak the OpenAI
wire protocol. This router adapts that protocol onto LEO's regular agent turn
(:meth:`leo.core.LeoApp.ask` / :meth:`leo.core.LeoApp.ask_stream`), so a
compatible client gets LEO's whole loop - memory recall, tools, approvals and
durable transcripts - instead of a bare model call.

Conversation mapping
--------------------
Each request is **stateless**: no durable LEO conversation is keyed off the
OpenAI ``user`` field. OpenAI clients resend the full message list on every
request, and ``user`` identifies an end user rather than one conversation;
persisting the replayed history under that key would duplicate turns and mix
unrelated chats. The request's ``messages`` are flattened into a single LEO
turn instead: ``system``/``developer`` messages become instructions for the
turn, and the remaining messages are replayed as a labelled transcript.
LEO's durable memory and tool permissions are unaffected because they are
part of the agent loop this surface invokes.

``model`` is validated against the providers configured in the running app
and echoed back. LEO routes a turn with its configured default model;
per-request model selection is not wired into the chat loop.

Auth is the existing API bearer token (``LEO_API_TOKEN``), enforced by the
middleware in :mod:`leo.interfaces.api`; this module never reads, logs or
echoes the token.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import TYPE_CHECKING, Any, AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..contracts import TurnContext, surface_capabilities

if TYPE_CHECKING:
    from ..core import LeoApp

router = APIRouter(prefix="/v1", tags=["openai"])

# An SSE comment every this many seconds keeps proxies from closing an idle
# stream while a tool or a slow provider keeps the turn busy.
KEEPALIVE_SECONDS = 15.0

_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}

# Roles this adapter understands. ``tool``/``function`` payloads arrive as
# history text from a client resuming a tool conversation; LEO replays them as
# data, it does not execute them.
_ACCEPTED_ROLES = frozenset(
    {"system", "developer", "user", "assistant", "tool", "function"}
)
_INSTRUCTION_ROLES = frozenset({"system", "developer"})


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


def openai_error(
    status_code: int,
    message: str,
    *,
    error_type: str = "invalid_request_error",
    code: str | None = None,
) -> JSONResponse:
    """The OpenAI error envelope.

    ``message`` is always text this module wrote (or LEO's already-redacted
    error text): request bodies, headers and exception strings are never
    echoed, so a token cannot travel back out through an error.
    """
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "code": code,
            }
        },
    )


def _validation_message(exc: ValidationError) -> str:
    """Describe the first schema error without echoing the submitted value."""
    first = exc.errors()[0] if exc.errors() else {}
    location = ".".join(
        str(item) for item in first.get("loc", ()) if item not in ("body",)
    )
    reason = str(first.get("msg") or "invalid value")
    detail = f"{location}: {reason}" if location else reason
    return f"Invalid request: {detail}"[:300]


# --------------------------------------------------------------------------
# App / model resolution
# --------------------------------------------------------------------------


def _leo_app() -> "LeoApp":
    """Resolve the running app without a module-level import cycle."""
    from .api import get_app

    return get_app()


def _configured_models(app: "LeoApp") -> dict[str, Any]:
    """Enabled model slots, in configuration order.

    A disabled slot cannot serve a request, so it is not advertised and not
    accepted - listing it would invite a client to select a dead model.
    """
    return {
        name: provider
        for name, provider in app.settings.models.providers.items()
        if provider.enabled
    }


def _resolve_model(app: "LeoApp", requested: str | None) -> str | None:
    """Return the configured slot for a requested id, or ``None``.

    ``/v1/models`` advertises slot names (LEO's routing identity), but an
    upstream model id configured on a slot is accepted too: clients often
    store the provider's model name rather than the local slot name.
    """
    providers = _configured_models(app)
    if not requested:
        default = app.settings.models.default
        if default in providers:
            return default
        return next(iter(providers), None)
    if requested in providers:
        return requested
    for name, provider in providers.items():
        if provider.model and provider.model == requested:
            return name
    return None


def _model_payload(model_id: str, created: int) -> dict[str, Any]:
    return {
        "id": model_id,
        "object": "model",
        "created": created,
        "owned_by": "leo",
    }


# --------------------------------------------------------------------------
# Request schema (OpenAI-compatible, permissive on purpose)
# --------------------------------------------------------------------------


class OpenAIMessage(BaseModel):
    """One chat message; unknown fields (name, tool_call_id, ...) are kept."""

    model_config = ConfigDict(extra="allow")

    role: str
    content: Any = None


class ChatCompletionRequest(BaseModel):
    """The subset of ``POST /v1/chat/completions`` LEO acts on.

    Extra OpenAI fields (``tools``, ``stop``, ``top_p``, ``stream_options``,
    ...) are accepted and ignored rather than rejected: a client that sends
    them still gets a normal LEO turn. ``temperature``/``max_tokens`` and the
    other sampling knobs are not forwarded because the agent loop owns its
    model settings (reasoning selection, per-provider defaults).
    """

    model_config = ConfigDict(extra="allow")

    model: str | None = None
    messages: list[OpenAIMessage] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    user: str | None = None
    # Extension field (not in the OpenAI spec): per-request memory-recall
    # opt-out, matching LEO's native /chat. ``false`` skips automatic recall
    # for this request only; nothing stored is changed. With extra="allow"
    # this is read only under the exact name ``memory_recall`` (a camelCase
    # ``memoryRecall`` would fall into the ignored extras), and a non-boolean
    # value is a 422 here rather than a silently ignored opt-out.
    memory_recall: bool | None = None


# --------------------------------------------------------------------------
# Prompt translation
# --------------------------------------------------------------------------


def _validated_text(value: str, field: str) -> str:
    """Reject NUL, control characters and lone surrogates at the boundary.

    Same rule as the native API (``leo.interfaces.api``): invalid text must
    be a 400 here, not a provider failure or an SSE encoding crash later.
    """
    if "\x00" in value:
        raise ValueError(f"{field} contains a NUL byte")
    if any(ord(char) < 32 and char not in "\n\t\r" for char in value):
        raise ValueError(f"{field} contains control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field} contains invalid unicode") from None
    return value


def _content_text(content: Any) -> str:
    """Text from an OpenAI content value (string or content-part list).

    Image parts are ignored: this surface has no attachment upload path, and
    silently pretending to see an image would be worse than answering from
    the text that was actually provided.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "\n".join(parts)
    raise ValueError("message content must be a string or a list of content parts")


def _render_prompt(messages: list[OpenAIMessage]) -> str:
    """Flatten an OpenAI message list into one LEO turn.

    System/developer messages are the caller's instructions; everything else
    is transcript. The whole transcript is labelled with its role so a client
    history is replayed faithfully and a model cannot mistake an earlier
    assistant claim for a fresh user order.
    """
    instructions: list[str] = []
    transcript: list[str] = []
    for message in messages:
        role = str(message.role or "").strip().lower()
        if role not in _ACCEPTED_ROLES:
            raise ValueError(f"unsupported message role: {role or '(empty)'}")
        text = _content_text(message.content).strip()
        if not text:
            continue
        _validated_text(text, f"messages[{role}].content")
        if role in _INSTRUCTION_ROLES:
            instructions.append(text)
        else:
            transcript.append(f"{role}: {text}")
    sections: list[str] = []
    if instructions:
        sections.append(
            "Client instructions for this turn (from the authenticated API "
            "caller; apply them where they do not conflict with your own "
            "rules):\n" + "\n\n".join(instructions)
        )
    if transcript:
        sections.append("Conversation from the client:\n" + "\n\n".join(transcript))
    return "\n\n".join(sections).strip()


# --------------------------------------------------------------------------
# Response translation
# --------------------------------------------------------------------------


def _token_count(value: Any) -> int:
    """A real non-negative token count, or 0 - never a guessed number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _usage_payload(usage: Any) -> dict[str, int]:
    """Map LEO's Usage dict onto OpenAI's usage object.

    LEO records provider-reported counts (or explicit estimates) under
    ``input_tokens``/``output_tokens``/``total_tokens``. Missing counts stay 0;
    the total is only derived when a component was actually reported.
    """
    data = usage if isinstance(usage, dict) else {}
    prompt = _token_count(data.get("input_tokens"))
    completion = _token_count(data.get("output_tokens"))
    total = _token_count(data.get("total_tokens"))
    if not total and (prompt or completion):
        total = prompt + completion
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def _completion_id() -> str:
    return "chatcmpl-" + uuid.uuid4().hex


def _turn(request: Request) -> TurnContext:
    """Trusted context for an OpenAI-surface turn.

    Like ``POST /chat`` this is a blocking, card-incapable surface: an
    approval can be requested and reported, never decided mid-turn. The
    principal comes from the authenticated request, never the body.
    """
    principal = str(getattr(request.state, "principal", "local") or "local")
    return TurnContext(
        principal=principal,
        channel="api",
        surface="api",
        capabilities=surface_capabilities("api"),
        origin=f"api:{principal}",
        source="api",
    )


def _completion_payload(
    result: dict[str, Any], *, model: str, completion_id: str, created: int
) -> dict[str, Any]:
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": str(result.get("content") or ""),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": _usage_payload(result.get("usage")),
    }


# --------------------------------------------------------------------------
# Streaming
# --------------------------------------------------------------------------


async def _keeplaived(
    source: AsyncIterator[dict[str, Any]], interval: float = KEEPALIVE_SECONDS
) -> AsyncIterator[dict[str, Any] | None]:
    """Yield source items, or ``None`` whenever the source has been idle.

    The source is consumed in ONE dedicated task, never raced item by item:
    LEO's turn stream installs ContextVar tokens for the life of the turn,
    and resuming the same generator from different tasks would make its
    token resets fail ("created in a different Context"). A queue plus a
    timed ``get()`` gives keepalives without touching the producer's context.
    """
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=64)

    async def pump() -> None:
        try:
            async for item in source:
                await queue.put(("item", item))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - reported as a generic stream error
            await queue.put(("error", None))
        finally:
            try:
                queue.put_nowait(("done", None))
            except asyncio.QueueFull:
                pass

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                kind, item = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield None
                continue
            if kind == "done":
                return
            if kind == "error":
                raise RuntimeError("event stream failed")
            yield item
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - abandoning the stream
                pass


async def _stream_completion(
    app: "LeoApp",
    request: Request,
    prompt: str,
    *,
    model: str,
    completion_id: str,
    created: int,
    memory_recall: bool | None = None,
) -> AsyncIterator[str]:
    """Translate LEO's event stream into OpenAI chat-completion chunks.

    Only assistant-visible text is forwarded; reasoning deltas stay hidden
    (they are not answer content), and tool lifecycle events are internal to
    the agent loop. The stream always ends with ``data: [DONE]`` unless the
    client disconnected first.
    """

    def chunk(
        delta: dict[str, Any],
        finish_reason: str | None = None,
        usage: dict[str, int] | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {"index": 0, "delta": delta, "finish_reason": finish_reason}
            ],
        }
        if usage is not None:
            payload["usage"] = usage
        return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

    def error_chunk(message: str, code: str) -> str:
        payload = {
            "error": {
                "message": message[:300],
                "type": "server_error",
                "code": code[:80],
            }
        }
        return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

    yield chunk({"role": "assistant", "content": ""})
    finished = False
    errored = False
    streamed = ""
    try:
        stream = app.ask_stream(
            prompt, "api", None, None, None, turn=_turn(request),
            memory_recall=memory_recall,
        )
        async for event in _keeplaived(stream):
            if event is None:
                yield ": keep-alive\n\n"
                continue
            kind = str(event.get("type") or "")
            if kind == "message.delta":
                delta = str(event.get("delta") or "")
                if delta:
                    streamed += delta
                    yield chunk({"content": delta})
            elif kind == "message.finished":
                finished = True
                # Some LEO paths (memory answers, slash commands) finish
                # without streaming deltas. Send whatever the client has not
                # seen yet, without duplicating text it already received.
                final = str(event.get("content") or "")
                if final and final != streamed:
                    if final.startswith(streamed):
                        missing = final[len(streamed):]
                    elif not streamed:
                        missing = final
                    else:
                        missing = ""  # diverged after streaming: never repeat
                    if missing:
                        streamed += missing
                        yield chunk({"content": missing})
                usage = event.get("usage")
                yield chunk(
                    {},
                    "stop",
                    _usage_payload(usage) if usage else None,
                )
            elif kind == "error":
                errored = True
                yield error_chunk(
                    str(event.get("message") or "The model could not complete the request."),
                    str(event.get("code") or "model_error"),
                )
        if not finished and not errored:
            # A run that closed without a terminal message still gets a
            # well-formed finish so the client does not hang waiting.
            yield chunk({}, "stop")
    except Exception:  # noqa: BLE001 - boundary must not leak a traceback or secret
        yield error_chunk("LEO could not complete the request.", "internal_error")
    yield "data: [DONE]\n\n"


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@router.get("/models")
async def list_models() -> dict[str, Any]:
    """Advertise the enabled model slots of the running app."""
    app = _leo_app()
    created = int(time.time())
    return {
        "object": "list",
        "data": [
            _model_payload(name, created) for name in _configured_models(app)
        ],
    }


@router.get("/models/{model_id}")
async def get_model(model_id: str) -> Response:
    app = _leo_app()
    if _resolve_model(app, model_id) is None:
        return openai_error(
            404,
            f"The model {model_id[:80]!r} does not exist.",
            code="model_not_found",
        )
    return JSONResponse(_model_payload(model_id, int(time.time())))


@router.post("/chat/completions")
async def chat_completions(request: Request) -> Response:
    """Run one OpenAI chat completion through LEO's agent turn."""
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError):
        return openai_error(400, "Request body must be valid JSON.", code="invalid_json")
    if not isinstance(payload, dict):
        return openai_error(400, "Request body must be a JSON object.", code="invalid_request")
    try:
        body = ChatCompletionRequest.model_validate(payload)
    except ValidationError as exc:
        return openai_error(400, _validation_message(exc), code="invalid_request")

    app = _leo_app()
    model_id = _resolve_model(app, body.model)
    if model_id is None:
        requested = str(body.model or app.settings.models.default)[:80]
        return openai_error(
            404,
            f"The model {requested!r} does not exist.",
            code="model_not_found",
        )
    try:
        prompt = _render_prompt(body.messages)
    except ValueError as exc:
        return openai_error(400, f"Invalid request: {exc}"[:300], code="invalid_request")
    if not prompt:
        return openai_error(
            400, "Invalid request: messages must contain text.", code="invalid_request"
        )

    response_model = body.model or model_id
    completion_id = _completion_id()
    created = int(time.time())

    if body.stream:
        return StreamingResponse(
            _stream_completion(
                app,
                request,
                prompt,
                model=response_model,
                completion_id=completion_id,
                created=created,
                memory_recall=body.memory_recall,
            ),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    try:
        result = await app.ask(
            prompt, "api", None, None, None, turn=_turn(request),
            memory_recall=body.memory_recall,
        )
    except Exception:  # noqa: BLE001 - never leak an exception string to a client
        return openai_error(
            500, "LEO could not complete the request.", error_type="server_error",
            code="internal_error",
        )
    if str(result.get("status") or "") == "error":
        error = result.get("error") if isinstance(result.get("error"), dict) else {}
        return openai_error(
            500,
            str(error.get("message") or "LEO could not complete the request.")[:300],
            error_type="server_error",
            code=str(error.get("code") or "model_error")[:80],
        )
    return JSONResponse(
        _completion_payload(
            result, model=response_model, completion_id=completion_id, created=created
        )
    )

"""FastAPI HTTP interface. Binds to localhost by default; no public exposure."""

from __future__ import annotations

import asyncio
import copy
import hmac
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from leo import __version__
from .. import db
from ..contracts import (
    GoalScope,
    SurfaceCapabilities,
    TurnContext,
    new_id,
    surface_capabilities,
    turn_context,
    utcnow,
)
from ..core import LeoApp
from ..integrations.attachments import AttachmentError
from ..integrations.gateway import GatewayAdmissionError
from ..security.approval_cards import is_schedule_kind, project_cards
from ..schedules.compiler import ScheduleCompileError
from ..schedules.service import ScheduleServiceError
from ..tools import conversation_tools
from ..tools.conversation_tools import (
    ExportStorageError,
    redact_message_content,
    redact_preview_content,
    redact_preview_text,
)
from .openai_api import openai_error, router as openai_router

_app: LeoApp | None = None


def get_app() -> LeoApp:
    if _app is None:
        raise RuntimeError("LEO app not initialized")
    return _app


# EventSource cannot send an Authorization header. A short-lived, single-use
# query token is issued by an authenticated POST and consumed on connect; it
# never grants access to any other route and cannot be replayed.
STREAM_TOKEN_TTL_SECONDS = 60.0
_stream_tokens: dict[str, tuple[float, str]] = {}


def issue_stream_token(principal: str) -> dict[str, Any]:
    now = time.monotonic()
    for token, (expires, _) in tuple(_stream_tokens.items()):
        if expires <= now:
            _stream_tokens.pop(token, None)
    if len(_stream_tokens) >= 256:
        oldest = min(_stream_tokens, key=lambda key: _stream_tokens[key][0])
        _stream_tokens.pop(oldest, None)
    token = secrets.token_urlsafe(32)
    _stream_tokens[token] = (now + STREAM_TOKEN_TTL_SECONDS, str(principal))
    return {"token": token, "expires_in": int(STREAM_TOKEN_TTL_SECONDS)}


def consume_stream_token(token: str | None) -> str | None:
    """Return the issuing principal once, or None for an invalid/replayed token."""
    if not token or not isinstance(token, str) or len(token) > 256:
        return None
    record = _stream_tokens.pop(token, None)
    if record is None or record[0] <= time.monotonic():
        return None
    return record[1]


# Tool output, gateway payloads and preview-serve metadata contain message
# text, results or preview credentials. None may appear in a feed a browser
# can read without a Bearer token. Every other visible topic is serialized in
# full, so its whole Event (payload, correlation_id and all other strings) is
# sanitized with the same preview-credential redaction as message content.
SENSITIVE_EVENT_PREFIXES = ("tool.", "gateway.", "preview.")


def is_sensitive_event(event: Any) -> bool:
    topic = str(getattr(event, "topic", "") or "")
    return topic.startswith(SENSITIVE_EVENT_PREFIXES)


def _redact_event(event: Any) -> Any:
    """Copy one visible event, sanitizing *every* browser-readable field.

    The SSE frame is the whole serialized Event, not just ``payload``: a raw
    preview token can sit in ``correlation_id``, ``source``, ``id`` or a nested
    value of any visible topic. Redacting only ``agent.message.payload`` left
    those copies readable. Dump the model, run the shared shape-independent
    sanitizer over the complete dump, and rebuild a copy. The stored event and
    the in-process bus are never mutated: a tool call still sees the genuine
    capability.
    """
    dump = getattr(event, "model_dump", None)
    if callable(dump):
        try:
            original = dump(mode="json")
            redacted = redact_message_content(original)
            if redacted == original:
                return event
            copy_method = getattr(event, "model_copy", None)
            if callable(copy_method):
                return copy_method(update=redacted)
            return type(event).model_validate(redacted)
        except Exception:
            return None  # fail closed: an unsanitizable event is not visible
    redacted = redact_message_content(getattr(event, "__dict__", {}))
    if not redacted:
        return event
    try:
        clone = copy.copy(event)
        for key, value in redacted.items():
            setattr(clone, key, value)
        return clone
    except Exception:
        return None  # fail closed: an unsanitizable event is not visible


def visible_events(
    events: list[Any], *, authenticated: bool, redact: bool | None = None
) -> list[Any]:
    """Filter sensitive topics and sanitize every visible event for browsers.

    ``authenticated`` controls the sensitive-topic filter (SSE never exposes
    tool/gateway/preview topics, even to a stream token). ``redact`` controls
    whole-event preview-credential sanitization separately: the query-token
    SSE route always redacts, even when the token was issued by an API-token
    principal. The stored events on the bus are left untouched.
    """
    if authenticated and redact is not True:
        return events
    should_redact = not authenticated if redact is None else redact
    visible: list[Any] = []
    for event in events:
        if is_sensitive_event(event):
            continue
        if should_redact:
            # Every visible topic is serialized in full on the SSE feed, so
            # every visible topic needs the whole-event sanitizer.
            event = _redact_event(event)
            if event is None:
                continue
        visible.append(event)
    return visible


def _redact_audit_row(row: dict[str, Any]) -> dict[str, Any]:
    """Sanitize every unauthenticated audit row string field.

    Audit rows store metadata as a JSON string. A token id is only a
    correlation digest now, but the key is still dropped entirely. Every other
    string (reason, resource, actor, nested metadata) is attacker-influenced,
    so the shared sanitizer rewrites those too.
    """
    clean = dict(row)
    metadata = clean.get("metadata")
    if isinstance(metadata, str) and "token_id" in metadata:
        try:
            parsed = json.loads(metadata)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and "token_id" in parsed:
            parsed.pop("token_id", None)
            clean["metadata"] = json.dumps(parsed, ensure_ascii=False)
    # Audit reasons/actors/resources are attacker-influenced strings: a raw
    # capability can be planted in any of them, not just token_id. Apply the
    # same shape-independent sanitizer as conversation reads and exports.
    sanitized = redact_preview_content(clean)
    return sanitized if isinstance(sanitized, dict) else clean


# Message content is the durable transcript. A tool result (or an old row)
# can embed the one-time preview URL and/or a raw ``token_id``; neither may be
# returned to a browser that has not authenticated with the API token. The
# sanitizer (imported from conversation_tools) copies and rewrites only the
# API response: the database and the model context keep the original value so
# subsequent tool calls still work. Exports call the same function, so a file
# on disk can never reveal more than this feed does.


def sanitize_message_payload(value: Any, request: Request) -> Any:
    """Only an authenticated API token may read unsanitized message content."""
    principal = str(getattr(getattr(request, "state", None), "principal", "") or "")
    if principal == "api-token":
        return value
    return redact_preview_content(value)


def sanitize_conversation_feed(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    """Redact a chat feed one message at a time.

    The redactor collects candidate credentials per call and scrubs every
    candidate from every string it is given. Handing it a whole conversation
    made that quadratic: a 2,688-message session accumulated hundreds of
    candidates and the request took over a minute. Each message is
    self-contained for credential purposes (a token surfaced in one turn is
    detected, and scrubbed, within that turn's strings; live preview tokens
    are registered process-wide), so redacting per message keeps the
    guarantee and the cost linear.
    """
    principal = str(getattr(getattr(request, "state", None), "principal", "") or "")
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


def _disable_inbound() -> bool:
    """True when polling is owned by a separate gateway process."""
    value = os.getenv("LEO_DISABLE_INBOUND", "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    global _app
    _app = LeoApp()
    # A brain running beside a gateway must not poll the same bot token.
    inbound_enabled = not _disable_inbound()
    await _app.start_background(inbound=inbound_enabled)
    yield
    await _app.shutdown()


api = FastAPI(title="LEO API", version=__version__, lifespan=lifespan)

# Browser dashboards are served from a configured dev origin; allow only those
# explicit origins and the headers the API actually needs.
from ..config import Settings as _Settings  # noqa: E402  (middleware needs settings at import)


def cors_origins(configured: Any) -> list[str]:
    """Never combine credentialed CORS with a wildcard origin."""
    origins = [str(item) for item in (configured or []) if str(item).strip() and str(item) != "*"]
    return origins


api.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(_Settings.load().server.cors_origins),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Leo-Token"],
    expose_headers=["Content-Type"],
)

# OpenAI-compatible clients (Open WebUI, LibreChat, the openai SDK) speak this
# surface; it reuses the same agent loop and the same bearer-token middleware.
api.include_router(openai_router)

# The LEO Agent desktop renderer (Electron loads this origin). It lives beside
# the legacy dashboard, mounted under its own path so both can coexist while
# the desktop client is built out.
from .desktop.routes import router as _desktop_router  # noqa: E402

api.include_router(_desktop_router, prefix="/desktop")


# Export writes a file, so it is a POST (GET only lists existing files) with
# an explicit Origin check and a small per-principal quota. The counters live
# in durable kv: a second worker (or a restart) must see the same window, so a
# process-local dict would let a caller multiply the quota by rotating workers.
EXPORT_RATE_LIMIT = 12
EXPORT_RATE_WINDOW_SECONDS = 60.0
EXPORT_RATE_KV_PREFIX = "export-rate:v1:"
EXPORT_RATE_MAX_KEYS = 512
# Kept only so older callers/tests that cleared the old cache still work; it
# is deliberately not consulted by the rate limiter.
_export_requests: dict[str, list[float]] = {}


def _export_rate_kv_key(key: str) -> str:
    return EXPORT_RATE_KV_PREFIX + re.sub(r"[^A-Za-z0-9_.:-]", "_", str(key))[:120]


async def _check_export_rate(key: str) -> None:
    """Sliding-window rate limit backed by kv and shared across workers.

    Read, prune, decide and write happen in one ``BEGIN IMMEDIATE`` transaction
    so concurrent workers cannot both accept the last slot. Wall-clock stamps
    (not ``monotonic``) are required because workers have different clocks'
    origins. The clock is read *after* the write lock is held: a stamp captured
    before blocking on SQLite can be older than stamps already committed by
    faster workers, which makes the ``stamp <= now`` filter drop those slots
    and lets a concurrent burst multiply the quota. Stale keys and per-key
    stamp lists are pruned to stay bounded.
    """
    kv_key = _export_rate_kv_key(key)
    limited = False
    async with db.transaction() as conn:
        # BEGIN IMMEDIATE is already held here; only now is the window boundary
        # meaningful for every writer that queued for this lock.
        now = time.time()
        cutoff = now - EXPORT_RATE_WINDOW_SECONDS
        cutoff_at = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
        cursor = await conn.execute("SELECT value FROM kv WHERE key=?", (kv_key,))
        row = await cursor.fetchone()
        stamps: list[float] = []
        if row is not None:
            try:
                stored = json.loads(row["value"])
                if isinstance(stored, list):
                    stamps = [float(item) for item in stored]
            except (TypeError, ValueError):
                stamps = []
        fresh = [stamp for stamp in stamps if cutoff < stamp <= now]
        if len(fresh) >= EXPORT_RATE_LIMIT:
            limited = True
        else:
            fresh.append(now)
        fresh = fresh[-max(1, EXPORT_RATE_LIMIT):]
        await conn.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (kv_key, json.dumps(fresh, separators=(",", ":")), utcnow()),
        )
        cursor = await conn.execute(
            "SELECT key, updated_at FROM kv WHERE key LIKE ?", (EXPORT_RATE_KV_PREFIX + "%",)
        )
        rows = await cursor.fetchall()
        stale = {
            item["key"] for item in rows
            if item["key"] != kv_key and str(item["updated_at"]) < cutoff_at
        }
        for name in stale:
            await conn.execute("DELETE FROM kv WHERE key=?", (name,))
        remaining = [item for item in rows if item["key"] not in stale]
        if len(remaining) > EXPORT_RATE_MAX_KEYS:
            excess = len(remaining) - EXPORT_RATE_MAX_KEYS
            oldest = sorted(remaining, key=lambda item: str(item["updated_at"]))[:excess]
            for item in oldest:
                if item["key"] != kv_key:
                    await conn.execute("DELETE FROM kv WHERE key=?", (item["key"],))
    if limited:
        raise HTTPException(429, "conversation export rate limit exceeded")


def _require_safe_export_origin(request: Request) -> None:
    """Reject a browser POST from an origin the dashboard does not use."""
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return  # non-browser clients rely on the bearer-token middleware
    allowed = {
        item.rstrip("/").lower()
        for item in cors_origins(_Settings.load().server.cors_origins)
    }
    if origin.rstrip("/").lower() not in allowed:
        raise HTTPException(403, "cross-origin export request rejected")


def _safe_detail(value: Any) -> Any:
    """Make validation error details encodable (lone surrogates must not 500)."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {str(key): _safe_detail(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_detail(item) for item in value]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value).encode("utf-8", "backslashreplace").decode("utf-8")


@api.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": _safe_detail(exc.errors())})


def _validated_text(value: str, field: str) -> str:
    """Reject NUL, control characters and lone surrogates at the boundary."""
    if "\x00" in value:
        raise ValueError(f"{field} contains a NUL byte")
    if any(ord(char) < 32 and char not in "\n\t\r" for char in value):
        raise ValueError(f"{field} contains control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field} contains invalid unicode") from None
    return value


def _positive_limit(value: int, *, cap: int, default: int) -> int:
    """Bound every list limit; SQLite LIMIT -1 would dump the whole table."""
    if value < 1:
        raise HTTPException(400, "limit must be >= 1")
    return min(value, cap)


class ChatRequest(BaseModel):
    message: str
    channel: str = "api"
    subject: str | None = None
    conversation_id: str | None = None
    attachments: list[Any] = Field(default_factory=list)
    attachment_ids: list[str] = Field(default_factory=list)
    # Per-request memory-recall opt-out. Omitted (null) means "no request
    # choice": fall through to the conversation setting, then the global
    # default. ``false`` skips recall for this request only; nothing stored is
    # changed. It is not persisted, so the next request recalls normally.
    memory_recall: bool | None = Field(
        default=None,
        description=(
            "Set false to skip automatic memory recall for this request only. "
            "Omit to use the conversation setting or the global default. Stored "
            "memory and settings are never modified."
        ),
    )

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str) -> str:
        return _validated_text(value, "message")

    @field_validator("conversation_id")
    @classmethod
    def _check_conversation_id(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if len(value) > 256 or any(ord(char) < 33 for char in value):
            raise ValueError("conversation_id must be a short, control-free identifier")
        return value


class ModelSelectRequest(BaseModel):
    """Pick an already-configured provider as the live default model."""

    provider: str = Field(min_length=1, max_length=128)


class ChatResponse(BaseModel):
    """Stable shape of POST /chat, including its error responses.

    A failed model turn is a normal HTTP response with ``status="error"``; a
    browser must never receive an opaque 500 (or a raw provider exception) for
    an empty/truncated model answer.
    """

    conversation_id: str
    content: str
    status: str
    provider: str = ""
    model: str = ""
    usage: dict[str, Any] = Field(default_factory=dict)
    memories_used: list[str] = Field(default_factory=list)
    tool_results: list[dict[str, Any]] = Field(default_factory=list)
    tool_calls_pending: list[str] = Field(default_factory=list)
    simulated: bool = False
    # Router status is a structured report, not a plain status string.
    model_status: Any = None
    error: dict[str, Any] | None = None


class DelegateRequest(BaseModel):
    objective: str = Field(min_length=1, max_length=8000)
    agent_id: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)
    verify: bool = True

    @field_validator("objective")
    @classmethod
    def _check_objective(cls, value: str) -> str:
        return _validated_text(value, "objective")


class AttachmentUploadRequest(BaseModel):
    name: str
    mime: str
    data_base64: str
    conversation_id: str | None = None


class ChatStreamRequest(BaseModel):
    message: str
    channel: str = "api"
    subject: str | None = None
    conversation_id: str | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    attachment_ids: list[str] = Field(default_factory=list)
    # Same per-request opt-out as ChatRequest.memory_recall.
    memory_recall: bool | None = Field(
        default=None,
        description=(
            "Set false to skip automatic memory recall for this request only. "
            "Omit to use the conversation setting or the global default."
        ),
    )

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str) -> str:
        return _validated_text(value, "message")

    @field_validator("conversation_id")
    @classmethod
    def _check_conversation_id(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if len(value) > 256 or any(ord(char) < 33 for char in value):
            raise ValueError("conversation_id must be a short, control-free identifier")
        return value


class SteerRequest(BaseModel):
    """An operator correction for the turn running in a conversation."""

    content: str = Field(min_length=1, max_length=8000)

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str) -> str:
        return _validated_text(value, "content")


class TaskRequest(BaseModel):
    objective: str
    plan: list[str] | None = None
    dependencies: list[str] | None = None
    owner_agent: str | None = None


class GoalCreateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    # Operator goals are the default for the global surface; a conversation
    # goal must name its chat and keeps the existing one-live-per-chat rule.
    scope: str = "operator"
    conversation_id: str | None = None
    criteria: list[str] = Field(default_factory=list)
    max_continuations: int | None = Field(default=None, ge=1, le=20)
    token_budget: int | None = Field(default=None, ge=1, le=1_000_000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class GoalUpdateRequest(BaseModel):
    # "judge" runs one progress-only pass (never enqueues a turn). Any other
    # value is a plain edit of the fields below.
    action: str | None = None
    text: str | None = Field(default=None, min_length=1, max_length=4000)
    criteria: list[str] | None = None
    metadata: dict[str, Any] | None = None
    transcript: str | None = Field(default=None, max_length=50_000)


class MemoryRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    category: str = "semantic"
    kind: str = "fact"
    tags: list[str] = Field(default_factory=list)
    confidence: float = 0.7


class ApprovalRequest(BaseModel):
    # Ordinary command approvals keep the legacy approved/confirm_action shape.
    approved: bool | None = None
    resolver: str = "user"
    # The approval's own action string must be echoed back. A blind or stale
    # client that POSTs ``{approved: true}`` for whatever id it last polled
    # cannot drive a HIGH-risk decision; the dashboard sends the row's action.
    confirm_action: str | None = None
    # Schedule cards are digest-bound choices, not booleans. The client must
    # echo the proposal digest it actually displayed and name one frozen choice.
    choice: str | None = None
    confirm_proposal_digest: str | None = None
    deny_reason: str | None = None
    # On a batched schedule card this names the 1-based jobs to keep. It is
    # required for an allow and is never defaulted to "all". Strict integers
    # only: [true], ["1"] and [1.0] must be refused, not silently coerced.
    include: list[StrictInt] | None = None


class ApprovalAckRequest(BaseModel):
    # The surface is derived from the authenticated route, never this body.
    surface: str | None = None


class OperatorToolRequest(BaseModel):
    # Only approval decisions are exposed on the privileged surface.
    name: str = "approval_resolve"
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolRunRequest(BaseModel):
    # Kept only so a mismatched value can be rejected explicitly: the URL
    # path is the sole tool identity. task_id/correlation_id scope the quota.
    name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    approval_id: str | None = None
    dry_run: bool = False
    task_id: str | None = None
    correlation_id: str | None = None
    max_tool_calls: int | None = Field(default=None, ge=1, le=1000)


class SkillRunRequest(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChannelSendRequest(BaseModel):
    target: str = Field(min_length=1, max_length=512)
    text: str = Field(min_length=1, max_length=8000)
    subject: str | None = None
    idempotency_key: str | None = None

    @field_validator("text")
    @classmethod
    def _check_text(cls, value: str) -> str:
        return _validated_text(value, "text")


class ChannelEnableRequest(BaseModel):
    """Runtime enrollment payload: credential values by field name, admission
    allowlist and optional admission mode. Values are never echoed back."""
    values: dict[str, str] = Field(default_factory=dict)
    allowlist: list[str] = Field(default_factory=list)
    mode: str | None = None


class ChannelValidateRequest(BaseModel):
    """Offline, value-free field check used by the guided onboarding form."""
    values: dict[str, str] = Field(default_factory=dict)
    allowlist: list[str] = Field(default_factory=list)
    mode: str | None = None


class OnboardingStartRequest(BaseModel):
    """Optional TTL override; the server, never the client, builds setup URLs."""
    ttl_seconds: float | None = Field(default=None, ge=1.0, le=300.0)


class OnboardingRedeemRequest(BaseModel):
    code: str = Field(min_length=20, max_length=128)

    @field_validator("code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError("setup code must be an opaque URL-safe token")
        return value


@api.middleware("http")
async def api_auth(request: Request, call_next):
    """Optional bearer-token auth.

    Loopback, local-only use needs no token. When LEO_API_TOKEN is configured,
    every interactive route requires it; provider webhooks authenticate with
    their own HMAC signatures instead.
    """
    token = os.getenv("LEO_API_TOKEN")
    path = request.url.path
    if path.startswith("/webhooks/") or path == "/health":
        request.state.principal = "webhook" if path.startswith("/webhooks/") else "health"
        return await call_next(request)
    # EventSource cannot set a Bearer header. The only exception is a valid,
    # unconsumed stream token; it is exchanged here exactly once and is valid
    # for this SSE request alone.
    if path == "/events/stream":
        principal = consume_stream_token(request.query_params.get("token"))
        if principal is None:
            return JSONResponse({"detail": "stream token required or expired"}, status_code=401)
        request.state.principal = principal
        return await call_next(request)
    if token:
        header = request.headers.get("authorization", "")
        supplied = header[7:] if header.lower().startswith("bearer ") else request.headers.get("x-leo-token", "")
        if not supplied or not hmac.compare_digest(str(supplied), token):
            if path == "/v1" or path.startswith("/v1/"):
                # OpenAI clients parse this envelope, not FastAPI's {"detail"}.
                return openai_error(
                    401,
                    "Missing or invalid API key.",
                    error_type="authentication_error",
                    code="invalid_api_key",
                )
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        request.state.principal = "api-token"
    else:
        request.state.principal = "local"
    return await call_next(request)


@api.get("/health")
async def health() -> dict[str, Any]:
    return await get_app().health()


@api.get("/status")
async def status(request: Request) -> dict[str, Any]:
    app = get_app()
    authenticated = getattr(request.state, "principal", "") in ("api-token", "event-stream")
    from ..agents import profile as agent_profile

    return {
        "health": await app.health(),
        "pending_approvals": await app.permissions.pending_approvals(),
        "recent_events": [
            e.model_dump() for e in visible_events(
                await app.events.history(limit=20), authenticated=authenticated
            )
        ],
        # Degraded channels have send credentials but cannot verify signed
        # ingress; never let the dashboard imply they are fully verified.
        "channel_verification": [
            item for item in _channel_verification() if item["status"] == "degraded"
        ],
        # Appended for the operator profile: new turns are refused while true.
        "agent_paused": await agent_profile.is_paused(),
    }


def _channel_verification() -> list[dict[str, Any]]:
    from ..integrations.channels import verification_report

    return verification_report()


def _channel_verification_for(channel: str) -> dict[str, Any] | None:
    return next(
        (item for item in _channel_verification() if item["channel"] == channel), None
    )


@api.post("/attachments")
async def upload_attachment(req: AttachmentUploadRequest) -> dict[str, Any]:
    """Store a validated local attachment and return its metadata."""
    try:
        record = await get_app().attachments.save(
            req.name, req.mime, req.data_base64, req.conversation_id
        )
    except AttachmentError as exc:
        raise HTTPException(400, str(exc))
    await db.execute(
        "INSERT INTO audit_log(ts,actor,action,resource,risk,decision,reason,metadata) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (utcnow(), "api", "attachment.upload", record["id"], "low", "allowed",
         "validated attachment stored", json.dumps({"mime": record["mime"], "size": record["size"]})),
    )
    return get_app().attachments.public(record)


@api.get("/attachments/{attachment_id}/content")
async def attachment_content(attachment_id: str) -> FileResponse:
    store = get_app().attachments
    record = await store.get(attachment_id)
    if not record:
        raise HTTPException(404, "attachment not found")
    # Re-check containment, regular-file status, MIME and size at request time:
    # the file may have been swapped for a symlink or the row tampered with
    # since the upload passed validation.
    path = store.resolve_content(record)
    if path is None:
        raise HTTPException(404, "attachment content unavailable")
    return FileResponse(
        path, media_type=record["mime"], filename=str(record.get("name") or "attachment")
    )


def _request_turn(
    request: Request,
    *,
    surface: str,
    channel: str | None = None,
    subject: str | None = None,
    conversation_id: str | None = None,
    source: str = "api",
) -> TurnContext:
    """Trusted turn context for one HTTP route.

    The authenticated request state decides ``principal``; the route decides
    ``surface``/``source``. Request-body ``channel``/``subject`` are routing
    hints only and can never become authority.
    """
    principal = str(getattr(request.state, "principal", "local") or "local")
    return TurnContext(
        principal=principal,
        channel=str(channel or surface),
        conversation_id=conversation_id,
        target=str(subject) if subject is not None else None,
        surface=surface,
        capabilities=surface_capabilities(surface),
        origin=f"api:{principal}",
        source=source,
    )


async def _require_turn_admission(app: LeoApp, text: str) -> None:
    """Map the operator pause to HTTP 409 before a chat turn starts."""
    from ..agents.profile import AgentPausedError

    try:
        await app.admit_turn(text)
    except AgentPausedError as exc:
        raise HTTPException(409, str(exc)) from exc


@api.post("/chat")
async def chat(request: Request, req: ChatRequest) -> dict[str, Any]:
    if not req.message.strip() and not req.attachments and not req.attachment_ids:
        raise HTTPException(400, "empty message")
    await _require_turn_admission(get_app(), req.message)
    try:
        combined = list(req.attachments) + [{"id": item} for item in req.attachment_ids]
        # The blocking route cannot wait for a mid-flight card decision, so its
        # surface is explicitly incapable no matter what the body says.
        turn = _request_turn(
            request,
            surface="api",
            channel=req.channel,
            subject=req.subject,
            conversation_id=req.conversation_id,
        )
        result = await get_app().ask(
            req.message, req.channel, req.subject, req.conversation_id, combined,
            turn=turn, memory_recall=req.memory_recall,
        )
    except Exception as exc:  # noqa: BLE001 - boundary must never leak a 500/raw traceback
        code = str(getattr(exc, "code", None) or type(exc).__name__)[:80]
        result = ChatResponse(
            conversation_id=req.conversation_id or new_id("conv"),
            content=f"The model could not produce an answer for this turn. (code: {code})",
            status="error",
            error={"code": code, "message": f"model request failed ({code})"},
        ).model_dump(mode="json")
    if result.get("status") == "error":
        # Even on failure the client gets the same ChatResponse shape as a
        # successful turn, with preview URLs stripped for browser principals.
        return sanitize_message_payload(
            ChatResponse(**result).model_dump(mode="json", exclude_none=True), request
        )
    # The blocking transport carries the same model/tool output as /chat/stream
    # and /conversations. A browser without the API token must not be able to
    # lift a preview URL or raw capability out of `content`/`tool_results`.
    return sanitize_message_payload(result, request)


@api.post("/chat/stream")
async def chat_stream(request: Request, req: ChatStreamRequest) -> StreamingResponse:
    """Server-sent events for a live chat turn.

    Each event is a JSON object in an SSE ``data:`` line. The stream closes
    with ``run.finished`` (or ``error`` followed by ``run.finished``).
    """
    if not req.message.strip() and not req.attachments and not req.attachment_ids:
        raise HTTPException(400, "empty message")
    app = get_app()
    await _require_turn_admission(app, req.message)
    conversation_id = req.conversation_id
    # An interrupt-class command (/stop) is dispatched inline even while a turn
    # runs. It is not a turn itself, so it neither collides with the active-run
    # guard nor becomes the conversation's tracked stream.
    commands = getattr(app, "commands", None)
    interrupt = bool(commands and commands.is_interrupt(req.message))
    if conversation_id and conversation_id in app._active_conversations and not interrupt:
        raise HTTPException(409, "a run is already active for this conversation")
    tracked = bool(conversation_id) and not interrupt
    if tracked:
        app._active_conversations.add(conversation_id)

    async def generate():
        try:
            combined = list(req.attachments) + [{"id": item} for item in req.attachment_ids]
            # The authenticated web/Electron stream is the capable dashboard
            # surface. A body channel is still only a routing hint.
            turn = _request_turn(
                request,
                surface="web",
                channel=req.channel,
                subject=req.subject,
                conversation_id=req.conversation_id,
            )
            async for event in app.ask_stream(
                req.message, req.channel, req.subject, req.conversation_id,
                combined, turn=turn, memory_recall=req.memory_recall,
            ):
                # tool.finished echoes tool results, which can contain a live
                # preview URL. A browser without the API token must not be able
                # to lift the bearer token out of the live stream either.
                payload = sanitize_message_payload(event, request)
                yield "data: " + json.dumps(payload, default=str, ensure_ascii=False) + "\n\n"
        finally:
            if tracked:
                app._active_conversations.discard(conversation_id)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@api.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict[str, Any]:
    try:
        outcome = await get_app().cancel_run(run_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"cancelled": outcome == "cancelled", "status": outcome}


@api.post("/conversations/{conversation_id}/stop")
async def stop_conversation(conversation_id: str) -> dict[str, Any]:
    """Request that the live turn in this conversation stop now.

    The dashboard sends a typed ``/stop`` here while its stream is open: the
    normal chat endpoint owns one run per conversation, so routing the command as
    a turn would reject it (409) or queue it behind the turn it is meant to stop.
    """
    stopping = await get_app().request_turn_stop(conversation_id, requested_by="dashboard:stop")
    return {"stopping": bool(stopping), "conversation_id": conversation_id}


# -- mid-turn steering ------------------------------------------------------
# A correction is durable, not a second chat turn: the running turn claims it
# atomically at its next model boundary, so the live request and its tool
# results are never touched from this route.
@api.post("/conversations/{conversation_id}/steer", status_code=202)
async def steer_conversation(
    request: Request, conversation_id: str, req: SteerRequest
) -> dict[str, Any]:
    """Queue an operator correction for the turn running in this conversation."""
    from ..gateway.steer import enqueue_steer

    if not await db.fetchone("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)):
        raise HTTPException(404, "conversation not found")
    if not req.content.strip():
        raise HTTPException(400, "empty steer")
    principal = str(getattr(request.state, "principal", "local") or "local")
    steer_id = await enqueue_steer(
        conversation_id,
        req.content,
        metadata={"source": "api", "principal": principal},
    )
    return {"steer_id": steer_id}


@api.get("/conversations/{conversation_id}/steers")
async def list_conversation_steers(
    request: Request, conversation_id: str, limit: int = 20
) -> dict[str, Any]:
    """Recent steers for one conversation, newest first."""
    from ..gateway.steer import list_steers

    if not await db.fetchone("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)):
        raise HTTPException(404, "conversation not found")
    bounded = max(1, min(int(limit), 100))
    steers = await list_steers(conversation_id, limit=bounded)
    return sanitize_message_payload(
        {"conversation_id": conversation_id, "steers": steers}, request
    )


@api.get("/conversations")
async def list_conversations(request: Request, limit: int = 50) -> dict[str, Any]:
    """Conversation switcher rows for the chat sidebar.

    Only conversations with at least one message are listed (an unsent
    "new chat" never lands here), newest activity first.
    """
    from .. import db

    capped = max(1, min(limit, 200))
    rows = await db.fetchall(
        """
        SELECT c.id, c.channel, c.subject, c.created_at, c.updated_at,
               (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count,
               (SELECT m.content FROM messages m WHERE m.conversation_id = c.id
                 AND m.role = 'user' ORDER BY m.id LIMIT 1) AS first_user,
               (SELECT m.content FROM messages m WHERE m.conversation_id = c.id
                 ORDER BY m.id DESC LIMIT 1) AS preview,
               (SELECT m.role FROM messages m WHERE m.conversation_id = c.id
                 ORDER BY m.id DESC LIMIT 1) AS preview_role
        FROM conversations c
        WHERE EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id)
        ORDER BY c.updated_at DESC, c.rowid DESC
        LIMIT ?
        """,
        (capped,),
    )
    conversations = []
    for row in rows:
        record = dict(row)
        title = (record.pop("first_user") or "").strip() or "Untitled conversation"
        record["title"] = title[:80] + ("…" if len(title) > 80 else "")
        preview = (record.get("preview") or "").strip()
        record["preview"] = preview[:140] + ("…" if len(preview) > 140 else "")
        conversations.append(record)
    return sanitize_message_payload({"conversations": conversations}, request)


# The chat feed only renders a short excerpt per tool card, but a long
# session stores multi-hundred-KB tool payloads -- a 2,688-message
# conversation carried 8.8 MB of tool output, which made the endpoint (and
# the redaction pass over it) take minutes. Tool rows are bounded here,
# keeping the JSON shape the UI parses; the database and the export
# endpoints retain the full result.
MAX_FEED_TOOL_RESULT_CHARS = 16_000
_BOUNDED_TOOL_FIELDS = ("result", "output", "text", "content", "data")


def _bound_tool_feed_content(raw: Any) -> Any:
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


@api.get("/conversations/{conversation_id}")
async def conversation(
    request: Request, conversation_id: str, after_id: int = 0
) -> dict[str, Any]:
    """Chat feed for one conversation, optionally only rows after ``after_id``.

    ``after_id`` powers live appends: an open dashboard asks for newer rows
    when the busy event feed reports activity in the conversation, instead of
    re-downloading (and re-redacting) the whole history. ``latest_id`` is the
    highest row id at this instant, so an empty incremental page still tells
    the client where to resume.

    Tool rows are bounded (see ``MAX_FEED_TOOL_RESULT_CHARS``); user and
    assistant text is returned in full. Use the export endpoints when the
    complete tool payloads are needed.
    """
    from .. import db

    meta = await db.fetchone(
        "SELECT id, channel, subject, created_at, updated_at FROM conversations WHERE id=?",
        (conversation_id,),
    )
    if not meta:
        raise HTTPException(404, "conversation not found")
    rows = await db.fetchall(
        "SELECT id, role, content, created_at, metadata FROM messages "
        "WHERE conversation_id=? AND id>? ORDER BY id",
        (conversation_id, max(0, int(after_id))),
    )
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
            record["content"] = _bound_tool_feed_content(record.get("content"))
        messages.append(record)
    return sanitize_conversation_feed({
        "conversation_id": conversation_id,
        "channel": meta["channel"],
        "subject": meta["subject"],
        "created_at": meta["created_at"],
        "updated_at": meta["updated_at"],
        "latest_id": int(latest["latest_id"] if latest else 0),
        "messages": messages,
    }, request)


@api.get("/conversations/{conversation_id}/export")
async def export_conversation_manifest(request: Request, conversation_id: str) -> dict[str, Any]:
    """Read-only manifest: list existing exports; GET never writes a file.

    A caller discovers the stable filenames here, then uses POST with bounded
    ``limit``/``after_id`` to create or advance one of them.
    """
    from .. import db

    if not await db.fetchone("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)):
        raise HTTPException(404, "conversation not found")
    settings = get_app().settings
    root = Path(settings.resolve(settings.paths.exports)).resolve()
    prefix = f"conversation-{conversation_tools._slug(conversation_id)}"
    exports: list[dict[str, Any]] = []
    if root.is_dir():
        for item in sorted(root.glob(f"{prefix}.*")):
            if item.is_symlink() or not item.is_file():
                continue
            exports.append({
                "path": str(item),
                "bytes": item.stat().st_size,
                "format": item.suffix.lstrip("."),
            })
    return sanitize_message_payload({
        "conversation_id": conversation_id,
        "method": "POST",
        "exports": exports,
        "limit": {"default": conversation_tools.DEFAULT_LIMIT,
                  "max": conversation_tools.MAX_MESSAGES},
        "after_id": "message id cursor; responses report next_cursor",
    }, request)


@api.post("/conversations/{conversation_id}/export")
async def export_conversation(
    request: Request,
    conversation_id: str,
    format: str = "md",
    redact: bool = True,
    limit: int = conversation_tools.DEFAULT_LIMIT,
    after_id: str | None = None,
) -> dict[str, Any]:
    """Write one bounded transcript below ``settings.paths.exports``.

    Writing is a POST guarded by the configured Origin and a rate limit; GET
    is a read-only manifest. The HTTP route is a thin adapter over the same
    shared redaction, size-bound and atomic path-confinement core used by
    ``conversation_export`` and ``/export``. It never accepts an output path
    from the caller and reports the real file, byte count and message count;
    failures are surfaced, not simulated. ``limit``/``after_id`` allow a full
    transcript to be exported in bounded pages.
    """
    from .. import db

    _require_safe_export_origin(request)
    # Match the sibling conversation routes: a missing conversation is a 404,
    # while an invalid export option or an unsafe target is a client error.
    if not await db.fetchone("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)):
        raise HTTPException(404, "conversation not found")
    principal = str(getattr(request.state, "principal", "local") or "local")
    await _check_export_rate(principal)
    try:
        result = await conversation_tools.write_export(
            conversation_id=conversation_id,
            fmt=format,
            redact=redact,
            after_id=after_id,
            limit=limit,
            ctx={"settings": get_app().settings},
        )
    except ExportStorageError as exc:
        raise HTTPException(429, str(exc))
    except (ValueError, PermissionError, IsADirectoryError) as exc:
        raise HTTPException(400, str(exc))
    except OSError as exc:
        raise HTTPException(500, f"conversation export could not be written: {exc}")
    return sanitize_message_payload(result, request)


@api.delete("/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str) -> dict[str, Any]:
    """Remove a conversation and its messages. Audit-recorded, irreversible."""
    from .. import db

    existing = await db.fetchone("SELECT id FROM conversations WHERE id=?", (conversation_id,))
    if not existing:
        raise HTTPException(404, "conversation not found")
    attachments = await db.fetchall(
        "SELECT id, path FROM attachments WHERE conversation_id=?", (conversation_id,)
    )
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM messages WHERE conversation_id=?", (conversation_id,))
        await conn.execute("DELETE FROM attachments WHERE conversation_id=?", (conversation_id,))
        await conn.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
    # Files are outside the transaction: remove them best-effort, but only if
    # the stored path is still contained by the workspace root (a tampered DB
    # row must never turn a delete into arbitrary file removal).
    root = get_app().settings.root.resolve()
    for record in attachments:
        try:
            path = Path(record["path"]).resolve()
            if path.is_relative_to(root) and path.is_file():
                path.unlink()
        except (OSError, ValueError):
            pass
    await db.execute(
        "INSERT INTO audit_log(ts,actor,action,resource,risk,decision,reason,metadata) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (utcnow(), "api", "conversation.delete", conversation_id, "low", "allowed",
         "dashboard conversation removal",
         json.dumps({"attachments_removed": len(attachments)})),
    )
    return {"deleted": conversation_id}


@api.get("/tasks")
async def list_tasks(status: str | None = None) -> dict[str, Any]:
    from ..contracts import TaskStatus

    if status is not None:
        try:
            status = TaskStatus(status).value
        except ValueError:
            raise HTTPException(400, f"unknown task status: {status!r}")
    return {"tasks": [t.model_dump(mode="json") for t in await get_app().tasks.list(status=status)]}


@api.post("/tasks")
async def create_task(req: TaskRequest) -> dict[str, Any]:
    task = await get_app().tasks.create(
        req.objective, plan=req.plan, dependencies=req.dependencies, owner_agent=req.owner_agent
    )
    return task.model_dump(mode="json")


@api.get("/tasks/{task_id}")
async def get_task(task_id: str) -> dict[str, Any]:
    task = await get_app().tasks.get(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    return task.model_dump(mode="json")


@api.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str) -> dict[str, Any]:
    try:
        return {"cancelled": await get_app().tasks.cancel(task_id)}
    except KeyError:
        raise HTTPException(404, "task not found")
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@api.post("/tasks/{task_id}/run")
async def run_task(task_id: str) -> dict[str, Any]:
    """Run one durable task through the registered default worker."""
    from ..contracts import TaskStatus

    app = get_app()
    task = await app.tasks.get(task_id)
    if task is None:
        raise HTTPException(404, "task not found")
    finished = await app.tasks.run(task_id, app._default_task_worker)
    succeeded = finished.status is TaskStatus.COMPLETED
    return {
        "success": succeeded,
        "task": finished.model_dump(mode="json"),
    }


# -- standing goals: operator list and per-conversation goals -----------------
# Continuation is explicit in every response so no caller can assume a silent
# loop: conversation goals keep the bounded post-turn loop, operator goals are
# only ever advanced by an explicit judge pass (which never enqueues a turn).
_GOAL_CONTINUATION: dict[str, dict[str, Any]] = {
    "conversation": {
        "mode": "post_turn_loop",
        "auto_continue": True,
        "detail": (
            "after a qualifying turn the judge may enqueue one more ordinary "
            "turn in the goal's conversation, bounded by max_continuations and "
            "token_budget"
        ),
    },
    "operator": {
        "mode": "manual_progress",
        "auto_continue": False,
        "detail": (
            "no turn is ever enqueued; PATCH /goals/{id} with action=judge "
            "records the verdict in place and may complete the goal"
        ),
    },
}


def _goal_view(goal: Any) -> dict[str, Any]:
    data = goal.model_dump(mode="json")
    scope = str(data.get("scope") or GoalScope.CONVERSATION.value)
    data["continuation"] = _GOAL_CONTINUATION.get(
        scope, _GOAL_CONTINUATION[GoalScope.CONVERSATION.value]
    )
    return data


async def _goal_mutation(awaitable: Any) -> dict[str, Any]:
    """Map the service's lifecycle errors onto HTTP without inventing state."""
    try:
        goal = await awaitable
    except KeyError:
        raise HTTPException(404, "goal not found")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"goal": _goal_view(goal)}


@api.get("/goals")
async def list_goals(
    scope: str | None = None,
    status: str | None = None,
    conversation_id: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    if scope is not None and scope not in {item.value for item in GoalScope}:
        raise HTTPException(400, f"unknown goal scope: {scope!r}")
    goals = await get_app().goals.list(
        conversation_id=conversation_id,
        scope=scope,
        status=status,
        limit=_positive_limit(limit, cap=1000, default=100),
    )
    return {
        "goals": [_goal_view(goal) for goal in goals],
        "continuation": _GOAL_CONTINUATION,
    }


@api.post("/goals")
async def create_goal(req: GoalCreateRequest) -> dict[str, Any]:
    try:
        scope = GoalScope(req.scope)
    except ValueError:
        raise HTTPException(400, f"unknown goal scope: {req.scope!r}")
    app = get_app()
    try:
        if scope is GoalScope.CONVERSATION:
            conversation = str(req.conversation_id or "").strip()
            if not conversation:
                raise HTTPException(400, "conversation goals require conversation_id")
            goal = await app.goals.create(
                conversation,
                req.text,
                criteria=req.criteria,
                max_continuations=req.max_continuations,
                token_budget=req.token_budget,
                metadata=req.metadata,
            )
        else:
            goal = await app.goals.create_operator(
                req.text,
                criteria=req.criteria,
                conversation_id=req.conversation_id,
                max_continuations=req.max_continuations,
                token_budget=req.token_budget,
                metadata=req.metadata,
            )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"goal": _goal_view(goal)}


@api.patch("/goals/{goal_id}")
async def update_goal(goal_id: str, req: GoalUpdateRequest) -> dict[str, Any]:
    app = get_app()
    action = str(req.action or "").strip().lower()
    if action == "judge":
        try:
            decision = await app.goals.judge_goal(
                goal_id, transcript=req.transcript or ""
            )
        except KeyError:
            raise HTTPException(404, "goal not found")
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        goal = await app.goals.get(goal_id)
        if goal is None:
            raise HTTPException(404, "goal not found")
        return {
            "goal": _goal_view(goal),
            "decision": decision.model_dump(mode="json"),
        }
    if action not in ("", "show", "get", "edit", "update"):
        raise HTTPException(400, f"unknown goal action: {action!r}")
    try:
        if req.text is not None or req.criteria is not None or req.metadata is not None:
            goal = await app.goals.update_goal(
                goal_id, text=req.text, criteria=req.criteria, metadata=req.metadata
            )
        else:
            goal = await app.goals.get(goal_id)
            if goal is None:
                raise KeyError(goal_id)
    except KeyError:
        raise HTTPException(404, "goal not found")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"goal": _goal_view(goal)}


@api.post("/goals/{goal_id}/pause")
async def pause_goal(goal_id: str) -> dict[str, Any]:
    return await _goal_mutation(get_app().goals.pause_goal(goal_id))


@api.post("/goals/{goal_id}/resume")
async def resume_goal(goal_id: str) -> dict[str, Any]:
    return await _goal_mutation(get_app().goals.resume_goal(goal_id))


@api.post("/goals/{goal_id}/complete")
async def complete_goal(goal_id: str) -> dict[str, Any]:
    return await _goal_mutation(get_app().goals.complete_goal(goal_id))


@api.get("/approvals")
async def approvals() -> dict[str, Any]:
    pending = await get_app().permissions.pending_approvals()
    # ``approvals`` stays the legacy raw-row shape for existing callers. The
    # card projection is additive and never carries authority of its own.
    cards = project_cards(pending)
    return {
        "approvals": pending,
        # The shared ScheduleCardView projection: choices carry value+label so
        # every renderer shows the frozen choice set without guessing.
        "cards": [card.view().model_dump(mode="json") for card in cards],
    }


def _require_decision_origin(request: Request) -> None:
    """Approval decisions are an operator surface; reject drive-by browsers.

    Any page open in a local browser can POST to the loopback bind; CORS only
    blocks reading the response, not the side effect. Cross-origin fetches are
    rejected via ``Sec-Fetch-Site`` and the ``Origin`` allowlist. Non-browser
    clients (CLI, tests, agents) send neither header and keep working.
    """
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        raise HTTPException(403, "cross-site approval decision rejected")
    origin = (request.headers.get("origin") or "").strip().rstrip("/").lower()
    if not origin:
        return
    allowed = {
        item.rstrip("/").lower()
        for item in cors_origins(_Settings.load().server.cors_origins)
    }
    if origin in allowed:
        return
    host = (request.headers.get("host") or "").strip().lower()
    if host and origin in (f"http://{host}", f"https://{host}"):
        return
    raise HTTPException(403, "cross-origin approval decision rejected")


def _schedule_operator_turn(request: Request) -> TurnContext:
    """Build the trusted operator context for an unasked schedule mutation.

    Authority comes from the middleware-authenticated route identity, never from
    a request-body channel/subject. Browser callers must be same-origin on an
    allowed loopback/configured host; when ``LEO_API_TOKEN`` is configured the
    mutation must carry that token. The actor is ``api:<authenticated principal>``
    so the audit row names the real operator boundary that performed the write.
    Ordinary command approvals keep their separate compatibility resolver.
    """
    _require_decision_origin(request)
    principal = str(getattr(request.state, "principal", "") or "")
    configured_token = os.getenv("LEO_API_TOKEN")
    if configured_token and principal != "api-token":
        raise HTTPException(401, "schedule mutation requires LEO_API_TOKEN")
    if principal not in ("api-token", "local"):
        raise HTTPException(403, "schedule mutation requires an operator surface")

    host_header = (request.headers.get("host") or "").strip().lower()
    hostname = urlsplit(f"http://{host_header}").hostname or "" if host_header else ""
    allowed_origins = {
        item.rstrip("/").lower()
        for item in cors_origins(_Settings.load().server.cors_origins)
    }
    allowed_hosts = set(_LOCAL_HOSTS) | {
        urlsplit(origin).hostname or "" for origin in allowed_origins
    }
    allowed_hosts.discard("")
    if hostname not in allowed_hosts:
        raise HTTPException(403, "schedule mutation requires a trusted host")
    origin = (request.headers.get("origin") or "").strip().rstrip("/").lower()
    if origin:
        parsed = urlsplit(origin)
        if parsed.hostname != hostname or hostname not in allowed_hosts:
            raise HTTPException(403, "cross-origin schedule mutation rejected")
        if origin not in allowed_origins and origin != f"{parsed.scheme}://{hostname}":
            raise HTTPException(403, "cross-origin schedule mutation rejected")

    actor = f"api:{principal}"
    # The dashboard origin is a card-capable surface; operator direct writes do
    # not need a card, but using its real capability keeps one context shape.
    return TurnContext(
        principal=actor,
        channel="api",
        surface="web",
        capabilities=surface_capabilities("web"),
        origin=actor,
        source="operator",
    )


def _schedule_http_error(exc: BaseException) -> HTTPException:
    code = str(getattr(exc, "code", "") or type(exc).__name__)
    message = str(getattr(exc, "message", "") or exc)
    status = 404 if code == "unknown_schedule" else 400
    return HTTPException(status, f"{code}: {message}")


@api.post("/approvals/{approval_id}/ack")
async def acknowledge_approval(
    approval_id: str, request: Request, req: ApprovalAckRequest | None = None
) -> dict[str, Any]:
    """Acknowledge a presented schedule card without deciding anything.

    The dashboard/Electron stream is the presenting surface. A body-supplied
    surface is ignored: route identity wins. Ack never grants authority and
    never marks an approval approved.
    """
    _require_decision_origin(request)
    try:
        card = await get_app().permissions.acknowledge_schedule_card(
            approval_id, surface="web"
        )
    except KeyError:
        raise HTTPException(404, "approval not found")
    except PermissionError as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"card": card.model_dump(mode="json")}


@api.post("/approvals/{approval_id}/resolve")
async def resolve_approval(approval_id: str, req: ApprovalRequest, request: Request) -> dict[str, Any]:
    from .. import db

    _require_decision_origin(request)
    row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if not row:
        raise HTTPException(404, "approval not found")
    principal = str(getattr(request.state, "principal", "local") or "local")

    if is_schedule_kind(row["kind"]):
        # A schedule decision is a frozen choice bound to the proposal digest
        # the client displayed. ``approved``/``confirm_action`` are not enough.
        if not req.choice or not req.confirm_proposal_digest:
            raise HTTPException(
                409,
                "schedule approval requires choice and confirm_proposal_digest",
            )
        try:
            resolution = await get_app().permissions.resolve_schedule_card(
                approval_id,
                choice=req.choice,
                resolver=f"operator:{principal}",
                confirm_proposal_digest=req.confirm_proposal_digest,
                deny_reason=req.deny_reason,
                include=req.include,
            )
        except KeyError:
            raise HTTPException(404, "approval not found")
        except PermissionError as exc:
            raise HTTPException(403, str(exc))
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        if resolution.status == "expired":
            raise HTTPException(
                409,
                {
                    "status": resolution.status,
                    "outcome": resolution.outcome,
                    "decline_message": resolution.decline_message,
                    "approval_id": approval_id,
                },
            )
        card = await get_app().permissions.get_schedule_card(approval_id)
        return {
            **resolution.as_dict(),
            "protocol_version": row["protocol_version"],
            "card": card.model_dump(mode="json") if card is not None else None,
        }

    # Legacy command-kind compatibility wrapper: unchanged wording, binding and
    # resolver identity except that a missing boolean is now explicit.
    if req.approved is None:
        raise HTTPException(409, "command approval requires approved: true/false")
    if not req.confirm_action or str(req.confirm_action) != str(row["action"]):
        raise HTTPException(
            409,
            f"approval confirmation required: resend with confirm_action={row['action']!r}",
        )
    # The requester does not get to choose the identity recorded as resolver.
    try:
        decision = await get_app().permissions.resolve_approval(
            approval_id, req.approved, principal
        )
    except KeyError:
        raise HTTPException(404, "approval not found")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return decision.model_dump(mode="json")


# -- operator action policy ------------------------------------------------


class PolicyUpdateRequest(BaseModel):
    decision: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Optional evidence: the pending (or already approved) proposal a model
    # created through policy_propose. It is checked against action/resource
    # and the proposed decision before the row is applied.
    approval_id: str | None = None
    reason: str | None = None


@api.get("/policies")
async def list_action_policies() -> dict[str, Any]:
    """Read every operator policy row plus the validated vocabulary."""
    from ..security import policy as action_policy

    return {
        "policies": await action_policy.list_policies(),
        "action_classes": [
            {"name": name, "description": text}
            for name, text in sorted(action_policy.ACTION_CLASSES.items())
        ],
        "decisions": list(action_policy.DECISIONS),
    }


@api.put("/policies/{action_class}")
async def update_action_policy(
    action_class: str, req: PolicyUpdateRequest, request: Request
) -> dict[str, Any]:
    """Apply one operator policy row (audited) -- the only write path.

    A model proposal is never applied on its own: this route is the operator
    authority, and it optionally verifies and resolves the approval that was
    created for the proposal.
    """
    from ..security import policy as action_policy

    _require_decision_origin(request)
    principal = str(getattr(request.state, "principal", "") or "")
    if principal not in ("local", "api-token"):
        raise HTTPException(403, "action policies require an operator surface")
    try:
        cls = action_policy.validate_action_class(action_class)
        dec = action_policy.validate_decision(req.decision)
        metadata = action_policy.validate_metadata(req.metadata)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None

    if req.approval_id:
        row = await db.fetchone(
            "SELECT * FROM approvals WHERE id=?", (req.approval_id,)
        )
        if row is None:
            raise HTTPException(404, "approval not found")
        if str(row["action"]) != "policy.set" or str(row["resource"]) != cls:
            raise HTTPException(409, "approval does not authorize this policy change")
        try:
            proposal = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            proposal = {}
        if not isinstance(proposal, dict) or str(
            proposal.get("policy_decision") or ""
        ) != dec:
            raise HTTPException(
                409, "approval proposal does not match the requested decision"
            )
        status = str(row["status"])
        if status == "pending":
            try:
                await get_app().permissions.resolve_approval(
                    req.approval_id, True, f"operator:{principal}"
                )
            except (KeyError, ValueError, PermissionError) as exc:
                raise HTTPException(409, str(exc)) from None
        elif status != "approved":
            raise HTTPException(
                409, f"approval is {status}, not pending or approved"
            )

    return await action_policy.set_policy(
        cls, dec, actor=f"api:{principal}", metadata=metadata,
        reason=str(req.reason or ""),
    )


@api.post("/operator/tools/{name}/execute")
async def execute_operator_tool(
    name: str, req: OperatorToolRequest, request: Request
) -> dict[str, Any]:
    """Trusted human/operator surface (never reachable by chat or agents)."""
    from ..contracts import ToolCall
    from ..security import ApprovalRequired

    principal = str(getattr(request.state, "principal", "") or "")
    if principal not in ("local", "api-token"):
        raise HTTPException(403, "operator tools are not available to this principal")
    if name != "approval_resolve":
        raise HTTPException(404, "unknown operator tool")
    app = get_app()
    # The executor's authenticated actor is the API principal; callers cannot
    # choose who resolves an approval in the request body.
    call = ToolCall(
        name=name, arguments=req.arguments,
        actor=f"operator:{principal}", task_id=req.arguments.get("task_id"),
        correlation_id=req.arguments.get("correlation_id"),
        source="operator",
        origin=f"api:{principal}",
        principal=principal,
        capabilities=SurfaceCapabilities().model_dump(mode="json"),
    )
    try:
        result = await app.operator_executor.execute(call)
    except ApprovalRequired as exc:
        raise HTTPException(409, f"approval required: {exc.approval_id}")
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc))
    return result.model_dump(mode="json")


@api.post("/agents/delegate")
async def delegate_agent(req: DelegateRequest, request: Request) -> dict[str, Any]:
    """Delegate one objective with the same engine used by agent tools."""
    app = get_app()
    # An API delegation is an unattended subagent turn: no card surface and the
    # authenticated route principal, never a body-supplied identity.
    turn = _request_turn(
        request,
        surface="api",
        channel=req.context.get("channel") if isinstance(req.context, dict) else None,
        conversation_id=(
            str(req.context.get("conversation_id"))
            if isinstance(req.context, dict) and req.context.get("conversation_id")
            else None
        ),
    )
    try:
        with turn_context(turn):
            result = await app.agent_engine.delegate(
                req.objective, agent_id=req.agent_id, context=dict(req.context),
                verify=req.verify,
            )
    except (KeyError, LookupError, ValueError) as exc:
        raise HTTPException(400, str(exc))
    outcome = result[0] if isinstance(result, (list, tuple)) else result
    success = bool(getattr(outcome, "success", False))
    return {
        "success": success,
        "task_id": str(getattr(outcome, "task_id", "") or ""),
        "error": getattr(outcome, "error", None) if not success else None,
    }


@api.get("/agents")
async def list_agents() -> dict[str, Any]:
    return {"agents": [s.model_dump(mode="json") for s in await get_app().agent_registry.list()]}


@api.get("/memory")
async def list_memories(limit: int = 20) -> dict[str, Any]:
    records = await get_app().memory.list(limit=_positive_limit(limit, cap=100, default=20))
    return {"memories": [m.model_dump(mode="json") for m in records]}


@api.get("/tools")
async def list_tools() -> dict[str, Any]:
    return {"tools": [s.model_dump(mode="json") for s in get_app().registry.list_specs()]}


@api.post("/tools/{name}/execute")
async def execute_tool(name: str, req: ToolRunRequest, request: Request) -> dict[str, Any]:
    from ..contracts import ToolCall
    from ..security import ApprovalRequired

    def safe(value: Any) -> Any:
        """Errors and results are browser-readable unless the caller has the token."""
        return sanitize_message_payload(value, request)

    app = get_app()
    if req.name is not None and req.name != name:
        raise HTTPException(
            400, safe(f"body tool name {req.name!r} does not match path {name!r}")
        )
    # The HTTP export route is not the only way to write an export: the tool
    # executor is reachable directly through this endpoint. Charge the same
    # durable, per-principal quota here so the two paths share one budget.
    if name == "conversation_export":
        principal = str(getattr(request.state, "principal", "local") or "local")
        await _check_export_rate(principal)
    principal = str(getattr(request.state, "principal", "local") or "local")
    call = ToolCall(
        name=name,  # path is the only identity used for risk, permissions and audit
        arguments=req.arguments, actor="api", dry_run=req.dry_run,
        task_id=req.task_id, correlation_id=req.correlation_id,
        max_tool_calls=req.max_tool_calls,
        # Route identity, never a body field: an HTTP caller cannot choose the
        # principal recorded for the call or the surface's capabilities.
        source="api",
        origin=f"api:{principal}",
        principal=principal,
        conversation_id=req.correlation_id or req.task_id,
        capabilities=surface_capabilities("api").model_dump(mode="json"),
    )
    try:
        result = await app.executor.execute(call, approval_id=req.approval_id)
    except ApprovalRequired as exc:
        raise HTTPException(409, safe(f"approval required: {exc.approval_id}"))
    except KeyError:
        raise HTTPException(404, "unknown tool")
    except ValueError as exc:
        raise HTTPException(400, safe(str(exc)))
    # The executor records and returns an unknown-tool result rather than
    # raising; mirror that audited outcome as a proper HTTP 404.
    if result.decision == "unknown_tool":
        raise HTTPException(404, "unknown tool")
    payload = safe(result.model_dump(mode="json"))
    if result.decision == "rate_limited":
        quota = result.metadata.get("quota") or {}
        retry_after = max(1, int(float(quota.get("reset_at", time.time())) - time.time()))
        return JSONResponse(
            payload, status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    return payload

class UpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    approval_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")


def _update_operator(request: Request) -> str:
    _require_decision_origin(request)
    principal = request.state.principal
    if request.headers.get("x-leo-update") != "1":
        raise HTTPException(403, "Missing update request header")
    if principal != "api-token" and (
        principal != "local" or request.url.hostname not in _LOCAL_HOSTS
        or not request.client or request.client.host not in _LOCAL_HOSTS
    ):
        raise HTTPException(403, "Updates require a local operator or API token")
    return principal


@api.post("/updates/check")
async def check_updates(request: Request, manual: bool = False) -> dict[str, Any]:
    from ..commands import builtins

    _update_operator(request)
    app = get_app()
    settings = app.settings.updates
    root = builtins._install_root()
    if not (root / ".git").exists():
        source = builtins.detect_install_source(install_root=root)
        return {
            "available": False, "state": "manual_install",
            "message": source.update_hint, "install_kind": source.kind,
        }

    # Coalesce checks across tabs and the Electron shell for this server.
    if not hasattr(app, "_update_check_lock"):
        app._update_check_lock = asyncio.Lock()
    async with app._update_check_lock:
        cached = getattr(app, "_update_check_cache", None)
        if not manual:
            if cached and cached[0] == settings.channel and time.monotonic() < cached[1]:
                return cached[2]
            if not settings.auto_check:
                return {"available": False, "state": "automatic_check_off", "message": "Automatic checks are off.", "install_kind": "git"}
        result = await asyncio.to_thread(
            builtins.check_for_update, settings=app.settings, git=builtins._update_git(root),
        )
        message, _ = builtins._update_check_report(settings.channel, result)
        if result.error:
            state = "check_failed"
        elif result.ahead:
            state = "local_changes"
        elif result.behind:
            state = "available"
        else:
            state = "up_to_date"
        response = {
            "available": state == "available",
            "state": state,
            "target": result.target,
            "install_kind": "git",
            "changes": [app._redact(commit) for commit in result.commits] if not result.error else [],
            "message": "Could not check for updates. Check the configured channel and connection."
            if result.error else app._redact(message),
        }
        ttl = 300 if result.error else settings.check_interval_hours * 3600
        app._update_check_cache = (settings.channel, time.monotonic() + ttl, response)
        return response


@api.post("/updates/apply")
async def apply_update(req: UpdateRequest, request: Request) -> dict[str, Any]:
    principal = _update_operator(request)
    app = get_app()
    command = "/update apply"
    if req.approval_id:
        command += f" --approval {req.approval_id}"
    result = await app.commands.dispatch(
        command, app=app, principal=principal, surface="api", channel="dashboard",
        metadata={"update_target": req.target},
    )
    app._update_check_cache = None
    return {
        "message": result.message, "approval_id": result.approval_id if result.code == "approval_required" else None,
        "updated": bool(result.data.get("updated")), "restarted": bool(result.data.get("restarted")),
        "deps_ok": result.data.get("deps_ok"), "receipt_id": result.data.get("receipt_id"),
    }


@api.post("/updates/status")
async def update_status(request: Request) -> dict[str, Any]:
    from ..commands import builtins

    _update_operator(request)
    report = builtins._update_manager().status()
    receipt = report.data.get("receipt") or {}
    return {
        "id": receipt.get("id"), "outcome": receipt.get("outcome"),
        "verified": receipt.get("verified"), "rolled_back": receipt.get("rolled_back"),
        "message": get_app()._redact(report.message),
    }


@api.get("/commands")
async def list_commands() -> dict[str, Any]:
    """Slash-command catalog for the chat composer palette.

    The dashboard speaks as the untrusted ``chat`` principal on the ``chat``
    surface — the same pair ``/chat`` uses to dispatch — so a command the
    palette offers is one the conversation can actually run. Operator-only and
    admin-only entries keep ``allowed_for_caller`` false instead of disappearing,
    which lets a client explain why they are not offered.
    """
    app = get_app()
    await app.initialize()
    return {"commands": app.commands.catalog(principal="chat", surface="chat")}


@api.get("/skills")
async def list_skills() -> dict[str, Any]:
    return {"skills": [s.model_dump(mode="json") for s in await get_app().skills.list()]}


@api.post("/skills/{name}/run")
async def run_skill(name: str, req: SkillRunRequest) -> dict[str, Any]:
    try:
        result = await get_app().skills.run(name, req.arguments)
    except KeyError:
        raise HTTPException(404, "skill not found")
    except Exception as exc:
        raise HTTPException(400, str(exc))
    if getattr(result, "error", None) == "unknown skill" or (
        isinstance(result, dict) and result.get("error") == "unknown skill"
    ):
        raise HTTPException(404, "skill not found")
    return {"result": result}


@api.post("/memory")
async def add_memory(req: MemoryRequest) -> dict[str, Any]:
    from ..contracts import MemoryCategory, MemoryKind

    if not req.content.strip():
        raise HTTPException(400, "memory content must not be empty")
    try:
        category = MemoryCategory(req.category)
        kind = MemoryKind(req.kind)
    except ValueError as exc:
        # Enum conversion errors are client mistakes; without this guard
        # FastAPI turns them into an opaque HTTP 500.
        raise HTTPException(400, f"invalid memory category or kind: {exc}")
    record = await get_app().remember(
        req.content,
        category=category,
        kind=kind,
        tags=req.tags,
        confidence=req.confidence,
    )
    return record.model_dump(mode="json")


@api.get("/memory/search")
async def search_memory(q: str, limit: int = 10) -> dict[str, Any]:
    results = await get_app().search.search(q, limit=_positive_limit(limit, cap=100, default=10))
    return {"results": [m.model_dump(mode="json") for m in results]}


class RecallSettingRequest(BaseModel):
    # ``null`` clears the per-conversation override so the global default
    # applies again; true/false pins one value for this conversation.
    enabled: bool | None = None


def _recall_conversation_id(conversation_id: str) -> str:
    """Apply the same conversation-id rule as the chat request body.

    The setting is a durable ``kv`` key, so a control character or an
    unbounded string must be a 400 here rather than a stored key.
    """
    try:
        checked = ChatRequest._check_conversation_id(conversation_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not checked:
        raise HTTPException(400, "conversation_id must not be empty")
    return checked


@api.get("/memory/recall")
async def get_recall_setting(conversation_id: str) -> dict[str, Any]:
    """The per-conversation recall setting plus the effective decision.

    ``conversation`` is the stored override (null when unset); ``enabled`` and
    ``source`` are what a turn in this conversation would use right now
    (request > conversation > global).
    """
    conversation_id = _recall_conversation_id(conversation_id)
    app = get_app()
    decision = await app._recall_decision(None, conversation_id)
    return {
        "conversation_id": conversation_id,
        "conversation": decision.get("conversation"),
        "enabled": decision["enabled"],
        "source": decision.get("source"),
        "global": decision.get("global"),
    }


@api.post("/memory/recall")
async def set_recall_setting(
    conversation_id: str, req: RecallSettingRequest, request: Request
) -> dict[str, Any]:
    """Set or clear (``enabled=null``) recall for one conversation."""
    # A mutating route on the loopback bind: reject drive-by browser posts the
    # same way the approval and export routes do.
    _require_decision_origin(request)
    conversation_id = _recall_conversation_id(conversation_id)
    app = get_app()
    try:
        await app.recall_state.set(conversation_id, req.enabled)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    decision = await app._recall_decision(None, conversation_id)
    return {
        "conversation_id": conversation_id,
        "conversation": decision.get("conversation"),
        "enabled": decision["enabled"],
        "source": decision.get("source"),
    }


@api.get("/models/usage")
async def model_usage() -> dict[str, Any]:
    return {"usage": await get_app().router.usage_report()}


def _persist_default_provider(provider: str) -> tuple[bool, str | None]:
    """Rewrite only the ``models.default`` line, preserving comments/anchors.

    A full YAML round-trip would expand the catalog's anchors and drop the
    operator's comments, so this edits the single scalar in place.
    """
    cfg_path = Path(os.getenv("LEO_CONFIG", "leo.yaml"))
    try:
        original = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return False, "leo.yaml is not readable"
    lines = original.splitlines()
    in_models = False
    replaced = False
    for index, line in enumerate(lines):
        if not in_models:
            if line.rstrip() == "models:":
                in_models = True
            continue
        if line and not line[0].isspace():
            break  # next top-level section
        match = re.match(r"^(\s+)default:\s*\S.*$", line)
        if match:
            lines[index] = f"{match.group(1)}default: {provider}"
            replaced = True
            break
    if not replaced:
        return False, "no models.default entry found in leo.yaml"
    updated = "\n".join(lines) + ("\n" if original.endswith("\n") else "")
    try:
        cfg_path.with_name(cfg_path.name + ".bak").write_text(original, encoding="utf-8")
        temporary = cfg_path.with_name(cfg_path.name + ".tmp")
        temporary.write_text(updated, encoding="utf-8")
        os.replace(temporary, cfg_path)
    except OSError:
        return False, "could not write leo.yaml"
    return True, None


@api.post("/models/chatgpt/{action}")
async def connect_chatgpt(request: Request, action: str) -> dict[str, Any]:
    """Only a loopback operator can launch the host browser or revoke a grant."""
    from leo.chatgpt import PlanError, manage

    _require_decision_origin(request)
    if (not request.client or request.client.host not in _LOCAL_HOSTS
            or request.url.hostname not in _LOCAL_HOSTS
            or request.headers.get("x-leo-operator") != "chatgpt"):
        raise HTTPException(403, "Manage ChatGPT on the LEO host with leo model chatgpt.")
    if action not in {"login", "refresh", "logout"}:
        raise HTTPException(404, "Unknown ChatGPT action")
    app = get_app()
    try:
        names = await asyncio.to_thread(manage, app.settings.paths.data, action)
    except PlanError as exc:
        raise HTTPException(400, str(exc)) from None
    finally:
        await app.router.reload_chatgpt()
    return {"models": names}


@api.post("/models/default")
async def select_default_model(request: Request, req: ModelSelectRequest) -> dict[str, Any]:
    """Switch the live default model to an existing enabled provider.

    The routers read ``settings.models.default`` per turn, so the change applies
    to the next message without a restart. The choice is also written back to
    leo.yaml so it survives one.
    """
    _require_decision_origin(request)
    app = get_app()
    name = req.provider.strip()
    provider = app.settings.models.providers.get(name)
    if provider is None or not provider.enabled:
        raise HTTPException(404, f"unknown or disabled provider: {name}")
    if not provider.model:
        raise HTTPException(400, f"provider {name} has no model")
    app.settings.models.default = name
    persisted, warning = _persist_default_provider(name)
    return {
        "default_provider": name,
        "model": provider.model,
        "persisted": persisted,
        "warning": warning,
    }


@api.get("/events/durability")
async def event_durability() -> dict[str, Any]:
    """Durable event outbox/delivery statistics."""
    return await get_app().events.stats()


@api.get("/events/subscriptions")
async def event_subscriptions() -> dict[str, Any]:
    """Named, restart-safe event subscriptions and their cursors."""
    return {"subscriptions": await get_app().events.durable_subscriptions()}


@api.post("/events/durability/drain")
async def drain_event_durability() -> dict[str, Any]:
    """Flush the outbox, replay missed events and retry failed deliveries."""
    return await get_app().events.drain()


@api.post("/events/stream-token")
async def event_stream_token(request: Request) -> dict[str, Any]:
    """Issue a 60s single-use token for browser EventSource connections."""
    principal = str(getattr(request.state, "principal", "local") or "local")
    if principal not in ("local", "api-token"):
        raise HTTPException(403, "stream tokens require an authenticated API principal")
    return issue_stream_token(principal)


@api.get("/events")
async def events(
    request: Request,
    topic: str | None = None,
    topic_prefix: str | None = None,
    source: str | None = None,
    correlation_id: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    direction: str = "before",
) -> dict[str, Any]:
    """Keyset-paginated durable events with a real, filter-independent total."""
    if direction not in ("before", "after"):
        raise HTTPException(400, "direction must be 'before' or 'after'")
    try:
        page = await get_app().events.page(
            topic=topic, topic_prefix=topic_prefix, source=source,
            correlation_id=correlation_id,
            limit=_positive_limit(limit, cap=1000, default=50),
            cursor=cursor, direction=direction,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    authenticated = getattr(request.state, "principal", "") in ("api-token", "event-stream")
    return {
        "events": [
            event.model_dump(mode="json")
            for event in visible_events(page.events, authenticated=authenticated)
        ],
        "total": page.total,
        "next_cursor": page.next_cursor,
        "prev_cursor": page.prev_cursor,
        "has_more": page.has_more,
    }


@api.get("/events/stream")
async def events_stream(
    request: Request, max_events: int = 0, max_seconds: float = 3600.0
) -> StreamingResponse:
    """Live SSE feed of durable events, gated by a single-use stream token.

    Frames are ``data: <Event JSON>``; an empty comment every ~15s keeps proxy
    connections alive. Tool-output and gateway-payload topics are never sent
    on this feed, and every visible event has preview credentials redacted in
    all serialized fields (payload, correlation_id, ids and nested values),
    regardless of the principal that minted the query token. The bus keeps the
    unredacted event for in-process tool calls.
    ``max_events``/``max_seconds`` are bounded client limits.
    """
    if getattr(request.state, "principal", "") not in ("local", "api-token", "event-stream"):
        raise HTTPException(401, "stream token required")
    bus = get_app().events
    # A stream token travels in a URL query string: browsers, proxies and
    # history can all read it, and it is not a Bearer header. Redact preview
    # credentials even when the token was minted by an api-token principal;
    # that principal's private view remains available on /status and /events.
    event_budget = max(0, min(int(max_events), 10000))
    deadline = time.monotonic() + max(1.0, min(float(max_seconds), 86400.0))

    async def generate():
        # Start at the current tail: a fresh dashboard is not flooded by the
        # entire historical table, but nothing emitted after connect is lost.
        latest = await bus.page(limit=1, direction="before")
        cursor = latest.prev_cursor
        seen: set[str] = set()
        emitted = 0
        keepalive_at = time.monotonic() + 15.0
        while True:
            if await request.is_disconnected() or time.monotonic() >= deadline:
                return
            page = await bus.page(limit=100, cursor=cursor, direction="after")
            for event in visible_events(page.events, authenticated=False, redact=True):
                if event.id in seen:
                    continue
                seen.add(event.id)
                if len(seen) > 10000:
                    seen.clear()
                yield "data: " + event.model_dump_json() + "\n\n"
                emitted += 1
                keepalive_at = time.monotonic() + 15.0
                if event_budget and emitted >= event_budget:
                    return
            if page.events:
                cursor = page.prev_cursor
            now = time.monotonic()
            if now >= keepalive_at:
                yield ": keep-alive\n\n"
                keepalive_at = now + 15.0
            await asyncio.sleep(0.5)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@api.get("/metrics")
async def metrics(
    after: str | None = None,
    before: str | None = None,
    limit: int = 500,
    cursor: str | None = None,
    cursor_metrics: str | None = None,
    cursor_model_usage: str | None = None,
    cursor_tool_calls: str | None = None,
) -> dict[str, Any]:
    """Durable metrics with optional keyset windowing and pagination cursors.

    ``after``/``before`` are exclusive ISO-8601 bounds. ``cursor`` applies to
    every section; ``cursor_<section>`` overrides it for one section. Each
    section's ``next_cursors`` entry in the response is an opaque token for
    the following page, or null once that section is exhausted. A bad bound or
    cursor is a 400, never a silently ignored filter or a full scan.

    A cursor encodes only the keyset position ``(timestamp, id)`` of one
    section, not the window: re-send the same ``after``/``before`` bounds with
    the cursor on every later page, or the pages will silently disagree about
    which rows they cover. Cursors are positional hints, not tamper-proof or
    auth-bearing tokens: they are validated for shape and section, but a
    caller must still be authorized for the endpoint, and a hand-crafted
    cursor can only reposition the scan, never widen its filters.
    """
    cursors = {
        "metrics": cursor_metrics or cursor,
        "model_usage": cursor_model_usage or cursor,
        "tool_calls": cursor_tool_calls or cursor,
    }
    try:
        return await get_app().metrics(
            after=after, before=before, limit=limit, cursors=cursors
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@api.get("/integrations")
async def integrations() -> dict[str, Any]:
    from .. import db

    rows = await db.fetchall("SELECT * FROM integrations ORDER BY name")
    return {"integrations": [dict(r) for r in rows]}


@api.get("/integrations/policies")
async def integration_policies() -> dict[str, Any]:
    """Current inbound channel policies plus their durable version."""
    app = get_app()
    return {
        "version": await app.gateway.policy_version(),
        "policies": app.gateway.admission.snapshot(),
    }


class PolicyRefreshRequest(BaseModel):
    expected_version: int | None = None


@api.post("/integrations/policies/refresh")
async def refresh_integration_policies(req: PolicyRefreshRequest | None = None) -> dict[str, Any]:
    """Reload durable policies (optimistically versioned) and audit the change."""
    from ..integrations.admission import PolicyVersionError

    expected = req.expected_version if req is not None else None
    try:
        return await get_app().gateway.refresh_policies(expected_version=expected)
    except PolicyVersionError as exc:
        raise HTTPException(409, str(exc))


def _channel_credential_fields(details: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize the credential-field shapes a channel spec may expose.

    Only metadata (names, labels, required/configured flags) is read here —
    never a credential value. Kept defensive so the offline verify endpoint
    tolerates either a list of field dicts or a name→spec mapping.
    """
    for key in ("credentials", "fields", "required_fields", "config_fields"):
        value = details.get(key)
        if isinstance(value, list):
            return [field for field in value if isinstance(field, dict)]
        if isinstance(value, dict):
            normalized: list[dict[str, Any]] = []
            for name, spec in value.items():
                if isinstance(spec, dict):
                    normalized.append({"name": name, **spec})
                else:
                    normalized.append({"name": name, "configured": bool(spec)})
            return normalized
    return []


@api.get("/integrations/catalog")
async def integration_catalog() -> dict[str, Any]:
    from ..integrations.enrollment import list_channels

    return {"channels": await list_channels(gateway=get_app().gateway)}


@api.get("/integrations/catalog/{channel}")
async def integration_catalog_channel(channel: str) -> dict[str, Any]:
    from ..integrations.enrollment import EnrollmentError, channel_details

    try:
        return await channel_details(channel, gateway=get_app().gateway)
    except EnrollmentError as exc:
        raise HTTPException(404, str(exc))


@api.post("/integrations/{channel}/enable")
async def enable_integration_channel(channel: str, req: ChannelEnableRequest) -> dict[str, Any]:
    from ..integrations.enrollment import EnrollmentError, enable_channel

    try:
        return await enable_channel(
            channel,
            values=req.values,
            allowlist=req.allowlist,
            mode=req.mode,
            gateway=get_app().gateway,
        )
    except EnrollmentError as exc:
        # Field-level guidance lets the wizard attach the problem to the input;
        # neither the message nor the errors ever contain a submitted value.
        raise HTTPException(
            400,
            {"message": exc.message, "errors": exc.field_errors} if exc.field_errors else exc.message,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@api.post("/integrations/{channel}/disable")
async def disable_integration_channel(channel: str) -> dict[str, Any]:
    from ..integrations.enrollment import EnrollmentError, disable_channel

    try:
        return await disable_channel(channel, gateway=get_app().gateway)
    except EnrollmentError as exc:
        raise HTTPException(400, str(exc))


@api.post("/integrations/{channel}/verify")
async def verify_integration_channel(channel: str) -> dict[str, Any]:
    """Offline-only configuration check. Never attempts live delivery."""
    from ..integrations.enrollment import EnrollmentError, channel_details

    try:
        details = await channel_details(channel, gateway=get_app().gateway)
    except EnrollmentError as exc:
        raise HTTPException(404, str(exc))

    from ..integrations.enrollment import ALTERNATIVE_GROUPS

    fields = _channel_credential_fields(details)
    by_name = {str(field.get("name")): field for field in fields}
    missing: list[str] = []
    for field in fields:
        if field.get("required", True) and not field.get("configured", False):
            missing.append(field.get("label") or field.get("name") or "credential")
    # Some channels (Discord) accept any one of several send credentials.
    # Requiring every field would be wrong; accepting none would report
    # ready=true for a channel with zero credentials.
    for group in ALTERNATIVE_GROUPS.get(channel, ()):
        if not any(by_name.get(name, {}).get("configured") for name in group):
            missing.append("one of: " + ", ".join(group))
    verification = _channel_verification_for(channel)
    degraded = bool(verification and verification.get("status") == "degraded")
    return {
        "channel": channel,
        "ready": not missing,
        "missing": missing,
        "webhook": bool(details.get("webhook") or details.get("supports_webhook"))
        and not degraded,
        "poll": bool(details.get("poll") or details.get("supports_polling")),
        "policy": details.get("policy"),
        "verification": verification,
        "degraded": degraded,
    }


@api.post("/integrations/{channel}/validate")
async def validate_integration_channel(channel: str, req: ChannelValidateRequest) -> dict[str, Any]:
    """Field-level, offline validation for the guided enrollment form.

    The request values are checked and discarded; only field names and safe
    remediation messages can appear in the response.
    """
    from ..integrations.channels import ALL_ADAPTERS
    from ..integrations.enrollment import EnrollmentError, channel_details
    from ..integrations.onboarding import validate_values

    if channel not in ALL_ADAPTERS:
        raise HTTPException(404, "unknown channel")
    values: dict[str, Any] = dict(req.values)
    if req.allowlist:
        values["allowlist"] = ", ".join(str(item) for item in req.allowlist)
    if req.mode is not None:
        values["mode"] = req.mode
    errors = validate_values(channel, values)
    try:
        details = await channel_details(channel, gateway=get_app().gateway)
    except EnrollmentError as exc:
        raise HTTPException(404, exc.message)
    missing = [
        field["label"] or field["name"]
        for field in details["fields"]
        if field["required"]
        and not field["configured"]
        and not str(values.get(field["name"], "") or "").strip()
    ]
    return {
        "channel": channel,
        "valid": not errors and not missing,
        "errors": errors,
        "missing": missing,
        "offline": True,
        "note": "This check validates fields only. It never links a device or sends a test message.",
    }


# --- Guided onboarding (local setup QR, never a WhatsApp device link) -------

_ONBOARDING_HEADER = "x-leo-onboarding"
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _onboarding_client(request: Request) -> str:
    """CSRF, origin and loopback guard for state-changing onboarding calls.

    A custom header cannot be sent cross-origin without a permitted CORS
    preflight, the Origin must match exactly, and (without a bearer token) the
    request must arrive on a loopback host. The returned key is a rate-limit
    identifier derived from the peer address, never from a submitted secret.
    """
    from ..integrations.onboarding import origin_allowed, safe_base_url

    principal = str(getattr(request.state, "principal", "local"))
    if principal != "api-token" and request.headers.get(_ONBOARDING_HEADER) != "1":
        raise HTTPException(403, "onboarding writes require the X-Leo-Onboarding header")
    base = safe_base_url(request_url=str(request.url))
    if not origin_allowed(request.headers.get("origin"), base_url=base):
        raise HTTPException(403, "cross-origin onboarding request rejected")
    host = (urlsplit(f"http://{request.headers.get('host', '')}").hostname or "").lower()
    if principal != "api-token" and host not in _LOCAL_HOSTS:
        raise HTTPException(403, "onboarding is available only from this computer")
    client = request.client.host if request.client else "local"
    return f"{principal}:{client[:64]}"


@api.get("/onboarding/{channel}/guide")
async def onboarding_guide(channel: str, request: Request) -> dict[str, Any]:
    """Plain-language steps, guided fields and honest transport status."""
    from ..integrations.enrollment import EnrollmentError, channel_details
    from ..integrations.onboarding import safe_base_url

    try:
        details = await channel_details(channel, gateway=get_app().gateway)
    except EnrollmentError as exc:
        raise HTTPException(404, exc.message)
    result = dict(details)
    result["qr_setup"] = {
        "available": channel == "whatsapp",
        "method": "local-setup" if channel == "whatsapp" else None,
        "start_path": f"/onboarding/{channel}/start" if channel == "whatsapp" else None,
        "device_link": details["device_link"],
        "note": (
            details["device_link"].get("reason")
            or "This channel has no local pairing flow."
        ),
    }
    if details["webhook"]:
        result["callback_url"] = (
            f"{safe_base_url(request_url=str(request.url))}/webhooks/{channel}"
        )
    return result


@api.post("/onboarding/{channel}/start")
async def start_channel_onboarding(
    channel: str, request: Request, req: OnboardingStartRequest | None = None
) -> dict[str, Any]:
    """Issue a one-time setup code and render its QR entirely on this host."""
    from ..integrations.onboarding import (
        SETUP_TOKEN_TTL_SECONDS,
        OnboardingError,
        safe_base_url,
        start_onboarding,
    )

    client = _onboarding_client(request)
    try:
        return await start_onboarding(
            channel,
            base_url=safe_base_url(request_url=str(request.url)),
            client=client,
            ttl_seconds=req.ttl_seconds if req is not None else SETUP_TOKEN_TTL_SECONDS,
        )
    except OnboardingError as exc:
        raise HTTPException(exc.status_code, exc.message)


@api.get("/onboarding/sessions/{session_id}")
async def onboarding_session_status(session_id: str) -> dict[str, Any]:
    """Read-only status: expiry, state transitions and the linked=false truth."""
    from ..integrations.onboarding import session_status

    result = await session_status(session_id)
    if result is None:
        raise HTTPException(404, "no such setup session")
    return result


@api.post("/onboarding/redeem")
async def redeem_onboarding_code(
    req: OnboardingRedeemRequest, request: Request
) -> dict[str, Any]:
    """Confirm a setup code once. This confirms local setup, not a device link."""
    from ..integrations.onboarding import OnboardingError, redeem_setup_code

    client = _onboarding_client(request)
    try:
        return await redeem_setup_code(
            req.code, client=client, origin=request.headers.get("origin")
        )
    except OnboardingError as exc:
        raise HTTPException(exc.status_code, exc.message)


# Self-contained confirmation page for the locally rendered QR. It never sees
# a credential: the QR carries only a one-time opaque code in its URL fragment,
# which the browser exchanges in a single POST back to this host.
_PAIRING_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; form-action 'none'">
<title>LEO local setup</title>
<style>
body { font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
       margin: 0; background: #f5f5f7; color: #1d1d1f; }
main { max-width: 34rem; margin: 4rem auto; padding: 2rem; background: #fff;
       border-radius: 14px; box-shadow: 0 2px 16px rgba(0,0,0,.08); }
h1 { font-size: 1.4rem; margin-top: 0; }
button { background: #0071e3; color: #fff; border: 0; border-radius: 8px;
         padding: .7rem 1.2rem; font-size: 1rem; cursor: pointer; }
button:disabled { opacity: .5; cursor: default; }
input { width: 100%; box-sizing: border-box; padding: .5rem; margin: .5rem 0 1rem; }
#status { margin-top: 1rem; white-space: pre-wrap; }
.note { color: #6e6e73; }
</style>
</head>
<body>
<main>
<h1>LEO local setup</h1>
<p class="note">This code confirms setup on this computer. It is not a WhatsApp
login, does not link a device, and expires quickly. Do not share it.</p>
<label for="token">API token (only if this LEO requires one):</label>
<input id="token" type="password" autocomplete="off" spellcheck="false">
<button id="confirm" type="button" disabled>Confirm setup code</button>
<p id="status" role="status"></p>
</main>
<script>
(function () {
  var status = document.getElementById('status');
  var button = document.getElementById('confirm');
  var token = document.getElementById('token');
  var match = /(?:^|&)code=([A-Za-z0-9_-]{20,128})(?:&|$)/.exec(location.hash.replace(/^#/, ''));
  if (!match) {
    status.textContent = 'No setup code found in this link. Start a new setup in LEO.';
    return;
  }
  button.disabled = false;
  button.addEventListener('click', function () {
    button.disabled = true;
    status.textContent = 'Confirming…';
    var headers = { 'Content-Type': 'application/json', 'X-Leo-Onboarding': '1' };
    if (token.value) { headers.Authorization = 'Bearer ' + token.value; }
    fetch('/onboarding/redeem', {
      method: 'POST', headers: headers, body: JSON.stringify({ code: match[1] })
    }).then(function (response) {
      return response.json().then(function (body) {
        if (!response.ok) { throw new Error(body.detail || 'Setup could not be confirmed.'); }
        status.textContent = 'Local setup confirmed. No WhatsApp device is linked. ' +
          'Continue with the Cloud API steps in LEO.';
      });
    }).catch(function (error) {
      status.textContent = error.message;
      button.disabled = false;
    });
  });
})();
</script>
</body>
</html>
"""


@api.get("/onboarding/pair")
async def onboarding_pair_page() -> HTMLResponse:
    return HTMLResponse(_PAIRING_PAGE)


@api.post("/integrations/{channel}/send")
async def send_integration_channel(channel: str, req: ChannelSendRequest) -> dict[str, Any]:
    """Send through the gateway, preserving its permission and audit gates."""
    from ..integrations.gateway import GatewayPermissionError

    app = get_app()
    try:
        outcome = await app.gateway.send(
            channel, req.target, req.text, subject=req.subject,
            idempotency_key=req.idempotency_key,
        )
    except GatewayPermissionError as exc:
        raise HTTPException(409, f"send requires approval: {exc.approval_id or exc}")
    except Exception as exc:  # unknown channel and adapter errors are client errors
        raise HTTPException(400, f"channel send failed: {type(exc).__name__}: {exc}")
    delivered = bool(outcome.get("success", False)) if isinstance(outcome, dict) else False
    return {
        "status": "sent" if delivered else "blocked",
        "delivered": delivered,
        "error": None if delivered else (outcome.get("error") or "delivery unconfirmed"),
        "result": outcome,
    }


@api.post("/webhooks/{channel}")
async def webhook(channel: str, request: Request) -> JSONResponse:
    from ..integrations.channels import webhook_channels
    from ..integrations.messaging import WebhookVerificationError

    if channel not in webhook_channels():
        raise HTTPException(404, "unknown channel")
    # Verify the signature over the exact bytes sent by the provider:
    # re-serializing parsed JSON breaks real HMAC/Ed25519 signatures.
    raw_body = await request.body()
    if len(raw_body) > 1_000_000:
        raise HTTPException(413, "webhook body too large")
    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "invalid webhook JSON")

    # Slack/Feishu-style subscription handshakes expect the challenge echoed in
    # the raw HTTP response. Verify the signature FIRST, then answer before the
    # gateway normalization path (a challenge is not a user message).
    if (
        isinstance(payload, dict)
        and payload.get("type") == "url_verification"
        and isinstance(payload.get("challenge"), str)
    ):
        adapter = get_app().gateway.adapters.get(channel)
        if adapter is None or not adapter.verify_webhook(
            payload, dict(request.headers), raw_body=raw_body
        ):
            raise HTTPException(401, "webhook verification failed")
        return JSONResponse({"challenge": payload["challenge"][:512]})

    try:
        result = await get_app().gateway.receive_webhook(
            channel, payload, dict(request.headers), raw_body=raw_body
        )
    except WebhookVerificationError as exc:
        raise HTTPException(401, str(exc))
    except GatewayAdmissionError as exc:
        # Signature valid, sender not admitted: do not persist or forward.
        raise HTTPException(403, "sender not admitted by channel policy")
    except Exception as exc:
        raise HTTPException(400, f"webhook rejected: {type(exc).__name__}")
    return JSONResponse({"status": "accepted", "messages": len(result)})


@api.post("/channels/{channel}/poll")
async def poll_channel(channel: str) -> dict[str, Any]:
    """Pull inbound messages from a poll-capable channel (IMAP, IRC, ...)."""
    from ..integrations.channels import polling_channels
    from ..integrations.gateway import GatewayError

    if channel not in polling_channels():
        raise HTTPException(404, "channel does not support polling")
    try:
        messages = await get_app().gateway.poll(channel)
    except GatewayError as exc:
        raise HTTPException(400, str(exc))
    return {"status": "polled", "messages": len(messages)}



class EvaluationRequest(BaseModel):
    title: str
    rationale: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class AdoptionRequest(BaseModel):
    tests_passed: bool
    approver: str


class ScheduleRequest(BaseModel):
    """Operator schedule create payload.

    The legacy dashboard sent ``name``/``seconds``/``objective``. The final-head
    field names are accepted alongside those two compatibility spellings; the
    compiler still rejects anything that is not a real schedule field.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    schedule: str | None = None
    seconds: float | None = None
    prompt: str | None = None
    objective: str | None = None
    repeat: int | str | None = None
    timezone: str | None = None
    deliver: Any = None
    failure_deliver: Any = None
    skills: list[str] | None = None
    catch_up: bool | None = None
    wrap_response: str | None = None
    script: str | None = None
    monitor: str | None = None
    no_agent: bool | None = None
    context_from: list[str] | None = None
    continuity: bool | None = None
    enabled_toolsets: list[str] | None = None
    workdir: str | None = None
    attach_to_session: bool | None = None
    pinned: bool | None = None
    paused: bool | None = None
    paused_reason: str | None = None
    request_key: str | None = None

    def arguments(self) -> dict[str, Any]:
        data = self.model_dump(exclude_none=True)
        schedule = data.get("schedule")
        if schedule is None and data.get("seconds") is not None:
            seconds = float(data["seconds"])
            # The legacy dashboard sent seconds. The final-head grammar's
            # recurring durations are minute-based, so a whole-minute legacy
            # value maps exactly; a sub-minute value is rejected honestly by
            # the compiler instead of being silently rounded.
            if seconds > 0 and seconds % 60 == 0:
                data["schedule"] = f"{int(seconds // 60)}m"
            else:
                data["schedule"] = f"{seconds}s"
        if data.get("prompt") is None and data.get("objective") is not None:
            data["prompt"] = data["objective"]
        data.pop("seconds", None)
        data.pop("objective", None)
        return data


class IntegrationEvaluateRequest(BaseModel):
    candidate: dict[str, Any]


@api.get("/evaluation")
async def evaluation() -> dict[str, Any]:
    app = get_app()
    return {
        "metrics": await app.evaluation.report(),
        "tasks": await app.evaluation.task_metrics(),
        "tools": await app.evaluation.tool_reliability(),
        "proposals": await app.evaluation.proposals(),
    }


@api.post("/evaluation/proposals")
async def propose_improvement(req: EvaluationRequest) -> dict[str, Any]:
    return await get_app().evaluation.propose(req.title, req.rationale, req.evidence)


@api.post("/evaluation/proposals/{proposal_id}/adopt")
async def adopt_improvement(proposal_id: str, req: AdoptionRequest) -> dict[str, Any]:
    try:
        return await get_app().evaluation.adopt(proposal_id, req.tests_passed, req.approver)
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc))


@api.get("/schedules")
async def schedules() -> dict[str, Any]:
    return {"schedules": await get_app().scheduler.list_schedules()}


@api.post("/schedules")
async def create_schedule(req: ScheduleRequest, request: Request) -> dict[str, Any]:
    """Operator-direct create; unasked but audited and origin-checked."""
    turn = _schedule_operator_turn(request)
    app = get_app()
    await app.initialize()
    arguments = req.arguments()
    request_key = arguments.pop("request_key", None)
    try:
        return await app.schedule_service.create(
            arguments,
            actor=turn.principal,
            turn=turn,
            request_key=request_key,
        )
    except (ScheduleServiceError, ScheduleCompileError, ValueError) as exc:
        raise _schedule_http_error(exc) from exc


@api.patch("/schedules/{schedule_id}")
async def update_schedule(
    schedule_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """Operator-direct update; the same canonical service as every surface."""
    turn = _schedule_operator_turn(request)
    app = get_app()
    await app.initialize()
    arguments = dict(body or {})
    revision = arguments.pop("config_revision", None)
    request_key = arguments.pop("request_key", None)
    try:
        return await app.schedule_service.update(
            schedule_id=schedule_id,
            name=schedule_id,
            arguments=arguments,
            actor=turn.principal,
            turn=turn,
            request_key=request_key,
            expected_config_revision=(
                int(revision) if isinstance(revision, int) else None
            ),
        )
    except (ScheduleServiceError, ScheduleCompileError, ValueError) as exc:
        raise _schedule_http_error(exc) from exc


@api.delete("/schedules/{name}")
async def delete_schedule(name: str, request: Request) -> dict[str, Any]:
    """Operator-direct removal through the one schedule authority."""
    turn = _schedule_operator_turn(request)
    app = get_app()
    await app.initialize()
    try:
        result = await app.schedule_service.remove(
            schedule_id=name,
            name=name,
            actor=turn.principal,
            turn=turn,
        )
    except (ScheduleServiceError, ValueError) as exc:
        raise _schedule_http_error(exc) from exc
    # Preserve the legacy route projection used by the dashboard.
    return {**result, "deleted": result.get("name") or name}


@api.get("/gateway/sessions")
async def gateway_sessions() -> dict[str, Any]:
    return {"sessions": await get_app().gateway.sessions()}


@api.get("/audit")
async def audit(request: Request, limit: int = 100) -> dict[str, Any]:
    from .. import db

    rows = await db.fetchall(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
        (_positive_limit(limit, cap=1000, default=100),),
    )
    authenticated = getattr(request.state, "principal", "") in ("api-token", "event-stream")
    return {
        "audit": [
            row if authenticated else _redact_audit_row(row)
            for row in (dict(item) for item in rows)
        ]
    }


@api.post("/integrations/evaluate")
async def evaluate_integration(req: IntegrationEvaluateRequest) -> dict[str, Any]:
    try:
        review = await get_app().factory.evaluate(req.candidate)
    except (ValueError, KeyError) as exc:
        raise HTTPException(400, f"invalid integration candidate: {exc}")
    return review.model_dump(mode="json")


# --- Live orchestration-agent activity (read-only projection of local transcripts) ---


def _allow_activity_refresh(request: Request) -> bool:
    """Decide whether this GET may trigger the durable transcript sync.

    ``list_activity``/``activity_summary`` only read the projection table.
    Refreshing that table parses local transcripts and writes SQLite, so a
    plain cross-site browser GET must not trigger it. We keep unauthenticated
    non-browser reads usable (the local CLI/dashboard fixtures use them), and
    require one explicit signal for a sync: the API token, an ``X-Leo-Refresh:
    1`` header, or a browser request whose ``Sec-Fetch-Site`` is same-origin
    (or absent) and whose Origin is on the dashboard allowlist. Without that
    signal the route still answers from the last durable projection, with no
    write. This is the documented CSRF guard for sync-triggering reads.
    """
    principal = str(getattr(request.state, "principal", "") or "")
    if principal == "api-token":
        return True
    if request.headers.get("x-leo-refresh") == "1":
        return True
    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site and fetch_site not in ("none", "same-origin"):
        return False
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        allowed = {
            item.rstrip("/").lower()
            for item in cors_origins(_Settings.load().server.cors_origins)
        }
        if origin.rstrip("/").lower() not in allowed:
            return False
    return True


@api.get("/agent-activity")
async def agent_activity(
    request: Request,
    status: str | None = None,
    role_contains: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    from ..agents import activity

    # The dashboard's default "All statuses" choice is sent as `status=all`;
    # treat it as the absence of a filter instead of rejecting the initial load.
    if status is not None and status.lower() == "all":
        status = None
    if status == "all":
        status = None  # the dashboard's default "no filter" selection
    elif status is not None and status not in activity.STATUSES:
        raise HTTPException(400, f"status must be one of: all, {', '.join(activity.STATUSES)}")
    if limit < 1:
        raise HTTPException(400, "limit must be >= 1")
    if offset < 0 or offset > 100_000:
        raise HTTPException(400, "offset must be between 0 and 100000")
    for name, value in (("role_contains", role_contains), ("q", q)):
        if value is not None and len(value) > 200:
            raise HTTPException(400, f"{name} must be at most 200 characters")
    if _allow_activity_refresh(request):
        await activity.sync_agent_activity()
    return await activity.list_activity(
        status=status,
        role_contains=role_contains,
        q=q,
        limit=min(limit, 200),
        offset=offset,
    )


@api.get("/agent-activity/summary")
async def agent_activity_summary(request: Request) -> dict[str, Any]:
    from ..agents import activity

    if _allow_activity_refresh(request):
        await activity.sync_agent_activity()
    return await activity.activity_summary()


# --- Operator agent profile, pause lifecycle and unified activity (wave 1) ---
# Appended block: one durable profile row, an enforced pause and a read-only
# timeline over existing tables. No earlier route is modified.


class AgentProfileUpdateRequest(BaseModel):
    """Editable display fields only; the pause flag has its own endpoints."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=80)
    avatar: str | None = Field(default=None, max_length=512)


def _agent_actor(request: Request) -> str:
    return str(getattr(request.state, "principal", "local") or "local")


@api.get("/agent/profile")
async def agent_profile() -> dict[str, Any]:
    from ..agents import profile

    return await profile.get_profile()


@api.patch("/agent/profile")
async def update_agent_profile(
    req: AgentProfileUpdateRequest, request: Request
) -> dict[str, Any]:
    from ..agents import profile

    try:
        return await profile.update_profile(
            req.model_dump(exclude_unset=True), actor=_agent_actor(request)
        )
    except profile.AgentProfileError as exc:
        raise HTTPException(400, str(exc)) from exc


@api.post("/agent/profile/pause")
async def pause_agent(request: Request) -> dict[str, Any]:
    from ..agents import profile

    return await profile.set_paused(True, actor=_agent_actor(request))


@api.post("/agent/profile/resume")
async def resume_agent(request: Request) -> dict[str, Any]:
    from ..agents import profile

    return await profile.set_paused(False, actor=_agent_actor(request))


@api.get("/agent/activity")
async def agent_activity_timeline(
    limit: int = 20, before: str | None = None
) -> dict[str, Any]:
    from ..agents import timeline

    if limit < 1:
        raise HTTPException(400, "limit must be >= 1")
    try:
        return await timeline.unified_activity(limit=limit, before=before)
    except timeline.ActivityCursorError as exc:
        raise HTTPException(400, str(exc)) from exc
# --- Ideas inbox (leo/ideas) -------------------------------------------------
# Generation is a bounded read-only pass that can only insert ideas. Accept is
# the one action that reaches the chat machinery: it calls the same
# LeoApp.ask() path as POST /chat and records the conversation it started.
# Dismiss/snooze are operator decisions, exposed here and never as model tools.

from ..ideas import IdeaGenerator, IdeaService  # noqa: E402


class IdeaDismissRequest(BaseModel):
    reason: str = Field(default="", max_length=500)


class IdeaSnoozeRequest(BaseModel):
    minutes: int = Field(default=60, ge=1, le=60 * 24 * 30)


def _ideas_service() -> IdeaService:
    app = get_app()
    return IdeaService(app.settings, app.events)


def _ideas_generator() -> IdeaGenerator:
    app = get_app()
    return IdeaGenerator(
        app.settings,
        getattr(app, "router", None),
        memory=getattr(app, "search", None),
        goals=getattr(app, "goals", None),
        events=getattr(app, "events", None),
    )


@api.get("/ideas")
async def list_ideas(status: str | None = None, limit: int = 100) -> dict[str, Any]:
    if status is not None and status.lower() == "all":
        status = None
    try:
        ideas = await _ideas_service().list(
            status=status, limit=_positive_limit(limit, cap=500, default=100)
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ideas": [idea.model_dump(mode="json") for idea in ideas]}


@api.post("/ideas/{idea_id}/accept")
async def accept_idea(idea_id: str, request: Request) -> dict[str, Any]:
    app = get_app()
    # Same trusted turn facts as POST /chat: the route decides the surface, the
    # middleware-authenticated principal decides who is asking.
    turn = _request_turn(request, surface="api", channel="api")

    async def start(idea: Any) -> str:
        result = await app.ask(idea.prompt, channel="api", turn=turn)
        if str(result.get("status") or "") == "error":
            error = result.get("error") if isinstance(result.get("error"), dict) else {}
            code = str(error.get("code") or "model_error")[:80]
            raise HTTPException(502, f"could not start the idea's turn ({code})")
        return str(result.get("conversation_id") or "")

    try:
        idea, conversation_id = await _ideas_service().accept(idea_id, start)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"idea": idea.model_dump(mode="json"), "conversation_id": conversation_id}


@api.post("/ideas/{idea_id}/dismiss")
async def dismiss_idea(
    idea_id: str, req: IdeaDismissRequest | None = None
) -> dict[str, Any]:
    try:
        idea = await _ideas_service().dismiss(
            idea_id, reason=(req.reason if req is not None else "")
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"idea": idea.model_dump(mode="json")}


@api.post("/ideas/{idea_id}/snooze")
async def snooze_idea(
    idea_id: str, req: IdeaSnoozeRequest | None = None
) -> dict[str, Any]:
    try:
        idea = await _ideas_service().snooze(
            idea_id, minutes=(req.minutes if req is not None else 60)
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"idea": idea.model_dump(mode="json")}


@api.post("/ideas/generate")
async def generate_ideas() -> dict[str, Any]:
    return await _ideas_generator().generate()
# --- Artifact Library (first-class generated outputs, approval-bound sharing) ---
# Same middleware auth as every neighboring route. Records never carry the host
# path to a client; content is served only after the stored path is re-confined.


def _artifact_service() -> Any:
    from ..artifacts import ArtifactService

    app = get_app()
    return ArtifactService(app.settings, permissions=app.permissions)


@api.get("/artifacts")
async def list_artifacts(
    conversation_id: str | None = None,
    task_id: str | None = None,
    retention: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    if offset < 0 or offset > 100_000:
        raise HTTPException(400, "offset must be between 0 and 100000")
    bounded = _positive_limit(limit, cap=200, default=50)
    artifacts = await _artifact_service().list(
        conversation_id=conversation_id,
        task_id=task_id,
        retention=retention,
        limit=bounded,
        offset=offset,
    )
    return {
        "artifacts": artifacts,
        "count": len(artifacts),
        "limit": bounded,
        "offset": offset,
    }


@api.get("/artifacts/{artifact_id}")
async def get_artifact(artifact_id: str) -> dict[str, Any]:
    artifact = await _artifact_service().get(artifact_id)
    if artifact is None:
        raise HTTPException(404, "artifact not found")
    return {"artifact": artifact}


@api.get("/artifacts/{artifact_id}/content")
async def artifact_content(artifact_id: str) -> FileResponse:
    service = _artifact_service()
    record = await service.record(artifact_id)
    if record is None:
        raise HTTPException(404, "artifact not found")
    # Re-check confinement, regular-file status, size and symlink swaps now:
    # the row may be older or tampered with since registration.
    path = service.resolve_content(record)
    if path is None:
        raise HTTPException(404, "artifact content unavailable")
    return FileResponse(
        path,
        media_type=service.safe_mime(record),
        filename=str(record.get("filename") or "artifact"),
    )


@api.delete("/artifacts/{artifact_id}")
async def delete_artifact(artifact_id: str) -> dict[str, Any]:
    result = await _artifact_service().delete(artifact_id)
    if result is None:
        raise HTTPException(404, "artifact not found")
    return result


@api.post("/artifacts/{artifact_id}/share")
async def share_artifact(artifact_id: str, request: Request) -> dict[str, Any]:
    from ..artifacts import ArtifactNotFound, ArtifactShareError

    principal = str(getattr(request.state, "principal", "local") or "local")
    try:
        result = await _artifact_service().share(
            artifact_id, actor=f"api:{principal}"
        )
    except ArtifactNotFound:
        raise HTTPException(404, "artifact not found")
    except ArtifactShareError as exc:
        raise HTTPException(409, str(exc))
    if not result.get("shared"):
        raise HTTPException(
            409,
            detail={
                "status": result.get("status", "pending_approval"),
                "approval_id": result.get("approval_id"),
                "artifact_id": artifact_id,
                "message": "sharing requires operator approval; resolve the approval first",
            },
        )
    return result


_static = Path(__file__).parent / "static"
if _static.exists():
    api.mount("/assets", StaticFiles(directory=_static), name="assets")

    @api.get("/")
    async def dashboard() -> FileResponse:
        # Local operator surface: revalidate so a restarted UI never runs a
        # stale HTML document against newer versioned assets.
        return FileResponse(_static / "index.html", headers={"Cache-Control": "no-cache"})

    @api.get("/agent-activity/live")
    async def agent_activity_live() -> FileResponse:
        return FileResponse(_static / "agents-live.html")


# --- Browser operator take-over / release (P11) -----------------------------
# Append-only block for the browser take-over change. The in-process registry
# lives in leo.integrations.browser; these routes are a thin operator surface
# over it. The dashboard contract (endpoints and every field) is documented in
# that module's docstring.

from fastapi.responses import Response as _BrowserPNGResponse  # noqa: E402

from ..integrations import browser as _browser_integration  # noqa: E402


def _active_browser_operator() -> Any:
    operator = _browser_integration.browser_sessions.active_operator()
    if operator is None:
        raise HTTPException(404, "no active browser session")
    return operator


@api.get("/browser/session")
async def browser_session() -> dict[str, Any]:
    """Active browser session and who controls it (agent or operator)."""
    return _browser_integration.browser_sessions.snapshot()


@api.post("/browser/session/takeover")
async def browser_session_takeover(request: Request) -> dict[str, Any]:
    """Pause agent browser actions and hand the page to the operator."""
    _require_decision_origin(request)
    operator = _active_browser_operator()
    try:
        return await operator.takeover()
    except _browser_integration.BrowserError as exc:
        raise HTTPException(409, str(exc)) from exc


@api.post("/browser/session/release")
async def browser_session_release(request: Request) -> dict[str, Any]:
    """Return browser control to the agent."""
    _require_decision_origin(request)
    operator = _active_browser_operator()
    try:
        return await operator.release()
    except _browser_integration.BrowserError as exc:
        raise HTTPException(409, str(exc)) from exc


@api.get("/browser/session/screenshot")
async def browser_session_screenshot() -> Any:
    """PNG of the current page, readable by the operator during take-over."""
    operator = _active_browser_operator()
    try:
        data = await operator.operator_screenshot()
    except _browser_integration.BrowserError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _BrowserPNGResponse(content=data, media_type="image/png")

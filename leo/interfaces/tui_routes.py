"""HTTP transport for the Tier-2 TUI gateway protocol.

The Ink frontend is a separate process and never imports LEO. It talks to the
local API through three endpoints mounted here:

* ``POST /tui/connect`` allocates one connection and returns the bootstrap
  snapshot (protocol, model, command catalog, sessions, pending approvals);
* ``GET  /tui/stream`` is the sequenced SSE push channel for that connection;
* ``POST /tui/rpc`` carries every client request and returns exactly one
  :class:`~leo.gateway.tui_protocol.TuiReply`.

The routes are ordinary local-API routes: the existing auth middleware decides
the principal (loopback is ``local``; ``LEO_API_TOKEN`` upgrades it to
``api-token``), and a turn built here is a trusted ``tui`` surface turn. No
authority is ever read from the request body.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse

from ..contracts import TurnContext, surface_capabilities
from .conversation_feed import load_conversation_feed, sanitize_conversation_feed
from ..gateway.tui_protocol import (
    TUI_PROTOCOL_VERSION,
    TuiError,
    TuiEvent,
    TuiEventOp,
    TuiOp,
    TuiProtocolError,
    TuiReply,
    TuiRequest,
    map_engine_event,
    parse_request,
    reply_error,
    reply_ok,
)

_LOG = logging.getLogger(__name__)

router = APIRouter(prefix="/tui", tags=["tui"])

#: One frontend normally owns one connection. The cap only stops a renderer
#: crash loop from growing an unbounded set; the oldest connection is dropped.
MAX_CONNECTIONS = 8

#: A slow consumer drops its oldest queued event instead of growing forever.
MAX_QUEUED_EVENTS = 512

#: SSE keep-alive cadence while no turn event is flowing.
KEEPALIVE_SECONDS = 15.0

#: Ops that change durable or live state and therefore share the HTTP
#: approval route's cross-origin guard. Discovery and completion stay open
#: to any same-machine reader; they are read-only.
_MUTATING_OPS = frozenset(
    {
        TuiOp.PROMPT_SUBMIT.value,
        TuiOp.PROMPT_CANCEL.value,
        TuiOp.APPROVAL_RESOLVE.value,
        TuiOp.APPROVAL_TELL.value,
        TuiOp.CLARIFY_RESPOND.value,
        TuiOp.MODELS_SELECT.value,
    }
)


class _Connection:
    """Per-frontend push queue plus the runs it started."""

    def __init__(self, connection_id: str) -> None:
        self.id = connection_id
        self.queue: asyncio.Queue[TuiEvent | None] = asyncio.Queue(
            maxsize=MAX_QUEUED_EVENTS
        )
        self.seq = 0
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.engine_runs: dict[str, str] = {}
        self.requests: dict[str, asyncio.Future[str]] = {}
        self.conversation_id: str | None = None
        self.streaming = False
        self.closed = False

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def publish(
        self,
        op: str,
        data: Mapping[str, Any] | None = None,
        *,
        run_id: str | None = None,
        conversation_id: str | None = None,
    ) -> None:
        if self.closed:
            return
        event = TuiEvent(
            seq=self.next_seq(),
            op=op,
            run_id=run_id,
            conversation_id=conversation_id,
            data=jsonable_encoder(dict(data or {})),
        )
        while True:
            try:
                self.queue.put_nowait(event)
                return
            except asyncio.QueueFull:
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:  # pragma: no cover - race-free here
                    return

    def publish_engine(self, event: Mapping[str, Any], run_id: str) -> None:
        mapped = map_engine_event(
            event,
            seq=self.next_seq(),
            run_id=run_id,
            conversation_id=self.conversation_id,
        )
        if mapped.conversation_id:
            self.conversation_id = mapped.conversation_id
        if mapped.op == TuiEventOp.RUN_STARTED.value:
            engine_run = str(mapped.data.get("run_id") or "")
            if engine_run:
                self.engine_runs[run_id] = engine_run
        # The protocol's run_id is the client-facing correlation id; the
        # engine's own id stays visible inside data for /runs cancellation.
        mapped.run_id = run_id
        if self.closed:
            return
        while True:
            try:
                self.queue.put_nowait(mapped)
                return
            except asyncio.QueueFull:
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:  # pragma: no cover
                    return

    def close(self) -> None:
        self.closed = True
        from ..tools.operator_request_tools import OperatorRequestUnavailable

        for future in list(self.requests.values()):
            if not future.done():
                future.set_exception(
                    OperatorRequestUnavailable("the tui connection closed")
                )
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass


class _Hub:
    """In-process registry of TUI connections (one LEO server owns one hub)."""

    def __init__(self) -> None:
        self._items: dict[str, _Connection] = {}

    def open(self) -> _Connection:
        while len(self._items) >= MAX_CONNECTIONS:
            oldest = next(iter(self._items))
            self._items.pop(oldest).close()
        connection = _Connection(uuid.uuid4().hex)
        self._items[connection.id] = connection
        return connection

    def get(self, connection_id: str | None) -> _Connection | None:
        if not connection_id:
            return None
        return self._items.get(str(connection_id))

    def close(self, connection_id: str) -> bool:
        connection = self._items.pop(str(connection_id), None)
        if connection is None:
            return False
        connection.close()
        return True

    def count(self) -> int:
        return len(self._items)


_HUB = _Hub()


def _get_app() -> Any:
    # Imported lazily: api.py mounts this router, so importing it back at
    # module import time would be circular.
    from .api import get_app

    return get_app()


def _connection(request: Request, params: Mapping[str, Any]) -> _Connection | None:
    return _HUB.get(
        request.headers.get("x-tui-connection") or str(params.get("connection_id") or "")
    )


async def _catalog(app: Any) -> list[dict[str, str]]:
    from .tui import slash_catalog

    try:
        entries = slash_catalog(app)
    except Exception:  # noqa: BLE001 - the prompt must open without a registry
        _LOG.debug("tui catalog unavailable", exc_info=True)
        entries = []
    return [{"name": str(name), "help": str(help_text)} for name, help_text in entries]


async def _sessions(limit: int = 10) -> list[dict[str, Any]]:
    from dataclasses import asdict

    from ..tui.sessions import recent_conversations

    try:
        rows = await recent_conversations(max(1, min(int(limit), 50)))
    except Exception:  # noqa: BLE001 - resume must never take down the prompt
        _LOG.debug("tui session listing failed", exc_info=True)
        return []
    return [asdict(row) for row in rows]


async def _approvals(app: Any) -> dict[str, Any]:
    from ..security.approval_cards import project_cards

    pending = await app.permissions.pending_approvals()
    cards = project_cards(pending)
    return {
        "approvals": pending,
        "cards": [card.view().model_dump(mode="json") for card in cards],
    }


def _model_label(app: Any) -> tuple[str, str]:
    models = getattr(getattr(app, "settings", None), "models", None)
    default = str(getattr(models, "default", "") or "")
    provider = str(getattr(models, "provider", "") or "")
    return default, provider


@router.post("/connect")
async def connect(request: Request) -> dict[str, Any]:
    """Allocate a connection and return everything the first frame needs."""
    from .api import _require_decision_origin

    # Allocating a connection is a mutation: the hub evicts the oldest one at
    # its cap, so an unguarded loopback POST could displace the operator's.
    _require_decision_origin(request)
    app = _get_app()
    await app.initialize()
    connection = _HUB.open()
    model, provider = _model_label(app)
    catalog = await _catalog(app)
    sessions = await _sessions()
    approvals = await _approvals(app)
    principal = str(getattr(request.state, "principal", "local") or "local")
    from ..tui.strings import available_languages, catalog_for
    from ..tui.theme import theme_for

    theme = theme_for(getattr(app, "settings", None))
    display = getattr(getattr(app, "settings", None), "display", None)
    language, string_catalog = catalog_for(getattr(display, "language", "en"))
    hello = {
        "protocol": TUI_PROTOCOL_VERSION,
        "connection_id": connection.id,
        "model": model,
        "provider": provider,
        "cwd": os.getcwd(),
        "principal": principal,
        "conversation_id": None,
        "commands": catalog,
        "sessions": sessions,
        "approvals": approvals,
        "theme": {
            "name": theme.name,
            "dark": theme.skin.dark,
            "styles": dict(theme.skin.styles),
        },
        "i18n": {
            "language": language,
            "fallback": "en",
            "languages": available_languages(),
            "strings": {
                key: value
                for key, value in string_catalog.items()
                if key.startswith("ink.")
            },
        },
    }
    connection.publish(TuiEventOp.HELLO.value, hello)
    return jsonable_encoder(hello)


@router.get("/stream")
async def stream(
    request: Request,
    connection_id: str,
    max_events: int = 0,
    max_seconds: float = 3600.0,
) -> StreamingResponse:
    """Sequenced SSE push channel. Reconnect with the same connection id.

    Frames are ``event: <op>`` plus ``data: <TuiEvent JSON>``; a comment every
    :data:`KEEPALIVE_SECONDS` keeps proxies from closing an idle stream.
    ``max_events``/``max_seconds`` are bounded client (and test) limits.
    """
    connection = _HUB.get(connection_id)
    if connection is None:
        raise HTTPException(404, "unknown tui connection")
    if connection.streaming:
        raise HTTPException(409, "connection already has a live stream")
    connection.streaming = True
    event_budget = max(0, min(int(max_events), 10000))
    deadline = asyncio.get_running_loop().time() + max(
        1.0, min(float(max_seconds), 86400.0)
    )

    async def generate():
        emitted = 0
        try:
            while True:
                if await request.is_disconnected():
                    return
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return
                try:
                    item = await asyncio.wait_for(
                        connection.queue.get(), timeout=min(KEEPALIVE_SECONDS, remaining)
                    )
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if item is None:
                    return
                yield (
                    f"event: {item.op}\n"
                    f"data: {item.model_dump_json()}\n\n"
                )
                emitted += 1
                if event_budget and emitted >= event_budget:
                    return
        finally:
            connection.streaming = False

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/rpc")
async def rpc(request: Request) -> JSONResponse:
    """One request in, exactly one reply out. Errors are replies, not 500s."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - malformed JSON is a client error
        raise HTTPException(400, "request body must be JSON")
    if not isinstance(payload, Mapping):
        raise HTTPException(400, "request body must be a JSON object")

    try:
        parsed = parse_request(payload)
    except TuiProtocolError as exc:
        request_id = str(payload.get("id") or "invalid")
        return JSONResponse(
            TuiReply(id=request_id, ok=False, error=exc.as_error()).model_dump(
                mode="json"
            )
        )

    app = _get_app()
    if parsed.op in _MUTATING_OPS:
        from .api import _require_decision_origin

        # Same drive-by-browser rule as the approval route: CORS hides the
        # response from another origin, not the side effect.
        _require_decision_origin(request)
    connection = _connection(request, parsed.params)
    try:
        result = await _dispatch(app, connection, parsed, request)
        reply = reply_ok(parsed, jsonable_encoder(result))
    except TuiProtocolError as exc:
        reply = reply_error(parsed, exc.as_error())
    except Exception as exc:  # noqa: BLE001 - the transport must stay truthful
        _LOG.exception("tui rpc %s failed", parsed.op)
        reply = reply_error(
            parsed,
            TuiError(
                code="internal_error",
                message=f"{type(exc).__name__}: {str(exc)[:300]}",
            ),
        )
    return JSONResponse(reply.model_dump(mode="json"))


async def _dispatch(
    app: Any,
    connection: _Connection | None,
    request: TuiRequest,
    http_request: Request,
) -> dict[str, Any]:
    op = TuiOp(request.op)
    params = request.params

    if op is TuiOp.PING:
        return {"protocol": TUI_PROTOCOL_VERSION}

    if op is TuiOp.PROMPT_SUBMIT:
        return await _submit_prompt(app, connection, params, http_request)

    if op is TuiOp.PROMPT_CANCEL:
        return await _cancel_prompt(app, connection, params)

    if op is TuiOp.APPROVAL_LIST:
        return await _approvals(app)

    if op is TuiOp.APPROVAL_RESOLVE:
        return await _resolve_approval(app, connection, params, http_request)

    if op is TuiOp.APPROVAL_TELL:
        return await _tell_approval(app, connection, params, http_request)

    if op is TuiOp.CLARIFY_RESPOND:
        return _clarify_respond(connection, params)

    if op is TuiOp.SESSION_LIST:
        limit = params.get("limit", 10)
        return {"sessions": await _sessions(int(limit) if str(limit).isdigit() else 10)}

    if op is TuiOp.SESSION_RESUME:
        conversation_id = str(params["conversation_id"])
        row = await _conversation_row(conversation_id)
        if row is None:
            raise TuiProtocolError("not_found", "conversation not found")
        if connection is not None:
            connection.conversation_id = conversation_id
        feed = await load_conversation_feed(conversation_id, limit=200, newest=True)
        return {
            "conversation": row,
            "feed": _sanitized_feed(http_request, feed),
        }

    if op is TuiOp.SESSION_FEED:
        conversation_id = str(params["conversation_id"])
        feed = await load_conversation_feed(
            conversation_id,
            after_id=_int_param(params.get("after_id")),
            limit=_int_param(params.get("limit"), 500) or 500,
        )
        if feed is None:
            raise TuiProtocolError("not_found", "conversation not found")
        return {"feed": _sanitized_feed(http_request, feed)}

    if op is TuiOp.COMMANDS_CATALOG:
        return {"commands": await _catalog(app)}

    if op is TuiOp.MODELS_CATALOG:
        from .model_actions import model_catalog

        conversation_id = str(
            params.get("conversation_id")
            or (connection.conversation_id if connection is not None else "")
            or ""
        ) or None
        return await model_catalog(app, conversation_id)

    if op is TuiOp.MODELS_SELECT:
        from .model_actions import ModelActionError, select_model

        conversation_id = str(
            params.get("conversation_id")
            or (connection.conversation_id if connection is not None else "")
            or ""
        ) or None
        try:
            if "reasoning_effort" in params:
                return await select_model(
                    app,
                    str(params["provider"]),
                    params.get("reasoning_effort"),
                    conversation_id=conversation_id,
                )
            return await select_model(
                app, str(params["provider"]), conversation_id=conversation_id
            )
        except ModelActionError as exc:
            raise TuiProtocolError(
                "model_error",
                str(exc.detail),
                status=exc.status,
                detail=exc.detail,
            )

    if op is TuiOp.SKILLS_LIST:
        skills = await app.skills.list()
        # The hub only paints these fields; keeping the protocol row curated
        # avoids shipping schemas, provenance and documentation to every client.
        return {
            "skills": [
                {
                    "name": skill.name,
                    "description": skill.description,
                    "category": skill.category,
                    "enabled": bool(getattr(skill, "enabled", True)),
                    "status": str(getattr(skill, "status", "") or ""),
                }
                for skill in skills
            ]
        }

    if op is TuiOp.PLUGINS_LIST:
        plugins = list(getattr(app, "plugins", []) or [])
        raw_problems = [str(item) for item in (getattr(app, "plugin_problems", []) or [])]
        warnings = [item for item in raw_problems if item.startswith("warning: ")]
        problems = [item for item in raw_problems if not item.startswith("warning: ")]
        settings = getattr(app, "settings", None)
        return {
            "enabled": bool(getattr(getattr(settings, "plugins", None), "enabled", False)),
            "plugins": [
                {
                    "name": plugin.name,
                    "version": plugin.version,
                    "description": plugin.description,
                    "risk": plugin.risk,
                    "tools": list(plugin.resolved_tools or plugin.tools),
                    "channels": list(plugin.channels),
                    "mcp_servers": list(plugin.mcp_servers),
                    "path": str(plugin.path),
                }
                for plugin in plugins
            ],
            "problems": problems,
            "warnings": warnings,
        }

    if op is TuiOp.AGENTS_TREE:
        return await _agents_tree(params)

    if op is TuiOp.TASKS_PLAN:
        return await _tasks_plan(connection, params)

    if op is TuiOp.CHECKPOINT_LIST:
        return await _checkpoint_list(connection, params)

    if op is TuiOp.CHECKPOINT_SAVE:
        return await _checkpoint_save(connection, params)

    if op is TuiOp.CHECKPOINT_REWIND:
        return await _checkpoint_rewind(connection, params)

    if op is TuiOp.COMPLETE_SLASH:
        return _complete_slash(app, str(params["query"]))

    if op is TuiOp.COMPLETE_PATH:
        return _complete_path(str(params["query"]))

    raise TuiProtocolError("unknown_op", f"unknown op: {request.op}")  # pragma: no cover


async def _submit_prompt(
    app: Any,
    connection: _Connection | None,
    params: Mapping[str, Any],
    http_request: Request,
) -> dict[str, Any]:
    if connection is None:
        raise TuiProtocolError(
            "connection_required", "prompt.submit needs an open tui connection"
        )
    live = [task for task in connection.tasks.values() if not task.done()]
    if live:
        raise TuiProtocolError(
            "run_active", "a turn is already running on this connection"
        )
    message = str(params["message"])
    from ..agents.profile import AgentPausedError

    try:
        await app.admit_turn(message)
    except AgentPausedError as exc:
        raise TuiProtocolError("agent_paused", str(exc))
    conversation_id = params.get("conversation_id") or connection.conversation_id
    conversation_id = str(conversation_id) if conversation_id else None
    attachments = [
        item for item in (params.get("attachments") or []) if isinstance(item, Mapping)
    ]
    principal = str(getattr(http_request.state, "principal", "local") or "local")
    turn = TurnContext(
        principal=f"operator:{principal}",
        channel="cli",
        conversation_id=conversation_id,
        surface="tui",
        capabilities=surface_capabilities("tui"),
        origin="tui",
        source="chat",
        user_request=message,
    )
    run_id = f"tui_{uuid.uuid4().hex[:16]}"
    task = asyncio.create_task(
        _run_turn(
            connection,
            app,
            run_id,
            message,
            conversation_id,
            [dict(item) for item in attachments],
            turn,
        )
    )
    connection.tasks[run_id] = task
    return {
        "run_id": run_id,
        "conversation_id": conversation_id,
        "status": "started",
    }


async def _run_turn(
    connection: _Connection,
    app: Any,
    run_id: str,
    message: str,
    conversation_id: str | None,
    attachments: list[dict[str, Any]],
    turn: TurnContext,
) -> None:
    from ..security.protected_input import (
        reset_protected_requester,
        set_protected_requester,
    )
    from ..tools.operator_request_tools import (
        reset_operator_requester,
        set_operator_requester,
    )

    requester_token = set_operator_requester(_operator_requester(connection, run_id))
    protected_token = set_protected_requester(
        _protected_requester(connection, run_id)
    )
    finished = False
    try:
        async for event in app.ask_stream(
            message,
            "cli",
            None,
            conversation_id,
            attachments,
            turn=turn,
        ):
            kind = str(event.get("type") or "")
            if kind == "run.finished":
                finished = True
            connection.publish_engine(event, run_id)
    except asyncio.CancelledError:
        finished = True
        connection.publish(
            TuiEventOp.RUN_FINISHED.value,
            {"status": "cancelled"},
            run_id=run_id,
            conversation_id=connection.conversation_id,
        )
        raise
    except Exception as exc:  # noqa: BLE001 - report, never crash the queue
        _LOG.exception("tui turn %s failed", run_id)
        connection.publish(
            TuiEventOp.ERROR.value,
            {"code": type(exc).__name__, "message": str(exc)[:500]},
            run_id=run_id,
            conversation_id=connection.conversation_id,
        )
    finally:
        reset_operator_requester(requester_token)
        reset_protected_requester(protected_token)
        if not finished and not connection.closed:
            connection.publish(
                TuiEventOp.RUN_FINISHED.value,
                {"status": "incomplete"},
                run_id=run_id,
                conversation_id=connection.conversation_id,
            )
        connection.tasks.pop(run_id, None)
        connection.engine_runs.pop(run_id, None)


async def _cancel_prompt(
    app: Any, connection: _Connection | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    if connection is None:
        raise TuiProtocolError("connection_required", "prompt.cancel needs a connection")
    run_id = str(params["run_id"])
    task = connection.tasks.get(run_id)
    engine_run_id = connection.engine_runs.get(run_id)
    if engine_run_id:
        try:
            await app.cancel_run(engine_run_id)
        except (LookupError, ValueError):
            pass
    if task is None or task.done():
        raise TuiProtocolError("unknown_run", f"no live run: {run_id}")
    task.cancel()
    return {"run_id": run_id, "status": "cancelling"}


async def _resolve_approval(
    app: Any,
    connection: _Connection | None,
    params: Mapping[str, Any],
    http_request: Request,
) -> dict[str, Any]:
    from .approval_actions import ApprovalActionError, resolve_approval_decision

    principal = str(getattr(http_request.state, "principal", "local") or "local")
    try:
        result = await resolve_approval_decision(
            app,
            str(params["approval_id"]),
            principal=principal,
            approved=params.get("approved"),
            confirm_action=params.get("confirm_action"),
            choice=params.get("choice"),
            confirm_proposal_digest=params.get("confirm_proposal_digest"),
            deny_reason=params.get("deny_reason"),
            include=params.get("include"),
        )
    except ApprovalActionError as exc:
        raise TuiProtocolError(
            "approval_error",
            str(exc.detail),
            status=exc.status,
            detail=exc.detail,
        )
    if connection is not None:
        connection.publish(
            TuiEventOp.APPROVAL_RESOLVED.value,
            {"approval_id": params["approval_id"], "result": result},
            conversation_id=connection.conversation_id,
        )
    return result


async def _tell_approval(
    app: Any,
    connection: _Connection | None,
    params: Mapping[str, Any],
    http_request: Request,
) -> dict[str, Any]:
    from .approval_actions import ApprovalActionError, deny_with_instruction

    conversation_id = str(
        params.get("conversation_id")
        or (connection.conversation_id if connection is not None else "")
        or ""
    )
    if not conversation_id:
        raise TuiProtocolError(
            "conversation_required",
            "approval.tell needs a conversation bound to the connection",
        )
    principal = str(getattr(http_request.state, "principal", "local") or "local")
    try:
        result = await deny_with_instruction(
            app,
            str(params["approval_id"]),
            principal=principal,
            conversation_id=conversation_id,
            instruction=str(params["instruction"]),
            confirm_action=params.get("confirm_action"),
            confirm_proposal_digest=params.get("confirm_proposal_digest"),
        )
    except ApprovalActionError as exc:
        raise TuiProtocolError(
            "approval_error",
            str(exc.detail),
            status=exc.status,
            detail=exc.detail,
        )
    if connection is not None:
        connection.publish(
            TuiEventOp.APPROVAL_RESOLVED.value,
            {
                "approval_id": params["approval_id"],
                "result": result.get("approval"),
            },
            conversation_id=conversation_id,
        )
    return result


def _int_param(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _sanitized_feed(
    http_request: Request, feed: dict[str, Any] | None
) -> dict[str, Any] | None:
    if feed is None:
        return None
    principal = str(getattr(http_request.state, "principal", "") or "")
    return sanitize_conversation_feed(feed, principal)


async def _conversation_row(conversation_id: str) -> dict[str, Any] | None:
    from .. import db

    row = await db.fetchone(
        "SELECT id, channel, subject, created_at, updated_at FROM conversations WHERE id=?",
        (conversation_id,),
    )
    return dict(row) if row is not None else None


def _conversation_param(
    connection: _Connection | None, params: Mapping[str, Any]
) -> str:
    value = str(
        params.get("conversation_id")
        or (connection.conversation_id if connection is not None else "")
        or ""
    )
    if not value:
        raise TuiProtocolError(
            "conversation_required", "no conversation is bound to this request"
        )
    return value


async def _checkpoint_list(
    connection: _Connection | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    from dataclasses import asdict

    from ..tui.checkpoints import list_checkpoints

    conversation_id = _conversation_param(connection, params)
    if await _conversation_row(conversation_id) is None:
        raise TuiProtocolError("not_found", "conversation not found")
    rows = await list_checkpoints(
        conversation_id, limit=_int_param(params.get("limit"), 20) or 20
    )
    return {
        "conversation_id": conversation_id,
        "checkpoints": [asdict(row) for row in rows],
    }


async def _checkpoint_save(
    connection: _Connection | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    from dataclasses import asdict

    from ..tui.checkpoints import save_checkpoint

    conversation_id = _conversation_param(connection, params)
    if await _conversation_row(conversation_id) is None:
        raise TuiProtocolError("not_found", "conversation not found")
    checkpoint = await save_checkpoint(
        conversation_id, label=str(params.get("label") or "")
    )
    if checkpoint is None:
        raise TuiProtocolError(
            "empty_conversation", "no messages to checkpoint yet"
        )
    return {"checkpoint": asdict(checkpoint)}


async def _checkpoint_rewind(
    connection: _Connection | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    from dataclasses import asdict

    from ..tui.checkpoints import (
        MAX_LIST_LIMIT,
        fork_from_checkpoint,
        list_checkpoints,
    )

    conversation_id = _conversation_param(connection, params)
    if await _conversation_row(conversation_id) is None:
        raise TuiProtocolError("not_found", "conversation not found")
    wanted = _int_param(params.get("checkpoint_id"))
    rows = await list_checkpoints(conversation_id, limit=MAX_LIST_LIMIT)
    target = next((row for row in rows if row.id == wanted), None)
    if target is None:
        raise TuiProtocolError("not_found", "checkpoint not found")
    forked = await fork_from_checkpoint(
        conversation_id, target.upto_message_id, label=target.label
    )
    if forked is None:
        raise TuiProtocolError(
            "rewind_failed", "the checkpoint boundary is no longer a message"
        )
    if connection is not None:
        connection.conversation_id = forked
    return {
        "conversation_id": forked,
        "forked_from": conversation_id,
        "checkpoint": asdict(target),
    }


def _clarify_respond(
    connection: _Connection | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    if connection is None:
        raise TuiProtocolError(
            "connection_required", "clarify.respond needs an open tui connection"
        )
    request_id = str(params["request_id"])
    future = connection.requests.get(request_id)
    if future is None or future.done():
        raise TuiProtocolError("not_found", "no pending operator request")
    answer = str(params.get("answer") or "")
    if len(answer) > 4000:
        raise TuiProtocolError(
            "answer_too_long", "answer must be at most 4000 characters"
        )
    future.set_result(answer)
    return {"request_id": request_id, "delivered": True}


async def _request_input(
    connection: _Connection,
    run_id: str,
    *,
    question: str,
    options: list[str],
    secret: bool = False,
) -> str:
    """One server -> client question over this connection, bounded and cancellable.

    A ``secret`` request is the same envelope with a masking flag: the answer is
    delivered only to the awaiting future and is never published, logged or
    stored, so the Ink overlay can collect a credential without it entering
    the transcript.
    """
    from ..tools.operator_request_tools import (
        REQUEST_TIMEOUT_SECONDS,
        OperatorRequestUnavailable,
    )

    if connection.requests:
        # One question at a time: the Ink overlay has one slot, and a
        # second request would make the first unreachable.
        raise OperatorRequestUnavailable(
            "another operator request is already pending"
        )
    request_id = f"opreq_{uuid.uuid4().hex[:16]}"
    future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    connection.requests[request_id] = future
    connection.publish(
        TuiEventOp.CLARIFY_REQUEST.value,
        {
            "request_id": request_id,
            "question": question,
            "options": list(options),
            "secret": bool(secret),
        },
        run_id=run_id,
        conversation_id=connection.conversation_id,
    )

    def cancelled(reason: str) -> None:
        connection.publish(
            TuiEventOp.CLARIFY_CANCELLED.value,
            {"request_id": request_id, "reason": reason, "secret": bool(secret)},
            run_id=run_id,
            conversation_id=connection.conversation_id,
        )

    try:
        return await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        cancelled("timeout")
        return ""
    except asyncio.CancelledError:
        cancelled("disconnected" if connection.closed else "turn_cancelled")
        raise
    except OperatorRequestUnavailable:
        cancelled("disconnected")
        return ""
    finally:
        connection.requests.pop(request_id, None)


def _operator_requester(connection: _Connection, run_id: str) -> Any:
    """The requester the ask_operator tool sees for this turn."""

    async def request(*, question: str, options: list[str]) -> str:
        return await _request_input(
            connection, run_id, question=question, options=options
        )

    return request


def _protected_requester(connection: _Connection, run_id: str) -> Any:
    """The protected prompt a tool sees for this turn (secrets only)."""
    from ..security.protected_input import (
        MAX_SECRET_CHARS,
        ProtectedInputCancelled,
        ProtectedInputUnavailable,
        SecretValue,
    )
    from ..tools.operator_request_tools import OperatorRequestUnavailable

    async def request(*, prompt: str, purpose: str = "secret") -> Any:
        try:
            answer = await _request_input(
                connection,
                run_id,
                question=prompt,
                options=[],
                secret=True,
            )
        except OperatorRequestUnavailable as exc:
            raise ProtectedInputUnavailable(str(exc)) from exc
        if not answer:
            raise ProtectedInputCancelled("the owner declined the protected prompt")
        if len(answer) > MAX_SECRET_CHARS:
            raise ProtectedInputCancelled("the protected answer is too long")
        return SecretValue(answer)

    return request


async def _agents_tree(params: Mapping[str, Any]) -> dict[str, Any]:
    """Recent agent runs with the task lineage the engine records.

    The owning task's ``metadata.parent_task_id`` is the durable parent link;
    the frontend folds runs by task and computes descendant/running counts.
    """
    import json

    from .. import db

    limit = max(1, min(_int_param(params.get("limit"), 100) or 100, 500))
    rows = await db.fetchall(
        "SELECT ar.id, ar.agent_id, ar.task_id, ar.status AS run_status, "
        "ar.started_at, ar.finished_at, t.objective, t.status AS task_status, "
        "t.metadata AS task_metadata "
        "FROM agent_runs ar LEFT JOIN tasks t ON t.id = ar.task_id "
        "ORDER BY ar.started_at DESC, ar.id DESC LIMIT ?",
        (limit,),
    )
    nodes = []
    for row in rows:
        try:
            metadata = json.loads(row["task_metadata"] or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        nodes.append(
            {
                "id": row["id"],
                "task_id": str(row["task_id"] or ""),
                "parent_task_id": str(metadata.get("parent_task_id") or ""),
                "agent_id": str(row["agent_id"] or ""),
                "label": str(row["objective"] or row["agent_id"] or "agent"),
                "status": str(row["run_status"] or ""),
                "task_status": str(row["task_status"] or ""),
                "started_at": str(row["started_at"] or ""),
                "finished_at": str(row["finished_at"] or ""),
            }
        )
    return {"nodes": nodes, "total": len(nodes)}


async def _tasks_plan(
    connection: _Connection | None, params: Mapping[str, Any]
) -> dict[str, Any]:
    """The newest task plan bound to this conversation, or null.

    The task engine records ``correlation_id`` (and some callers
    ``conversation_id``) in task metadata; both are checked. A plan is a list of
    step strings with ``current_step`` pointing at the active one.
    """
    import json

    from .. import db

    conversation_id = str(
        params.get("conversation_id")
        or (connection.conversation_id if connection is not None else "")
        or ""
    )
    if not conversation_id:
        raise TuiProtocolError(
            "conversation_required", "tasks.plan needs a conversation"
        )
    row = await db.fetchone(
        "SELECT id,objective,status,plan,current_step,updated_at FROM tasks "
        "WHERE (json_extract(metadata,'$.correlation_id')=? "
        "OR json_extract(metadata,'$.conversation_id')=? "
        "OR json_extract(metadata,'$.origin.conversation_id')=?) "
        "AND status IN ('created','planning','ready','running','waiting','blocked','verifying') "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (conversation_id, conversation_id, conversation_id),
    )
    if row is None:
        return {"task": None}
    try:
        plan = json.loads(row["plan"] or "[]")
    except (TypeError, ValueError):
        plan = []
    if not isinstance(plan, list):
        plan = []
    return {
        "task": {
            "id": row["id"],
            "objective": str(row["objective"] or ""),
            "status": str(row["status"] or ""),
            "current_step": int(row["current_step"] or 0),
            "plan": [str(step) for step in plan],
            "updated_at": str(row["updated_at"] or ""),
        }
    }


def _complete_slash(app: Any, query: str) -> dict[str, Any]:
    from ..tui.completion import command_items, filter_items, slash_items

    entries: list[Any] = []
    commands = getattr(app, "commands", None)
    if commands is not None:
        entries = command_items(
            commands.catalog(principal="chat", surface="chat")
        )
    local = slash_items(
        [
            ("help", "show every command"),
            ("new", "start a new conversation"),
            ("model", "pick a model"),
            ("approvals", "show pending approvals"),
            ("quit", "leave the TUI"),
        ]
    )
    ranked = filter_items(entries + local, query, limit=16)
    return {
        "items": [
            {
                "name": item.name,
                "description": item.description,
                "insert": item.insert_text,
                "group": item.group,
            }
            for item in ranked
        ]
    }


def _complete_path(query: str, limit: int = 50) -> dict[str, Any]:
    """Filesystem names only: never reads file content or follows a symlink."""
    raw = str(query or "")
    expanded = os.path.expanduser(raw)
    if expanded.endswith(os.sep):
        directory, prefix, display_dir = expanded, "", raw
    else:
        directory = os.path.dirname(expanded) or "."
        prefix = os.path.basename(expanded)
        display_dir = raw[: len(raw) - len(prefix)] if prefix else raw
    items: list[dict[str, Any]] = []
    try:
        with os.scandir(directory) as scan:
            entries = sorted(
                scan,
                key=lambda entry: (not entry.is_dir(follow_symlinks=False), entry.name.lower()),
            )
    except OSError:
        return {"items": []}
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        is_dir = entry.is_dir(follow_symlinks=False)
        items.append(
            {
                "name": entry.name,
                "path": display_dir + entry.name + (os.sep if is_dir else ""),
                "kind": "directory" if is_dir else "file",
            }
        )
        if len(items) >= max(1, min(int(limit), 200)):
            break
    return {"items": items}


__all__ = ["router", "MAX_CONNECTIONS"]

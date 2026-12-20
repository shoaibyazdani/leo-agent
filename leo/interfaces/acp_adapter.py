"""ACP adapter: let editors (Zed et al.) drive LEO over the Agent Client Protocol.

ACP is JSON-RPC 2.0 over stdio, newline-delimited — the same framing this
repo's other stdio services use. This adapter implements the agent side of
the core session loop:

* ``initialize`` — capabilities, honestly scoped (no session load, no audio,
  no embedded context);
* ``session/new`` — one ACP session maps to one durable LEO conversation;
* ``session/prompt`` — the prompt's text blocks go through
  :meth:`LeoApp.ask_stream`, so the editor sees the same progressive events
  the CLI sees: agent message chunks as they are generated, tool calls with
  their names and arguments, tool completion, and the final stop reason;
* ``session/cancel`` — maps to LEO's run-stop;
* ``session/load`` — refused with ``loadSession: false``; resuming old ACP
  sessions is a named follow-up, not a silent gap.

Security posture, stated once: the adapter is operator-invoked (like
``leo chat``), so it needs no separate enable flag; it runs with whatever
security the operator configured. There is no approval tap over ACP, so an
action needing operator approval fails closed with the denial in the agent
message — never silently executed. Everything an editor did lands in the
durable audit tables, which remain the incident record.

Scope, honestly: text prompts only (audio/image blocks are refused with a
clear error), one conversation per session, no resources/prompts yet.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from ..activity import tool_summary
from ..contracts import new_id, utcnow

_LOG = logging.getLogger("leo.acp")

ACP_PROTOCOL_VERSION = 1
_SUPPORTED_PROMPT_TYPES = {"text"}


class ACPError(RuntimeError):
    def __init__(self, message: str, *, code: int = -32603) -> None:
        super().__init__(message)
        self.code = code


class ACPSession:
    """One connected editor: ACP sessions mapped to LEO conversations."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.sessions: dict[str, str] = {}  # acp session id -> leo conversation id
        self.cancelled: set[str] = set()
        # Cancels that arrived before run.started bound a conversation; they
        # are issued as real stops the moment the id exists.
        self.pending_cancels: set[str] = set()

    async def handle(
        self, message: dict[str, Any], *, notify: Any
    ) -> dict[str, Any] | None:
        method = str(message.get("method") or "")
        request_id = message.get("id")
        params = message.get("params") or {}
        if request_id is None:
            await self._notification(method, params)
            return None
        try:
            result = await self._dispatch(method, params, notify)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except ACPError as exc:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": exc.code, "message": str(exc)}}
        except Exception as exc:  # noqa: BLE001 - one bad call must not kill the session
            _LOG.warning("ACP %s failed: %s", method, exc)
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32603, "message": f"internal error: {exc}"}}

    async def _notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "session/cancel":
            session_id = str(params.get("sessionId") or "")
            self.cancelled.add(session_id)
            # Recording the id alone does nothing to a running turn: the
            # stream loop only checks between events, so a blocked model or
            # tool call would run to completion. request_turn_stop is what
            # wakes the turn's stop event and marks the durable run
            # cancelled. If no conversation is bound yet (cancel raced the
            # first prompt), hold it and issue the stop as soon as one is.
            conversation_id = self.sessions.get(session_id) or ""
            if conversation_id:
                await self.app.request_turn_stop(conversation_id, requested_by="acp")
            else:
                self.pending_cancels.add(session_id)

    async def _dispatch(
        self, method: str, params: dict[str, Any], notify: Any
    ) -> Any:
        if method == "initialize":
            return {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "agentCapabilities": {
                    "loadSession": False,
                    "promptCapabilities": {"audio": False, "embeddedContext": False},
                },
                "authMethods": [],
            }
        if method == "session/new":
            return await self._new_session(params)
        if method == "session/prompt":
            return await self._prompt(params, notify)
        if method == "session/load":
            raise ACPError(
                "loadSession is not supported by this agent (declared in "
                "agentCapabilities); start a new session instead",
                code=-32601,
            )
        raise ACPError(f"unknown method: {method}", code=-32601)

    async def _new_session(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = new_id("acp-session")
        # The conversation is created lazily by the first prompt, so an empty
        # session never leaves a stub conversation behind.
        self.sessions[session_id] = ""
        return {"sessionId": session_id}

    def _extract_text(self, blocks: Any) -> str:
        if not isinstance(blocks, list):
            raise ACPError("prompt must be a list of content blocks", code=-32602)
        parts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                raise ACPError("content blocks must be objects", code=-32602)
            kind = str(block.get("type") or "")
            if kind == "text":
                text = str(block.get("text") or "")
                if text:
                    parts.append(text)
            elif kind == "resource_link" or kind == "resource":
                raise ACPError(
                    f"embedded content ({kind}) is not supported: promptCapabilities."
                    "embeddedContext is false; paste the text instead",
                    code=-32602,
                )
            elif kind == "audio":
                raise ACPError("audio prompts are not supported", code=-32602)
            elif kind == "image":
                raise ACPError("image prompts are not supported", code=-32602)
            else:
                raise ACPError(f"unknown content block type: {kind!r}", code=-32602)
        return "\n".join(parts).strip()

    async def _prompt(self, params: dict[str, Any], notify: Any) -> dict[str, Any]:
        session_id = str(params.get("sessionId") or "")
        conversation_id = self.sessions.get(session_id)
        if conversation_id is None and not session_id:
            raise ACPError("session/prompt needs a sessionId", code=-32602)
        if conversation_id is None:
            # An id we did not hand out is an error; loadSession is refused
            # above, so there is no legitimate way to prompt an unknown id.
            raise ACPError(f"unknown session: {session_id}", code=-32602)
        text = self._extract_text(params.get("prompt"))
        if not text:
            raise ACPError("prompt contains no text content", code=-32602)

        self.cancelled.discard(session_id)
        stop_reason = "end_turn"
        async for event in self.app.ask_stream(
            text, channel="acp", conversation_id=conversation_id or None
        ):
            if session_id in self.cancelled:
                stop_reason = "cancelled"
                break
            kind = event.get("type")
            if kind == "run.started":
                # The durable conversation is born here; record the mapping so
                # subsequent prompts continue the same thread.
                new_conversation = str(event.get("conversation_id") or "")
                if new_conversation:
                    self.sessions[session_id] = new_conversation
                    conversation_id = new_conversation
                    # A cancel that arrived before the binding now takes
                    # effect as a real stop.
                    if session_id in self.pending_cancels:
                        self.pending_cancels.discard(session_id)
                        await self.app.request_turn_stop(
                            new_conversation, requested_by="acp"
                        )
            elif kind == "message.delta":
                delta = str(event.get("delta") or "")
                if delta:
                    await notify(self._update(
                        session_id, "agent_message_chunk",
                        {"content": {"type": "text", "text": delta}},
                    ))
            elif kind == "tool.started":
                # The arguments are already redacted by the engine; scrub
                # preview credentials once more because an editor is an
                # external surface, and bound the title.
                summary = tool_summary(event.get("name") or "tool", event.get("arguments"))
                try:
                    from ..tools.conversation_tools import redact_preview_text

                    summary = redact_preview_text(summary)
                except Exception:  # noqa: BLE001 - the title must not fail a turn
                    pass
                await notify(self._update(
                    session_id, "tool_call",
                    {"toolCallId": str(event.get("tool_call_id") or new_id("tool")),
                     "title": str(summary)[:200],
                     "status": "pending"},
                ))
            elif kind == "tool.finished":
                await notify(self._update(
                    session_id, "tool_call_update",
                    {"toolCallId": str(event.get("tool_call_id") or ""),
                     "status": "completed" if event.get("success") else "failed"},
                ))
            elif kind == "message.finished":
                # A turn stopped through request_turn_stop ends with a
                # message.finished whose status is 'cancelled' - that, not
                # only the local flag, is the truth about what happened.
                if str(event.get("status") or "") == "cancelled":
                    stop_reason = "cancelled"
        return {"stopReason": stop_reason}

    def _update(self, session_id: str, kind: str, fields: dict[str, Any]) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": session_id,
                       "update": {"sessionUpdate": kind, **fields}},
        }


async def serve_stdio(app: Any, *, stdin: Any = None, write: Any = None) -> int:
    """Read newline-delimited ACP JSON-RPC until EOF; return requests served."""
    session = ACPSession(app)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    source = stdin if stdin is not None else sys_stdin()
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), source
    )
    emit = write if write is not None else _write_line

    async def notify(payload: dict[str, Any]) -> None:
        emit(payload)

    served = 0
    while True:
        raw = await reader.readline()
        if not raw:
            break
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        response = await session.handle(message, notify=notify)
        if response is not None:
            emit(response)
            served += 1
    return served


def sys_stdin() -> Any:
    import sys

    return sys.stdin


def _write_line(payload: dict[str, Any]) -> None:
    import sys

    sys.stdout.write(json.dumps(payload, default=str, ensure_ascii=False) + "\n")
    sys.stdout.flush()


__all__ = [
    "ACP_PROTOCOL_VERSION",
    "ACPError",
    "ACPSession",
    "serve_stdio",
]

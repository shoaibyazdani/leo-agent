"""The ACP adapter: editors driving LEO over the Agent Client Protocol.

Multi-step flows use the session object directly (a serve_stdio run owns its
session map, so session/new and session/prompt must share one connection —
exactly like a real editor); the framing test drives the real stdio loop
over an os.pipe. Security properties asserted directly: prompts run through
the real ``ask_stream`` (the same model/tool loop the CLI uses), tool calls
are surfaced as ACP updates, unknown sessions are refused, and non-text
prompt blocks are refused with the capability named.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os

import pytest

from leo.interfaces.acp_adapter import ACPSession, serve_stdio


def rpc(msg: dict) -> bytes:
    return (json.dumps(msg) + "\n").encode()


@pytest.fixture
async def app(monkeypatch, tmp_path):
    from leo.config import ModelConfig, ModelProviderConfig, Settings
    from leo.core import LeoApp
    from leo.interfaces import api as api_module

    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    instance = LeoApp(settings)
    await instance.initialize()
    monkeypatch.setattr(api_module, "_app", instance)
    yield instance
    await instance.shutdown()


@pytest.fixture
async def connected(app):
    """A live ACPSession with a notify collector, plus a started ACP session."""
    session = ACPSession(app)
    notes: list[dict] = []

    async def notify(payload: dict) -> None:
        notes.append(payload)

    reply = await session.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}},
        notify=notify,
    )
    session_id = reply["result"]["sessionId"]
    return session, notify, session_id, notes


async def _prompt(connected, prompt: dict) -> dict:
    session, notify, session_id, _notes = connected
    reply = await session.handle({
        "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
        "params": {"sessionId": session_id, "prompt": prompt},
    }, notify=notify)
    return reply


def _update_kinds(notes: list[dict]) -> list[str]:
    return [n["params"]["update"]["sessionUpdate"] for n in notes]


# -- capabilities --------------------------------------------------------------

async def test_initialize_declares_capabilities_honestly(app) -> None:
    session = ACPSession(app)
    reply = await session.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        notify=lambda p: None,
    )
    result = reply["result"]
    assert result["protocolVersion"] == 1
    assert result["agentCapabilities"]["loadSession"] is False
    assert result["agentCapabilities"]["promptCapabilities"]["audio"] is False
    assert result["authMethods"] == []


# -- the prompt loop -----------------------------------------------------------

async def test_prompt_streams_agent_chunks_and_stops_cleanly(connected) -> None:
    reply = await _prompt(connected, [{"type": "text", "text": "What is 6 times 7?"}])
    session, _notify, _sid, notes = connected
    assert reply["result"]["stopReason"] == "end_turn"
    assert "agent_message_chunk" in _update_kinds(notes)
    chunks = "".join(
        n["params"]["update"]["content"]["text"]
        for n in notes
        if n["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    )
    assert chunks, "the agent's answer must reach the editor as chunks"


async def test_prompt_binds_the_session_to_a_durable_conversation(connected) -> None:
    await _prompt(connected, [{"type": "text", "text": "What is 6 times 7?"}])
    session, _notify, session_id, _notes = connected
    conversation_id = session.sessions[session_id]
    assert conversation_id.startswith(("conv-", "conv_")), "the first prompt must create the thread"
    # A second prompt continues the SAME durable conversation.
    await _prompt(connected, [{"type": "text", "text": "and 7 times 6?"}])
    assert session.sessions[session_id] == conversation_id


async def test_tool_calls_surface_as_acp_updates(app, connected) -> None:
    # A scripted router emits a real calculator tool call, so the update
    # path is exercised end to end (same pattern the evals cases use).
    from evals.runner import ScriptedRouter

    # The compat stream path reads tool calls from DSML blocks in the
    # streamed content (router.last_stream_tool_calls / DSML markup), so the
    # script encodes the call the way a streaming model would emit it.
    router = ScriptedRouter([{"content": "The answer is 42."}])
    # The compat stream path reads these router attributes after collecting
    # the streamed pieces; a scripted router must supply them.
    router.last_stream_content = "The answer is 42."
    router.last_stream_provider = "eval"
    router.last_stream_usage = None
    router.last_stream_finish_reason = "stop"
    router.last_stream_tool_calls = [
        {"id": "c1", "name": "calculator", "arguments": {"expression": "21*2"}}
    ]
    app.router = router
    await _prompt(connected, [{"type": "text", "text": "What is 21 times 2?"}])
    _session, _notify, _sid, notes = connected
    kinds = _update_kinds(notes)
    assert "tool_call" in kinds or "tool_call_update" in kinds


# -- refusals ------------------------------------------------------------------

async def test_unknown_session_is_refused(app) -> None:
    session = ACPSession(app)
    reply = await session.handle({
        "jsonrpc": "2.0", "id": 1, "method": "session/prompt",
        "params": {"sessionId": "acp-session-not-ours",
                   "prompt": [{"type": "text", "text": "hi"}]},
    }, notify=lambda p: None)
    assert "unknown session" in reply["error"]["message"]


async def test_non_text_blocks_are_refused_with_the_capability_named(connected) -> None:
    reply = await _prompt(connected, [{"type": "audio", "data": "..."}])
    assert "audio prompts are not supported" in reply["error"]["message"]


async def test_empty_prompt_is_refused(connected) -> None:
    reply = await _prompt(connected, [{"type": "text", "text": "   "}])
    assert "no text content" in reply["error"]["message"]


async def test_session_load_is_refused_as_declared(app) -> None:
    session = ACPSession(app)
    reply = await session.handle({
        "jsonrpc": "2.0", "id": 1, "method": "session/load",
        "params": {"sessionId": "whatever", "cwd": "/tmp"},
    }, notify=lambda p: None)
    assert "loadSession is not supported" in reply["error"]["message"]


# -- framing -------------------------------------------------------------------

async def test_stdio_framing_roundtrip_over_a_real_pipe(app) -> None:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
    os.write(write_fd, rpc({"jsonrpc": "2.0", "method": "session/cancel",
                            "params": {"sessionId": "none"}}))
    os.close(write_fd)  # EOF after the written lines

    source = io.open(read_fd, "rb", buffering=0)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        served = await serve_stdio(app, stdin=source)
    lines = [json.loads(x) for x in buffer.getvalue().splitlines() if x.strip()]

    assert served == 1  # the cancel notification gets no response
    assert lines[0]["result"]["agentCapabilities"]["loadSession"] is False


# -- cancellation --------------------------------------------------------------

class _BlockedRouter:
    """A provider that never yields: the turn hangs until a stop wakes it."""

    last_stream_content = ""
    last_stream_provider = "eval"
    last_stream_usage = None
    last_stream_finish_reason = None
    providers: dict = {}

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def stream(self, request):  # pragma: no cover - exercised via task
        # An async GENERATOR (the router contract): blocks forever on the
        # first __anext__, so only a stop can end the turn.
        self.started.set()
        await asyncio.Event().wait()
        yield ""

    async def complete(self, request):  # pragma: no cover
        raise AssertionError("the streaming path must be used")


async def test_cancel_stops_a_blocked_turn_and_reports_cancelled(app, monkeypatch):
    """session/cancel must stop the REAL turn, not just note a flag.

    The reviewer's repro: a provider blocked forever never yields another
    event, so an in-loop flag check between events would never fire. The
    adapter must call request_turn_stop, which wakes the stop event and
    marks the durable run cancelled; the prompt then returns stopReason
    'cancelled' without waiting for the next provider event.
    """
    import asyncio as _asyncio

    router = _BlockedRouter()
    monkeypatch.setattr(app, "router", router)

    session = ACPSession(app)
    notes: list[dict] = []

    async def notify(payload: dict) -> None:
        notes.append(payload)

    reply = await session.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}},
        notify=notify,
    )
    session_id = reply["result"]["sessionId"]

    prompt_task = _asyncio.create_task(session.handle({
        "jsonrpc": "2.0", "id": 2, "method": "session/prompt",
        "params": {"sessionId": session_id,
                   "prompt": [{"type": "text", "text": "think forever"}]},
    }, notify=notify))
    await _asyncio.wait_for(router.started.wait(), timeout=5)

    # Cancel while the provider is blocked, then the prompt must finish.
    await session.handle({
        "jsonrpc": "2.0", "method": "session/cancel",
        "params": {"sessionId": session_id},
    }, notify=notify)
    reply = await _asyncio.wait_for(prompt_task, timeout=10)
    assert reply["result"]["stopReason"] == "cancelled"

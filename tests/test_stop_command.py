"""/stop must actually stop the turn that is running, from another process.

The command can be handled by one worker loop while a second loop is busy with a
long turn, so the request travels through SQLite and the live turn observes it
between steps. These tests pin both halves.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from leo import db
from leo.commands.builtins import stop_command
from leo.commands.registry import CommandContext, CommandRegistry
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage, utcnow
from leo.core import LeoApp
from leo.core.app import TurnStopped


def _settings(tmp_path: Path) -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    settings.max_chat_tool_rounds = 4
    settings.security.allowed_roots = [tmp_path]
    return settings


class _StoppingRouter:
    """Asks for one tool, and requests a stop while the turn is in flight."""

    def __init__(self, app: LeoApp, conversation_id: str) -> None:
        self.app = app
        self.conversation_id = conversation_id
        self.calls = 0

    async def complete(self, request) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            await self.app.request_turn_stop(self.conversation_id, requested_by="test")
            tool_call = {
                "id": "call_1", "type": "function",
                "function": {"name": "current_time", "arguments": "{}"},
            }
            return ModelResponse(
                content="working", model="fake", provider="fake",
                usage=Usage(input_tokens=1, output_tokens=1), tool_calls=[tool_call],
            )
        return ModelResponse(
            content="should never be reached", model="fake", provider="fake",
            usage=Usage(input_tokens=1, output_tokens=1),
        )


@pytest.fixture
async def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "stop.db")
    await db.initialize()
    application = LeoApp(_settings(tmp_path))
    await application.initialize()
    yield application
    await application.shutdown()


async def test_a_stop_request_is_scoped_to_the_turn_window(app) -> None:
    before = await db.fetchone("SELECT requested_at FROM turn_cancels LIMIT 1")
    assert before is None

    await app.request_turn_stop("conv-1", requested_by="test")

    # same turn (started before the request) → must stop
    assert await app._turn_stop_requested("conv-1", "2000-01-01T00:00:00+00:00") is True
    # a later turn (started after the request) → must not
    assert await app._turn_stop_requested("conv-1", "2999-01-01T00:00:00+00:00") is False
    # another conversation is untouched
    assert await app._turn_stop_requested("conv-2", "2000-01-01T00:00:00+00:00") is False

    await app._clear_turn_stop("conv-1")
    assert await app._turn_stop_requested("conv-1", "2000-01-01T00:00:00+00:00") is False


async def test_a_mid_turn_stop_ends_the_turn_as_cancelled(app) -> None:
    conversation_id = "conv-stop"
    router = _StoppingRouter(app, conversation_id)
    app.router = router

    result = await app.ask("do something long", channel="cli", conversation_id=conversation_id)

    assert result["status"] == "cancelled", result
    assert "Stopped" in result["content"]
    assert router.calls == 1, "the stop must win before the next model call"
    row = await db.fetchone(
        "SELECT content FROM messages WHERE conversation_id=? AND role='assistant' "
        "ORDER BY id DESC LIMIT 1", (conversation_id,)
    )
    assert row is not None and "Stopped" in row["content"]
    # the request is consumed, so the next turn is not cancelled by it
    assert await db.fetchone("SELECT requested_at FROM turn_cancels LIMIT 1") is None


async def test_slash_stop_without_a_running_turn_leaves_no_request(app) -> None:
    """An idle /stop must not leave a request that cancels the next turn."""
    ctx = CommandContext(
        app=app, principal="operator", surface="chat", channel="telegram",
        argv=[], raw="/stop", registry=CommandRegistry(), conversation_id="conv-slash",
    )

    result = await stop_command(ctx)

    assert result is not None
    assert "Stop" in str(getattr(result, "message", "") or getattr(result, "text", "") or result)
    assert await db.fetchone(
        "SELECT 1 FROM turn_cancels WHERE conversation_id='conv-slash'"
    ) is None


async def test_slash_stop_marks_a_live_turn(app) -> None:
    conversation_id = "conv-live"
    app._start_run("run-live", conversation_id)
    ctx = CommandContext(
        app=app, principal="operator", surface="chat", channel="telegram",
        argv=[], raw="/stop", registry=CommandRegistry(),
        conversation_id=conversation_id, run_id="run-stop",
    )

    result = await stop_command(ctx)

    assert "Stopping" in str(getattr(result, "message", "") or "")
    row = await db.fetchone(
        "SELECT requested_by FROM turn_cancels WHERE conversation_id=?",
        (conversation_id,),
    )
    assert row is not None and str(row["requested_by"]).startswith("slash:")


async def test_bare_stop_never_cancels_the_command_run_itself(app) -> None:
    """A /stop dispatched through a streaming turn carries that turn's run id.

    Treating it as the target (the old behaviour) cancelled the stop request
    itself and left the working turn running. The id may only exclude the
    carrier — never become the thing that is stopped.
    """
    conversation_id = "conv-self"
    app._start_run("run-stop-command", conversation_id)
    ctx = CommandContext(
        app=app, principal="chat", surface="chat", channel="dashboard",
        argv=[], raw="/stop", registry=CommandRegistry(),
        conversation_id=conversation_id, run_id="run-stop-command",
    )

    result = await stop_command(ctx)

    assert "Stop" in str(getattr(result, "message", "") or "")
    assert app._runs["run-stop-command"]["status"] == "running"
    assert "run-stop-command" not in app._cancelled_runs
    # No other turn was running, so nothing is left to cancel the next one.
    assert await db.fetchone(
        "SELECT 1 FROM turn_cancels WHERE conversation_id=?", (conversation_id,)
    ) is None


class _DurableStopRouter:
    """Plants a stop from 'another process' and returns an instant tool call."""

    def __init__(self, conversation_id: str) -> None:
        self.conversation_id = conversation_id
        self.calls = 0

    async def complete(self, request) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            await db.execute(
                "INSERT INTO turn_cancels(conversation_id, requested_at, requested_by) "
                "VALUES(?,?,?)",
                (self.conversation_id, utcnow(), "other-process"),
            )
            return ModelResponse(
                content="working", model="fake", provider="fake",
                usage=Usage(input_tokens=1, output_tokens=1),
                tool_calls=[{
                    "id": "call_1", "type": "function",
                    "function": {"name": "current_time", "arguments": "{}"},
                }],
            )
        return ModelResponse(
            content="FINAL REPORT", model="fake", provider="fake",
            usage=Usage(input_tokens=1, output_tokens=1),
        )


async def test_a_durable_only_stop_is_observed_before_the_next_fast_step(app) -> None:
    """A /stop from another worker is only a row; fast steps must still see it."""
    conversation_id = "conv-durable-stop"
    router = _DurableStopRouter(conversation_id)
    app.router = router

    result = await app.ask("do something", channel="cli", conversation_id=conversation_id)

    assert result["status"] == "cancelled", result
    assert router.calls == 1, "the stop must win before the next model call"
    assert "FINAL REPORT" not in result["content"]
    assert await db.fetchone("SELECT requested_at FROM turn_cancels LIMIT 1") is None


async def test_a_stop_interrupts_a_long_tool_wait_and_carries_its_requester(app) -> None:
    """A stop must wake a long tool wait, and the terminal path must know who."""
    conversation_id = "conv-slow-tool"

    async def slow() -> str:
        await asyncio.sleep(30)
        return "finished"

    async def stopper() -> None:
        await asyncio.sleep(0.1)
        await app.request_turn_stop(conversation_id, requested_by="slash:operator")

    stopping = asyncio.create_task(stopper())
    started = time.monotonic()
    try:
        with pytest.raises(TurnStopped) as caught:
            await app._await_with_stop(
                slow(), conversation_id, "2000-01-01T00:00:00+00:00"
            )
    finally:
        await stopping
    assert time.monotonic() - started < 5, "the stop must not wait out the tool"
    assert caught.value.requested_by == "slash:operator"
    assert await db.fetchone(
        "SELECT requested_at FROM turn_cancels WHERE conversation_id=?", (conversation_id,)
    ) is None


class _SlowFirstRouter:
    """A slow first model call; the channel /stop lands while it waits."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(5)
        return ModelResponse(
            content="FINAL REPORT", model="fake", provider="fake",
            usage=Usage(input_tokens=1, output_tokens=1),
        )


async def test_a_channel_stop_ends_the_turn_with_one_terminal_ack(app) -> None:
    """The channel interrupt is fully handled and the turn's ack is the one message."""
    conversation_id = "conv-channel-stop"
    router = _SlowFirstRouter()
    app.router = router
    # A real channel turn is admitted through the durable outbox: its claimed
    # row is the cross-process evidence that a turn is running.
    try:
        await app.gateway._ensure_outbox()
    except Exception:  # noqa: BLE001 - app fixture may not expose the outbox API
        pass
    await db.execute(
        "INSERT INTO gateway_outbox(id,channel,conversation_id,text,payload,status,"
        "attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        ("out-1", "telegram", conversation_id, "do something", "{}", "processing",
         1, utcnow(), utcnow()),
    )
    receipts: list[bool] = []

    async def channel_stop() -> None:
        await asyncio.sleep(0.2)
        receipts.append(
            await app._channel_interrupt(conversation_id, "/stop", {"channel": "telegram"})
        )

    stopping = asyncio.create_task(channel_stop())
    result = await app.ask("do something", channel="telegram", conversation_id=conversation_id)
    await stopping

    assert receipts == [True], "the queued /stop row must be retired"
    assert result["status"] == "cancelled"
    assert "Stopped" in result["content"], "the turn's terminal ack is the one message"
    assert "FINAL REPORT" not in result["content"]


async def test_a_streaming_turn_observes_a_stop_request(app) -> None:
    """The streaming path must end as cancelled, persist one truthful row, and
    close its run — the dashboard's /stop targets this path."""
    conversation_id = "conv-stream-stop"
    events: list[dict] = []
    requested = False

    async for event in app.ask_stream(
        "do something long", channel="dashboard", conversation_id=conversation_id
    ):
        events.append(event)
        if event["type"] == "status" and not requested:
            requested = True
            await app.request_turn_stop(conversation_id, requested_by="test")

    assert requested is True
    finished = next(event for event in events if event["type"] == "run.finished")
    assert finished["status"] == "cancelled", finished
    assert any(event["type"] == "message.finished" and event["status"] == "cancelled"
               for event in events)
    row = await db.fetchone(
        "SELECT content FROM messages WHERE conversation_id=? AND role='assistant' "
        "ORDER BY id DESC LIMIT 1", (conversation_id,)
    )
    assert row is not None and "Stopped" in row["content"]
    assert all(info["status"] != "running" for info in app._runs.values())
    assert await db.fetchone("SELECT requested_at FROM turn_cancels LIMIT 1") is None


class _LifecycleReplayRouter:
    """Contract oracle: simulate a provider latching onto an unscoped receipt.

    It deliberately needs the new replay boundary before it executes a later
    task. This tests actual model-request construction and tool execution, not
    the behavior of any particular live model.
    """

    def __init__(self) -> None:
        self.requests = []
        self.last_stream_provider = "fake"
        self.last_stream_content = ""
        self.last_stream_tool_calls = []
        self.last_stream_usage = Usage()

    async def complete(self, request) -> ModelResponse:
        if request.task_category != "conversation":
            return ModelResponse(content="", model="fake", provider="fake")
        self.requests.append([(m.role, m.content) for m in request.messages])
        messages = request.messages
        last_user = max(i for i, m in enumerate(messages) if m.role == "user")
        previous = messages[:last_user]
        had_lifecycle = any(m.role == "user" and m.content in ("/stop", "/cancel", "/restart", "/reboot")
                            for m in previous)
        boundary = any(m.role == "system" and "TURN BOUNDARY:" in m.content for m in messages)
        receipt = any(m.role == "assistant" and "[Historical lifecycle command receipt" in m.content
                      for m in previous)
        if had_lifecycle and not (boundary and receipt):
            return ModelResponse(content="Stopped; nothing ran.", model="fake", provider="fake")
        if any(m.role == "tool" and "42" in m.content for m in messages[last_user + 1:]):
            return ModelResponse(content="The answer is 42.", model="fake", provider="fake")
        return ModelResponse(
            content="", model="fake", provider="fake",
            tool_calls=[{"id": f"call_{len(self.requests)}", "name": "calculator",
                         "arguments": {"expression": "21*2"}}],
        )

    async def stream(self, request):
        response = await self.complete(request)
        self.last_stream_content = response.content
        self.last_stream_tool_calls = response.tool_calls
        self.last_stream_usage = response.usage
        if response.content:
            yield response.content


@pytest.mark.parametrize("command", ["/stop", "/cancel", "/restart", "/reboot"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_new_task_after_lifecycle_receipt_executes_fresh_tools(
    app, monkeypatch: pytest.MonkeyPatch, command: str, streaming: bool,
) -> None:
    from leo.commands import builtins

    # Run the real slash-dispatch and persistence paths, but never restart a
    # process. A synthetic boot marker substitutes for the post-restart process.
    spawned = []
    monkeypatch.setattr(builtins, "_restart_targets", lambda: (["synthetic-leo"], "test"))
    monkeypatch.setattr(builtins, "_can_restart_on", lambda: (True, "test"))
    monkeypatch.setattr(builtins, "_spawn_restart", lambda units, delay: spawned.append(units) or True)
    # Keep the short receipt in the explicit replay for this contract test;
    # the system rule also protects summarized contexts, tested separately.
    from dataclasses import replace

    app.compaction.config = replace(app.compaction.config, enabled=False)
    monkeypatch.setattr(app, "_context_budget", lambda *args, **kwargs: 100_000)
    router = _LifecycleReplayRouter()
    app.router = router
    conversation_id = "conv-lifecycle-replay"

    async def ask(text):
        if not streaming:
            return await app.ask(text, channel="cli", conversation_id=conversation_id)
        events = [event async for event in app.ask_stream(text, channel="dashboard", conversation_id=conversation_id)]
        return next(event for event in events if event["type"] == "message.finished")

    task = "What is 21 times 2?"
    first = await ask(task)
    assert first["status"] == "completed"
    assert [r["name"] for r in first["tool_results"]] == ["calculator"]
    before_calls = len(router.requests)
    slash = await ask(command)
    assert slash["provider"] == "slash"
    assert len(router.requests) == before_calls, "slash dispatch does not invoke the model"
    assert await db.fetchone("SELECT 1 FROM turn_cancels WHERE conversation_id=?", (conversation_id,)) is None
    if command in ("/restart", "/reboot"):
        assert spawned == [["synthetic-leo"]]
        app._boot_info = {"started_at": utcnow(), "pid": 1234, "default_model": "mock-1"}
    else:
        assert not spawned
    rows = await db.fetchall(
        "SELECT id, role, content, metadata FROM messages WHERE conversation_id=? ORDER BY id", (conversation_id,),
    )
    previous = [dict(r) for r in rows]
    assert any(r["role"] == "user" and r["content"] == command for r in previous)
    assert not any("[Historical lifecycle command receipt" in r["content"] for r in previous)
    second = await ask(task)
    assert second["status"] == "completed"
    assert second["content"] == "The answer is 42."
    assert [r["name"] for r in second["tool_results"]] == ["calculator"]
    request = router.requests[before_calls]
    assert [content for role, content in request if role == "user"][-1] == task
    assert any(role == "assistant" and "[Historical lifecycle command receipt" in content for role, content in request)
    assert any(role == "system" and "TURN BOUNDARY:" in content for role, content in request)
    assert [dict(r) for r in (await db.fetchall(
        "SELECT id, role, content, metadata FROM messages WHERE conversation_id=? ORDER BY id", (conversation_id,),
    ))[:len(previous)]] == previous, "replay annotation must not rewrite durable history"
    assert await db.fetchone("SELECT 1 FROM turn_cancels WHERE conversation_id=?", (conversation_id,)) is None
    assert spawned == ([["synthetic-leo"]] if command in ("/restart", "/reboot") else [])


async def test_lifecycle_replay_annotation_requires_trusted_slash_result(app) -> None:
    import json

    plain = "Stopped (ordinary assistant text)."
    rows = [
        {"id": 1, "role": "assistant", "content": plain, "metadata": "{}"},
        {"id": 2, "role": "user", "content": "/stop", "metadata": json.dumps({"slash": True, "role_kind": "command"})},
        {"id": 3, "role": "assistant", "content": "Stop requested.", "metadata": json.dumps({
            "slash": True, "role_kind": "result", "command": "stop",
        })},
        {"id": 4, "role": "assistant", "content": "Other command result", "metadata": json.dumps({
            "slash": True, "role_kind": "result", "command": "help",
        })},
    ]
    messages, ids = app._rows_to_messages_with_ids(rows)
    assert ids == [1, 2, 3, 4]
    assert messages[0].content == plain
    assert messages[1].content == "/stop"
    assert messages[2].content.startswith("Stop requested.")
    assert "[Historical lifecycle command receipt" in messages[2].content
    assert messages[3].content == "Other command result"
    assert rows[2]["content"] == "Stop requested."

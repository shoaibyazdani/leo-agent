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

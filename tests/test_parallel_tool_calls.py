"""One model round's independent tool calls execute concurrently.

The contract under test: calls in one assistant message cannot depend on each
other's results, so they run in parallel -- but results still pair back to their
own call ids, in call order, in the provider payload and in durable history.
Concurrency is proven with barriers/events, never sleeps.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from leo.agents import AgentEngine, AgentRegistry, AgentRequest
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import AgentSpec, ModelResponse, ToolResult, Usage
from leo.core import LeoApp
from leo.security import ApprovalRequired


def _settings() -> Settings:
    settings = Settings()
    settings.max_chat_tool_rounds = 8
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    return settings


class _RoundRouter:
    """One round of tool calls, then a final answer; records each request."""

    def __init__(self, calls: list[dict]) -> None:
        self.calls = calls
        self.requests: list = []
        self.rounds = 0

    async def complete(self, request) -> ModelResponse:
        self.requests.append(request)
        if self.rounds == 0:
            self.rounds += 1
            return ModelResponse(
                content="", model="fake", provider="fake",
                tool_calls=list(self.calls), usage=Usage(input_tokens=1, output_tokens=1),
            )
        return ModelResponse(
            content="done", model="fake", provider="fake",
            usage=Usage(input_tokens=2, output_tokens=1),
        )


class _RoundStreamRouter(_RoundRouter):
    providers: dict = {}

    def __init__(self, calls: list[dict]) -> None:
        super().__init__(calls)
        self.last_stream_provider = "fake"
        self.last_stream_content = ""
        self.last_stream_tool_calls: list[dict] = []
        self.last_stream_usage = Usage()

    async def stream(self, request):
        response = await self.complete(request)
        self.last_stream_provider = "fake"
        self.last_stream_content = response.content
        self.last_stream_tool_calls = response.tool_calls
        self.last_stream_usage = response.usage
        yield response.content


def _call(call_id: str, expression: str) -> dict:
    return {
        "id": call_id, "name": "calculator",
        "arguments": {"expression": expression},
    }


def _result(call, output=None, success: bool = True, error: str | None = None) -> ToolResult:
    return ToolResult(
        call_id=call.id, tool=call.name, success=success,
        output=output, error=error,
    )


async def _tool_rows(conversation_id: str) -> list[dict]:
    from leo import db

    return await db.fetchall(
        "SELECT role, content, metadata FROM messages WHERE conversation_id=? "
        "AND role='tool' ORDER BY id",
        (conversation_id,),
    )


def _tool_message_ids(request) -> list[str]:
    return [
        str(message.tool_call_id)
        for message in request.messages if message.role == "tool"
    ]


# ---------------------------------------------------------------------------
# Concurrency is real, not sequential-with-a-different-name
# ---------------------------------------------------------------------------
async def test_one_round_of_tool_calls_executes_concurrently(monkeypatch) -> None:
    app = LeoApp(_settings())
    await app.initialize()
    router = _RoundRouter([_call("c1", "1+1"), _call("c2", "2+2")])
    app.router = router
    barrier = asyncio.Barrier(2)
    started: list[str] = []

    async def execute(call):
        started.append(call.arguments["expression"])
        # Both calls must be inside the executor at the same time. Sequentially
        # the first would wait alone and time out here.
        await asyncio.wait_for(barrier.wait(), timeout=2)
        return _result(call, output=call.arguments["expression"])

    monkeypatch.setattr(app.executor, "execute", execute)
    response = await app.ask("two calls", channel="test", conversation_id="conv-concurrent")

    assert response["status"] == "completed"
    assert sorted(started) == ["1+1", "2+2"]
    rows = await _tool_rows("conv-concurrent")
    assert [json.loads(row["metadata"])["tool_call_id"] for row in rows] == ["c1", "c2"]
    assert _tool_message_ids(router.requests[1]) == ["c1", "c2"]
    await app.shutdown()


# ---------------------------------------------------------------------------
# Mixed success / failure / approval: every result is kept and paired
# ---------------------------------------------------------------------------
async def test_mixed_batch_keeps_and_pairs_every_result(monkeypatch) -> None:
    app = LeoApp(_settings())
    await app.initialize()
    router = _RoundRouter([
        _call("ok", "ok"),
        _call("raises", "raises"),
        _call("soft-fail", "soft-fail"),
        _call("approval", "approval"),
    ])
    app.router = router

    async def execute(call):
        expression = call.arguments["expression"]
        if expression == "raises":
            raise ValueError("bad arguments")
        if expression == "approval":
            raise ApprovalRequired("appr-1", "needs a human")
        if expression == "soft-fail":
            return _result(call, success=False, error="handler failed")
        return _result(call, output="fine")

    monkeypatch.setattr(app.executor, "execute", execute)
    response = await app.ask("mixed batch", channel="test", conversation_id="conv-mixed")

    assert response["status"] == "completed"
    assert [item["name"] for item in response["tool_results"]] == [
        "calculator", "calculator", "calculator", "calculator",
    ]
    rows = await _tool_rows("conv-mixed")
    assert [json.loads(row["metadata"])["tool_call_id"] for row in rows] == [
        "ok", "raises", "soft-fail", "approval",
    ]
    payloads = [json.loads(row["content"]) for row in rows]
    assert payloads[0]["output"] == "fine"
    assert "bad arguments" in payloads[1]["error"]
    assert payloads[2]["success"] is False
    assert payloads[3]["approval_required"] == "appr-1"
    # The next model round receives every answer, in the announced order.
    assert _tool_message_ids(router.requests[1]) == ["ok", "raises", "soft-fail", "approval"]
    await app.shutdown()


# ---------------------------------------------------------------------------
# Approval gating stays per call; a waiting call does not hold its siblings
# ---------------------------------------------------------------------------
async def test_approval_gated_call_does_not_block_its_siblings(monkeypatch) -> None:
    """Documented decision: calls run concurrently, the gate is per call.

    A call that ends at an approval card yields an ``approval_required`` tool
    result; independent calls in the same round still execute and keep their
    real results. The batch joins before the next model round.
    """
    app = LeoApp(_settings())
    await app.initialize()
    router = _RoundRouter([_call("gated", "gated"), _call("fast", "fast")])
    app.router = router
    gated_started = asyncio.Event()
    fast_done = asyncio.Event()

    async def execute(call):
        if call.arguments["expression"] == "gated":
            gated_started.set()
            await asyncio.wait_for(fast_done.wait(), timeout=2)
            raise ApprovalRequired("appr-9", "operator must decide")
        await asyncio.wait_for(gated_started.wait(), timeout=2)
        fast_done.set()
        return _result(call, output="fast result")

    monkeypatch.setattr(app.executor, "execute", execute)
    response = await app.ask("gated batch", channel="test", conversation_id="conv-gated")

    assert response["status"] == "completed"
    rows = await _tool_rows("conv-gated")
    assert [json.loads(row["metadata"])["tool_call_id"] for row in rows] == ["gated", "fast"]
    gated_payload, fast_payload = (json.loads(row["content"]) for row in rows)
    assert gated_payload["approval_required"] == "appr-9"
    assert fast_payload["output"] == "fast result"
    await app.shutdown()


# ---------------------------------------------------------------------------
# Cancellation mid-batch: partial results are honest, nothing keeps running
# ---------------------------------------------------------------------------
async def test_stop_mid_batch_records_partial_results(monkeypatch) -> None:
    app = LeoApp(_settings())
    await app.initialize()
    router = _RoundRouter([_call("c1", "first"), _call("c2", "second")])
    app.router = router
    first_ran = asyncio.Event()
    second_unwound = asyncio.Event()
    stop_task: asyncio.Task | None = None

    async def execute(call):
        nonlocal stop_task
        if call.arguments["expression"] == "first":
            first_ran.set()
            return _result(call, output="first result")
        await first_ran.wait()
        stop_task = asyncio.create_task(app.request_turn_stop("conv-stop-batch"))
        try:
            # Run the stop to completion, then stay in flight until cancelled.
            # Shielded so cancelling this call cannot cancel the stop request.
            await asyncio.shield(stop_task)
            await asyncio.Event().wait()
        finally:
            second_unwound.set()

    monkeypatch.setattr(app.executor, "execute", execute)
    response = await app.ask("stop me", channel="test", conversation_id="conv-stop-batch")
    if stop_task is not None:
        await stop_task

    assert response["status"] == "cancelled"
    assert second_unwound.is_set()
    # No ghost tasks: the cancelled batch fully unwound before the turn ended.
    assert not [
        task for task in asyncio.all_tasks() if task is not asyncio.current_task()
    ]
    rows = await _tool_rows("conv-stop-batch")
    by_id = {json.loads(row["metadata"])["tool_call_id"]: row for row in rows}
    assert json.loads(by_id["c1"]["content"])["output"] == "first result"
    assert json.loads(by_id["c2"]["metadata"])["not_executed"] is True
    assert "not_executed" in by_id["c2"]["content"]
    await app.shutdown()


def _stop_in_flight(app: LeoApp, monkeypatch, conversation_id: str):
    """The launched call requests a stop and stays in flight until cancelled."""
    stop_tasks: list[asyncio.Task] = []
    unwound = asyncio.Event()

    async def execute(call):
        if not stop_tasks:
            stop_tasks.append(
                asyncio.create_task(app.request_turn_stop(conversation_id))
            )
        try:
            # Shielded: cancelling this call must not cancel the stop request.
            await asyncio.shield(stop_tasks[0])
            await asyncio.Event().wait()
        finally:
            unwound.set()

    monkeypatch.setattr(app.executor, "execute", execute)
    return stop_tasks, unwound


async def test_ask_duplicate_of_a_cancelled_call_is_not_executed(monkeypatch) -> None:
    """A repeat whose original was cancelled must not raise KeyError."""
    app = LeoApp(_settings())
    await app.initialize()
    # Identical calls: only the first is launched, the second is a cached repeat
    # of it. Cancelling the first leaves no result for the repeat to reuse.
    app.router = _RoundRouter([_call("dup-a", "7*7"), _call("dup-b", "7*7")])
    stop_tasks, unwound = _stop_in_flight(app, monkeypatch, "conv-dup-cancel")

    response = await app.ask("repeat", channel="test", conversation_id="conv-dup-cancel")
    for task in stop_tasks:
        await task

    assert response["status"] == "cancelled"
    assert unwound.is_set()
    rows = await _tool_rows("conv-dup-cancel")
    by_id = {json.loads(row["metadata"])["tool_call_id"]: row for row in rows}
    assert set(by_id) == {"dup-a", "dup-b"}
    assert all(json.loads(row["metadata"])["not_executed"] is True for row in rows)
    assert all("not_executed" in row["content"] for row in rows)
    # A skipped opener (#279) means the result rows carry their call and round.
    assert all(json.loads(row["metadata"])["tool_call"]["id"] == call_id
               for call_id, row in by_id.items())
    rounds = {json.loads(row["metadata"])["tool_round"] for row in rows}
    assert len(rounds) == 1 and next(iter(rounds))
    await app.shutdown()


async def test_stream_duplicate_of_a_cancelled_call_is_not_executed(monkeypatch) -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _RoundStreamRouter([_call("dup-a", "7*7"), _call("dup-b", "7*7")])
    stop_tasks, unwound = _stop_in_flight(app, monkeypatch, "conv-dup-stream")

    events = [
        event
        async for event in app.ask_stream(
            "repeat", conversation_id="conv-dup-stream"
        )
    ]
    for task in stop_tasks:
        await task

    assert events[-1]["type"] == "run.finished"
    assert events[-1]["status"] == "cancelled"
    assert unwound.is_set()
    rows = await _tool_rows("conv-dup-stream")
    by_id = {json.loads(row["metadata"])["tool_call_id"]: row for row in rows}
    assert set(by_id) == {"dup-a", "dup-b"}
    assert all(json.loads(row["metadata"])["not_executed"] is True for row in rows)
    assert all(json.loads(row["metadata"])["tool_call"]["id"] == call_id
               for call_id, row in by_id.items())
    rounds = {json.loads(row["metadata"])["tool_round"] for row in rows}
    assert len(rounds) == 1 and next(iter(rounds))
    await app.shutdown()


# ---------------------------------------------------------------------------
# Pairing survives out-of-order completion, in the transcript and replay
# ---------------------------------------------------------------------------
async def test_results_pair_to_calls_despite_reverse_completion_order(monkeypatch) -> None:
    app = LeoApp(_settings())
    await app.initialize()
    router = _RoundRouter([_call("c1", "1"), _call("c2", "2"), _call("c3", "3")])
    app.router = router
    third_done = asyncio.Event()
    second_done = asyncio.Event()
    completed: list[str] = []

    async def execute(call):
        expression = call.arguments["expression"]
        if expression == "3":
            completed.append("3")
            third_done.set()
        elif expression == "2":
            await third_done.wait()
            completed.append("2")
            second_done.set()
        else:
            await second_done.wait()
            completed.append("1")
        return _result(call, output=expression)

    monkeypatch.setattr(app.executor, "execute", execute)
    await app.ask("reverse", channel="test", conversation_id="conv-reverse")

    # The executor really finished c3, c2, c1 ...
    assert completed == ["3", "2", "1"]
    # ... while the durable transcript and the replay payload stay in call order.
    rows = await _tool_rows("conv-reverse")
    assert [json.loads(row["metadata"])["tool_call_id"] for row in rows] == ["c1", "c2", "c3"]
    assert [json.loads(row["content"])["output"] for row in rows] == ["1", "2", "3"]
    assert _tool_message_ids(router.requests[1]) == ["c1", "c2", "c3"]
    await app.shutdown()


async def test_stream_pairs_results_in_call_order(monkeypatch) -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _RoundStreamRouter([_call("c1", "1"), _call("c2", "2"), _call("c3", "3")])
    second_started = asyncio.Event()
    third_done = asyncio.Event()

    async def execute(call):
        expression = call.arguments["expression"]
        if expression == "1":
            await second_started.wait()
        elif expression == "2":
            second_started.set()
            await third_done.wait()
        else:
            third_done.set()
        return _result(call, output=expression)

    monkeypatch.setattr(app.executor, "execute", execute)
    events = [
        event async for event in app.ask_stream("reverse stream", conversation_id="conv-stream-order")
    ]

    finished = [event for event in events if event["type"] == "tool.finished"]
    assert [event["tool_call_id"] for event in finished] == ["c1", "c2", "c3"]
    assert [json.loads(event["result"])["output"] for event in finished] == ["1", "2", "3"]
    rows = await _tool_rows("conv-stream-order")
    assert [json.loads(row["metadata"])["tool_call_id"] for row in rows] == ["c1", "c2", "c3"]
    await app.shutdown()


# ---------------------------------------------------------------------------
# The delegated agent tool loop batches too
# ---------------------------------------------------------------------------
async def test_agent_model_worker_runs_one_rounds_calls_concurrently(monkeypatch) -> None:
    engine = AgentEngine(await AgentRegistry().initialize())

    class Router:
        providers: dict = {}

        def __init__(self) -> None:
            self.requests: list = []
            self.calls = 0

        async def complete(self, request):
            self.requests.append(request)
            self.calls += 1
            if self.calls == 1:
                return ModelResponse(
                    content="", model="m", provider="p",
                    tool_calls=[
                        {"id": "a1", "name": "probe", "arguments": {"n": 1}},
                        {"id": "a2", "name": "probe", "arguments": {"n": 2}},
                    ],
                )
            return ModelResponse(content="done", model="m", provider="p")

    engine.router = Router()
    barrier = asyncio.Barrier(2)

    class Scoped:
        allow = frozenset({"probe"})

        def specs(self):
            return []

        async def execute(self, call):
            await asyncio.wait_for(barrier.wait(), timeout=2)
            if call.arguments["n"] == 2:
                raise RuntimeError("probe exploded")
            return _result(call, output=call.arguments["n"])

    monkeypatch.setattr(engine, "_scoped_tools", lambda *args, **kwargs: Scoped())
    spec = AgentSpec(id="probe-agent", name="Probe", purpose="probe", tool_permissions=["probe"])
    raw = await engine._model_worker(spec, AgentRequest(objective="probe"), {})

    assert raw["output"] == "done"
    # The failed call did not lose the successful one, and pairing holds.
    tool_messages = [
        message for message in engine.router.requests[1].messages if message.role == "tool"
    ]
    assert [message.tool_call_id for message in tool_messages] == ["a1", "a2"]
    assert len(raw["evidence"]) == 2
    assert raw["evidence"][0]["tool_call"]["success"] is True
    assert raw["evidence"][1]["tool_call"]["success"] is False


@pytest.mark.parametrize("stream", [False, True])
async def test_phase_timing_counts_dispatches_and_model_gaps(monkeypatch, stream):
    from leo.core import tool_phases

    app = LeoApp(_settings())
    await app.initialize()
    class TwoRounds(_RoundStreamRouter):
        async def complete(self, request):
            if len(self.requests) == 1:
                self.rounds = 0
                self.calls = [_call("c3", "3")]
            return await super().complete(request)

    # First two calls overlap (0..3s), then 7s of model latency and a 3s call.
    times = iter([0., .1, 3., 3.1, 10.1, 13.1])
    monkeypatch.setattr(tool_phases, "perf_counter", lambda: next(times))
    router = TwoRounds([_call("c1", "1"), _call("c2", "2")])
    app.router = router
    feedback = []
    async def execute(call):
        await asyncio.sleep(0)
        return _result(call, output="ok")
    monkeypatch.setattr(app.executor, "execute", execute)
    monkeypatch.setattr(tool_phases._LOG, "info", lambda msg, extra: feedback.append(extra))
    try:
        if stream:
            events = [event async for event in app.ask_stream("read numbers", conversation_id="timed")]
            result = next(event for event in events if event["type"] == "message.finished")
        else:
            result = await app.ask("read numbers", conversation_id="timed")
        assert result["tool_timing"] == {
            "batch_sizes": [2, 1], "wall_ms": 13100., "start_spread_ms": 10100.,
        }
        assert [f["batch_size"] for f in feedback] == [2, 1]
        assert [f["phase_wall_ms"] for f in feedback] == [3100., 3000.]
        system = next(m.content for m in router.requests[-1].messages
                      if m.role == "system" and "BATCHING:" in m.content)
        assert system.index("BATCHING:") < system.index("TOOLS:")
        assert "13100.0 ms wall-clock" in system
        assert "each with its own approval" in system
        assert "independent reads" in next(t["description"] for t in router.requests[0].tools
                                            if t["name"] == "shell")
        from leo import db
        row = await db.fetchone("SELECT metadata FROM messages WHERE role='assistant' ORDER BY id DESC")
        assert json.loads(row["metadata"])["tool_timing"] == result["tool_timing"]
    finally:
        await app.shutdown()

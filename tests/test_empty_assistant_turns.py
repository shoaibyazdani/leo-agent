"""Empty tool-call turns are not stored as assistant messages (#279).

Evidence from a single window: 24 assistant rows, 18 of them empty - one per
tool round. A tool round is protocol plumbing, not a user-facing message.
Only the final answer (and genuine narration) is stored; the call that opened a
tool result rides on the result row, so replay still rebuilds the pair instead
of leaving an orphaned tool result.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
from leo.core.app import TurnStopped
from leo.models.compaction import CompactionConfig, latest as latest_compaction

TOOL_ROUNDS = 2


class _QuietToolRouter:
    """Two tool rounds with no text, then a real answer."""

    def __init__(self) -> None:
        self.calls = 0
        self.answer = "Done after the tools."

    def _next(self) -> ModelResponse:
        self.calls += 1
        if self.calls <= TOOL_ROUNDS:
            index = self.calls
            return ModelResponse(
                content="",
                model="fake-tools",
                provider="fake",
                tool_calls=[{
                    "id": f"quiet-{index}",
                    "name": "calculator",
                    "arguments": {"expression": f"{index}+{index}"},
                }],
                usage=Usage(input_tokens=10, output_tokens=2),
            )
        return ModelResponse(
            content=self.answer,
            model="fake-tools",
            provider="fake",
            usage=Usage(input_tokens=20, output_tokens=5),
        )

    async def complete(self, request) -> ModelResponse:
        return self._next()


class _QuietMultiCallRouter:
    """One empty round requesting TWO calls, then a real answer."""

    def __init__(self) -> None:
        self.calls = 0
        self.answer = "Both tools done."

    def _next(self) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                content="",
                model="fake-tools",
                provider="fake",
                tool_calls=[
                    {
                        "id": "multi-1",
                        "name": "calculator",
                        "arguments": {"expression": "1+1"},
                    },
                    {
                        "id": "multi-2",
                        "name": "calculator",
                        "arguments": {"expression": "2+2"},
                    },
                ],
                usage=Usage(input_tokens=10, output_tokens=2),
            )
        return ModelResponse(
            content=self.answer,
            model="fake-tools",
            provider="fake",
            usage=Usage(input_tokens=20, output_tokens=5),
        )

    async def complete(self, request) -> ModelResponse:
        return self._next()


class _QuietToolStreamRouter(_QuietToolRouter):
    def __init__(self) -> None:
        super().__init__()
        self.last_stream_provider = "fake"
        self.last_stream_content = ""
        self.last_stream_tool_calls: list[dict] = []
        self.last_stream_usage = Usage()

    async def stream(self, request):
        response = self._next()
        self.last_stream_content = response.content
        self.last_stream_tool_calls = response.tool_calls
        self.last_stream_usage = response.usage
        if response.content:
            yield response.content


class _QuietMultiCallStreamRouter(_QuietMultiCallRouter):
    def __init__(self) -> None:
        super().__init__()
        self.last_stream_provider = "fake"
        self.last_stream_content = ""
        self.last_stream_tool_calls: list[dict] = []
        self.last_stream_usage = Usage()

    async def stream(self, request):
        response = self._next()
        self.last_stream_content = response.content
        self.last_stream_tool_calls = response.tool_calls
        self.last_stream_usage = response.usage
        if response.content:
            yield response.content


class _NarratingToolRouter(_QuietToolRouter):
    """Every tool round carries a status sentence before the call."""

    def _next(self) -> ModelResponse:
        response = super()._next()
        if response.tool_calls:
            return response.model_copy(update={"content": f"Round {self.calls}."})
        return response


class _SummaryRouter:
    async def complete(self, request) -> ModelResponse:
        return ModelResponse(
            content="Earlier tool work was summarized.",
            model="fake-summary",
            provider="fake",
            usage=Usage(input_tokens=10, output_tokens=3),
        )


def _settings() -> Settings:
    settings = Settings()
    settings.max_chat_tool_rounds = 8
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    return settings


async def _rows(conversation_id: str) -> list:
    return await db.fetchall(
        "SELECT role, content, metadata FROM messages "
        "WHERE conversation_id=? ORDER BY id",
        (conversation_id,),
    )


def _assert_no_empty_assistant_rows(rows: list, answer: str) -> None:
    assistant = [row for row in rows if row["role"] == "assistant"]
    assert [str(row["content"]) for row in assistant] == [answer]
    assert all(str(row["content"]).strip() for row in assistant)


def _assert_results_carry_their_calls(rows: list) -> None:
    tool_rows = [row for row in rows if row["role"] == "tool"]
    assert len(tool_rows) == TOOL_ROUNDS
    rounds = set()
    for row in tool_rows:
        metadata = json.loads(row["metadata"] or "{}")
        call = metadata.get("tool_call")
        assert isinstance(call, dict)
        assert call["id"] == metadata["tool_call_id"]
        assert call["name"] == "calculator"
        rounds.add(metadata.get("tool_round"))
    assert "" not in rounds and len(rounds) == TOOL_ROUNDS


def _assert_pairs(history: list) -> list[str]:
    """Every tool result follows an opener that declared its call id."""
    declared: set[str] = set()
    result_ids: list[str] = []
    for message in history:
        if message.role == "assistant":
            declared = {str(call.get("id")) for call in message.tool_calls}
        elif message.role == "tool":
            assert message.tool_call_id in declared, "tool result without its opener"
            declared.discard(str(message.tool_call_id))
            result_ids.append(str(message.tool_call_id))
        elif message.role == "user":
            assert not message.content.startswith("[Unpaired tool result")
    return result_ids


@pytest.mark.asyncio
async def test_blocking_tool_rounds_store_no_empty_assistant_rows() -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _QuietToolRouter()
    try:
        conversation_id = "conv-empty-blocking"
        response = await app.ask(
            "Do the work", channel="test", conversation_id=conversation_id
        )
        assert response["status"] == "completed"
        rows = await _rows(conversation_id)
        _assert_no_empty_assistant_rows(rows, response["content"])
        _assert_results_carry_their_calls(rows)
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_streaming_tool_rounds_store_no_empty_assistant_rows() -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _QuietToolStreamRouter()
    try:
        conversation_id = "conv-empty-stream"
        events = [
            event
            async for event in app.ask_stream(
                "Do the work", conversation_id=conversation_id
            )
        ]
        finished = next(event for event in events if event["type"] == "message.finished")
        rows = await _rows(conversation_id)
        _assert_no_empty_assistant_rows(rows, finished["content"])
        _assert_results_carry_their_calls(rows)
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_narrated_tool_rounds_keep_their_status_rows() -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _NarratingToolRouter()
    try:
        conversation_id = "conv-narrated"
        response = await app.ask(
            "Do the work", channel="test", conversation_id=conversation_id
        )
        assistant = [
            str(row["content"])
            for row in await _rows(conversation_id)
            if row["role"] == "assistant"
        ]
        # Genuine status updates stay; only the empty rows are gone.
        assert assistant == [
            f"Round {index}." for index in range(1, TOOL_ROUNDS + 1)
        ] + [response["content"]]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_replay_rebuilds_the_tool_pairing_from_result_rows() -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _QuietToolRouter()
    try:
        conversation_id = "conv-empty-replay"
        await app.ask("Do the work", channel="test", conversation_id=conversation_id)
        history = await app._conversation_history(conversation_id)
        assert _assert_pairs(history) == [
            f"quiet-{index}" for index in range(1, TOOL_ROUNDS + 1)
        ]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_multi_call_round_rebuilds_one_opener_with_all_calls() -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _QuietMultiCallRouter()
    try:
        conversation_id = "conv-empty-multi"
        response = await app.ask(
            "Use both tools", channel="test", conversation_id=conversation_id
        )
        rows = await _rows(conversation_id)
        assistant = [row for row in rows if row["role"] == "assistant"]
        assert [str(row["content"]) for row in assistant] == [response["content"]]
        tool_rows = [row for row in rows if row["role"] == "tool"]
        assert len(tool_rows) == 2
        metadata = [json.loads(row["metadata"] or "{}") for row in tool_rows]
        # One round marker for both results: replay rebuilds a single opener.
        assert len({item.get("tool_round") for item in metadata}) == 1
        assert {item["tool_call"]["id"] for item in metadata} == {"multi-1", "multi-2"}

        history = await app._conversation_history(conversation_id)
        openers = [
            message
            for message in history
            if message.role == "assistant" and message.tool_calls
        ]
        assert len(openers) == 1
        assert [call["id"] for call in openers[0].tool_calls] == ["multi-1", "multi-2"]
        assert _assert_pairs(history) == ["multi-1", "multi-2"]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_compaction_still_aligns_and_pairs_after_empty_rounds() -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _QuietToolRouter()
    try:
        conversation_id = "conv-empty-compact"
        await app.ask("Do the work", channel="test", conversation_id=conversation_id)
        app.router = _SummaryRouter()
        app.compaction.config = CompactionConfig(keep_recent_tokens=0)
        result = await app.compact_conversation(conversation_id)
        assert result["ok"] is True, result
        assert int(result["messages_summarized"]) >= 1
        boundary = await latest_compaction(conversation_id)
        assert boundary is not None
        # Everything after the boundary still replays as valid pairs.
        _assert_pairs(await app._conversation_history(conversation_id))
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_blocking_cancel_mid_round_keeps_replay_pairable(monkeypatch) -> None:
    """The blocking loop writes no unpaired tool row when a round is stopped."""
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _QuietMultiCallRouter()
    conversation_id = "conv-empty-blocking-cancel"
    real_execute = app.executor.execute
    seen = {"n": 0}
    first_done = asyncio.Event()

    async def stop_on_second(call):
        seen["n"] += 1
        if seen["n"] == 2:
            # Calls run concurrently now: let the first one settle so this test
            # still covers "one executed, one stopped", not a race.
            await first_done.wait()
            raise TurnStopped(conversation_id)
        try:
            return await real_execute(call)
        finally:
            first_done.set()

    monkeypatch.setattr(app.executor, "execute", stop_on_second)
    try:
        response = await app.ask(
            "Use both tools", channel="test", conversation_id=conversation_id
        )
        assert response["status"] == "cancelled"
        rows = await _rows(conversation_id)
        assistant = [row for row in rows if row["role"] == "assistant"]
        # Only the truthful stopped row: the empty opener was never stored.
        assert [str(row["content"]) for row in assistant] == [
            "⏹ Stopped at your request."
        ]
        tool_rows = [row for row in rows if row["role"] == "tool"]
        # One executed result, plus the explicit not-executed row for the call
        # the stop cancelled. Both carry the round marker (the opener was
        # suppressed), so replay can rebuild the pair.
        assert len(tool_rows) == 2
        metadata = [json.loads(row["metadata"] or "{}") for row in tool_rows]
        assert len({item.get("tool_round") for item in metadata}) == 1
        assert {item["tool_call"]["id"] for item in metadata} == {"multi-1", "multi-2"}
        assert [
            item["tool_call"]["id"] for item in metadata if item.get("not_executed")
        ] == ["multi-2"]
        assert _assert_pairs(await app._conversation_history(conversation_id)) == [
            "multi-1", "multi-2"
        ]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_streaming_cancel_mid_round_keeps_replay_pairable() -> None:
    """Cancelled streaming calls still pair: executed and not-executed rows."""
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _QuietMultiCallStreamRouter()
    conversation_id = "conv-empty-stream-cancel"
    run_id = ""
    try:
        stream = app.ask_stream("Use both tools", conversation_id=conversation_id)
        async for event in stream:
            if event["type"] == "run.started":
                run_id = event["run_id"]
            if event["type"] == "tool.finished":
                assert await app.cancel_run(run_id) == "cancelled"
                break
        [event async for event in stream]
        rows = await _rows(conversation_id)
        tool_rows = [row for row in rows if row["role"] == "tool"]
        assert len(tool_rows) == 2  # one executed, one explicitly not executed
        metadata = [json.loads(row["metadata"] or "{}") for row in tool_rows]
        assert len({item.get("tool_round") for item in metadata}) == 1
        assert {item["tool_call"]["id"] for item in metadata} == {"multi-1", "multi-2"}
        assert _assert_pairs(await app._conversation_history(conversation_id)) == [
            "multi-1", "multi-2"
        ]
    finally:
        await app.shutdown()


def test_rebuilt_opener_and_result_share_one_row_id() -> None:
    app = LeoApp.__new__(LeoApp)
    rows = [
        {"id": 1, "role": "user", "content": "hi", "metadata": "{}"},
        {
            "id": 2,
            "role": "tool",
            "content": "result",
            "metadata": json.dumps({
                "name": "calculator",
                "tool_call_id": "call-1",
                "tool_call": {
                    "id": "call-1", "name": "calculator", "arguments": {},
                },
            }),
        },
        {"id": 3, "role": "assistant", "content": "done", "metadata": "{}"},
    ]
    messages, row_ids = app._rows_to_messages_with_ids(rows)
    assert [message.role for message in messages] == [
        "user", "assistant", "tool", "assistant",
    ]
    # The rebuilt opener borrows its result's row id: a compaction boundary
    # can never separate them.
    assert row_ids == [1, 2, 2, 3]


def test_legacy_tool_row_without_call_metadata_is_still_demoted() -> None:
    app = LeoApp.__new__(LeoApp)
    rows = [
        {
            "id": 1,
            "role": "tool",
            "content": "stale output",
            "metadata": json.dumps({"name": "shell", "tool_call_id": "gone"}),
        },
        {"id": 2, "role": "user", "content": "hi", "metadata": "{}"},
    ]
    messages = app._rows_to_messages(rows)
    assert messages[0].role == "user"
    assert messages[0].content.startswith("[Unpaired tool result")
    assert "stale output" in messages[0].content

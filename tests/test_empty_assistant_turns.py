"""Empty tool-call turns are not stored as assistant messages (#279).

Evidence from a single window: 24 assistant rows, 18 of them empty - one per
tool round. A tool round is protocol plumbing, not a user-facing message.
Only the final answer (and genuine narration) is stored; the call that opened a
tool result rides on the result row, so replay still rebuilds the pair instead
of leaving an orphaned tool result.
"""

from __future__ import annotations

import json

import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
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
    for row in tool_rows:
        metadata = json.loads(row["metadata"] or "{}")
        call = metadata.get("tool_call")
        assert isinstance(call, dict)
        assert call["id"] == metadata["tool_call_id"]
        assert call["name"] == "calculator"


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
        assert result_ids == [f"quiet-{index}" for index in range(1, TOOL_ROUNDS + 1)]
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
        history = await app._conversation_history(conversation_id)
        declared: set[str] = set()
        for message in history:
            if message.role == "assistant":
                declared = {str(call.get("id")) for call in message.tool_calls}
            elif message.role == "tool":
                assert message.tool_call_id in declared
                declared.discard(str(message.tool_call_id))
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

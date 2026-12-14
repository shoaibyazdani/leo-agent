"""Mid-turn steering: durable corrections applied once, at a safe boundary.

The guarantees pinned here are the ones that make a steer safe to send while a
turn is running: it is never injected between a tool call and its result, it is
applied at most once even under concurrent claims, it is cancelled when the run
ends first, and the HTTP surface keeps the same auth/404 rules as its
neighbouring conversation routes.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from leo import db
from leo.commands import create_registry
from leo.commands.registry import CommandStatus
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage, utcnow
from leo.core import LeoApp
from leo.gateway.steer import (
    STEER_APPLIED,
    STEER_CANCELLED,
    claim_pending_steers,
    enqueue_steer,
    list_steers,
)

CONV = "conv-steer-test"


def _settings() -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    return settings


async def _app() -> LeoApp:
    instance = LeoApp(_settings())
    await instance.initialize()
    return instance


def _steer_messages(request) -> list:
    return [
        message for message in request.messages
        if "[Operator correction" in str(message.content)
    ]


class _ToolThenAnswerRouter:
    """First call asks for a real tool; the steer is queued during that call."""

    def __init__(self, conversation_id: str) -> None:
        self.conversation_id = conversation_id
        self.calls = 0
        self.first_request_had_steer = True
        self.messages_on_second_call: list = []

    async def complete(self, request) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            self.first_request_had_steer = bool(_steer_messages(request))
            await enqueue_steer(self.conversation_id, "Use metres, not feet.")
            return ModelResponse(
                content="",
                model="fake-tools",
                provider="fake",
                tool_calls=[
                    {"id": "c1", "name": "calculator",
                     "arguments": {"expression": "21*2"}}
                ],
                usage=Usage(input_tokens=10, output_tokens=2),
            )
        self.messages_on_second_call = list(request.messages)
        return ModelResponse(
            content="The answer is 42 metres.",
            model="fake-tools",
            provider="fake",
            usage=Usage(input_tokens=20, output_tokens=5),
        )


@pytest.mark.asyncio
async def test_steer_lands_after_the_tool_result_never_between_call_and_result():
    app = await _app()
    router = _ToolThenAnswerRouter(CONV)
    app.router = router
    try:
        result = await app.ask("What is 21 times 2, in metres?", channel="test",
                               conversation_id=CONV)
    finally:
        await app.shutdown()

    assert result["content"] == "The answer is 42 metres."
    assert router.first_request_had_steer is False, "nothing queued yet on call one"

    messages = router.messages_on_second_call
    tool_index = max(
        index for index, message in enumerate(messages) if message.role == "tool"
    )
    steer_index = next(
        index for index, message in enumerate(messages)
        if "[Operator correction" in str(message.content)
    )
    assert steer_index > tool_index, "the steer must follow the tool result"
    # The tool result itself is untouched and still follows its tool_use.
    call_index = next(
        index for index, message in enumerate(messages)
        if message.role == "assistant" and getattr(message, "tool_calls", None)
    )
    assert call_index < tool_index

    row = await db.fetchone(
        "SELECT status, applied_at FROM turn_steers WHERE conversation_id=?", (CONV,)
    )
    assert row["status"] == STEER_APPLIED and row["applied_at"]


class _StreamingToolThenAnswerRouter:
    """Streaming twin of the router above: the injection point must match."""

    def __init__(self, conversation_id: str) -> None:
        self.conversation_id = conversation_id
        self.calls = 0
        self.first_request_had_steer = True
        self.messages_on_second_call: list = []
        self.last_stream_provider = "fake"
        self.last_stream_content = ""
        self.last_stream_tool_calls: list[dict] = []
        self.last_stream_usage = Usage()

    async def stream(self, request):
        self.calls += 1
        if self.calls == 1:
            self.first_request_had_steer = bool(_steer_messages(request))
            await enqueue_steer(self.conversation_id, "Prefer the smaller fix.")
            self.last_stream_content = ""
            self.last_stream_tool_calls = [
                {"id": "c1", "name": "calculator",
                 "arguments": {"expression": "21*2"}}
            ]
            self.last_stream_usage = Usage()
            if False:  # pragma: no cover - keeps this an async generator
                yield ""
            return
        self.messages_on_second_call = list(request.messages)
        self.last_stream_content = "Done, with the smaller fix."
        self.last_stream_tool_calls = []
        self.last_stream_usage = Usage()
        yield "Done, with the smaller fix."


@pytest.mark.asyncio
async def test_streaming_steer_lands_after_the_tool_result():
    app = await _app()
    router = _StreamingToolThenAnswerRouter(CONV)
    app.router = router
    try:
        events = [
            event async for event in app.ask_stream(
                "What is 21 times 2?", channel="test", conversation_id=CONV
            )
        ]
    finally:
        await app.shutdown()

    assert events[-1]["type"] == "run.finished"
    assert router.first_request_had_steer is False
    messages = router.messages_on_second_call
    tool_index = max(
        index for index, message in enumerate(messages) if message.role == "tool"
    )
    steer_index = next(
        index for index, message in enumerate(messages)
        if "[Operator correction" in str(message.content)
    )
    assert steer_index > tool_index


@pytest.mark.asyncio
async def test_concurrent_claims_apply_each_steer_exactly_once():
    for text in ("first", "second", "third"):
        await enqueue_steer(CONV, text)

    left, right = await asyncio.gather(
        claim_pending_steers(CONV), claim_pending_steers(CONV)
    )

    claimed_ids = [item["id"] for item in left] + [item["id"] for item in right]
    assert len(claimed_ids) == 3
    assert len(set(claimed_ids)) == 3, "no steer may be claimed twice"
    assert await claim_pending_steers(CONV) == []


class _FinishWithLateSteerRouter:
    """Queues a steer during the final model call: no later boundary exists."""

    def __init__(self, conversation_id: str) -> None:
        self.conversation_id = conversation_id
        self.calls = 0

    async def complete(self, request) -> ModelResponse:
        self.calls += 1
        await enqueue_steer(self.conversation_id, "one thought too late")
        return ModelResponse(
            content="All done.",
            model="fake",
            provider="fake",
            usage=Usage(estimated=True),
        )


@pytest.mark.asyncio
async def test_pending_steer_is_cancelled_when_the_run_finishes_first():
    app = await _app()
    app.router = _FinishWithLateSteerRouter(CONV)
    try:
        await app.ask("finish quickly", channel="test", conversation_id=CONV)
    finally:
        await app.shutdown()

    row = await db.fetchone(
        "SELECT status FROM turn_steers WHERE conversation_id=?", (CONV,)
    )
    assert row["status"] == STEER_CANCELLED


@pytest.mark.asyncio
async def test_steer_slash_command_queues_and_reports_the_id():
    registry = create_registry()
    app = await _app()
    try:
        result = await registry.dispatch(
            "/steer focus on the failing test",
            app=app, principal="local", surface="cli", channel="cli",
            conversation_id=CONV,
        )
        assert result.status is CommandStatus.OK
        steer_id = result.data["steer_id"]
        row = await db.fetchone(
            "SELECT content, status, metadata FROM turn_steers WHERE id=?", (steer_id,)
        )
        assert row["content"] == "focus on the failing test"
        assert row["status"] == "pending"
        assert json.loads(row["metadata"])["source"] == "slash"

        empty = await registry.dispatch(
            "/steer", app=app, principal="local", surface="cli", channel="cli",
            conversation_id=CONV,
        )
        assert empty.status is CommandStatus.ERROR
        assert registry.resolve("steer")[0].available is True
    finally:
        await app.shutdown()


async def _seed_conversation(conversation_id: str = CONV) -> None:
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        (conversation_id, "api", None, utcnow(), utcnow()),
    )


@pytest.mark.asyncio
async def test_steer_api_requires_auth_and_404s_unknown_conversations(monkeypatch):
    from leo.interfaces import api as api_module

    await _seed_conversation()
    monkeypatch.setenv("LEO_API_TOKEN", "test-token")
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        unauthenticated = await client.post(
            f"/conversations/{CONV}/steer", json={"content": "hurry"}
        )
        assert unauthenticated.status_code == 401

        headers = {"Authorization": "Bearer test-token"}
        unknown = await client.post(
            "/conversations/conv-missing/steer", json={"content": "hurry"},
            headers=headers,
        )
        assert unknown.status_code == 404
        unknown_list = await client.get(
            "/conversations/conv-missing/steers", headers=headers
        )
        assert unknown_list.status_code == 404

        posted = await client.post(
            f"/conversations/{CONV}/steer", json={"content": "hurry"}, headers=headers
        )
        assert posted.status_code == 202
        steer_id = posted.json()["steer_id"]
        assert steer_id.startswith("steer_")

        listed = await client.get(f"/conversations/{CONV}/steers", headers=headers)
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["steers"]] == [steer_id]
        # Listing is a read: the queued row is still pending for the live turn.
        assert (await list_steers(CONV))[0]["status"] == "pending"


async def test_channel_interrupt_steers_without_stopping_the_turn() -> None:
    """The gateway interrupt path queues /steer; it must not end the live turn.

    Issue #234: every interrupt-class command requested a turn stop, so a
    channel /steer killed the turn it was meant to correct. Only /stop stops;
    /steer queues the correction and is retired inline by the gateway.
    """
    app = await _app()
    try:
        payload = {"channel": "telegram", "outbox_id": "outbox-steer-interrupt"}
        assert await app._channel_interrupt(
            CONV, "/steer focus on Lahore only", payload
        ) is True
        rows = await list_steers(CONV)
        assert rows and rows[0]["content"] == "focus on Lahore only"
        assert await db.fetchone(
            "SELECT 1 FROM turn_cancels WHERE conversation_id=?", (CONV,)
        ) is None

        # /stop is fully handled inline: the queued row is retired so no late
        # "Stopping" notice follows the turn's own terminal message.
        assert await app._channel_interrupt(CONV, "/stop", payload) is True
        row = await db.fetchone(
            "SELECT requested_by FROM turn_cancels WHERE conversation_id=?", (CONV,)
        )
        assert row is not None and row["requested_by"] == "channel:stop"
    finally:
        await app.shutdown()

"""One durable row per turn (#127): ingress + agent turn must not store twice."""

from __future__ import annotations

import json
from typing import Any

import pytest

from leo import db
from leo.config import (
    ChannelsConfig,
    ModelConfig,
    ModelProviderConfig,
    Settings,
)
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
from leo.integrations.gateway import _SEND_IDEMPOTENCY_PREFIX
from leo.integrations.messaging import MessagingAdapter, NormalizedMessage


class _RecordingRouter:
    """Captures the exact messages sent to the model for one turn."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            content="ok", model="fake", provider="fake", usage=Usage(estimated=True)
        )


class _FakeAdapter(MessagingAdapter):
    channel = "fake"
    supports_webhook = True
    supports_polling = False

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []

    async def send(self, target: str, text: str) -> dict[str, Any]:
        self.sent.append((str(target), str(text)))
        return {
            "channel": self.channel, "target": str(target),
            "success": True, "message_id": "prov-1",
        }


def _settings() -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    # Admission is where an inbound channel is accepted; this test is about
    # persistence, so admit every sender.
    settings.channels = ChannelsConfig(default_mode="open")
    return settings


async def _app_with_adapter() -> tuple[LeoApp, _FakeAdapter]:
    app = LeoApp(_settings())
    await app.initialize()
    adapter = _FakeAdapter()
    app.gateway.adapters["fake"] = adapter
    return app, adapter


def _msg(text: str = "hello") -> NormalizedMessage:
    return NormalizedMessage(
        channel="fake", sender="alice", sender_id="u1",
        conversation_ref="chat-1", text=text, message_id="m-1",
    )


async def _role_counts(conversation_id: str) -> dict[str, int]:
    rows = await db.fetchall(
        "SELECT role, count(*) AS n FROM messages WHERE conversation_id=? GROUP BY role",
        (conversation_id,),
    )
    return {str(row["role"]): int(row["n"]) for row in rows}


@pytest.mark.asyncio
async def test_gateway_ingress_and_ask_store_one_row_per_role() -> None:
    app, adapter = await _app_with_adapter()
    try:
        routed = await app.gateway.receive(_msg("hello"))
        summary = await app.gateway.drain_outbox()
        assert summary["processed"] == 1

        conversation_id = routed["conversation_id"]
        assert await _role_counts(conversation_id) == {"user": 1, "assistant": 1}
        assert adapter.sent == [("chat-1", "mock: hello")]

        # The surviving user row is ingress's, with its channel metadata; the
        # assistant row is the turn's, not a send receipt.
        rows = await db.fetchall(
            "SELECT role, metadata FROM messages WHERE conversation_id=? ORDER BY id",
            (conversation_id,),
        )
        user = next(row for row in rows if row["role"] == "user")
        assert json.loads(user["metadata"] or "{}")["channel"] == "fake"
        assert not any(
            "idempotency_key" in (row["metadata"] or "")
            for row in rows if row["role"] == "assistant"
        )

        # The delivery receipt/idempotency state is still recorded, just not as
        # a second conversation message.
        key = _SEND_IDEMPOTENCY_PREFIX + str(routed["idempotency_key"])
        receipt = await db.fetchone("SELECT value FROM kv WHERE key=?", (key,))
        assert receipt is not None
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_direct_ask_still_stores_one_user_and_one_assistant() -> None:
    app, _ = await _app_with_adapter()
    try:
        result = await app.ask("direct")
        assert await _role_counts(result["conversation_id"]) == {
            "user": 1, "assistant": 1,
        }
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_reply_without_an_ingress_row_id_still_writes_the_user_row() -> None:
    """N1: no row id means there is nothing to reuse, so persist normally."""
    app, _ = await _app_with_adapter()
    try:
        result = await app._gateway_reply({
            "channel": "fake", "reply_target": "chat-1", "subject": "chat-1",
            "text": "hello", "conversation_id": "conv-noid",
        })
        assert result["delivered"] is True
        assert await _role_counts("conv-noid") == {"user": 1, "assistant": 1}
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_streaming_turn_reuses_the_ingress_row() -> None:
    app, _ = await _app_with_adapter()
    try:
        routed = await app.gateway.receive(_msg("stream me"))
        conversation_id = routed["conversation_id"]
        events = [
            event async for event in app.ask_stream(
                "stream me",
                channel="fake",
                subject="chat-1",
                conversation_id=conversation_id,
                persist_user=False,
                persisted_user_row_id=int(routed["message_id"]),
            )
        ]
        assert any(event["type"] == "message.finished" for event in events)
        assert await _role_counts(conversation_id) == {"user": 1, "assistant": 1}
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_reused_ingress_row_is_not_sent_to_the_model_twice() -> None:
    """Dropping the duplicate row must also drop it from the replay window."""
    app, _ = await _app_with_adapter()
    router = _RecordingRouter()
    app.router = router
    try:
        routed = await app.gateway.receive(_msg("hello"))
        await app.ask(
            "hello",
            channel="fake",
            subject="chat-1",
            conversation_id=routed["conversation_id"],
            persist_user=False,
            persisted_user_row_id=int(routed["message_id"]),
        )
        assert len(router.requests) == 1
        user_turns = [
            message.content
            for message in router.requests[0].messages
            if message.role == "user"
        ]
        assert user_turns == ["hello"]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_gateway_send_still_persists_by_default() -> None:
    """Other senders (schedule delivery, interim replies) need the row."""
    app, _ = await _app_with_adapter()
    try:
        routed = await app.gateway.receive(_msg())
        sent = await app.gateway.send("fake", "chat-1", "outbound", subject="chat-1")
        assert sent["success"]
        assert await _role_counts(routed["conversation_id"]) == {
            "user": 1, "assistant": 1,
        }
    finally:
        await app.shutdown()

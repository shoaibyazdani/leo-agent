"""Plain follow-up messages join the running turn (issue #278).

Muse-style steering: a message sent mid-turn is folded into that turn as new
input the agent must handle before finishing - not queued as a second turn and
never silently dropped. ``/steer`` stays as an explicit alias.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo import db
from leo.config import ChannelsConfig
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.events import EventBus
from leo.gateway.steer import (
    KIND_FOLLOWUP,
    KIND_STEER,
    STEER_CANCELLED,
    STEER_PENDING,
    cancel_pending_steers,
    enqueue_steer,
    list_steers,
    steer_kind,
)
from leo.integrations.admission import ChannelAdmission
from leo.integrations.gateway import Gateway
from leo.integrations.messaging import NormalizedMessage


class _AllowAll:
    async def authorize(self, *args, **kwargs):
        return SimpleNamespace(allowed=True, reason="test", requires_approval=False)


def _gateway() -> Gateway:
    return Gateway(
        {},
        events=EventBus(persist=True),
        permissions=_AllowAll(),
        admission=ChannelAdmission(ChannelsConfig(default_mode="open")),
    )


def _msg(text: str, mid: str = "m-1") -> NormalizedMessage:
    return NormalizedMessage(
        channel="fake", sender="alice", sender_id="u1",
        conversation_ref="chat-1", text=text, message_id=mid,
    )


async def _outbox_rows(conversation_id: str) -> list:
    return await db.fetchall(
        "SELECT text, status FROM gateway_outbox WHERE conversation_id=? ORDER BY created_at",
        (conversation_id,),
    )


async def test_plain_message_mid_turn_joins_it_instead_of_queueing():
    gateway = _gateway()
    first = await gateway.receive(_msg("research the open QA roles", mid="m-1"))
    conversation_id = first["conversation_id"]
    # A turn is running for this conversation (the drain claimed its row).
    await db.execute(
        "UPDATE gateway_outbox SET status='processing' WHERE id=?", (first["outbox_id"],)
    )

    second = await gateway.receive(_msg("Lahore only", mid="m-2"))

    assert second.get("joined_turn") is True
    steers = await list_steers(conversation_id)
    assert [s["content"] for s in steers] == ["Lahore only"]
    assert steer_kind(steers[0]) == KIND_FOLLOWUP
    # The follow-up's own row is parked, never claimable as a second turn
    # while the first one runs.
    rows = await _outbox_rows(conversation_id)
    assert [row["status"] for row in rows] == ["processing", "interrupt"]
    # The inbound message is still a durable transcript row.
    stored = await db.fetchone(
        "SELECT role FROM messages WHERE conversation_id=? AND content=?",
        (conversation_id, "Lahore only"),
    )
    assert stored is not None and stored["role"] == "user"


async def test_message_without_a_live_turn_runs_normally():
    gateway = _gateway()
    first = await gateway.receive(_msg("hello", mid="m-1"))
    second = await gateway.receive(_msg("world", mid="m-2"))

    assert second.get("joined_turn") is None
    assert await list_steers(first["conversation_id"]) == []
    rows = await _outbox_rows(first["conversation_id"])
    assert [row["status"] for row in rows] == ["pending", "pending"]


async def test_slash_command_mid_turn_is_not_folded():
    gateway = _gateway()
    first = await gateway.receive(_msg("hello", mid="m-1"))
    await db.execute(
        "UPDATE gateway_outbox SET status='processing' WHERE id=?", (first["outbox_id"],)
    )

    second = await gateway.receive(_msg("/help", mid="m-2"))

    assert second.get("joined_turn") is None
    assert await list_steers(first["conversation_id"]) == []


async def test_redelivery_of_a_folded_message_does_not_double_steer():
    gateway = _gateway()
    first = await gateway.receive(_msg("hello", mid="m-1"))
    await db.execute(
        "UPDATE gateway_outbox SET status='processing' WHERE id=?", (first["outbox_id"],)
    )
    await gateway.receive(_msg("Lahore only", mid="m-2"))
    again = await gateway.receive(_msg("Lahore only", mid="m-2"))

    assert again.get("duplicate") is True
    assert len(await list_steers(first["conversation_id"])) == 1


async def test_cancel_keeps_followups_but_cancels_explicit_steers():
    await enqueue_steer("conv-cancel", "explicit", metadata={"kind": KIND_STEER})
    await enqueue_steer("conv-cancel", "plain follow-up", metadata={"kind": KIND_FOLLOWUP})

    moved = await cancel_pending_steers("conv-cancel")

    assert moved == 1
    statuses = {s["content"]: s["status"] for s in await list_steers("conv-cancel")}
    assert statuses == {"explicit": STEER_CANCELLED, "plain follow-up": STEER_PENDING}


class _RecordingRouter:
    def __init__(self) -> None:
        self.requests: list = []

    async def complete(self, request):
        self.requests.append(request)
        return ModelResponse(
            content="ok", model="fake", provider="fake", usage=Usage(estimated=True)
        )


def _settings() -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    # These tests admit messages on a fake channel; persistence is the point.
    settings.channels = ChannelsConfig(default_mode="open")
    return settings


async def test_followup_reaches_the_model_with_classification_instructions():
    app = LeoApp(_settings())
    await app.initialize()
    router = _RecordingRouter()
    app.router = router
    try:
        request = SimpleNamespace(messages=[])
        await enqueue_steer("conv-fold", "actually use the other repo", metadata={"kind": KIND_FOLLOWUP})
        applied = await app._apply_pending_steers(request, "conv-fold")

        assert len(applied) == 1
        content = request.messages[0].content
        assert "[Follow-up message sent while you were working]" in content
        assert "actually use the other repo" in content
        assert "steer" in content and "new task" in content
        assert "before finishing the turn" in content
    finally:
        await app.shutdown()


async def test_followup_survives_context_optimization():
    app = LeoApp(_settings())
    await app.initialize()
    try:
        request = SimpleNamespace(messages=[])
        await enqueue_steer("conv-keep", "keep me", metadata={"kind": KIND_FOLLOWUP})
        applied = await app._apply_pending_steers(request, "conv-keep")
        kept = app._keep_steers([], applied)
        assert [m.content for m in kept] == applied
    finally:
        await app.shutdown()


async def test_followup_arriving_after_the_last_boundary_is_readmitted():
    """The race the review found: the turn ends before claiming the follow-up.

    The follow-up's parked queue row is released back to ``pending`` so the
    message still gets an answer, and the steer row is retired so the
    re-admitted turn cannot show it twice.
    """
    gateway = _gateway()
    first = await gateway.receive(_msg("hello", mid="m-1"))
    conversation_id = first["conversation_id"]
    await db.execute(
        "UPDATE gateway_outbox SET status='processing' WHERE id=?", (first["outbox_id"],)
    )
    await gateway.receive(_msg("Lahore only", mid="m-2"))

    app = LeoApp(_settings())
    await app.initialize()
    app.gateway = gateway
    try:
        await app._cancel_pending_steers(conversation_id)

        statuses = [
            row["status"] for row in await _outbox_rows(conversation_id)
        ]
        assert "pending" in statuses, "the follow-up turn must be back on the queue"
        steer = (await list_steers(conversation_id))[0]
        assert steer["status"] == "released"
        # The re-admitted turn claims nothing stale: no pending follow-up left.
        assert await list_steers(conversation_id, limit=1) == [steer]
    finally:
        await app.shutdown()


async def test_applied_followup_retires_its_parked_row():
    app = LeoApp(_settings())
    await app.initialize()
    gateway = app.gateway
    try:
        first = await gateway.receive(_msg("hello", mid="m-1"))
        conversation_id = first["conversation_id"]
        await db.execute(
            "UPDATE gateway_outbox SET status='processing' WHERE id=?", (first["outbox_id"],)
        )
        await gateway.receive(_msg("Lahore only", mid="m-2"))
        request = SimpleNamespace(messages=[])
        await app._apply_pending_steers(request, conversation_id)

        parked = await db.fetchone(
            "SELECT status FROM gateway_outbox WHERE conversation_id=? AND id != ?",
            (conversation_id, first["outbox_id"]),
        )
        assert parked["status"] == "processed"
    finally:
        await app.shutdown()


# ------------------------------------------------------------------ background


def _terminal_task(task_id: str = "task-bg") -> SimpleNamespace:
    return SimpleNamespace(
        id=task_id, objective="nightly inbox brief", status="completed",
        metadata={"schedule_id": "sch-bg", "schedule": "nightly brief"},
    )


def _local_delivery(text: str, chat: str = "conv-bg") -> dict:
    return {
        "status": "completed",
        "delivery_text_override": text,
        "delivery_target": {"kind": "local", "chat_id": chat},
    }


async def test_background_result_folds_into_a_live_turn():
    app = LeoApp(_settings())
    await app.initialize()
    try:
        app._active_turns["conv-bg"] = 1
        result = await app._channel_delivery(
            _terminal_task(), "local", "conv-bg",
            _local_delivery("nightly brief: 3 unread threads"),
        )
        assert result == "in-turn:conv-bg"
        steers = await list_steers("conv-bg")
        assert [s["content"] for s in steers] == ["nightly brief: 3 unread threads"]
        assert steer_kind(steers[0]) == "background"
        # No separate note was written for it.
        rows = await db.fetchall(
            "SELECT content FROM messages WHERE conversation_id='conv-bg'"
        )
        assert rows == []
    finally:
        await app.shutdown()


async def test_background_result_delivers_normally_without_a_live_turn():
    app = LeoApp(_settings())
    await app.initialize()
    try:
        result = await app._channel_delivery(
            _terminal_task(), "local", "conv-idle",
            _local_delivery("nightly brief: all clear", chat="conv-idle"),
        )
        assert result == "local:note:conv-idle"
        assert await list_steers("conv-idle") == []
        row = await db.fetchone(
            "SELECT role FROM messages WHERE conversation_id='conv-idle'"
        )
        assert row is not None and row["role"] == "assistant"
    finally:
        await app.shutdown()


async def test_background_result_already_heard_is_not_folded_again():
    app = LeoApp(_settings())
    await app.initialize()
    try:
        await db.execute(
            "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            ("conv-heard", "local", "conv-heard", "2026-12-14T00:00:00+00:00", "2026-12-14T00:00:00+00:00"),
        )
        await db.execute(
            "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
            "VALUES(?,?,?,?,?)",
            ("conv-heard", "assistant", "nightly brief: all clear", "{}", "2026-12-14T00:00:00+00:00"),
        )
        app._active_turns["conv-heard"] = 1
        result = await app._channel_delivery(
            _terminal_task(), "local", "conv-heard",
            _local_delivery("nightly brief: all clear", chat="conv-heard"),
        )
        assert result == "in-turn:conv-heard"
        assert await list_steers("conv-heard") == []
    finally:
        await app.shutdown()


async def test_background_preamble_asks_the_turn_to_judge_relevance():
    app = LeoApp(_settings())
    await app.initialize()
    try:
        request = SimpleNamespace(messages=[])
        await enqueue_steer("conv-bg2", "build finished", metadata={"kind": "background"})
        applied = await app._apply_pending_steers(request, "conv-bg2")
        content = applied[0]
        assert "[Background result arrived while you were working]" in content
        assert "stay quiet" in content and "already told the user" in content
    finally:
        await app.shutdown()


async def test_background_result_after_the_last_boundary_is_delivered():
    """Zoe's gap: an unclaimed background result must still reach the user."""
    app = LeoApp(_settings())
    await app.initialize()
    try:
        app._active_turns["conv-late"] = 1
        await app._channel_delivery(
            _terminal_task(), "local", "conv-late",
            _local_delivery("nightly brief: 2 flagged invoices", chat="conv-late"),
        )
        # The turn ends without ever claiming it.
        app._active_turns.clear()
        await app._cancel_pending_steers("conv-late")

        row = await db.fetchone(
            "SELECT role,content FROM messages WHERE conversation_id='conv-late'"
        )
        assert row is not None and row["role"] == "assistant"
        # Same note format as the ordinary local delivery path.
        assert "nightly brief: 2 flagged invoices" in row["content"]
        steer = (await list_steers("conv-late"))[0]
        assert steer["status"] == "released"
    finally:
        await app.shutdown()


async def test_external_target_folds_through_a_forum_topic_conversation():
    app = LeoApp(_settings())
    await app.initialize()
    try:
        await db.execute(
            "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            ("telegram:123:topic:9", "telegram", "123:topic:9",
             "2026-12-14T00:00:00+00:00", "2026-12-14T00:00:00+00:00"),
        )
        app._active_turns["telegram:123:topic:9"] = 1
        result = await app._channel_delivery(
            _terminal_task(), "telegram", "123",
            {
                "status": "completed",
                "delivery_text_override": "monitor: price dropped",
                "delivery_target": {"kind": "chat", "thread_id": "9"},
            },
        )
        assert result == "in-turn:telegram:123:topic:9"
        assert [s["content"] for s in await list_steers("telegram:123:topic:9")] == [
            "monitor: price dropped"
        ]
    finally:
        await app.shutdown()


async def test_redelivery_mid_turn_does_not_queue_the_background_twice():
    app = LeoApp(_settings())
    await app.initialize()
    try:
        app._active_turns["conv-dup"] = 1
        context = _local_delivery("same result", chat="conv-dup")
        first = await app._channel_delivery(_terminal_task(), "local", "conv-dup", context)
        again = await app._channel_delivery(_terminal_task(), "local", "conv-dup", context)
        assert first == again == "in-turn:conv-dup"
        assert len(await list_steers("conv-dup")) == 1
    finally:
        await app.shutdown()

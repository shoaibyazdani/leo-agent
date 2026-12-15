"""Steering and cancellation across concurrent chats (M03, issue #278).

The properties pinned here are the ones a multi-chat agent must never lose:

* one chat's blocked turn does not stop another chat from making progress;
* a plain follow-up sent to the blocked chat joins *that* turn exactly once
  (claimed once by the turn, never applied twice);
* a stop targets only its own conversation;
* a late provider result cannot reopen a stopped turn - it is neither
  persisted as an answer nor re-queued for another attempt.

The real gateway (``GatewayStore`` plus the ASGI API) and the real worker
(``run_worker``'s claim loops) run in-process. The only fake is the provider:
its calls are gated by ``asyncio.Event`` objects, so every assertion is
event-driven. The ``WAIT_SECONDS`` timeouts are failure bounds, not sleeps -
nothing waits on the clock to decide what is true.

Transport-side bookkeeping is real too where it matters: the follow-up join
reads the same ``gateway_outbox`` row a split install writes. Fixtures are
synthetic and local to the per-test SQLite database; no network, no paid model,
no production data or private traces.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from leo import db
from leo.config import ChannelsConfig, ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
from leo.gateway import GatewayStore
from leo.gateway.server import create_api
from leo.gateway.steer import (
    KIND_BACKGROUND,
    KIND_FOLLOWUP,
    STEER_APPLIED,
    STEER_PENDING,
    claim_pending_steers,
    enqueue_steer,
    list_steers,
    steer_kind,
)
from leo.integrations.messaging import NormalizedMessage

MASTER = "master-t0ken"
REPEATS = 20
# Failure bound only: a correct run is event-driven and never reaches this.
WAIT_SECONDS = 30.0


def _settings() -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    settings.channels = ChannelsConfig(default_mode="open")
    return settings


def _msg(text: str, mid: str, conversation_ref: str) -> NormalizedMessage:
    return NormalizedMessage(
        channel="telegram", sender="synthetic", sender_id="u-synthetic",
        conversation_ref=conversation_ref, text=text, message_id=mid,
    )


def _terminal_task():
    from types import SimpleNamespace

    return SimpleNamespace(
        id="task-late", objective="late monitor", status="completed",
        metadata={"schedule_id": "sch-late", "schedule": "late monitor"},
    )


async def _wait(event: asyncio.Event, what: str) -> None:
    """Wait for an event; a timeout is a failed scenario, never a decision."""
    try:
        await asyncio.wait_for(event.wait(), timeout=WAIT_SECONDS)
    except TimeoutError:
        raise AssertionError(f"timed out waiting for {what}") from None


class _ControlledProvider:
    """Fake provider whose calls are controlled per chat.

    Chat A's first call blocks until the test releases it (or cancels it).
    Chat B answers at once, or blocks too when ``block_b`` is set, so a
    cross-conversation stop would be visible as a cancellation of B.
    All hand-offs are events; there is no timing sleep.
    """

    def __init__(self, a_marker: str, *, block_b: bool = False) -> None:
        self.a_marker = a_marker
        self.block_b = block_b
        self.a_entered = asyncio.Event()
        self.release_a = asyncio.Event()
        self.b_entered = asyncio.Event()
        self.release_b = asyncio.Event()
        self.a_calls = 0
        self.b_calls = 0
        self.a_requests: list[list] = []
        self.b_requests: list[list] = []
        self.a_saw_cancel = False
        self.b_saw_cancel = False
        self.late_answer = ""

    def _chat(self, request) -> str:
        marker = self.a_marker
        return "A" if any(marker in str(m.content) for m in request.messages) else "B"

    @staticmethod
    def _response(content: str, **kwargs) -> ModelResponse:
        return ModelResponse(
            content=content, model="fake", provider="fake",
            usage=Usage(estimated=True), **kwargs,
        )

    async def complete(self, request) -> ModelResponse:
        if self._chat(request) == "B":
            self.b_calls += 1
            self.b_requests.append(list(request.messages))
            if self.block_b and self.b_calls == 1:
                self.b_entered.set()
                try:
                    await self.release_b.wait()
                except asyncio.CancelledError:
                    self.b_saw_cancel = True
                    raise
            return self._response(f"B answer {self.b_calls}")

        self.a_calls += 1
        self.a_requests.append(list(request.messages))
        if self.a_calls > 1:
            return self._response("A final answer")
        self.a_entered.set()
        try:
            await self.release_a.wait()
        except asyncio.CancelledError:
            # A provider that ignores the cancellation and answers late: the
            # turn must still end cancelled and discard this response.
            self.a_saw_cancel = True
            self.late_answer = "late answer that must never land"
            return self._response(self.late_answer)
        # A tool round keeps the turn alive past this boundary, which is where
        # a pending steer is claimed.
        return self._response(
            "",
            tool_calls=[{
                "id": "call-1", "name": "calculator",
                "arguments": {"expression": "6*7"},
            }],
        )


def _wire_worker(store: GatewayStore):
    """Point the worker's HTTP client at the real gateway API in-process."""
    from leo.gateway import worker as worker_module

    api = create_api(store, token=MASTER, adapters={})
    transport = httpx.ASGITransport(app=api)
    original = worker_module.GatewayClient

    class _Client(original):
        def __init__(self, base_url, token, client=None):
            super().__init__(
                base_url, token,
                client=httpx.AsyncClient(
                    transport=transport, base_url="http://gateway",
                    headers={"Authorization": f"Bearer {token}"},
                ),
            )

    worker_module.GatewayClient = _Client
    return worker_module, original


def _observe_completions(store: GatewayStore) -> dict[str, asyncio.Event]:
    """Event per admission set after the real gateway marked it complete."""
    done: dict[str, asyncio.Event] = {}
    original = store.complete

    async def complete(admission_id: str) -> None:
        await original(admission_id)
        done.setdefault(admission_id, asyncio.Event()).set()

    store.complete = complete  # type: ignore[method-assign]
    return done


async def _settle_transport_drain(app: LeoApp) -> None:
    """Stop the app's outbox drain for this test.

    The drain is not the consumer under test, and leaving it running would let
    it claim a transport row while the test is still arranging state. Its own
    row lifecycle is covered by tests/test_followup_steer.py.
    """
    task = app._gateway_task
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    app._gateway_task = None


async def _ensure_conversation(conversation_id: str, subject: str) -> None:
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) VALUES(?,?,?,?,?)",
        (conversation_id, "telegram", subject, "2026-01-01T00:00:00+00:00",
         "2026-01-01T00:00:00+00:00"),
    )


async def _admit_pair(
    store: GatewayStore, app: LeoApp, index: int, *, transport_row: bool,
):
    """Two chats on the real queue, plus (optionally) A's transport row.

    A real gateway outbox row in ``processing`` is exactly what makes a plain
    follow-up join the running turn, so the steering test stages one. The stop
    test needs no transport row: it asserts the worker/turn stop contract.
    """
    subject_a, subject_b = f"A-{index}", f"B-{index}"
    text_a, text_b = f"A-{index}: start the long task", f"B-{index}: quick question"
    conv_b = f"conv-b-{index}"

    if transport_row:
        first = await app.gateway.receive(_msg(text_a, f"transport-a-{index}", subject_a))
        conv_a = str(first["conversation_id"])
        await db.execute(
            "UPDATE gateway_outbox SET status='processing' WHERE id=?", (first["outbox_id"],)
        )
    else:
        conv_a = f"conv-a-{index}"
        await _ensure_conversation(conv_a, subject_a)
    await _ensure_conversation(conv_b, subject_b)
    await store.save_route("telegram", subject_a, conv_a)
    await store.save_route("telegram", subject_b, conv_b)

    a_id, _ = await store.admit(channel="telegram", subject=subject_a, payload={
        "text": text_a, "message_id": f"turn-a-{index}", "sender_id": "u-synthetic",
    })
    b_id, _ = await store.admit(channel="telegram", subject=subject_b, payload={
        "text": text_b, "message_id": f"turn-b-{index}", "sender_id": "u-synthetic",
    })
    return conv_a, conv_b, a_id, b_id


def _steer_occurrences(requests: list[list], text: str) -> list[int]:
    """Per model request, how many steer messages carry ``text``."""
    counts = []
    for request in requests:
        counts.append(sum(
            1 for message in request
            if getattr(message, "name", None) == "operator_steer"
            and text in str(message.content)
        ))
    return counts


@pytest.mark.parametrize("iteration", range(REPEATS))
async def test_followup_joins_the_blocked_chat_once_while_another_chat_progresses(
    iteration: int,
) -> None:
    app = LeoApp(_settings())
    await app.initialize()
    await _settle_transport_drain(app)
    store = GatewayStore()
    done = _observe_completions(store)
    worker_module, original = _wire_worker(store)
    provider = _ControlledProvider(f"A-{iteration}:")
    app.router = provider
    worker_task = None
    try:
        conv_a, conv_b, a_id, b_id = await _admit_pair(
            store, app, iteration, transport_row=True
        )
        for admission_id in (a_id, b_id):
            done.setdefault(admission_id, asyncio.Event())
        worker_task = asyncio.create_task(worker_module.run_worker(
            "http://gateway", token=MASTER, brain=app, wait_seconds=0.0,
            once=True, concurrency=2, lease_seconds=30,
        ))

        await _wait(provider.a_entered, "chat A's first model call")
        # B finishes its whole turn (gateway completion included) while A is
        # still blocked in its own model call.
        await _wait(done[b_id], "chat B's turn to complete")
        assert not done[a_id].is_set(), "A settled while it was supposed to be blocked"
        assert provider.a_calls == 1 and provider.b_calls == 1

        followup = f"follow-up-{iteration}: use the other repo"
        joined = await app.gateway.receive(
            _msg(followup, f"transport-follow-{iteration}", f"A-{iteration}")
        )
        assert joined.get("joined_turn") is True
        queued = await list_steers(conv_a)
        assert [row["content"] for row in queued] == [followup]
        assert steer_kind(queued[0]) == KIND_FOLLOWUP

        provider.release_a.set()
        answered = await asyncio.wait_for(worker_task, timeout=WAIT_SECONDS)
        assert answered == 2

        # The steer reached the model exactly once: never on the blocked call,
        # once on the boundary after it - and never duplicated in one request.
        assert provider.a_calls == 2, provider.a_calls
        assert _steer_occurrences(provider.a_requests, followup) == [0, 1]
        # The follow-up joined A only: B's prompts never carried it.
        assert all(
            followup not in str(message.content)
            for request in provider.b_requests
            for message in request
        )

        applied = await db.fetchone(
            "SELECT status, applied_at FROM turn_steers WHERE conversation_id=?",
            (conv_a,),
        )
        assert applied["status"] == STEER_APPLIED and applied["applied_at"]
        assert await claim_pending_steers(conv_a) == [], "a steer was left claimable"

        parked = await db.fetchone(
            "SELECT status FROM gateway_outbox WHERE id=?", (joined["outbox_id"],)
        )
        assert parked["status"] == "processed", "the joined row could run a second turn"
        assert (await store.admission(a_id))["status"] == "done"
        assert (await store.admission(b_id))["status"] == "done"
    finally:
        if worker_task is not None and not worker_task.done():
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        worker_module.GatewayClient = original
        await app.shutdown()


@pytest.mark.parametrize("iteration", range(REPEATS))
async def test_stop_cancels_only_its_chat_and_a_late_result_cannot_reopen_it(
    iteration: int,
) -> None:
    app = LeoApp(_settings())
    await app.initialize()
    await _settle_transport_drain(app)
    store = GatewayStore()
    done = _observe_completions(store)
    worker_module, original = _wire_worker(store)
    # Both chats are live at the stop: B is blocked in its own model call, so
    # a stop that leaked across conversations would cancel B too.
    provider = _ControlledProvider(f"A-{iteration}:", block_b=True)
    app.router = provider
    worker_task = None
    try:
        conv_a, conv_b, a_id, b_id = await _admit_pair(
            store, app, iteration, transport_row=False
        )
        for admission_id in (a_id, b_id):
            done.setdefault(admission_id, asyncio.Event())
        worker_task = asyncio.create_task(worker_module.run_worker(
            "http://gateway", token=MASTER, brain=app, wait_seconds=0.0,
            once=True, concurrency=2, lease_seconds=30,
        ))

        await _wait(provider.a_entered, "chat A's first model call")
        await _wait(provider.b_entered, "chat B's first model call")
        assert not done[a_id].is_set() and not done[b_id].is_set()

        # A steer queued while A is blocked: the stop must end the run without
        # applying it, and without cancelling the user's message (background
        # results survive a turn end by design).
        steer_id = await enqueue_steer(
            conv_a, "background result while blocked", metadata={"kind": KIND_BACKGROUND}
        )

        await app.request_turn_stop(conv_a, requested_by="test:stop")
        await _wait(done[a_id], "chat A's stopped turn to settle")
        assert not done[b_id].is_set(), "chat B settled when only chat A was stopped"
        assert provider.b_saw_cancel is False

        provider.release_b.set()
        await _wait(done[b_id], "chat B's turn after A's stop")
        answered = await asyncio.wait_for(worker_task, timeout=WAIT_SECONDS)
        assert answered == 2

        # The stop reached A only: B's call was never cancelled.
        assert provider.a_calls == 1 and provider.b_calls == 1
        assert provider.a_saw_cancel is True
        assert provider.b_saw_cancel is False
        assert provider.late_answer

        # The late answer was discarded: the persisted row is the stop notice,
        # not the provider's late result.
        rows = await db.fetchall(
            "SELECT content FROM messages WHERE conversation_id=? AND role='assistant'",
            (conv_a,),
        )
        assert [row["content"] for row in rows] == ["⏹ Stopped at your request."]
        assert all(provider.late_answer not in row["content"] for row in rows)

        # Terminal and attempted once: nothing requeued the stopped work.
        queue_a = await db.fetchone(
            "SELECT status, attempts FROM gateway_queue WHERE admission_id=?", (a_id,)
        )
        assert queue_a["status"] == "done" and queue_a["attempts"] == 1
        assert (await store.admission(b_id))["status"] == "done"
        for conversation in (conv_a, conv_b):
            assert await db.fetchone(
                "SELECT 1 FROM turn_cancels WHERE conversation_id=?", (conversation,)
            ) is None, f"a stop request leaked for {conversation}"

        pending = await db.fetchone(
            "SELECT status FROM turn_steers WHERE id=?", (steer_id,)
        )
        assert pending["status"] == STEER_PENDING

        # A late background result after the stop is an ordinary note for the
        # next turn - it never folds into (or restarts) the cancelled one.
        late = await app._channel_delivery(
            _terminal_task(), "local", conv_a,
            {"status": "completed", "delivery_text_override": "late monitor result",
             "delivery_target": {"kind": "local", "chat_id": conv_a}},
        )
        assert str(late).startswith("local:note:")
        assert len(await list_steers(conv_a)) == 1, "the late result added a steer"
        assert provider.a_calls == 1, "the late result restarted chat A"
    finally:
        if worker_task is not None and not worker_task.done():
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        worker_module.GatewayClient = original
        await app.shutdown()

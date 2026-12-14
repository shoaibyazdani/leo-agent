"""Inbound dedupe: one platform update is one message row and one turn.

The identity is the platform's own message id plus the chat it arrived in,
claimed atomically in ``inbound_updates`` before anything is written. These
tests deliver the same Telegram/WhatsApp update twice - sequentially and
concurrently, over webhook and poll - and assert a single row and a single
execution, while two genuinely distinct updates that share their text still
both run.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from leo import db
from leo.config import ChannelsConfig
from leo.contracts import Decision, RiskLevel
from leo.events import EventBus
from leo.gateway import GatewayStore
from leo.integrations.admission import ChannelAdmission
from leo.integrations.gateway import Gateway
from leo.integrations.messaging import (
    NormalizedMessage,
    TelegramAdapter,
    WhatsAppAdapter,
)


class AllowAll:
    async def authorize(self, actor, action, resource=None, risk=None, **context):
        return Decision(allowed=True, reason="test", risk=risk or RiskLevel.LOW)


def make_gateway(*, adapters=None, webhook_replay_window: float = 0) -> Gateway:
    # Replay-window dedupe is a second, body-hash layer; these tests pin the
    # durable platform identity, so the window is disabled unless a test says
    # otherwise.
    return Gateway(
        adapters or {},
        events=EventBus(persist=True),
        permissions=AllowAll(),
        admission=ChannelAdmission(ChannelsConfig(default_mode="open")),
        webhook_replay_window=webhook_replay_window,
    )


def msg(**overrides) -> NormalizedMessage:
    values = {
        "channel": "telegram", "sender": "alice", "sender_id": "u1",
        "conversation_ref": "chat-1", "text": "hello", "message_id": "m-1",
    }
    values.update(overrides)
    return NormalizedMessage(**values)


async def count_rows() -> int:
    return len(await db.fetchall("SELECT id FROM messages"))


async def run_outbox(gateway: Gateway) -> int:
    """Drain the durable outbox and return how many turns actually ran."""
    ran: list[dict] = []

    async def handler(payload: dict) -> dict:
        ran.append(payload)
        return {"success": True}

    gateway.set_reply_handler(handler)
    await gateway.drain_outbox()
    return len(ran)


TELEGRAM_UPDATE = {
    "update_id": 100,
    "message": {
        "message_id": 42,
        "date": 1_700_000_000,
        "from": {"id": 7, "username": "alice"},
        "chat": {"id": -10055},
        "text": "/usage",
    },
}

WHATSAPP_PAYLOAD = {
    "object": "whatsapp_business_account",
    "entry": [{
        "id": "WABA",
        "changes": [{
            "field": "messages",
            "value": {
                "contacts": [{"wa_id": "15551234567", "name": "Alice"}],
                "messages": [{
                    "id": "wamid.ABC123",
                    "from": "15551234567",
                    "timestamp": "1700000000",
                    "type": "text",
                    "text": {"body": "hello"},
                }],
                "metadata": {"phone_number_id": "1"},
            },
        }],
    }],
}


def telegram_adapter(update: dict = TELEGRAM_UPDATE) -> TelegramAdapter:
    """A real Telegram adapter whose HTTP calls return one fixed update."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": [update]})

    return TelegramAdapter(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        require_verification=False,
    )


# ---------------------------------------------------------------- gateway core


async def test_same_update_twice_is_one_row_and_one_execution():
    gateway = make_gateway()
    first = await gateway.receive(msg())
    second = await gateway.receive(msg())
    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert second["message_id"] == first["message_id"]
    assert await count_rows() == 1
    assert await run_outbox(gateway) == 1


async def test_concurrent_deliveries_of_one_update_run_once():
    gateway = make_gateway()
    results = await asyncio.gather(*[gateway.receive(msg()) for _ in range(8)])
    assert sum(1 for item in results if not item["duplicate"]) == 1
    assert await count_rows() == 1
    assert await run_outbox(gateway) == 1


async def test_two_distinct_updates_with_the_same_text_both_run():
    gateway = make_gateway()
    first = await gateway.receive(msg(message_id="m-1", text="same words"))
    second = await gateway.receive(msg(message_id="m-2", text="same words"))
    assert first["duplicate"] is False and second["duplicate"] is False
    assert await count_rows() == 2
    assert await run_outbox(gateway) == 2


async def test_same_message_id_in_two_chats_is_not_a_duplicate():
    """Telegram message ids are per chat; chat is part of the identity."""
    gateway = make_gateway()
    first = await gateway.receive(msg(message_id="5", conversation_ref="chat-a"))
    second = await gateway.receive(msg(message_id="5", conversation_ref="chat-b"))
    assert first["duplicate"] is False and second["duplicate"] is False
    assert await count_rows() == 2


async def test_identity_survives_a_restart_without_in_memory_state():
    first = make_gateway()
    await first.receive(msg())
    # A new Gateway has no memory of the first delivery; the SQLite row is the
    # only thing that can suppress the redelivery.
    restarted = make_gateway()
    duplicate = await restarted.receive(msg())
    assert duplicate["duplicate"] is True
    assert await count_rows() == 1


# -------------------------------------------------------- Telegram: poll/webhook


async def test_telegram_poll_redelivery_runs_once(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    adapter = telegram_adapter()
    gateway = make_gateway(adapters={"telegram": adapter})
    await gateway.poll("telegram")
    await gateway.poll("telegram")  # the same update again (cursor not confirmed)
    assert await count_rows() == 1
    assert await run_outbox(gateway) == 1


async def test_telegram_webhook_redelivery_runs_once():
    adapter = telegram_adapter()
    gateway = make_gateway(adapters={"telegram": adapter})
    payload = {"update_id": 100, "message": TELEGRAM_UPDATE["message"]}
    await gateway.receive_webhook("telegram", payload, {})
    await gateway.receive_webhook("telegram", payload, {})
    assert await count_rows() == 1
    assert await run_outbox(gateway) == 1


async def test_telegram_poll_and_webhook_are_the_same_update(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    adapter = telegram_adapter()
    gateway = make_gateway(adapters={"telegram": adapter})
    await gateway.poll("telegram")
    await gateway.receive_webhook(
        "telegram", {"update_id": 100, "message": TELEGRAM_UPDATE["message"]}, {}
    )
    assert await count_rows() == 1
    assert await run_outbox(gateway) == 1


async def test_telegram_webhook_body_replay_is_refused_inside_the_window():
    from leo.integrations.gateway import GatewayReplayError

    adapter = telegram_adapter()
    gateway = make_gateway(adapters={"telegram": adapter}, webhook_replay_window=300)
    payload = {"update_id": 100, "message": TELEGRAM_UPDATE["message"]}
    await gateway.receive_webhook("telegram", payload, {})
    with pytest.raises(GatewayReplayError):
        await gateway.receive_webhook("telegram", payload, {})
    assert await count_rows() == 1


# ------------------------------------------------------- WhatsApp normalization


async def test_whatsapp_webhook_redelivery_runs_once():
    adapter = WhatsAppAdapter(require_verification=False)
    gateway = make_gateway(adapters={"whatsapp": adapter})
    await gateway.receive_webhook("whatsapp", WHATSAPP_PAYLOAD, {})
    await gateway.receive_webhook("whatsapp", WHATSAPP_PAYLOAD, {})
    assert await count_rows() == 1
    assert await run_outbox(gateway) == 1


async def test_whatsapp_distinct_messages_with_same_text_both_run():
    adapter = WhatsAppAdapter(require_verification=False)
    gateway = make_gateway(adapters={"whatsapp": adapter})
    await gateway.receive_webhook("whatsapp", WHATSAPP_PAYLOAD, {})
    changed = {
        **WHATSAPP_PAYLOAD,
        "entry": [{
            **WHATSAPP_PAYLOAD["entry"][0],
            "changes": [{
                **WHATSAPP_PAYLOAD["entry"][0]["changes"][0],
                "value": {
                    **WHATSAPP_PAYLOAD["entry"][0]["changes"][0]["value"],
                    "messages": [{
                        **WHATSAPP_PAYLOAD["entry"][0]["changes"][0]["value"]["messages"][0],
                        "id": "wamid.DEF456",
                    }],
                },
            }],
        }],
    }
    await gateway.receive_webhook("whatsapp", changed, {})
    assert await count_rows() == 2
    assert await run_outbox(gateway) == 2


# --------------------------------------------------------- split gateway queue


def admission_payload(text: str = "hello", mid: str = "1", **extra) -> dict:
    return {"text": text, "message_id": mid, "sender_id": "100000001",
            "conversation_ref": "100000001", **extra}


async def test_split_gateway_admits_one_platform_update_once():
    store = GatewayStore()
    first, created = await store.admit(
        channel="telegram", subject="100000001", request_id="1",
        payload=admission_payload(attachments=["a1"]),
    )
    # Same platform id, different derived payload (attachment id, transcript).
    second, created_again = await store.admit(
        channel="telegram", subject="100000001", request_id="1",
        payload=admission_payload(attachments=["a2"]),
    )
    assert created is True
    assert created_again is False
    assert second == first
    assert (await store.stats())["queue"] == {"queued": 1}


async def test_split_gateway_admits_distinct_updates_with_same_text():
    store = GatewayStore()
    first, created = await store.admit(
        channel="telegram", subject="100000001", request_id="1",
        payload=admission_payload(mid="1"),
    )
    second, created_again = await store.admit(
        channel="telegram", subject="100000001", request_id="2",
        payload=admission_payload(mid="2"),
    )
    assert created is True and created_again is True
    assert second != first
    assert (await store.stats())["queue"] == {"queued": 2}


async def test_split_gateway_concurrent_admission_of_one_update():
    store = GatewayStore()
    payload = admission_payload()
    results = await asyncio.gather(*[
        store.admit(channel="telegram", subject="100000001", request_id="1", payload=payload)
        for _ in range(6)
    ])
    assert len({admission_id for admission_id, _ in results}) == 1
    assert sum(1 for _, created in results if created) == 1
    assert (await store.stats())["queue"] == {"queued": 1}


# ------------------------------------------------------ one identity, all paths


async def test_claim_helper_is_durable_across_calls():
    from leo.integrations import inbound

    ident = inbound.identity(
        channel="whatsapp_web", message_id="ABC", chat_id="15551234567@s.whatsapp.net",
    )
    assert await inbound.claim_once(ident) is True
    assert await inbound.claim_once(ident) is False


async def test_split_admission_and_gateway_share_one_identity():
    """The split queue and the single-process gateway cannot both run it."""
    store = GatewayStore()
    admission_id, created = await store.admit(
        channel="telegram", subject="chat-1", request_id="m-1",
        payload={"message_id": "m-1", "conversation_ref": "chat-1",
                 "sender_id": "u1", "text": "hello"},
    )
    assert created is True

    gateway = make_gateway()
    duplicate = await gateway.receive(
        msg(message_id="m-1", conversation_ref="chat-1")
    )
    assert duplicate["duplicate"] is True
    assert await count_rows() == 0  # the admission owns the only turn


async def test_gateway_first_blocks_a_second_split_admission():
    gateway = make_gateway()
    await gateway.receive(msg(message_id="m-1", conversation_ref="chat-1"))

    store = GatewayStore()
    admission_id, created = await store.admit(
        channel="telegram", subject="chat-1", request_id="m-1",
        payload={"message_id": "m-1", "conversation_ref": "chat-1",
                 "sender_id": "u1", "text": "hello"},
    )
    assert created is False and admission_id is None
    assert (await store.stats())["queue"] == {}


# ---------------------------------------------- WhatsApp Web claim lifecycle


async def test_failed_whatsapp_web_claim_is_retried_and_then_settles():
    """A failure after the claim must not lose the message.

    The Web loop has no durable outbox behind it: it claims, runs, then settles.
    A failed run is released so the bridge's redelivery can run it again, and a
    successful run makes the next redelivery a duplicate.
    """
    from leo.integrations import inbound

    ident = inbound.identity(
        channel="whatsapp_web", message_id="W1", chat_id="15551234567@s.whatsapp.net",
    )
    assert await inbound.claim_for_processing(ident) is True
    # A copy arriving while the turn is still running is a duplicate.
    assert await inbound.claim_for_processing(ident) is False
    await inbound.settle_once(ident, ok=False)  # the turn failed
    # The redelivery runs it...
    assert await inbound.claim_for_processing(ident) is True
    await inbound.settle_once(ident, ok=True)  # ...and succeeded
    # ...exactly once: nothing runs it again.
    assert await inbound.claim_for_processing(ident) is False


async def test_a_crashed_whatsapp_web_claim_is_taken_over_after_the_stale_window():
    from leo.integrations import inbound

    ident = inbound.identity(channel="whatsapp_web", message_id="W2", chat_id="chat")
    assert await inbound.claim_for_processing(ident, stale_after=3600) is True
    assert await inbound.claim_for_processing(ident, stale_after=3600) is False
    # Backdate the claim as if the process died before settling it.
    await db.execute(
        "UPDATE inbound_updates SET updated_at=? WHERE channel=? AND chat_id=? AND message_id=?",
        ("2000-01-01T00:00:00+00:00", *ident.as_key()),
    )
    assert await inbound.claim_for_processing(ident, stale_after=3600) is True


async def test_whatsapp_bridge_never_forwards_an_id_less_message():
    """The id-less content fallback cannot apply to the Web loop.

    The bridge manager validates every message before it reaches the runner: an
    empty id is dropped, so a link message always carries its platform id.
    """
    from leo.integrations.whatsapp_bridge.manager import WhatsAppBridgeManager

    base = {
        "id": "ABCDEF123",
        "chat": "15551234567@s.whatsapp.net",
        "sender": "15551234567@s.whatsapp.net",
        "text": "hello",
        "timestamp": 1_700_000_000,
        "is_group": False,
    }
    assert WhatsAppBridgeManager._public_message(base)["id"] == "ABCDEF123"
    assert WhatsAppBridgeManager._public_message({**base, "id": ""}) is None


async def test_whatsapp_transport_identities_are_distinct_by_design():
    """Cloud webhook and the Web loop are different transports, not copies.

    They use different channel names, derive the chat differently (bare phone
    id vs full JID) and - decisively - carry ids from different namespaces
    (Meta ``wamid.`` vs the Baileys stanza key). No id-based key can unify them;
    each path dedupes its own redeliveries, and running both on one number is
    unsupported. This test pins the reason so a future "fix" cannot silently
    start dropping real messages.
    """
    from leo.integrations import inbound

    cloud = inbound.identity(
        channel="whatsapp", message_id="wamid.ABC", chat_id="15551234567",
    )
    web = inbound.identity(
        channel="whatsapp_web", message_id="ABCDEF123",
        chat_id="15551234567@s.whatsapp.net",
    )
    assert cloud.channel != web.channel
    assert cloud.chat_id != web.chat_id
    assert cloud.message_id != web.message_id
    # Each is stable for its own transport's redelivery.
    assert inbound.identity(
        channel="whatsapp", message_id="wamid.ABC", chat_id="15551234567",
    ) == cloud
    assert inbound.identity(
        channel="whatsapp_web", message_id="ABCDEF123",
        chat_id="15551234567@s.whatsapp.net",
    ) == web


# ------------------------------------------------------- id-less fallback


async def test_id_less_update_uses_content_identity():
    """No platform id: an exact repeat is a redelivery, different text is not.

    This is the documented trade-off - without an id a genuine repeat and a
    retry are indistinguishable, so the safe choice is to drop the repeat.
    Every shipped adapter supplies an id.
    """
    gateway = make_gateway()
    first = await gateway.receive(msg(message_id=None, text="same words"))
    second = await gateway.receive(msg(message_id=None, text="same words"))
    third = await gateway.receive(msg(message_id=None, text="different words"))
    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert third["duplicate"] is False
    assert await count_rows() == 2


async def test_split_gateway_concurrent_id_less_admissions_do_not_raise():
    store = GatewayStore()
    payload = {"text": "hello", "sender_id": "1", "conversation_ref": "1"}
    results = await asyncio.gather(*[
        store.admit(channel="telegram", subject="1", payload=payload)
        for _ in range(6)
    ])
    assert len({admission_id for admission_id, _ in results}) == 1
    assert sum(1 for _, created in results if created) == 1


# ----------------------------------------------------------- Telegram edits


async def test_telegram_edit_is_a_distinct_update():
    """edited_message keeps the original message id but is new content.

    A second edit of the same message has the same message id again; edit_date
    is the discriminator that keeps it distinct, and a redelivery of that
    second edit is still a duplicate.
    """
    adapter = telegram_adapter()
    gateway = make_gateway(adapters={"telegram": adapter})
    original = {"update_id": 100, "message": TELEGRAM_UPDATE["message"]}
    edited = {
        "update_id": 101,
        "edited_message": {
            **TELEGRAM_UPDATE["message"], "text": "/usage now", "edit_date": 1_700_000_100,
        },
    }
    edited_again = {
        "update_id": 102,
        "edited_message": {
            **TELEGRAM_UPDATE["message"], "text": "/usage again", "edit_date": 1_700_000_200,
        },
    }
    await gateway.receive_webhook("telegram", original, {})
    await gateway.receive_webhook("telegram", edited, {})
    await gateway.receive_webhook("telegram", edited_again, {})
    assert await count_rows() == 3
    # Redelivering either edit is still one update each.
    await gateway.receive_webhook("telegram", edited_again, {})
    await gateway.receive_webhook("telegram", edited, {})
    assert await count_rows() == 3
    assert await run_outbox(gateway) == 3

"""A single-process server must actually deliver the card it marks as shown.

``present_schedule_card`` records ``shown_at`` only for a card a human could
have seen. The split-worker deployment supplies a transport presenter over the
gateway RPC; a single-process ``leo serve`` owns the adapters itself, so the
same presenter has to be registered for its inbound turns. Without it the
buttonless notifier copy was the only delivery while the row claimed the card
had been presented on Telegram.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from leo import db
from leo.config import Settings
from leo.core import LeoApp
from leo.security.approval_cards import current_card_presenter, presenting_cards_via
from leo.security.permissions import PermissionManagerImpl


class _KeyboardAdapter:
    """A capable Telegram-shaped sender that records the keyboard it got."""

    channel = "telegram"
    supports_threaded_text = True

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    async def send(
        self, target: str, text: str, *, reply_markup=None,
        thread_id: str | None = None, plain_text: bool = False,
    ) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("telegram is down")
        self.calls.append({
            "target": target, "text": text, "reply_markup": reply_markup,
            "thread_id": thread_id, "plain_text": plain_text,
        })
        return {"channel": self.channel, "target": target, "success": True, "message_id": "1"}


class _SendOnlyAdapter:
    """A channel whose send() predates inline keyboards."""

    channel = "telegram"

    async def send(self, target: str, text: str) -> dict[str, Any]:
        return {"success": True, "message_id": "1"}


def _shim(adapter: Any, permissions: Any) -> SimpleNamespace:
    return SimpleNamespace(
        gateway=SimpleNamespace(adapters={"telegram": adapter}),
        permissions=permissions,
    )


async def _card(permissions: PermissionManagerImpl) -> Any:
    return await permissions.create_schedule_card(
        kind="schedule_create",
        body='Schedule "Water": drink water.',
        proposal_digest="in-process-digest",
        requested_by="525083981",
        origin="telegram",
        origin_target="42",
        origin_thread_id="7",
        present_on_origin=True,
    )


async def test_in_process_presentation_sends_the_keyboard_and_marks_shown() -> None:
    permissions = PermissionManagerImpl(Settings())
    card = await _card(permissions)
    adapter = _KeyboardAdapter()
    present = LeoApp._in_process_card_presenter(_shim(adapter, permissions), "telegram", "42")
    assert present is not None

    with presenting_cards_via(present):
        await permissions.present_schedule_card(card.approval_id, surface="telegram")

    assert len(adapter.calls) == 1
    call = adapter.calls[0]
    assert call["target"] == "42"
    assert card.body in call["text"]
    assert call["reply_markup"]["inline_keyboard"], "the decision buttons must be sent"
    assert call["thread_id"] == "7"
    assert call["plain_text"] is True
    row = await db.fetchone(
        "SELECT shown_at, presented_surface FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["shown_at"] and row["presented_surface"] == "telegram"


async def test_a_failed_send_never_marks_the_card_shown() -> None:
    permissions = PermissionManagerImpl(Settings())
    card = await _card(permissions)
    adapter = _KeyboardAdapter(fail=True)
    present = LeoApp._in_process_card_presenter(_shim(adapter, permissions), "telegram", "42")
    assert present is not None

    with presenting_cards_via(present):
        with pytest.raises(PermissionError, match="not delivered"):
            await permissions.present_schedule_card(card.approval_id, surface="telegram")

    row = await db.fetchone(
        "SELECT shown_at, presented_surface FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["shown_at"] is None and row["presented_surface"] is None


def test_a_channel_that_cannot_carry_a_keyboard_gets_no_presenter() -> None:
    permissions = PermissionManagerImpl(Settings())
    assert LeoApp._in_process_card_presenter(
        _shim(_SendOnlyAdapter(), permissions), "telegram", "42"
    ) is None


def test_an_incapable_surface_gets_no_presenter() -> None:
    permissions = PermissionManagerImpl(Settings())
    assert LeoApp._in_process_card_presenter(
        _shim(_KeyboardAdapter(), permissions), "whatsapp_web", "42"
    ) is None


@pytest.mark.asyncio
async def test_gateway_reply_scopes_the_presenter_to_the_turn(monkeypatch) -> None:
    """The presenter must be visible inside the turn, and only there."""
    from leo.config import ChannelsConfig, ModelConfig, ModelProviderConfig

    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    settings.channels = ChannelsConfig(default_mode="open")
    app = LeoApp(settings)
    await app.initialize()
    app.gateway.adapters["telegram"] = _KeyboardAdapter()
    seen: list[Any] = []

    async def fake_ask(*_args, **_kwargs):
        seen.append(current_card_presenter())
        return {"content": "ok", "status": "completed", "conversation_id": "conv-1"}

    app.ask = fake_ask  # type: ignore[method-assign]
    try:
        await app._gateway_reply({
            "channel": "telegram", "reply_target": "42", "subject": "42",
            "text": "schedule this", "conversation_id": "conv-1",
        })
    finally:
        await app.shutdown()

    assert len(seen) == 1 and seen[0] is not None
    assert current_card_presenter() is None, "the presenter must not leak past the turn"

"""Schedule card taps: kind-preserving payloads, sender allowlist, threads.

A schedule tap is still authorized by the immutable sender id. The callback
carries a choice and a locator only; the digest comes from the durable row and
is re-checked by the manager. The terminal rewrite keeps the schedule kind and
the literal full body.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo import db
from leo.config import ChannelsConfig, Settings
from leo.gateway.callbacks import handle_tap, resolve_tap_id
from leo.security.approval_buttons import (
    build_callback_data,
    build_resolution_ref,
    build_schedule_keyboard,
    parse_callback_data,
)
from leo.security.approval_cards import (
    KIND_SCHEDULE_CREATE,
    KIND_SCHEDULE_EDIT,
    ScheduleJob,
    ScheduleResolution,
)
from leo.security.permissions import PermissionManagerImpl

OWNER = "100000001"
STRANGER = "999999999"
BODY = (
    'Schedule "Water" (every day at 8am, first run Wed Nov 25 08:00 UTC): '
    "Drink water.; results go to local history only"
)


class FakeAdapter:
    channel = "telegram"

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.edits: list[tuple[str, str, str, dict]] = []

    def set_callback_sink(self, sink) -> None:
        self.sink = sink

    async def answer_callback_query(self, callback_id: str, text: str = "") -> bool:
        self.answers.append(str(text))
        return True

    async def edit_message_text(self, target, message_id, text, reply_markup=None) -> bool:
        self.edits.append((str(target), str(message_id), str(text), dict(reply_markup or {})))
        return True


@pytest.fixture
async def env():
    settings = Settings()
    settings.security.high_risk_requires_approval = True
    # The operator identity is what makes a schedule card decidable at all:
    # the requester (or the operator) taps, never the whole channel allowlist.
    settings.security.notify.enabled = True
    settings.security.notify.channel = "telegram"
    settings.security.notify.target = OWNER
    settings.channels = ChannelsConfig(
        policies={"telegram": {"mode": "allowlist", "allow": [OWNER]}}
    )
    permissions = PermissionManagerImpl(settings)
    adapter = FakeAdapter()
    return SimpleNamespace(
        settings=settings, permissions=permissions, adapter=adapter,
        adapters={"telegram": adapter},
    )


async def _card(
    env, *, kind: str = KIND_SCHEDULE_CREATE, digest: str = "tap-digest",
    present: bool = True, requested_by: str = "chat:web",
    origin_target: str | None = None, origin_thread_id: str | None = None,
):
    body = BODY if kind == KIND_SCHEDULE_CREATE else (
        'Change "Water": prompt: water -> tea.'
    )
    card = await env.permissions.create_schedule_card(
        kind=kind,
        body=body,
        proposal_digest=digest,
        requested_by=requested_by,
        conversation_id="conv-a",
        origin_target=origin_target,
        origin_thread_id=origin_thread_id,
    )
    if present:
        await env.permissions.present_schedule_card(
            card.approval_id, surface="telegram"
        )
    return card


def _tap(card, choice: str, *, sender: str = OWNER, thread_id: str = "77") -> dict:
    kind = "schedule_edit" if card.kind == KIND_SCHEDULE_EDIT else "schedule"
    return {
        "callback_id": "cb-1",
        "data": build_callback_data(kind, choice, card.approval_id),
        "sender_id": sender,
        "chat_id": OWNER,
        "message_id": "71",
        "thread_id": thread_id,
    }


def test_schedule_keyboard_round_trips_every_frozen_choice() -> None:
    keyboard = build_schedule_keyboard(
        "apr_1",
        approval_kind="schedule",
        choices=["once", "session", "always", "deny"],
        choice_labels=["Allow", "Allow for this chat", "Always allow new jobs", "Deny"],
    )
    buttons = [button for row in keyboard["inline_keyboard"] for button in row]
    assert [button["text"] for button in buttons] == [
        "Allow", "Allow for this chat", "Always allow new jobs", "Deny"
    ]
    parsed = [parse_callback_data(button["callback_data"]) for button in buttons]
    assert [item["decision"] for item in parsed] == [
        "once", "session", "always", "deny"
    ]
    assert {item["approval_kind"] for item in parsed} == {"schedule"}

    edit = build_schedule_keyboard(
        "apr_2", approval_kind="schedule_edit", choices=["once", "deny"],
    )
    parsed_edit = [
        parse_callback_data(button["callback_data"])
        for row in edit["inline_keyboard"] for button in row
    ]
    assert [item["decision"] for item in parsed_edit] == ["once", "deny"]
    assert {item["approval_kind"] for item in parsed_edit} == {"schedule_edit"}


async def test_schedule_tap_resolves_the_choice_and_preserves_the_thread(env) -> None:
    card = await _card(env)

    result = await handle_tap(
        "telegram", _tap(card, "session"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters,
        allowed=[OWNER],
    )

    assert result["ok"] is True
    assert result["choice"] == "session"
    assert result["grant_id"]
    assert result["thread_id"] == "77"
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["status"] == "approved"
    grants = await db.fetchall(
        "SELECT principal, subject_type, subject_id FROM approval_grants"
    )
    assert [dict(item) for item in grants] == [{
        "principal": "chat:web",
        "subject_type": "conversation",
        "subject_id": "conv-a",
    }]
    # The terminal rewrite keeps the card kind and the literal full body.
    assert env.adapter.edits
    text = env.adapter.edits[-1][2]
    assert 'Schedule "Water"' in text
    assert "Drink water." in text
    assert "✅ approved" in text
    assert "🔐 Approval" not in text, "a schedule card is not a generic tool approval"


async def test_schedule_edit_tap_preserves_kind_and_creates_no_grant(env) -> None:
    card = await _card(env, kind=KIND_SCHEDULE_EDIT, digest="edit-tap")

    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )

    assert result["ok"] is True and result["choice"] == "once"
    assert await db.fetchall("SELECT id FROM approval_grants") == []
    text = env.adapter.edits[-1][2]
    assert 'Change "Water": prompt: water -> tea.' in text
    assert "🔐 Approval" not in text


async def test_a_stranger_cannot_tap_a_schedule_card(env) -> None:
    card = await _card(env)

    result = await handle_tap(
        "telegram", _tap(card, "once", sender=STRANGER), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters,
    )

    assert result["ok"] is False and result["reason"] == "not authorized"
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["status"] == "pending"
    assert env.adapter.edits == []


async def test_a_member_who_did_not_ask_cannot_tap_even_if_allowlisted(env) -> None:
    """A channel allowlist is membership, not consent to someone else's job."""
    card = await _card(env, requested_by=OWNER, origin_target=OWNER)

    result = await handle_tap(
        "telegram", _tap(card, "once", sender=STRANGER), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters,
        allowed=[OWNER, STRANGER],
    )

    assert result["ok"] is False
    assert result["reason"] == "Only the person who asked for this job can decide it"
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["status"] == "pending"


async def test_a_legacy_row_without_an_address_is_operator_only(env) -> None:
    """A targetless card can be decided by the operator, never by a chat holder."""
    card = await _card(env, requested_by=STRANGER)

    result = await handle_tap(
        "telegram", _tap(card, "once", sender=STRANGER), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters,
        allowed=[OWNER, STRANGER],
    )

    assert result["ok"] is False
    assert result["reason"] == "Only the operator can decide this card"


async def test_a_disabled_notify_target_confers_no_operator_authority(env) -> None:
    """A stale target left behind after disable must not make its owner an operator."""
    card = await _card(env, requested_by="chat:web", origin_target=OWNER)
    disabled = Settings()
    disabled.security.notify.enabled = False
    disabled.security.notify.channel = "telegram"
    disabled.security.notify.target = OWNER
    disabled.channels = ChannelsConfig(
        policies={"telegram": {"mode": "allowlist", "allow": [OWNER]}}
    )

    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=disabled,
        permissions=env.permissions, adapters=env.adapters,
        allowed=[OWNER],
    )

    assert result["ok"] is False
    assert result["reason"] == "Only the operator can decide this card"


async def test_the_requester_can_tap_their_own_card(env) -> None:
    card = await _card(env, requested_by=OWNER)

    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )

    assert result["ok"] is True and result["choice"] == "once"


async def test_a_card_can_only_be_tapped_in_the_chat_it_was_sent_to(env) -> None:
    """Routing the card into a group must not make it portable to another chat."""
    card = await _card(env, requested_by=STRANGER, origin_target="-100999")

    result = await handle_tap(
        "telegram", _tap(card, "once", sender=STRANGER), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters,
        allowed=[OWNER, STRANGER],
    )

    assert result["ok"] is False
    assert result["reason"] == "This card can only be decided in the chat it was sent to"
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["status"] == "pending"


async def test_the_operator_can_tap_a_card_fell_back_to_the_operator_dm(env) -> None:
    """A fallback card lives in the DM; the operator must still be able to tap it."""
    card = await _card(env, requested_by=OWNER, origin_target="-100999")
    # The notifier records where a fallback copy actually landed.
    await db.execute(
        "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
        "'$.delivered_target',?) WHERE id=?",
        (OWNER, card.approval_id),
    )

    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )

    assert result["ok"] is True and result["choice"] == "once"


async def test_a_schedule_tap_fails_closed_without_an_operator_identity(env) -> None:
    """No person requester and no notify target means nobody may tap."""
    card = await _card(env, requested_by="chat:web")
    no_operator = Settings()
    no_operator.channels = ChannelsConfig(
        policies={"telegram": {"mode": "allowlist", "allow": [OWNER, STRANGER]}}
    )

    result = await handle_tap(
        "telegram", _tap(card, "once", sender=STRANGER), settings=no_operator,
        permissions=env.permissions, adapters=env.adapters,
        allowed=[OWNER, STRANGER],
    )

    assert result["ok"] is False
    assert result["reason"] == "Only the operator can decide this card"
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["status"] == "pending"


@pytest.mark.parametrize("requester", ["chat", "gateway", "scheduled", "operator"])
async def test_bare_surface_placeholders_still_let_the_operator_tap(env, requester) -> None:
    """Bare sentinels are not people; the operator identity may still decide."""
    card = await _card(env, requested_by=requester)

    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )

    assert result["ok"] is True and result["choice"] == "once"


async def test_an_unpresented_schedule_card_refuses_the_tap(env) -> None:
    card = await _card(env, present=False)

    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )

    assert result["ok"] is False and result["reason"] == "not actionable"
    assert "not been shown" in result["note"]
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["status"] == "pending"


async def test_an_expired_schedule_card_refuses_the_tap(env) -> None:
    card = await _card(env)
    # Move the card into the past without waiting: the tap must read the row.
    await db.execute(
        "UPDATE approvals SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
        (card.approval_id,),
    )

    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )

    assert result["ok"] is False and result["reason"] == "not actionable"
    assert "deadline passed" in result["note"]


async def test_a_long_schedule_id_still_resolves_through_its_locator(env) -> None:
    card = await _card(env)
    long_id = "apr_" + "a" * 120
    await db.execute(
        "UPDATE approvals SET id=? WHERE id=?", (long_id, card.approval_id)
    )
    locator = build_resolution_ref("schedule", long_id)
    resolved = await resolve_tap_id({
        "approval_id": locator,
        "approval_kind": "schedule",
        "is_ref": "1",
    })
    assert resolved == long_id


async def test_the_schedule_resolution_audit_names_the_choice(env) -> None:
    card = await _card(env)
    await handle_tap(
        "telegram", _tap(card, "deny"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )
    row = await db.fetchone(
        "SELECT decision, metadata FROM audit_log WHERE action='schedule:create' "
        "ORDER BY id DESC LIMIT 1"
    )
    assert row is not None
    import json

    metadata = json.loads(row["metadata"])
    assert metadata["choice"] == "deny"
    assert metadata["resolver"] == f"telegram-button:{OWNER}"
    # A button carries no free text; the gap is recorded explicitly so the
    # model is not told a reason the human never supplied.
    row = await db.fetchone(
        "SELECT deny_reason FROM approvals ORDER BY created_at DESC LIMIT 1"
    )
    assert row is not None and row["deny_reason"] == "no reason supplied"


@pytest.mark.parametrize("kind", [KIND_SCHEDULE_CREATE, KIND_SCHEDULE_EDIT])
async def test_telegram_deny_tap_records_the_explicit_no_reason_sentinel(env, kind) -> None:
    """B4 decision pin: a button carries no reason, and the gap is explicit.

    No interactive ask-for-reason flow exists on Telegram. Real free-text
    reasons remain available only on web/TUI/API; see docs/SCHEDULES.md.
    """
    card = await _card(env, kind=kind)
    result = await handle_tap(
        "telegram", _tap(card, "deny"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )
    assert result["decision"] == "rejected" and result["choice"] == "deny"
    row = await db.fetchone(
        "SELECT status, deny_reason FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row is not None
    assert row["status"] == "denied"
    # Never NULL (which would look like a lost reason) and never a fabricated
    # human explanation: the sentinel is the accepted durable record.
    assert row["deny_reason"] == "no reason supplied"


# --------------------------------------------------------------- batched cards


async def _batch_card(env, statuses=("pending", "pending")):
    jobs = [
        ScheduleJob(index=index, name=f"job-{index}", status=status)
        for index, status in enumerate(statuses, 1)
    ]
    card = await env.permissions.create_schedule_card(
        kind=KIND_SCHEDULE_CREATE,
        body="Two jobs are waiting for one decision.",
        proposal_digest="batch-digest",
        requested_by="chat:web",
        conversation_id="conv-a",
        jobs=jobs,
    )
    await env.permissions.present_schedule_card(card.approval_id, surface="telegram")
    return card


async def test_a_batch_allow_tap_names_every_pending_job(env, monkeypatch) -> None:
    """A messaging Allow has no checkboxes, so it names all shown jobs explicitly.

    It never relies on an absent selection meaning "all".
    """
    captured: dict = {}

    async def spy(approval_id, **kwargs):
        captured.update(kwargs)
        return ScheduleResolution(
            approval_id=approval_id, kind=KIND_SCHEDULE_CREATE,
            status="approved", allowed=True, reason="spy", choice="once",
        )

    monkeypatch.setattr(env.permissions, "resolve_schedule_card", spy)
    card = await _batch_card(env)
    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )
    assert result["ok"] is True
    assert captured["include"] == [1, 2]


async def test_a_batch_allow_tap_with_no_pending_jobs_is_refused(env) -> None:
    card = await _batch_card(env, statuses=("left_out", "approved"))
    result = await handle_tap(
        "telegram", _tap(card, "once"), settings=env.settings,
        permissions=env.permissions, adapters=env.adapters, allowed=[OWNER],
    )
    assert result["ok"] is False
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["status"] == "pending"

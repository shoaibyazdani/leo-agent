"""ScheduleService: the one proposal/consent/commit authority.

Covers direct operator writes, answerable-surface cards, no-card auto-save
(Hermes), request replay, concurrent name reservation, semantic no-op edits,
CAS stale edits, repeat merge and the grant path.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.contracts import LIVE_AUTH_CLAIM_TTL_SECONDS, TurnContext
from leo.events import EventBus
from leo.security.approval_cards import (
    DECLINE_MESSAGES,
    KIND_SCHEDULE_CREATE,
    KIND_SCHEDULE_EDIT,
)
from leo.security.notifier import ApprovalNotifier
from leo.security.permissions import PermissionManagerImpl
from leo.schedules.clock import FrozenClock
from leo.schedules.compiler import ScheduleCompileError
from leo.schedules.service import ScheduleService, ScheduleServiceError
from leo.schedules.store import ScheduleStore
from leo.tasks import DurableTaskEngine, Scheduler

NOW = datetime(2026, 11, 25, 7, 0, tzinfo=timezone.utc)


def _operator() -> TurnContext:
    return TurnContext(
        principal="operator:cli", channel="cli", surface="cli", source="operator"
    )


def _chat(surface: str = "tui", *, conversation_id: str = "conv-a", principal: str = "chat:web") -> TurnContext:
    return TurnContext(
        principal=principal,
        channel=surface,
        target="-10055",
        conversation_id=conversation_id,
        surface=surface,
        origin=surface,
        source="chat",
    )


@pytest.fixture
async def env(tmp_path):
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    events = EventBus()
    clock = FrozenClock(NOW)
    permissions = PermissionManagerImpl(settings, events, clock=clock)
    engine = DurableTaskEngine(settings, events)
    scheduler = Scheduler(engine, settings, events, clock=clock)
    store = ScheduleStore(clock=clock)
    service = ScheduleService(
        store=store,
        scheduler=scheduler,
        engine=engine,
        permissions=permissions,
        events=events,
        settings=settings,
        clock=clock,
        allowed_workdir_roots=[tmp_path],
    )
    return SimpleNamespace(
        settings=settings, events=events, permissions=permissions,
        engine=engine, scheduler=scheduler, store=store, service=service,
        clock=clock,
    )


async def _create_operator(env, **arguments):
    return await env.service.create(
        arguments, actor="operator:cli", turn=_operator()
    )


async def _resolve(env, approval_id: str, *, choice: str = "once", digest: str, resolver: str = "operator:local"):
    return await env.permissions.resolve_schedule_card(
        approval_id,
        choice=choice,
        resolver=resolver,
        confirm_proposal_digest=digest,
        commit=env.service.commit,
    )


# --------------------------------------------------------------------------- direct operator


async def test_operator_create_is_unasked_audited_and_has_no_card(env):
    out = await _create_operator(env, name="ops", schedule="1h", prompt="check")
    assert out["status"] == "created"
    row = await db.fetchone("SELECT * FROM schedules WHERE name='ops'")
    assert row is not None and row["origin"] == "cli"
    assert row["created_by"] == "operator:cli"
    assert await db.fetchall("SELECT id FROM approvals") == []
    audit = await db.fetchone(
        "SELECT actor, decision FROM audit_log WHERE action='schedule.created'"
    )
    assert dict(audit) == {"actor": "operator:cli", "decision": "allowed"}


async def test_answerable_surface_presents_one_create_card(env):
    out = await env.service.create(
        {"name": "water", "schedule": "every day at 8am", "prompt": "Drink water."},
        actor="chat:web",
        turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    card = out["card"]
    assert card["kind"] == KIND_SCHEDULE_CREATE
    assert card["choices"] == ["once", "session", "always", "deny"]
    assert "Does: Drink water" in card["body"]
    assert card["shown_at"] and card["presented_surface"] == "tui"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='water'") is None
    assert await db.fetchone("SELECT id FROM approvals WHERE id=?", (card["approval_id"],)) is not None
    # The card must be addressable from where the job was proposed: the
    # notifier reads these to decide which chat (and topic) to ask in.
    row = await db.fetchone("SELECT metadata FROM approvals WHERE id=?", (card["approval_id"],))
    meta = json.loads(row["metadata"] or "{}")
    assert meta["origin_channel"] == "tui"
    assert meta["origin_target"] == "-10055"


class _RecordingAdapter:
    """A telegram adapter that records where each card was sent."""

    channel = "telegram"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.threads: list[str | None] = []
        self.markups: list[dict | None] = []

    async def send(self, target: str, text: str, *, reply_markup=None, thread_id=None) -> dict:
        self.sent.append((target, text))
        self.threads.append(thread_id)
        self.markups.append(reply_markup)
        return {"message_id": "1"}


def _telegram_turn(*, target: str, thread_id: str | None) -> TurnContext:
    return TurnContext(
        principal="525083981",
        channel="telegram",
        target=target,
        thread_id=thread_id,
        conversation_id="conv-group",
        surface="telegram",
        source="chat",
    )


async def _notifying_env(env, monkeypatch, adapter: _RecordingAdapter) -> ApprovalNotifier:
    monkeypatch.delenv("LEO_NO_NOTIFY", raising=False)
    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    # The notifier checks the real deadline, so a card minted at the frozen
    # fixture instant would already be stale. Move the shared clock to now.
    env.clock.set(datetime.now(timezone.utc))
    env.settings.security.notify.enabled = True
    env.settings.security.notify.channel = "telegram"
    env.settings.security.notify.target = "525083981"
    gateway = SimpleNamespace(_adapter=lambda channel: adapter, events=env.events)
    notifier = ApprovalNotifier(gateway, env.settings, events=env.events)
    assert notifier.start() is True
    return notifier


async def test_a_live_group_turn_announces_to_the_operator_not_the_origin(env, monkeypatch):
    """The flow presenter already sends the tappable card in the group topic.

    The notifier must not post a second, buttonless copy there: it announces to
    the operator instead, so the operator still sees that a job is waiting.
    """
    from leo.security.approval_cards import presenting_cards_via

    adapter = _RecordingAdapter()
    await _notifying_env(env, monkeypatch, adapter)
    presented: list[tuple[str, str]] = []

    async def presenter(approval_id: str, surface: str) -> bool:
        presented.append((approval_id, surface))
        return True

    with presenting_cards_via(presenter):
        out = await env.service.create(
            {"name": "water", "schedule": "every day at 8am", "prompt": "Drink water."},
            actor="525083981",
            turn=_telegram_turn(target="-100123456", thread_id="61"),
        )

    assert out["status"] == "approval_required"
    assert presented == [(out["card"]["approval_id"], "telegram")]
    # Exactly one notifier message, to the operator — never a duplicate group copy,
    # and never the group's forum thread (Telegram rejects a foreign thread).
    assert [target for target, _text in adapter.sent] == ["525083981"]
    assert adapter.threads == [None]
    row = await db.fetchone(
        "SELECT metadata, shown_at FROM approvals WHERE id=?",
        (out["card"]["approval_id"],),
    )
    assert row["shown_at"], "the flow presenter recorded the real card"
    metadata = json.loads(row["metadata"] or "{}")
    assert metadata["delivered_target"] == "525083981"


async def test_a_live_private_chat_announces_without_a_foreign_thread(env, monkeypatch):
    """Origin == operator chat: still announce, but never with a foreign thread."""
    from leo.security.approval_cards import presenting_cards_via

    adapter = _RecordingAdapter()
    await _notifying_env(env, monkeypatch, adapter)

    async def presenter(approval_id: str, surface: str) -> bool:
        return True

    with presenting_cards_via(presenter):
        out = await env.service.create(
            {"name": "water", "schedule": "every day at 8am", "prompt": "Drink water."},
            actor="525083981",
            turn=_telegram_turn(target="525083981", thread_id="61"),
        )

    assert out["status"] == "approval_required"
    # The presenter may fail; the announcement must still go out, and a thread
    # that belongs to no group topic must not be attached to the DM.
    assert [target for target, _text in adapter.sent] == ["525083981"]
    assert adapter.threads == [None]


async def test_incapable_surface_leaves_a_t3_job_pending(env):
    """No card can be shown and the job is not T1: the durable proposal stays
    pending for a capable surface. It is never silently committed."""
    out = await env.service.create(
        {"name": "cli-job", "schedule": "1h", "prompt": "Check."},
        actor="chat:cli",
        turn=_chat("cli"),
    )
    assert out["status"] == "approval_required"
    assert out["card"] is None
    assert "tell_user" not in out
    assert await db.fetchone("SELECT id FROM schedules WHERE name='cli-job'") is None
    # The approval row exists even though this surface cannot present it: it is
    # the deciding surface a capable surface can present later, and its timeout
    # releases the reserved name.
    approval = await db.fetchone(
        "SELECT * FROM approvals WHERE proposal_id=?", (out["proposal_id"],)
    )
    assert approval is not None and approval["status"] == "pending"
    assert approval["shown_at"] is None and approval["presented_surface"] is None
    assert out["approval_id"] == approval["id"]
    proposal = await db.fetchone("SELECT status FROM schedule_proposals")
    assert proposal["status"] == "pending"


async def test_incapable_surface_edit_saves_at_once(env):
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    out = await env.service.update(
        name="job", arguments={"prompt": "b"},
        actor="chat:web", turn=_chat("cli"),
    )
    assert out["status"] == "updated"
    assert out["card"] is None
    row = await db.fetchone("SELECT payload FROM schedules WHERE name='job'")
    assert json.loads(row["payload"])["objective"] == "b"
    audit = await db.fetchone(
        "SELECT reason FROM audit_log WHERE action='schedule.updated'"
    )
    assert audit["reason"] == "no-card edit"


async def test_a_card_less_edit_that_raises_the_tier_stays_pending(env):
    """A T1 job must not become a monitor/script job without a card."""
    saved = await env.service.create(
        {"name": "simple", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="cli"),
    )
    assert saved["status"] == "created"
    out = await env.service.update(
        name="simple", arguments={"monitor": "https://example.com/feed"},
        actor="chat:web", turn=_asked_turn(surface="cli"),
    )
    assert out["status"] == "approval_required"
    assert out["card"] is None
    assert out["approval_id"]
    # The old, consented job is untouched.
    row = await db.fetchone("SELECT config FROM schedules WHERE name='simple'")
    execution = json.loads(row["config"]).get("execution") or {}
    assert not execution.get("monitor")
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (out["proposal_id"],)
    )
    assert proposal["status"] == "pending"


async def test_incapable_surface_remove_happens_at_once(env):
    saved = await env.service.create(
        {"name": "job", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="cli"),
    )
    assert saved["status"] == "created"
    out = await env.service.remove(
        name="job", actor="chat:web", turn=_chat("cli")
    )
    assert out["status"] == "removed"
    assert out["card"] is None
    assert await db.fetchone("SELECT id FROM schedules WHERE name='job'") is None
    audit = await db.fetchone(
        "SELECT reason FROM audit_log WHERE action='schedule.removed'"
    )
    assert audit["reason"] == "no-card removal"


async def test_concurrent_same_name_reservation_allows_exactly_one(env):
    results = await asyncio.gather(
        env.service.create(
            {"name": "race", "schedule": "1h", "prompt": "a"},
            actor="chat:one", turn=_chat("cli", conversation_id="c1", principal="chat:one"),
        ),
        env.service.create(
            {"name": "race", "schedule": "1h", "prompt": "b"},
            actor="chat:two", turn=_chat("cli", conversation_id="c2", principal="chat:two"),
        ),
        return_exceptions=True,
    )
    successes = [item for item in results if isinstance(item, dict)]
    failures = [item for item in results if isinstance(item, BaseException)]
    assert len(successes) == 1 and len(failures) == 1
    assert isinstance(failures[0], ScheduleServiceError)
    assert failures[0].code == "duplicate_name"
    proposals = await db.fetchall("SELECT id FROM schedule_proposals WHERE active_name='race'")
    assert len(proposals) == 1


async def test_request_key_replays_the_same_proposal(env):
    first = await env.service.create(
        {"name": "replay", "schedule": "1h", "prompt": "a"},
        actor="chat:web", turn=_chat("tui"), request_key="req-1",
    )
    second = await env.service.create(
        {"name": "replay", "schedule": "1h", "prompt": "different"},
        actor="chat:web", turn=_chat("tui"), request_key="req-1",
    )
    assert second["replayed"] is True
    assert second["proposal_id"] == first["proposal_id"]
    assert len(await db.fetchall("SELECT id FROM schedule_proposals")) == 1
    assert await db.fetchall("SELECT id FROM schedules") == []


async def test_committed_request_key_replays_without_a_second_write(env):
    first = await env.service.create(
        {"name": "committed", "schedule": "1h", "prompt": "a"},
        actor="operator:cli", turn=_operator(), request_key="req-op",
    )
    second = await env.service.create(
        {"name": "committed", "schedule": "1h", "prompt": "a"},
        actor="operator:cli", turn=_operator(), request_key="req-op",
    )
    assert first["status"] == second["status"] == "created"
    assert second["replayed"] is True
    assert len(await db.fetchall("SELECT id FROM schedules")) == 1


# --------------------------------------------------------------------------- card commit


async def test_once_card_commit_creates_the_schedule_atomically(env):
    out = await env.service.create(
        {"name": "water", "schedule": "1h", "prompt": "Drink water."},
        actor="chat:web", turn=_chat("tui"),
    )
    resolved = await _resolve(
        env, out["approval_id"], choice="once", digest=out["card"]["proposal_digest"]
    )
    assert resolved.status == "approved" and resolved.schedule_id
    row = await db.fetchone("SELECT * FROM schedules WHERE id=?", (resolved.schedule_id,))
    assert row is not None and row["name"] == "water"
    assert row["consent_digest"] == out["card"]["proposal_digest"]
    approval = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (out["approval_id"],)
    )
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (out["proposal_id"],)
    )
    assert approval["status"] == "approved"
    assert proposal["status"] == "committed"
    assert await db.fetchall("SELECT id FROM approval_grants") == []


async def test_session_choice_grants_cardless_create_in_the_same_conversation(env):
    turn = _chat("tui", conversation_id="conv-a")
    first = await env.service.create(
        {"name": "one", "schedule": "1h", "prompt": "a"},
        actor="chat:web", turn=turn,
    )
    resolved = await _resolve(
        env, first["approval_id"], choice="session",
        digest=first["card"]["proposal_digest"],
    )
    assert resolved.grant_id

    # A grant only skips the card for a T1 job the user asked for.
    second = await env.service.create(
        {"name": "two", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="tui"),
    )
    assert second["status"] == "created"
    assert second["card"] is None
    assert await db.fetchone("SELECT id FROM schedules WHERE name='two'") is not None
    # Only the first card exists: the grant path did not leave an invisible
    # approval row behind.
    assert len(await db.fetchall("SELECT id FROM approvals")) == 1


async def test_always_grant_is_profile_scoped_and_expires(env):
    first = await env.service.create(
        {"name": "one", "schedule": "1h", "prompt": "a"},
        actor="chat:web", turn=_chat("tui", conversation_id="conv-a"),
    )
    resolved = await _resolve(
        env, first["approval_id"], choice="always",
        digest=first["card"]["proposal_digest"],
    )
    assert resolved.grant_id
    grant = await db.fetchone(
        "SELECT subject_type, subject_id FROM approval_grants WHERE id=?",
        (resolved.grant_id,),
    )
    assert dict(grant) == {"subject_type": "profile", "subject_id": "chat:web"}

    other = await env.service.create(
        {"name": "two", "schedule": "1h", "prompt": "b"},
        actor="chat:other", turn=_chat("tui", principal="chat:other", conversation_id="conv-b"),
    )
    assert other["status"] == "approval_required"
    assert other["approval_id"] is not None


@pytest.mark.parametrize("surface,expect_card", [("tui", True), ("cli", False)])
async def test_a_create_grant_never_covers_a_t3_job(env, surface, expect_card):
    """A grant issued for one T1 job is not a standing waiver for a whole tier."""
    first = await env.service.create(
        {"name": "one", "schedule": "1h", "prompt": "a"},
        actor="chat:web", turn=_chat("tui", conversation_id="conv-a"),
    )
    resolved = await _resolve(
        env, first["approval_id"], choice="session",
        digest=first["card"]["proposal_digest"],
    )
    assert resolved.grant_id

    second = await env.service.create(
        {"name": "two", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat(surface, conversation_id="conv-a"),
    )
    assert second["status"] == "approval_required"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='two'") is None
    if expect_card:
        # An answerable surface still asks: the grant cannot skip this card.
        assert second["card"] is not None
        assert second["card"]["kind"] == KIND_SCHEDULE_CREATE
    else:
        # No card can be shown: it stays pending with a durable row instead.
        assert second["card"] is None
        assert second["approval_id"] is not None


async def test_a_card_less_pending_proposal_can_be_decided_later(env):
    """The approval row is the deciding surface even when it was not shown."""
    out = await env.service.create(
        {"name": "parked", "schedule": "1h", "prompt": "Check."},
        actor="chat:cli", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required" and out["card"] is None
    approval_id = out["approval_id"]
    assert approval_id

    # A capable surface presents the durable card later, then decides it.
    presented = await env.permissions.present_schedule_card(approval_id, surface="tui")
    assert presented.approval_id == approval_id
    resolved = await _resolve(
        env, approval_id, choice="deny", digest=presented.proposal_digest
    )
    assert resolved.status == "denied"
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (out["proposal_id"],)
    )
    assert proposal["status"] == "denied"
    # The released name is usable again.
    again = await env.service.create(
        {"name": "parked", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="cli"),
    )
    assert again["status"] == "created"


async def test_an_undecided_card_expires_its_proposal(env):
    """An unpresented card's timeout releases the reserved name, not strands it."""
    out = await env.service.create(
        {"name": "waiting", "schedule": "1h", "prompt": "Check."},
        actor="chat:cli", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required" and out["approval_id"]
    env.clock.advance(
        seconds=float(env.settings.security.approval_timeout_seconds) + 10
    )
    assert await env.permissions.expire_approval_if_stale(out["approval_id"]) is True
    approval = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (out["approval_id"],)
    )
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (out["proposal_id"],)
    )
    assert approval["status"] == "expired"
    assert proposal["status"] == "expired"
    topics = [event.topic for event in await env.events.history(limit=50)]
    assert "approval.expired" in topics
    expired_event = next(
        event for event in await env.events.history(limit=50)
        if event.topic == "approval.expired"
    )
    # The expiry notices the chat that saw the ask, so the event must carry
    # the origin address even though only metadata held it at creation.
    assert expired_event.payload["origin_channel"] == "cli"
    assert expired_event.payload["origin_target"] == "-10055"
    # No lingering active-name reservation: the same name can be created.
    again = await env.service.create(
        {"name": "waiting", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="cli"),
    )
    assert again["status"] == "created"


async def test_edit_card_commit_cas_and_revision_bump(env):
    created = await _create_operator(env, name="job", schedule="1h", prompt="a")
    assert created["status"] == "created"
    out = await env.service.update(
        name="job", arguments={"prompt": "b"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    card = out["card"]
    assert card["kind"] == KIND_SCHEDULE_EDIT
    assert card["choices"] == ["once", "always", "deny"]
    assert "prompt: a -> b" in card["body"]

    resolved = await _resolve(
        env, card["approval_id"], choice="once", digest=card["proposal_digest"]
    )
    assert resolved.status == "approved"
    row = await db.fetchone("SELECT * FROM schedules WHERE name='job'")
    assert row["config_revision"] == 2
    assert json.loads(row["payload"])["objective"] == "b"
    assert await db.fetchall("SELECT id FROM approval_grants") == []


async def test_stale_edit_card_commit_expires_as_a_stale_edit(env):
    created = await _create_operator(env, name="job", schedule="1h", prompt="a")
    assert created["status"] == "created"
    pending = await env.service.update(
        name="job", arguments={"prompt": "b"},
        actor="chat:web", turn=_chat("tui"),
    )
    card = pending["card"]

    # Another writer advances the row before the operator answers.
    await env.service.update(
        name="job", arguments={"prompt": "c"},
        actor="operator:cli", turn=_operator(),
    )
    resolved = await _resolve(
        env, card["approval_id"], choice="once",
        digest=card["proposal_digest"],
    )
    # A CAS loss at commit time is an expired edit, not an exception that
    # leaves the card pending forever.
    assert resolved.status == "expired" and resolved.allowed is False
    assert resolved.decline_message == DECLINE_MESSAGES["stale_edit"]
    approval = await db.fetchone(
        "SELECT status, answered_at FROM approvals WHERE id=?", (card["approval_id"],)
    )
    assert approval["status"] == "expired" and approval["answered_at"] is not None
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (card["proposal_id"],)
    )
    assert proposal["status"] == "expired"
    row = await db.fetchone("SELECT config_revision FROM schedules WHERE name='job'")
    assert row["config_revision"] == 2  # only the direct operator edit committed


async def test_edit_card_for_removed_schedule_expires_as_a_stale_edit(env):
    """unknown_schedule at commit time must not leave a pending card either."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    pending = await env.service.update(
        name="job", arguments={"prompt": "b"},
        actor="chat:web", turn=_chat("tui"),
    )
    await env.service.remove(
        name="job", actor="operator:cli", turn=_operator()
    )
    resolved = await _resolve(
        env, pending["card"]["approval_id"], choice="once",
        digest=pending["card"]["proposal_digest"],
    )
    assert resolved.status == "expired"
    assert resolved.decline_message == DECLINE_MESSAGES["stale_edit"]
    approval = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (pending["approval_id"],)
    )
    assert approval["status"] == "expired"


async def test_noop_update_does_not_reanchor_or_reserve(env):
    created = await _create_operator(
        env, name="job", schedule="1h", prompt="a", repeat=5,
    )
    assert created["status"] == "created"
    before = await db.fetchone(
        "SELECT next_run_at, config_revision FROM schedules WHERE name='job'"
    )
    out = await env.service.update(
        name="job", arguments={"prompt": "a"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "no_change"
    after = await db.fetchone(
        "SELECT next_run_at, config_revision FROM schedules WHERE name='job'"
    )
    assert dict(after) == dict(before)
    assert len(await db.fetchall("SELECT id FROM schedule_proposals")) == 1


async def test_repeat_merge_preserves_claimed_and_completed_counts(env):
    created = await _create_operator(
        env, name="job", schedule="1h", prompt="a", repeat=5,
    )
    assert created["status"] == "created"
    row = await db.fetchone("SELECT id FROM schedules WHERE name='job'")
    await db.execute(
        "UPDATE schedules SET claimed_count=3, completed_count=2 WHERE id=?",
        (row["id"],),
    )
    out = await env.service.update(
        name="job", arguments={"repeat": 2},
        actor="operator:cli", turn=_operator(),
    )
    assert out["status"] == "updated"
    merged = await db.fetchone("SELECT * FROM schedules WHERE id=?", (row["id"],))
    assert merged["repeat_limit"] == 2
    assert merged["claimed_count"] == 3 and merged["completed_count"] == 2


async def test_denied_card_releases_the_active_name(env):
    first = await env.service.create(
        {"name": "name", "schedule": "1h", "prompt": "a"},
        actor="chat:web", turn=_chat("tui"),
    )
    resolved = await _resolve(
        env, first["approval_id"], choice="deny",
        digest=first["card"]["proposal_digest"],
    )
    assert resolved.status == "denied"
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (first["proposal_id"],)
    )
    assert proposal["status"] == "denied"
    # The reservation no longer blocks a fresh create with the same name.
    second = await env.service.create(
        {"name": "name", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="cli"),
    )
    assert second["status"] == "created"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='name'") is not None


# --------------------------------------------------------------------------- remove / run / cancel


async def test_model_remove_is_a_card_and_operator_remove_is_direct(env):
    saved = await env.service.create(
        {"name": "job", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="cli"),
    )
    assert saved["status"] == "created"
    pending = await env.service.remove(name="job", actor="chat:web", turn=_chat("tui"))
    assert pending["status"] == "approval_required"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='job'") is not None
    resolved = await _resolve(
        env, pending["card"]["approval_id"], choice="once",
        digest=pending["card"]["proposal_digest"],
    )
    assert resolved.status == "approved"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='job'") is None
    assert await db.fetchone(
        "SELECT id FROM schedule_tombstones WHERE name='job'"
    ) is not None


async def test_removal_is_limited_to_the_owner_operator_or_legacy_row(env):
    saved = await env.service.create(
        {"name": "owned", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:alice", turn=_asked_turn(surface="cli", principal="chat:alice"),
    )
    assert saved["status"] == "created"
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.remove(
            name="owned", actor="chat:bob",
            turn=_chat("cli", principal="chat:bob"),
        )
    assert caught.value.code == "not_owner"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='owned'") is not None
    # A legacy row with no recorded owner has no claim to violate.
    await db.execute("UPDATE schedules SET created_by=NULL WHERE name='owned'")
    removed = await env.service.remove(
        name="owned", actor="chat:bob", turn=_chat("cli", principal="chat:bob")
    )
    assert removed["status"] == "removed"
    # The migration's ``legacy`` sentinel is handled the same way.
    await env.scheduler.register_interval("legacy-owned", 3600, "work")
    await db.execute(
        "UPDATE schedules SET created_by='legacy' WHERE name='legacy-owned'"
    )
    legacy = await env.service.remove(
        name="legacy-owned", actor="chat:bob",
        turn=_chat("cli", principal="chat:bob"),
    )
    assert legacy["status"] == "removed"


async def test_rename_keeps_legacy_queued_runs_linked(env):
    """Legacy tasks carry only the name; a rename must not orphan them."""
    created = await _create_operator(env, name="old-name", schedule="1h", prompt="a")
    assert created["status"] == "created"
    queued = await env.engine.create("legacy run", metadata={"schedule": "old-name"})
    renamed = await env.service.update(
        name="old-name", arguments={"name": "new-name"},
        actor="operator:cli", turn=_operator(),
    )
    assert renamed["status"] == "updated"
    task = await env.engine.get(queued.id)
    assert task.metadata.get("schedule") == "new-name"
    removed = await env.service.remove(
        name="new-name", actor="operator:cli", turn=_operator()
    )
    assert removed["status"] == "removed"
    assert (await env.engine.get(queued.id)).status.value == "cancelled"


async def test_a_rename_does_not_retarget_a_same_named_siblings_legacy_tasks(env):
    """Name-only tasks cannot be attributed when two rows share the name."""
    created = await _create_operator(env, name="dup", schedule="1h", prompt="a")
    await db.execute(
        "INSERT INTO schedules(id,name,kind,expression,payload,enabled,next_run_at,"
        "created_at,repeat_limit,claimed_count,completed_count,status) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "paused-dup", "dup", "interval", "3600", "{}", 0,
            NOW.isoformat(), NOW.isoformat(), None, 0, 0, "paused",
        ),
    )
    queued = await env.engine.create("legacy run", metadata={"schedule": "dup"})
    renamed = await env.service.update(
        schedule_id=created["schedule_id"], arguments={"name": "renamed"},
        actor="operator:cli", turn=_operator(),
    )
    assert renamed["status"] == "updated"
    task = await env.engine.get(queued.id)
    assert task.metadata.get("schedule") == "dup"


async def test_id_only_delete_card_cannot_delete_a_different_schedule(env):
    """M7: an empty delete subject binds to the resolved id, not every row."""
    await _create_operator(env, name="first", schedule="1h", prompt="a")
    first_id = (await db.fetchone(
        "SELECT id FROM schedules WHERE name='first'"
    ))["id"]
    await _create_operator(env, name="second", schedule="1h", prompt="b")
    second_id = (await db.fetchone(
        "SELECT id FROM schedules WHERE name='second'"
    ))["id"]

    card = await _approved_specialist_card(
        env, "schedule_delete", {"schedule_id": first_id}
    )
    stored = await db.fetchone(
        "SELECT resource FROM approvals WHERE id=?", (card,)
    )
    assert stored["resource"] == "schedule_delete:"

    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.remove(
            schedule_id=second_id, actor="automation-operator",
            authorized_by=card,
        )
    assert caught.value.code == "invalid_authorization"
    assert await db.fetchone(
        "SELECT id FROM schedules WHERE id=?", (second_id,)
    ) is not None
    assert await db.fetchone(
        "SELECT id FROM schedules WHERE id=?", (first_id,)
    ) is not None

    # The refused card is not burned by the wrong-target attempt: the same
    # card still deletes the schedule it was issued for.
    removed = await env.service.remove(
        schedule_id=first_id, actor="automation-operator",
        authorized_by=card,
    )
    assert removed["status"] == "removed"
    assert await db.fetchone(
        "SELECT id FROM schedules WHERE id=?", (first_id,)
    ) is None


@pytest.mark.parametrize("tamper", ["missing", "wrong"])
async def test_name_subject_delete_card_is_digest_bound(env, tamper):
    """Q4: a name subject alone does not authorize a service-layer delete."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    approval_id = await _approved_specialist_card(
        env, "schedule_delete", {"name": "job"}
    )
    if tamper == "missing":
        await db.execute(
            "UPDATE approvals SET metadata=json_remove(metadata,'$.arguments_digest') "
            "WHERE id=?", (approval_id,),
        )
    else:
        await db.execute(
            "UPDATE approvals SET metadata=json_set(metadata,'$.arguments_digest',?) "
            "WHERE id=?", ("wrong-digest", approval_id),
        )

    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.remove(
            name="job", actor="automation-operator", authorized_by=approval_id,
        )
    assert caught.value.code == "invalid_authorization"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='job'") is not None
    assert (await _live_authorization_markers(approval_id))["claim"] is None


async def test_failed_delete_audit_releases_card_and_retry_succeeds(env, monkeypatch):
    """M8: a rolled-back delete releases its lease instead of burning it."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    approval_id = await _approved_specialist_card(
        env, "schedule_delete", {"name": "job"}
    )
    original_audit = env.service._audit

    async def broken_audit(*args, **kwargs):
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(env.service, "_audit", broken_audit)
    with pytest.raises(RuntimeError, match="audit write failed"):
        await env.service.remove(
            name="job", actor="automation-operator", authorized_by=approval_id,
        )
    assert await db.fetchone("SELECT id FROM schedules WHERE name='job'") is not None
    markers = await _live_authorization_markers(approval_id)
    assert markers["used_at"] is None and markers["claim"] is None

    monkeypatch.setattr(env.service, "_audit", original_audit)
    retry = await env.service.remove(
        name="job", actor="automation-operator", authorized_by=approval_id,
    )
    assert retry["status"] == "removed"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='job'") is None
    assert (await _live_authorization_markers(approval_id))["used_at"]


async def test_claim_snapshot_guard_refuses_card_widened_before_update(env, monkeypatch):
    """Q2: the conditional claim UPDATE refuses a card widened after its SELECT."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    card = await _approved_edit_card(env)
    approval_id = card["approval_id"]
    original_execute = db.execute
    widened = False

    async def widen_before_claim(sql, params=()):
        nonlocal widened
        if (
            not widened
            and "UPDATE approvals" in sql
            and "live_authorization_claim" in sql
        ):
            widened = True
            await original_execute(
                "UPDATE approvals SET resource=? WHERE id=?",
                ("schedule_delete:someone-else", approval_id),
            )
        return await original_execute(sql, params)

    monkeypatch.setattr(db, "execute", widen_before_claim)
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="job", actor="chat:web", turn=_chat("tui"),
            authorized_by=approval_id,
        )
    assert caught.value.code == "authorization_consumed"
    assert widened is True
    assert await db.fetchall("SELECT id FROM tasks") == []
    markers = await _live_authorization_markers(approval_id)
    assert markers["used_at"] is None and markers["claim"] is None


async def test_run_now_creates_a_manual_task_and_cancel_stops_it(env):
    created = await _create_operator(env, name="job", schedule="1h", prompt="run")
    assert created["status"] == "created"
    before = await db.fetchone("SELECT next_run_at, claimed_count FROM schedules WHERE name='job'")
    run = await env.service.run_now(name="job", actor="operator:cli", turn=_operator())
    assert run["status"] == "running" and run["manual_run"] is True
    task = await env.engine.get(run["task_id"])
    assert task is not None and task.metadata.get("manual_run") is True
    after = await db.fetchone("SELECT next_run_at, claimed_count FROM schedules WHERE name='job'")
    assert dict(after) == dict(before)

    cancelled = await env.service.cancel(name="job", actor="operator:cli", turn=_operator())
    assert cancelled["status"] == "cancelled"
    assert (await env.engine.get(run["task_id"])).status.value == "cancelled"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='job'") is not None


@pytest.mark.parametrize("source", ["scheduled", "unattended", "agent"])
async def test_unattended_turn_leaves_a_job_pending_without_a_card(env, source):
    """An unattended turn cannot show a card and is never T1, so its job stays
    pending instead of silently saving. The session grant is not inherited:
    the unattended-turn deny policy runs before any grant lookup."""
    first = await env.service.create(
        {"name": "one", "schedule": "1h", "prompt": "a"},
        actor="chat:web", turn=_chat("tui"),
    )
    resolved = await _resolve(
        env, first["approval_id"], choice="session",
        digest=first["card"]["proposal_digest"],
    )
    assert resolved.grant_id

    unattended = TurnContext(
        principal="chat:web", channel="scheduled", conversation_id="conv-a",
        surface="scheduled", origin="scheduled", source=source,
    )
    second = await env.service.create(
        {"name": "two", "schedule": "1h", "prompt": "b"},
        actor="chat:web", turn=unattended,
    )
    assert second["status"] == "approval_required"
    assert second["card"] is None
    assert await db.fetchone("SELECT id FROM schedules WHERE name='two'") is None
    # The unattended proposal still gets its durable approval row (decidable on
    # a capable surface later); the grant never commits it.
    assert len(await db.fetchall("SELECT id FROM approvals")) == 2
    committed = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE schedule_id=?",
        (first["schedule_id"],),
    )
    pending = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE schedule_id=?",
        (second["schedule_id"],),
    )
    assert committed["status"] == "committed"
    assert pending["status"] == "pending"


async def test_stay_paused_edit_commits_without_changing_enabled_state(env):
    """An unrelated edit to a paused row does not re-enable it."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    await env.service.update(
        name="job", arguments={"paused": True, "paused_reason": "hold"},
        actor="operator:cli", turn=_operator(),
    )
    pending = await env.service.update(
        name="job", arguments={"prompt": "b"}, actor="chat:web", turn=_chat("tui")
    )
    resolved = await _resolve(
        env, pending["card"]["approval_id"], choice="once",
        digest=pending["card"]["proposal_digest"],
    )
    assert resolved.status == "approved"
    row = await db.fetchone(
        "SELECT payload, enabled, status FROM schedules WHERE name='job'"
    )
    assert json.loads(row["payload"])["objective"] == "b"
    assert row["enabled"] == 0 and row["status"] == "paused"


async def test_edit_card_for_retired_row_declines_as_paused_or_disabled(env):
    """The decline names the disabled row; it must not blame a passed run time."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    pending = await env.service.update(
        name="job", arguments={"prompt": "b"}, actor="chat:web", turn=_chat("tui")
    )
    # The row is retired while the operator's card is still waiting.
    await db.execute(
        "UPDATE schedules SET enabled=0, status='retired' WHERE name='job'"
    )
    resolved = await _resolve(
        env, pending["card"]["approval_id"], choice="once",
        digest=pending["card"]["proposal_digest"],
    )
    assert resolved.status == "expired" and resolved.allowed is False
    assert resolved.decline_message == DECLINE_MESSAGES["disabled_edit"]
    assert "paused or disabled" in resolved.decline_message
    assert "run time" not in resolved.decline_message
    stored = await db.fetchone(
        "SELECT status, json_extract(metadata,'$.decline_message') AS decline "
        "FROM approvals WHERE id=?", (pending["card"]["approval_id"],),
    )
    assert stored["status"] == "expired"
    assert stored["decline"] == DECLINE_MESSAGES["disabled_edit"]


async def test_unattended_turns_cannot_fire_or_kill_runs(env):
    """The card requirement stays where no human is at the gate."""
    await _create_operator(env, name="job", schedule="1h", prompt="run")
    unattended = _chat("tui").model_copy(update={"source": "scheduled"})
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="job", prompt="unasked", actor="chat:web", turn=unattended
        )
    assert caught.value.code == "operator_required"
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.cancel(name="job", actor="chat:web", turn=unattended)
    assert caught.value.code == "operator_required"
    assert await db.fetchall("SELECT id FROM tasks") == []


@pytest.mark.parametrize("source", ["chat", "gateway"])
async def test_live_owner_chat_fires_and_cancels_without_a_card(env, source):
    """#137: the owner asking in his own live chat is the authorization.

    Both the direct chat shape and the gateway shape that produced the 1 Dec
    incident (Telegram arrives as ``source='gateway'``) are pinned here.
    """
    await _create_operator(env, name="job", schedule="1h", prompt="run")
    turn = _chat("telegram", principal="chat:telegram").model_copy(
        update={"source": source}
    )
    run = await env.service.run_now(
        name="job", actor="chat:telegram", turn=turn
    )
    assert run["status"] == "running"
    rows = await db.fetchall(
        "SELECT id, metadata FROM tasks WHERE json_extract(metadata,'$.schedule')='job'"
    )
    assert len(rows) == 1
    assert json.loads(rows[0]["metadata"])["manual_run"] is True
    # A live fire never creates an approval card.
    assert await db.fetchall("SELECT id FROM approvals") == []

    cancelled = await env.service.cancel(
        name="job", actor="chat:telegram", turn=turn
    )
    assert cancelled["status"] == "cancelled"


async def _approved_edit_card(env, name: str = "job") -> dict:
    """Create and approve one fresh edit card for the named job."""
    seq = int(getattr(env, "card_seq", 0)) + 1
    env.card_seq = seq
    pending = await env.service.update(
        name=name, arguments={"prompt": f"revised-{name}-{seq}"},
        actor="chat:web", turn=_chat("tui"),
    )
    card = pending["card"]
    resolved = await _resolve(
        env, card["approval_id"], choice="once", digest=card["proposal_digest"]
    )
    assert resolved.status == "approved"
    return card


async def _approved_specialist_card(env, tool_name: str, arguments: dict) -> str:
    """Create and resolve one exact-action automation:mutate approval."""
    from leo.agents.specs.automation_operator import approval_target
    from leo.contracts import RiskLevel

    target = approval_target(tool_name, arguments)
    decision = await env.permissions.authorize(
        "automation-operator", target["action"], target["resource"],
        RiskLevel.HIGH, arguments_digest=target["arguments_digest"],
        tool=tool_name,
    )
    assert decision.requires_approval and decision.approval_id
    resolved = await env.permissions.resolve_approval(
        decision.approval_id, True, "operator:local"
    )
    assert resolved.allowed
    return str(decision.approval_id)


async def _live_authorization_markers(approval_id: str) -> dict:
    row = await db.fetchone(
        "SELECT json_extract(metadata,'$.live_authorization_used_at') AS used_at,"
        "json_extract(metadata,'$.live_authorization_claim') AS claim "
        "FROM approvals WHERE id=?", (approval_id,),
    )
    assert row is not None
    return {"used_at": row["used_at"], "claim": json.loads(row["claim"] or "null")}


async def test_approved_edit_card_authorizes_one_manual_run_and_one_cancel(env):
    await _create_operator(env, name="job", schedule="1h", prompt="run")
    run_card = await _approved_edit_card(env)

    run = await env.service.run_now(
        name="job", actor="chat:web", turn=_chat("tui"),
        authorized_by=run_card["approval_id"],
    )
    assert run["status"] == "running"
    # One card is one capability: cancel needs its own approved edit.
    cancel_card = await _approved_edit_card(env)
    cancelled = await env.service.cancel(
        name="job", actor="chat:web", turn=_chat("tui"),
        authorized_by=cancel_card["approval_id"],
    )
    assert cancelled["status"] == "cancelled"

    other = await env.service.create(
        {"name": "other", "schedule": "1h", "prompt": "x"},
        actor="chat:web", turn=_chat("tui"),
    )
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="job", actor="chat:web", turn=_chat("tui"),
            authorized_by=other["approval_id"],
        )
    assert caught.value.code == "invalid_authorization"


async def test_approved_edit_card_is_single_use_for_live_actions(env):
    await _create_operator(env, name="job", schedule="1h", prompt="run")
    card = await _approved_edit_card(env)

    run = await env.service.run_now(
        name="job", actor="chat:web", turn=_chat("tui"),
        authorized_by=card["approval_id"],
    )
    assert run["status"] == "running"
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="job", actor="chat:web", turn=_chat("tui"),
            authorized_by=card["approval_id"],
        )
    assert caught.value.code == "authorization_consumed"
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.cancel(
            name="job", actor="chat:web", turn=_chat("tui"),
            authorized_by=card["approval_id"],
        )
    assert caught.value.code == "authorization_consumed"
    row = await db.fetchone(
        "SELECT json_extract(metadata,'$.live_authorization_used_at') AS used_at "
        "FROM approvals WHERE id=?", (card["approval_id"],),
    )
    assert row["used_at"]
    manual_tasks = await db.fetchone(
        "SELECT COUNT(*) AS n FROM tasks WHERE metadata LIKE '%manual_run%'"
    )
    assert manual_tasks["n"] == 1


async def test_approved_edit_card_live_authorization_has_one_concurrent_winner(env):
    await _create_operator(env, name="job", schedule="1h", prompt="run")
    card = await _approved_edit_card(env)
    results = await asyncio.gather(
        env.service.run_now(
            name="job", actor="chat:web", turn=_chat("tui"),
            authorized_by=card["approval_id"], request_key="race-a",
        ),
        env.service.run_now(
            name="job", actor="chat:web", turn=_chat("tui"),
            authorized_by=card["approval_id"], request_key="race-b",
        ),
        return_exceptions=True,
    )
    successes = [item for item in results if isinstance(item, dict)]
    failures = [item for item in results if isinstance(item, ScheduleServiceError)]
    assert len(successes) == 1 and len(failures) == 1
    assert failures[0].code == "authorization_consumed"


async def test_specialist_run_card_is_single_use_and_time_bounded(env):
    """N2: one automation:mutate approval may authorize exactly one live run."""
    await _create_operator(env, name="job", schedule="1h", prompt="run")
    approval_id = await _approved_specialist_card(
        env, "schedule_run_now", {"name": "job"}
    )
    first = await env.service.run_now(
        name="job", actor="automation-operator", authorized_by=approval_id,
    )
    assert first["status"] == "running"
    markers = await _live_authorization_markers(approval_id)
    assert markers["used_at"] and markers["claim"] is None

    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="job", actor="automation-operator", authorized_by=approval_id,
        )
    assert caught.value.code == "authorization_consumed"
    assert dict(await db.fetchone(
        "SELECT COUNT(*) AS n FROM tasks WHERE metadata LIKE '%manual_run%'"
    ))["n"] == 1

    # A fresh specialist approval outside its durable window is refused before
    # any task is created.
    stale = await _approved_specialist_card(
        env, "schedule_run_now", {"name": "job"}
    )
    env.clock.advance(seconds=16 * 60)
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="job", actor="automation-operator", authorized_by=stale,
        )
    assert caught.value.code == "invalid_authorization"
    assert dict(await db.fetchone(
        "SELECT COUNT(*) AS n FROM tasks WHERE metadata LIKE '%manual_run%'"
    ))["n"] == 1


async def test_stale_live_authorization_lease_can_be_reclaimed(env):
    """N3(a): the claim itself is time bounded, not a permanent lock."""
    await _create_operator(env, name="job", schedule="1h", prompt="run")
    card = await _approved_edit_card(env)
    approval_id = card["approval_id"]
    stale_at = (NOW - timedelta(seconds=301)).isoformat()
    await db.execute(
        "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
        "'$.live_authorization_claim', json_object('token',?,'at',?)) WHERE id=?",
        ("old-lease", stale_at, approval_id),
    )
    run = await env.service.run_now(
        name="job", actor="chat:web", turn=_chat("tui"),
        authorized_by=approval_id,
    )
    assert run["status"] == "running"
    markers = await _live_authorization_markers(approval_id)
    assert markers["used_at"] and markers["claim"] is None


async def test_live_action_beyond_lease_ttl_cannot_be_reclaimed(env, monkeypatch):
    """M4: a long live action keeps its lease; only a crashed worker's is stale."""
    await _create_operator(env, name="slow-job", schedule="1h", prompt="run")
    card = await _approved_edit_card(env, name="slow-job")
    approval_id = card["approval_id"]
    started, release = asyncio.Event(), asyncio.Event()
    original_create = env.engine.create

    async def slow_create(*args, **kwargs):
        started.set()
        await release.wait()
        return await original_create(*args, **kwargs)

    monkeypatch.setattr(env.engine, "create", slow_create)
    first = asyncio.create_task(env.service.run_now(
        name="slow-job", actor="chat:web", turn=_chat("tui"),
        authorized_by=approval_id, request_key="slow-a",
    ))
    await started.wait()
    env.clock.advance(seconds=LIVE_AUTH_CLAIM_TTL_SECONDS + 1)

    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="slow-job", actor="chat:web", turn=_chat("tui"),
            authorized_by=approval_id, request_key="slow-b",
        )
    assert caught.value.code == "authorization_consumed"

    release.set()
    result = await first
    assert result["status"] == "running"
    markers = await _live_authorization_markers(approval_id)
    assert markers["used_at"] and markers["claim"] is None


async def test_lease_staleness_uses_numeric_expiry_epoch(env):
    """M5: SQL never compares ISO timestamp strings to decide staleness."""
    await _create_operator(env, name="epoch-job", schedule="1h", prompt="run")
    card = await _approved_edit_card(env, name="epoch-job")
    approval_id = card["approval_id"]
    await db.execute(
        "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
        "'$.live_authorization_claim', json_object('token',?,'at',?,'expires_at',?)) "
        "WHERE id=?",
        (
            "future-iso-past-expiry", (NOW + timedelta(minutes=5)).isoformat(),
            (NOW - timedelta(seconds=1)).timestamp(), approval_id,
        ),
    )
    claim_type = await db.fetchone(
        "SELECT typeof(json_extract(metadata,'$.live_authorization_claim.expires_at')) AS kind "
        "FROM approvals WHERE id=?", (approval_id,),
    )
    assert claim_type["kind"] == "real"
    # The numeric expiry wins even though the ISO 'at' still looks fresh.
    assert (await env.service.run_now(
        name="epoch-job", actor="chat:web", turn=_chat("tui"),
        authorized_by=approval_id,
    ))["status"] == "running"

    second = await _approved_edit_card(env, name="epoch-job")
    second_id = second["approval_id"]
    await db.execute(
        "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
        "'$.live_authorization_claim', json_object('token',?,'at',?,'expires_at',?)) "
        "WHERE id=?",
        (
            "past-iso-future-expiry", (NOW - timedelta(minutes=5)).isoformat(),
            (NOW + timedelta(minutes=5)).timestamp(), second_id,
        ),
    )
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="epoch-job", actor="chat:web", turn=_chat("tui"),
            authorized_by=second_id,
        )
    assert caught.value.code == "authorization_consumed"


async def test_claim_and_settle_use_the_injected_clock(env):
    """M6: no wall-clock reads in the lease path."""
    await _create_operator(env, name="clock-job", schedule="1h", prompt="run")
    card = await _approved_edit_card(env, name="clock-job")
    approval_id = card["approval_id"]
    assert (await env.service.run_now(
        name="clock-job", actor="chat:web", turn=_chat("tui"),
        authorized_by=approval_id,
    ))["status"] == "running"
    row = await db.fetchone(
        "SELECT json_extract(metadata,'$.live_authorization_used_at') AS used_at "
        "FROM approvals WHERE id=?", (approval_id,),
    )
    assert row["used_at"] == NOW.isoformat()


async def test_failed_run_and_noop_cancel_do_not_burn_single_use_cards(env):
    """N3(b): consume only after a durable effect, never on a no-op."""
    await _create_operator(env, name="job", schedule="1h", prompt="run")
    run_card = await _approved_edit_card(env)
    approval_id = run_card["approval_id"]

    await db.execute(
        "UPDATE schedules SET enabled=0, status='retired' WHERE name='job'"
    )
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.run_now(
            name="job", actor="chat:web", turn=_chat("tui"),
            authorized_by=approval_id,
        )
    assert caught.value.code == "schedule_disabled"
    markers = await _live_authorization_markers(approval_id)
    assert markers["used_at"] is None and markers["claim"] is None

    await db.execute(
        "UPDATE schedules SET enabled=1, status='active' WHERE name='job'"
    )
    run = await env.service.run_now(
        name="job", actor="chat:web", turn=_chat("tui"),
        authorized_by=approval_id,
    )
    assert run["status"] == "running"
    assert (await _live_authorization_markers(approval_id))["used_at"]

    # A cancel with no live task reports the no-op and leaves its card intact.
    await _create_operator(env, name="job2", schedule="1h", prompt="run")
    cancel_card = await _approved_edit_card(env, name="job2")
    cancel_id = cancel_card["approval_id"]
    noop = await env.service.cancel(
        name="job2", actor="chat:web", turn=_chat("tui"),
        authorized_by=cancel_id,
    )
    assert noop["status"] == "no_live_run"
    markers = await _live_authorization_markers(cancel_id)
    assert markers["used_at"] is None and markers["claim"] is None

    await env.service.run_now(name="job2", actor="operator:cli", turn=_operator())
    cancelled = await env.service.cancel(
        name="job2", actor="chat:web", turn=_chat("tui"),
        authorized_by=cancel_id,
    )
    assert cancelled["status"] == "cancelled"
    assert (await _live_authorization_markers(cancel_id))["used_at"]


async def test_disabled_row_guard_names_retired_state_not_paused(env):
    """N7: a retired/disabled row is not described as a paused row."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    pending = await env.service.update(
        name="job", arguments={"prompt": "b"}, actor="chat:web", turn=_chat("tui")
    )
    await db.execute(
        "UPDATE schedules SET enabled=0, status='retired' WHERE name='job'"
    )
    resolved = await _resolve(
        env, pending["card"]["approval_id"], choice="once",
        digest=pending["card"]["proposal_digest"],
    )
    assert resolved.status == "expired" and resolved.allowed is False
    assert "disabled or retired" in resolved.reason
    assert "paused or disabled" not in resolved.reason


async def test_recurring_card_can_be_answered_after_its_first_tick(env):
    pending = await env.service.create(
        {"name": "water", "schedule": "every day at 7:01am", "prompt": "Drink."},
        actor="chat:web", turn=_chat("tui"),
    )
    card = pending["card"]
    # The shown first instant has passed, but the recurring job still has
    # future occurrences and the approval timeout has not elapsed.
    env.clock.advance(seconds=120)
    resolved = await _resolve(
        env, card["approval_id"], choice="once", digest=card["proposal_digest"]
    )
    assert resolved.status == "approved"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='water'") is not None


async def test_one_shot_card_still_stales_after_its_instant(env):
    pending = await env.service.create(
        {"name": "dentist", "schedule": "in 3m", "prompt": "Call."},
        actor="chat:web", turn=_chat("tui"),
    )
    card = pending["card"]
    env.clock.advance(seconds=240)
    resolved = await _resolve(
        env, card["approval_id"], choice="once", digest=card["proposal_digest"]
    )
    assert resolved.status == "expired"
    assert resolved.decline_message == DECLINE_MESSAGES["stale_create"]
    assert await db.fetchone("SELECT id FROM schedules WHERE name='dentist'") is None


async def test_replayed_denial_tells_the_model_the_human_reason(env):
    arguments = {"name": "water", "schedule": "in 2h", "prompt": "Drink water."}
    pending = await env.service.create(
        arguments, actor="chat:web", turn=_chat("tui"),
        request_key="req-denied-with-reason",
    )
    card = pending["card"]
    await env.permissions.resolve_schedule_card(
        card["approval_id"], choice="deny", resolver="operator:local",
        confirm_proposal_digest=card["proposal_digest"],
        commit=env.service.commit, deny_reason="owner said no",
    )
    replay = await env.service.create(
        arguments, actor="chat:web", turn=_chat("tui"),
        request_key="req-denied-with-reason",
    )
    assert replay["status"] == "denied"
    assert replay["deny_reason"] == "owner said no"


async def test_create_card_discloses_catch_up_pinned_target_and_unlimited_runs(env):
    env.service.pinned_provider = "provider-x"
    env.service.pinned_model = "model-y"
    out = await env.service.create(
        {
            "name": "brief", "schedule": "every day at 8am", "prompt": "Brief.",
            "catch_up": False, "pinned": True,
        },
        actor="chat:web", turn=_chat("tui"),
    )
    body = out["card"]["body"]
    assert "runs forever" in body
    assert "Skips missed runs (at most one run after downtime)" in body
    assert "Always uses provider-x/model-y" in body


async def test_service_rejects_a_skill_the_live_registry_does_not_know(env):
    async def _skills():
        return [SimpleNamespace(name="maps", documentation="Map documentation.")]

    env.service.skills = SimpleNamespace(list=_skills)
    known = await env.service.create(
        {"name": "known", "schedule": "in 2h", "prompt": "Brief.", "skills": ["maps"]},
        actor="chat:web", turn=_chat("tui"),
    )
    assert known["status"] == "approval_required"

    with pytest.raises(ScheduleCompileError) as caught:
        await env.service.create(
            {"name": "ghost", "schedule": "in 2h", "prompt": "Brief.", "skills": ["ghost"]},
            actor="chat:web", turn=_chat("tui"),
        )
    assert caught.value.code == "unknown_skill"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='ghost'") is None


# --------------------------------------------------------------------------- tiers, undo, yolo


def _asked_turn(
    surface: str = "cli",
    request: str = "Please water the plants.",
    *,
    principal: str = "chat:web",
) -> TurnContext:
    return TurnContext(
        principal=principal,
        channel=surface,
        conversation_id="conv-a",
        surface=surface,
        origin=surface,
        source="chat",
        user_request=request,
    )


async def test_create_audit_records_the_capability_tier(env):
    saved = await env.service.create(
        {"name": "tiered", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(),
    )
    assert saved["status"] == "created"
    row = await db.fetchone(
        "SELECT metadata FROM audit_log WHERE action='schedule.created'"
    )
    metadata = json.loads(row["metadata"])
    assert metadata["tier"] == "T1"
    assert metadata["tier_reason"] == "the user asked for it in this turn"


async def test_card_audit_records_the_capability_tier(env):
    out = await env.service.create(
        {"name": "tiered-card", "schedule": "1h", "prompt": "Water the plants."},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    row = await db.fetchone(
        "SELECT metadata FROM approvals WHERE id=?", (out["approval_id"],)
    )
    metadata = json.loads(row["metadata"])
    assert metadata["tier"] == "T3"
    assert metadata["tier_reason"] == "inherits the agent's full tool scope"
    audit = await db.fetchone(
        "SELECT metadata FROM audit_log WHERE action='schedule.consent.request'"
    )
    consent = json.loads(audit["metadata"])
    assert consent["tier"] == "T3"
    assert consent["tier_reason"] == "inherits the agent's full tool scope"


async def test_no_card_save_carries_a_structured_undo_line(env):
    out = await env.service.create(
        {"name": "undoable", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:cli", turn=_asked_turn(surface="cli"),
    )
    assert out["status"] == "created"
    assert out["tell_user"] == (
        f'Scheduled "undoable" ({out["message"]}). '
        f"Undo: /schedule remove {out['schedule_id']}"
    )
    # The undo target is the durable job, not a name that could be reused.
    row = await db.fetchone(
        "SELECT id FROM schedules WHERE name='undoable'"
    )
    assert row["id"] == out["schedule_id"]


async def test_a_card_path_has_no_undo_line(env):
    out = await env.service.create(
        {"name": "carded", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    assert "tell_user" not in out


async def test_operator_create_has_no_undo_line(env):
    out = await _create_operator(env, name="ops-undo", schedule="1h", prompt="check")
    assert out["status"] == "created"
    assert "tell_user" not in out


async def test_undo_hint_never_appears_for_an_unsaved_job() -> None:
    from leo.schedules.outcome import ScheduleOutcome, undo_hint

    assert undo_hint(ScheduleOutcome(operation="create", status="approval_required",
                                     name="x", schedule_id="sch_x")) is None
    assert undo_hint(ScheduleOutcome(operation="create", status="created", name="x")) is None
    # Arbitrary text is never parsed into an undo affordance.
    assert undo_hint("Undo: /schedule remove sch_evil") is None


async def test_yolo_does_not_skip_a_t3_schedule_card(env):
    env.settings.security.approval_mode = "off"
    out = await env.service.create(
        {"name": "yolo-script", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    assert out["approval_id"]
    assert await db.fetchone("SELECT id FROM schedules WHERE name='yolo-script'") is None


async def test_yolo_t1_no_card_save_records_undo_and_audit(env):
    env.settings.security.approval_mode = "off"
    out = await env.service.create(
        {"name": "yolo-t1", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="cli"),
    )
    assert out["status"] == "created"
    assert "Undo: /schedule remove" in out["tell_user"]
    row = await db.fetchone(
        "SELECT metadata FROM audit_log WHERE action='schedule.created'"
    )
    assert json.loads(row["metadata"])["tier"] == "T1"


async def test_yolo_t3_cli_leaves_the_proposal_pending(env):
    """YOLO/approvals-off is not an authorization: with no card surface and a
    T3 job, nothing is saved, no undo line is offered and the durable proposal
    stays pending."""
    env.settings.security.approval_mode = "off"
    out = await env.service.create(
        {"name": "yolo-t3-cli", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required"
    assert out["card"] is None
    assert "tell_user" not in out
    assert await db.fetchone(
        "SELECT id FROM schedules WHERE name='yolo-t3-cli'"
    ) is None
    proposal = await db.fetchone("SELECT status FROM schedule_proposals")
    assert proposal["status"] == "pending"


async def test_t2_cli_leaves_the_proposal_pending(env):
    """A suggested-but-unasked job on a card-less surface waits for a decision;
    it is not committed just because no card can be shown."""
    out = await env.service.create(
        {"name": "t2-cli", "schedule": "1h", "prompt": "Check.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required"
    assert "tell_user" not in out
    assert await db.fetchone("SELECT id FROM schedules WHERE name='t2-cli'") is None


async def test_url_monitor_create_is_t3_on_the_card(env):
    out = await env.service.create(
        {"name": "watcher", "schedule": "1h", "prompt": "Check.",
         "monitor": "https://example.com/feed"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    row = await db.fetchone(
        "SELECT metadata FROM approvals WHERE id=?", (out["approval_id"],)
    )
    metadata = json.loads(row["metadata"])
    assert metadata["tier"] == "T3"
    assert metadata["tier_reason"] == "monitors a URL (network egress)"


async def test_retire_prefers_the_exact_id_over_a_schedule_named_like_it(env):
    """A schedule name must never shadow another schedule's id: the undo line
    names the id, and retiring it must hit that job and nothing else."""
    victim = await _create_operator(env, name="victim", schedule="1h", prompt="a")
    shadow = await _create_operator(
        env, name=victim["schedule_id"], schedule="1h", prompt="b"
    )
    legacy = await env.engine.create("legacy run", metadata={"schedule": "victim"})

    retired = await env.scheduler.retire(victim["schedule_id"])
    assert retired["id"] == victim["schedule_id"]
    assert retired["cancelled_runs"] == [legacy.id]
    assert await db.fetchone(
        "SELECT id FROM schedules WHERE id=?", (victim["schedule_id"],)
    ) is None
    assert await db.fetchone(
        "SELECT id FROM schedules WHERE id=?", (shadow["schedule_id"],)
    ) is not None


async def test_retire_cancels_legacy_tasks_keyed_by_schedule_name(env):
    """Older tasks carry only ``$.schedule`` (the name); retire cancels both."""
    created = await _create_operator(env, name="legacy-key", schedule="1h", prompt="a")
    queued = await env.engine.create("legacy run", metadata={"schedule": "legacy-key"})
    retired = await env.scheduler.retire(created["schedule_id"])
    assert retired["cancelled_runs"] == [queued.id]
    assert (await env.engine.get(queued.id)).status.value == "cancelled"


async def test_removing_a_schedule_cancels_its_pending_runs(env):
    """Definition removal also stops queued runs, for both metadata keyings."""
    created = await _create_operator(env, name="remove-runs", schedule="1h", prompt="a")
    queued = await env.engine.create(
        "queued run", metadata={"schedule_id": created["schedule_id"]}
    )
    legacy = await env.engine.create(
        "legacy run", metadata={"schedule": "remove-runs"}
    )
    removed = await env.service.remove(
        name="remove-runs", actor="operator:cli", turn=_operator()
    )
    assert removed["status"] == "removed"
    assert (await env.engine.get(queued.id)).status.value == "cancelled"
    assert (await env.engine.get(legacy.id)).status.value == "cancelled"


async def test_mcp_roster_is_resolved_when_the_tier_is_computed(env):
    """MCP tools register after the service is wired, so the roster is lazy."""
    roster: list[str] = []
    env.service.mcp_tools = lambda: list(roster)
    roster.append("mcp_late_tool")
    out = await env.service.create(
        {"name": "late-mcp", "schedule": "1h", "prompt": "Check.",
         "enabled_toolsets": ["mcp_late_tool"]},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    row = await db.fetchone(
        "SELECT metadata FROM approvals WHERE id=?", (out["approval_id"],)
    )
    metadata = json.loads(row["metadata"])
    assert metadata["tier"] == "T3"
    assert metadata["tier_reason"] == "uses MCP tools"


async def test_resolution_audit_carries_the_tier_and_reason(env):
    out = await env.service.create(
        {"name": "resolve-tier", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("tui"),
    )
    resolved = await _resolve(
        env, out["approval_id"], choice="once",
        digest=out["card"]["proposal_digest"],
    )
    assert resolved.status == "approved"
    row = await db.fetchone(
        "SELECT metadata FROM audit_log WHERE action='schedule:create' "
        "AND json_extract(metadata,'$.resolver') IS NOT NULL "
        "ORDER BY id DESC LIMIT 1"
    )
    metadata = json.loads(row["metadata"])
    assert metadata["tier"] == "T3"
    assert metadata["tier_reason"] == "inherits the agent's full tool scope"


async def test_mcp_server_roster_is_resolved_when_the_tier_is_computed(env):
    """A callable server roster is read at tier time, not snapshotted at boot."""
    env.service.mcp_servers = lambda: ["late-server"]
    out = await env.service.create(
        {"name": "late-server-job", "schedule": "1h", "prompt": "Check.",
         "enabled_toolsets": ["late-server"]},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    row = await db.fetchone(
        "SELECT metadata FROM approvals WHERE id=?", (out["approval_id"],)
    )
    metadata = json.loads(row["metadata"])
    assert metadata["tier"] == "T3"
    assert metadata["tier_reason"] == "uses MCP tools"


async def test_an_edit_judges_the_recorded_consent_not_todays_origin(env):
    """A stored Telegram T1 job edited from CLI must not look T3 already."""
    saved = await env.service.create(
        {"name": "tg-job", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:web", turn=_asked_turn(surface="telegram"),
    )
    assert saved["status"] == "approval_required" and saved["card"] is not None
    resolved = await _resolve(
        env, saved["approval_id"], choice="once",
        digest=saved["card"]["proposal_digest"],
    )
    assert resolved.status == "approved"
    out = await env.service.update(
        name="tg-job",
        arguments={
            "monitor": "https://example.com/feed",
            "enabled_toolsets": ["terminal"],
        },
        actor="chat:web", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required"
    assert out["card"] is None
    row = await db.fetchone("SELECT config FROM schedules WHERE name='tg-job'")
    execution = json.loads(row["config"]).get("execution") or {}
    assert not execution.get("monitor")


async def test_a_url_monitor_cannot_become_a_script_monitor_without_a_card(env, tmp_path):
    """A monitor script is a subprocess with OS privileges, not an HTTP fetch."""
    script = tmp_path / "mon.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    await _create_operator(
        env, name="url-watch", schedule="1h", prompt="a",
        monitor="https://example.com/feed",
    )
    out = await env.service.update(
        name="url-watch", arguments={"monitor": str(script)},
        actor="chat:web", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required"
    assert out["card"] is None
    row = await db.fetchone("SELECT config FROM schedules WHERE name='url-watch'")
    stored = json.loads(row["config"])
    assert (stored.get("execution") or {}).get("monitor") == "https://example.com/feed"
    consent = stored.get("consent") or {}
    assert (consent.get("fingerprint") or {}).get("monitor") == (
        "url:https://example.com/feed"
    )


async def test_a_non_raising_edit_is_isolated_from_todays_origin(env):
    """Delivery is compared as stored identities, not against today's origin."""
    created = await env.service.create(
        {"name": "remote", "schedule": "1h", "prompt": "a"},
        actor="operator:cli",
        turn=TurnContext(
            principal="operator:cli", channel="telegram", surface="telegram",
            conversation_id="tg-1", origin="telegram", source="operator",
        ),
    )
    assert created["status"] == "created"
    # The stored delivery (Telegram) is not this CLI turn's origin, but the
    # edit changes only the prompt, so nothing was raised.
    out = await env.service.update(
        name="remote", arguments={"prompt": "b"},
        actor="chat:web", turn=_chat("cli"),
    )
    assert out["status"] == "updated"
    assert out["card"] is None


async def test_a_squatted_name_ends_the_approved_card_honestly(env):
    """A create card whose name was taken at commit time is not left pending."""
    out = await env.service.create(
        {"name": "squat", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["card"] is not None
    # Another writer takes the name after the proposal reserved it (a direct
    # row write, as the reservation check in Scheduler._register would refuse).
    await db.execute(
        "INSERT INTO schedules(id,name,kind,expression,payload,enabled,next_run_at,"
        "created_at,status) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "squatter", "squat", "interval", "3600", "{}", 1,
            NOW.isoformat(), NOW.isoformat(), "active",
        ),
    )
    resolved = await _resolve(
        env, out["approval_id"], choice="session",
        digest=out["card"]["proposal_digest"],
    )
    assert resolved.status == "expired" and resolved.allowed is False
    assert resolved.decline_message == DECLINE_MESSAGES["duplicate_name"]
    approval = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (out["approval_id"],)
    )
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (out["proposal_id"],)
    )
    assert approval["status"] == "expired"
    assert proposal["status"] == "expired"
    # The grant inserted before the failed commit does not survive it.
    assert await db.fetchall("SELECT id FROM approval_grants") == []


async def test_a_preexisting_grant_survives_a_duplicate_name_decline(env):
    """A squatted create must not destroy a grant the human earned earlier."""
    first = await env.service.create(
        {"name": "granted", "schedule": "1h", "prompt": "a"},
        actor="chat:web", turn=_chat("tui"),
    )
    resolved = await _resolve(
        env, first["approval_id"], choice="session",
        digest=first["card"]["proposal_digest"],
    )
    assert resolved.grant_id
    earned = resolved.grant_id

    second = await env.service.create(
        {"name": "squat-grant", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("tui"),
    )
    await db.execute(
        "INSERT INTO schedules(id,name,kind,expression,payload,enabled,next_run_at,"
        "created_at,status) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "squatter-grant", "squat-grant", "interval", "3600", "{}", 1,
            NOW.isoformat(), NOW.isoformat(), "active",
        ),
    )
    declined = await _resolve(
        env, second["approval_id"], choice="session",
        digest=second["card"]["proposal_digest"],
    )
    assert declined.status == "expired"
    assert declined.decline_message == DECLINE_MESSAGES["duplicate_name"]
    # The pre-existing grant was reused, not created by this call: keep it.
    assert await db.fetchone(
        "SELECT id FROM approval_grants WHERE id=?", (earned,)
    ) is not None


async def test_a_lapsed_grant_is_not_revived_by_a_declined_card(env):
    """A squatted create must not resurrect a grant whose time had passed."""
    first = await env.service.create(
        {"name": "lapsed", "schedule": "1h", "prompt": "a"},
        actor="chat:web", turn=_chat("tui"),
    )
    resolved = await _resolve(
        env, first["approval_id"], choice="session",
        digest=first["card"]["proposal_digest"],
    )
    assert resolved.grant_id
    grant = await db.fetchone(
        "SELECT expires_at FROM approval_grants WHERE id=?", (resolved.grant_id,)
    )
    lapsed_expiry = grant["expires_at"]
    env.clock.advance(seconds=9 * 3600)  # a session grant lasts 8h

    second = await env.service.create(
        {"name": "squat-lapsed", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("tui"),
    )
    await db.execute(
        "INSERT INTO schedules(id,name,kind,expression,payload,enabled,next_run_at,"
        "created_at,status) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "squatter-lapsed", "squat-lapsed", "interval", "3600", "{}", 1,
            NOW.isoformat(), NOW.isoformat(), "active",
        ),
    )
    declined = await _resolve(
        env, second["approval_id"], choice="session",
        digest=second["card"]["proposal_digest"],
    )
    assert declined.status == "expired"
    assert declined.decline_message == DECLINE_MESSAGES["duplicate_name"]
    after = await db.fetchone(
        "SELECT expires_at FROM approval_grants WHERE id=?", (resolved.grant_id,)
    )
    assert after["expires_at"] == lapsed_expiry, "a lapsed grant stays lapsed"
    assert await env.permissions.has_live_schedule_create_grant(
        principal="chat:web", conversation_id="conv-a", profile="chat:web"
    ) is False
    # The undone renewal is traceable on the declined approval.
    row = await db.fetchone(
        "SELECT metadata FROM approvals WHERE id=?", (second["approval_id"],)
    )
    renewal = json.loads(row["metadata"])["grant_renewal"]
    assert renewal["grant_id"] == resolved.grant_id
    assert renewal["restored"] is True
    # No phantom approval.granted for a create that never committed.
    granted_events = [
        event for event in await env.events.history(limit=100)
        if event.topic == "approval.granted"
    ]
    assert len(granted_events) == 1


async def test_a_rename_collision_ends_the_edit_card_honestly(env):
    await _create_operator(env, name="alpha", schedule="1h", prompt="a")
    pending = await env.service.update(
        name="alpha", arguments={"name": "beta"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert pending["card"] is not None
    await _create_operator(env, name="beta", schedule="1h", prompt="b")
    resolved = await _resolve(
        env, pending["approval_id"], choice="once",
        digest=pending["card"]["proposal_digest"],
    )
    assert resolved.status == "expired" and resolved.allowed is False
    assert resolved.decline_message == DECLINE_MESSAGES["duplicate_name"]
    assert await db.fetchone("SELECT id FROM schedules WHERE name='alpha'") is not None


async def test_an_internal_agent_principal_cannot_resolve_a_schedule_card(env):
    out = await env.service.create(
        {"name": "agent-card", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["card"] is not None
    with pytest.raises(PermissionError, match="internal agent"):
        await env.permissions.resolve_approval(
            out["approval_id"], True, resolver="agent:automation"
        )
    approval = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (out["approval_id"],)
    )
    assert approval["status"] == "pending"


async def test_a_t3_job_gaining_a_monitor_still_needs_a_card(env):
    """Same tier is not the same capability: T3 -> T3 is compared by dimension."""
    await _create_operator(env, name="t3-job", schedule="1h", prompt="a")
    out = await env.service.update(
        name="t3-job", arguments={"monitor": "https://example.com/feed"},
        actor="chat:web", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required"
    assert out["card"] is None
    row = await db.fetchone("SELECT config FROM schedules WHERE name='t3-job'")
    assert not (json.loads(row["config"]).get("execution") or {}).get("monitor")


async def test_a_legacy_row_without_consent_errs_low(env):
    """No recorded consent: unknown delivery counts as local, never outward."""
    await env.scheduler.register_interval("legacy-job", 3600, "work")
    raised = await env.service.update(
        name="legacy-job", arguments={"monitor": "https://example.com/feed"},
        actor="chat:web", turn=_chat("cli"),
    )
    assert raised["status"] == "approval_required"
    plain = await env.service.update(
        name="legacy-job", arguments={"prompt": "b"},
        actor="chat:web", turn=_chat("cli"),
    )
    assert plain["status"] == "updated"


async def test_created_by_records_the_principal_not_the_tool_actor(env):
    saved = await env.service.create(
        {"name": "owned", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:telegram",
        turn=_asked_turn(surface="cli", principal="chat:web"),
    )
    assert saved["status"] == "created"
    row = await db.fetchone("SELECT created_by FROM schedules WHERE name='owned'")
    assert row["created_by"] == "chat:web"


async def test_cleanup_approvals_settles_a_schedule_proposal(env):
    out = await env.service.create(
        {"name": "stale", "schedule": "1h", "prompt": "Check."},
        actor="chat:cli", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required"
    env.clock.advance(seconds=25 * 3600)
    report = await env.permissions.cleanup_approvals(apply=True)
    assert out["approval_id"] in report["ids"]
    approval = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (out["approval_id"],)
    )
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (out["proposal_id"],)
    )
    assert approval["status"] == "expired"
    assert proposal["status"] == "expired"


async def test_a_failed_settle_rolls_back_the_schedule_expiry(env, monkeypatch):
    """The card and its proposal leave pending together or not at all."""
    out = await env.service.create(
        {"name": "atomic-expiry", "schedule": "1h", "prompt": "Check."},
        actor="chat:cli", turn=_chat("cli"),
    )
    assert out["status"] == "approval_required"
    env.clock.advance(
        seconds=float(env.settings.security.approval_timeout_seconds) + 10
    )

    async def broken_settle(row, status):
        raise RuntimeError("settle failed")

    monkeypatch.setattr(
        env.permissions, "_settle_schedule_proposal", broken_settle
    )
    with pytest.raises(RuntimeError, match="settle failed"):
        await env.permissions.expire_approval_if_stale(out["approval_id"])
    approval = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (out["approval_id"],)
    )
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (out["proposal_id"],)
    )
    assert approval["status"] == "pending"
    assert proposal["status"] == "pending"


async def test_generic_resolution_commits_a_presented_schedule_card(env):
    """The boolean legacy resolver maps to the least-authority consent."""
    out = await env.service.create(
        {"name": "generic", "schedule": "1h", "prompt": "Check."},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["card"] is not None
    decision = await env.permissions.resolve_approval(
        out["approval_id"], True, resolver="operator:local"
    )
    assert decision.allowed is True
    assert await db.fetchone("SELECT id FROM schedules WHERE name='generic'") is not None
    proposal = await db.fetchone(
        "SELECT status FROM schedule_proposals WHERE id=?", (out["proposal_id"],)
    )
    assert proposal["status"] == "committed"


async def test_a_rename_cannot_steal_a_reserved_or_active_name(env):
    await _create_operator(env, name="keep", schedule="1h", prompt="a")
    await _create_operator(env, name="taken", schedule="1h", prompt="b")
    reserved = await env.service.create(
        {"name": "reserved", "schedule": "1h", "prompt": "Check."},
        actor="chat:cli", turn=_chat("cli"),
    )
    assert reserved["status"] == "approval_required"

    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.update(
            name="keep", arguments={"name": "reserved"},
            actor="operator:cli", turn=_operator(),
        )
    assert caught.value.code == "duplicate_name"
    with pytest.raises(ScheduleServiceError) as caught:
        await env.service.update(
            name="keep", arguments={"name": "taken"},
            actor="operator:cli", turn=_operator(),
        )
    assert caught.value.code == "duplicate_name"
    row = await db.fetchone("SELECT name FROM schedules WHERE name='keep'")
    assert row["name"] == "keep"


async def test_edit_cards_carry_the_capability_tier(env):
    await _create_operator(env, name="editable", schedule="1h", prompt="a")
    out = await env.service.update(
        name="editable", arguments={"prompt": "b"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["card"] is not None
    row = await db.fetchone(
        "SELECT metadata FROM approvals WHERE id=?", (out["approval_id"],)
    )
    metadata = json.loads(row["metadata"])
    assert metadata["tier"] == "T3"
    assert metadata.get("tier_reason")


async def test_the_undo_line_target_retires_the_schedule_and_its_pending_runs(env):
    out = await env.service.create(
        {"name": "undo-me", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor="chat:cli", turn=_asked_turn(surface="cli"),
    )
    assert out["status"] == "created"
    assert out["tell_user"].endswith(f"/schedule remove {out['schedule_id']}")
    queued = await env.engine.create(
        "queued run", metadata={"schedule_id": out["schedule_id"]}
    )

    retired = await env.scheduler.retire(out["schedule_id"])
    assert retired["cancelled_runs"] == [queued.id]
    assert await db.fetchone(
        "SELECT id FROM schedules WHERE id=?", (out["schedule_id"],)
    ) is None
    assert (await env.engine.get(queued.id)).status.value == "cancelled"
    tombstone = await db.fetchone(
        "SELECT reason FROM schedule_tombstones WHERE schedule_id=?",
        (out["schedule_id"],),
    )
    assert tombstone["reason"] == "removed by operator"


async def _grant_always_edit(env, name: str = "job") -> None:
    out = await env.service.update(
        name=name, arguments={"prompt": "b"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    resolved = await _resolve(
        env, out["card"]["approval_id"], choice="always",
        digest=out["card"]["proposal_digest"],
    )
    assert resolved.status == "approved" and resolved.grant_id


async def test_always_edit_grant_saves_later_edit_without_card(env):
    """#315: the grant branch commits, audits, and creates no approval."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    await _grant_always_edit(env)
    approvals_before = await db.fetchall("SELECT id FROM approvals")

    out = await env.service.update(
        name="job", arguments={"prompt": "c"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "updated"
    assert out["card"] is None
    assert await db.fetchall("SELECT id FROM approvals") == approvals_before
    row = await db.fetchone("SELECT * FROM schedules WHERE name='job'")
    assert json.loads(row["payload"])["objective"] == "c"
    audit = await db.fetchone(
        "SELECT decision FROM audit_log WHERE action='schedule.updated' "
        "ORDER BY id DESC LIMIT 1"
    )
    assert audit["decision"] == "allowed"


async def test_always_edit_grant_never_covers_tier_raising_edit(env):
    """#315: widening what the job can do still gets a card."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    await _grant_always_edit(env)

    out = await env.service.update(
        name="job", arguments={"monitor": "https://example.com/feed"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"
    assert out["card"] is not None
    row = await db.fetchone("SELECT config FROM schedules WHERE name='job'")
    stored = json.loads(row["config"])
    assert not (stored.get("execution") or {}).get("monitor")


async def test_manual_mode_ignores_always_edit_grant(env):
    """#315: manual mode is the owner's kill switch for grants."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    await _grant_always_edit(env)
    row = await db.fetchone("SELECT id FROM schedules WHERE name='job'")
    assert await env.permissions.has_live_schedule_edit_grant(
        principal="chat:web", schedule_id=row["id"]
    )

    env.settings.security.approval_mode = "manual"
    assert not await env.permissions.has_live_schedule_edit_grant(
        principal="chat:web", schedule_id=row["id"]
    )
    out = await env.service.update(
        name="job", arguments={"prompt": "c"},
        actor="chat:web", turn=_chat("tui"),
    )
    assert out["status"] == "approval_required"


async def test_unattended_turn_never_uses_always_edit_grant(env):
    """#315 review: a scheduled turn on a card-capable surface must not
    silently save via the grant; the unattended check gates the branch."""
    await _create_operator(env, name="job", schedule="1h", prompt="a")
    await _grant_always_edit(env)

    scheduled = TurnContext(
        principal="chat:web", channel="tui", target="-10055",
        conversation_id="conv-a", surface="tui", origin="tui",
        source="scheduled",
    )
    out = await env.service.update(
        name="job", arguments={"prompt": "c"},
        actor="chat:web", turn=scheduled,
    )
    assert out["status"] == "approval_required"
    row = await db.fetchone("SELECT * FROM schedules WHERE name='job'")
    assert json.loads(row["payload"])["objective"] == "b"


@pytest.mark.parametrize("decision", ["once", "deny", "expire"])
async def test_telegram_delete_one_card_and_outcome(env, monkeypatch, decision):
    from leo.core import LeoApp
    from leo.security.approval_cards import presenting_cards_via

    target = "525083981"
    await env.service.create(
        {"name": "Fog watch", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor=target, turn=_asked_turn(principal=target),
    )
    adapter = _RecordingAdapter()
    await _notifying_env(env, monkeypatch, adapter)
    app = SimpleNamespace(
        permissions=env.permissions, gateway=SimpleNamespace(adapters={"telegram": adapter})
    )
    present = LeoApp._in_process_card_presenter(app, "telegram", target)
    with presenting_cards_via(present):
        pending = await env.service.remove(
            name="Fog watch", actor=target, turn=_telegram_turn(target=target, thread_id=None)
        )
    approval_id = pending["card"]["approval_id"]
    assert len(adapter.sent) == 1
    text = adapter.sent[0][1]
    assert "Fog Watch" in text and "Delete" in text and approval_id not in text
    assert pending["card"]["choices"] == ["once", "deny"]
    with pytest.raises(ValueError, match="not offered"):
        await _resolve(env, approval_id, choice="always", digest=pending["card"]["proposal_digest"])
    assert [b["text"] for row in adapter.markups[0]["inline_keyboard"] for b in row] == [
        "Delete", "Cancel"
    ]
    if decision != "expire":
        from leo.security.approval_cards import schedule_terminal_text

        result = await _resolve(
            env, approval_id, choice=decision, digest=pending["card"]["proposal_digest"]
        )
        updated = await env.permissions.get_schedule_card(approval_id)
        terminal = schedule_terminal_text(updated, status=result.status)
        assert terminal.endswith("Deletion approved" if decision == "once" else "Cancelled")
        remaining = await db.fetchone("SELECT id FROM schedules WHERE name='Fog watch'")
        assert (remaining is None) == (decision == "once")
        return

    edits = []

    async def edit(chat, message, body, markup, **kwargs):
        edits.append((chat, message, body, markup))
        return True

    adapter.edit_message_text = edit
    env.clock.advance(seconds=16 * 60)
    assert await env.permissions.expire_approval_if_stale(approval_id)
    assert len(adapter.sent) == len(edits) == 1
    assert edits[0][:2] == (target, "1")
    assert "Expired" in edits[0][2]
    assert edits[0][3] == {"inline_keyboard": []}
    assert await db.fetchone("SELECT id FROM schedules WHERE name='Fog watch'")


async def test_private_telegram_failed_presentation_falls_back_once(env, monkeypatch):
    from leo.security.approval_cards import presenting_cards_via

    adapter = _RecordingAdapter()
    await _notifying_env(env, monkeypatch, adapter)

    async def failed(approval_id, surface):
        return False

    with presenting_cards_via(failed), pytest.raises(PermissionError):
        await env.service.create(
            {"name": "water", "schedule": "every day at 8am", "prompt": "Drink water."},
            actor="525083981", turn=_telegram_turn(target="525083981", thread_id=None),
        )
    assert len(adapter.sent) == 1
    assert adapter.markups == [None]
    assert "Notification only" in adapter.sent[0][1]


async def test_long_telegram_edit_keeps_instructions_in_expandable_details(env, monkeypatch):
    import httpx

    from leo.core import LeoApp
    from leo.integrations.messaging import TelegramAdapter
    from leo.security.approval_cards import presenting_cards_via, schedule_terminal_text

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    target = "525083981"
    await env.service.create(
        {"name": "Daily check", "schedule": "1h", "prompt": "Water the plants.",
         "enabled_toolsets": []},
        actor=target, turn=_asked_turn(principal=target),
    )
    prompt = "🌱 Check the plants. " * 40 + "Keep the final instruction."
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = TelegramAdapter(client=client, require_verification=False)
        app = SimpleNamespace(
            permissions=env.permissions, gateway=SimpleNamespace(adapters={"telegram": adapter})
        )
        with presenting_cards_via(LeoApp._in_process_card_presenter(app, "telegram", target)):
            out = await env.service.update(
                name="Daily check", arguments={"prompt": prompt}, actor=target,
                turn=_telegram_turn(target=target, thread_id=None),
            )

    assert len(seen) == 1
    payload = seen[0]
    entity, = payload["entities"]
    assert entity["type"] == "expandable_blockquote"
    raw = payload["text"].encode("utf-16-le")
    split = entity["offset"] * 2
    header = raw[:split].decode("utf-16-le")
    assert "Update instructions?" in header and "minutes" in header and len(header) < 180
    assert raw[split:].decode("utf-16-le") == out["card"]["body"]
    assert prompt in out["card"]["body"]
    assert len(raw[split:]) == entity["length"] * 2
    assert "parse_mode" not in payload and payload["reply_markup"]["inline_keyboard"]
    card = await env.permissions.get_schedule_card(out["card"]["approval_id"])
    assert card.choices == ["once", "always", "deny"]
    assert prompt in schedule_terminal_text(card, status="expired")
    terminal = schedule_terminal_text(card, status="expired", telegram=True)
    assert "expired" in terminal and prompt not in terminal

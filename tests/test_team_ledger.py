"""Durable engineering-team ledger: idempotent signals, affinity and history."""

from __future__ import annotations

import pytest

from leo import db
from leo.team import ItemKind, ItemSource, ItemState, Priority, TeamLedger, TeamSignal


@pytest.fixture
async def ledger(tmp_path):
    db.set_db_path(tmp_path / "team.db")
    await db.initialize()
    yield TeamLedger()


def _signal(signal_id: str = "pr:opened", **overrides) -> TeamSignal:
    values = {
        "source": ItemSource.GITHUB,
        "external_key": "shoaibyazdani/leo-agent#212",
        "kind": ItemKind.PR_REVIEW,
        "signal_id": signal_id,
        "title": "fix: thing",
        "url": "https://example.test/pr/212",
        "head_sha": "abc123",
    }
    values.update(overrides)
    return TeamSignal(**values)


async def test_signal_creates_one_item_and_replay_is_idempotent(ledger):
    item, created = await ledger.record_signal(_signal())
    assert created is True
    again, created_again = await ledger.record_signal(_signal())
    assert created_again is False
    assert again.id == item.id
    events = await ledger.history(item.id)
    assert len(events) == 1  # the duplicate signal appended nothing


async def test_new_signal_on_same_pr_appends_history_and_merges_payload(ledger):
    item, _ = await ledger.record_signal(_signal(payload={"labels": ["bug"]}))
    moved, created = await ledger.record_signal(
        _signal("pr:head:def456", head_sha="def456", payload={"labels": ["bug", "agent"]})
    )
    assert created is False
    assert moved.id == item.id
    assert moved.head_sha == "def456"
    assert moved.payload["labels"] == ["bug", "agent"]
    assert len(await ledger.history(item.id)) == 2


async def test_find_is_scoped_by_source_and_external_key(ledger):
    item, _ = await ledger.record_signal(_signal())
    assert (await ledger.find(ItemSource.GITHUB, "shoaibyazdani/leo-agent#212")).id == item.id
    assert await ledger.find(ItemSource.GITHUB, "other/repo#1") is None


async def test_assign_fixer_starts_a_round_and_is_the_affinity_record(ledger):
    item, _ = await ledger.record_signal(_signal())
    fixed = await ledger.assign_fixer(item.id, "agent_7f")
    assert fixed.state is ItemState.FIXING
    assert fixed.fixer_agent_id == "agent_7f"
    assert fixed.round == 1
    fixed_again = await ledger.assign_fixer(item.id, "agent_7f")
    assert fixed_again.round == 2


async def test_review_records_the_exact_head_and_verdict(ledger):
    item, _ = await ledger.record_signal(_signal())
    reviewed = await ledger.record_review(
        item.id, head_sha="abc123", verdict="changes_requested", reviewer_agent_id="agent_91"
    )
    assert reviewed.state is ItemState.CHANGES_REQUESTED
    assert reviewed.reviewed_sha == "abc123"
    assert reviewed.reviewer_agent_id == "agent_91"
    # Replaying the same review is a no-op event.
    await ledger.record_review(
        item.id, head_sha="abc123", verdict="changes_requested", reviewer_agent_id="agent_91"
    )
    reviews = [e for e in await ledger.history(item.id) if e.kind == "review"]
    assert len(reviews) == 1


async def test_approved_review_enters_verification(ledger):
    item, _ = await ledger.record_signal(_signal())
    reviewed = await ledger.record_review(item.id, head_sha="abc123", verdict="approved")
    assert reviewed.state is ItemState.VERIFYING


async def test_transition_updates_columns_and_rejects_unknown_fields(ledger):
    item, _ = await ledger.record_signal(_signal())
    moved = await ledger.transition(
        item.id, ItemState.TRIAGED, priority=Priority.P0, detail="urgent"
    )
    assert moved.state is ItemState.TRIAGED
    assert moved.priority is Priority.P0
    with pytest.raises(ValueError):
        await ledger.transition(item.id, ItemState.BLOCKED, not_a_column=1)


async def test_list_items_filters_by_state(ledger):
    first, _ = await ledger.record_signal(_signal())
    await ledger.record_signal(
        _signal("issue:opened", external_key="repo#9", kind=ItemKind.ISSUE_FIX)
    )
    await ledger.transition(first.id, ItemState.APPROVED)
    approved = await ledger.list_items(states=[ItemState.APPROVED])
    assert [item.id for item in approved] == [first.id]
    assert len(await ledger.list_items()) == 2

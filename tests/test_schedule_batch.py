"""Batched schedule-create cards: one card per tool round, per-job include.

Each job keeps its own durable proposal and digest binding; the card only
groups their presentation. An allow must name its jobs -- an absent or empty
selection is never read as "keep everything".
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.contracts import TurnContext
from leo.events import EventBus
from leo.security.approval_cards import (
    KIND_SCHEDULE_CREATE,
    ScheduleJob,
    batch_digest,
    parse_include,
)
from leo.security.permissions import PermissionManagerImpl
from leo.schedules.batch import schedule_round_tags
from leo.schedules.clock import FrozenClock
from leo.schedules.service import ScheduleService
from leo.schedules.store import ScheduleStore
from leo.tasks import DurableTaskEngine, Scheduler

NOW = datetime(2026, 11, 25, 7, 0, tzinfo=timezone.utc)


def _chat(surface: str = "tui", *, conversation_id: str = "conv-a") -> TurnContext:
    return TurnContext(
        principal="chat:web",
        channel=surface,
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


def _round_calls(*jobs: dict, prefix: str = "call") -> list[dict]:
    return [
        {"id": f"{prefix}-{index}", "name": "schedule_create", "arguments": dict(job)}
        for index, job in enumerate(jobs, 1)
    ]


def _tags(calls: list[dict]) -> dict[str, dict]:
    return schedule_round_tags(calls, [str(call["id"]) for call in calls])


async def _run_round(env, calls: list[dict], *, turn: TurnContext | None = None):
    tags = _tags(calls)
    results = []
    for call in calls:
        results.append(
            await env.service.create(
                dict(call["arguments"]),
                actor="chat:web",
                turn=turn or _chat("tui"),
                request_key=str(call["id"]),
                tool_call_id=str(call["id"]),
                round_scope=tags.get(str(call["id"])),
            )
        )
    return results


async def _resolve(
    env, approval_id: str, *, choice: str = "once", digest: str,
    include=None, resolver: str = "operator:local", deny_reason=None,
):
    return await env.permissions.resolve_schedule_card(
        approval_id,
        choice=choice,
        resolver=resolver,
        confirm_proposal_digest=digest,
        deny_reason=deny_reason,
        commit=env.service.commit,
        include=include,
    )


JOBS = (
    {"name": "pack", "schedule": "in 3h", "prompt": "Pack for Lisbon."},
    {"name": "taxi", "schedule": "in 4h", "prompt": "Leave for the airport."},
    {"name": "checkin", "schedule": "in 5h", "prompt": "Check in online."},
)


# --------------------------------------------------------------------- round tags


def test_round_tags_group_only_multiple_creates() -> None:
    one = _round_calls(JOBS[0])
    assert _tags(one) == {}
    calls = _round_calls(*JOBS)
    tags = _tags(calls)
    assert set(tags) == {"call-1", "call-2", "call-3"}
    assert tags["call-1"] is tags["call-2"] is tags["call-3"]
    assert [entry["call_id"] for entry in tags["call-1"]["entries"]] == [
        "call-1", "call-2", "call-3",
    ]


def test_round_tags_mirror_a_model_request_key() -> None:
    calls = _round_calls(
        {**JOBS[0], "request_key": "model-key"},
        JOBS[1],
    )
    entries = _tags(calls)["call-1"]["entries"]
    assert entries[0]["request_key"] == "model-key"
    assert entries[1]["request_key"] == "call-2"


def test_round_tags_ignore_non_create_calls() -> None:
    calls = _round_calls(*JOBS)
    calls.insert(1, {"id": "read", "name": "schedule_list", "arguments": {}})
    tags = _tags(calls)
    assert set(tags) == {"call-1", "call-2", "call-3"}


# ------------------------------------------------------------------ batched card


async def test_a_round_with_three_creates_shows_one_card(env):
    results = await _run_round(env, _round_calls(*JOBS))
    assert [item["status"] for item in results] == ["approval_required"] * 3
    card_ids = {item["approval_id"] for item in results}
    assert len(card_ids) == 1 and None not in card_ids
    assert [item["card"]["approval_id"] for item in results] == [card_ids.pop()] * 3

    rows = await db.fetchall("SELECT * FROM approvals")
    assert len(rows) == 1
    card = results[0]["card"]
    assert card["kind"] == KIND_SCHEDULE_CREATE
    assert len(card["jobs"]) == 3
    assert [job["index"] for job in card["jobs"]] == [1, 2, 3]
    assert card["proposal_digest"] == batch_digest(
        [ScheduleJob.model_validate(job) for job in card["jobs"]]
    )
    # Presentation happened once, after the whole round was on the card.
    assert rows[0]["shown_at"] and rows[0]["presented_surface"] == "tui"
    # Nothing saved yet; every job has its own pending proposal.
    assert await db.fetchall("SELECT id FROM schedules") == []
    proposals = await db.fetchall("SELECT id,status,digest FROM schedule_proposals")
    assert len(proposals) == 3 and {row["status"] for row in proposals} == {"pending"}


async def test_a_batched_round_keeps_the_origin_group_and_topic(env):
    """A multi-job round is announced where the round was proposed.

    The batch card is built by a different path than a single create; the
    notifier must still receive the origin chat and topic on its event.
    """
    seen: list[dict] = []

    def capture(event) -> None:
        seen.append(dict(event.payload))

    env.events.subscribe("approval.requested", capture)
    turn = TurnContext(
        principal="chat:web",
        channel="telegram",
        target="-100123456",
        thread_id="61",
        conversation_id="conv-a",
        surface="tui",
        origin="telegram",
        source="chat",
    )
    results = await _run_round(env, _round_calls(*JOBS), turn=turn)
    card = results[0]["card"]
    stored = await env.permissions.get_schedule_card(card["approval_id"])
    assert stored.origin_target == "-100123456"
    assert stored.origin_thread_id == "61"
    payload = next(
        item for item in seen if item.get("approval_id") == card["approval_id"]
    )
    assert payload["origin_channel"] == "telegram"
    assert payload["origin_target"] == "-100123456"
    assert payload["origin_thread_id"] == "61"


async def test_a_single_create_round_keeps_the_old_card(env):
    calls = _round_calls(JOBS[0])
    assert _tags(calls) == {}
    result = await env.service.create(
        dict(calls[0]["arguments"]),
        actor="chat:web",
        turn=_chat("tui"),
        request_key="call-1",
        tool_call_id="call-1",
        round_scope=None,
    )
    assert result["status"] == "approval_required"
    assert result["card"]["jobs"] == []


async def test_unchecking_one_saves_only_the_checked(env):
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    resolved = await _resolve(
        env, card["approval_id"], digest=card["proposal_digest"], include=[1, 3]
    )
    assert resolved.status == "approved"
    names = {row["name"] for row in await db.fetchall("SELECT name FROM schedules")}
    assert names == {"pack", "checkin"}
    proposals = {
        row["id"]: row["status"]
        for row in await db.fetchall("SELECT id,status FROM schedule_proposals")
    }
    job_ids = [job["proposal_id"] for job in card["jobs"]]
    assert proposals[job_ids[0]] == "committed"
    assert proposals[job_ids[1]] == "denied"
    assert proposals[job_ids[2]] == "committed"
    stored = await env.permissions.get_schedule_card(card["approval_id"])
    assert [job.status for job in stored.jobs] == ["approved", "left_out", "approved"]


async def test_unchecking_all_saves_nothing(env):
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    with pytest.raises(ValueError, match="no jobs were selected"):
        await _resolve(
            env, card["approval_id"], digest=card["proposal_digest"], include=[]
        )
    assert await db.fetchall("SELECT id FROM schedules") == []
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card["approval_id"],)
    )
    assert row["status"] == "pending"
    # A deny is the explicit way to keep none; it saves nothing either.
    denied = await _resolve(
        env, card["approval_id"], choice="deny", digest=card["proposal_digest"]
    )
    assert denied.status == "denied"
    assert await db.fetchall("SELECT id FROM schedules") == []
    statuses = {row["status"] for row in await db.fetchall("SELECT status FROM schedule_proposals")}
    assert statuses == {"denied"}


async def test_an_allow_without_include_is_refused(env):
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    with pytest.raises(ValueError, match="must name its include jobs"):
        await _resolve(env, card["approval_id"], digest=card["proposal_digest"])
    assert await db.fetchall("SELECT id FROM schedules") == []


@pytest.mark.parametrize(
    "include",
    [[0], [4], [1, 1], ["1"], [True], "1,2", [1.0]],
)
async def test_a_malformed_include_is_refused(env, include):
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    with pytest.raises(ValueError):
        await _resolve(
            env, card["approval_id"], digest=card["proposal_digest"], include=include
        )
    assert await db.fetchall("SELECT id FROM schedules") == []


async def test_a_digest_from_another_card_is_refused(env):
    first = (await _run_round(env, _round_calls(*JOBS)))[0]["card"]
    second = (
        await _run_round(env, _round_calls(
            {"name": "other", "schedule": "in 6h", "prompt": "Other."},
            {"name": "other2", "schedule": "in 7h", "prompt": "Other two."},
            prefix="other",
        ))
    )[0]["card"]
    with pytest.raises(ValueError, match="proposal digest mismatch"):
        await _resolve(
            env, first["approval_id"], digest=second["proposal_digest"], include=[1]
        )
    assert await db.fetchall("SELECT id FROM schedules") == []


async def test_a_tampered_job_list_is_refused(env):
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    stored = json.loads(
        (
            await db.fetchone(
                "SELECT card FROM approvals WHERE id=?", (card["approval_id"],)
            )
        )["card"]
    )
    # Point job 1 at another job's proposal: the card digest no longer binds.
    stored["jobs"][0]["proposal_id"] = stored["jobs"][1]["proposal_id"]
    await db.execute(
        "UPDATE approvals SET card=? WHERE id=?",
        (json.dumps(stored), card["approval_id"]),
    )
    with pytest.raises(ValueError, match="does not match its digest"):
        await _resolve(
            env, card["approval_id"], digest=card["proposal_digest"], include=[1]
        )
    assert await db.fetchall("SELECT id FROM schedules") == []


async def test_a_resolved_job_is_not_reshown_to_its_later_tool_call(env):
    calls = _round_calls(*JOBS)
    tags = _tags(calls)
    first = await env.service.create(
        dict(calls[0]["arguments"]), actor="chat:web", turn=_chat("tui"),
        request_key="call-1", tool_call_id="call-1", round_scope=tags["call-1"],
    )
    card = first["card"]
    # Before an answer, the sibling call reports the same card, never a new one.
    pending = await env.service.create(
        dict(calls[1]["arguments"]), actor="chat:web", turn=_chat("tui"),
        request_key="call-2", tool_call_id="call-2", round_scope=tags["call-2"],
    )
    assert pending["status"] == "approval_required"
    assert pending["approval_id"] == card["approval_id"]
    assert len(await db.fetchall("SELECT id FROM approvals")) == 1

    await _resolve(
        env, card["approval_id"], digest=card["proposal_digest"], include=[1]
    )
    # After the answer, the left-out call gets its honest decline and no card.
    answered = await env.service.create(
        dict(calls[1]["arguments"]), actor="chat:web", turn=_chat("tui"),
        request_key="call-2", tool_call_id="call-2", round_scope=tags["call-2"],
    )
    assert answered["status"] == "denied"
    assert answered["card"] is None
    assert len(await db.fetchall("SELECT id FROM approvals")) == 1


async def test_a_partial_card_is_closed_and_never_reoffered(env):
    """A card answered for a subset settles the rest; no pending card remains."""
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    await _resolve(
        env, card["approval_id"], digest=card["proposal_digest"], include=[2]
    )
    assert await env.permissions.schedule_cards(status="pending") == []
    assert await db.fetchall("SELECT id FROM approval_grants") == []
    names = [row["name"] for row in await db.fetchall("SELECT name FROM schedules")]
    assert names == ["taxi"]


async def test_batch_card_expires_at_its_earliest_one_shot(env):
    calls = _round_calls(
        {"name": "early", "schedule": "in 1h", "prompt": "Early."},
        {"name": "late", "schedule": "in 5h", "prompt": "Late."},
    )
    results = await _run_round(env, calls)
    card = results[0]["card"]
    row = await db.fetchone(
        "SELECT expires_at FROM approvals WHERE id=?", (card["approval_id"],)
    )
    assert card["shown_first_run"] is not None
    from leo.security.approval_cards import parse_instant

    first_run = parse_instant(card["shown_first_run"])
    expires = parse_instant(row["expires_at"])
    assert first_run is not None and expires is not None
    # The card expires no later than the earliest one-shot it showed.
    assert expires <= first_run
    assert first_run < NOW.replace(hour=9)


def test_parse_include_is_card_local() -> None:
    jobs = [
        ScheduleJob(index=1, name="a"),
        ScheduleJob(index=2, name="b"),
    ]
    assert parse_include([2, 1], jobs) == [1, 2]
    assert parse_include([], jobs) == []
    for bad in (None, [0], [3], [1, 1], [True], ["1"], 1):
        with pytest.raises(ValueError):
            parse_include(bad, jobs)


def test_a_legacy_card_without_jobs_still_projects() -> None:
    """Older single-job cards predate ``jobs``; they keep working unchanged."""
    from leo.security.approval_cards import card_from_row

    row = {
        "id": "apr_legacy",
        "status": "pending",
        "kind": KIND_SCHEDULE_CREATE,
        "digest": "legacy-digest",
        "card": json.dumps({
            "approval_id": "apr_legacy",
            "kind": KIND_SCHEDULE_CREATE,
            "title": "Schedule Water",
            "body": "Does: Drink water.",
            "choices": ["once", "session", "always", "deny"],
            "choice_labels": ["Allow", "Allow for this chat", "Always allow new jobs", "Deny"],
            "proposal_digest": "legacy-digest",
        }),
    }
    card = card_from_row(row)
    assert card.jobs == []
    assert card.view().jobs == []
    assert card.choices == ["once", "session", "always", "deny"]


async def test_a_job_resolved_elsewhere_cannot_be_reapproved(env):
    """A partly-answered card is not re-offered for a job already resolved."""
    from leo.security.approval_cards import ApprovalCard

    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    job_two = card["jobs"][1]
    proxy = ApprovalCard(
        approval_id="apr-proxy",
        kind=KIND_SCHEDULE_CREATE,
        proposal_id=job_two["proposal_id"],
        proposal_digest=job_two["proposal_digest"],
    )
    await env.service.commit(card=proxy, choice="once", resolver="operator:local")
    with pytest.raises(ValueError, match="already resolved"):
        await _resolve(
            env, card["approval_id"], digest=card["proposal_digest"], include=[2]
        )
    # Answering the rest still works and the already-resolved job is labelled
    # truthfully, not as "left out".
    await _resolve(
        env, card["approval_id"], digest=card["proposal_digest"], include=[1]
    )
    stored = await env.permissions.get_schedule_card(card["approval_id"])
    assert [job.status for job in stored.jobs] == ["approved", "approved", "left_out"]
    names = {row["name"] for row in await db.fetchall("SELECT name FROM schedules")}
    assert names == {"pack", "taxi"}


# ---------------------------------------------------- sibling secret preflight

# Built at runtime so secret scanners see no credential literal; the value
# still matches LEO's own api_key preflight pattern.
SECRET = "sk-" + uuid.uuid4().hex


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("skills", [SECRET]),
        ("enabled_toolsets", [SECRET]),
    ],
)
async def test_a_sibling_with_a_secret_in_a_non_prompt_field_is_never_reserved(
    env, field, value
):
    """A sibling's own executor preflight has not run yet.

    Reserving it from another call's handler would persist unscanned
    arguments and let the card commit a job its own call would refuse. It must
    never reach the card or a proposal, in any field -- not only the prompt.
    """
    calls = _round_calls(
        {"name": "pack", "schedule": "in 3h", "prompt": "Pack for Lisbon."},
        {
            "name": "leaky",
            "schedule": "in 4h",
            "prompt": "Check the deploy.",
            field: value,
        },
        {"name": "checkin", "schedule": "in 5h", "prompt": "Check in online."},
    )
    tags = _tags(calls)
    first = await env.service.create(
        dict(calls[0]["arguments"]),
        actor="chat:web",
        turn=_chat("tui"),
        request_key="call-1",
        tool_call_id="call-1",
        round_scope=tags["call-1"],
    )
    card = first["card"]
    assert [job["name"] for job in card["jobs"]] == ["pack", "checkin"]
    proposals = await db.fetchall("SELECT request_key, spec FROM schedule_proposals")
    assert {row["request_key"] for row in proposals} == {"call-1", "call-3"}
    assert all(SECRET not in str(row["spec"]) for row in proposals)

    # Fail-closed include semantics still hold: only the shown jobs commit.
    await _resolve(
        env, card["approval_id"], digest=card["proposal_digest"], include=[1, 2]
    )
    names = {row["name"] for row in await db.fetchall("SELECT name FROM schedules")}
    assert names == {"pack", "checkin"}


# ------------------------------------------------------- deny and expiry settle


async def test_a_full_deny_settles_every_job_and_reports_its_reason(env):
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    denied = await _resolve(
        env, card["approval_id"], choice="deny",
        digest=card["proposal_digest"], deny_reason="owner said no",
    )
    assert denied.status == "denied"
    assert denied.outcome == "denied \u2014 3 jobs were not created"
    assert await db.fetchall("SELECT id FROM schedules") == []
    statuses = {
        row["id"]: row["status"]
        for row in await db.fetchall("SELECT id,status FROM schedule_proposals")
    }
    assert set(statuses.values()) == {"denied"}
    stored = await env.permissions.get_schedule_card(card["approval_id"])
    assert [job.status for job in stored.jobs] == ["denied", "denied", "denied"]
    assert stored.deny_reason == "owner said no"
    # A later sibling call reports the human's denial, not a silent "left out".
    tags = _tags(_round_calls(*JOBS))
    again = await env.service.create(
        dict(JOBS[1]), actor="chat:web", turn=_chat("tui"),
        request_key="call-2", tool_call_id="call-2", round_scope=tags["call-2"],
    )
    assert again["status"] == "denied"
    assert again["deny_reason"] == "owner said no"


async def test_an_expired_card_settles_every_job(env):
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    past = (NOW - timedelta(minutes=1)).isoformat()
    await db.execute(
        "UPDATE approvals SET expires_at=? WHERE id=?",
        (past, card["approval_id"]),
    )
    expired = await env.permissions.wait_for_schedule_card(
        card["approval_id"], timeout=5
    )
    assert expired.status == "expired"
    assert [job.status for job in expired.jobs] == ["expired", "expired", "expired"]
    statuses = {
        row["status"]
        for row in await db.fetchall("SELECT status FROM schedule_proposals")
    }
    assert statuses == {"expired"}
    assert await db.fetchall("SELECT id FROM schedules") == []


async def test_a_late_expiry_never_overwrites_a_human_answer(env, monkeypatch):
    """The expiry re-checks the row it is about to settle.

    A stale read (pinned to the pre-answer row) must lose to the committed
    approval: no card rewrite, no ``system:expiry`` audit and no event.
    """
    results = await _run_round(env, _round_calls(*JOBS))
    card = results[0]["card"]
    stale_row = dict(await db.fetchone(
        "SELECT * FROM approvals WHERE id=?", (card["approval_id"],)
    ))
    await _resolve(
        env, card["approval_id"], digest=card["proposal_digest"], include=[2]
    )
    approved = await env.permissions.get_schedule_card(card["approval_id"])
    assert [job.status for job in approved.jobs] == [
        "left_out", "approved", "left_out",
    ]
    audit_before = len(await db.fetchall("SELECT id FROM audit_log"))

    async def stale_schedule_row(approval_id):
        return stale_row

    monkeypatch.setattr(env.permissions, "_schedule_row", stale_schedule_row)
    late = await env.permissions._expire_schedule_card(card["approval_id"])
    assert late.status == "approved"
    after = await env.permissions.get_schedule_card(card["approval_id"])
    assert [job.status for job in after.jobs] == [
        "left_out", "approved", "left_out",
    ]
    assert len(await db.fetchall("SELECT id FROM audit_log")) == audit_before
    statuses = {
        row["status"]
        for row in await db.fetchall("SELECT status FROM schedule_proposals")
    }
    assert statuses == {"committed", "denied"}

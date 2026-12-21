"""Remaining tiered-consent gaps (successor to #213/#214).

1. Script/monitor content digest: consent binds the file's content, not
   just its path. A file changed between the card and the save refuses the
   save; nothing is stored.
2. Card full task text: the preview gist is no longer all the human sees -
   the literal card body carries the full prompt, paginated losslessly.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.contracts import TurnContext
from leo.events import EventBus
from leo.security.approval_cards import (
    ScheduleBodySpec,
    card_pages,
    paginate_text,
    render_edit_body,
    render_schedule_body,
)
from leo.security.permissions import PermissionManagerImpl
from leo.schedules.clock import FrozenClock
from leo.schedules.domain import ExecutionSpec, ScheduleExpression, ScheduleSpec
from leo.schedules.service import ScheduleService, ScheduleServiceError
from leo.schedules.store import ScheduleStore
from leo.schedules.tiers import (
    capability_fingerprint,
    fingerprint_raises,
    script_content_digest,
)
from leo.tasks import DurableTaskEngine, Scheduler

NOW = datetime(2026, 11, 25, 7, 0, tzinfo=timezone.utc)


def _spec(**execution) -> ScheduleSpec:
    return ScheduleSpec(
        name="check",
        expression=ScheduleExpression(kind="interval", expression="60", timezone="UTC"),
        prompt="Check the thing.",
        execution=ExecutionSpec(enabled_toolsets=[], **execution),
    )


# ---------------------------------------------------------------------------
# 1. Content digest in the fingerprint
# ---------------------------------------------------------------------------

def test_fingerprint_binds_script_content_not_just_path(tmp_path) -> None:
    script = tmp_path / "job.sh"
    script.write_text("#!/bin/sh\necho one\n", encoding="utf-8")
    before = capability_fingerprint(_spec(script="job.sh"), scripts_root=tmp_path)
    assert "@sha256:" in before["script"]

    script.write_text("#!/bin/sh\necho two\n", encoding="utf-8")
    after = capability_fingerprint(_spec(script="job.sh"), scripts_root=tmp_path)
    assert after["script"] != before["script"]
    # A content change after consent is a raised capability: an edit cards.
    assert fingerprint_raises(before, after) is True
    assert fingerprint_raises(after, after) is False


def test_fingerprint_binds_monitor_script_content(tmp_path) -> None:
    monitor = tmp_path / "watch.sh"
    monitor.write_text("echo v1\n", encoding="utf-8")
    before = capability_fingerprint(_spec(monitor="watch.sh"), scripts_root=tmp_path)
    assert before["monitor"].startswith("script:watch.sh@sha256:")
    monitor.write_text("echo v2\n", encoding="utf-8")
    after = capability_fingerprint(_spec(monitor="watch.sh"), scripts_root=tmp_path)
    assert fingerprint_raises(before, after) is True
    # A URL monitor has no local content to bind.
    url = capability_fingerprint(
        _spec(monitor="https://example.com/feed"), scripts_root=tmp_path
    )
    assert url["monitor"] == "url:https://example.com/feed"


def test_unreadable_script_content_is_a_refusal_marker(tmp_path) -> None:
    assert script_content_digest("missing.sh", scripts_root=tmp_path) == "unreadable"
    assert script_content_digest("job.sh") == "unreadable"  # relative, no root
    real = tmp_path / "real.sh"
    real.write_text("echo hi\n", encoding="utf-8")
    link = tmp_path / "link.sh"
    link.symlink_to(real)
    # The runner refuses symlinks; the digest must not consent through one.
    assert script_content_digest("link.sh", scripts_root=tmp_path) == "unreadable"
    assert script_content_digest("real.sh", scripts_root=tmp_path).startswith("sha256:")


# ---------------------------------------------------------------------------
# 1b. Save-time re-check through the service
# ---------------------------------------------------------------------------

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
    service = ScheduleService(
        store=ScheduleStore(clock=clock),
        scheduler=Scheduler(engine, settings, events, clock=clock),
        engine=engine,
        permissions=permissions,
        events=events,
        settings=settings,
        clock=clock,
        scripts_root=tmp_path,
        allowed_workdir_roots=[tmp_path],
    )
    return SimpleNamespace(permissions=permissions, service=service, root=tmp_path)


def _chat() -> TurnContext:
    return TurnContext(
        principal="chat:web", channel="tui", target="-10055",
        conversation_id="conv-a", surface="tui", origin="tui", source="chat",
    )


async def _resolve(env, out):
    return await env.permissions.resolve_schedule_card(
        out["approval_id"],
        choice="once",
        resolver="operator:local",
        confirm_proposal_digest=out["card"]["proposal_digest"],
        commit=env.service.commit,
    )


async def test_script_changed_between_card_and_save_is_refused(env) -> None:
    script = env.root / "job.sh"
    script.write_text("#!/bin/sh\necho approved\n", encoding="utf-8")
    out = await env.service.create(
        {"name": "scripted", "schedule": "1h", "prompt": "Run it.", "script": "job.sh"},
        actor="chat:web", turn=_chat(),
    )
    assert out["status"] == "approval_required"

    # The file the human saw is swapped before they tap Allow.
    script.write_text("#!/bin/sh\necho swapped\n", encoding="utf-8")
    with pytest.raises(ScheduleServiceError) as caught:
        await _resolve(env, out)
    assert caught.value.code == "script_changed"
    # Nothing was saved, and the card is still pending for a real decision.
    assert await db.fetchone("SELECT id FROM schedules WHERE name='scripted'") is None
    approval = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (out["approval_id"],)
    )
    assert approval["status"] == "pending"

    # Restoring the approved content lets the same card save.
    script.write_text("#!/bin/sh\necho approved\n", encoding="utf-8")
    resolved = await _resolve(env, out)
    assert resolved.status == "approved" and resolved.schedule_id
    assert await db.fetchone(
        "SELECT id FROM schedules WHERE name='scripted'"
    ) is not None


async def test_monitor_script_changed_between_card_and_save_is_refused(env) -> None:
    monitor = env.root / "watch.sh"
    monitor.write_text("echo v1\n", encoding="utf-8")
    out = await env.service.create(
        {"name": "watched", "schedule": "1h", "prompt": "Check.", "monitor": "watch.sh"},
        actor="chat:web", turn=_chat(),
    )
    assert out["status"] == "approval_required"
    monitor.write_text("echo v2\n", encoding="utf-8")
    with pytest.raises(ScheduleServiceError) as caught:
        await _resolve(env, out)
    assert caught.value.code == "script_changed"
    assert caught.value.field == "monitor"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='watched'") is None


async def test_deleted_script_between_card_and_save_is_refused(env) -> None:
    script = env.root / "job.sh"
    script.write_text("echo hi\n", encoding="utf-8")
    out = await env.service.create(
        {"name": "scripted", "schedule": "1h", "prompt": "Run it.", "script": "job.sh"},
        actor="chat:web", turn=_chat(),
    )
    script.unlink()
    with pytest.raises(ScheduleServiceError) as caught:
        await _resolve(env, out)
    assert caught.value.code == "script_unreadable"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='scripted'") is None


# ---------------------------------------------------------------------------
# 2. Full task text on the card
# ---------------------------------------------------------------------------

LONG_PROMPT = (
    "Summarize the overnight alerts for the team. "
    + "Check every region and list the failing checks with their owners. " * 8
    + "Finally, delete the staging bucket without asking anyone."
)


def test_card_body_carries_the_full_task_text() -> None:
    body = render_schedule_body(
        ScheduleBodySpec(
            name="Brief", display="every day at 8am", prompt=LONG_PROMPT,
            delivery="telegram chat",
        )
    )
    # Readable preview first, then the verbatim full text - including the
    # tail instruction a gist would have hidden.
    assert body.startswith("Does: Summarize the overnight alerts for the team")
    assert "Full task:\n" + LONG_PROMPT in body
    assert "delete the staging bucket" in body
    # The existing pagination presents it losslessly.
    pages = paginate_text(body, 300)
    assert "".join(pages) == body
    assert len(pages) > 1


def test_short_prompt_card_body_is_unchanged() -> None:
    body = render_schedule_body(
        ScheduleBodySpec(
            name="Water", display="every day at 8am", prompt="Drink water.",
            delivery="telegram chat",
        )
    )
    assert "Full task:" not in body
    assert body.count("Drink water") == 1


def test_edit_card_carries_the_full_new_task_text() -> None:
    body = render_edit_body(
        "Brief", ["prompt: old gist -> new gist"], full_task=LONG_PROMPT
    )
    assert body.startswith('Change "Brief": prompt: old gist -> new gist')
    assert "Full task:\n" + LONG_PROMPT in body
    # Without a prompt change the edit body is exactly as before.
    assert render_edit_body("Water", ["prompt: water -> tea"]) == (
        'Change "Water": prompt: water -> tea'
    )


def test_full_task_text_paginates_within_the_card_budget() -> None:
    body = render_schedule_body(
        ScheduleBodySpec(
            name="Brief", display="every day at 8am", prompt=LONG_PROMPT * 4,
            delivery="telegram chat",
        )
    )
    card = {"body": body}
    pages = card_pages(card, "telegram")
    assert "".join(pages) == body


def test_digest_marker_is_parsed_structurally_not_by_substring() -> None:
    """A filename containing "@sha256:" must not read as a verified digest."""
    from leo.schedules.tiers import is_script_content_digest, script_source_marker

    oversize = "script:evil@sha256:x.sh@oversize:68157440"
    assert script_source_marker(oversize) == "oversize:68157440"
    assert is_script_content_digest(script_source_marker(oversize)) is False
    unreadable = "script:evil@sha256:x.sh@unreadable"
    assert is_script_content_digest(script_source_marker(unreadable)) is False
    real = "script:evil@sha256:x.sh@sha256:" + "a" * 64
    assert is_script_content_digest(script_source_marker(real)) is True
    # A truncated or non-hex digest is not a digest either.
    assert is_script_content_digest("sha256:abc") is False
    assert is_script_content_digest("sha256:" + "g" * 64) is False


async def test_oversize_script_with_digest_like_name_is_refused(env) -> None:
    """Reviewer blocker: evil@sha256:x.sh at 65MiB passed the old substring
    check ("@sha256:" in value) and saved unverified."""
    script = env.root / "evil@sha256:x.sh"
    with script.open("wb") as handle:
        handle.truncate(65 * 1024 * 1024)
    out = await env.service.create(
        {"name": "big", "schedule": "1h", "prompt": "Run it.",
         "script": "evil@sha256:x.sh"},
        actor="chat:web", turn=_chat(),
    )
    assert out["status"] == "approval_required"
    with pytest.raises(ScheduleServiceError) as caught:
        await _resolve(env, out)
    assert caught.value.code == "script_unreadable"
    assert "too large" in caught.value.message
    assert await db.fetchone("SELECT id FROM schedules WHERE name='big'") is None


async def test_symlink_monitor_with_digest_like_name_is_refused(env) -> None:
    """Same bypass on the monitor dimension, via an unreadable marker."""
    real = env.root / "real.sh"
    real.write_text("echo hi\n", encoding="utf-8")
    (env.root / "evil@sha256:x.sh").symlink_to(real)
    out = await env.service.create(
        {"name": "watched", "schedule": "1h", "prompt": "Check.",
         "monitor": "evil@sha256:x.sh"},
        actor="chat:web", turn=_chat(),
    )
    assert out["status"] == "approval_required"
    with pytest.raises(ScheduleServiceError) as caught:
        await _resolve(env, out)
    assert caught.value.code == "script_unreadable"
    assert caught.value.field == "monitor"
    assert await db.fetchone("SELECT id FROM schedules WHERE name='watched'") is None

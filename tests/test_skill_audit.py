"""The /skills audit report: totals, spread, dead weight and patch churn."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo.commands.builtins import _skill_audit, skills_command
from leo.commands.registry import CommandContext
from leo.events import EventBus
from leo.skills.registry import SkillRegistry


class _Registry:
    operator_principals = frozenset({"operator"})
    operator_surfaces = frozenset({"cli", "chat", "gateway", "api", "desktop"})


@pytest.fixture
async def env():
    settings = SimpleNamespace()
    events = EventBus()
    skills = SkillRegistry(events=events, permissions=None, actor="tester")
    await skills.ready()
    app = SimpleNamespace(skills=skills, _redact=lambda text: str(text))
    return SimpleNamespace(settings=settings, events=events, skills=skills, app=app)


def _ctx(env, argv: list[str]) -> CommandContext:
    return CommandContext(
        app=env.app, principal="operator", surface="cli", channel="cli",
        argv=argv, raw="/skills " + " ".join(argv), registry=_Registry(),
        conversation_id="conv-audit",
    )


def _row(name: str, *, views: int = 0, patches: int = 0, invocations: int = 0,
         created_by: str = "agent", state: str = "active") -> dict:
    return {
        "skill_name": name, "created_by": created_by, "views": views,
        "patches": patches, "invocations": invocations, "failures": 0,
        "state": state, "last_viewed_at": "2026-12-07T10:00:00+00:00" if views else None,
        "last_used_at": None, "last_patched_at": None,
    }


def test_audit_buckets_totals_and_ranking():
    rows = [
        _row("never", views=0),
        _row("light", views=3),
        _row("mid", views=10),
        _row("warm", views=20),
        _row("hot", views=40),
    ]
    report = _skill_audit(rows)
    assert report["skills"] == 5
    assert report["spread"] == {"never": 1, "1-4": 1, "5-14": 1, "15-29": 1, "30+": 1}
    assert report["totals"]["views"] == 73
    assert [item["skill"] for item in report["top"]] == ["hot", "warm", "mid", "light", "never"]
    assert report["never_viewed"] == ["never"]
    assert report["last_activity"] == "2026-12-07T10:00:00+00:00"


def test_audit_flags_churn_but_not_healthy_use():
    rows = [
        # Patched far more than read: the learning loop rewrites what it never uses.
        _row("churny", views=5, patches=50),
        # Frequently read and patched: healthy maintenance, not churn.
        _row("healthy", views=54, patches=27),
        # Rarely patched: below the churn floor.
        _row("quiet", views=1, patches=4),
    ]
    report = _skill_audit(rows)
    assert [item["skill"] for item in report["churn"]] == ["churny"]
    assert report["churn"][0]["patches"] == 50


def test_audit_counts_creators_and_states():
    rows = [
        _row("a", created_by="agent"),
        _row("b", created_by="agent", state="archived"),
        _row("c", created_by="native"),
        _row("d", created_by="imported"),
    ]
    report = _skill_audit(rows)
    assert report["by_creator"] == {"agent": 2, "native": 1, "other": 1}
    assert report["by_state"] == {"active": 3, "stale": 0, "archived": 1}


async def test_audit_command_reports_live_registry(env):
    from leo.contracts import SkillManifest

    await env.skills.register(SkillManifest(
        name="audit-me", description="Use when auditing.", category="test",
        documentation="# audit-me\n\nbody\n", created_by="agent",
    ))
    for _ in range(3):
        await env.skills.bump_usage("audit-me", "views")

    result = await skills_command(_ctx(env, ["audit"]))
    assert result.success and result.command == "skills"
    report = result.data
    assert report["totals"]["views"] == 3
    assert report["top"][0]["skill"] == "audit-me"
    assert report["by_creator"]["agent"] == 1
    assert report["spread"]["1-4"] == 1
    assert report["never_viewed"] == []


async def test_audit_command_reports_empty_usage(env):
    result = await skills_command(_ctx(env, ["audit"]))
    assert result.success
    assert "never viewed" in result.message
    assert result.data["skills"] == 0
    assert result.data["totals"]["views"] == 0

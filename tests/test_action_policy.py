"""Action policy layer: precedence, hardline floors, API, audit, bounded grants."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import RiskLevel, RiskReason
from leo.events import EventBus
from leo.security import policy as action_policy
from leo.security.permissions import PermissionManagerImpl, arguments_digest


@pytest.fixture
async def policy_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    permissions = PermissionManagerImpl(settings, EventBus())
    return SimpleNamespace(
        tmp_path=tmp_path, settings=settings, permissions=permissions
    )


@pytest.fixture
async def offline_app(monkeypatch):
    from leo.core import LeoApp
    from leo.interfaces import api as api_module

    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    app = LeoApp(settings)
    await app.initialize()
    monkeypatch.setattr(api_module, "_app", app)
    yield app
    await app.shutdown()


# -- precedence matrix ----------------------------------------------------


async def test_no_row_keeps_the_ordinary_tier(policy_env):
    decision = await action_policy.evaluate("shell", None, {"risk": RiskLevel.HIGH})
    assert decision.decision == "default"
    assert decision.source == "default"
    assert decision.rule is None


async def test_block_denies_even_with_a_covering_approval(policy_env):
    await action_policy.set_policy("shell", "block", actor="tester")
    decision = await action_policy.evaluate(
        "shell",
        None,
        {"risk": RiskLevel.MEDIUM, "grant_covered": True, "verified_approval": True},
    )
    assert decision.decision == "block"
    assert decision.source == "policy"
    assert decision.rule == "block"


async def test_ask_forces_an_approval_even_for_medium(policy_env):
    await action_policy.set_policy("shell", "ask", actor="tester")
    decision = await action_policy.evaluate("shell", None, {"risk": RiskLevel.MEDIUM})
    assert decision.decision == "ask"
    assert decision.requires_approval


async def test_allow_never_lowers_high_without_a_covering_grant(policy_env):
    await action_policy.set_policy("shell", "allow", actor="tester")
    high = await action_policy.evaluate("shell", None, {"risk": RiskLevel.HIGH})
    assert high.decision == "ask"
    covered = await action_policy.evaluate(
        "shell", None, {"risk": RiskLevel.HIGH, "grant_covered": True}
    )
    assert covered.decision == "allow"
    medium = await action_policy.evaluate("shell", None, {"risk": RiskLevel.MEDIUM})
    assert medium.decision == "allow"


async def test_unknown_vocabulary_is_rejected(policy_env):
    with pytest.raises(ValueError):
        await action_policy.evaluate("no_such_class")
    with pytest.raises(ValueError):
        await action_policy.set_policy("shell", "maybe", actor="tester")
    with pytest.raises(ValueError):
        await action_policy.set_policy("no_such_class", "ask", actor="tester")


# -- hardline floors ------------------------------------------------------


@pytest.mark.parametrize("action_class", sorted(action_policy.FLOOR_ACTION_CLASSES))
async def test_floor_classes_default_to_ask(policy_env, action_class):
    decision = await action_policy.evaluate(action_class, None, {"risk": RiskLevel.HIGH})
    assert decision.decision == "ask", action_class
    assert decision.source == "floor"


@pytest.mark.parametrize("action_class", sorted(action_policy.FLOOR_ACTION_CLASSES))
async def test_floor_classes_cannot_be_allowed(policy_env, action_class):
    await action_policy.set_policy(action_class, "allow", actor="tester")
    decision = await action_policy.evaluate(action_class, None, {"risk": RiskLevel.HIGH})
    assert decision.decision == "ask", action_class
    assert decision.rule == "allow"


@pytest.mark.parametrize("action_class", sorted(action_policy.FLOOR_ACTION_CLASSES))
async def test_floor_classes_never_mint_a_preapproval(policy_env, action_class):
    await action_policy.set_policy(action_class, "preapprove", actor="tester")
    decision = await action_policy.evaluate(
        action_class,
        str(policy_env.tmp_path),
        {
            "risk": RiskLevel.HIGH,
            "risk_trustable": True,
            "permissions": policy_env.permissions,
            "actor": "tester",
            "grant_action": f"tool:{action_class}",
            "arguments_digest": "digest",
        },
    )
    assert decision.decision == "ask", action_class
    assert decision.grant_id is None
    assert await db.fetchall("SELECT id FROM approval_grants") == []


async def test_floor_does_not_override_an_explicitly_disabled_gate(policy_env):
    decision = await action_policy.evaluate(
        "self_modify", None, {"risk": RiskLevel.HIGH, "approvals_required": False}
    )
    assert decision.decision == "default"


@pytest.mark.parametrize("action_class", sorted(action_policy.FLOOR_ACTION_CLASSES))
async def test_floor_classes_still_accept_a_stricter_block(policy_env, action_class):
    await action_policy.set_policy(action_class, "block", actor="tester")
    decision = await action_policy.evaluate(action_class, None, {"risk": RiskLevel.HIGH})
    assert decision.decision == "block"


async def test_hardline_shell_command_cannot_be_allowed(policy_env):
    await action_policy.set_policy("shell", "allow", actor="tester")
    decision = await action_policy.evaluate(
        "shell",
        None,
        {"risk": RiskLevel.HIGH, "command": "rm -rf /", "settings": policy_env.settings},
    )
    assert decision.decision == "block"
    assert decision.source == "floor"
    assert "hardline" in decision.reason


async def test_operator_deny_glob_cannot_be_allowed(policy_env):
    policy_env.settings.security.deny_commands = ["git push *"]
    await action_policy.set_policy("shell", "preapprove", actor="tester")
    decision = await action_policy.evaluate(
        "shell",
        None,
        {
            "risk": RiskLevel.MEDIUM,
            "command": "git push origin main",
            "settings": policy_env.settings,
        },
    )
    assert decision.decision == "block"
    assert "deny_commands" in decision.reason


async def test_path_floor_cannot_be_widened(policy_env):
    await action_policy.set_policy("file_write", "allow", actor="tester")
    decision = await action_policy.evaluate(
        "file_write",
        "/etc/passwd",
        {"risk": RiskLevel.HIGH, "path_violation": "path outside allowed roots"},
    )
    assert decision.decision == "block"
    assert decision.source == "floor"


# -- bounded grant minting ------------------------------------------------


async def test_preapprove_mints_a_bounded_grant(policy_env):
    await action_policy.set_policy(
        "shell",
        "preapprove",
        actor="tester",
        metadata={"ttl_seconds": action_policy.PREAPPROVE_MAX_SECONDS * 100},
    )
    digest = arguments_digest({"command": "pytest -q"})
    decision = await action_policy.evaluate(
        "shell",
        str(policy_env.tmp_path),
        {
            "risk": RiskLevel.HIGH,
            "risk_trustable": True,
            "permissions": policy_env.permissions,
            "actor": "tester",
            "grant_action": "tool:shell",
            "arguments_digest": digest,
        },
    )
    assert decision.decision == "allow"
    assert decision.grant_id
    row = await db.fetchone(
        "SELECT * FROM approval_grants WHERE id=?", (decision.grant_id,)
    )
    assert row["action"] == "tool:shell"
    assert row["granted_by"] == "tester"
    assert str(row["scope"]).startswith("policy:")
    created = datetime.fromisoformat(row["created_at"])
    expires = datetime.fromisoformat(row["expires_at"])
    lifetime = (expires - created).total_seconds()
    assert 0 < lifetime <= action_policy.PREAPPROVE_MAX_SECONDS


async def test_preapprove_refuses_without_delegation(policy_env):
    await action_policy.set_policy("shell", "preapprove", actor="tester")
    digest = arguments_digest({"command": "pytest -q"})
    decision = await action_policy.evaluate(
        "shell",
        str(policy_env.tmp_path),
        {
            "risk": RiskLevel.HIGH,
            "risk_trustable": False,
            "permissions": policy_env.permissions,
            "actor": "tester",
            "grant_action": "tool:shell",
            "arguments_digest": digest,
        },
    )
    assert decision.decision == "ask"
    assert decision.grant_id is None
    assert await db.fetchall("SELECT id FROM approval_grants") == []


async def test_preapprove_without_the_grant_service_degrades_to_ask(policy_env):
    await action_policy.set_policy("shell", "preapprove", actor="tester")
    decision = await action_policy.evaluate(
        "shell",
        str(policy_env.tmp_path),
        {"risk": RiskLevel.HIGH, "risk_trustable": True, "actor": "tester"},
    )
    assert decision.decision == "ask"
    assert decision.grant_id is None


# -- PermissionManager integration ---------------------------------------


async def test_ask_forces_medium_approval_and_a_resolved_retry(policy_env):
    await action_policy.set_policy("general", "ask", actor="tester")
    pending = await policy_env.permissions.authorize(
        "alice", "tool:unclassified", None, RiskLevel.MEDIUM
    )
    assert pending.requires_approval
    assert not pending.allowed
    assert pending.approval_id
    row = await db.fetchone(
        "SELECT risk, status FROM approvals WHERE id=?", (pending.approval_id,)
    )
    assert row["risk"] == "medium"
    assert row["status"] == "pending"

    await policy_env.permissions.resolve_approval(
        pending.approval_id, True, "approver"
    )
    retry = await policy_env.permissions.authorize(
        "alice",
        "tool:unclassified",
        None,
        RiskLevel.MEDIUM,
        approval_id=pending.approval_id,
    )
    assert retry.allowed
    assert retry.verified_approval


async def test_block_wins_over_a_valid_approval(policy_env):
    pending = await policy_env.permissions.authorize(
        "alice", "tool:whatever", None, RiskLevel.HIGH
    )
    assert pending.approval_id
    await policy_env.permissions.resolve_approval(
        pending.approval_id, True, "approver"
    )
    await action_policy.set_policy("general", "block", actor="tester")
    retry = await policy_env.permissions.authorize(
        "alice",
        "tool:whatever",
        None,
        RiskLevel.HIGH,
        approval_id=pending.approval_id,
    )
    assert not retry.allowed
    assert "action policy" in retry.reason


async def test_allow_does_not_bypass_a_high_approval(policy_env):
    await action_policy.set_policy("general", "allow", actor="tester")
    pending = await policy_env.permissions.authorize(
        "alice", "tool:high", None, RiskLevel.HIGH
    )
    assert pending.requires_approval
    assert not pending.allowed


async def test_ask_is_not_satisfied_by_the_smart_reviewer(policy_env):
    reviewed: list[dict] = []

    async def reviewer(**kwargs):
        reviewed.append(kwargs)
        return "allow", "looks fine"

    policy_env.permissions.set_reviewer(reviewer)
    policy_env.settings.security.approval_mode = "smart"
    policy_env.settings.security.reviewer_enabled = True
    await action_policy.set_policy("shell", "ask", actor="tester")
    pending = await policy_env.permissions.authorize(
        "alice",
        "tool:shell",
        str(policy_env.tmp_path),
        RiskLevel.HIGH,
        risk_reason=RiskReason("dev command", trustable=True),
        review_command="pytest -q",
        command_preview="pytest -q",
        arguments_digest=arguments_digest({"command": "pytest -q"}),
    )
    assert pending.requires_approval
    assert reviewed == []


async def test_ask_still_asks_in_yolo_mode(policy_env):
    policy_env.settings.security.approval_mode = "off"
    await action_policy.set_policy("general", "ask", actor="tester")
    pending = await policy_env.permissions.authorize(
        "alice", "tool:anything", None, RiskLevel.HIGH
    )
    assert pending.requires_approval
    assert pending.approval_id


async def test_preapprove_mints_through_the_permission_manager(policy_env):
    await action_policy.set_policy("shell", "preapprove", actor="tester")
    digest = arguments_digest({"command": "pytest -q"})
    decision = await policy_env.permissions.authorize(
        "alice",
        "tool:shell",
        str(policy_env.tmp_path),
        RiskLevel.HIGH,
        arguments_digest=digest,
        risk_reason=RiskReason("trusted dev command", trustable=True),
        command_preview="pytest -q",
    )
    assert decision.allowed
    row = await db.fetchone(
        "SELECT * FROM approval_grants WHERE scope LIKE 'policy:%'"
    )
    assert row is not None
    assert row["action"] == "tool:shell"


async def test_policy_cannot_widen_the_workspace_floor(policy_env):
    await action_policy.set_policy("file_write", "allow", actor="tester")
    outside = policy_env.tmp_path.parent / "outside.txt"
    decision = await policy_env.permissions.authorize(
        "alice", "tool:write_file", str(outside), RiskLevel.MEDIUM
    )
    assert not decision.allowed
    assert "outside allowed roots" in decision.reason


# -- durable rows and audit ----------------------------------------------


async def test_one_row_per_class_and_scope(policy_env):
    first = await action_policy.set_policy("shell", "ask", actor="a")
    second = await action_policy.set_policy("shell", "block", actor="b")
    assert first["id"] == second["id"]
    rows = await db.fetchall("SELECT id, decision FROM action_policies")
    assert len(rows) == 1
    assert rows[0]["decision"] == "block"
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO action_policies"
            "(id,created_at,updated_at,action_class,decision,scope,metadata) "
            "VALUES(?,?,?,?,?,?,?)",
            ("pol_dup", "now", "now", "shell", "ask", "operator", "{}"),
        )


async def test_every_change_writes_an_audit_row(policy_env):
    await action_policy.set_policy("shell", "ask", actor="operator:test")
    await action_policy.set_policy("shell", "block", actor="operator:test")
    rows = await db.fetchall(
        "SELECT * FROM audit_log WHERE action='policy.set' ORDER BY id"
    )
    assert len(rows) == 2
    first = json.loads(rows[0]["metadata"])
    second = json.loads(rows[1]["metadata"])
    assert first["previous"] is None and first["decision"] == "ask"
    assert second["previous"] == "ask" and second["decision"] == "block"
    assert rows[1]["actor"] == "operator:test"


# -- API ------------------------------------------------------------------


async def test_policies_api_auth_and_validation(offline_app, monkeypatch):
    from leo.interfaces import api as api_module

    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/policies")).status_code == 200
        assert (
            await client.put("/policies/nonsense", json={"decision": "ask"})
        ).status_code == 422
        assert (
            await client.put("/policies/shell", json={"decision": "maybe"})
        ).status_code == 422
        cross_site = await client.put(
            "/policies/shell",
            json={"decision": "ask"},
            headers={"origin": "http://evil.example"},
        )
        assert cross_site.status_code == 403
        ok = await client.put("/policies/shell", json={"decision": "ask"})
        assert ok.status_code == 200
        assert ok.json()["decision"] == "ask"
        listing = (await client.get("/policies")).json()
        assert [row["action_class"] for row in listing["policies"]] == ["shell"]

        monkeypatch.setenv("LEO_API_TOKEN", "secret-token")
        assert (await client.get("/policies")).status_code == 401
        headers = {"authorization": "Bearer secret-token"}
        assert (await client.get("/policies", headers=headers)).status_code == 200
        assert (
            await client.put("/policies/shell", json={"decision": "block"})
        ).status_code == 401
        authed = await client.put(
            "/policies/shell", json={"decision": "block"}, headers=headers
        )
        assert authed.status_code == 200

    rows = await db.fetchall("SELECT actor FROM audit_log WHERE action='policy.set'")
    assert rows
    assert {row["actor"] for row in rows} == {"api:local", "api:api-token"}


async def test_api_applies_a_model_proposal_only_with_its_approval(offline_app):
    from leo.interfaces import api as api_module
    from leo.tools import policy_tools

    proposal = await policy_tools._policy_propose(
        {"action_class": "shell", "decision": "block", "rationale": "tighten shell"},
        {"permissions": offline_app.permissions, "actor": "agent"},
    )
    assert proposal["applied"] is False
    assert proposal["approval_id"]
    assert await db.fetchall("SELECT id FROM action_policies") == []

    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        mismatch = await client.put(
            "/policies/shell",
            json={"decision": "ask", "approval_id": proposal["approval_id"]},
        )
        assert mismatch.status_code == 409
        applied = await client.put(
            "/policies/shell",
            json={"decision": "block", "approval_id": proposal["approval_id"]},
        )
        assert applied.status_code == 200
        assert applied.json()["decision"] == "block"
        row = await db.fetchone(
            "SELECT status FROM approvals WHERE id=?", (proposal["approval_id"],)
        )
        assert row["status"] == "approved"


async def test_policy_tools_register(offline_app):
    from leo.tools import policy_tools
    from leo.tools.registry import ToolRegistry

    registry = ToolRegistry()
    names = policy_tools.register(registry, services={})
    assert names == ["policy_list", "policy_propose"]
    assert {spec.name for spec in registry.list_specs()} == {"policy_list", "policy_propose"}
    listing = await policy_tools._policy_list({}, {})
    assert listing["policies"] == []
    assert "shell" in {item["name"] for item in listing["action_classes"]}

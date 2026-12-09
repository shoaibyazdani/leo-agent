"""Owner-only service tools: registration, refusals and the approval gate.

The supervisor is mocked at :mod:`leo.service_control`, so nothing here talks
to a real systemd/launchd. The approval test runs through the real
``ToolExecutorImpl`` and ``PermissionManagerImpl`` to prove a restart is HIGH
risk and cannot dispatch before a human approval.
"""

from __future__ import annotations

from typing import Any

import pytest

from leo.config import Settings
from leo.contracts import RiskLevel, ToolCall, TurnContext, turn_context
from leo.events import EventBus
from leo.security.permissions import PermissionManagerImpl
from leo.tools import service_tools
from leo.tools.executor import ToolExecutorImpl
from leo.tools.registry import ToolRegistry


def _turn(principal: str = "operator:cli", source: str = "chat") -> TurnContext:
    # The default is the operator's own session; generic channel senders
    # (`chat`, `channel:123`) are exercised explicitly by the refusal tests.
    return TurnContext(principal=principal, channel="cli", surface="cli", source=source)


def _ctx(*, actor: str = "operator:cli", depth: int = 0) -> dict[str, Any]:
    return {"actor": actor, "agent_depth": depth, "services": {}}


@pytest.fixture(autouse=True)
def _owner_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    # Describe a Linux host deterministically without touching sys.platform.
    class _App:
        platform = "linux"

    monkeypatch.setattr(service_tools, "_app", lambda ctx: _App())


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    service_tools.register(registry)
    return registry


# --------------------------------------------------------------------------- registration


def test_registration_and_specs() -> None:
    registry = _registry()
    specs = {spec.name: spec for spec in registry.list_specs()}
    assert set(specs) == set(service_tools.TOOL_NAMES)
    assert specs["service_restart"].risk is RiskLevel.HIGH
    assert specs["service_status"].risk is RiskLevel.LOW
    for spec in specs.values():
        assert spec.category == "ops"
        assert spec.resource_field == ""


# --------------------------------------------------------------------------- status


async def test_status_reports_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    snap = service_control_snapshot(running=True, pid=4321)
    monkeypatch.setattr(service_tools.service_control, "status", lambda **kw: snap)
    with turn_context(_turn()):
        out = await _registry().get("service_status").handler({}, _ctx())
    assert out["success"] is True
    assert out["pid"] == 4321 and out["running"] is True


def service_control_snapshot(*, running: bool, pid: int | None):
    from leo.service_control import ServiceSnapshot

    return ServiceSnapshot(
        manager="systemd", name="leo-agent.service", running=running, pid=pid,
        uptime_seconds=12.0, version="0.1.0" if running else None, detail="active",
    )


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    "turn,ctx,needle",
    [
        (_turn(principal="scheduled", source="scheduled"), _ctx(), "unattended"),
        (_turn(principal="agent:planner", source="agent"), _ctx(actor="agent:planner"), "delegated"),
        (_turn(principal="chat", source="chat"), _ctx(depth=1), "subagent"),
        (_turn(principal="chat", source="webhook"), _ctx(), "live owner turn"),
    ],
)
async def test_restart_refused_for_non_owner_turns(
    monkeypatch: pytest.MonkeyPatch, turn, ctx, needle
) -> None:
    called: list[Any] = []
    monkeypatch.setattr(
        service_tools.service_control, "restart", lambda **kw: called.append(kw) or {}
    )
    with turn_context(turn):
        out = await _registry().get("service_restart").handler({}, ctx)
    assert out["success"] is False
    assert needle in out["error"]
    assert called == [], "a refused turn must never touch the service"


@pytest.mark.parametrize(
    "turn,ctx,needle",
    [
        # `chat` is every chat turn, not the owner: any admitted sender gets it.
        (_turn(principal="chat", source="chat"), _ctx(actor="chat"), "owner principal"),
        (_turn(principal="channel:123456", source="chat"), _ctx(actor="channel:123456"), "owner principal"),
        # Loopback HTTP is admitted as `local`/`api-token` without proving the
        # owner, so the api source is refused outright.
        (_turn(principal="local", source="api"), _ctx(actor="api"), "live owner turn"),
        (_turn(principal="api-token", source="api"), _ctx(actor="api"), "live owner turn"),
    ],
)
async def test_restart_refused_for_generic_channel_principals(
    monkeypatch: pytest.MonkeyPatch, turn, ctx, needle
) -> None:
    called: list[Any] = []
    monkeypatch.setattr(
        service_tools.service_control, "restart", lambda **kw: called.append(kw) or {}
    )
    with turn_context(turn):
        out = await _registry().get("service_restart").handler({}, ctx)
    assert out["success"] is False
    assert needle in out["error"]
    assert called == [], "a non-owner principal must never touch the service"


@pytest.mark.parametrize(
    "principal,actor",
    [
        ("operator:cli", "operator:cli"),
        ("operator", "operator"),
        ("cli", "cli"),           # a local process on the owner's machine
        ("local", "local"),
    ],
)
async def test_restart_allowed_for_operator_and_local_cli(
    monkeypatch: pytest.MonkeyPatch, principal: str, actor: str
) -> None:
    called: list[Any] = []
    monkeypatch.setattr(
        service_tools.service_control, "restart",
        lambda **kw: called.append(kw) or {"restarted": True, "pid": 5},
    )
    source = "operator" if principal.startswith("operator") else "cli"
    with turn_context(_turn(principal=principal, source=source)):
        out = await _registry().get("service_restart").handler({}, _ctx(actor=actor))
    assert out["success"] is True
    assert len(called) == 1


def test_configured_owner_id_is_an_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    from leo.config import Settings

    settings = Settings()
    settings.security.notify.target = "123456"
    monkeypatch.setattr(service_tools, "_app_settings", lambda: settings)
    assert service_tools._owner_principal("channel:123456", "") is True
    # Another sender on the same channel is not.
    assert service_tools._owner_principal("channel:999999", "") is False
    # And `chat` alone is never the owner.
    assert service_tools._owner_principal("chat", "chat") is False


# --------------------------------------------------------------------------- restart


async def test_restart_owner_reports_new_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        service_tools.service_control, "restart",
        lambda **kw: {
            "manager": "systemd", "name": "leo-agent.service", "restarted": True,
            "stopped": True, "before_pid": 10, "pid": 11, "running": True,
            "version": "0.1.0", "error": None,
        },
    )
    with turn_context(_turn()):
        out = await _registry().get("service_restart").handler({}, _ctx())
    assert out["success"] is True
    assert out["pid"] == 11
    assert "restarted" in out["message"]


async def test_restart_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        service_tools.service_control, "restart",
        lambda **kw: {"manager": "systemd", "name": "leo-agent.service",
                      "restarted": False, "error": "boom"},
    )
    with turn_context(_turn()):
        out = await _registry().get("service_restart").handler({}, _ctx())
    assert out["success"] is False
    assert "boom" in out["message"]


# --------------------------------------------------------------------------- approval gate


def _executor(settings: Settings | None = None) -> ToolExecutorImpl:
    settings = settings or Settings()
    events = EventBus()
    permissions = PermissionManagerImpl(settings, events)
    return ToolExecutorImpl(_registry(), permissions, events, settings)


async def test_restart_requires_approval_before_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from leo.security.permissions import ApprovalRequired

    called: list[Any] = []
    monkeypatch.setattr(
        service_tools.service_control, "restart", lambda **kw: called.append(kw) or {}
    )
    executor = _executor()
    call = ToolCall(
        name="service_restart", arguments={}, actor="operator:cli",
        source="chat", principal="operator:cli",
    )
    with turn_context(_turn()):
        with pytest.raises(ApprovalRequired) as pending:
            await executor.execute(call)
    assert pending.value.approval_id
    assert called == [], "no dispatch before approval"


async def test_non_owner_chat_sender_is_refused_before_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generic chat sender may obtain a card, but never a restart.

    The executor parks the HIGH-risk approval for any live chat turn, so the
    card can exist; what must never happen is a dispatch. Resolving it runs
    the handler, which re-checks the owner allowlist and refuses this sender,
    leaving the service untouched.
    """
    from leo.security.permissions import ApprovalRequired

    called: list[Any] = []
    monkeypatch.setattr(
        service_tools.service_control, "restart", lambda **kw: called.append(kw) or {}
    )
    executor = _executor()
    sender = "channel:123456"
    call = ToolCall(
        name="service_restart", arguments={}, actor=sender,
        source="chat", principal=sender,
    )
    with turn_context(_turn(principal=sender, source="chat")):
        with pytest.raises(ApprovalRequired):
            await executor.execute(call)
    assert called == [], "nothing runs before the card is answered"
    # Even with the card answered, the handler refuses a non-owner sender.
    with turn_context(_turn(principal=sender, source="chat")):
        out = await _registry().get("service_restart").handler({}, _ctx(actor=sender))
    assert out["success"] is False
    assert "owner principal" in out["error"]
    assert called == []


async def test_service_logs_enforces_ops_read_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit grant policy denies service_logs without ops:read."""
    monkeypatch.setattr(
        service_tools.service_control, "logs",
        lambda lines, **kw: {"manager": "systemd", "lines": ["x"], "error": None},
    )
    settings = Settings()
    settings.security.grants = []  # explicit policy: nothing granted
    executor = _executor(settings)
    call = ToolCall(name="service_logs", arguments={"lines": 1}, actor="operator:cli")
    with turn_context(_turn()):
        denied = await executor.execute(call)
    assert denied.success is False
    assert denied.decision == "permission_denied"
    assert denied.metadata["missing_capabilities"] == ["ops:read"]

    settings.security.grants = ["ops:read"]
    with turn_context(_turn()):
        allowed = await executor.execute(call)
    assert allowed.success is True


async def test_status_needs_no_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        service_tools.service_control, "status",
        lambda **kw: service_control_snapshot(running=True, pid=5),
    )
    executor = _executor()
    call = ToolCall(
        name="service_status", arguments={}, actor="owner",
        source="chat", principal="chat",
    )
    with turn_context(_turn(principal="chat", source="chat")):
        result = await executor.execute(call)
    assert result.success is True

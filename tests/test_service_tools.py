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


def _turn(principal: str = "chat", source: str = "chat") -> TurnContext:
    return TurnContext(principal=principal, channel="cli", surface="cli", source=source)


def _ctx(*, actor: str = "owner", depth: int = 0) -> dict[str, Any]:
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
    with turn_context(_turn(principal="chat", source="chat")):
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
        name="service_restart", arguments={}, actor="owner",
        source="chat", principal="chat",
    )
    with turn_context(_turn(principal="chat", source="chat")):
        with pytest.raises(ApprovalRequired) as pending:
            await executor.execute(call)
    assert pending.value.approval_id
    assert called == [], "no dispatch before approval"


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

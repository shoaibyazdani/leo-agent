"""``/restart`` and ``leo service`` — restarting LEO without a shell.

The service could only be restarted by remembering systemd and the unit name.
Two surfaces now exist: the ``/restart`` slash command (delivery-safe: the
restart happens after the reply leaves) and ``leo service`` on the CLI.

These tests pin the two things that matter: the command is registered and
dispatches a DETACHED child (so the restart survives this process dying), and
it refuses cleanly when systemctl is not available.
"""

from __future__ import annotations

import sys
import types

import pytest

from leo.commands import builtins
from leo.commands.registry import CommandContext, CommandRegistry


def _context(registry: CommandRegistry) -> CommandContext:
    return CommandContext(
        app=None,
        principal="owner",
        surface="telegram",
        channel="telegram",
        argv=[],
        raw="/restart",
        registry=registry,
    )


def test_restart_is_registered():
    registry = CommandRegistry()
    builtins.register_builtins(registry)

    spec = registry.get("restart")

    assert spec is not None
    assert "reboot" in spec.aliases
    assert spec.handler is builtins.restart_command


async def test_restart_spawns_a_detached_child(monkeypatch):
    spawned: list[tuple[list[str], dict]] = []

    class _FakePopen:
        def __init__(self, argv, **kwargs):
            spawned.append((argv, kwargs))

    monkeypatch.setattr(builtins.subprocess, "Popen", _FakePopen)
    # Pin the supervisor: the real one depends on the host running the tests.
    monkeypatch.setattr(
        builtins.service_control, "resolve_target",
        lambda _platform=None: builtins.service_control.ServiceTarget(
            "systemd", "leo-agent.service", False,
        ),
    )
    # Hermetic: LEO_SERVICE_UNITS outranks LEO_SERVICE_UNIT, so an ambient copy
    # (the service env file sets it) would silently override the single unit
    # this test is about.
    monkeypatch.delenv("LEO_SERVICE_UNITS", raising=False)
    monkeypatch.setenv("LEO_SERVICE_UNIT", "leo-agent.service")
    monkeypatch.setenv("LEO_RESTART_DELAY_SECONDS", "3")

    registry = CommandRegistry()
    result = await builtins.restart_command(_context(registry))

    assert result.ok
    assert result.data["scheduled"] is True
    assert result.data["delay_seconds"] == 3
    argv, kwargs = spawned[0]
    assert argv[0] == "/bin/sh"
    assert "systemctl restart leo-agent.service" in argv[2]
    # The restart must outlive the process that asked for it.
    assert kwargs["start_new_session"] is True


async def test_restart_detaches_with_a_flag_on_windows(monkeypatch):
    """Windows has no setsid: the detached child is a creation flag there."""
    spawned: list[tuple[list[str], dict]] = []

    class _FakePopen:
        def __init__(self, argv, **kwargs):
            spawned.append((argv, kwargs))

    monkeypatch.setattr(builtins.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(builtins.os, "name", "nt")
    # _winapi only exists on Windows; stand in for its two creation flags.
    fake_winapi = types.SimpleNamespace(
        CREATE_NEW_PROCESS_GROUP=0x00000200, DETACHED_PROCESS=0x00000008,
    )
    monkeypatch.setitem(sys.modules, "_winapi", fake_winapi)
    monkeypatch.setattr(
        builtins.service_control, "resolve_target",
        lambda _platform=None: builtins.service_control.ServiceTarget(
            "desktop", "LEO desktop backend",
        ),
    )
    monkeypatch.setenv("LEO_SERVICE_UNIT", "ignored")
    monkeypatch.setenv("LEO_RESTART_DELAY_SECONDS", "3")

    registry = CommandRegistry()
    result = await builtins.restart_command(_context(registry))

    assert result.data["scheduled"] is True
    argv, kwargs = spawned[0]
    # The desktop branch re-enters Python, which then asks the shell to reload.
    assert argv[1] == "-c"
    assert "leo.service_control import restart" in argv[2]
    assert "start_new_session" not in kwargs
    assert kwargs["creationflags"] & 0x00000200  # CREATE_NEW_PROCESS_GROUP
    assert kwargs["creationflags"] & 0x00000008  # DETACHED_PROCESS


async def test_restart_uses_launchd_on_macos(monkeypatch):
    """macOS is supervised by launchd: restart must kickstart the LaunchAgent."""
    spawned: list[tuple[list[str], dict]] = []

    class _FakePopen:
        def __init__(self, argv, **kwargs):
            spawned.append((argv, kwargs))

    monkeypatch.setattr(builtins.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(
        builtins.service_control, "resolve_target",
        lambda _platform=None: builtins.service_control.ServiceTarget(
            "launchd", "com.leo.agent",
        ),
    )
    monkeypatch.delenv("LEO_SERVICE_UNITS", raising=False)
    monkeypatch.setenv("LEO_SERVICE_UNIT", "com.leo.agent")
    monkeypatch.setenv("LEO_RESTART_DELAY_SECONDS", "3")

    registry = CommandRegistry()
    result = await builtins.restart_command(_context(registry))

    assert result.data["scheduled"] is True
    argv, kwargs = spawned[0]
    assert argv[0] == "/bin/sh"
    # -k is what makes kickstart a restart, not a no-op on a running agent.
    assert "launchctl kickstart -k gui/" in argv[2]
    assert "com.leo.agent" in argv[2]
    assert kwargs["start_new_session"] is True


def test_restart_targets_prefers_explicit_multi_unit(monkeypatch):
    monkeypatch.setenv("LEO_SERVICE_UNITS", "leo-gateway.service, leo-ui.service ,leo-brain.service")
    monkeypatch.delenv("LEO_SERVICE_UNIT", raising=False)

    units, source = builtins._restart_targets()

    assert units == ["leo-gateway.service", "leo-ui.service", "leo-brain.service"]
    assert source == "LEO_SERVICE_UNITS"


def test_own_units_reads_this_process_cgroup(monkeypatch):
    monkeypatch.setattr(
        builtins.Path, "read_text",
        lambda self: "0::/system.slice/leo-brain.service\n",
        raising=False,
    )

    assert builtins._own_units() == ["leo-brain.service"]


def test_restart_never_restarts_the_disabled_leftover_by_accident(monkeypatch):
    """The regression: an unset env used to hardcode leo-agent.service.

    On this host that unit is disabled and cannot bind 8765, so restarting it
    restarted nothing and started a crash loop instead. Without an explicit
    setting the targets must come from the units we can actually see.
    """
    monkeypatch.delenv("LEO_SERVICE_UNIT", raising=False)
    monkeypatch.delenv("LEO_SERVICE_UNITS", raising=False)
    monkeypatch.setattr(builtins, "_active_leo_units", lambda: ["leo-ui.service"])
    monkeypatch.setattr(builtins, "_own_units", lambda: ["leo-brain.service"])

    units, source = builtins._restart_targets()

    assert source == "auto-detected"
    assert units == ["leo-brain.service", "leo-ui.service"]


async def test_restart_reports_honestly_without_a_service_manager(monkeypatch):
    monkeypatch.setattr(
        builtins.service_control, "resolve_target",
        lambda _platform=None: builtins.service_control.ServiceTarget("none", ""),
    )

    registry = CommandRegistry()
    result = await builtins.restart_command(_context(registry))

    assert result.data["scheduled"] is False
    assert "no service manager" in result.message

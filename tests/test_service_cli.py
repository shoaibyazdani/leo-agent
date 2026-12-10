"""``leo service status|logs|restart`` on the CLI, against a mocked supervisor."""

from __future__ import annotations

from typing import Any

from typer.testing import CliRunner

from leo import service_control
from leo.interfaces import cli as cli_mod
from leo.service_control import ServiceSnapshot


def _snapshot(*, running: bool = True, pid: int | None = 4321) -> ServiceSnapshot:
    return ServiceSnapshot(
        manager="systemd", name="leo-agent.service", running=running, pid=pid,
        uptime_seconds=30.0, version="0.1.0" if running else None, detail="active",
    )


def test_status_prints_snapshot(monkeypatch: Any) -> None:
    monkeypatch.setattr(service_control, "status", lambda: _snapshot())
    result = CliRunner().invoke(cli_mod.cli, ["service", "status"])
    assert result.exit_code == 0, result.output
    assert "4321" in result.output
    assert "leo-agent.service" in result.output


def test_logs_tails_lines(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        service_control, "logs",
        lambda lines: {"manager": "systemd", "name": "leo-agent.service",
                       "lines": ["a", "b"], "error": None},
    )
    result = CliRunner().invoke(cli_mod.cli, ["service", "logs", "2"])
    assert result.exit_code == 0, result.output
    assert "a" in result.output and "b" in result.output


def test_restart_confirms_then_reports(monkeypatch: Any) -> None:
    monkeypatch.setattr(service_control, "status", lambda: _snapshot())
    monkeypatch.setattr(
        service_control, "restart",
        lambda: {"manager": "systemd", "name": "leo-agent.service",
                 "restarted": True, "pid": 4322, "version": "0.1.0"},
    )
    result = CliRunner().invoke(cli_mod.cli, ["service", "restart", "--yes"])
    assert result.exit_code == 0, result.output
    assert "4322" in result.output


def test_restart_aborts_on_declined_confirmation(monkeypatch: Any) -> None:
    called: list[int] = []
    monkeypatch.setattr(service_control, "status", lambda: _snapshot())
    monkeypatch.setattr(service_control, "restart", lambda: called.append(1) or {})
    result = CliRunner().invoke(cli_mod.cli, ["service", "restart"], input="n\n")
    assert called == []
    assert result.exit_code != 0

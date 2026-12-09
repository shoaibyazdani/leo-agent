"""Service control: status, graceful restart and logs against a mocked supervisor.

No real systemd or launchd is touched. The runner is a small fake that answers
the exact fixed argv the module issues, so these tests pin the argv shape, the
bounded stop wait and the honest reporting -- not a live host's state.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from leo import service_control


def _completed(argv: list[str], code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, code, stdout, stderr)


class FakeSystemd:
    """Answers systemctl show/stop/start/journalctl and flips state on start.

    ``stubborn`` keeps the service "running" after a stop, to exercise the
    bounded wait.
    """

    def __init__(self, *, pid: int = 4321, stubborn: bool = False, active: bool = True) -> None:
        self.pid = pid
        self.active = active
        self.stubborn = stubborn
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        argv = list(argv)
        if argv[:2] == ["systemctl", "--user"]:
            verb = argv[2]
            if verb == "show":
                state = "active" if self.active else "inactive"
                pid = self.pid if self.active else 0
                return _completed(
                    argv,
                    stdout=(
                        f"ActiveState={state}\nMainPID={pid}\n"
                        "ActiveEnterTimestamp=\nNRestarts=2\n"
                    ),
                )
            if verb == "stop":
                if not self.stubborn:
                    self.active = False
                return _completed(argv)
            if verb == "start":
                self.active = True
                self.pid += 1
                return _completed(argv)
        if argv[0] == "journalctl":
            return _completed(argv, stdout="line one\nline two\nline three\n")
        return _completed(argv, code=1, stderr="unexpected argv")


class FakeLaunchd:
    def __init__(self, *, pid: int = 777, stubborn: bool = False) -> None:
        self.pid = pid
        self.stubborn = stubborn
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        argv = list(argv)
        if argv[:2] == ["launchctl", "list"]:
            return _completed(argv, stdout=f"PID = {self.pid}\nLastExitStatus = 0\n")
        if argv[:2] == ["launchctl", "kill"]:
            if not self.stubborn:
                self.pid = 0
            return _completed(argv)
        if argv[:2] == ["launchctl", "kickstart"]:
            self.pid = self.pid or 778
            return _completed(argv)
        if argv[0] == "ps":
            return _completed(argv, stdout="120\n")
        return _completed(argv, code=1, stderr="unexpected argv")


def _noop_sleep(_seconds: float) -> None:
    return None


# --------------------------------------------------------------------------- target


def test_target_resolves_each_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEO_SERVICE_MANAGER", raising=False)
    monkeypatch.delenv("LEO_SERVICE_UNITS", raising=False)
    monkeypatch.setenv("LEO_SERVICE_UNIT", "leo-agent@alice.service")
    assert service_control.resolve_target("linux") == service_control.ServiceTarget(
        "systemd", "leo-agent@alice.service"
    )
    assert service_control.resolve_target("darwin") == service_control.ServiceTarget(
        "launchd", "com.leo.agent"
    )
    assert service_control.resolve_target("win32").manager == "none"


# --------------------------------------------------------------------------- status


def test_systemd_status_reports_pid_state_and_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEO_SERVICE_UNIT", raising=False)
    fake = FakeSystemd(pid=4321)
    snap = service_control.status(fake, platform="linux")
    assert snap.running is True
    assert snap.pid == 4321
    assert snap.version == service_control.__version__
    assert snap.name == service_control.DEFAULT_SYSTEMD_UNIT
    # Fixed argv: show the unit, never a shell.
    assert fake.calls[0][:3] == ["systemctl", "--user", "show"]


def test_systemd_status_inactive_has_no_pid() -> None:
    snap = service_control.status(FakeSystemd(active=False), platform="linux")
    assert snap.running is False
    assert snap.pid is None
    assert snap.version is None


def test_launchd_status_reports_pid() -> None:
    snap = service_control.status(FakeLaunchd(pid=777), platform="darwin")
    assert snap.running is True and snap.pid == 777
    assert snap.manager == "launchd"


# --------------------------------------------------------------------------- logs


def test_systemd_logs_tails_bounded_window() -> None:
    result = service_control.logs(2, FakeSystemd(), platform="linux")
    assert result["lines"] == ["line two", "line three"]
    assert result["manager"] == "systemd"


def test_logs_clamps_line_count() -> None:
    fake = FakeSystemd()
    service_control.logs(10**6, fake, platform="linux")
    journal = next(call for call in fake.calls if call[0] == "journalctl")
    assert journal[journal.index("-n") + 1] == str(service_control.MAX_LOG_LINES)


# --------------------------------------------------------------------------- restart


def test_restart_success_stops_waits_then_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEO_SERVICE_UNIT", raising=False)
    fake = FakeSystemd(pid=100)
    report = service_control.restart(
        fake, platform="linux", sleeper=_noop_sleep, clock=lambda: 0.0
    )
    assert report["restarted"] is True
    assert report["stopped"] is True
    assert report["before_pid"] == 100
    assert report["pid"] == 101
    # The stop came before the start.
    verbs = [call[2] for call in fake.calls if call[:2] == ["systemctl", "--user"]]
    assert verbs.index("stop") < verbs.index("start")


def test_restart_is_bounded_when_stop_never_completes() -> None:
    fake = FakeSystemd(pid=55, stubborn=True)
    ticks = iter(range(0, 10_000))
    report = service_control.restart(
        fake,
        platform="linux",
        stop_timeout=2.0,
        poll_seconds=0.5,
        sleeper=_noop_sleep,
        clock=lambda: float(next(ticks)),
    )
    assert report["restarted"] is False
    assert "did not stop" in report["error"]
    assert report["still_pid"] == 55
    # A process that would not die is never double-started.
    assert not any(call[:3] == ["systemctl", "--user", "start"] for call in fake.calls)


def test_restart_reports_stop_failure() -> None:
    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[:3] == ["systemctl", "--user", "show"]:
            return _completed(argv, stdout="ActiveState=active\nMainPID=9\n")
        return _completed(argv, code=1, stderr="access denied")

    report = service_control.restart(runner, platform="linux", sleeper=_noop_sleep)
    assert report["restarted"] is False
    assert "access denied" in report["error"]


def test_launchd_restart_uses_kill_then_kickstart() -> None:
    fake = FakeLaunchd(pid=777)
    report = service_control.restart(
        fake, platform="darwin", sleeper=_noop_sleep, clock=lambda: 0.0
    )
    assert report["restarted"] is True
    verbs = [call[1] for call in fake.calls if call[0] == "launchctl"]
    assert "kill" in verbs and "kickstart" in verbs
    assert verbs.index("kill") < verbs.index("kickstart")


def test_restart_without_a_service_manager_is_truthful() -> None:
    report = service_control.restart(lambda *a, **k: _completed([]), platform="win32")
    assert report["restarted"] is False
    assert "no service manager" in report["error"]

"""Service control: status, graceful restart and logs against a mocked supervisor.

No real systemd or launchd is touched. The runner is a small fake that answers
the exact fixed argv the module issues, so these tests pin the argv shape, the
bounded stop wait and the honest reporting -- not a live host's state.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

import pytest

from leo import service_control


def _completed(argv: list[str], code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, code, stdout, stderr)


class FakeSystemd:
    """Answers systemctl show/stop/start/journalctl and flips state on start.

    ``stubborn`` keeps the service "running" after a stop, to exercise the
    bounded wait. ``scope`` is the manager the unit lives in: ``"user"``
    answers only ``systemctl --user``, ``"system"`` only plain ``systemctl``,
    and the other manager reports the unit as not-found (as systemd does).

    With ``active=False`` the unit is still loaded (``inactive``); with
    ``installed=False`` no manager knows it at all.
    """

    def __init__(
        self, *, pid: int = 4321, stubborn: bool = False, active: bool = True,
        scope: str = "user", installed: bool = True,
    ) -> None:
        self.pid = pid
        self.active = active
        self.stubborn = stubborn
        self.scope = scope
        self.installed = installed
        self.calls: list[list[str]] = []

    def _manager(self, argv: list[str]) -> str | None:
        if argv[:2] == ["systemctl", "--user"]:
            return "user"
        if argv[:1] == ["systemctl"]:
            return "system"
        return None

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        argv = list(argv)
        scope = self._manager(argv)
        if scope is not None:
            verb = argv[2] if scope == "user" else argv[1]
            knows_unit = self.installed and scope == self.scope
            if verb == "show":
                if not knows_unit:
                    return _completed(
                        argv, stdout="LoadState=not-found\nActiveState=inactive\nMainPID=0\n"
                        "FragmentPath=\n",
                    )
                state = "active" if self.active else "inactive"
                pid = self.pid if self.active else 0
                return _completed(
                    argv,
                    stdout=(
                        f"LoadState=loaded\nActiveState={state}\nMainPID={pid}\n"
                        "FragmentPath=/etc/systemd/system/leo-agent.service\n"
                        "ActiveEnterTimestamp=\nNRestarts=2\n"
                    ),
                )
            if not knows_unit:
                return _completed(argv, code=5, stderr=f"Unit {argv[-1]} not found.")
            if verb == "stop":
                if not self.stubborn:
                    self.active = False
                return _completed(argv)
            if verb == "start":
                self.active = True
                self.pid += 1
                return _completed(argv)
        if argv[0] == "journalctl":
            if self.scope == "system" and "--user" in argv:
                return _completed(argv, code=1, stderr="no user journal")
            if self.scope == "user" and "--user" not in argv:
                return _completed(argv, code=1, stderr="no system journal")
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
        "systemd", "leo-agent@alice.service", None
    )
    assert service_control.resolve_target("darwin") == service_control.ServiceTarget(
        "launchd", "com.leo.agent"
    )
    # Windows has no supervisor of its own: without the desktop shell's pid
    # file there is nothing to control.
    assert service_control.resolve_target("win32").manager == "none"


def test_windows_uses_the_desktop_shell_when_it_supervises(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows: the desktop shell is the supervisor, found by its pid file."""
    monkeypatch.delenv("LEO_SERVICE_MANAGER", raising=False)
    monkeypatch.setenv("LEO_HOME", str(tmp_path))
    (tmp_path / "desktop-backend.json").write_text(
        '{"pid": %d, "port": 8765, "origin": "http://127.0.0.1:8765"}' % os.getpid(),
        encoding="utf-8",
    )

    assert service_control.resolve_target("win32") == service_control.ServiceTarget(
        "desktop", "LEO desktop backend"
    )
    snapshot = service_control.status(platform="win32")
    assert snapshot.manager == "desktop"
    assert snapshot.running is True
    assert snapshot.pid == os.getpid()


def test_a_stale_desktop_pid_file_is_not_treated_as_a_supervisor(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash leaves the pid file behind; a dead pid must not read as desktop."""
    monkeypatch.delenv("LEO_SERVICE_MANAGER", raising=False)
    monkeypatch.setenv("LEO_HOME", str(tmp_path))
    # A pid that cannot be alive: the kernel's max pid is far below this.
    (tmp_path / "desktop-backend.json").write_text(
        '{"pid": 999999999, "port": 8765}', encoding="utf-8"
    )

    assert service_control.resolve_target("win32").manager == "none"
    report = service_control.restart(platform="win32")
    assert report["restarted"] is False
    # Nothing was written: nobody would consume it.
    assert not (tmp_path / "desktop-reload.json").exists()


def test_desktop_restart_writes_a_reload_request(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backend cannot respawn itself: it records a request for the shell."""
    monkeypatch.delenv("LEO_SERVICE_MANAGER", raising=False)
    monkeypatch.setenv("LEO_HOME", str(tmp_path))
    (tmp_path / "desktop-backend.json").write_text(
        '{"pid": %d, "port": 8765}' % os.getpid(), encoding="utf-8"
    )

    report = service_control.restart(platform="win32")

    assert report["restarted"] is True
    assert report["handoff"] is True
    request = json.loads((tmp_path / "desktop-reload.json").read_text(encoding="utf-8"))
    assert request["pid"] == os.getpid()
    assert request["requestedAt"]


# --------------------------------------------------------------------------- status


def test_systemd_status_reports_pid_state_and_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEO_SERVICE_UNIT", raising=False)
    fake = FakeSystemd(pid=4321, scope="user")
    snap = service_control.status(fake, platform="linux")
    assert snap.running is True
    assert snap.pid == 4321
    assert snap.version == service_control.__version__
    assert snap.name == service_control.DEFAULT_SYSTEMD_UNIT
    # The system manager is asked first (the deployed template is a system
    # unit), then --user; the show for the detected scope is fixed argv.
    assert fake.calls[0][:3] == ["systemctl", "show", service_control.DEFAULT_SYSTEMD_UNIT]
    assert any(call[:3] == ["systemctl", "--user", "show"] for call in fake.calls)
    assert snap.as_dict()["scope"] == "user"


def test_systemd_status_reads_a_system_unit_from_the_system_manager() -> None:
    # The deployed leo-agent@.service is a system unit. `systemctl --user`
    # knows nothing about it, which used to be reported as "not running".
    fake = FakeSystemd(pid=4321, scope="system")
    snap = service_control.status(fake, platform="linux")
    assert snap.running is True
    assert snap.pid == 4321
    assert snap.as_dict()["scope"] == "system"
    show_calls = [call for call in fake.calls if call[1:2] == ["show"] or call[2:3] == ["show"]]
    # Every show after detection targets the system manager, never --user.
    assert show_calls[-1][:2] == ["systemctl", "show"]


def test_unknown_unit_is_reported_as_not_found_in_neither_scope() -> None:
    fake = FakeSystemd(installed=False)
    snap = service_control.status(fake, platform="linux")
    assert snap.running is False
    assert snap.as_dict()["scope"] is None


def test_scope_detection_prefers_the_system_manager_when_both_know_it() -> None:
    class BothScopes(FakeSystemd):
        def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            done = super().__call__(argv, **kwargs)
            if argv[1:2] == ["show"] and "LoadState=not-found" in done.stdout:
                return _completed(argv, stdout="LoadState=loaded\nFragmentPath=/etc/x.service\n")
            return done

    fake = BothScopes(scope="user")
    target = service_control.detect_scope(fake, service_control.ServiceTarget("systemd", "x.service", None))
    assert target.user_scope is False


def test_explicit_scope_override_skips_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEO_SERVICE_SCOPE", "user")
    fake = FakeSystemd(scope="system")
    snap = service_control.status(fake, platform="linux")
    # Nothing is queried at the system manager: the operator said --user.
    assert all(call[:2] != ["systemctl", "show"] for call in fake.calls)
    assert snap.as_dict()["scope"] == "user"
    monkeypatch.delenv("LEO_SERVICE_SCOPE", raising=False)


def test_systemd_status_inactive_has_no_pid() -> None:
    snap = service_control.status(FakeSystemd(active=False), platform="linux")
    assert snap.running is False
    assert snap.pid is None
    # The version is the asking process's, labelled as such -- never claimed
    # to be the (not running) service's own.
    assert snap.version == service_control.__version__
    assert snap.as_dict()["version_source"] == "client"


def test_launchd_status_reports_pid() -> None:
    snap = service_control.status(FakeLaunchd(pid=777), platform="darwin")
    assert snap.running is True and snap.pid == 777
    assert snap.manager == "launchd"


def test_launchd_is_not_scope_probed() -> None:
    # Scope detection is systemd-only: no systemctl is run on macOS.
    fake = FakeLaunchd(pid=777)
    service_control.status(fake, platform="darwin")
    assert not any(call[0] == "systemctl" for call in fake.calls)


# --------------------------------------------------------------------------- logs


def test_systemd_logs_tails_bounded_window() -> None:
    result = service_control.logs(2, FakeSystemd(), platform="linux")
    assert result["lines"] == ["line two", "line three"]
    assert result["manager"] == "systemd"
    assert result["scope"] == "user"


def test_systemd_logs_of_a_system_unit_do_not_pass_user() -> None:
    # journalctl --user reads an empty user journal for a system unit: the
    # log tail used to be blank for exactly that reason.
    fake = FakeSystemd(scope="system")
    result = service_control.logs(3, fake, platform="linux")
    assert result["lines"] == ["line one", "line two", "line three"]
    assert result["scope"] == "system"
    journal = next(call for call in fake.calls if call[0] == "journalctl")
    assert journal[:2] == ["journalctl", "-u"]


def test_logs_clamps_line_count() -> None:
    fake = FakeSystemd()
    service_control.logs(10**6, fake, platform="linux")
    journal = next(call for call in fake.calls if call[0] == "journalctl")
    assert journal[journal.index("-n") + 1] == str(service_control.MAX_LOG_LINES)


def test_launchd_logs_tail_each_file_separately_and_merge_by_mtime(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    out_log = tmp_path / "serve.log"
    err_log = tmp_path / "serve.err.log"
    out_log.write_text("out 1\nout 2\n", encoding="utf-8")
    err_log.write_text("err 1\nerr 2\n", encoding="utf-8")
    # The error log was written more recently, so its lines come last.
    os.utime(out_log, (1_000_000, 1_000_000))
    os.utime(err_log, (2_000_000, 2_000_000))
    monkeypatch.setattr(
        service_control, "_launchd_log_paths", lambda: [str(out_log), str(err_log)]
    )

    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append(list(argv))
        path = argv[-1]
        with open(path, encoding="utf-8") as handle:
            body = handle.read()
        return _completed(argv, stdout=body)

    result = service_control.logs(10, runner, platform="darwin")
    # One tail per file: never two files in one call, which would interleave
    # them with no timestamp to restore the order.
    assert len(calls) == 2
    assert all(call[0] == "tail" and len([a for a in call if a.endswith(".log")]) == 1 for call in calls)
    assert [call[-1] for call in calls] == [str(out_log), str(err_log)]
    assert result["lines"] == ["out 1", "out 2", "err 1", "err 2"]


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


def test_launchd_start_kickstarts_with_kill_flag() -> None:
    """After a stop, the start must be kickstart -k: a plain kickstart is a
    no-op on a job launchd still considers running, silently skipping the start."""
    runner = FakeLaunchd()

    ok, _ = service_control._start_launchd(
        runner, service_control.ServiceTarget("launchd", "com.leo.agent")
    )

    assert ok
    kickstarts = [call for call in runner.calls if call[:2] == ["launchctl", "kickstart"]]
    assert kickstarts == [["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.leo.agent"]]


def test_launchd_restart_uses_kill_then_kickstart() -> None:
    fake = FakeLaunchd(pid=777)
    report = service_control.restart(
        fake, platform="darwin", sleeper=_noop_sleep, clock=lambda: 0.0
    )
    assert report["restarted"] is True
    verbs = [call[1] for call in fake.calls if call[0] == "launchctl"]
    assert "kill" in verbs and "kickstart" in verbs
    assert verbs.index("kill") < verbs.index("kickstart")


class CrashLoopSystemd(FakeSystemd):
    """`start` succeeds but the unit never stays up (a crash loop)."""

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        done = super().__call__(argv, **kwargs)
        argv = list(argv)
        if argv[:3] == ["systemctl", "--user", "start"]:
            self.active = False  # started, then died before the next status
        return done


def test_restart_is_not_reported_when_the_unit_crash_loops() -> None:
    fake = CrashLoopSystemd(pid=10)
    report = service_control.restart(
        fake, platform="linux", sleeper=_noop_sleep, clock=lambda: 0.0,
        settle_timeout=0.0,
    )
    # `systemctl start` returned 0, but the service is not running: that is
    # not a restart, and the report says why instead of claiming success.
    assert report["restarted"] is False
    assert report["running"] is False
    assert "not running" in report["error"]
    assert report["detail"] == "inactive"


class StopFailsAfterKilling(FakeSystemd):
    """`stop` reports an error even though the process was actually killed."""

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        done = super().__call__(argv, **kwargs)
        argv = list(argv)
        if argv[:3] == ["systemctl", "--user", "stop"]:
            self.active = False  # the stop did take effect...
            return _completed(argv, code=1, stderr="stop timed out")  # ...but errored
        return done


def test_failed_stop_tries_to_start_the_service_again() -> None:
    fake = StopFailsAfterKilling(pid=10)
    report = service_control.restart(
        fake, platform="linux", sleeper=_noop_sleep, clock=lambda: 0.0
    )
    assert report["restarted"] is False
    assert report["restart_aborted"] is True
    assert "stop timed out" in report["error"]
    # Availability is no worse than before: the service that the stop left
    # down was started again and is running.
    assert report["started_again"] is True
    assert report["running"] is True
    verbs = [call[2] for call in fake.calls if call[:2] == ["systemctl", "--user"]]
    assert verbs.count("start") == 1


def test_failed_stop_and_failed_recovery_says_so() -> None:
    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[:3] == ["systemctl", "--user", "show"]:
            return _completed(argv, stdout="ActiveState=inactive\nMainPID=0\n")
        return _completed(argv, code=1, stderr="access denied")

    report = service_control.restart(runner, platform="linux", sleeper=_noop_sleep)
    assert report["restart_aborted"] is True
    assert report["started_again"] is False
    assert "access denied" in report["error"]


def test_restart_without_a_service_manager_is_truthful() -> None:
    report = service_control.restart(lambda *a, **k: _completed([]), platform="win32")
    assert report["restarted"] is False
    assert "no service manager" in report["error"]

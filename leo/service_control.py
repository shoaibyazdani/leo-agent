"""Owner-facing control of the installed LEO service.

The gateway runs under whatever supervisor the host uses: a systemd user unit
on Linux (see ``deploy/leo-agent@.service``) or a launchd LaunchAgent on macOS
(installed by ``leo onboard``). This module is the single place that talks to
that supervisor, so a chat tool, a slash command and the CLI all report the
same truth instead of each guessing a unit name.

Only fixed, supervisor-specific argv is ever run: the unit/label comes from the
operator's environment or a fixed default, never from model input, and no
command is passed through a shell. The restart is graceful -- request a stop,
wait a bounded time for the process to leave, then start -- and reports what
actually happened (the new pid and version when it came back).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from . import __version__

# The unit the shipped systemd template installs and LEO_SERVICE_UNIT names.
DEFAULT_SYSTEMD_UNIT = "leo-agent.service"
# The LaunchAgent label written by the onboarding wizard.
DEFAULT_LAUNCHD_LABEL = "com.leo.agent"

# Bounded, not endless: a stop that never completes must return an honest
# failure instead of hanging the chat turn that asked for it.
DEFAULT_STOP_TIMEOUT_SECONDS = 20.0
DEFAULT_POLL_SECONDS = 0.5

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class ServiceTarget:
    """What to control, and with which supervisor."""

    manager: str  # "systemd" | "launchd" | "none"
    name: str  # unit or LaunchAgent label
    user_scope: bool = True


@dataclass
class ServiceSnapshot:
    """One truthful observation of the service."""

    manager: str
    name: str
    running: bool
    pid: int | None = None
    uptime_seconds: float | None = None
    started_at: str | None = None
    version: str | None = None
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "manager": self.manager,
            "name": self.name,
            "running": self.running,
            "pid": self.pid,
            "uptime_seconds": self.uptime_seconds,
            "started_at": self.started_at,
            "version": self.version,
            "detail": self.detail,
            **self.extra,
        }


# ---------------------------------------------------------------------------
# Target discovery


def _systemd_unit() -> str:
    multi = (os.getenv("LEO_SERVICE_UNITS") or "").strip()
    if multi:
        first = next((item.strip() for item in multi.split(",") if item.strip()), "")
        if first:
            return first
    single = (os.getenv("LEO_SERVICE_UNIT") or "").strip()
    return single or DEFAULT_SYSTEMD_UNIT


def _launchd_label() -> str:
    return (os.getenv("LEO_LAUNCHD_LABEL") or "").strip() or DEFAULT_LAUNCHD_LABEL


def resolve_target(platform: str | None = None) -> ServiceTarget:
    """Pick the supervisor for this host, or ``none`` where there is none.

    An explicit ``platform`` is authoritative (tests describe either host);
    otherwise ``LEO_SERVICE_MANAGER`` (``systemd``/``launchd``) can force a
    supervisor on a box where the process is not itself supervised (a
    foreground ``leo serve``) but the operator still wants to control an
    installed unit.
    """
    if platform is None:
        override = (os.getenv("LEO_SERVICE_MANAGER") or "").strip().lower()
        if override == "systemd":
            return ServiceTarget("systemd", _systemd_unit())
        if override == "launchd":
            return ServiceTarget("launchd", _launchd_label())
        platform = sys.platform
    if platform.startswith("linux"):
        return ServiceTarget("systemd", _systemd_unit())
    if platform == "darwin":
        return ServiceTarget("launchd", _launchd_label())
    return ServiceTarget("none", "")


# ---------------------------------------------------------------------------
# Supervisor argv (fixed, never model-controlled)


def _systemctl(*args: str) -> list[str]:
    return ["systemctl", "--user", *args]


def _launchctl(*args: str) -> list[str]:
    return ["launchctl", *args]


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _run(
    argv: Sequence[str], runner: Runner, *, timeout: float = 15.0
) -> subprocess.CompletedProcess[str]:
    """Run one fixed argv with no shell and a bounded timeout."""
    try:
        return runner(
            list(argv), capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired as exc:
        # Normalise to a failed CompletedProcess so callers only handle one shape.
        return subprocess.CompletedProcess(
            list(argv), 124, _text(getattr(exc, "stdout", "")), f"timed out after {timeout:g}s"
        )


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


# ---------------------------------------------------------------------------
# Status


def _systemd_show_properties(runner: Runner, target: ServiceTarget) -> dict[str, str]:
    done = _run(
        _systemctl(
            "show",
            target.name,
            "-p", "ActiveState",
            "-p", "MainPID",
            "-p", "ActiveEnterTimestamp",
            "-p", "ExecMainStartTimestamp",
            "-p", "NRestarts",
        ),
        runner,
    )
    props: dict[str, str] = {}
    for line in _text(done.stdout).splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value.strip()
    return props


def _parse_systemd_timestamp(value: str) -> float | None:
    """Epoch seconds from a systemd ``ActiveEnterTimestamp`` (empty if never)."""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%a %Y-%m-%d %H:%M:%S %Z", "%a %Y-%m-%d %H:%M:%S %z"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _status_systemd(runner: Runner, target: ServiceTarget) -> ServiceSnapshot:
    props = _systemd_show_properties(runner, target)
    state = props.get("ActiveState", "")
    try:
        pid = int(props.get("MainPID") or 0) or None
    except ValueError:
        pid = None
    running = state == "active" and pid is not None
    started = _parse_systemd_timestamp(
        props.get("ActiveEnterTimestamp") or props.get("ExecMainStartTimestamp") or ""
    )
    uptime = max(0.0, time.time() - started) if started is not None and running else None
    return ServiceSnapshot(
        manager="systemd",
        name=target.name,
        running=running,
        pid=pid,
        uptime_seconds=uptime,
        started_at=(
            datetime.fromtimestamp(started, timezone.utc).isoformat()
            if started is not None else None
        ),
        version=__version__ if running else None,
        detail=state or "unknown",
        extra={"restarts": props.get("NRestarts", "")},
    )


def _launchctl_list(runner: Runner, label: str) -> dict[str, str] | None:
    """Parse ``launchctl list <label>`` into a dict, or None when absent."""
    done = _run(_launchctl("list", label), runner)
    if done.returncode != 0:
        return None
    fields: dict[str, str] = {}
    for line in _text(done.stdout).splitlines():
        key, sep, value = line.partition(" = ")
        if sep:
            fields[key.strip().strip('"')] = value.strip().strip(";").strip('"')
    return fields


def _status_launchd(runner: Runner, target: ServiceTarget) -> ServiceSnapshot:
    fields = _launchctl_list(runner, target.name)
    if fields is None:
        return ServiceSnapshot(
            manager="launchd", name=target.name, running=False, detail="not loaded"
        )
    try:
        pid = int(fields.get("PID") or 0) or None
    except ValueError:
        pid = None
    # `launchctl list <label>` has no start time; the last exit status and pid
    # are what it actually knows. Uptime is therefore only claimed when a pid
    # is present, from the process start time if the OS can report it.
    uptime = _process_uptime(pid) if pid else None
    return ServiceSnapshot(
        manager="launchd",
        name=target.name,
        running=pid is not None,
        pid=pid,
        uptime_seconds=uptime,
        started_at=None,
        version=__version__ if pid is not None else None,
        detail="running" if pid is not None else "loaded, not running",
        extra={"last_exit_status": fields.get("LastExitStatus", "")},
    )


def _process_uptime(pid: int) -> float | None:
    """Seconds since ``pid`` started, from the OS, or None if unknowable."""
    try:
        if sys.platform.startswith("linux"):
            stat = os.stat(f"/proc/{pid}")
            return max(0.0, time.time() - stat.st_ctime)
        import subprocess as _sp

        done = _sp.run(  # noqa: S603 - fixed argv, no shell
            ["ps", "-o", "etimes=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5, check=False,
        )
        text = (done.stdout or "").strip()
        return float(text) if done.returncode == 0 and text.isdigit() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def status(runner: Runner | None = None, *, platform: str | None = None) -> ServiceSnapshot:
    """Observe the service: running state, pid, uptime and version."""
    run = runner or subprocess.run
    target = resolve_target(platform)
    if target.manager == "systemd":
        return _status_systemd(run, target)
    if target.manager == "launchd":
        return _status_launchd(run, target)
    return ServiceSnapshot(
        manager="none", name="", running=False,
        detail=f"no service manager on {platform or sys.platform}",
    )


# ---------------------------------------------------------------------------
# Logs


def _systemd_logs(runner: Runner, target: ServiceTarget, lines: int) -> dict[str, Any]:
    done = _run(
        ["journalctl", "--user", "-u", target.name, "-n", str(lines), "--no-pager"],
        runner,
    )
    return {
        "manager": "systemd",
        "name": target.name,
        "lines": _text(done.stdout).splitlines()[-lines:],
        "returncode": done.returncode,
        "error": _text(done.stderr).strip() or None,
    }


def _launchd_log_paths() -> list[str]:
    from pathlib import Path

    logs = Path.home() / ".config" / "leo" / "logs"
    return [str(logs / "serve.err.log"), str(logs / "serve.log")]


def _launchd_logs(runner: Runner, lines: int) -> dict[str, Any]:
    from pathlib import Path

    # The LaunchAgent writes to fixed files (see onboarding_wizard); tail the
    # error log first because a crash loop shows up there.
    paths = [path for path in _launchd_log_paths() if Path(path).is_file()]
    if not paths:
        return {
            "manager": "launchd", "name": _launchd_label(), "lines": [],
            "error": "no LaunchAgent log files found",
        }
    done = _run(["tail", "-n", str(lines), *paths], runner)
    return {
        "manager": "launchd",
        "name": _launchd_label(),
        "lines": _text(done.stdout).splitlines()[-lines:],
        "returncode": done.returncode,
        "error": _text(done.stderr).strip() or None,
    }


MAX_LOG_LINES = 500
DEFAULT_LOG_LINES = 100


def logs(
    lines: int = DEFAULT_LOG_LINES,
    runner: Runner | None = None,
    *,
    platform: str | None = None,
) -> dict[str, Any]:
    """Tail the service log. ``lines`` is clamped to a bounded window."""
    try:
        count = int(lines)
    except (TypeError, ValueError):
        count = DEFAULT_LOG_LINES
    count = max(1, min(count, MAX_LOG_LINES))
    run = runner or subprocess.run
    target = resolve_target(platform)
    if target.manager == "systemd":
        return _systemd_logs(run, target, count)
    if target.manager == "launchd":
        return _launchd_logs(run, count)
    return {
        "manager": "none", "name": "", "lines": [],
        "error": f"no service manager on {platform or sys.platform}",
    }


# ---------------------------------------------------------------------------
# Restart (graceful, bounded)


def _stop_systemd(runner: Runner, target: ServiceTarget, timeout: float) -> tuple[bool, str]:
    done = _run(_systemctl("stop", target.name), runner, timeout=timeout + 10)
    if done.returncode != 0:
        return False, f"systemctl stop failed: {_text(done.stderr).strip() or done.returncode}"
    return True, "stop requested"


def _start_systemd(runner: Runner, target: ServiceTarget) -> tuple[bool, str]:
    done = _run(_systemctl("start", target.name), runner)
    if done.returncode != 0:
        return False, f"systemctl start failed: {_text(done.stderr).strip() or done.returncode}"
    return True, "start requested"


def _stop_launchd(runner: Runner, target: ServiceTarget, timeout: float) -> tuple[bool, str]:
    # SIGTERM first, so the gateway can drain its outbox; launchd escalates.
    done = _run(_launchctl("kill", "SIGTERM", f"{_gui_domain()}/{target.name}"), runner)
    if done.returncode != 0:
        return False, f"launchctl kill failed: {_text(done.stderr).strip() or done.returncode}"
    return True, "stop requested"


def _start_launchd(runner: Runner, target: ServiceTarget) -> tuple[bool, str]:
    done = _run(_launchctl("kickstart", f"{_gui_domain()}/{target.name}"), runner)
    if done.returncode != 0:
        return False, f"launchctl kickstart failed: {_text(done.stderr).strip() or done.returncode}"
    return True, "start requested"


def restart(
    runner: Runner | None = None,
    *,
    platform: str | None = None,
    stop_timeout: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Gracefully restart the service: stop, wait (bounded), then start.

    Returns a report naming whether the stop was observed, whether the start
    succeeded and -- read back from the supervisor, not assumed -- the new pid
    and version. If the process is still alive after ``stop_timeout`` the
    restart is abandoned rather than starting a second copy.
    """
    run = runner or subprocess.run
    target = resolve_target(platform)
    if target.manager == "none":
        return {
            "manager": "none", "name": "", "restarted": False,
            "error": f"no service manager on {platform or sys.platform}",
        }
    before = status(run, platform=platform)
    if target.manager == "systemd":
        stop_ok, stop_detail = _stop_systemd(run, target, stop_timeout)
    else:
        stop_ok, stop_detail = _stop_launchd(run, target, stop_timeout)
    if not stop_ok:
        return {
            "manager": target.manager, "name": target.name, "restarted": False,
            "error": stop_detail, "before_pid": before.pid,
        }
    started_waiting = clock()
    deadline = started_waiting + max(0.0, stop_timeout)
    stopped = False
    while True:
        current = status(run, platform=platform)
        if not current.running:
            stopped = True
            break
        if clock() >= deadline:
            break
        sleeper(poll_seconds)
    if not stopped:
        # Do not start a second instance on top of a process that would not
        # die: report the truth and let the operator decide.
        still = status(run, platform=platform)
        return {
            "manager": target.manager, "name": target.name, "restarted": False,
            "error": f"service did not stop within {stop_timeout:g}s",
            "before_pid": before.pid, "still_pid": still.pid,
            "waited_seconds": round(clock() - started_waiting, 1),
        }
    if target.manager == "systemd":
        start_ok, start_detail = _start_systemd(run, target)
    else:
        start_ok, start_detail = _start_launchd(run, target)
    after = status(run, platform=platform)
    return {
        "manager": target.manager,
        "name": target.name,
        "restarted": bool(start_ok),
        "stopped": True,
        "start_detail": start_detail,
        "before_pid": before.pid,
        "pid": after.pid,
        "running": after.running,
        "version": after.version,
        "uptime_seconds": after.uptime_seconds,
        "error": None if start_ok else start_detail,
    }


__all__ = [
    "DEFAULT_LAUNCHD_LABEL",
    "DEFAULT_SYSTEMD_UNIT",
    "MAX_LOG_LINES",
    "ServiceSnapshot",
    "ServiceTarget",
    "logs",
    "resolve_target",
    "restart",
    "status",
]

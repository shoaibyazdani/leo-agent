"""Owner-facing control of the installed LEO service.

The gateway runs under whatever supervisor the host uses: a systemd unit on
Linux or a launchd LaunchAgent on macOS (installed by ``leo onboard``). This
module is the single place that talks to that supervisor, so a chat tool, a
slash command and the CLI all report the same truth instead of each guessing a
unit name.

A systemd unit may live in either scope. The shipped ``deploy/leo-agent@.service``
is a system unit (``/etc/systemd/system``, enabled with ``sudo systemctl``),
while ``leo onboard`` installs a user unit (``~/.config/systemd/user``). Asking
the wrong manager returns an empty answer -- ``systemctl --user show`` reports
nothing for a system unit -- which used to read as "not running" everywhere.
The scope is therefore detected once per operation (see :func:`detect_scope`)
and the same manager is used for status, logs and restart.

Only fixed, supervisor-specific argv is ever run: the unit/label comes from the
operator's environment or a fixed default, never from model input, and no
command is passed through a shell. The restart is graceful -- request a stop,
wait a bounded time for the process to leave, then start -- and reports what
actually happened (the new pid and version when it came back).
"""

from __future__ import annotations

import json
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
# How long a started unit gets to actually stay up before a restart is
# reported as failed (a crash loop exits cleanly from `systemctl start`).
DEFAULT_SETTLE_TIMEOUT_SECONDS = 5.0
DEFAULT_POLL_SECONDS = 0.5

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class ServiceTarget:
    """What to control, and with which supervisor.

    ``user_scope`` is the systemd manager the unit belongs to: ``True`` for
    ``systemctl --user`` (``~/.config/systemd/user``), ``False`` for the system
    manager (``/etc/systemd/system``). ``None`` means the scope was not
    determined. It is ignored for launchd.
    """

    manager: str  # "systemd" | "launchd" | "desktop" | "none"
    name: str  # unit or LaunchAgent label
    user_scope: bool | None = True


@dataclass
class ServiceSnapshot:
    """One truthful observation of the service."""

    manager: str
    name: str
    running: bool
    pid: int | None = None
    uptime_seconds: float | None = None
    started_at: str | None = None
    # The asking process's version; the supervisor cannot report the running
    # unit's, so this is never presented as the service's own.
    version: str | None = None
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        # ``version`` is this process's version unless version_source says the
        # running service reported its own (see status()).
        return {
            **self.extra,
            "manager": self.manager,
            "name": self.name,
            "running": self.running,
            "pid": self.pid,
            "uptime_seconds": self.uptime_seconds,
            "started_at": self.started_at,
            "version": self.version,
            # "client" when the version came from the asking process, not the
            # running service (see status()).
            "version_source": self.extra.get("version_source"),
            "detail": self.detail,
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


# The LEO desktop shell runs the backend as its own child and records it here
# (see desktop/lib/pidfile.js). It is the only backend supervisor on Windows.
DESKTOP_PID_FILE_NAME = "desktop-backend.json"


def _desktop_pid_name() -> str:
    return "LEO desktop backend"


def _desktop_pid_file() -> "Path | None":
    """The desktop shell's pid file under LEO_HOME, when it exists.

    LEO_HOME is the same directory the shell was handed, so the backend and
    the shell agree on one path without any extra configuration. Existence is
    all this checks; liveness is decided by the caller (``_pid_alive``), which
    needs the recorded pid.
    """
    from pathlib import Path

    home = os.getenv("LEO_HOME") or str(Path.home() / ".config" / "leo")
    candidate = Path(home) / DESKTOP_PID_FILE_NAME
    return candidate if candidate.is_file() else None


def _read_desktop_record() -> dict[str, Any] | None:
    """The desktop pid file's record (pid, port, origin), or None if unusable."""
    path = _desktop_pid_file()
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    return {**data, "pid": pid}


def _scope_override() -> bool | None:
    """An operator's explicit scope choice, or None to detect it.

    ``LEO_SERVICE_SCOPE`` accepts ``system``/``user``; anything else (unset,
    a typo) falls through to detection rather than silently picking a scope.
    """
    value = (os.getenv("LEO_SERVICE_SCOPE") or "").strip().lower()
    if value == "system":
        return False
    if value == "user":
        return True
    return None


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
            return ServiceTarget("systemd", _systemd_unit(), _scope_override())
        if override == "launchd":
            return ServiceTarget("launchd", _launchd_label())
        platform = sys.platform
    if platform.startswith("linux"):
        return ServiceTarget("systemd", _systemd_unit(), _scope_override())
    if platform == "darwin":
        return ServiceTarget("launchd", _launchd_label())
    if platform == "win32":
        # Windows ships no service supervisor: the desktop shell is the only
        # thing that manages the backend, and only while it is actually alive
        # (a crash can leave the pid file behind).
        record = _read_desktop_record()
        if record is not None and _pid_alive(record["pid"]):
            return ServiceTarget("desktop", _desktop_pid_name())
    return ServiceTarget("none", "")


# Properties one `systemctl show` answers and every scope-aware caller reuses.
_SHOW_PROPERTIES = (
    "LoadState", "ActiveState", "MainPID", "FragmentPath",
    "ActiveEnterTimestamp", "ExecMainStartTimestamp", "NRestarts",
)


def _systemctl(*args: str, user_scope: bool = True) -> list[str]:
    return ["systemctl", "--user", *args] if user_scope else ["systemctl", *args]


def _systemd_show(
    runner: Runner, unit: str, *, user_scope: bool, properties: Sequence[str] = _SHOW_PROPERTIES,
) -> dict[str, str]:
    """Query one manager for ``unit`` and parse ``Key=Value`` output.

    An unknown unit is answered with ``LoadState=not-found`` (and an empty
    ``FragmentPath``), so a caller can tell "this manager does not know the
    unit" from "the unit is loaded but stopped".
    """
    args: list[str] = ["show", unit]
    for name in properties:
        args.extend(("-p", name))
    done = _run(_systemctl(*args, user_scope=user_scope), runner)
    props: dict[str, str] = {}
    for line in _text(done.stdout).splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value.strip()
    return props


def _unit_known(props: dict[str, str]) -> bool:
    """True when a manager actually knows the unit (loaded, not ``not-found``)."""
    load_state = str(props.get("LoadState") or "").strip().lower()
    if load_state:
        return load_state != "not-found"
    # Older systemd may omit LoadState; a FragmentPath or an active state is
    # still evidence the unit exists.
    return bool(props.get("FragmentPath")) or bool(props.get("ActiveState"))


def detect_scope(
    runner: Runner, target: ServiceTarget | None = None, *, platform: str | None = None,
) -> ServiceTarget:
    """Resolve which systemd manager owns ``target``'s unit.

    The system manager is asked first, then ``--user``: the deployed template
    is a system unit, and a user unit is only found in its own manager. An
    explicit ``LEO_SERVICE_SCOPE`` (or the target's already-set ``user_scope``)
    wins without asking. launchd and ``none`` hosts are returned unchanged.

    When neither manager knows the unit, ``user_scope`` stays ``None`` so
    callers report "not found", not a false scope.
    """
    current = target or resolve_target(platform)
    if current.manager != "systemd":
        return current
    if current.user_scope is not None:
        return current
    props = _systemd_show(runner, current.name, user_scope=False,
                          properties=("LoadState", "FragmentPath"))
    if _unit_known(props):
        return ServiceTarget(current.manager, current.name, False)
    props = _systemd_show(runner, current.name, user_scope=True,
                          properties=("LoadState", "FragmentPath"))
    if _unit_known(props):
        return ServiceTarget(current.manager, current.name, True)
    return ServiceTarget(current.manager, current.name, None)


# ---------------------------------------------------------------------------
# Supervisor argv (fixed, never model-controlled)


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
    # The scope was already detected by the caller; query the same manager.
    return _systemd_show(
        runner, target.name,
        user_scope=bool(target.user_scope),
        properties=("ActiveState", "MainPID", "ActiveEnterTimestamp",
                    "ExecMainStartTimestamp", "NRestarts"),
    )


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
        version=__version__,
        detail=state or "unknown",
        extra={
            "restarts": props.get("NRestarts", ""),
            # Which manager answered: "system" or "user" (None when the unit was
            # found in neither). Callers print it so a "not running" claim can
            # be traced to a scope instead of being asserted blindly.
            "scope": None if target.user_scope is None
            else ("user" if target.user_scope else "system"),
        },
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
        version=__version__,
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


def _pid_alive(pid: int) -> bool:
    """True when ``pid`` is alive (a Windows-safe existence probe)."""
    if pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - Windows only
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _status_desktop(target: ServiceTarget) -> ServiceSnapshot:
    """The desktop-managed backend, read from the shell's pid file."""
    record = _read_desktop_record()
    if record is None:
        return ServiceSnapshot(
            manager="desktop", name=target.name, running=False,
            detail="no desktop backend pid file",
        )
    pid = record["pid"]
    running = _pid_alive(pid)
    return ServiceSnapshot(
        manager="desktop", name=target.name, running=running,
        pid=pid if running else None,
        uptime_seconds=_process_uptime(pid) if running else None,
        version=__version__,
        detail="running" if running else "pid file present, process gone",
        extra={"origin": record.get("origin"), "port": record.get("port")},
    )


def status(runner: Runner | None = None, *, platform: str | None = None) -> ServiceSnapshot:
    """Observe the service: running state, pid, uptime and version.

    ``version`` is always the version of the process that asked -- this one --
    and is labelled as such in ``extra["version_source"]``. The supervisor does
    not expose the running unit's package version, so claiming a running
    service's version from here would be a guess: after an upgrade the unit may
    still run the old code. ``started_at``/``uptime_seconds`` are the running
    service's own facts, read from the supervisor.
    """
    run = runner or subprocess.run
    target = detect_scope(run, resolve_target(platform))
    if target.manager == "systemd":
        snapshot = _status_systemd(run, target)
    elif target.manager == "launchd":
        snapshot = _status_launchd(run, target)
    elif target.manager == "desktop":
        snapshot = _status_desktop(target)
    else:
        return ServiceSnapshot(
            manager="none", name="", running=False,
            detail=f"no service manager on {platform or sys.platform}",
        )
    snapshot.extra = {**snapshot.extra, "version_source": "client"}
    return snapshot


# ---------------------------------------------------------------------------
# Logs


def _journalctl(unit: str, lines: int, *, user_scope: bool) -> list[str]:
    argv = ["journalctl"]
    if user_scope:
        argv.append("--user")
    return [*argv, "-u", unit, "-n", str(lines), "--no-pager"]


def _systemd_logs(runner: Runner, target: ServiceTarget, lines: int) -> dict[str, Any]:
    done = _run(
        _journalctl(target.name, lines, user_scope=bool(target.user_scope)),
        runner,
    )
    return {
        "manager": "systemd",
        "name": target.name,
        "lines": _text(done.stdout).splitlines()[-lines:],
        "returncode": done.returncode,
        "error": _text(done.stderr).strip() or None,
        "scope": None if target.user_scope is None
        else ("user" if target.user_scope else "system"),
    }


def _launchd_log_paths() -> list[str]:
    from pathlib import Path

    logs = Path.home() / ".config" / "leo" / "logs"
    return [str(logs / "serve.err.log"), str(logs / "serve.log")]


def _launchd_logs(runner: Runner, lines: int) -> dict[str, Any]:
    from pathlib import Path

    # The LaunchAgent writes to fixed files (see onboarding_wizard): stdout in
    # serve.log, stderr in serve.err.log. Tailing both in one `tail` call
    # interleaves them without any timestamp to restore the real order, so each
    # file is tailed on its own and the chunks are merged by file mtime -- the
    # most recently written file's lines come last. Within one file the order
    # is exact; across files it is only as good as the mtime.
    existing = [
        Path(path) for path in _launchd_log_paths() if Path(path).is_file()
    ]
    if not existing:
        return {
            "manager": "launchd", "name": _launchd_label(), "lines": [],
            "error": "no LaunchAgent log files found",
        }
    existing.sort(key=lambda path: path.stat().st_mtime)
    merged: list[str] = []
    errors: list[str] = []
    returncode = 0
    for path in existing:
        done = _run(["tail", "-n", str(lines), str(path)], runner)
        returncode = returncode or done.returncode
        if done.returncode != 0:
            errors.append(_text(done.stderr).strip() or f"tail failed for {path.name}")
            continue
        merged.extend(_text(done.stdout).splitlines())
    return {
        "manager": "launchd",
        "name": _launchd_label(),
        # The whole merged window is bounded by the caller's line count: keep
        # the most recent lines, which come from the most recently written file.
        "lines": merged[-lines:],
        "files": [str(path) for path in existing],
        "returncode": returncode,
        "error": "; ".join(errors) or None,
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
    target = detect_scope(run, resolve_target(platform))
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
    done = _run(
        _systemctl("stop", target.name, user_scope=bool(target.user_scope)),
        runner, timeout=timeout + 10,
    )
    if done.returncode != 0:
        return False, f"systemctl stop failed: {_text(done.stderr).strip() or done.returncode}"
    return True, "stop requested"


def _start_systemd(runner: Runner, target: ServiceTarget) -> tuple[bool, str]:
    done = _run(
        _systemctl("start", target.name, user_scope=bool(target.user_scope)), runner
    )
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
    # ``-k`` is what makes this a start after a stop: plain kickstart is a
    # no-op while the job is still running, which would silently skip the start.
    done = _run(_launchctl("kickstart", "-k", f"{_gui_domain()}/{target.name}"), runner)
    if done.returncode != 0:
        return False, f"launchctl kickstart failed: {_text(done.stderr).strip() or done.returncode}"
    return True, "start requested"


# The desktop shell is the supervisor: the backend cannot respawn itself, and
# the shell has no server to receive a request. So the backend writes a marker
# next to the shell's pid file and the shell -- which owns the child -- restarts
# it (see the reload watcher in desktop/main.js).
DESKTOP_RELOAD_FILE_NAME = "desktop-reload.json"


def _desktop_reload_file() -> "Path":
    from pathlib import Path

    home = os.getenv("LEO_HOME") or str(Path.home() / ".config" / "leo")
    return Path(home) / DESKTOP_RELOAD_FILE_NAME


def _stop_desktop(runner: Runner, target: ServiceTarget, timeout: float) -> tuple[bool, str]:
    """Ask the desktop shell to restart its backend; it owns the process tree.

    Returns as soon as the request is recorded: the restart itself kills this
    process, so waiting for it here would only ever see ourselves die.
    """
    record = _read_desktop_record()
    if record is None:
        return False, "desktop backend pid file is missing or unreadable"
    if not _pid_alive(record["pid"]):
        # A crash can leave the pid file behind: nobody would consume the
        # request and the shell would reject the pid anyway, so say so instead
        # of claiming a restart that cannot happen.
        return False, (
            f"the desktop backend recorded in the pid file (pid {record['pid']}) is not running"
        )
    file = _desktop_reload_file()
    payload = {
        "pid": record["pid"],
        "requestedAt": datetime.now(timezone.utc).isoformat(),
    }
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        temp = file.with_name(f"{file.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        os.replace(temp, file)
    except OSError as exc:
        return False, f"could not write the reload request: {type(exc).__name__}"
    return True, "reload requested from the desktop shell"


def _start_desktop(runner: Runner, target: ServiceTarget) -> tuple[bool, str]:
    # The shell restarts the backend after the stop; there is nothing for this
    # process to start (it is the one being replaced).
    return False, "the desktop shell owns the restart; no separate start"


def restart(
    runner: Runner | None = None,
    *,
    platform: str | None = None,
    stop_timeout: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    settle_timeout: float = DEFAULT_SETTLE_TIMEOUT_SECONDS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Gracefully restart the service: stop, wait (bounded), then start.

    Returns a report naming whether the stop was observed, whether the service
    actually came back and -- read back from the supervisor, not assumed -- the
    new pid and version. A start that only asked the supervisor to start is not
    a restart: if the unit is not running afterwards (a crash loop, a failed
    exec) the report says ``restarted: False`` with the reason. If the process
    is still alive after ``stop_timeout`` the restart is abandoned rather than
    starting a second copy.
    """
    run = runner or subprocess.run
    target = detect_scope(run, resolve_target(platform))
    if target.manager == "none":
        return {
            "manager": "none", "name": "", "restarted": False,
            "error": f"no service manager on {platform or sys.platform}",
        }
    before = status(run, platform=platform)
    if target.manager == "systemd":
        stop_ok, stop_detail = _stop_systemd(run, target, stop_timeout)
    elif target.manager == "desktop":
        stop_ok, stop_detail = _stop_desktop(run, target, stop_timeout)
    else:
        stop_ok, stop_detail = _stop_launchd(run, target, stop_timeout)
    if not stop_ok:
        # The stop request itself failed. The service may have been left
        # stopped anyway (a partial stop, a supervisor error after killing it),
        # so making the error path safe is the same work as making it available:
        # ask the supervisor to start it and report whether it came back.
        start_ok, start_detail = _start(run, target)
        recovered = status(run, platform=platform) if start_ok else None
        return {
            "manager": target.manager, "name": target.name, "restarted": False,
            "error": stop_detail, "before_pid": before.pid,
            "restart_aborted": True,
            "started_again": bool(start_ok and recovered is not None and recovered.running),
            "start_detail": start_detail,
            "running": bool(recovered.running) if recovered is not None else None,
            "pid": recovered.pid if recovered is not None else None,
        }
    if target.manager == "desktop":
        # The shell has accepted the reload: it stops this process and starts a
        # new backend. There is nothing to poll for from inside the process
        # that is about to die, so report the handoff honestly.
        return {
            "manager": target.manager, "name": target.name,
            "restarted": True, "handoff": True, "stop_detail": stop_detail,
            "before_pid": before.pid,
            "error": None,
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
    start_ok, start_detail = _start(run, target)
    # A successful `systemctl start` only means the job was queued: a unit that
    # crash-loops returns 0 and then dies. Give it a bounded moment to stay up
    # and report what the supervisor actually says afterwards.
    after = _settled_status(
        run, platform, start_ok=start_ok,
        settle_timeout=settle_timeout, poll_seconds=poll_seconds,
        sleeper=sleeper, clock=clock,
    )
    restarted = bool(start_ok and after.running)
    if restarted:
        error = None
    elif not start_ok:
        error = start_detail
    else:
        error = (
            f"start requested but the service is not running ({after.detail or 'unknown state'})"
        )
    return {
        "manager": target.manager,
        "name": target.name,
        "restarted": restarted,
        "stopped": True,
        "start_detail": start_detail,
        "before_pid": before.pid,
        "pid": after.pid,
        "running": after.running,
        "version": after.version,
        "uptime_seconds": after.uptime_seconds,
        "detail": after.detail,
        "error": error,
    }


def _start(runner: Runner, target: ServiceTarget) -> tuple[bool, str]:
    if target.manager == "systemd":
        return _start_systemd(runner, target)
    if target.manager == "desktop":
        return _start_desktop(runner, target)
    return _start_launchd(runner, target)


def _settled_status(
    runner: Runner,
    platform: str | None,
    *,
    start_ok: bool,
    settle_timeout: float,
    poll_seconds: float,
    sleeper: Callable[[float], None],
    clock: Callable[[], float],
) -> ServiceSnapshot:
    """Status after a start, waiting (bounded) for a crash-looping unit to die.

    When the start failed there is nothing to wait for; when it succeeded, a
    service that is running at the first look is returned immediately, and one
    that is not gets up to ``settle_timeout`` to come back before we conclude
    it did not.
    """
    after = status(runner, platform=platform)
    if not start_ok or after.running:
        return after
    deadline = clock() + max(0.0, settle_timeout)
    while clock() < deadline:
        sleeper(poll_seconds)
        after = status(runner, platform=platform)
        if after.running:
            break
    return after



__all__ = [
    "DEFAULT_LAUNCHD_LABEL",
    "DEFAULT_SYSTEMD_UNIT",
    "MAX_LOG_LINES",
    "ServiceSnapshot",
    "ServiceTarget",
    "detect_scope",
    "logs",
    "resolve_target",
    "restart",
    "status",
]

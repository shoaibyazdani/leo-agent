"""Background process tools: start, status, log and stop tracked subprocesses.

A background process is a real local subprocess launched with
``asyncio.create_subprocess_exec`` and tracked in one bounded, in-process
:class:`ProcessTable`. Every command goes through the same policy as the
``shell`` tool before it can spawn:

* :func:`leo.tools.shell_policy.preflight` runs first (hardline blocklist,
  deny globs, disabled shell), so a forbidden command never starts;
* the registered spec is ``RiskLevel.MEDIUM`` at minimum and
  :func:`leo.tools.shell_policy.assess_command` raises (never lowers) that
  tier, so a dangerous command still needs the executor's approval;
* the working directory is confined to the configured allowed roots with the
  same resolver the filesystem tools use.

Completion is delivered, not polled: when the starting turn has an origin
chat and the host injected a ``process_completion`` service, exit (success,
failure, killed or stopped) invokes that handler exactly once with the exit
code and a bounded log tail. The host wakes the agent in the originating
conversation (or folds the result into a live turn there), so a promised
"next message" follow-through happens without the user writing again.
Tracking is durable (issue #416): a detached wrapper writes output and
the real exit code to files beside the database, so a LEO restart
mid-run still delivers the completion — or an honest interrupted
report — to the originating chat exactly once.

State is deliberately small and bounded:

* at most :data:`MAX_TRACKED_PROCESSES` handles are kept, so a model that
  loops on ``process_start`` cannot exhaust pids, file descriptors or memory;
  exited processes are reaped and evicted before a running one is touched;
* each process keeps only a rolling tail of at most
  :data:`MAX_LOG_CHARS` characters of combined stdout/stderr;
* environment values supplied at start are never echoed back: status and log
  output name variables only and report their values as redacted.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import signal
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .. import background_work
from ..contracts import RiskLevel, ToolSpec, new_id
from ..logging import get_logger
from .builtins import _safe_path
from .shell_policy import assess_command, preflight as shell_preflight

_LOG = get_logger("tools.process")

TOOL_NAMES = ("process_start", "process_status", "process_log", "process_stop")

# Bounded state. Exited processes are evicted first; only then is a live one
# refused, so a busy agent cannot silently lose a process it still needs.
MAX_TRACKED_PROCESSES = 16
MAX_LOG_CHARS = 64 * 1024
MAX_LOG_LINES = 500
DEFAULT_LOG_LINES = 100
MAX_ENV_VARS = 32
MAX_ENV_VALUE_CHARS = 4096
MAX_COMMAND_CHARS = 8192
STOP_GRACE_SECONDS = 3.0


def _sigkill() -> int:
    """SIGKILL where the platform has it; 9 elsewhere (Windows).

    ``signal.SIGKILL`` does not exist on Windows, so evaluating it there
    raises AttributeError mid-stop — after SIGTERM, before the terminal
    record. ``os.kill(pid, 9)`` on Windows is TerminateProcess, which is
    the escalation this is for.
    """
    return int(getattr(signal, "SIGKILL", 9))
# Log tail handed to the completion handler; the full bounded tail stays
# available through process_log.
COMPLETION_LOG_CHARS = 4000
# After the direct child exits, a grandchild that inherited the output pipe can
# keep it open forever. The reader gets this long to reach EOF before the pipe
# is closed underneath it, so the exit is never held hostage by such a holder.
DRAIN_GRACE_SECONDS = 1.0

# Environment names whose values are secrets regardless of what the caller
# passes. process_start refuses to accept these through the model tool at all.
_SECRET_ENV_MARKERS = (
    "TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "APIKEY", "CREDENTIAL",
    "PRIVATE_KEY", "ACCESS_KEY", "SESSION_KEY",
)

# LEO's own credentials: these carry authority over LEO itself (the API and
# gateway tokens are accepted as full access by the local API and gateway), so
# a model-started process must not be able to read them and act as a trusted
# holder. The credential store key is here because it would let a child
# decrypt the integration store; the WhatsApp bridge, node and webhook tokens
# are the rest of the authority-bearing set the code reads from the env.
LEO_CREDENTIAL_ENV: tuple[str, ...] = (
    "LEO_API_TOKEN",
    "LEO_CREDENTIALS_KEY",
    "LEO_GATEWAY_TOKEN",
    "LEO_GATEWAY_TICKET",
    "LEO_WHATSAPP_BRIDGE_TOKEN",
    "LEO_NODE_TOKEN",
    "LEO_WEBHOOK_SECRET",
)


def _provider_key_envs() -> list[str]:
    """Every provider api-key env name the model presets know about."""
    from ..models.presets import PRESETS

    names = {preset.get("api_key_env") for preset in PRESETS.values()}
    names.update(
        env for preset in PRESETS.values()
        for env in (preset.get("extra_header_env") or {}).values()
    )
    return sorted(name for name in names if name)


def _channel_credential_envs() -> list[str]:
    """Every SECRET environment name the channel adapters read."""
    from ..integrations.channels.specs import FieldKind, channel_specs

    names: set[str] = set()
    for spec in channel_specs().values():
        names.update(field.name for field in spec.fields if field.kind is FieldKind.SECRET)
    return sorted(names)


def credential_env_names() -> frozenset[str]:
    """All environment names the app reads as a credential.

    One list, derived from the same sources that actually consume the values
    (model presets, channel adapter specs, LEO's own tokens), so the child
    environment denylist cannot drift from what the app knows. Computed once
    and cached: the inputs are static code metadata.
    """
    global _CREDENTIAL_ENV_CACHE
    if _CREDENTIAL_ENV_CACHE is None:
        _CREDENTIAL_ENV_CACHE = frozenset(
            (*LEO_CREDENTIAL_ENV, *_provider_key_envs(), *_channel_credential_envs())
        )
    return _CREDENTIAL_ENV_CACHE


_CREDENTIAL_ENV_CACHE: frozenset[str] | None = None


def _is_secret_name(name: str) -> bool:
    upper = name.upper()
    return any(marker in upper for marker in _SECRET_ENV_MARKERS)


@dataclass
class ProcessHandle:
    """One tracked background process and its bounded rolling output."""

    id: str
    command: str
    cwd: str
    argv: list[str]
    env_names: list[str]
    proc: asyncio.subprocess.Process
    started_at: float
    exited_at: float | None = None
    exit_code: int | None = None
    log: str = ""
    log_chars: int = 0  # total characters ever written (tail is kept only)
    reader: asyncio.Task[Any] | None = field(default=None, repr=False)
    # Origin chat of the starting turn and the host completion handler.
    # Both are captured at start: the turn that asked is where the result
    # belongs, even if the user has moved to another chat by exit time.
    origin: dict[str, str] = field(default_factory=dict)
    on_complete: Any = field(default=None, repr=False)
    completion_notified: bool = False
    # True only once the handler returned successfully. Until then reap()
    # keeps the exited handle, so a failed wake/delivery stays readable
    # via process_status/process_log instead of vanishing on the next poll.
    completion_delivered: bool = False
    watcher: asyncio.Task[Any] | None = field(default=None, repr=False)
    # The child's stdout transport, kept so the pipe can be closed after the
    # child exits even when a grandchild still holds the write end open.
    transport: Any = field(default=None, repr=False)
    log_path: str = ""
    exit_path: str = ""
    durable: bool = False
    started_wall: float = 0.0

    def append(self, chunk: str) -> None:
        self.log_chars += len(chunk)
        self.log += chunk
        if len(self.log) > MAX_LOG_CHARS:
            self.log = self.log[-MAX_LOG_CHARS:]

    @property
    def running(self) -> bool:
        return self.exit_code is None and self.exited_at is None

    def uptime(self) -> float:
        end = self.exited_at if self.exited_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)


class ProcessTable:
    """Bounded, ordered map of tracked processes (insertion order = age)."""

    def __init__(self, max_processes: int = MAX_TRACKED_PROCESSES) -> None:
        self.max_processes = max(1, int(max_processes))
        self._items: "OrderedDict[str, ProcessHandle]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._items)

    def get(self, process_id: str) -> ProcessHandle | None:
        key = str(process_id or "")
        if not key:
            return None
        handle = self._items.get(key)
        if handle is not None:
            return handle
        # Prefix matching is best effort, like a short session id: it only
        # works while exactly one tracked id starts with the key, and tracked
        # processes churn, so a prefix that resolves now may become ambiguous
        # (or point at a different process) later. Callers should keep and use
        # the full id; an ambiguous prefix is reported as unknown rather than
        # guessing one process.
        matches = [h for name, h in self._items.items() if name.startswith(key)]
        return matches[0] if len(matches) == 1 else None

    def list(self) -> list[ProcessHandle]:
        self.reap()
        return list(self._items.values())

    def reap(self) -> int:
        """Drop exited processes whose reader has finished; return the count.

        An exited handle whose completion delivery has not succeeded yet
        is kept: it is the only readable record of the result when the
        wake/delivery failed, so a routine status/list poll must not drop
        it before anyone has seen the completion.
        """
        self.refresh()
        gone = [
            key for key, handle in self._items.items()
            if not handle.running
            and (handle.reader is None or handle.reader.done())
            and not (
                handle.origin and handle.on_complete is not None
                and not handle.completion_delivered
            )
        ]
        for key in gone:
            self._items.pop(key, None)
        return len(gone)

    def refresh(self) -> None:
        """Record exits observed by the OS for every tracked process."""
        for handle in self._items.values():
            if handle.running:
                _record_exit(handle)

    def claim_slot(self) -> str | None:
        """Make room for one more process; return a refusal reason or None."""
        self.reap()
        if len(self._items) < self.max_processes:
            return None
        # Undelivered exited handles are kept for readability, but they must
        # not pin the table forever: under slot pressure the oldest such
        # handle is evicted before a new spawn is refused.
        for key, handle in list(self._items.items()):
            if len(self._items) < self.max_processes:
                break
            if not handle.running:
                self._items.pop(key, None)
        if len(self._items) < self.max_processes:
            return None
        # Full of live processes: refuse rather than evict something running.
        running = sum(1 for handle in self._items.values() if handle.running)
        return (
            f"process limit reached ({len(self._items)}/{self.max_processes} tracked, "
            f"{running} running); stop one with process_stop first"
        )

    def add(self, handle: ProcessHandle) -> None:
        self._items[handle.id] = handle

    def remove(self, process_id: str) -> ProcessHandle | None:
        return self._items.pop(process_id, None)


# One table per event loop keeps async tests isolated from each other; the
# composition root simply uses whichever loop is running.
_TABLES: dict[Any, ProcessTable] = {}


def _table(ctx: Mapping[str, Any] | None = None) -> ProcessTable:
    services = (ctx or {}).get("services") if isinstance(ctx, Mapping) else None
    injected = services.get("processes") if isinstance(services, Mapping) else None
    if isinstance(injected, ProcessTable):
        return injected
    loop = asyncio.get_running_loop()
    table = _TABLES.get(loop)
    if table is None:
        # Prune tables whose loop is gone so a long-lived host stays bounded.
        for dead in [key for key in _TABLES if key.is_closed()]:
            _TABLES.pop(dead, None)
        table = ProcessTable()
        _TABLES[loop] = table
    return table


def reset_process_table() -> None:
    """Test hook: forget every table so the next call starts clean."""
    _TABLES.clear()


def _child_env(extra: Mapping[str, Any] | None) -> tuple[dict[str, str], list[str]]:
    """Build the child environment, returning (env, accepted variable names).

    Inherited values are passed through untouched; extra variables are added
    only after their names are validated. Values are never returned to the
    caller, only the names.
    """
    env = {key: value for key, value in os.environ.items() if key not in credential_env_names()}
    names: list[str] = []
    if not extra:
        return env, names
    if len(extra) > MAX_ENV_VARS:
        raise ValueError(f"env accepts at most {MAX_ENV_VARS} variables")
    for raw_name, raw_value in extra.items():
        name = str(raw_name)
        if not name or not name.replace("_", "a").isalnum() or not name[0].isalpha():
            raise ValueError(f"invalid environment variable name: {name[:64]!r}")
        if _is_secret_name(name):
            raise PermissionError(
                f"environment variable {name} looks like a secret; "
                "the process tools never accept credentials"
            )
        value = str(raw_value)
        if len(value) > MAX_ENV_VALUE_CHARS:
            raise ValueError(f"environment variable {name} exceeds {MAX_ENV_VALUE_CHARS} characters")
        if "\x00" in value:
            raise ValueError(f"environment variable {name} contains a NUL byte")
        env[name] = value
        names.append(name)
    return env, names


# Detached supervisor: owns the child, appends output to the durable log
# file and records the real returncode, so both survive LEO itself dying.
# SIGTERM/SIGINT are ignored by the wrapper (the child shares the process
# group and receives the signal directly); the exit file is still
# written. A spawn failure inside the wrapper (bad interpreter, lost
# executable race) is written to the log with SPAWN_ERROR_MARKER and a
# 126/127 exit code, and no started file appears, so process_start can
# surface it to the caller instead of announcing a fake completion.
# Output is copied through a pipe with a bounded log file: a chatty
# process cannot fill the disk the way an unbounded append would.
SPAWN_ERROR_MARKER = "LEO_SPAWN_ERROR:"
_WRAPPER = r"""
import os, signal, subprocess, sys, threading
log_path, exit_path, started_path = sys.argv[1], sys.argv[2], sys.argv[3]
argv = sys.argv[5:]
log = open(log_path, "ab+", buffering=0)
def _write_exit(code):
    tmp = exit_path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(str(code))
    os.replace(tmp, exit_path)
try:
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
except OSError as exc:
    code = 127 if isinstance(exc, FileNotFoundError) else 126
    try:
        log.write(("LEO_SPAWN_ERROR: %s: %s\n"
                   % (type(exc).__name__, exc)).encode())
        log.close()
    except OSError:
        pass
    _write_exit(code)
    sys.exit(0)
with open(started_path, "w") as fh:
    fh.write("%d %d" % (os.getpid(), child.pid))
def _term(signum, frame):
    pass
signal.signal(signal.SIGTERM, _term)
signal.signal(signal.SIGINT, _term)
CAP = 1000000
KEEP = 262144
def _copy():
    size = 0
    try:
        while True:
            chunk = os.read(child.stdout.fileno(), 65536)
            if not chunk:
                break
            log.write(chunk)
            size += len(chunk)
            if size > CAP:
                log.seek(-KEEP, os.SEEK_END)
                tail = log.read()
                log.seek(0)
                log.truncate()
                log.write(tail)
                size = len(tail)
    except (OSError, ValueError):
        pass
reader = threading.Thread(target=_copy, daemon=True)
reader.start()
code = child.wait()
reader.join(timeout=2)
try:
    log.close()
except OSError:
    pass
_write_exit(code)
"""


def _validate_executable(argv0: str, cwd: Path, env: Mapping[str, str]) -> None:
    """Resolve argv[0] the way the child will, against cwd + child env.

    The wrapper's Popen inherits the requested cwd, so a relative path
    (``./script``) and relative PATH entries resolve there, not against
    LEO's own cwd; and a non-executable file must be refused here, not
    discovered as a silent wrapper death. The wrapper handshake is the
    second line of defence for races (bad interpreter, deleted file).
    """
    if "/" in argv0 or os.sep in argv0 or (os.altsep and os.altsep in argv0):
        candidate = Path(argv0)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        if not candidate.exists():
            raise FileNotFoundError(
                f"command not found: {argv0!r} "
                "(check the executable name or use its full path)"
            )
        if candidate.is_dir():
            raise PermissionError(f"not permitted to execute {argv0!r}: is a directory")
        if sys.platform == "win32":
            pathext = {
                ext.lower()
                for ext in env.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
            }
            if candidate.suffix.lower() not in pathext:
                raise PermissionError(
                    f"not permitted to execute {argv0!r}: not an executable file"
                )
        elif not os.access(candidate, os.X_OK):
            raise PermissionError(
                f"not permitted to execute {argv0!r}: file is not executable"
            )
        return
    search_entries = []
    for entry in env.get("PATH", "").split(os.pathsep):
        if not entry:
            # An empty PATH entry means the child's cwd, not LEO's.
            search_entries.append(str(cwd))
        elif not Path(entry).is_absolute():
            search_entries.append(str(cwd / entry))
        else:
            search_entries.append(entry)
    if shutil.which(argv0, path=os.pathsep.join(search_entries)) is None:
        raise FileNotFoundError(
            f"command not found: {argv0!r} "
            "(check the executable name or use its full path)"
        )


def _record_exit(handle: ProcessHandle) -> None:
    """Mark exited from the wrapper's exit file (real child returncode)."""
    code = background_work.read_exit_code(handle.exit_path)
    if code is not None:
        handle.exit_code = code
        handle.exited_at = handle.exited_at or time.monotonic()
    elif handle.proc.returncode is not None and not handle.exit_path:
        handle.exit_code = handle.proc.returncode
        handle.exited_at = handle.exited_at or time.monotonic()


def _retire_output_pipe(handle: ProcessHandle) -> None:
    """Close the child's stdout transport so a lingering grandchild cannot pin it.

    The read side is ours; closing it feeds EOF to the stream and releases the
    descriptor even when an orphaned descendant still holds the write end.
    """
    transport = handle.transport
    if transport is None:
        return
    try:
        transport.close()
    except Exception:  # noqa: BLE001 - pipe teardown is best effort
        pass


def _drain_chunk(handle: ProcessHandle, offset: int) -> tuple[bytes, int]:
    """Read the next log chunk, resyncing after wrapper log rotation.

    The wrapper bounds the durable log by truncating it to its last
    256 KB past 1 MB, so the file can shrink below this reader's byte
    offset; reading from the stale offset would return empty forever
    and the final output would never reach the completion tail. On a
    shrink, the in-memory tail is rebuilt from the file (the file is
    authoritative) and reading resumes at the current end.
    """
    try:
        size = os.path.getsize(handle.log_path)
    except OSError:
        return b"", offset
    if size < offset:
        tail = background_work.read_log_tail(handle.log_path, MAX_LOG_CHARS)
        if tail:
            handle.log = tail
            handle.log_chars = max(handle.log_chars, len(tail))
        return b"", size
    try:
        with open(handle.log_path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read(65536)
            return chunk, fh.tell()
    except OSError:
        return b"", offset


async def _drain(handle: ProcessHandle) -> None:
    """Tail the durable log file until the wrapper records the exit.

    The file (not a pipe) is the output channel, so output written while
    LEO is down is still there at recovery. Polling is bounded and the
    in-memory tail stays capped by :meth:`ProcessHandle.append`.
    """
    offset = 0
    try:
        while True:
            chunk, offset = _drain_chunk(handle, offset)
            if chunk:
                handle.append(chunk.decode("utf-8", errors="replace"))
                continue
            _record_exit(handle)
            if not handle.running:
                # Drain to EOF: output can land between the empty read
                # and the exit file appearing.
                while True:
                    chunk, offset = _drain_chunk(handle, offset)
                    if not chunk:
                        break
                    handle.append(chunk.decode("utf-8", errors="replace"))
                break
            if handle.proc.returncode is not None:
                # Wrapper died without an exit file (SIGKILL): give the
                # file one last read, then record what we know.
                await asyncio.sleep(0.05)
                while True:
                    chunk, offset = _drain_chunk(handle, offset)
                    if not chunk:
                        break
                    handle.append(chunk.decode("utf-8", errors="replace"))
                _record_exit(handle)
                if handle.running:
                    handle.exit_code = handle.proc.returncode
                    handle.exited_at = handle.exited_at or time.monotonic()
                break
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        _record_exit(handle)
        raise
    except Exception:  # noqa: BLE001 - reader must never crash the loop
        _record_exit(handle)


def _view(handle: ProcessHandle) -> dict[str, Any]:
    """Status projection; environment values are always redacted."""
    return {
        "process_id": handle.id,
        "command": handle.command,
        "cwd": handle.cwd,
        "pid": handle.proc.pid,
        "state": "running" if handle.running else "exited",
        "exit_code": handle.exit_code,
        "uptime_seconds": round(handle.uptime(), 3),
        "env": {name: "[REDACTED]" for name in handle.env_names},
        "log_chars": handle.log_chars,
    }


def _origin_from_ctx(ctx: Mapping[str, Any]) -> dict[str, str]:
    """Origin chat of the starting turn, from trusted context only.

    The executor stamps ``origin_context`` from the TurnContext; direct
    callers may pass the same shape. Model arguments never reach here, so a
    process cannot redirect its completion to a chat it did not start in.
    """
    raw = ctx.get("origin_context")
    if not isinstance(raw, Mapping):
        turn = ctx.get("turn_context")
        raw = turn if isinstance(turn, Mapping) else {}
    origin = {
        "channel": str(raw.get("channel") or ""),
        "target": str(raw.get("target") or ""),
        "conversation_id": str(raw.get("conversation_id") or ""),
        "thread_id": str(ctx.get("thread_id") or raw.get("thread_id") or ""),
    }
    return origin if (origin["conversation_id"] or (origin["channel"] and origin["target"])) else {}


def _completion_handler(ctx: Mapping[str, Any]) -> Any:
    services = ctx.get("services")
    handler = services.get("process_completion") if isinstance(services, Mapping) else None
    return handler if callable(handler) else None


async def _watch_completion(handle: ProcessHandle) -> None:
    """Persist terminal state, then deliver exactly once (#412/#416).

    Only an observed exit delivers: the reader finishing is not proof
    (process_stop cancels it after its drain timeout, which is also the
    path for an unkillable child, and a child can close stdout and keep
    running), so after the reader ends this waits for the direct child's
    real returncode. The reader is shielded, so cancelling this watcher
    does not cancel the reader, and the watcher's own cancellation
    (``cancelling() > 0``) propagates instead of being mistaken for the
    reader's — recovery owns delivery then. The durable row is marked
    terminal before the handler runs and the delivery is claimed
    atomically, so a restart anywhere in this path either redelivers
    from recovery or not at all, never twice. A handler failure is
    logged, never raised into the loop, and the handle stays tracked
    (see :meth:`ProcessTable.reap`) so the result remains readable via
    process_status/log until delivery succeeds.
    """
    try:
        if handle.reader is not None:
            await asyncio.shield(handle.reader)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise  # LEO itself is going down; recovery owns delivery
        # The reader itself was cancelled (e.g. process_stop's drain
        # timeout). That is not an exit; fall through to the real wait.
    except Exception:  # noqa: BLE001 - reader already records the exit
        pass
    _record_exit(handle)
    while handle.proc.returncode is None:
        # No exit observed yet: never announce "exited with code None"
        # for a process that is still running.
        await asyncio.shield(handle.proc.wait())
        _record_exit(handle)
    if handle.completion_notified:
        return
    handle.completion_notified = True
    # The durable file is the authoritative tail: a chatty process can
    # rotate it past the reader's offset, and the final output must
    # still be what the completion reports.
    file_tail = background_work.read_log_tail(
        handle.log_path, COMPLETION_LOG_CHARS)
    payload = {
        "process_id": handle.id,
        "command": handle.command,
        "cwd": handle.cwd,
        "exit_code": handle.exit_code,
        "uptime_seconds": round(handle.uptime(), 3),
        "log_tail": file_tail or handle.log[-COMPLETION_LOG_CHARS:],
        "origin": dict(handle.origin),
    }
    await background_work.record_terminal(
        handle.id, "exited", payload, exit_code=handle.exit_code)
    if handle.on_complete is None or not handle.origin:
        if not handle.origin:
            # Poll-only: nothing to deliver, close the row out.
            await background_work.finish_delivery(handle.id, True)
        return
    try:
        await background_work.deliver_once(handle.id, handle.on_complete, payload)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        _LOG.warning(
            "background process completion delivery failed",
            extra={"process_id": handle.id, "error": f"{type(exc).__name__}: {exc}"[:200]},
        )
    else:
        handle.completion_delivered = True


async def process_start(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Start one policy-checked background process and return its id."""
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string")
    if len(command) > MAX_COMMAND_CHARS:
        raise ValueError(f"command exceeds {MAX_COMMAND_CHARS} characters")
    settings = ctx["settings"]
    # Same policy entry point the executor applies to this tool name, so a
    # direct handler call cannot start what an executor call would deny. The
    # tier from assess_command is enforced by the executor's approval gate.
    violation = shell_preflight("process_start", {"command": command}, settings)
    if violation:
        raise PermissionError(violation)
    assess_command(command, settings)

    cwd = _safe_path(args.get("cwd") or ctx.get("workdir") or str(settings.root), ctx)
    if not cwd.is_dir():
        raise ValueError(f"cwd is not a directory: {cwd}")
    env, env_names = _child_env(args.get("env"))

    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"invalid command: {exc}") from exc
    if not argv:
        raise ValueError("command must be a non-empty string")

    table = _table(ctx)
    refusal = table.claim_slot()
    if refusal:
        raise RuntimeError(refusal)
    _validate_executable(argv[0], cwd, env)

    process_id = new_id("proc")
    state_dir = Path(settings.db_path).parent / "background-processes"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        state_dir = Path(cwd)
    log_path = str(state_dir / f"{process_id}.log")
    exit_path = str(state_dir / f"{process_id}.exit")
    started_path = f"{exit_path}.started"
    Path(log_path).touch(exist_ok=True)
    origin = _origin_from_ctx(ctx)
    on_complete = _completion_handler(ctx)
    # Persist the durable row BEFORE spawning: a LEO death after spawn
    # must never leave a detached wrapper nobody tracks. If tracking
    # cannot be persisted and a completion was promised to an origin
    # chat, fail closed instead of starting untracked work.
    durable = await background_work.record_start(
        work_id=process_id, kind="process", origin=origin,
        summary=command, payload={"command": command, "cwd": str(cwd)},
        pid=None, pgid=None, log_path=log_path, exit_path=exit_path,
    )
    if origin and not durable:
        raise RuntimeError(
            "could not persist background process tracking; "
            "not starting an untracked process"
        )
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _WRAPPER, log_path, exit_path,
            started_path, "--", *argv,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            # Own session/process group, so process_stop can signal every
            # descendant, and LEO dying does not take the wrapper with it.
            start_new_session=True,
        )
    except OSError as exc:
        await background_work.record_terminal(
            process_id, "failed",
            {"process_id": process_id, "command": command,
             "error": f"wrapper spawn failed: {exc}", "origin": origin})
        await background_work.finish_delivery(process_id, True)
        raise OSError(
            f"could not start {argv[0]!r}: {exc.strerror or exc}"
        ) from exc
    try:
        pgid = os.getpgid(proc.pid)
    except (OSError, AttributeError):
        pgid = proc.pid
    if durable and not await background_work.update_spawn(
            process_id, pid=proc.pid, pgid=pgid):
        # A pid-less row must not be silently accepted: retry once, and
        # if it still fails, recovery/status/stop resolve the pid from
        # the wrapper started file (background_work.resolve_spawn).
        await asyncio.sleep(0.05)
        if not await background_work.update_spawn(
                process_id, pid=proc.pid, pgid=pgid):
            _LOG.warning(
                "background process pid not recorded; started-file "
                "resolution will cover recovery and stop",
                extra={"process_id": process_id, "pid": proc.pid})
    # Handshake: the wrapper writes the started file once the real child
    # exists, or the exit file with a spawn-error marker if Popen failed
    # inside it. Surface that failure to the caller (as a direct spawn
    # would) instead of delivering a fake completion later.
    handshake_deadline = time.monotonic() + 5.0
    while not Path(started_path).exists():
        exit_code = background_work.read_exit_code(exit_path)
        if exit_code is not None:
            log_tail = background_work.read_log_tail(log_path)
            await background_work.record_terminal(
                process_id, "failed",
                {"process_id": process_id, "command": command,
                 "exit_code": exit_code, "log_tail": log_tail,
                 "origin": origin},
                exit_code=exit_code)
            await background_work.finish_delivery(process_id, True)
            marker = next(
                (line for line in log_tail.splitlines()
                 if line.startswith(SPAWN_ERROR_MARKER)), "")
            detail = marker[len(SPAWN_ERROR_MARKER):].strip()
            if detail.startswith("FileNotFoundError"):
                raise FileNotFoundError(
                    f"command not found: {argv[0]!r} ({detail})")
            if detail.startswith("PermissionError"):
                raise PermissionError(
                    f"not permitted to execute {argv[0]!r} ({detail})")
            raise OSError(f"could not start {argv[0]!r}: {detail or exit_code}")
        if proc.returncode is not None:
            await background_work.record_terminal(
                process_id, "failed",
                {"process_id": process_id, "command": command,
                 "error": "wrapper exited before confirming spawn",
                 "origin": origin})
            await background_work.finish_delivery(process_id, True)
            raise OSError(
                f"could not start {argv[0]!r}: wrapper exited early")
        if time.monotonic() >= handshake_deadline:
            _signal_group(proc.pid, _sigkill(), pgid=pgid)
            await background_work.record_terminal(
                process_id, "failed",
                {"process_id": process_id, "command": command,
                 "error": "wrapper did not confirm spawn", "origin": origin})
            await background_work.finish_delivery(process_id, True)
            raise OSError(f"could not start {argv[0]!r}: wrapper timed out")
        await asyncio.sleep(0.01)
    handle = ProcessHandle(
        id=process_id,
        command=command,
        cwd=str(cwd),
        argv=argv,
        env_names=env_names,
        proc=proc,
        started_at=time.monotonic(),
        started_wall=time.time(),
        log_path=log_path,
        exit_path=exit_path,
    )
    handle.origin = origin
    handle.on_complete = on_complete
    handle.durable = durable
    table.add(handle)
    handle.reader = asyncio.create_task(_drain(handle))
    # Watcher always runs: it persists terminal state even poll-only.
    handle.watcher = asyncio.create_task(_watch_completion(handle))
    view = _view(handle)
    view["completion_delivery"] = (
        "origin_chat" if handle.origin and handle.on_complete is not None
        else "poll_only"
    )
    view["durable"] = handle.durable
    return view


async def process_status(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Report running/exited, exit code and uptime for one process or all."""
    table = _table(ctx)
    process_id = args.get("process_id")
    if process_id:
        handle = table.get(str(process_id))
        if handle is None:
            row = await background_work.get(str(process_id))
            if row is None or row["kind"] != "process":
                raise LookupError(f"unknown process: {process_id}")
            exit_code = background_work.read_exit_code(row["exit_path"])
            if exit_code is None:
                exit_code = row["exit_code"]
            state = row["status"]
            if state == "running" and exit_code is not None:
                state = "exited"
            return {
                "process_id": row["id"], "command": row["summary"],
                "pid": background_work.resolve_spawn(row).get("pid"),
                "state": state,
                "exit_code": exit_code, "durable": True,
                "delivery_state": row["delivery_state"],
            }
        table.refresh()
        return _view(handle)
    table.reap()
    return {
        "processes": [_view(handle) for handle in table.list()],
        "count": len(table),
        "limit": table.max_processes,
        # Durable view across restarts: running/interrupted/recent work.
        "background_work": await background_work.list_work(),
    }


async def process_log(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Return the last N lines of one process's bounded, redacted output."""
    table = _table(ctx)
    handle = table.get(str(args.get("process_id") or ""))
    if handle is None:
        row = await background_work.get(str(args.get("process_id") or ""))
        if row is None or row["kind"] != "process":
            raise LookupError(f"unknown process: {args.get('process_id')}")
        try:
            lines = int(args.get("lines", DEFAULT_LOG_LINES))
        except (TypeError, ValueError):
            lines = DEFAULT_LOG_LINES
        lines = max(1, min(lines, MAX_LOG_LINES))
        tail = background_work.read_log_tail(
            row["log_path"], MAX_LOG_CHARS).splitlines()[-lines:]
        exit_code = background_work.read_exit_code(row["exit_path"])
        state = row["status"]
        if state == "running" and exit_code is not None:
            state = "exited"
        return {"process_id": row["id"], "state": state,
                "exit_code": exit_code if exit_code is not None
                else row["exit_code"],
                "lines": tail, "returned": len(tail), "durable": True}
    table.refresh()
    try:
        lines = int(args.get("lines", DEFAULT_LOG_LINES))
    except (TypeError, ValueError):
        lines = DEFAULT_LOG_LINES
    lines = max(1, min(lines, MAX_LOG_LINES))
    file_tail = background_work.read_log_tail(handle.log_path, MAX_LOG_CHARS)
    if file_tail and file_tail != handle.log:
        # The file is authoritative (rotation can leave the in-memory
        # tail stale even when it is the same length).
        handle.log = file_tail
        handle.log_chars = max(handle.log_chars, len(file_tail))
    all_lines = handle.log.splitlines()
    tail = all_lines[-lines:]
    return {
        "process_id": handle.id,
        "state": "running" if handle.running else "exited",
        "exit_code": handle.exit_code,
        "lines": tail,
        "returned": len(tail),
        "total_lines": len(all_lines),
        "truncated": len(all_lines) > len(tail) or handle.log_chars > len(handle.log),
        # Env values are never stored in the log; the child sees them only.
        "env": {name: "[REDACTED]" for name in handle.env_names},
    }


def _signal_group(pid: int, sig: int, pgid: int | None = None) -> str:
    """Signal the process group led by ``pid``; fall back to the process alone.

    process_start spawns each wrapper with ``start_new_session=True``, so
    the wrapper's pid is also its process-group id and signalling the
    group reaches every descendant the command spawned, which signalling
    the wrapper alone would leave running. Returns which target was
    signalled, for the tool result.
    """
    if sys.platform == "win32":
        try:
            # CTRL_BREAK goes to the new process group; SIGTERM maps to
            # TerminateProcess for the escalation path.
            os.kill(pid, signal.CTRL_BREAK_EVENT if sig == signal.SIGTERM else sig)
            return "process group"
        except (ProcessLookupError, PermissionError, OSError):
            return "none"
    try:
        os.killpg(pgid or os.getpgid(pid), sig)
        return "process group"
    except (ProcessLookupError, PermissionError):
        # The group (or leader) is already gone; fall back to the direct
        # process, which may still exist if the leader changed groups.
        try:
            os.kill(pid, sig)
            return "process"
        except ProcessLookupError:
            return "none"


async def _stop_durable(row: Any, ctx: dict[str, Any]) -> dict[str, Any]:
    """Stop a process known only from its durable row (after a restart).

    Identity is verified before signalling, so a reused pid is never
    killed. On a verified stop the terminal state is persisted and the
    completion is delivered once through the claim, racing safely with
    the recovery reattach poller if one is running. A pid-less row (LEO
    died, or the spawn update failed, before the pid was recorded)
    resolves its pid from the wrapper started file, same as recovery.
    """
    row = background_work.resolve_spawn(row)
    process_id = row["id"]
    exit_code = background_work.read_exit_code(row["exit_path"])
    if exit_code is not None or row["status"] != "running":
        return {
            "process_id": process_id,
            "state": "exited" if exit_code is not None else row["status"],
            "exit_code": exit_code if exit_code is not None else row["exit_code"],
            "stopped": False, "reason": "process already exited",
            "durable": True,
        }
    identity = background_work.identity_state(row)
    pid = row["pid"]
    if identity in ("dead", "mismatch"):
        return {
            "process_id": process_id, "state": row["status"],
            "exit_code": None, "stopped": False,
            "reason": (
                "process is no longer running"
                if identity == "dead"
                else "recorded pid now belongs to a different process; "
                     "refusing to signal it"
            ),
            "durable": True,
        }
    if identity != "match" or not pid:
        return {
            "process_id": process_id, "state": row["status"],
            "exit_code": None, "stopped": False,
            "reason": "cannot verify the recorded process identity on "
                      "this platform; refusing to signal an unverified pid",
            "durable": True,
        }
    pgid = row["pgid"] or pid
    signalled = _signal_group(int(pid), signal.SIGTERM, pgid=int(pgid))
    signal_sent = "SIGTERM"
    for escalation in (None, _sigkill()):
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        while time.monotonic() < deadline:
            exit_code = background_work.read_exit_code(row["exit_path"])
            if exit_code is not None:
                break
            if background_work.pid_alive(int(pid)) is False:
                break
            await asyncio.sleep(0.05)
        exit_code = background_work.read_exit_code(row["exit_path"])
        if exit_code is not None or escalation is not None:
            break
        _signal_group(int(pid), _sigkill(), pgid=int(pgid))
        signal_sent = "SIGKILL"
    exit_code = background_work.read_exit_code(row["exit_path"])
    if exit_code is None:
        # Wrapper may be dead without an exit file (SIGKILL): one last
        # check after a short settle, then report honestly.
        await asyncio.sleep(0.1)
        exit_code = background_work.read_exit_code(row["exit_path"])
    if exit_code is None and background_work.pid_alive(int(pid)):
        return {
            "process_id": process_id, "state": "running",
            "exit_code": None, "stopped": False,
            "reason": "process did not exit after SIGKILL",
            "signal": signal_sent, "signalled": signalled,
            "durable": True,
        }
    origin = background_work.row_origin(row)
    payload = {
        "process_id": process_id, "command": row["summary"],
        "cwd": background_work.row_payload(row).get("cwd", ""),
        "exit_code": exit_code,
        "uptime_seconds": "unknown (stopped after restart)",
        "log_tail": background_work.read_log_tail(
            row["log_path"], COMPLETION_LOG_CHARS),
        "origin": origin,
    }
    await background_work.record_terminal(
        process_id, "exited", payload, exit_code=exit_code)
    handler = _completion_handler(ctx)
    if handler is not None and origin:
        try:
            await background_work.deliver_once(process_id, handler, payload)
        except Exception as exc:  # noqa: BLE001 - recovery redelivers
            _LOG.warning(
                "durable process stop completion delivery failed",
                extra={"process_id": process_id,
                       "error": f"{type(exc).__name__}: {exc}"[:200]},
            )
    elif not origin:
        await background_work.finish_delivery(process_id, True)
    return {
        "process_id": process_id, "state": "exited",
        "exit_code": exit_code, "stopped": True,
        "signal": signal_sent, "signalled": signalled,
        "durable": True,
        "lines": background_work.read_log_tail(
            row["log_path"], MAX_LOG_CHARS).splitlines()[-DEFAULT_LOG_LINES:],
    }


async def process_stop(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Terminate a tracked process tree (SIGTERM, then SIGKILL after a grace period)."""
    table = _table(ctx)
    handle = table.get(str(args.get("process_id") or ""))
    if handle is None:
        row = await background_work.get(str(args.get("process_id") or ""))
        if row is None or row["kind"] != "process":
            raise LookupError(f"unknown process: {args.get('process_id')}")
        return await _stop_durable(row, ctx)
    table.refresh()
    if not handle.running:
        return {**_view(handle), "stopped": False, "reason": "process already exited"}
    proc = handle.proc
    pid = proc.pid
    signalled = _signal_group(pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=STOP_GRACE_SECONDS)
        signal_sent = "SIGTERM"
    except asyncio.TimeoutError:
        _signal_group(pid, _sigkill())
        try:
            await asyncio.wait_for(proc.wait(), timeout=STOP_GRACE_SECONDS)
        except asyncio.TimeoutError:
            # An unkillable child (D state) must not hang the tool forever.
            pass
        signal_sent = "SIGKILL"
    table.refresh()
    if handle.reader is not None:
        try:
            await asyncio.wait_for(handle.reader, timeout=STOP_GRACE_SECONDS)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            handle.reader.cancel()
        tail = background_work.read_log_tail(handle.log_path, MAX_LOG_CHARS)
        if tail:
            handle.log = tail
            handle.log_chars = max(handle.log_chars, len(tail))
    return {**_view(handle), "stopped": True, "signal": signal_sent, "signalled": signalled}


def _schema(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_PROCESS_ID = {"type": "string", "minLength": 1, "maxLength": 200}

_SPECS: tuple[tuple[ToolSpec, Any], ...] = (
    (
        ToolSpec(
            name="process_start",
            description=(
                "Start ONE background process (no shell) and return its process_id. "
                "The command must pass the same shell policy as the shell tool; "
                "dangerous commands need approval. cwd is confined to the workspace. "
                "env adds at most 32 non-secret variables (values are never echoed). "
                f"At most {MAX_TRACKED_PROCESSES} processes are tracked; output keeps "
                f"the last {MAX_LOG_CHARS} characters. When completion_delivery is "
                "'origin_chat', exit (success, failure or stop) wakes you in this "
                "chat with the exit code and log tail, so finish the turn and do "
                "the follow-through when that handoff arrives; do not promise to "
                "check back on the user's next message. Tracking is durable: "
                "if LEO restarts mid-run, completion or an interrupted report "
                "still arrives in this chat (exactly once in normal operation)."
            ),
            category="process",
            risk=RiskLevel.MEDIUM,
            permissions=["process:run"],
            # Spawning is a one-shot side effect: one approval authorizes one
            # spawn, so a replayed call cannot start the same command twice.
            consume_approval=True,
            input_schema=_schema(
                {
                    "command": {"type": "string", "minLength": 1, "maxLength": MAX_COMMAND_CHARS},
                    "cwd": {"type": "string", "minLength": 1},
                    "env": {
                        "type": "object",
                        "maxProperties": MAX_ENV_VARS,
                        "additionalProperties": {"type": "string", "maxLength": MAX_ENV_VALUE_CHARS},
                    },
                },
                ("command",),
            ),
            resource_field="cwd",
        ),
        process_start,
    ),
    (
        ToolSpec(
            name="process_status",
            description=(
                "Report running/exited state, exit code and uptime for one tracked "
                "process (a unique id prefix is accepted best effort; prefer the "
                "full id) or list all tracked processes. "
                "Environment values are always redacted."
            ),
            category="process",
            risk=RiskLevel.LOW,
            permissions=["process:read"],
            input_schema=_schema({"process_id": _PROCESS_ID}),
            resource_field="",
        ),
        process_status,
    ),
    (
        ToolSpec(
            name="process_log",
            description=(
                "Return the last N lines (default 100, max 500) of one tracked "
                "process's combined stdout/stderr. The retained log is a bounded tail."
            ),
            category="process",
            risk=RiskLevel.LOW,
            permissions=["process:read"],
            input_schema=_schema(
                {
                    "process_id": _PROCESS_ID,
                    "lines": {"type": "integer", "minimum": 1, "maximum": MAX_LOG_LINES},
                },
                ("process_id",),
            ),
            resource_field="",
        ),
        process_log,
    ),
    (
        ToolSpec(
            name="process_stop",
            description=(
                "Stop one tracked process and everything it spawned (its process "
                "group): SIGTERM, then SIGKILL after a short grace period. Reports "
                "the final state and signal used."
            ),
            category="process",
            risk=RiskLevel.MEDIUM,
            permissions=["process:run"],
            # Stopping is also one-shot: one approval, one kill.
            consume_approval=True,
            input_schema=_schema({"process_id": _PROCESS_ID}, ("process_id",)),
            resource_field="",
        ),
        process_stop,
    ),
)


def register(registry: Any, services: Any = None) -> list[str]:
    """Register the background process toolset and return its names in order."""
    registered: list[str] = []
    for spec, implementation in _SPECS:
        async def handler(args: dict[str, Any], ctx: dict[str, Any], _impl=implementation) -> Any:
            return await _impl(args, ctx)

        try:
            registry.register(spec, handler)
        except ValueError:
            continue
        registered.append(spec.name)
    return registered


__all__ = [
    "register",
    "TOOL_NAMES",
    "ProcessTable",
    "MAX_TRACKED_PROCESSES",
    "MAX_LOG_CHARS",
    "MAX_LOG_LINES",
    "credential_env_names",
    "reset_process_table",
]

"""Run one command with administrator (sudo) privileges.

The owner's password is the one thing this module must never keep: it arrives
as a :class:`~leo.security.protected_input.SecretValue`, is written once into a
pseudo-terminal (never argv, never the environment, never a log), and is
overwritten immediately after that write.

The shape of one elevation is deliberately narrow:

* the caller has already passed the approval gate (the card names the command,
  never a credential);
* ``sudo -k`` first drops any cached timestamp, so nothing is reused silently;
* one ``sudo`` invocation authenticates from the PTY and runs the command; its
  very first shell statement is ``exec 0</dev/null`` so the elevated command can
  never read whatever the terminal still buffers;
* the elevated shell also runs a root-side watchdog: at the deadline it sends
  TERM (then KILL) to its whole process group. The unprivileged parent cannot
  reliably signal a root-owned child, so the watchdog is the real timeout and
  the parent's own kill is only the backstop;
* ``sudo -k`` in ``finally`` closes the window again.

The PTY (rather than a pipe) is what makes this work on systems that require a
terminal for the password (``requiretty``, PAM ``pam_tty_audit``), and its echo
is switched off before the password is written -- if echo cannot be disabled,
the elevation is refused rather than risking a visible password.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass
from typing import IO, Mapping

if os.name == "posix":  # pty/termios do not exist on Windows
    import pty
    import termios
else:  # pragma: no cover - Windows refuses before using them
    pty = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]

from .protected_input import SecretValue

#: Output kept per stream from an elevated command; the rest is drained and dropped.
MAX_OUTPUT_BYTES = 200_000

#: The root-side watchdog fires this long after the caller's deadline, so the
#: caller's wait reports the timeout while the watchdog still cleans up.
WATCHDOG_GRACE_SECONDS = 2

_READ_CHUNK = 64 * 1024


class ElevationUnavailable(RuntimeError):
    """No sudo, no POSIX PTY, or no protected prompt on this surface."""


class ElevationAuthError(PermissionError):
    """sudo refused the password; nothing was executed."""


@dataclass
class ElevationResult:
    command: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "command": self.command,
            "elevated": True,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "truncated": self.truncated,
        }


def sudo_available() -> bool:
    return os.name == "posix" and shutil.which("sudo") is not None


def _disable_echo(slave: int) -> list[object]:
    """Turn off terminal echo on the PTY slave; fail closed if that is impossible."""
    try:
        attrs = termios.tcgetattr(slave)
    except termios.error as exc:  # pragma: no cover - a broken PTY
        raise ElevationUnavailable(
            f"cannot protect the password prompt: {exc}"
        ) from exc
    original = list(attrs)
    attrs[3] &= ~(termios.ECHO | termios.ECHONL)
    try:
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
    except termios.error as exc:  # pragma: no cover - a broken PTY
        raise ElevationUnavailable(
            f"cannot disable terminal echo: {exc}"
        ) from exc
    return original


def _eof_char(slave: int) -> bytes:
    """The terminal's EOF character, so sudo stops retrying after one attempt."""
    try:
        cc = termios.tcgetattr(slave)[6][termios.VEOF]
    except (termios.error, IndexError, TypeError):
        return b"\x04"
    if isinstance(cc, bytes):
        return cc or b"\x04"
    return b"\x04"


def _write_password(master: int, password: SecretValue, eof: bytes) -> None:
    """Write exactly one password line plus an EOF, then overwrite the buffer.

    ``os.write`` may accept less than the whole buffer; the loop keeps the
    remaining part in a mutable buffer that is zeroed on the way out. The
    secret itself is destroyed by the caller right after this returns.
    """
    line = bytearray(password.view())
    line += b"\n"
    line += eof
    try:
        view = memoryview(line)
        while view:
            written = os.write(master, view)
            if written <= 0:  # pragma: no cover - a closed PTY
                raise OSError("the protected prompt closed before the password was sent")
            view = view[written:]
    finally:
        for index in range(len(line)):
            line[index] = 0
        del line


def _pump(stream: IO[bytes], sink: list[tuple[bytes, int]]) -> None:
    """Read one pipe to EOF, keeping at most the cap and counting the rest.

    Draining matters even after the cap: a reader that stops would fill the
    pipe and block the elevated command forever.
    """
    kept = bytearray()
    total = 0
    try:
        while True:
            chunk = stream.read(_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            room = MAX_OUTPUT_BYTES - len(kept)
            if room > 0:
                kept += chunk[:room]
    except (OSError, ValueError):
        pass
    finally:
        sink.append((bytes(kept), total))


def _kill(proc: subprocess.Popen[bytes]) -> None:
    """Backstop: TERM the elevation, then KILL. The root watchdog is primary."""
    if proc.returncode is not None:
        return
    for sig, grace in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError):
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                return
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


def _elevated_script(command_timeout: float) -> str:
    """The root-side wrapper: close stdin, run the command, enforce the deadline.

    ``$1`` is the command string (passed as an argv element, never spliced).
    The watchdog polls the command's pid, so it exits within a second after a
    normal finish instead of sleeping out the full deadline; at the deadline it
    signals its whole process group, which is the only reliable way for a root
    child to be stopped by a root actor. It deliberately survives the outer
    shell being killed by the unprivileged parent: the elevated command is what
    must not be orphaned.
    """
    seconds = max(1, int(command_timeout) + WATCHDOG_GRACE_SECONDS)
    return (
        "exec 0</dev/null\n"
        '/bin/sh -c "$1" &\n'
        "leo_child=$!\n"
        "( trap '' TERM\n"
        "  n={seconds}\n"
        '  while [ "$n" -gt 0 ] && kill -0 "$leo_child" 2>/dev/null; do\n'
        "    sleep 1; n=$((n-1))\n"
        "  done\n"
        '  kill -0 "$leo_child" 2>/dev/null || exit 0\n'
        "  kill -TERM 0; sleep 3; kill -KILL 0\n"
        ") >/dev/null 2>&1 &\n"
        "leo_watchdog=$!\n"
        'wait "$leo_child"\n'
        "leo_status=$?\n"
        # The watchdog traps TERM, so a plain kill would be ignored; KILL is the
        # only signal that reliably ends it on a normal finish.
        'kill -KILL "$leo_watchdog" 2>/dev/null\n'
        'exit "$leo_status"\n'
    ).format(seconds=seconds)


def run_elevated(
    command: str,
    password: SecretValue,
    *,
    cwd: str,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> ElevationResult:
    """Authenticate once and run ``command`` through ``/bin/sh`` as root.

    Blocking (PTY + subprocess); async callers run it in a thread. Raises
    :class:`ElevationAuthError` when the password is refused -- the command
    never runs in that case -- and :class:`TimeoutError` when it outlives
    ``timeout``.
    """
    if os.name != "posix":
        raise ElevationUnavailable("administrator elevation needs a POSIX host")
    sudo = shutil.which("sudo")
    if not sudo:
        raise ElevationUnavailable("sudo is not installed")

    self_env = dict(os.environ if env is None else env)
    # An askpass helper would move the prompt off our protected channel.
    self_env.pop("SUDO_ASKPASS", None)
    self_env["LC_ALL"] = "C"

    master, slave = pty.openpty()
    original: list[object] | None = None
    try:
        original = _disable_echo(slave)
        eof = _eof_char(slave)
        script = _elevated_script(timeout)
        # sudo -k: never reuse a cached timestamp. -S reads the password from
        # stdin (our PTY). -p '': no prompt text. $0 is a label, $1 the command.
        argv = [
            sudo, "-k", "-S", "-p", "", "--",
            "/bin/sh", "-c", script, "run_as_admin", command,
        ]
        proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=self_env,
            start_new_session=True,
        )
        try:
            _write_password(master, password, eof)
        finally:
            # The password exists no longer than the write itself.
            password.destroy()
        out_sink: list[tuple[bytes, int]] = []
        err_sink: list[tuple[bytes, int]] = []
        pumps = [
            threading.Thread(
                target=_pump, args=(proc.stdout, out_sink), daemon=True
            ),
            threading.Thread(
                target=_pump, args=(proc.stderr, err_sink), daemon=True
            ),
        ]
        for thread in pumps:
            thread.start()
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill(proc)
        finally:
            for stream in (proc.stdout, proc.stderr):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
            for thread in pumps:
                thread.join(timeout=5)
        if timed_out:
            raise TimeoutError(f"elevated command timed out after {int(timeout)}s")
        out_bytes, out_total = out_sink[0] if out_sink else (b"", 0)
        err_bytes, err_total = err_sink[0] if err_sink else (b"", 0)
        stderr = err_bytes.decode("utf-8", errors="replace")
        lowered = err_bytes.lower()
        if proc.returncode != 0 and any(
            marker in lowered
            for marker in (
                b"sorry",
                b"incorrect password",
                b"password is required",
                b"no password was provided",
            )
        ):
            raise ElevationAuthError("sudo authentication failed")
        return ElevationResult(
            command=command,
            exit_code=int(proc.returncode),
            stdout=out_bytes.decode("utf-8", errors="replace"),
            stderr=stderr,
            truncated=(
                out_total > len(out_bytes) or err_total > len(err_bytes)
            ),
        )
    finally:
        # Drop the timestamp the run just earned: one password, one command.
        try:
            subprocess.run(
                [sudo, "-k"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self_env,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):  # pragma: no cover - best effort
            pass
        if original is not None:
            try:
                termios.tcsetattr(slave, termios.TCSANOW, original)
            except termios.error:  # pragma: no cover - PTY already gone
                pass
        for fd in (master, slave):
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - already closed
                pass


__all__ = [
    "ElevationAuthError",
    "ElevationResult",
    "ElevationUnavailable",
    "MAX_OUTPUT_BYTES",
    "WATCHDOG_GRACE_SECONDS",
    "run_elevated",
    "sudo_available",
]

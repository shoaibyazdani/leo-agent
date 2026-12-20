"""Run one command with administrator (sudo) privileges.

The owner's password is the one thing this module must never keep: it arrives
as a :class:`~leo.security.protected_input.SecretValue`, is written once into a
pseudo-terminal (never argv, never the environment, never a log), and is
overwritten by the caller afterwards.

The shape of one elevation is deliberately narrow:

* the caller has already passed the approval gate (the card names the command,
  never a credential);
* ``sudo -k`` first drops any cached timestamp, so nothing is reused silently;
* one ``sudo`` invocation authenticates from the PTY and runs the command; its
  very first shell statement is ``exec 0</dev/null`` so the elevated command can
  never read whatever the terminal still buffers;
* ``sudo -k`` in ``finally`` closes the window again.

The PTY (rather than a pipe) is what makes this work on systems that require a
terminal for the password (``requiretty``, PAM ``pam_tty_audit``), and its echo
is switched off before the password is written.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
from dataclasses import dataclass, field
from typing import Mapping

if os.name == "posix":  # pty/termios do not exist on Windows
    import pty
    import termios
else:  # pragma: no cover - Windows refuses before using them
    pty = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]

from .protected_input import REDACTED, SecretValue

#: Output kept from an elevated command; the rest is dropped, like the shell tool.
MAX_OUTPUT_BYTES = 200_000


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
    metadata: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "command": self.command,
            "elevated": True,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "truncated": self.truncated,
            **self.metadata,
        }


def sudo_available() -> bool:
    return os.name == "posix" and shutil.which("sudo") is not None


def _redact(data: bytes, secret: memoryview) -> bytes:
    """Defense in depth: a password echoed by anything becomes a marker."""
    if not secret or not data:
        return data
    needle = bytes(secret)
    try:
        return data.replace(needle, REDACTED.encode())
    finally:
        del needle


def _truncate(data: bytes, cap: int = MAX_OUTPUT_BYTES) -> tuple[str, bool]:
    truncated = len(data) > cap
    return data[:cap].decode("utf-8", errors="replace"), truncated


def _disable_echo(slave: int) -> list[object] | None:
    """Turn off terminal echo on the PTY slave; remember the old attributes."""
    try:
        attrs = termios.tcgetattr(slave)
    except termios.error:
        return None
    original = list(attrs)
    attrs[3] &= ~(termios.ECHO | termios.ECHONL)
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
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
    """Write exactly one password line plus an EOF, then overwrite the buffer."""
    line = bytearray(password.view())
    line += b"\n"
    line += eof
    try:
        os.write(master, bytes(line))
    finally:
        for index in range(len(line)):
            line[index] = 0
        del line


def _kill(proc: subprocess.Popen[bytes]) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - unkillable child
        pass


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
    original = _disable_echo(slave)
    eof = _eof_char(slave)
    # sudo -k: never reuse a cached timestamp. -S reads the password from stdin
    # (our PTY). -p '': no prompt text. The shell closes stdin before the
    # command so nothing buffered can be read by root's child.
    script = "exec 0</dev/null\n" + command
    argv = [sudo, "-k", "-S", "-p", "", "--", "/bin/sh", "-c", script]
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=self_env,
            start_new_session=True,
        )
        _write_password(master, password, eof)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(proc)
            raise TimeoutError(f"elevated command timed out after {int(timeout)}s")
        secret_view = password.view()
        stdout = _redact(stdout or b"", secret_view)
        stderr = _redact(stderr or b"", secret_view)
        out, out_cut = _truncate(stdout)
        err, err_cut = _truncate(stderr)
        lowered = stderr.lower()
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
            stdout=out,
            stderr=err,
            truncated=out_cut or err_cut,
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
    "run_elevated",
    "sudo_available",
]

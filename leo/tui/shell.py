"""Operator shell mode (R13): ``!cmd`` rows and ``{!cmd}`` interpolation.

This is the operator's own terminal, so ``!cmd`` intentionally runs exactly
what the operator typed with ``asyncio.create_subprocess_shell``. Pipes,
redirection and quoting must behave the way they do in their shell, which
``shell=False`` would break. Nothing here is an approval bypass: a command
typed at the prompt is the operator acting in their own tty, not a model
requesting a tool.

Safety rules that apply to the *output* side, which is the untrusted side:

* Output is untrusted **data**. It is never executed, re-fed as instructions,
  or treated as model input by this module.
* Every stream is bounded; a large output is truncated in the middle with a
  visible marker instead of being rendered in full.
* ANSI sequences and C0/C1 control characters are stripped before rendering.
  Interpolated text additionally keeps only newline and tab.
* A timed-out command has its whole process group killed, so a child spawned
  by a pipeline cannot keep the terminal waiting.

User-visible words come from the strings catalog (``leo.tui.strings``).
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
from dataclasses import dataclass
from typing import Awaitable, Callable

from rich.cells import cell_len
from rich.text import Text

from .strings import t as _t

from leo.tui.strings import t
from leo.tui.theme import Theme

#: Timeout exit code, matching the convention of ``timeout(1)``.
TIMEOUT_CODE = 124

#: A command that could not even be launched (bad cwd, etc.).
LAUNCH_FAILED_CODE = 127

#: Rendered output lines are clipped to this many terminal cells. Shell mode
#: has no width argument of its own; this keeps an absurd line from forcing a
#: horizontal scroll while the caller's console still wraps normally.
MAX_ROW_CELLS = 240

#: At most this many output lines are shown under the ``! cmd`` row.
MAX_OUTPUT_LINES = 12

# CSI/OSC/other two-character escape sequences. Stripped before any output is
# rendered or interpolated: terminal control must never reach the screen.
_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])"
)


@dataclass(frozen=True)
class ShellResult:
    """One completed (or killed) shell command."""

    code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def shell_command(text: str) -> str | None:
    """Return the command behind a ``!cmd`` line, or ``None`` if not one.

    ``"!pwd"`` -> ``"pwd"``. A bare ``!`` or ``!!`` is an escape for literal
    text, and a leading backslash (``\\!pwd``) suppresses shell mode too.
    Empty or whitespace-only commands return ``None``.
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped.startswith("!") or stripped.startswith("!!"):
        return None
    command = stripped[1:].strip()
    return command or None


def _parts(text: str) -> list[tuple[str, str]]:
    """Split text into ``("text", literal)`` / ``("cmd", command)`` parts.

    ``{!cmd}`` becomes a command part; ``\\{!cmd}`` is unescaped to the literal
    ``{!cmd}`` without executing anything. An unterminated ``{!`` or an empty
    ``{!}`` is left as literal text.
    """
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    i = 0
    length = len(text)
    while i < length:
        if text[i] == "\\" and text.startswith("{!", i + 1):
            buf.append("{!")
            i += 3
            continue
        if text.startswith("{!", i):
            end = text.find("}", i + 2)
            if end == -1:
                buf.append(text[i:])
                break
            command = text[i + 2 : end].strip()
            if command:
                if buf:
                    parts.append(("text", "".join(buf)))
                    buf = []
                parts.append(("cmd", command))
            else:
                buf.append(text[i : end + 1])
            i = end + 1
            continue
        buf.append(text[i])
        i += 1
    if buf:
        parts.append(("text", "".join(buf)))
    return parts


def interpolation_refs(text: str) -> list[str]:
    """Every ``{!cmd}`` command in ``text``, in order, without the braces.

    Escaped ``\\{!cmd}`` occurrences are ignored. This is the inspection side
    of interpolation; :func:`expand_interpolations` runs the same scanner.
    """
    if not isinstance(text, str):
        return []
    return [value for kind, value in _parts(text) if kind == "cmd"]


# --------------------------------------------------------------------------- #
# Output hygiene and bounds
# --------------------------------------------------------------------------- #
def _strip_controls(text: str) -> str:
    """Drop ANSI sequences and C0/C1 controls, keeping newline and tab.

    Shell output is data from a program the operator ran, not markup: colour
    codes must not paint the TUI and ``\\r``/``\\x07`` must not move the cursor.
    """
    cleaned = _ANSI_RE.sub("", str(text or ""))
    out: list[str] = []
    for ch in cleaned:
        code = ord(ch)
        if ch in "\n\t":
            out.append(ch)
        elif code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            continue
        else:
            out.append(ch)
    return "".join(out)


def _bound(text: str, limit: int) -> str:
    """Bound ``text`` to ``limit`` characters, truncating the middle."""
    limit = max(0, int(limit))
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    marker = "\n" + _t("shell.truncated", chars=len(text) - limit) + "\n"
    if len(marker) >= limit:
        return text[:limit]
    keep = limit - len(marker)
    head = (keep + 1) // 2
    tail = keep - head
    return text[:head] + marker + (text[-tail:] if tail else "")


def _bound_pair(stdout: str, stderr: str, limit: int) -> tuple[str, str]:
    """Bound the *combined* stdout+stderr to ``limit`` characters."""
    limit = max(0, int(limit))
    if len(stdout) + len(stderr) <= limit:
        return stdout, stderr
    if not stderr:
        return _bound(stdout, limit), ""
    if not stdout:
        return "", _bound(stderr, limit)
    err_budget = min(len(stderr), limit // 2)
    bounded_out = _bound(stdout, max(0, limit - err_budget))
    bounded_err = _bound(stderr, max(0, limit - len(bounded_out)))
    return bounded_out, bounded_err


def _clip_cells(text: str, width: int = MAX_ROW_CELLS) -> str:
    """Clip a line to ``width`` terminal cells, ending with an ellipsis."""
    if cell_len(text) <= width:
        return text
    out: list[str] = []
    used = 0
    budget = max(0, width - 1)
    for ch in text:
        char_width = cell_len(ch)
        if used + char_width > budget:
            break
        out.append(ch)
        used += char_width
    return "".join(out) + "…"


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #
def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the command and everything it spawned."""
    if proc.returncode is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:  # pragma: no cover - the TUI ships on POSIX terminals
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except (ProcessLookupError, OSError):  # pragma: no cover - already gone
            pass


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")


async def run_shell(
    command: str,
    *,
    cwd: str | None = None,
    timeout: float = 30.0,
    limit: int = 8_000,
) -> ShellResult:
    """Run an operator-typed command through the shell and bound its output.

    The command is executed exactly as typed (pipes and redirection must work),
    in ``cwd`` when given. The combined stdout+stderr is capped at ``limit``
    characters, with a marker in the middle of a truncated stream. On timeout
    the process group is killed and ``timed_out`` is set with
    :data:`TIMEOUT_CODE`.

    The returned strings are untrusted program output; callers must render
    them as data (see :func:`shell_row`) and never execute them again.
    """
    if not isinstance(command, str) or not command.strip():
        return ShellResult(code=2, stderr=t("shell.empty"))

    kwargs: dict[str, object] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": cwd,
    }
    if os.name == "posix":
        # A new session lets timeout kill a pipeline and all of its children.
        kwargs["start_new_session"] = True
    try:
        proc = await asyncio.create_subprocess_shell(command, **kwargs)
    except (OSError, ValueError):
        return ShellResult(code=LAUNCH_FAILED_CODE, stderr=t("shell.failed", code=LAUNCH_FAILED_CODE))

    try:
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(), timeout=max(0.0, float(timeout))
        )
    except asyncio.TimeoutError:
        _kill_process_group(proc)
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except (asyncio.TimeoutError, ProcessLookupError, ValueError):
            out_b, err_b = b"", b""
        stdout, stderr = _bound_pair(_decode(out_b), _decode(err_b), limit)
        return ShellResult(
            code=TIMEOUT_CODE, stdout=stdout, stderr=stderr, timed_out=True
        )

    stdout, stderr = _bound_pair(_decode(out_b), _decode(err_b), limit)
    return ShellResult(code=int(proc.returncode or 0), stdout=stdout, stderr=stderr)


async def expand_interpolations(
    text: str,
    *,
    cwd: str | None = None,
    timeout: float = 30.0,
    limit: int = 4_000,
    runner: Callable[..., Awaitable[ShellResult]] | None = None,
) -> str:
    """Replace each ``{!cmd}`` with that command's bounded, sanitized output.

    Interpolated output is untrusted data: ANSI/C0/C1 controls are stripped
    (newline and tab survive), the result is bounded to ``limit`` characters
    and trailing newlines are removed so the surrounding sentence stays
    intact. On success stdout is used; on failure stderr is used, falling back
    to a plain "command failed" note when the command said nothing. A fake
    ``runner`` may be injected for tests.
    """
    if not isinstance(text, str):
        return str(text)
    run = runner or run_shell
    out: list[str] = []
    for kind, value in _parts(text):
        if kind == "text":
            out.append(value)
            continue
        result = await run(value, cwd=cwd, timeout=timeout, limit=limit)
        if result.code == 0:
            output = result.stdout
        else:
            output = result.stderr or result.stdout
            if not output.strip():
                output = t("shell.failed", code=result.code)
        cleaned = _strip_controls(output).rstrip("\r\n")
        out.append(_bound(cleaned, limit))
    return "".join(out)


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def shell_row(command: str, result: ShellResult, theme: Theme) -> list[Text]:
    """Render a ``! cmd`` header, bounded output lines and a failure marker.

    Output is sanitized before it becomes a ``Text`` so stored program output
    cannot emit escape sequences. At most :data:`MAX_OUTPUT_LINES` lines are
    shown, each clipped to :data:`MAX_ROW_CELLS` cells. A non-zero exit or a
    timeout appends the catalog's failure line with the exit code.
    """
    safe_command = _clip_cells(_strip_controls(str(command or "")).strip())
    rows: list[Text] = [
        Text(t("shell.running", command=safe_command), style=theme.style("muted", dim=True))
    ]

    failed = result.timed_out or result.code != 0
    chunks: list[str] = []
    # On failure the error stream is the useful part and gets the first lines.
    if failed and result.stderr.strip():
        chunks.append(result.stderr)
    if result.stdout.strip():
        chunks.append(result.stdout)
    text = _strip_controls("\n".join(chunks))
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    for line in lines[:MAX_OUTPUT_LINES]:
        rows.append(
            Text(_clip_cells(line.rstrip()), style=theme.style("text"))
        )
    if failed:
        rows.append(
            Text(t("shell.failed", code=result.code), style=theme.style("error"))
        )
    return rows

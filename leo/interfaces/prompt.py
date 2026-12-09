"""Single-choice terminal selector: arrow keys, Enter, no typing.

Used by the onboarding wizard for every enumerated choice. When the terminal is
not interactive (tests, pipes, CI) it falls back to a numbered prompt, so
callers never have to branch on interactivity themselves. Secrets never pass
through here: those keep their hidden free-text prompt.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence

_MAX_VISIBLE = 12


def interactive() -> bool:
    """Whether a real key-reading terminal is attached to both ends."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _enable_windows_vt() -> bool:
    """Turn on ANSI escape processing for the Windows console, once."""
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:  # noqa: BLE001 - no console, fall back to numbered input
        return False


def _read_key() -> str:
    """One keypress as a logical name: up/down/enter/escape/home/end or a char."""
    if os.name == "nt":
        import msvcrt

        char = msvcrt.getwch()
        if char in ("\x00", "\xe0"):
            return {
                "H": "up", "P": "down", "K": "left", "M": "right",
                "G": "home", "O": "end",
            }.get(msvcrt.getwch(), "")
        if char == "\r":
            return "enter"
        if char == "\x1b":
            return "escape"
        if char == "\x03":
            raise KeyboardInterrupt
        return char

    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        char = sys.stdin.read(1)
        if char == "\x1b":
            sequence = sys.stdin.read(2)
            return {
                "[A": "up", "[B": "down", "[C": "right", "[D": "left",
                "[H": "home", "[F": "end",
            }.get(sequence, "escape")
        if char in ("\r", "\n"):
            return "enter"
        if char == "\x03":
            raise KeyboardInterrupt
        return char
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _numbered(prompt: str, options: Sequence[str], index: int) -> str:
    """Fallback for non-interactive terminals: type a number or the value."""
    print(prompt)
    for number, option in enumerate(options, start=1):
        print(f"  {number}. {option}")
    while True:
        try:
            answer = input(f"Select 1-{len(options)} [{index + 1}]: ").strip()
        except EOFError:
            return options[index]
        if not answer:
            return options[index]
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1]
        if answer in options:
            return answer
        print(f"Choose 1-{len(options)}.")


def select(
    prompt: str,
    options: Sequence[str],
    default: str | None = None,
    *,
    visible: int = _MAX_VISIBLE,
) -> str:
    """Pick one option with Up/Down (or j/k), Home/End and Enter.

    Escape or q cancels back to the default. Returns the chosen string.
    """
    items = [str(item) for item in options]
    if not items:
        raise ValueError("select needs at least one option")
    index = items.index(default) if default in items else 0
    if not interactive() or not _enable_windows_vt():
        return _numbered(prompt, items, index)

    size = max(1, min(int(visible), len(items)))

    def bounds() -> tuple[int, int]:
        start = max(0, min(index - size // 2, len(items) - size))
        return start, start + size

    def render(first: bool) -> None:
        start, end = bounds()
        if not first:
            sys.stdout.write(f"\x1b[{size}A")
        scroll = (" ↑" if start > 0 else "") + (" ↓" if end < len(items) else "")
        sys.stdout.write(f"\r\x1b[2K{prompt}{scroll}\n")
        for absolute in range(start, end):
            pointer = "❯" if absolute == index else " "
            marker = " (default)" if absolute == index and items[absolute] == default else ""
            sys.stdout.write(f"\r\x1b[2K  {pointer} {items[absolute]}{marker}\n")
        sys.stdout.flush()

    render(first=True)
    try:
        while True:
            key = _read_key()
            if key in ("up", "k"):
                index = (index - 1) % len(items)
            elif key in ("down", "j"):
                index = (index + 1) % len(items)
            elif key == "home":
                index = 0
            elif key == "end":
                index = len(items) - 1
            elif key == "enter":
                break
            elif key in ("escape", "q"):
                if default in items:
                    index = items.index(default)
                break
            else:
                continue
            render(first=False)
    finally:
        # Erase the menu (prompt + items) and leave the choice as one line.
        sys.stdout.write(f"\x1b[{size + 1}A")
        for _ in range(size + 1):
            sys.stdout.write("\r\x1b[2K\n")
        sys.stdout.write(f"\x1b[{size + 1}A\r\x1b[2K{prompt}: {items[index]}\n")
        sys.stdout.flush()
    return items[index]

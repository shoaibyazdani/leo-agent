"""Single-choice terminal selector: arrow keys, Enter, no typing.

Used by the onboarding wizard for every enumerated choice. When the terminal is
not interactive (tests, pipes, CI) it falls back to a numbered prompt, so
callers never have to branch on interactivity themselves. Secrets never pass
through here: those keep their hidden free-text prompt.
"""

from __future__ import annotations

import os
import sys
import unicodedata
from collections.abc import Sequence

_MAX_VISIBLE = 12
# A lone ESC is a complete keypress; wait briefly for the rest of a sequence.
_ESCAPE_TIMEOUT = 0.05


def interactive() -> bool:
    """Whether a real key-reading terminal is attached to both ends."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


_WINDOWS_OLD_MODE: list[int] = []


def _enable_windows_vt() -> bool:
    """Turn on ANSI escape processing for the Windows console, once."""
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [ctypes.c_uint32]
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)):
            return False
        if not kernel32.SetConsoleMode(
            ctypes.c_void_p(handle), mode.value | 0x0004
        ):
            return False
        _WINDOWS_OLD_MODE.append(int(mode.value))
        return True
    except Exception:  # noqa: BLE001 - no console, fall back to numbered input
        return False


def _restore_windows_vt() -> None:
    """Put the console mode back so the shell keeps its own escape handling."""
    if os.name != "nt" or not _WINDOWS_OLD_MODE:
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [ctypes.c_uint32]
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        handle = kernel32.GetStdHandle(-11)
        kernel32.SetConsoleMode(ctypes.c_void_p(handle), _WINDOWS_OLD_MODE.pop())
    except Exception:  # noqa: BLE001 - best effort on the way out
        _WINDOWS_OLD_MODE.clear()


def _parse_escape_sequence(sequence: str) -> str:
    """Map the bytes after ESC to a logical key name.

    Terminals send CSI (``ESC [ A``) or, in application-cursor mode, SS3
    (``ESC O A``). Home/End also arrive as ``ESC [ 1 ~`` / ``ESC [ 4 ~`` (or
    7~/8~). An empty sequence is a lone ESC (cancel); unknown complete
    sequences are consumed and ignored rather than cancelling the menu.
    """
    if not sequence:
        return "escape"
    if sequence.startswith("O"):
        sequence = "[" + sequence[1:]
    return {
        "[A": "up", "[B": "down", "[C": "right", "[D": "left",
        "[H": "home", "[F": "end",
        "[1~": "home", "[7~": "home", "[4~": "end", "[8~": "end",
    }.get(sequence, "")


def _read_char(fd: int) -> str:
    """Read one character straight from the fd (no buffer read-ahead)."""
    raw = os.read(fd, 1)
    if not raw:
        return ""
    lead = raw[0]
    if lead < 0x80:
        return raw.decode("ascii")
    length = (
        2 if lead >> 5 == 0b110
        else 3 if lead >> 4 == 0b1110
        else 4 if lead >> 3 == 0b11110
        else 1
    )
    if length > 1:
        import select

        ready, _, _ = select.select([fd], [], [], _ESCAPE_TIMEOUT)
        if ready:
            raw += os.read(fd, length - 1)
    return raw.decode("utf-8", errors="replace")


def _read_escape_sequence(fd: int) -> str:
    """Read the rest of an escape sequence; returns '' for a lone ESC.

    Reads the raw fd, not sys.stdin: the text wrapper may already have
    buffered the sequence, which would make select() report "no more input"
    and turn every arrow key into a lone ESC.
    """
    import select

    chars: list[str] = []
    while len(chars) < 32:
        ready, _, _ = select.select([fd], [], [], _ESCAPE_TIMEOUT)
        if not ready:
            break
        char = _read_char(fd)
        if not char:
            break
        chars.append(char)
        if chars[0] not in ("[", "O"):
            break
        if chars[0] == "O" and len(chars) >= 2:
            break
        if chars[0] == "[" and len(chars) >= 2 and "@" <= chars[-1] <= "~":
            break
    return "".join(chars)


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
        if char == "\x04":
            return "escape"
        return char

    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        # TCSANOW keeps type-ahead; TCSAFLUSH would drop keys typed while the
        # previous menu render was still painting.
        tty.setraw(fd, termios.TCSANOW)
        char = _read_char(fd)
        if char == "\x1b":
            return _parse_escape_sequence(_read_escape_sequence(fd))
        if char in ("\r", "\n"):
            return "enter"
        if char == "\x03":
            raise KeyboardInterrupt
        if char == "\x04":
            return "escape"
        return char
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


_JOINERS = frozenset({"\u200c", "\u200d"})


def _printable(text: str) -> str:
    """Drop C0/C1 controls, Unicode format characters (except ZWNJ/ZWJ), and lone surrogates.

    U+200C (ZWNJ) and U+200D (ZWJ) are preserved so scripts that use joiners
    keep rendering readably, matching ``leo/tui/safety.py``.
    """
    return "".join(
        char
        for char in str(text)
        if ord(char) >= 0x20
        and ord(char) != 0x7F
        and not 0x80 <= ord(char) <= 0x9F
        and not (unicodedata.category(char) == "Cf" and char not in _JOINERS)
        and unicodedata.category(char) != "Cs"
    )


def _numbered(
    prompt: str, options: Sequence[str], index: int | None, *, cancellable: bool = False
) -> str:
    """Fallback for non-interactive terminals: type a number or the value.

    ``index`` is None when the caller gave no default: an empty answer then
    re-asks instead of silently selecting the first option. With
    ``cancellable``, ``b`` (or a bare ``q``) goes back and an empty answer
    with no default returns "" instead of re-asking.
    """
    print(_printable(prompt))
    for number, option in enumerate(options, start=1):
        print(f"  {number}. {_printable(option)}")
    while True:
        hint = f" [{index + 1}]" if index is not None else ""
        back = " (b: back)" if cancellable else ""
        try:
            answer = input(f"Select 1-{len(options)}{hint}{back}: ").strip()
        except EOFError:
            if index is None:
                return "" if cancellable else (_ for _ in ()).throw(EOFError())
            return options[index]
        if cancellable and answer.lower() in ("b", "back", "q"):
            return ""
        if not answer:
            if index is None:
                if cancellable:
                    return ""
                print(f"Choose 1-{len(options)}.")
                continue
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
    allow_default: bool = True,
    cancellable: bool = False,
) -> str:
    """Pick one option with Up/Down (or j/k), Home/End and Enter.

    Escape or q cancels back to the default. Returns the chosen string.
    With ``allow_default=False`` there is no implicit choice: Enter does
    nothing until the operator moves the selection, so a keyed follow-up
    prompt can never fire for a provider nobody picked. With ``cancellable``
    Escape (or b/q) always goes back and returns "".
    """
    items = [str(item) for item in options]
    if not items:
        raise ValueError("select needs at least one option")
    index = items.index(default) if default in items else 0
    if not allow_default:
        default = None
        index = -1  # nothing highlighted until the operator moves
    if not interactive() or not _enable_windows_vt():
        return _numbered(
            prompt, items, index if index >= 0 else None, cancellable=cancellable
        )

    size = max(1, min(int(visible), len(items)))

    def bounds() -> tuple[int, int]:
        anchor = index if index >= 0 else 0
        start = max(0, min(anchor - size // 2, len(items) - size))
        return start, start + size

    def render(first: bool) -> None:
        start, end = bounds()
        if not first:
            # Every render writes the prompt line plus one line per item.
            sys.stdout.write(f"\x1b[{size + 1}A")
        scroll = (" ↑" if start > 0 else "") + (" ↓" if end < len(items) else "")
        sys.stdout.write(f"\r\x1b[2K{_printable(prompt)}{scroll}\n")
        for absolute in range(start, end):
            pointer = "❯" if absolute == index else " "
            marker = " (default)" if absolute == index and items[absolute] == default else ""
            sys.stdout.write(f"\r\x1b[2K  {pointer} {_printable(items[absolute])}{marker}\n")
        sys.stdout.flush()

    try:
        render(first=True)
        while True:
            key = _read_key()
            if key in ("up", "k"):
                index = (len(items) - 1) if index <= 0 else index - 1
            elif key in ("down", "j"):
                index = 0 if index < 0 else (index + 1) % len(items)
            elif key == "home":
                index = 0
            elif key == "end":
                index = len(items) - 1
            elif key == "enter":
                if index >= 0:
                    break
            elif key in ("escape", "q"):
                if cancellable:
                    index = -1
                    break
                if default in items:
                    index = items.index(default)
                if index >= 0:
                    break
            else:
                continue
            render(first=False)
    finally:
        _restore_windows_vt()
        # Erase the menu (prompt + items) and leave the choice as one line.
        sys.stdout.write(f"\x1b[{size + 1}A")
        for _ in range(size + 1):
            sys.stdout.write("\r\x1b[2K\n")
        chosen = items[index] if index >= 0 else "(back)"
        sys.stdout.write(
            f"\x1b[{size + 1}A\r\x1b[2K{_printable(prompt)}: {_printable(chosen)}\n"
        )
        sys.stdout.flush()
    return items[index] if index >= 0 else ""

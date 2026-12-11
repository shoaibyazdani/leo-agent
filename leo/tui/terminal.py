"""Raw-mode terminal access and the bottom-region screen.

The TUI keeps the transcript in normal scrollback and paints a *bottom
region* — live rows, the composer and the status bar — below it. This module
owns the two things every terminal UI needs and nothing about what to show:

- :class:`Terminal` puts the tty in a raw-ish mode (echo, canonical input and
  signal generation off; output post-processing stays on so ``\\n`` still
  ends a line), hands out a key-event thread, and restores the terminal on
  exit. On a non-tty, or on Windows where this module's POSIX path is not
  available, it reports ``interactive = False`` and the caller falls back to
  line input.
- :class:`Screen` draws the bottom region, erases it before writing
  transcript lines, and redraws it afterwards. Row accounting uses Rich's own
  wrapping so a long status line is erased correctly.

Nothing here prints user-facing prose; the caller supplies renderables.
"""

from __future__ import annotations

import os
import select
import shutil
import sys
import threading
from dataclasses import dataclass
from typing import Any, IO, Sequence

from rich.console import Console
from rich.text import Text

from .keys import Key, KeyParser

#: ANSI controls. These are terminal protocol, not colour, so they live here.
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"
ENABLE_BRACKETED_PASTE = "\x1b[?2004h"
DISABLE_BRACKETED_PASTE = "\x1b[?2004l"
#: xterm modifyOtherKeys level 2: Shift+Enter and Ctrl+Enter arrive as
#: ``CSI 27;m;13~`` instead of a bare CR, so the composer can tell them apart.
#: Terminals without support ignore it; ``\``+Enter always works.
ENABLE_MODIFY_OTHER_KEYS = "\x1b[>4;2m"
DISABLE_MODIFY_OTHER_KEYS = "\x1b[>4;0m"
CLEAR_BELOW = "\x1b[J"


@dataclass(frozen=True)
class Size:
    width: int
    height: int

    @property
    def narrow(self) -> bool:
        """True below the 72-column tier where the status bar trims segments."""
        return self.width < 72


class Terminal:
    """The physical terminal: modes, size, raw key events."""

    def __init__(
        self,
        stdin: IO[str] | None = None,
        stdout: IO[str] | None = None,
        console: Console | None = None,
    ) -> None:
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.console = console or Console(
            file=self.stdout, highlight=False, soft_wrap=True, emoji=True
        )
        self._saved_attrs: Any = None
        self._entered = False
        self._reader_stop = threading.Event()
        self._reader: threading.Thread | None = None

    # ------------------------------------------------------------------ state
    @property
    def interactive(self) -> bool:
        """Whether raw mode and key events are available on this terminal."""
        try:
            return bool(self.stdin.isatty() and self.stdout.isatty() and os.name == "posix")
        except Exception:  # noqa: BLE001 - a closed/stub stream is not a tty
            return False

    @property
    def fd(self) -> int:
        return int(self.stdin.fileno())  # type: ignore[attr-defined]

    def size(self) -> Size:
        try:
            size = shutil.get_terminal_size(fallback=(80, 24))
            width, height = size.columns, size.lines
        except Exception:  # noqa: BLE001 - no controlling terminal
            width, height = self.console.width or 80, 24
        return Size(width=max(20, int(width)), height=max(6, int(height)))

    def write(self, text: str, *, flush: bool = True) -> None:
        try:
            self.stdout.write(text)
            if flush:
                self.stdout.flush()
        except (BrokenPipeError, ValueError):
            pass

    # ------------------------------------------------------------------- mode
    def enter(self) -> bool:
        """Put the terminal in raw-ish mode. Returns False when unsupported.

        Deliberately custom rather than ``tty.setraw``: raw mode also disables
        output post-processing, which would require translating every ``\\n``
        to ``\\r\\n``. Input flags are cleared instead; ``OPOST`` is kept.
        """
        if self._entered:
            return True
        if not self.interactive:
            return False
        try:
            import termios
        except Exception:  # pragma: no cover - non-POSIX
            return False
        try:
            fd = self.fd
            attrs = termios.tcgetattr(fd)
            self._saved_attrs = attrs
            # attrs = [iflag, oflag, cflag, lflag, ispeed, ospeed, cc]
            attrs[0] &= ~(
                termios.IXON | termios.ICRNL | termios.BRKINT
                | termios.INPCK | termios.ISTRIP | termios.INLCR
            )
            attrs[3] &= ~(
                termios.ECHO | termios.ECHONL | termios.ICANON
                | termios.ISIG | termios.IEXTEN
            )
            attrs[6][termios.VMIN] = 1
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
        except Exception:  # noqa: BLE001 - fall back to line mode
            self._saved_attrs = None
            return False
        self._entered = True
        self.write(HIDE_CURSOR + ENABLE_BRACKETED_PASTE + ENABLE_MODIFY_OTHER_KEYS)
        return True

    def restore(self) -> None:
        """Undo :meth:`enter`. Safe to call more than once."""
        self._stop_reader()
        if self._entered:
            self.write(SHOW_CURSOR + DISABLE_BRACKETED_PASTE + DISABLE_MODIFY_OTHER_KEYS)
            if self._saved_attrs is not None:
                try:
                    import termios

                    termios.tcsetattr(self.fd, termios.TCSADRAIN, self._saved_attrs)
                except Exception:  # noqa: BLE001 - exiting anyway
                    pass
            self._saved_attrs = None
            self._entered = False

    def __enter__(self) -> "Terminal":
        self.enter()
        return self

    def __exit__(self, *exc: object) -> None:
        self.restore()

    # ------------------------------------------------------------------ input
    def start_reader(self, queue: Any, loop: Any) -> None:
        """Feed :class:`Key` events into ``queue`` from a daemon thread.

        ``queue`` is an ``asyncio.Queue``; delivery uses
        ``loop.call_soon_threadsafe``. The thread exits on EOF or restore.
        """
        if not self.interactive:
            return
        if self._reader is not None and self._reader.is_alive():
            return
        self._reader_stop.clear()
        self._reader = threading.Thread(
            target=self._read_loop, args=(queue, loop), name="leo-tui-keys", daemon=True
        )
        self._reader.start()

    def _stop_reader(self) -> None:
        self._reader_stop.set()
        # Join briefly: a caller that suspends the terminal (for $EDITOR) and
        # then re-enters raw mode must be able to start a fresh reader; a
        # still-alive thread would make start_reader a no-op.
        if self._reader is not None and self._reader.is_alive():
            self._reader.join(timeout=0.3)

    def _read_loop(self, queue: Any, loop: Any) -> None:
        parser = KeyParser()
        fd = self.fd

        def deliver(events: Sequence[Key]) -> None:
            for event in events:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, event)
                except RuntimeError:  # loop already closed at process exit
                    return

        while not self._reader_stop.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], 0.05)
            except (OSError, ValueError):
                return
            if not ready:
                deliver(parser.flush())
                continue
            try:
                data = os.read(fd, 4096)
            except OSError:
                return
            if not data:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, Key(kind="eof"))
                except RuntimeError:
                    pass
                return
            deliver(parser.feed(data))
        deliver(parser.flush())


class Screen:
    """The bottom region: erase, draw, commit lines to scrollback.

    The transcript itself is ordinary terminal scrollback: committing a line
    just prints it above the bottom region. A Screen never interprets content;
    callers pass :class:`rich.text.Text` lines so styling stays with the
    renderers.
    """

    def __init__(self, terminal: Terminal) -> None:
        self.terminal = terminal
        self.console = terminal.console
        self._bottom_rows = 0
        self._bottom: list[Text] = []

    # ------------------------------------------------------------------ draw
    def set_bottom(self, lines: Sequence[Text]) -> None:
        """Replace the bottom region and paint it."""
        self._bottom = list(lines)
        self.redraw()

    @property
    def bottom(self) -> list[Text]:
        return list(self._bottom)

    def redraw(self) -> None:
        self._erase()
        self._bottom_rows = self._paint(self._bottom)

    def _erase(self) -> None:
        if not self.terminal.interactive or self._bottom_rows <= 0:
            return
        # The cursor sits at column 0 of the line after the last bottom row.
        self.terminal.write(f"\x1b[{self._bottom_rows}F{CLEAR_BELOW}")

    def _paint(self, lines: Sequence[Text]) -> int:
        if not self.terminal.interactive:
            return 0
        width = self.terminal.size().width
        rows = 0
        chunks: list[str] = []
        for line in lines:
            # A Text can still carry an embedded newline (a tool argument, a
            # panel label). Split it first: printing it would emit two rows
            # while our accounting counted one, and the next erase would take
            # a scrollback row with it.
            for logical in line.split("\n"):
                for row in self._wrap(logical, width):
                    with self.console.capture() as capture:
                        self.console.print(row, end="", soft_wrap=True, highlight=False)
                    chunks.append(capture.get())
                    chunks.append("\r\n")
                    rows += 1
        if chunks:
            self.terminal.write("".join(chunks))
        return rows

    def _wrap(self, line: Text, width: int) -> list[Text]:
        """Wrap one line to terminal rows using Rich's own algorithm."""
        if line.cell_len <= width:
            return [line]
        try:
            return list(line.wrap(self.console, width, overflow="fold"))
        except Exception:  # noqa: BLE001 - never fail a redraw
            return [line]

    # ------------------------------------------------------------- transcript
    def emit(self, renderable: Any) -> None:
        """Commit a renderable to scrollback above the bottom region."""
        self._erase()
        self._bottom_rows = 0
        self.console.print(renderable, soft_wrap=False)
        self.redraw()

    def emit_text(self, text: Text | str) -> None:
        self.emit(text)

    def clear_bottom(self) -> None:
        self._erase()
        self._bottom = []
        self._bottom_rows = 0


class LineScreen:
    """Non-interactive stand-in used by tests and pipes.

    It has no bottom region: output goes straight to the console, exactly like
    the pre-TUI REPL, so existing transcripts and test assertions keep working.
    """

    def __init__(self, console: Console) -> None:
        self.console = console
        self.terminal = None

    def emit(self, renderable: Any) -> None:
        self.console.print(renderable)

    def set_bottom(self, lines: Sequence[Text]) -> None:
        return

    def redraw(self) -> None:
        return

    def clear_bottom(self) -> None:
        return

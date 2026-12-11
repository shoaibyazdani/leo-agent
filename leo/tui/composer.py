"""The multi-line composer buffer.

Pure text editing: no terminal, no styling, no I/O. The REPL translates key
events into calls here and paints :meth:`Composer.display_text` with a cursor
cell. Keeping the buffer pure is what makes the hard parts — multi-line
editing, history navigation, paste collapse — testable without a tty.

Paste collapse:
    A paste longer than ``paste_collapse_lines`` is stored out of band and a
    marker (``\\x00P<id>\\x00``) is inserted at the cursor. The marker is
    atomic: arrows step over it, backspace removes the whole chip, and submit
    expands it back to the original text. Ctrl+P expands the chip under the
    cursor into editable text.

History:
    ``set_history`` installs oldest-first entries. Up at the first display
    line recalls older input; Down at the last line returns toward the draft
    the user had typed. The draft is restored exactly when navigation passes
    the newest entry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_MARKER = re.compile(r"\x00P(\d+)\x00")
#: Anything that could forge a marker is stripped from inserted text.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass
class PasteChip:
    id: int
    content: str
    lines: int

    @property
    def marker(self) -> str:
        return f"\x00P{self.id}\x00"

    @property
    def label(self) -> str:
        suffix = "line" if self.lines == 1 else "lines"
        return f"📎 pasted {self.lines} {suffix}"


def normalize_newlines(text: str) -> str:
    return str(text).replace("\r\n", "\n").replace("\r", "\n")


class Composer:
    """A cursor, a text buffer, paste chips and history."""

    def __init__(
        self,
        text: str = "",
        *,
        paste_collapse_lines: int = 10,
        history: list[str] | None = None,
    ) -> None:
        self.text = normalize_newlines(text)
        self.cursor = len(self.text)
        self.paste_collapse_lines = max(2, int(paste_collapse_lines))
        self.pastes: dict[int, PasteChip] = {}
        self._next_chip = 1
        self.history: list[str] = list(history or [])
        self._history_index: int | None = None
        self._draft = ""

    # ------------------------------------------------------------------ text
    @property
    def is_empty(self) -> bool:
        return not self.text.strip()

    def set_text(self, text: str) -> None:
        self.text = normalize_newlines(text)
        self.cursor = len(self.text)
        self._history_index = None
        self._draft = ""

    def insert(self, text: str) -> None:
        clean = _CONTROL.sub("", normalize_newlines(text))
        if not clean:
            return
        self.text = self.text[: self.cursor] + clean + self.text[self.cursor:]
        self.cursor += len(clean)
        self._history_index = None

    def insert_paste(self, text: str) -> None:
        """Insert a paste, collapsed to a chip when it is long enough."""
        clean = _CONTROL.sub("", normalize_newlines(text))
        if not clean:
            return
        lines = clean.count("\n") + 1
        if lines <= self.paste_collapse_lines:
            self.insert(clean)
            return
        chip = PasteChip(id=self._next_chip, content=clean, lines=lines)
        self._next_chip += 1
        self.pastes[chip.id] = chip
        self.text = self.text[: self.cursor] + chip.marker + self.text[self.cursor:]
        self.cursor += len(chip.marker)
        self._history_index = None

    def newline(self) -> None:
        self.insert("\n")

    def add_continuation(self) -> bool:
        """Backslash+Enter: drop the trailing ``\\`` and start a new line."""
        before = self.text[: self.cursor]
        if not before.rstrip().endswith("\\"):
            return False
        index = self.cursor - 1
        self.text = self.text[:index] + "\n" + self.text[self.cursor:]
        self.cursor = index + 1
        return True

    def backspace(self) -> None:
        if self.cursor == 0:
            return
        start = self._unit_start(self.cursor - 1)
        self.text = self.text[:start] + self.text[self.cursor:]
        self.cursor = start
        self.pastes = {
            chip_id: chip for chip_id, chip in self.pastes.items()
            if chip.marker in self.text
        }
        self._history_index = None

    def delete(self) -> None:
        if self.cursor >= len(self.text):
            return
        end = self._unit_end(self.cursor + 1)
        self.text = self.text[: self.cursor] + self.text[end:]
        self.pastes = {
            chip_id: chip for chip_id, chip in self.pastes.items()
            if chip.marker in self.text
        }
        self._history_index = None

    def kill_to_start(self) -> None:
        line_start = self._line_start(self.cursor)
        self.text = self.text[:line_start] + self.text[self.cursor:]
        self.cursor = line_start

    def kill_to_end(self) -> None:
        line_end = self._line_end(self.cursor)
        self.text = self.text[: self.cursor] + self.text[line_end:]

    def delete_word_back(self) -> None:
        start = self.word_before_start()
        self.text = self.text[:start] + self.text[self.cursor:]
        self.cursor = start

    # --------------------------------------------------------------- movement
    def move_left(self) -> None:
        if self.cursor > 0:
            self.cursor = self._unit_start(self.cursor - 1)

    def move_right(self) -> None:
        if self.cursor < len(self.text):
            self.cursor = self._unit_end(self.cursor + 1)

    def move_word_left(self) -> None:
        self.cursor = self.word_before_start()

    def move_word_right(self) -> None:
        self.cursor = self.word_after_end()

    def home(self) -> None:
        self.cursor = self._line_start(self.cursor)

    def end(self) -> None:
        self.cursor = self._line_end(self.cursor)

    def row(self, index: int | None = None) -> int:
        index = self.cursor if index is None else index
        return self.text.count("\n", 0, index)

    @property
    def line_count(self) -> int:
        return self.text.count("\n") + 1

    def up(self) -> bool:
        """Move up inside the text, else recall older history.

        Returns True when the key was consumed as text movement so the caller
        knows history did not move (the completion popup uses the same key).
        """
        row = self.row()
        if row > 0:
            column = self.cursor - self._line_start(self.cursor)
            previous_start = self._line_start(self._line_start(self.cursor) - 1)
            previous_end = self._line_end(previous_start)
            self.cursor = min(previous_start + column, previous_end)
            return True
        self.history_prev()
        return False

    def down(self) -> bool:
        row = self.row()
        if row < self.line_count - 1:
            column = self.cursor - self._line_start(self.cursor)
            next_start = self._line_end(self.cursor) + 1
            next_end = self._line_end(next_start)
            self.cursor = min(next_start + column, next_end)
            return True
        self.history_next()
        return False

    # --------------------------------------------------------------- history
    def set_history(self, entries: list[str]) -> None:
        self.history = [entry for entry in entries if entry.strip()]
        self._history_index = None
        self._draft = ""

    def history_prev(self) -> None:
        if not self.history:
            return
        if self._history_index is None:
            self._draft = self.text
            self._history_index = len(self.history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        else:
            return
        self.text = self.history[self._history_index]
        self.cursor = len(self.text)

    def history_next(self) -> None:
        if self._history_index is None:
            return
        if self._history_index < len(self.history) - 1:
            self._history_index += 1
            self.text = self.history[self._history_index]
        else:
            self._history_index = None
            self.text = self._draft
        self.cursor = len(self.text)

    # ------------------------------------------------------------------ chips
    def expand_paste_at_cursor(self) -> bool:
        """Replace the chip at/next to the cursor with its text (Ctrl+P)."""
        chip = self.chip_at_cursor()
        if chip is None:
            return False
        start = self.text.find(chip.marker)
        self.text = (
            self.text[:start] + chip.content + self.text[start + len(chip.marker):]
        )
        self.cursor = start + len(chip.content)
        self.pastes.pop(chip.id, None)
        return True

    def chip_at_cursor(self) -> PasteChip | None:
        for match in _MARKER.finditer(self.text):
            if match.start() <= self.cursor <= match.end():
                return self.pastes.get(int(match.group(1)))
        return None

    def chip_labels(self) -> dict[str, str]:
        return {chip.marker: chip.label for chip in self.pastes.values()}

    def display_text(self) -> str:
        text = self.text
        for chip in self.pastes.values():
            text = text.replace(chip.marker, chip.label)
        return text

    def display_cursor(self) -> int:
        """Cursor index into :meth:`display_text` (markers become labels)."""
        before = self.text[: self.cursor]
        expanded = 0
        for chip in self.pastes.values():
            count = before.count(chip.marker)
            if count:
                expanded += count * len(chip.label)
        cleaned = _MARKER.sub("", before)
        return len(cleaned) + expanded

    # ---------------------------------------------------------------- submit
    def submitted_text(self) -> str:
        """The text to send: chips expanded, surrounding blank lines trimmed."""
        text = self.text
        for chip in self.pastes.values():
            text = text.replace(chip.marker, chip.content)
        # Trim blank lines at both ends but preserve interior formatting.
        return text.strip("\n")

    def clear(self) -> None:
        self.text = ""
        self.cursor = 0
        self.pastes.clear()
        self._history_index = None
        self._draft = ""

    def take_for_history(self) -> str:
        """The submitted text, ready to persist (never a chip marker)."""
        return self.submitted_text()

    # ------------------------------------------------------------------ words
    def word_before_start(self) -> int:
        index = self.cursor
        while index > 0 and self.text[index - 1].isspace():
            index -= 1
        while index > 0 and not self.text[index - 1].isspace():
            index -= 1
        return index

    def word_after_end(self) -> int:
        index = self.cursor
        while index < len(self.text) and self.text[index].isspace():
            index += 1
        while index < len(self.text) and not self.text[index].isspace():
            index += 1
        return index

    def current_word(self) -> tuple[int, int, str]:
        """``(start, end, text)`` of the whitespace-delimited word at cursor."""
        start = self.cursor
        while start > 0 and not self.text[start - 1].isspace():
            start -= 1
        end = self.cursor
        while end < len(self.text) and not self.text[end].isspace():
            end += 1
        return start, end, self.text[start:end]

    # --------------------------------------------------------------- helpers
    def _line_start(self, index: int) -> int:
        return self.text.rfind("\n", 0, index) + 1

    def _line_end(self, index: int) -> int:
        found = self.text.find("\n", index)
        return len(self.text) if found < 0 else found

    def _unit_start(self, index: int) -> int:
        """Step left over a whole chip marker when ``index`` is inside one."""
        for match in _MARKER.finditer(self.text):
            if match.start() < index <= match.end() and index > match.start():
                if index - match.start() == match.end() - match.start():
                    return match.start()
                return match.start()
        return index

    def _unit_end(self, index: int) -> int:
        for match in _MARKER.finditer(self.text):
            if match.start() < index < match.end():
                return match.end()
        return index

"""Rounded choice cards shared by the approval and update panels.

A card is a small list of Rich :class:`~rich.text.Text` rows for the bottom
region: a rounded border, a title, literal body lines, numbered choices and a
hint. It never talks to a terminal and never holds a colour literal - every
style comes from the theme by token.

The layout is deliberately plain. The operator reads a card under time
pressure, so the title says what is being decided, the body is the exact
action, the choices are one numbered line each with the highlighted one
marked by ``❯``, and the hint says which keys work.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from rich.text import Text

from .theme import Theme


#: Box glyphs. Rounded corners keep the card softer than the double border it
#: replaces; the side is one cell so padding math stays trivial.
TOP_LEFT, TOP_RIGHT = "╭", "╮"
BOTTOM_LEFT, BOTTOM_RIGHT = "╰", "╯"
SIDE = "│"
FILL = "─"

#: Marker for the highlighted choice.
POINTER = "❯"


def cells(text: str) -> int:
    """Terminal cell width of a plain string."""
    return Text(text).cell_len


def wrap_line(text: str, limit: int) -> list[str]:
    """Split one logical line into chunks no wider than ``limit`` cells.

    Breaks prefer the last space that fits, so prose wraps between words
    instead of through them. A single word longer than the row still falls
    back to a hard character split - the row must stay bounded either way.
    """
    if limit <= 0:
        return [""]
    text = str(text).expandtabs(4)
    if text == "":
        return [""]
    chunks: list[str] = []
    remaining = text
    while cells(remaining) > limit:
        used = 0
        cut = 0
        for index, char in enumerate(remaining):
            width = cells(char)
            if used + width > limit:
                break
            used += width
            cut = index + 1
        if cut == 0:
            # A wide glyph that cannot fit on this row: keep the row bounded.
            chunks.append("?")
            remaining = remaining[1:]
            continue
        space = remaining.rfind(" ", 0, cut + 1)
        if 0 < space < cut:
            # Break after the space so every character survives the wrap.
            chunks.append(remaining[: space + 1])
            remaining = remaining[space + 1:]
        else:
            chunks.append(remaining[:cut])
            remaining = remaining[cut:]
    chunks.append(remaining)
    return chunks or [""]


def cursor_chunks(text: str, limit: int) -> list[tuple[str, bool]]:
    """Chunks for a freetext row with a cursor cell after the last character."""
    if limit <= 0:
        return [("", True)]
    text = str(text).expandtabs(4)
    if text == "":
        return [("", True)]
    chunks: list[tuple[str, bool]] = []
    current: list[str] = []
    used = 0
    for char in text:
        width = cells(char)
        if width > limit:
            char = "?"
            width = 1
        if used + width > limit and current:
            chunks.append(("".join(current), False))
            current = []
            used = 0
        current.append(char)
        used += width
    if used + 1 <= limit:
        chunks.append(("".join(current), True))
    else:
        chunks.append(("".join(current), False))
        chunks.append(("", True))
    return chunks


@dataclass
class Card:
    """A rounded, width-bounded card builder.

    Methods append rows in reading order; :attr:`rows` is the result. The
    caller decides the order, so an approval card can put jobs between the
    body and the choices while an update card stays short.
    """

    width: int
    theme: Theme
    rows: list[Text] = field(default_factory=list)

    def __post_init__(self) -> None:
        try:
            self.width = max(0, int(self.width))
        except (TypeError, ValueError):
            self.width = 0

    # ----------------------------------------------------------------- edges
    @property
    def inner(self) -> int:
        return max(0, self.width - 2)

    def _edge(self, left: str, right: str) -> None:
        if self.width <= 0:
            return
        style = self.theme.style("boxBorder")
        if self.width == 1:
            self.rows.append(Text(left, style=style))
            return
        self.rows.append(Text(left + FILL * (self.width - 2) + right, style=style))

    def top(self) -> "Card":
        self._edge(TOP_LEFT, TOP_RIGHT)
        return self

    def bottom(self) -> "Card":
        self._edge(BOTTOM_LEFT, BOTTOM_RIGHT)
        return self

    # --------------------------------------------------------------- content
    def _row(
        self,
        text: str,
        token: str = "text",
        *,
        bold: bool = False,
        dim: bool = False,
    ) -> None:
        style = self.theme.style(token, bold=bold, dim=dim)
        border = self.theme.style("boxBorder")
        if self.width <= 0:
            return
        if self.width == 1:
            self.rows.append(Text(SIDE, style=border))
            return
        if self.inner <= 0:
            self.rows.append(Text(SIDE * 2, style=border))
            return
        margin = " " if self.inner >= 2 else ""
        limit = max(1, self.inner - len(margin))
        for chunk in wrap_line(str(text), limit):
            padding = " " * max(0, limit - cells(chunk))
            row = Text()
            row.append(SIDE, style=border)
            if margin:
                row.append(margin)
            row.append(chunk + padding, style=style)
            row.append(SIDE, style=border)
            self.rows.append(row)

    def title(self, text: str, *, glyph: str = "", token: str = "panelTitle") -> "Card":
        """The card's heading, in the panel-title token."""
        label = f"{glyph} {text}".strip()
        self._row(label, token, bold=True)
        return self

    def blank(self) -> "Card":
        self._row("", "text")
        return self

    def line(
        self, text: object, token: str = "text", *, dim: bool = False
    ) -> "Card":
        self._row(str(text), token, dim=dim)
        return self

    def choice(self, number: int, label: str, *, selected: bool) -> "Card":
        """One numbered option; the highlighted one carries the pointer."""
        marker = POINTER if selected else " "
        self._row(
            f"{marker} [{number}] {label}",
            "accent" if selected else "text",
            bold=selected,
        )
        return self

    def extra_choice(self, marker: str, label: str) -> "Card":
        """An unnumbered row offered next to the choices (the tell flow)."""
        self._row(f"  [{marker}] {label}", "muted")
        return self

    def hint(self, text: str) -> "Card":
        self._row(text, "muted", dim=True)
        return self

    def countdown(self, text: str, *, expired: bool = False) -> "Card":
        self._row(text, "error" if expired else "warn")
        return self

    # ---------------------------------------------------------------- freetext
    def cursor(self, text: str, token: str = "text") -> "Card":
        """A freetext row with a cursor cell after the last character."""
        style = self.theme.style(token)
        border = self.theme.style("boxBorder")
        if self.width <= 0:
            return self
        if self.width == 1:
            self.rows.append(Text(SIDE, style=border))
            return self
        if self.inner <= 0:
            self.rows.append(Text(SIDE * 2, style=border))
            return self
        margin = " " if self.inner >= 2 else ""
        limit = max(1, self.inner - len(margin))
        segments = str(text).split("\n")
        for segment in segments[:-1]:
            self._row(segment, token)
        for chunk, show_cursor in cursor_chunks(segments[-1], limit):
            row = Text()
            row.append(SIDE, style=border)
            if margin:
                row.append(margin)
            row.append(chunk, style=style)
            if show_cursor:
                row.append(" ", style=self.theme.style("cursor"))
            row.append(" " * max(0, self.inner - row.cell_len + 1), style=style)
            row.append(SIDE, style=border)
            self.rows.append(row)
        return self


__all__ = [
    "Card",
    "BOTTOM_LEFT",
    "BOTTOM_RIGHT",
    "FILL",
    "POINTER",
    "SIDE",
    "TOP_LEFT",
    "TOP_RIGHT",
    "cells",
    "cursor_chunks",
    "wrap_line",
]

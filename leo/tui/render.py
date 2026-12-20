"""Transcript renderers: banner, echo, answer box, thinking, tools, footer.

Everything here is pure layout. A renderer receives plain data plus a
:class:`~leo.tui.theme.Theme` and returns Rich :class:`~rich.text.Text` rows
for the screen, or a Rich renderable for committed scrollback. There is no
tty, no I/O and no application import, so every row is testable by looking at
its plain text and cell width.

Colour is never written here: a renderer asks the theme for a token. The only
literal characters are box-drawing glyphs and status symbols.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from rich.cells import cell_len, chop_cells
from rich.markdown import Markdown
from rich.text import Text

from .statusbar import context_token, format_tokens
from .safety import clean
from .strings import PUPPY, t
from .theme import Theme
from ..activity import tool_summary


__all__ = [
    "BannerInfo",
    "TurnStats",
    "ThinkingSection",
    "ResponseBox",
    "SPINNER_FRAMES",
    "startup_banner",
    "user_echo",
    "footer",
    "spinner_frame",
    "tool_started",
    "tool_finished",
    "duration",
    "markdown_renderable",
]


#: Separator used above a submitted user message. There is no viewport width
#: at echo time, so the rule has a stable width of its own.
ECHO_RULE_WIDTH = 60

#: Braille spinner frames shared by the busy ticker and tool rows.
SPINNER_FRAMES: tuple[str, ...] = (
    "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏",
)

_FENCE = re.compile(r"^\s*(?:```|~~~)")
_TOOL_GEAR = "⚙ "


# --------------------------------------------------------------------------- #
# Banner
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class BannerInfo:
    model: str = ""
    cwd: str = ""
    conversation_id: str = ""
    tools: int = 0
    skills: int = 0
    agents: int = 0
    status: str = "live"      # live | simulated | blocked
    hint: str | None = None


def _status_token(status: str) -> str:
    """Map the banner status to a theme token (no user-visible word)."""
    value = str(status or "").strip().lower()
    if value == "blocked":
        return "error"
    if value == "simulated":
        return "warn"
    return "primary"


def _count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _clock() -> str:
    return datetime.now().strftime("%H:%M")


_FUR = {
    "p": "puppyFur", "l": "puppyHighlight", "v": "puppyEar",
    "d": "puppyShadow", "k": "puppyInk", "w": "puppyMuzzle", "s": "puppyBlush",
}


def _pixel_puppy(theme: Theme) -> list[Text]:
    """Pack each vertical pair into one block, keeping the edges transparent."""
    rows = []
    for top, bottom in zip(PUPPY[::2], PUPPY[1::2], strict=True):
        row = Text()
        for a, b in zip(top, bottom, strict=True):
            if a == b == ".":
                row.append(" ")
            elif a == ".":
                row.append("▄", theme.style(_FUR[b]))
            elif b == ".":
                row.append("▀", theme.style(_FUR[a]))
            elif a == b:
                row.append("█", theme.style(_FUR[a]))
            else:
                row.append("▀", theme.style_on(_FUR[a], _FUR[b]))
        rows.append(row)
    return rows


def startup_banner(
    info: BannerInfo, theme: Theme, *, timestamps: bool = True, pixel_logo: bool = True
) -> list[Text]:
    """The launch banner: identity, environment, capabilities and hint."""
    lines: list[Text] = []
    accent = _status_token(info.status)
    mark_token = "puppyFur" if theme.name == "leo" and accent == "primary" else accent
    mark_style = theme.style(mark_token, bold=True)

    if pixel_logo and theme.name == "leo":
        lines.extend(_pixel_puppy(theme))
    else:
        for art_line in t("banner.logo").split("\n"):
            lines.append(Text(art_line, style=mark_style))

    header = Text()
    mark = (
        t("response.header_timed", time=_clock())
        if timestamps
        else t("banner.wordmark")
    )
    header.append(mark, style=mark_style)
    header.append("  " + t("banner.title"), style=theme.style("muted"))
    lines.append(header)

    label_width = 14
    for key, value in (("banner.model", info.model), ("banner.cwd", info.cwd)):
        value = clean(value).strip()
        if not value:
            continue
        row = Text()
        row.append(t(key).ljust(label_width), style=theme.style("muted"))
        row.append(value, style=theme.style("text"))
        lines.append(row)

    conversation = clean(info.conversation_id).strip()
    row = Text()
    row.append(t("banner.conversation").ljust(label_width), style=theme.style("muted"))
    row.append(
        conversation or t("banner.new_conversation"),
        style=theme.style("text" if conversation else "ghost"),
    )
    lines.append(row)

    lines.append(
        Text(
            t(
                "banner.counts",
                tools=_count(info.tools),
                skills=_count(info.skills),
                agents=_count(info.agents),
            ),
            style=theme.style("chip"),
        )
    )

    hint = info.hint if info.hint is not None else t("banner.hint")
    if hint:
        lines.append(Text(clean(hint), style=theme.style("ghost")))
    return lines


# --------------------------------------------------------------------------- #
# User echo
# --------------------------------------------------------------------------- #
def user_echo(
    text: str, theme: Theme, *, when: str | None = None
) -> list[Text]:
    """A separator rule plus the submitted message.

    Multi-line input stays one block: the first line carries the bullet and
    later lines are continuation rows under the same rule.
    """
    rows: list[Text] = [Text("─" * ECHO_RULE_WIDTH, style=theme.style("border"))]
    lines = clean(text).split("\n")
    first = lines[0] if lines else ""
    echo = Text(t("response.user_echo", text=first), style=theme.style("userEcho"))
    if when:
        echo.append("  " + clean(when), style=theme.style("muted"))
    rows.append(echo)
    for line in lines[1:]:
        rows.append(
            Text(t("prompt.continuation") + line, style=theme.style("userEcho"))
        )
    return rows


# --------------------------------------------------------------------------- #
# Turn footer
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TurnStats:
    status: str = ""
    provider: str = ""
    model: str = ""
    elapsed_s: float = 0.0
    tokens: int | None = None
    context_pct: float | None = None


def footer(stats: TurnStats, theme: Theme) -> Text:
    """One line under a finished turn: status, model, time and optional stats."""
    status = clean(stats.status).strip()
    provider = clean(stats.provider).strip()
    model = clean(stats.model).strip()
    reference = f"{provider}/{model}" if provider and model else (model or provider)
    elapsed = duration(stats.elapsed_s)

    if status and reference:
        head = t(
            "footer.elapsed",
            status=status,
            provider=reference,
            elapsed=elapsed,
        )
    elif status:
        head = t("footer.base", status=status)
        if stats.elapsed_s:
            head += f" · {elapsed}"
    elif reference:
        head = reference
        if stats.elapsed_s:
            head += f" · {elapsed}"
    else:
        head = elapsed if stats.elapsed_s else ""

    line = Text(head, style=theme.style("muted"))
    if stats.tokens is not None:
        if line.plain:
            line.append(" · ", style=theme.style("muted"))
        line.append(
            t("footer.tokens", tokens=format_tokens(stats.tokens)),
            style=theme.style("chip"),
        )
    if stats.context_pct is not None:
        pct = max(0.0, min(100.0, float(stats.context_pct)))
        if line.plain:
            line.append(" · ", style=theme.style("muted"))
        line.append(
            t("footer.context", pct=f"{pct:.0f}"),
            style=theme.style(context_token(pct)),
        )
    return line


# --------------------------------------------------------------------------- #
# Spinner and duration
# --------------------------------------------------------------------------- #
def spinner_frame(elapsed_s: float) -> str:
    """A braille frame that advances ten times a second."""
    try:
        ticks = int(max(0.0, float(elapsed_s)) * 10)
    except (TypeError, ValueError, OverflowError):
        ticks = 0
    return SPINNER_FRAMES[ticks % len(SPINNER_FRAMES)]


def duration(seconds: float) -> str:
    """``0.4s`` under a minute, then ``1m02s`` / ``1h02m``."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value) or value < 0:
        value = 0.0
    if value < 60:
        return f"{value:.1f}s"
    total = int(value)
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


# --------------------------------------------------------------------------- #
# Tool rows
# --------------------------------------------------------------------------- #
def _first_line(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    line = value.splitlines()[0].strip() if value else ""
    if limit > 0 and len(line) > limit:
        line = line[: limit - 1] + "…"
    return line


def _format_argument(value: Any) -> str:
    if isinstance(value, str):
        return value if " " not in value else repr(value)
    return str(value)


def _format_arguments(arguments: Any, limit: int = 80) -> str:
    if arguments is None:
        return ""
    if isinstance(arguments, Mapping):
        if not arguments:
            return ""
        rendered = " ".join(
            f"{key}={_format_argument(value)}" for key, value in arguments.items()
        )
    else:
        rendered = _format_argument(arguments)
    return _first_line(rendered, limit)


def tool_started(
    name: str, arguments: Any, theme: Theme, *, frame: str = "⠋"
) -> Text:
    """The live row for a running tool, led by the spinner frame."""
    summary = clean(tool_summary(name, arguments))
    label = t("tool.running", name=summary)
    # The catalog's static gear is replaced by the live frame so the row has
    # exactly one leading symbol that actually spins.
    label = label.replace(_TOOL_GEAR, "", 1)

    row = Text()
    if frame:
        row.append(str(frame), style=theme.style("busy"))
        row.append(" ", style=theme.style("busy"))
    row.append(label, style=theme.style("tool"))
    return row


def tool_finished(
    name: str,
    *,
    ok: bool,
    seconds: float | None,
    detail: str = "",
    theme: Theme,
    arguments: Any = None,
) -> Text:
    """The settled row: a check or cross, the tool summary and its duration."""
    label_name = clean(tool_summary(name, arguments)) if arguments is not None else clean(name)
    elapsed = duration(seconds) if seconds is not None else ""
    if ok:
        if seconds is None:
            label = t("tool.ok", name=label_name, duration="").rstrip(" —")
        else:
            label = t("tool.ok", name=label_name, duration=elapsed)
        token = "toolOk"
    else:
        first = _first_line(clean(detail), 140)
        if first:
            if seconds is None:
                label = t("tool.error", name=label_name, detail=first)
            else:
                label = t(
                    "tool.error_with_duration",
                    name=label_name,
                    detail=first,
                    duration=elapsed,
                )
        elif seconds is not None:
            label = t("tool.error", name=label_name, detail=elapsed)
        else:
            label = t("tool.error", name=label_name, detail="").rstrip(" —")
        token = "toolError"
    return Text(clean(label), style=theme.style(token))


# --------------------------------------------------------------------------- #
# Thinking
# --------------------------------------------------------------------------- #
def _seconds_label(seconds: float) -> str:
    try:
        value = max(0.0, float(seconds))
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value):
        value = 0.0
    return f"{value:.1f}"


class ThinkingSection:
    """The reasoning transcript, kept apart from the answer box.

    The section owns only its own text. The integrator decides where it goes;
    :meth:`render` never appends answer content, so collapsing the section
    cannot leak or hide any part of the response.
    """

    def __init__(self, theme: Theme, *, expanded: bool = True) -> None:
        self.theme = theme
        self.expanded = bool(expanded)
        self._text = ""

    def add(self, delta: str) -> None:
        if delta is None:
            return
        self._text += clean(delta)

    @property
    def chars(self) -> int:
        return len(self._text)

    @property
    def text(self) -> str:
        return self._text

    def collapse(self) -> None:
        self.expanded = False

    def toggle(self) -> None:
        self.expanded = not self.expanded

    def render(self, *, seconds: float | None = None) -> list[Text]:
        if not self.expanded:
            return [
                Text(
                    t("thinking.collapsed", chars=self.chars),
                    style=self.theme.style("thinking"),
                )
            ]

        if seconds is None:
            header = t("thinking.live", chars=self.chars)
        else:
            header = t(
                "thinking.done", chars=self.chars, seconds=_seconds_label(seconds)
            )
        rows = [Text(header, style=self.theme.style("thinking"))]
        if self._text:
            body_style = self.theme.style("thinkingBody")
            for line in self._text.split("\n"):
                rows.append(Text(line, style=body_style))
        return rows


# --------------------------------------------------------------------------- #
# Markdown and the answer box
# --------------------------------------------------------------------------- #
def markdown_renderable(text: str, *, enabled: bool = True) -> Any:
    """A Rich renderable for committed scrollback (Markdown or plain Text)."""
    value = "" if text is None else str(text)
    return Markdown(value) if enabled else Text(value)


def _truncate_cells(value: str, cells: int) -> str:
    """Cut ``value`` to fit ``cells`` terminal cells, never splitting a glyph."""
    if cells <= 0:
        return ""
    if cell_len(value) <= cells:
        return value
    parts = chop_cells(value, cells)
    head = parts[0] if parts else ""
    return head if cell_len(head) <= cells else ""


def _pad(value: str, cells: int) -> str:
    return value + " " * max(0, cells - cell_len(value))


def _strip_fences(text: str) -> str:
    """Remove fenced-code markers, keeping the code inside them."""
    kept = [line for line in str(text).split("\n") if not _FENCE.match(line)]
    return "\n".join(kept)


class ResponseBox:
    """The final-answer panel: a header row and wrapped body inside a border."""

    def __init__(
        self,
        theme: Theme,
        *,
        markdown: bool = True,
        timestamp: str | None = None,
    ) -> None:
        self.theme = theme
        self.markdown = bool(markdown)
        self.timestamp = timestamp
        self._text = ""

    def add(self, delta: str) -> None:
        if delta is None:
            return
        self._text += clean(delta)

    def set_text(self, text: str) -> None:
        self._text = "" if text is None else clean(text)

    @property
    def text(self) -> str:
        return self._text

    def render_markdown(self) -> Any:
        return markdown_renderable(self.text, enabled=self.markdown)

    def _header(self) -> str:
        if self.timestamp is not None:
            return t("response.header_timed", time=self.timestamp)
        return t("response.header")

    def render(self, width: int, *, streaming: bool = True) -> list[Text]:
        try:
            width = int(width)
        except (TypeError, ValueError):
            width = 0
        if width <= 0:
            return []
        if width == 1:
            return [Text("─", style=self.theme.style("boxBorder"))]

        border_style = self.theme.style("boxBorder")
        body_style = self.theme.style("text")
        rows = [self._top_row(width, border_style)]

        source = self.text if streaming else _strip_fences(self.text)
        logical = source.split("\n")
        inner = width - 4 if width >= 5 else max(0, width - 2)
        if inner <= 0:
            body_lines = [""] * len(logical)
        else:
            body_lines = []
            for line in logical:
                body_lines.extend(chop_cells(line, inner) if line else [""])

        if width >= 5:
            for chunk in body_lines:
                chunk = _truncate_cells(chunk, inner)
                row = Text()
                row.append("│ ", style=border_style)
                row.append(_pad(chunk, inner), style=body_style)
                row.append(" │", style=border_style)
                rows.append(row)
        else:
            for chunk in body_lines:
                chunk = _truncate_cells(chunk, inner)
                row = Text()
                row.append("│", style=border_style)
                row.append(_pad(chunk, inner), style=body_style)
                row.append("│", style=border_style)
                rows.append(row)

        rows.append(
            Text("╰" + "─" * (width - 2) + "╯", style=border_style)
        )
        return rows

    def _top_row(self, width: int, border_style: str) -> Text:
        if width < 5:
            return Text("╭" + "─" * (width - 2) + "╮", style=border_style)
        # "╭─ " + header + " " + fill + "╮" == width
        max_header = max(0, width - 5)
        header = _truncate_cells(self._header(), max_header)
        fill = max(0, width - 5 - cell_len(header))
        row = Text()
        row.append("╭─ ", style=border_style)
        if header:
            row.append(header, style=self.theme.style("panelTitle"))
        row.append(" ", style=border_style)
        row.append("─" * fill, style=border_style)
        row.append("╮", style=border_style)
        return row

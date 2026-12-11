"""The width-tiered status bar and the busy ticker.

Pure layout: given a :class:`StatusData`, a width and a theme, produce the
exact rows to paint. Segments drop whole at breakpoints instead of being cut
mid-segment, which keeps numbers (and percentages) readable at any width.

Tiers:
    >= 110 cols  core + tokens, latency, compactions, tasks, subagents
    >= 90 cols   core + tokens, tasks, subagents
    >= 72 cols   core: model, context bar, session/cwd, elapsed
    < 72 cols    one bare token count (or context %) plus the busy face

The bar is painted as a single full-width row on ``statusBg`` so it reads as a
persistent surface rather than floating text.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from rich.text import Text

from .safety import clean
from .strings import t
from .theme import Theme

CONTEXT_CELLS = 10
BAR_WIDTH_BREAKS = (72, 90, 110)


@dataclass(frozen=True)
class StatusData:
    model: str = ""
    context_pct: float | None = None
    session: str = ""
    elapsed_s: float = 0.0
    tokens: int | None = None
    latency_s: float | None = None
    compressions: int | None = None
    tasks: int | None = None
    subagents: int | None = None
    busy: bool = False
    busy_face: str = ""
    busy_verb: str = ""
    busy_elapsed_s: float = 0.0

    def with_busy(self, frame: tuple[str, str, float] | None) -> "StatusData":
        if frame is None:
            return replace(self, busy=False)
        face, verb, elapsed = frame
        return replace(
            self, busy=True, busy_face=face, busy_verb=verb, busy_elapsed_s=elapsed
        )


def format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def format_tokens(count: int) -> str:
    count = max(0, int(count))
    if count < 1_000:
        return str(count)
    if count < 1_000_000:
        value = count / 1_000
        return f"{value:.1f}k" if value < 100 else f"{value:.0f}k"
    value = count / 1_000_000
    return f"{value:.1f}m"


def context_bar(pct: float, cells: int = CONTEXT_CELLS) -> str:
    """``[█████░░░░░] 42%``. Clamped to 0..100 so a bad number cannot draw."""
    value = 0.0 if pct is None else max(0.0, min(100.0, float(pct)))
    filled = int(round(value / 100.0 * cells))
    filled = max(0, min(cells, filled))
    return f"[{'█' * filled}{'░' * (cells - filled)}] {value:.0f}%"


def context_token(pct: float | None) -> str:
    value = 0.0 if pct is None else float(pct)
    if value >= 95:
        return "contextCritical"
    if value >= 80:
        return "contextBad"
    if value >= 50:
        return "contextWarn"
    return "contextGood"


def busy_frame(
    started_at: float, now: float, *, faces: tuple[str, ...], verbs: tuple[str, ...]
) -> tuple[str, str, float]:
    """Rotate a face every half second and a verb every six."""
    elapsed = max(0.0, now - started_at)
    face = faces[int(elapsed * 2) % len(faces)] if faces else ""
    verb = verbs[int(elapsed // 6) % len(verbs)] if verbs else ""
    return face, verb, elapsed


def busy_data(data: StatusData, started_at: float | None, now: float) -> StatusData:
    if started_at is None:
        return replace(data, busy=False)
    from .strings import BUSY_FACES, BUSY_VERBS

    return data.with_busy(busy_frame(started_at, now, faces=BUSY_FACES, verbs=BUSY_VERBS))


def compose_status(
    data: StatusData,
    width: int,
    theme: Theme,
    *,
    strings: object | None = None,
) -> list[Text]:
    """One full-width status row for ``width``, segments dropped whole."""
    get = strings if callable(strings) else t
    width = max(1, int(width))

    if width < BAR_WIDTH_BREAKS[0]:
        label = ""
        if data.tokens is not None:
            label = get("status.tokens", tokens=format_tokens(data.tokens))
        elif data.context_pct is not None:
            label = get("status.context_bare", pct=round(data.context_pct))
        prefix = f"{data.busy_face} " if data.busy and data.busy_face else ""
        return [_paint(prefix + label, width, theme, token="statusFg")]

    segments: list[tuple[str, str, str]] = []  # (token, text, group)
    if data.model:
        segments.append(("statusFg", clean(data.model), "model"))
    if data.context_pct is not None:
        segments.append(
            (context_token(data.context_pct), context_bar(data.context_pct), "context")
        )
    if data.session:
        segments.append(("muted", clean(data.session), "session"))
    if data.busy:
        elapsed = format_elapsed(data.busy_elapsed_s)
        label = get(
            "status.busy", face=data.busy_face, verb=data.busy_verb, elapsed=elapsed
        )
        segments.append(("busy", label, "busy"))
    else:
        segments.append(("muted", format_elapsed(data.elapsed_s), "elapsed"))

    optional: list[tuple[str, str, str]] = []
    if data.tokens is not None:
        optional.append(
            ("muted", get("status.tokens", tokens=format_tokens(data.tokens)), "tokens")
        )
    if data.latency_s is not None:
        optional.append(
            ("muted", get("status.latency", seconds=f"{data.latency_s:.1f}"), "latency")
        )
    if data.compressions:
        optional.append(
            ("muted", get("status.compactions", count=data.compressions), "compressions")
        )
    if data.tasks:
        optional.append(("muted", get("status.tasks", count=data.tasks), "tasks"))
    if data.subagents:
        optional.append(("muted", get("status.subagents", count=data.subagents), "subagents"))

    # Optional segments are admitted by width tier, then dropped from the
    # least important end until the row fits. A segment is never cut in half.
    if width >= BAR_WIDTH_BREAKS[2]:
        chosen = list(optional)
    elif width >= BAR_WIDTH_BREAKS[1]:
        chosen = [
            item for item in optional
            if item[2] in {"tokens", "tasks", "subagents"}
        ]
    else:
        chosen = []

    while chosen:
        candidate = segments + chosen
        if _joined_len(candidate) <= width:
            break
        chosen = chosen[:-1]
    segments = segments + chosen
    # If even the core is too wide, drop from the least essential end.
    drop_order = ["session", "elapsed", "busy", "context"]
    for group in drop_order:
        if _joined_len(segments) <= width:
            break
        segments = [item for item in segments if item[2] != group]
    return [_paint_segments(segments, width, theme)]


def _joined_len(segments: list[tuple[str, str, str]]) -> int:
    return len(" · ".join(text for _, text, _ in segments))


def _paint_segments(
    segments: list[tuple[str, str, str]], width: int, theme: Theme
) -> Text:
    line = Text(style=theme.style_on("statusFg", "statusBg"))
    for index, (token, text, _group) in enumerate(segments):
        if index:
            line.append(" · ", style=theme.style_on("muted", "statusBg"))
        line.append(text, style=theme.style_on(token, "statusBg"))
    # Last resort: one segment longer than the whole bar is cut rather than
    # allowed to wrap into a second row. Every other overflow drops a segment.
    if line.cell_len > width:
        line.truncate(width)
    line.append(" " * max(0, width - line.cell_len), style=theme.style_on("statusFg", "statusBg"))
    return line


def _paint(text: str, width: int, theme: Theme, *, token: str) -> Text:
    style = theme.style_on(token, "statusBg")
    clipped = text if len(text) <= width else text[: max(0, width - 1)] + "…"
    return Text(clipped + " " * max(0, width - len(clipped)), style=style)

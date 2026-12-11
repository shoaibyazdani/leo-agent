"""Slash-command completion, filtering and ghost suggestions.

Pure logic for three surfaces the terminal UI shares:

* the completion popup over the slash catalog (R10),
* the inline ghost suggestion accepted with Tab (R11),
* the command palette, which reuses the same items and filter (R28).

Everything here takes plain data and returns plain data (or Rich ``Text``
rows). There is no I/O, no terminal state and no application import, so each
piece is unit-testable without a tty.

Ordering rules for :func:`filter_items` are deliberately simple and stable:
prefix matches first (alphabetical), then subsequence matches ordered by where
they start and how compact they are, then description matches (alphabetical).
Case never matters, and an item appears at most once.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Sequence

from rich.cells import cell_len
from rich.text import Text

from .safety import clean
from .strings import t
from .theme import Theme


#: How many rows the popup shows by default before it scrolls.
DEFAULT_MAX_ROWS = 8

#: Fallbacks for catalog keys this module wants but the shipped catalog does
#: not define yet. The lookup still goes through ``t`` first, so adding the key
#: later changes the wording without touching this module.
_NO_MATCHES_KEY = "completion.no_matches"
_NO_MATCHES_DEFAULT = "no matches"
_UNAVAILABLE_KEY = "completion.unavailable"
_UNAVAILABLE_DEFAULT = "unavailable"


@dataclass(frozen=True)
class CompletionItem:
    """One selectable completion.

    ``name`` never carries a leading slash; renderers and insert text add it.
    """

    name: str
    description: str = ""
    insert: str | None = None
    group: str = ""

    @property
    def display_name(self) -> str:
        """The name as shown to the user, always with one leading slash."""
        return "/" + str(self.name).strip().lstrip("/")

    @property
    def insert_text(self) -> str:
        """The text inserted when the item is accepted."""
        if self.insert is not None:
            return self.insert
        return self.display_name + " "


# --------------------------------------------------------------------------- #
# Item builders
# --------------------------------------------------------------------------- #
def _clean_name(raw: Any) -> str:
    return clean(raw).strip().lstrip("/").strip()


def _word(get: Callable[..., str], key: str, default: str) -> str:
    """A catalog string, falling back when the key is missing."""
    try:
        value = get(key)
    except Exception:  # noqa: BLE001 - a catalog lookup must never break input
        return default
    if not value or value == key:
        return default
    return str(value)


def slash_items(catalog: Sequence[tuple[str, str]]) -> list[CompletionItem]:
    """Build items from the TUI's ``(name, help)`` slash catalog."""
    items: list[CompletionItem] = []
    for name, help_text in catalog:
        cleaned = _clean_name(name)
        if not cleaned:
            continue
        items.append(
            CompletionItem(name=cleaned, description=clean(help_text))
        )
    return items


def command_items(entries: Iterable[dict[str, Any]]) -> list[CompletionItem]:
    """Build items from backend registry dicts.

    ``description`` is the help text plus the argument hint in parentheses.
    Unavailable commands are kept (so the popup never advertises a capability
    that vanished) but sort last and say that they are unavailable.
    """
    available_items: list[CompletionItem] = []
    unavailable_items: list[CompletionItem] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = _clean_name(entry.get("name"))
        if not name:
            continue
        help_text = str(entry.get("help") or "").strip()
        hint = str(entry.get("args_hint") or "").strip()
        if hint:
            description = f"{help_text} ({hint})" if help_text else f"({hint})"
        else:
            description = help_text
        available = entry.get("available", True)
        item = CompletionItem(
            name=name,
            description=description,
            group=str(entry.get("category") or ""),
        )
        if available is False:
            label = _word(t, _UNAVAILABLE_KEY, _UNAVAILABLE_DEFAULT)
            reason = str(entry.get("unavailable_reason") or "").strip()
            suffix = label + (f": {reason}" if reason else "")
            item = replace(
                item,
                description=(f"{description} — {suffix}" if description else suffix),
            )
            unavailable_items.append(item)
        else:
            available_items.append(item)
    return available_items + unavailable_items


def palette_items(entries: Iterable[dict[str, Any]]) -> list[CompletionItem]:
    """Registry items shaped for the command palette (R28).

    The palette inserts ``"/name "`` explicitly and reuses the command
    description, which already includes the argument hint.
    """
    return [
        replace(item, insert=item.display_name + " ")
        for item in command_items(entries)
    ]


# --------------------------------------------------------------------------- #
# Filtering
# --------------------------------------------------------------------------- #
def _dedupe(items: Iterable[CompletionItem]) -> list[CompletionItem]:
    seen: set[str] = set()
    unique: list[CompletionItem] = []
    for item in items:
        key = item.name.casefold()
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _subsequence_score(name: str, query: str) -> tuple[int, int, int] | None:
    """``(first_position, span, name_length)`` for a subsequence, else None."""
    if not query:
        return (0, 0, len(name))
    first = -1
    last = -1
    matched = 0
    for index, char in enumerate(name):
        if char == query[matched]:
            if first < 0:
                first = index
            last = index
            matched += 1
            if matched == len(query):
                return (first, last - first + 1, len(name))
    return None


def filter_items(
    items: Sequence[CompletionItem], query: str, *, limit: int | None = 16
) -> list[CompletionItem]:
    """Rank ``items`` against ``query`` (with or without a leading slash)."""
    source = _dedupe(items)
    cleaned = str(query or "").strip()
    if cleaned.startswith("/"):
        cleaned = cleaned[1:]
    needle = cleaned.casefold()

    if not needle:
        return source if limit is None else source[: max(0, int(limit))]

    used: set[str] = set()
    prefix: list[CompletionItem] = []
    for item in source:
        if item.name.casefold().startswith(needle):
            prefix.append(item)
            used.add(item.name.casefold())
    prefix.sort(key=lambda item: (item.name.casefold(), item.name))

    fuzzy: list[tuple[tuple[int, int, int], str, str, CompletionItem]] = []
    for item in source:
        key = item.name.casefold()
        if key in used:
            continue
        score = _subsequence_score(key, needle)
        if score is not None:
            fuzzy.append((score, key, item.name, item))
            used.add(key)
    fuzzy.sort(key=lambda entry: (entry[0], entry[1], entry[2]))

    described: list[CompletionItem] = []
    for item in source:
        key = item.name.casefold()
        if key in used:
            continue
        if needle in item.description.casefold():
            described.append(item)
            used.add(key)
    described.sort(key=lambda item: (item.name.casefold(), item.name))

    ranked = prefix + [entry[3] for entry in fuzzy] + described
    if limit is None:
        return ranked
    return ranked[: max(0, int(limit))]


# --------------------------------------------------------------------------- #
# Popup
# --------------------------------------------------------------------------- #
class CompletionPopup:
    """The selectable completion list, windowed and width-aware."""

    def __init__(self, *, max_rows: int = DEFAULT_MAX_ROWS) -> None:
        self.max_rows = max(1, int(max_rows))
        self.items: list[CompletionItem] = []
        self.visible = False
        self.selected = 0
        self.query = ""
        self._source: list[CompletionItem] = []

    # ------------------------------------------------------------- lifecycle
    def open(self, items: list[CompletionItem]) -> None:
        self._source = list(items)
        self.items = list(items)
        self.query = ""
        self.selected = 0
        self.visible = True

    def filter(self, query: str) -> None:
        self.query = str(query or "")
        # The popup scrolls, so filtering must keep the whole catalog; the
        # caller's 16-item suggestion cap does not apply here.
        limit = max(len(self._source), 1)
        self.items = filter_items(self._source, self.query, limit=limit)
        # Typing changes the result set; the top row is the new best match.
        self.selected = 0

    def move(self, delta: int) -> None:
        if not self.items:
            return
        self.selected = (self.selected + int(delta)) % len(self.items)

    def current(self) -> CompletionItem | None:
        if 0 <= self.selected < len(self.items):
            return self.items[self.selected]
        return None

    def accept(self) -> str | None:
        item = self.current()
        self.visible = False
        if item is None:
            return None
        return item.insert_text

    def close(self) -> None:
        self.visible = False

    @property
    def row_count(self) -> int:
        """Rows the popup needs right now (0 while hidden)."""
        if not self.visible:
            return 0
        if not self.items:
            return 1
        return min(len(self.items), self.max_rows)

    # ---------------------------------------------------------------- render
    def render(
        self, width: int, theme: Theme, *, strings: Any = None
    ) -> list[Text]:
        """Popup rows for ``width``; never wider than the terminal."""
        if not self.visible:
            return []
        width = max(1, int(width))
        get = strings if callable(strings) else t

        if not self.items:
            label = _word(get, _NO_MATCHES_KEY, _NO_MATCHES_DEFAULT)
            style = theme.style("muted")
            row = Text(_clip(label, width), style=style)
            return [_padded(row, width, style)]

        total = len(self.items)
        selected = max(0, min(self.selected, total - 1))
        shown = min(self.max_rows, total)
        start = 0
        if selected >= shown:
            start = min(selected - shown + 1, total - shown)
        window = self.items[start : start + shown]
        return [
            self._row(item, width, theme, index == selected)
            for index, item in enumerate(window, start=start)
        ]

    def _row(
        self, item: CompletionItem, width: int, theme: Theme, selected: bool
    ) -> Text:
        parts = _fit_parts(item.display_name, item.description, width)
        if selected:
            style = theme.style_on("selectionFg", "selectionBg")
            row = Text(style=style)
            for text, _kind in parts:
                row.append(text)
            return _padded(row, width, style)
        row = Text()
        styles = {
            "name": theme.style("primary"),
            "gap": theme.style("muted"),
            "desc": theme.style("muted"),
        }
        for text, kind in parts:
            row.append(text, style=styles.get(kind, ""))
        return _padded(row, width, "")


# --------------------------------------------------------------------------- #
# Ghost text and popup gating
# --------------------------------------------------------------------------- #
def _first_word(text: str) -> str | None:
    """The word at the cursor when it is the first word, else None."""
    value = str(text or "")
    if any(char.isspace() for char in value):
        return None
    return value


def ghost_suggestion(
    text_before_cursor: str, items: Sequence[CompletionItem]
) -> str:
    """The characters Tab would add to complete the best slash command.

    Only the first word is considered, only when it starts with ``/``, and
    only when exactly one catalog name has it as a prefix. An exact match, an
    ambiguous prefix or any later word yields ``""``.
    """
    word = _first_word(text_before_cursor)
    if word is None or not word.startswith("/"):
        return ""
    needle = word.casefold()

    matches = [
        item
        for item in items
        if item.display_name.casefold().startswith(needle)
    ]
    if not matches:
        return ""
    if any(item.display_name.casefold() == needle for item in matches):
        return ""
    if len(matches) != 1:
        return ""
    display = matches[0].display_name
    return display[len(word) :]


def needs_popup(text_before_cursor: str, *, min_chars: int = 1) -> bool:
    """True when the first word is a slash command with ``min_chars`` typed."""
    word = _first_word(text_before_cursor)
    if word is None or not word.startswith("/"):
        return False
    return len(word) - 1 >= max(0, int(min_chars))


def placeholder_suffix(text: str) -> str:
    """The suffix to append to the composer's text.

    Non-empty text already fills the prompt, so no suffix is needed. Empty
    text needs one cell so the prompt still has a visible cursor position;
    the caller supplies the rotating hint from ``strings.PLACEHOLDERS``.
    """
    return "" if text else " "


# --------------------------------------------------------------------------- #
# Width helpers
# --------------------------------------------------------------------------- #
def _clip(text: str, width: int) -> str:
    """Clip ``text`` to ``width`` cells, marking any cut with an ellipsis."""
    if width <= 0:
        return ""
    if cell_len(text) <= width:
        return text
    if width == 1:
        return "…"
    kept: list[str] = []
    used = 0
    for char in text:
        char_width = cell_len(char)
        if used + char_width > width - 1:
            break
        kept.append(char)
        used += char_width
    return "".join(kept) + "…"


def _fit_parts(name: str, description: str, width: int) -> list[tuple[str, str]]:
    """Lay out one row's pieces without letting the description crowd out the name."""
    if cell_len(name) > width:
        return [(_clip(name, width), "name")]
    parts: list[tuple[str, str]] = [(name, "name")]
    if not description:
        return parts
    gap = "  "
    if cell_len(name) + cell_len(gap) + 1 > width:
        gap = " "
    budget = width - cell_len(name) - cell_len(gap)
    if budget <= 0:
        return parts
    parts.append((gap, "gap"))
    parts.append((_clip(description, budget), "desc"))
    return parts


def _padded(row: Text, width: int, style: str) -> Text:
    """Pad ``row`` to ``width`` cells so a selection highlight spans the row."""
    if row.cell_len < width:
        row.append(" " * (width - row.cell_len), style=style)
    return row

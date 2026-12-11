"""Pure panel and picker models for the interactive terminal UI.

Every object here is a small state machine over plain data: it never touches a
terminal, the filesystem or the application. The REPL translates key events
into method calls, asks for rows with :meth:`render`, and paints them. Keeping
the screens pure is what makes filtering, stage transitions, queue editing and
draft stashing testable without a tty.

The model picker (R27) walks providers -> models -> reasoning effort. A
provider whose API key is missing reports ``"need_key"`` instead of advancing;
the REPL collects the secret and calls :meth:`ModelPicker.activate_provider`,
which returns a :class:`ModelChoice` flagged for activation. The secret never
enters this module's state, a returned value or a rendered row.

All user-visible prose comes from :mod:`leo.tui.strings` via ``t``. Colour
comes from :mod:`leo.tui.theme` tokens; selection rows use
``theme.style_on("selectionFg", "selectionBg")``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from rich.text import Text

from ..models.reasoning import EFFORT_LADDER
from .safety import clean
from .strings import t
from .theme import Theme

#: Generic empty-state line for a panel whose caller did not supply one.
_EMPTY_KEY = "panel.select.empty"
#: Symbol prefix for the live filter line; the query itself is user data.
_FILTER_PREFIX = "› "

_DONE_STATUSES = frozenset(
    {"done", "complete", "completed", "closed", "checked", "x", "✓"}
)


# --------------------------------------------------------------------------- #
# Row helpers
# --------------------------------------------------------------------------- #
def _one_line(value: Any) -> str:
    """Collapse anything to a single, control-free display line."""
    return " ".join(clean(value).split())


def _line(text: Any, width: int, theme: Theme, token: str = "text") -> Text:
    """A single styled row, never wider than ``width``."""
    width = max(1, int(width))
    line = Text(_one_line(text), style=theme.style(token))
    line.truncate(width, overflow="ellipsis")
    return line


def _segments_row(
    segments: list[tuple[str, str]],
    width: int,
    theme: Theme,
    *,
    selected: bool = False,
    disabled: bool = False,
) -> Text:
    """Compose ``(text, theme_token)`` segments into one bounded row.

    The selected row is painted with the shared selection style and padded to
    the full width so it reads as a solid bar.
    """
    width = max(1, int(width))
    selection = theme.style_on("selectionFg", "selectionBg")
    line = Text()
    parts = [(_one_line(chunk), token) for chunk, token in segments if _one_line(chunk)]
    for index, (chunk, token) in enumerate(parts):
        if selected:
            style = selection
        elif disabled:
            style = theme.style("ghost")
        else:
            style = theme.style(token)
        if index:
            line.append("  ", style=selection if selected else theme.style("muted"))
        line.append(chunk, style=style)
    line.truncate(width, overflow="ellipsis")
    if selected and line.cell_len < width:
        line.append(" " * (width - line.cell_len), style=selection)
    return line


# --------------------------------------------------------------------------- #
# SelectPanel
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PanelItem:
    """One selectable row in a :class:`SelectPanel`."""

    key: str
    label: str
    description: str = ""
    meta: str = ""
    disabled: bool = False


class SelectPanel:
    """A filtered, scrolling list of :class:`PanelItem` rows.

    Hotkeys are the REPL's job (R19); this object only exposes the moves the
    REPL applies. Disabled rows stay visible but are skipped by :meth:`move`.
    """

    def __init__(
        self,
        title: str,
        items: list[PanelItem] | None = None,
        *,
        page_size: int = 10,
    ) -> None:
        self.title = title
        self.items: list[PanelItem] = list(items or [])
        self.selected = 0
        self.query = ""
        self.page_size = max(1, int(page_size))
        self._clamp_selection()

    # ------------------------------------------------------------------ data
    def set_items(self, items: list[PanelItem]) -> None:
        self.items = list(items)
        self.selected = 0
        self._clamp_selection()

    def set_query(self, query: str) -> None:
        self.query = str(query or "")
        self._clamp_selection()

    def append_filter(self, text: str) -> None:
        self.set_query(self.query + str(text or ""))

    def backspace_filter(self) -> None:
        self.set_query(self.query[:-1])

    def visible_items(self) -> list[PanelItem]:
        """Items matching the current query (label and description only)."""
        needle = self.query.strip().lower()
        if not needle:
            return list(self.items)
        return [
            item
            for item in self.items
            if needle in item.label.lower() or needle in item.description.lower()
        ]

    def current(self) -> PanelItem | None:
        visible = self.visible_items()
        if not visible:
            return None
        index = max(0, min(self.selected, len(visible) - 1))
        return visible[index]

    # -------------------------------------------------------------- movement
    def move(self, delta: int) -> None:
        """Move by ``delta``, wrapping over enabled rows only."""
        visible = self.visible_items()
        enabled = [index for index, item in enumerate(visible) if not item.disabled]
        if not enabled:
            self.selected = max(0, min(self.selected, len(visible) - 1)) if visible else 0
            return
        if self.selected in enabled:
            position = enabled.index(self.selected)
        else:
            # Land on the nearest enabled row in the direction of travel.
            if delta >= 0:
                position = next(
                    (slot for slot, index in enumerate(enabled) if index >= self.selected),
                    0,
                )
            else:
                position = next(
                    (
                        slot
                        for slot in range(len(enabled) - 1, -1, -1)
                        if enabled[slot] <= self.selected
                    ),
                    len(enabled) - 1,
                )
        self.selected = enabled[(position + int(delta)) % len(enabled)]

    def _clamp_selection(self) -> None:
        visible = self.visible_items()
        if not visible:
            self.selected = 0
            return
        self.selected = max(0, min(self.selected, len(visible) - 1))
        if not visible[self.selected].disabled:
            return
        enabled = [index for index, item in enumerate(visible) if not item.disabled]
        if enabled:
            self.selected = next(
                (index for index in enabled if index >= self.selected), enabled[-1]
            )

    # ---------------------------------------------------------------- render
    def render(
        self,
        width: int,
        height: int,
        theme: Theme,
        *,
        footer: str | None = None,
    ) -> list[Text]:
        width = max(1, int(width))
        height = max(0, int(height))
        visible = self.visible_items()

        rows: list[Text] = [_line(self.title, width, theme, "panelTitle")]
        if footer:
            rows.append(_line(footer, width, theme, "muted"))
        if self.query:
            rows.append(_line(_FILTER_PREFIX + self.query, width, theme, "accent"))

        capacity = max(0, min(self.page_size, height - len(rows)))
        if visible and capacity:
            index = max(0, min(self.selected, len(visible) - 1))
            start = 0 if index < capacity else index - capacity + 1
            for offset, item in enumerate(visible[start : start + capacity], start=start):
                rows.append(
                    _segments_row(
                        [
                            (item.label, "text"),
                            (item.description, "muted"),
                            (item.meta, "muted"),
                        ],
                        width,
                        theme,
                        selected=offset == index,
                        disabled=item.disabled,
                    )
                )
        elif not visible:
            rows.append(_line(t(_EMPTY_KEY), width, theme, "muted"))
        return rows


# --------------------------------------------------------------------------- #
# Provider / model / effort options
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ProviderOption:
    name: str
    model: str
    configured: bool
    current: bool = False


@dataclass(frozen=True)
class ModelOption:
    provider: str
    model: str
    current: bool = False


@dataclass(frozen=True)
class ModelChoice:
    provider: str
    model: str
    effort: str | None = None
    scope: str = "session"
    activate_provider: bool = False


def _model_config(settings: Any) -> Any:
    return getattr(settings, "models", None)


def _providers(settings: Any) -> Mapping[str, Any]:
    providers = getattr(_model_config(settings), "providers", None)
    return providers if isinstance(providers, Mapping) else {}


def _default_provider(settings: Any) -> str:
    return str(getattr(_model_config(settings), "default", "") or "")


def _env_is_set(name: Any) -> bool:
    value = str(name or "").strip()
    return bool(value) and bool(os.environ.get(value))


def provider_options(settings: Any) -> list[ProviderOption]:
    """Every configured slot, in declaration order.

    ``configured`` means enabled *and* the named key environment variable is
    non-empty (a slot with no ``api_key_env`` is considered configured).
    """
    default = _default_provider(settings)
    options: list[ProviderOption] = []
    for name, config in _providers(settings).items():
        enabled = bool(getattr(config, "enabled", True))
        key_env = getattr(config, "api_key_env", None)
        configured = enabled and (not key_env or _env_is_set(key_env))
        options.append(
            ProviderOption(
                name=str(name),
                model=str(getattr(config, "model", "") or ""),
                configured=configured,
                current=str(name) == default,
            )
        )
    return options


def model_options(settings: Any, provider: str) -> list[ModelOption]:
    """The models a slot exposes. LEO stores one model id per slot today."""
    config = _providers(settings).get(provider)
    if config is None:
        return []
    model = str(getattr(config, "model", "") or "")
    if not model:
        return []
    return [
        ModelOption(
            provider=str(provider),
            model=model,
            current=str(provider) == _default_provider(settings),
        )
    ]


def effort_options(settings: Any, provider: str | None = None) -> list[str]:
    """The effort ladder, narrowed to a provider's declared vocabulary."""
    ladder = list(EFFORT_LADDER)
    if provider:
        config = _providers(settings).get(provider)
        declared = getattr(config, "reasoning_efforts", None) if config else None
        if declared:
            allowed = {str(level).strip().lower() for level in declared}
            narrowed = [level for level in ladder if level in allowed]
            if narrowed:
                return narrowed
    return ladder


# --------------------------------------------------------------------------- #
# ModelPicker
# --------------------------------------------------------------------------- #
_STAGE_TITLES = {
    "provider": "panel.model.providers",
    "model": "panel.model.models",
    "effort": "panel.model.effort",
}


class ModelPicker:
    """Three-stage provider -> model -> effort picker (R27)."""

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.stage = "provider"
        self.scope = "session"
        self.filter = ""
        self.selected = 0
        self.pending_provider: str | None = None
        self.pending_model: str | None = None
        self._select_current_provider()

    # ------------------------------------------------------------------ data
    def _rows(self) -> list[Any]:
        if self.stage == "provider":
            return provider_options(self.settings)
        if self.stage == "model":
            return model_options(self.settings, self.pending_provider or "")
        return effort_options(self.settings, self.pending_provider)

    def _filtered(self) -> list[Any]:
        rows = self._rows()
        needle = self.filter.strip().lower()
        if not needle:
            return rows
        if self.stage == "provider":
            return [
                row
                for row in rows
                if needle in row.name.lower() or needle in row.model.lower()
            ]
        if self.stage == "model":
            return [row for row in rows if needle in row.model.lower()]
        return [row for row in rows if needle in str(row).lower()]

    def _clamp(self) -> None:
        rows = self._filtered()
        self.selected = max(0, min(self.selected, len(rows) - 1)) if rows else 0

    def _select_current_provider(self) -> None:
        rows = provider_options(self.settings)
        for index, row in enumerate(rows):
            if row.current:
                self.selected = index
                return
        self.selected = 0

    def _active_effort(self) -> str | None:
        config = _providers(self.settings).get(self.pending_provider or "")
        active = getattr(config, "reasoning_effort", None) if config else None
        if not active:
            active = getattr(_model_config(self.settings), "reasoning_effort", None)
        return str(active) if active else None

    # -------------------------------------------------------------- movement
    def move(self, delta: int) -> None:
        rows = self._filtered()
        if not rows:
            self.selected = 0
            return
        self.selected = (self.selected + int(delta)) % len(rows)

    def enter(self) -> ModelChoice | str | None:
        """Advance a stage, or finish with a :class:`ModelChoice`."""
        rows = self._filtered()
        if not rows:
            return None
        current = rows[max(0, min(self.selected, len(rows) - 1))]

        if self.stage == "provider":
            if not current.configured:
                # Record the provider before asking for its key: the REPL
                # reads pending_provider to know which env var to set.
                self.pending_provider = current.name
                return "need_key"
            self.pending_provider = current.name
            self.pending_model = None
            self.stage = "model"
            self.filter = ""
            self.selected = 0
            option = model_options(self.settings, current.name)
            self.selected = next(
                (index for index, row in enumerate(option) if row.current), 0
            )
            return None

        if self.stage == "model":
            self.pending_model = current.model
            self.stage = "effort"
            self.filter = ""
            active = self._active_effort()
            levels = effort_options(self.settings, self.pending_provider)
            self.selected = levels.index(active) if active in levels else 0
            return None

        return ModelChoice(
            provider=self.pending_provider or "",
            model=self.pending_model or "",
            effort=str(current),
            scope=self.scope,
        )

    def back(self) -> None:
        """Step back one stage. At the provider stage the caller closes."""
        if self.stage == "effort":
            self.stage = "model"
            self.filter = ""
            rows = model_options(self.settings, self.pending_provider or "")
            self.selected = next(
                (index for index, row in enumerate(rows) if row.model == self.pending_model),
                0,
            )
            return
        if self.stage == "model":
            self.stage = "provider"
            self.filter = ""
            self.pending_model = None
            rows = provider_options(self.settings)
            self.selected = next(
                (index for index, row in enumerate(rows) if row.name == self.pending_provider),
                0,
            )
            return
        # Provider stage: nothing left to step back into.
        self.selected = max(0, self.selected)

    def toggle_scope(self) -> str:
        self.scope = "global" if self.scope == "session" else "session"
        return self.scope

    def type_filter(self, text: str) -> None:
        self.filter += str(text or "")
        self._clamp()

    def backspace_filter(self) -> None:
        self.filter = self.filter[:-1]
        self._clamp()

    def activate_provider(self, provider: str, key: str) -> ModelChoice | None:
        """Build an activation choice for a provider whose key was pasted.

        ``key`` is deliberately unused: this module validates, stores and
        renders nothing about the secret. The caller performs the settings/env
        write.
        """
        _ = key  # never stored, logged or rendered
        if provider not in _providers(self.settings):
            return None
        model = str(getattr(_providers(self.settings)[provider], "model", "") or "")
        if not model:
            options = [row for row in provider_options(self.settings) if row.name == provider]
            model = options[0].model if options else provider
        self.pending_provider = provider
        self.pending_model = model or provider
        return ModelChoice(
            provider=provider,
            model=self.pending_model,
            effort=None,
            scope=self.scope,
            activate_provider=True,
        )

    # ---------------------------------------------------------------- render
    def render(self, width: int, height: int, theme: Theme) -> list[Text]:
        width = max(1, int(width))
        height = max(0, int(height))
        rows = self._filtered()

        header: list[Text] = [
            _line(t(_STAGE_TITLES[self.stage]), width, theme, "panelTitle"),
            _line(
                t(
                    "panel.model.scope_global"
                    if self.scope == "global"
                    else "panel.model.scope_session"
                ),
                width,
                theme,
                "muted",
            ),
        ]

        if self.stage == "provider" and rows:
            option = rows[max(0, min(self.selected, len(rows) - 1))]
            if not option.configured:
                header.append(
                    _line(
                        t("panel.model.paste_key", provider=option.name),
                        width,
                        theme,
                        "warn",
                    )
                )
        if self.filter:
            header.append(_line(_FILTER_PREFIX + self.filter, width, theme, "accent"))

        footer = _line(t("panel.select_hint"), width, theme, "muted")
        capacity = max(0, min(len(rows), height - len(header) - 1))
        index = max(0, min(self.selected, len(rows) - 1)) if rows else 0
        start = 0 if index < capacity else index - capacity + 1

        out = list(header)
        active_effort = self._active_effort()
        for offset in range(start, min(len(rows), start + capacity)):
            row = rows[offset]
            selected = offset == index
            if self.stage == "provider":
                meta = []
                if row.current:
                    meta.append(t("panel.model.current"))
                if not row.configured:
                    meta.append(t("panel.model.unavailable"))
                out.append(
                    _segments_row(
                        [(row.name, "text"), (row.model, "muted"), (" · ".join(meta), "muted")],
                        width,
                        theme,
                        selected=selected,
                    )
                )
            elif self.stage == "model":
                out.append(
                    _segments_row(
                        [
                            (row.model, "text"),
                            (t("panel.model.current") if row.current else "", "muted"),
                        ],
                        width,
                        theme,
                        selected=selected,
                    )
                )
            else:
                out.append(
                    _segments_row(
                        [
                            (str(row), "text"),
                            (
                                t("panel.model.current")
                                if active_effort and str(row) == active_effort
                                else "",
                                "muted",
                            ),
                        ],
                        width,
                        theme,
                        selected=selected,
                    )
                )

        if not rows:
            out.append(_line(t(_EMPTY_KEY), width, theme, "muted"))
        if height > 0:
            out.append(footer)
        return out


# --------------------------------------------------------------------------- #
# Session / agent item builders
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SessionOption:
    id: str
    title: str
    preview: str = ""
    messages: int = 0
    when: str = ""


def _field(row: Any, *names: str, default: Any = "") -> Any:
    if isinstance(row, Mapping):
        for name in names:
            value = row.get(name)
            if value not in (None, ""):
                return value
        return default
    for name in names:
        value = getattr(row, name, None)
        if value not in (None, ""):
            return value
    return default


def session_items(rows: list[Any]) -> list[PanelItem]:
    """Map conversation rows (dicts or objects) onto panel items (R25/R26)."""
    items: list[PanelItem] = []
    for position, row in enumerate(rows):
        identifier = str(_field(row, "id", "conversation_id") or position)
        title = str(_field(row, "title", "subject", "label") or identifier)
        preview = str(_field(row, "preview", "first_user", "last_message") or "")
        messages = _field(row, "messages", "message_count", "count", default=0)
        when = str(_field(row, "when", "updated_at", "created_at") or "")
        meta_parts = []
        try:
            if messages not in (None, ""):
                meta_parts.append(str(int(messages)))
        except (TypeError, ValueError):
            meta_parts.append(str(messages))
        if when:
            meta_parts.append(when)
        items.append(
            PanelItem(
                key=identifier,
                label=title,
                description=preview,
                meta=" · ".join(meta_parts),
            )
        )
    return items


def agent_items(rows: list[dict[str, Any]]) -> list[PanelItem]:
    """Map live activity rows onto panel items (R30)."""
    items: list[PanelItem] = []
    for position, row in enumerate(rows):
        agent_id = str(_field(row, "agent_id", "id") or "")
        role = str(_field(row, "role", "name", "task") or "")
        status = str(_field(row, "status", "state") or "")
        prompt = str(_field(row, "prompt_excerpt", "task", "current") or "")
        if not prompt:
            findings = _field(row, "findings", default=[])
            if isinstance(findings, list) and findings:
                prompt = str(findings[-1])
        if not prompt:
            prompt = str(_field(row, "blocker", "report_text") or "")
        label = role or prompt or agent_id or str(position)
        description = " · ".join(part for part in (agent_id, prompt) if part)
        items.append(
            PanelItem(
                key=agent_id or role or str(position),
                label=label,
                description=description,
                meta=status,
                disabled=status.lower() in {"offline", "disabled"},
            )
        )
    return items


# --------------------------------------------------------------------------- #
# Goals / todos
# --------------------------------------------------------------------------- #
def _translate(strings: Any, key: str, **values: Any) -> str:
    if callable(strings):
        return strings(key, **values)
    return t(key, **values)


def goal_lines(goal: Any, strings: Any = None) -> list[Text]:
    """Progress plus objective for the goals panel (R31), at most 3 lines."""
    if goal is None:
        return [Text(_translate(strings, "panel.goals.empty"))]

    status = getattr(goal, "status", "")
    status = getattr(status, "value", status)
    used = getattr(goal, "continuation_count", 0) or 0
    limit = getattr(goal, "max_continuations", 0) or 0
    progress = _translate(
        strings,
        "panel.goals.progress",
        used=used,
        limit=limit,
        status=clean(status),
    )
    lines = [Text(clean(progress))]
    # Goal text is model-settable: treat it as untrusted display data.
    objective = clean(getattr(goal, "text", ""))
    for piece in objective.splitlines():
        if not piece.strip():
            continue
        if len(lines) >= 3:
            break
        lines.append(Text(piece.strip()))
    return lines[:3]


def todo_lines(plan: list[Any], theme: Theme) -> list[Text]:
    """Plan items as ``[x] text`` / ``[ ] text`` rows (R31)."""
    if not plan:
        return [Text(t("panel.todos.empty"), style=theme.style("muted"))]

    rows: list[Text] = []
    for item in plan:
        if isinstance(item, Mapping):
            text = item.get("text") or item.get("step") or ""
            status = str(item.get("status") or "").strip().lower()
            done = bool(item.get("done")) or status in _DONE_STATUSES
        elif isinstance(item, str):
            text, done = item, False
        else:
            text = getattr(item, "text", None) or getattr(item, "step", "") or ""
            status = str(getattr(item, "status", "") or "").strip().lower()
            done = bool(getattr(item, "done", False)) or status in _DONE_STATUSES
        mark = "x" if done else " "
        token = "muted" if done else "text"
        rows.append(Text(t("panel.todos.item", mark=mark, text=_one_line(text)),
                         style=theme.style(token)))
    return rows


# --------------------------------------------------------------------------- #
# Queue editor
# --------------------------------------------------------------------------- #
class QueueEditor:
    """The queued-messages list with in-place editing (R32)."""

    def __init__(self, messages: list[str] | None = None) -> None:
        self.messages: list[str] = list(messages or [])
        self.selected = 0
        self.editing: str | None = None

    def add(self, text: str) -> None:
        value = str(text or "").strip()
        if not value:
            return
        self.messages.append(value)
        if len(self.messages) == 1:
            self.selected = 0

    def move(self, delta: int) -> None:
        if not self.messages:
            self.selected = 0
            return
        self.selected = (self.selected + int(delta)) % len(self.messages)

    def begin_edit(self) -> str | None:
        if not self.messages:
            return None
        self.selected = max(0, min(self.selected, len(self.messages) - 1))
        self.editing = self.messages[self.selected]
        return self.editing

    def update_edit(self, text: str) -> None:
        if self.editing is not None:
            self.editing = str(text)

    def submit_edit(self) -> None:
        if self.editing is None:
            return
        self.messages[self.selected] = self.editing
        self.editing = None

    def cancel_edit(self) -> None:
        self.editing = None

    def dequeue(self) -> str | None:
        if not self.messages:
            self.editing = None
            return None
        self.selected = max(0, min(self.selected, len(self.messages) - 1))
        removed = self.messages.pop(self.selected)
        self.editing = None
        if self.messages:
            self.selected = min(self.selected, len(self.messages) - 1)
        else:
            self.selected = 0
        return removed

    def render(self, width: int, theme: Theme) -> list[Text]:
        width = max(1, int(width))
        rows = [
            _line(t("panel.queue.title"), width, theme, "panelTitle"),
            _line(t("panel.queue.hint"), width, theme, "muted"),
        ]
        if not self.messages:
            rows.append(_line(t(_EMPTY_KEY), width, theme, "muted"))
            return rows
        index = max(0, min(self.selected, len(self.messages) - 1))
        for offset, message in enumerate(self.messages):
            shown = self.editing if offset == index and self.editing is not None else message
            rows.append(
                _segments_row(
                    [(shown, "text")],
                    width,
                    theme,
                    selected=offset == index,
                )
            )
        return rows


# --------------------------------------------------------------------------- #
# Draft stash
# --------------------------------------------------------------------------- #
class DraftStash:
    """Saved drafts: add, cycle, restore or delete (R20)."""

    def __init__(self, drafts: list[str] | None = None) -> None:
        self.drafts: list[str] = list(drafts or [])
        self.selected = 0

    def add(self, text: str) -> bool:
        value = str(text or "").strip()
        if not value or value in self.drafts:
            return False
        self.drafts.append(value)
        if len(self.drafts) == 1:
            self.selected = 0
        return True

    def current(self) -> str | None:
        if not self.drafts:
            return None
        index = max(0, min(self.selected, len(self.drafts) - 1))
        return self.drafts[index]

    def move(self, delta: int) -> None:
        if not self.drafts:
            self.selected = 0
            return
        self.selected = (self.selected + int(delta)) % len(self.drafts)

    def delete(self) -> str | None:
        return self._remove()

    def take(self) -> str | None:
        """Enter restores the selected draft: return it and drop it."""
        return self._remove()

    def _remove(self) -> str | None:
        if not self.drafts:
            self.selected = 0
            return None
        self.selected = max(0, min(self.selected, len(self.drafts) - 1))
        removed = self.drafts.pop(self.selected)
        self.selected = min(self.selected, len(self.drafts) - 1) if self.drafts else 0
        return removed

    def render(self, width: int, theme: Theme) -> list[Text]:
        width = max(1, int(width))
        rows = [_line(t("panel.drafts.title"), width, theme, "panelTitle")]
        if not self.drafts:
            rows.append(_line(t("panel.drafts.empty"), width, theme, "muted"))
            return rows
        index = max(0, min(self.selected, len(self.drafts) - 1))
        for offset, draft in enumerate(self.drafts):
            rows.append(
                _segments_row(
                    [(draft, "text")],
                    width,
                    theme,
                    selected=offset == index,
                )
            )
        return rows


__all__ = [
    "DraftStash",
    "ModelChoice",
    "ModelOption",
    "ModelPicker",
    "PanelItem",
    "ProviderOption",
    "QueueEditor",
    "SelectPanel",
    "SessionOption",
    "agent_items",
    "effort_options",
    "goal_lines",
    "model_options",
    "provider_options",
    "session_items",
    "todo_lines",
]

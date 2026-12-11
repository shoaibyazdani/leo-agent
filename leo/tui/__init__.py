"""Terminal UI building blocks for ``leo chat`` / ``leo tui``.

The terminal surface is assembled from small, independently testable modules:

- :mod:`leo.tui.theme` — colour tokens and skins (the only place colour
  literals live).
- :mod:`leo.tui.strings` — the user-visible string catalog.
- :mod:`leo.tui.safety` — the boundary that strips terminal controls from
  untrusted display text.
- :mod:`leo.tui.keys` — incremental terminal key/escape/paste parsing.
- :mod:`leo.tui.terminal` — raw-mode terminal, bottom-region screen.
- :mod:`leo.tui.composer` — the multi-line input buffer.
- :mod:`leo.tui.history` — durable input history.
- :mod:`leo.tui.statusbar` — width-tiered status bar and busy ticker.
- :mod:`leo.tui.render` — transcript renderers (banner, boxes, tool rows).
- :mod:`leo.tui.completion` — completion popup and ghost text.
- :mod:`leo.tui.panels` — selectable modal panels.
- :mod:`leo.tui.approval` — the interactive approval panel.
- :mod:`leo.tui.pickers` — model picker, session switcher, palette, agents.
- :mod:`leo.tui.errors` — plain-language error mapping.
- :mod:`leo.tui.sessions` — recent-conversation listing and resume arming.
- :mod:`leo.tui.voice` — push-to-talk recording front end.

``leo.interfaces.tui`` owns the event loop and wires these together. Nothing
in this package imports the application: modules take plain data so they can
be unit-tested without an engine, a TTY or a model.
"""

from __future__ import annotations

__all__ = [
    "theme",
    "strings",
    "keys",
    "terminal",
    "composer",
    "history",
    "statusbar",
]

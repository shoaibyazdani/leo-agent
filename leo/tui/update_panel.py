"""The ``/update`` confirmation card for the interactive terminal UI.

The panel is a pure state machine over three keys (numbers, arrows, Enter/Esc).
It never runs the update itself: the REPL reads :meth:`UpdatePanel.submit`
and dispatches the real command, so a panel test needs no network, git or
update lock. The card is drawn with the same rounded layout as an approval,
which is the point - one visual language for "LEO is about to do something".
"""

from __future__ import annotations

from dataclasses import dataclass, field

from rich.text import Text

from .cards import Card
from .strings import t
from .theme import Theme


#: Action tokens returned by the panel.
APPLY = "apply"
CANCEL = "cancel"


def _choices() -> list[tuple[str, str]]:
    return [
        (APPLY, t("update.choice.apply")),
        (CANCEL, t("update.choice.cancel")),
    ]


@dataclass
class UpdatePanel:
    """One update confirmation.

    ``detail`` is optional context (for example the channel or target the
    check reported). It is plain cleaned text and is never interpreted.
    """

    selected: int = 0
    detail: str = ""
    choices: list[tuple[str, str]] = field(default_factory=_choices)

    def move(self, delta: int) -> None:
        """Move the highlighted choice, wrapping at either end."""
        if not self.choices:
            return
        try:
            step = int(delta)
        except (TypeError, ValueError):
            return
        if step:
            self.selected = (self.selected + step) % len(self.choices)

    def select_number(self, digit: int | str) -> str | None:
        """Choose a numbered row (1-based) and return its action."""
        try:
            number = int(str(digit).strip())
        except (TypeError, ValueError):
            return None
        if 1 <= number <= len(self.choices):
            self.selected = number - 1
            return self.submit()
        return None

    def submit(self) -> str:
        """The highlighted action (``apply`` or ``cancel``)."""
        if not self.choices:
            return CANCEL
        index = min(max(self.selected, 0), len(self.choices) - 1)
        return self.choices[index][0]

    def render(
        self,
        width: int,
        theme: Theme,
        *,
        height: int | None = None,
    ) -> list[Text]:
        try:
            width = int(width)
        except (TypeError, ValueError):
            width = 0
        if width <= 0:
            return []

        card = Card(width, theme).top()
        card.title(t("update.title"), glyph="⏷")
        card.blank()
        card.line(t("update.body"))
        if self.detail:
            card.line(self.detail, "muted")
        card.line(t("update.body_detail"), "muted")
        card.blank()
        for position, (_value, label) in enumerate(self.choices):
            card.choice(position + 1, label, selected=position == self.selected)
        card.blank()
        card.hint(t("update.hint"))
        card.bottom()

        rows = card.rows
        if height is not None:
            limit = max(3, int(height))
            if len(rows) > limit:
                rows = rows[: limit - 1] + [rows[-1]]
        return rows


__all__ = ["APPLY", "CANCEL", "UpdatePanel"]

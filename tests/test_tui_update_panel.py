"""Contract tests for the /update confirmation panel.

The panel is a pure state machine: these tests pin the default, the numbered
and arrow selection, and the rounded card layout without running an update.
"""

from __future__ import annotations

from leo.tui.strings import t
from leo.tui.theme import theme_for
from leo.tui.update_panel import APPLY, CANCEL, UpdatePanel


THEME = theme_for(None)


def rendered(panel: UpdatePanel, width: int = 60) -> str:
    return "\n".join(row.plain for row in panel.render(width, THEME))


def test_default_choice_is_apply() -> None:
    panel = UpdatePanel()
    assert panel.submit() == APPLY
    assert panel.selected == 0


def test_numbers_select_immediately() -> None:
    panel = UpdatePanel()
    assert panel.select_number(2) == CANCEL
    assert panel.selected == 1
    assert panel.select_number(1) == APPLY


def test_out_of_range_numbers_change_nothing() -> None:
    panel = UpdatePanel()
    for key in (0, 3, 9, "x"):
        assert panel.select_number(key) is None
    assert panel.selected == 0


def test_move_wraps_in_both_directions() -> None:
    panel = UpdatePanel()
    panel.move(-1)
    assert panel.submit() == CANCEL
    panel.move(1)
    assert panel.submit() == APPLY


def test_render_is_a_rounded_card_with_both_choices() -> None:
    rows = UpdatePanel().render(100, THEME)
    text = "\n".join(row.plain for row in rows)
    assert rows[0].plain.startswith("╭") and rows[0].plain.endswith("╮")
    assert rows[-1].plain.startswith("╰") and rows[-1].plain.endswith("╯")
    assert all(row.plain.startswith("│") and row.plain.endswith("│") for row in rows[1:-1])
    assert t("update.title") in text
    assert t("update.body") in text
    assert t("update.body_detail") in text
    assert "❯ [1]" in text
    assert "[2]" in text
    assert t("update.hint") in text


def test_render_rows_never_exceed_width() -> None:
    panel = UpdatePanel(detail="channel stable " * 20)
    for width in (1, 2, 20, 24, 40, 80):
        rows = panel.render(width, THEME)
        assert all(row.cell_len <= width for row in rows), width


def test_render_honours_a_height_cap_and_keeps_the_bottom_border() -> None:
    rows = UpdatePanel(detail="detail " * 80).render(40, THEME, height=8)
    assert len(rows) <= 8
    assert rows[-1].plain.startswith("╰")

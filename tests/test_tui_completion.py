"""Contract tests for the pure completion module.

Every test takes plain items and asserts plain results; the popup is painted
into Rich ``Text`` rows and checked for width, not for a terminal.
"""

from __future__ import annotations

import pytest
from rich.cells import cell_len

from leo.tui.completion import (
    CompletionItem,
    CompletionPopup,
    command_items,
    filter_items,
    ghost_suggestion,
    needs_popup,
    palette_items,
    placeholder_suffix,
    slash_items,
)
from leo.tui.strings import Strings
from leo.tui.theme import theme_for


CATALOG = [
    ("approve", "Approve a pending gate"),
    ("approvals", "List pending approvals"),
    ("agents", "List registered agents"),
    ("model", "Switch model"),
    ("skin", "Switch palette"),
]


def _items() -> list[CompletionItem]:
    return slash_items(CATALOG)


def _theme():
    return theme_for(None)


# --------------------------------------------------------------------------- #
# builders
# --------------------------------------------------------------------------- #
def test_slash_items_map_names_help_and_default_insert() -> None:
    items = slash_items([("/approve", "Approve a gate"), ("help", "Show help")])
    assert [item.name for item in items] == ["approve", "help"]
    assert items[0].description == "Approve a gate"
    assert items[0].insert is None
    assert items[0].insert_text == "/approve "
    assert items[0].display_name == "/approve"


def test_slash_items_skip_blank_names() -> None:
    assert slash_items([("", "nothing"), ("/", "")]) == []


def test_command_items_description_includes_args_hint() -> None:
    items = command_items(
        [{"name": "approve", "help": "Approve a gate", "args_hint": "<id> [once]",
          "category": "approval", "aliases": ["ok"], "available": True}]
    )
    assert items[0].description == "Approve a gate (<id> [once])"
    assert items[0].group == "approval"
    assert items[0].insert is None
    assert items[0].insert_text == "/approve "


def test_command_items_unavailable_sort_last_and_say_so() -> None:
    items = command_items(
        [
            {"name": "gone", "help": "Gone command", "args_hint": "",
             "category": "misc", "available": False,
             "unavailable_reason": "missing extension"},
            {"name": "alive", "help": "Alive command", "args_hint": "",
             "category": "misc", "available": True},
            {"name": "zebra", "help": "Later alphabetically", "available": True},
        ]
    )
    assert [item.name for item in items] == ["alive", "zebra", "gone"]
    assert "unavailable" in items[-1].description
    assert "missing extension" in items[-1].description


def test_palette_items_expose_insert_shape_and_args_hint() -> None:
    items = palette_items(
        [{"name": "model", "help": "Switch model", "args_hint": "[name]",
          "category": "model", "available": True}]
    )
    assert items[0].insert == "/model "
    assert "([name])" in items[0].description


# --------------------------------------------------------------------------- #
# filtering
# --------------------------------------------------------------------------- #
def test_filter_ap_shows_approve_and_approvals_with_descriptions() -> None:
    results = filter_items(_items(), "/ap")
    assert [item.name for item in results[:2]] == ["approvals", "approve"]
    assert all(item.description for item in results[:2])
    # A query without the slash is equivalent.
    assert [item.name for item in filter_items(_items(), "ap")] == [
        item.name for item in results
    ]


def test_filter_prefix_matches_beat_fuzzy_matches() -> None:
    items = [CompletionItem("map", "a map"), CompletionItem("apple", "a fruit")]
    results = filter_items(items, "ap")
    assert [item.name for item in results] == ["apple", "map"]


def test_filter_fuzzy_subsequence_orders_by_compactness() -> None:
    items = [
        CompletionItem("creator", "one"),
        CompletionItem("constructor", "two"),
    ]
    results = filter_items(items, "ctr")
    assert results[0].name == "constructor"
    assert {item.name for item in results} == {"creator", "constructor"}


def test_filter_falls_back_to_description_matches() -> None:
    items = [
        CompletionItem("skin", "Switch the palette"),
        CompletionItem("model", "Switch model"),
    ]
    results = filter_items(items, "palette")
    assert [item.name for item in results] == ["skin"]


def test_filter_is_case_insensitive_and_accepts_slash() -> None:
    assert [item.name for item in filter_items(_items(), "/AP")] == [
        "approvals", "approve"
    ]


def test_filter_empty_query_respects_limit_and_dedupes() -> None:
    items = [
        CompletionItem("one"),
        CompletionItem("one", "duplicate name"),
        CompletionItem("two"),
        CompletionItem("three"),
    ]
    assert [item.name for item in filter_items(items, "")] == ["one", "two", "three"]
    assert [item.name for item in filter_items(items, "", limit=2)] == ["one", "two"]
    assert filter_items(items, "", limit=0) == []


def test_filter_empty_result_and_casefold_duplicates() -> None:
    assert filter_items(_items(), "zzz") == []
    items = [CompletionItem("Model", "first"), CompletionItem("model", "second")]
    assert [item.description for item in filter_items(items, "mod")] == ["first"]


# --------------------------------------------------------------------------- #
# popup navigation
# --------------------------------------------------------------------------- #
def test_popup_open_sets_full_catalog_and_visible() -> None:
    popup = CompletionPopup()
    popup.open(_items())
    assert popup.visible is True
    assert popup.query == ""
    assert len(popup.items) == len(CATALOG)
    assert popup.selected == 0
    assert popup.current() == popup.items[0]


def test_popup_move_wraps_both_ways() -> None:
    popup = CompletionPopup()
    popup.open(_items())
    popup.move(-1)
    assert popup.selected == len(popup.items) - 1
    popup.move(1)
    assert popup.selected == 0
    popup.move(2)
    assert popup.selected == 2
    popup.move(len(popup.items))
    assert popup.selected == 2


def test_popup_move_without_items_is_a_noop() -> None:
    popup = CompletionPopup()
    popup.open([])
    popup.move(3)
    assert popup.selected == 0
    assert popup.current() is None


def test_popup_accept_inserts_and_hides() -> None:
    popup = CompletionPopup()
    popup.open([CompletionItem("approve"), CompletionItem("custom", insert="X ")])
    assert popup.accept() == "/approve "
    assert popup.visible is False
    popup.open([CompletionItem("custom", insert="X ")])
    assert popup.accept() == "X "
    assert popup.visible is False


def test_popup_accept_without_a_current_item_returns_none() -> None:
    popup = CompletionPopup()
    popup.open([])
    assert popup.accept() is None
    assert popup.visible is False


def test_popup_close_hides_and_render_is_empty() -> None:
    popup = CompletionPopup()
    popup.open(_items())
    popup.close()
    assert popup.visible is False
    assert popup.render(40, _theme()) == []
    assert popup.row_count == 0


def test_popup_filter_reduces_results_and_resets_selection() -> None:
    popup = CompletionPopup()
    popup.open(_items())
    popup.move(3)
    popup.filter("ap")
    assert [item.name for item in popup.items] == ["approvals", "approve"]
    assert popup.selected == 0
    assert popup.query == "ap"


def test_popup_filter_keeps_the_full_catalog_for_scrolling() -> None:
    items = [CompletionItem(f"command{index:02d}") for index in range(40)]
    popup = CompletionPopup(max_rows=5)
    popup.open(items)
    popup.filter("")
    assert len(popup.items) == 40
    assert popup.row_count == 5


def test_popup_row_count_tracks_visibility_and_results() -> None:
    popup = CompletionPopup(max_rows=3)
    assert popup.row_count == 0
    popup.open(_items())
    assert popup.row_count == 3
    popup.filter("zzz")
    assert popup.row_count == 1
    popup.close()
    assert popup.row_count == 0


# --------------------------------------------------------------------------- #
# popup rendering
# --------------------------------------------------------------------------- #
def test_popup_renders_one_no_matches_line() -> None:
    popup = CompletionPopup()
    popup.open([])
    rows = popup.render(40, _theme())
    assert len(rows) == 1
    assert "no matching" in rows[0].plain
    assert rows[0].cell_len <= 40


def test_popup_no_matches_uses_the_string_catalog() -> None:
    popup = CompletionPopup()
    popup.open([])
    rows = popup.render(40, _theme(), strings=Strings({"completion.no_matches": "nothing"}))
    assert "nothing" in rows[0].plain


def test_popup_selected_row_uses_selection_colours() -> None:
    theme = _theme()
    popup = CompletionPopup()
    popup.open(_items())
    rows = popup.render(60, theme)
    selection = theme.style_on("selectionFg", "selectionBg")
    assert rows[0].style == selection
    assert rows[1].style != selection
    assert "approve" in rows[0].plain
    assert "Approve a pending gate" in rows[0].plain


def test_popup_window_scrolls_to_the_selection() -> None:
    items = [CompletionItem(f"cmd{index}", f"help {index}") for index in range(10)]
    popup = CompletionPopup(max_rows=3)
    popup.open(items)
    popup.move(9)
    rows = popup.render(60, _theme())
    assert len(rows) == 3
    assert popup.current().name == "cmd9"
    assert "cmd9" in rows[-1].plain
    assert "cmd0" not in "".join(row.plain for row in rows)


def test_popup_descriptions_truncate_before_the_name() -> None:
    popup = CompletionPopup()
    popup.open([CompletionItem("approve", "x" * 200)])
    rows = popup.render(32, _theme())
    text = rows[0].plain
    assert text.startswith("/approve")
    assert "…" in text
    assert "xxxx" in text
    assert rows[0].cell_len <= 32


@pytest.mark.parametrize("width", [10, 18, 30, 64])
def test_popup_rows_never_exceed_width_or_row_count(width: int) -> None:
    items = [
        CompletionItem("approve", "a very long description " * 20),
        CompletionItem("x" * 120, "another description " * 20),
        CompletionItem("ok"),
    ]
    popup = CompletionPopup(max_rows=2)
    popup.open(items)
    popup.move(1)
    rows = popup.render(width, _theme())
    assert len(rows) <= 2
    for row in rows:
        assert row.cell_len <= width, (width, row.cell_len, row.plain)
        assert len(row.plain) <= width


def test_popup_selected_highlight_spans_the_whole_width() -> None:
    popup = CompletionPopup()
    popup.open([CompletionItem("ok", "short")])
    rows = popup.render(30, _theme())
    assert rows[0].cell_len == 30


# --------------------------------------------------------------------------- #
# ghost text and gating
# --------------------------------------------------------------------------- #
def test_ghost_suggestion_completes_a_unique_prefix() -> None:
    items = [CompletionItem("approve", "Approve a gate")]
    # "/ap" + "prove" completes "/approve" exactly.
    assert ghost_suggestion("/ap", items) == "prove"
    assert ghost_suggestion("/AP", items) == "prove"


def test_ghost_suggestion_is_empty_for_exact_ambiguous_or_later_words() -> None:
    items = [CompletionItem("approve"), CompletionItem("approvals")]
    assert ghost_suggestion("/approve", items) == ""
    assert ghost_suggestion("/ap", items) == ""          # ambiguous
    assert ghost_suggestion("/ap ", items) == ""         # not the first word
    assert ghost_suggestion("ask /ap", items) == ""      # later word
    assert ghost_suggestion("ap", items) == ""           # no slash
    assert ghost_suggestion("/zz", items) == ""          # no candidate


def test_needs_popup_only_for_a_slash_first_word_with_enough_chars() -> None:
    assert needs_popup("/") is False
    assert needs_popup("/a") is True
    assert needs_popup("/ap") is True
    assert needs_popup("hello") is False
    assert needs_popup("/ap dick") is False
    assert needs_popup("/a", min_chars=2) is False
    assert needs_popup("/ap", min_chars=2) is True
    assert needs_popup("/", min_chars=0) is True


def test_placeholder_suffix_is_empty_for_typed_text() -> None:
    assert placeholder_suffix("hello") == ""
    assert placeholder_suffix(" ") == ""
    assert placeholder_suffix("") == " "


def test_ghost_never_returns_the_typed_part() -> None:
    items = [CompletionItem("model", "Switch model")]
    ghost = ghost_suggestion("/mod", items)
    assert ghost == "el"
    assert "/mod" + ghost == "/model"

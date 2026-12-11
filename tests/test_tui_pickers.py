"""Contract tests for the pure panel/picker models (R19-R32).

No tty, no engine, no I/O: every test feeds plain data and asserts the rows
the REPL would paint. Width bounds are checked on every rendered row because
an over-wide row wraps and corrupts the bottom region of the screen.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rich.text import Text

from leo.config import ModelProviderConfig, Settings
from leo.tui.pickers import (
    DraftStash,
    ModelChoice,
    ModelPicker,
    PanelItem,
    QueueEditor,
    SelectPanel,
    SessionOption,
    agent_items,
    effort_options,
    goal_lines,
    model_options,
    provider_options,
    session_items,
    todo_lines,
)
from leo.tui.strings import Strings, t
from leo.tui.theme import theme_for

THEME = theme_for(None)
KEY_ENV = "LEO_TEST_PICKER_KEY"
OFF_ENV = "LEO_TEST_PICKER_OFF_KEY"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(KEY_ENV, raising=False)
    monkeypatch.delenv(OFF_ENV, raising=False)


def _settings() -> Settings:
    settings = Settings()
    settings.models.providers = {
        "alpha": ModelProviderConfig(model="alpha-1"),
        "beta": ModelProviderConfig(model="beta-1", api_key_env=KEY_ENV),
        "gamma": ModelProviderConfig(
            model="gamma-2", reasoning_efforts=["low", "high"]
        ),
        "off": ModelProviderConfig(model="off-1", enabled=False),
    }
    settings.models.default = "alpha"
    return settings


def _assert_bounds(rows: list[Text], width: int) -> None:
    for row in rows:
        assert row.cell_len <= width, (row.plain, row.cell_len, width)


def _items(count: int) -> list[PanelItem]:
    return [PanelItem(key=str(index), label=f"item {index}") for index in range(count)]


# --------------------------------------------------------------------------- #
# SelectPanel
# --------------------------------------------------------------------------- #
def test_panel_starts_on_first_enabled_item() -> None:
    panel = SelectPanel("Pick", _items(3))
    assert panel.current() is not None
    assert panel.current().key == "0"
    assert panel.selected == 0


def test_panel_filter_matches_label_and_description() -> None:
    panel = SelectPanel(
        "Pick",
        [
            PanelItem("a", "apple", "crunchy fruit"),
            PanelItem("b", "banana", "yellow"),
            PanelItem("c", "cherry", "red"),
        ],
    )
    panel.set_query("yellow")
    assert [item.key for item in panel.visible_items()] == ["b"]
    panel.set_query("APP")
    assert [item.key for item in panel.visible_items()] == ["a"]
    panel.set_query("zzz")
    assert panel.current() is None


def test_panel_append_backspace_and_selection_stays_in_range() -> None:
    panel = SelectPanel("Pick", _items(5))
    panel.move(4)
    assert panel.selected == 4
    panel.append_filter("item 3")
    assert panel.selected == 0
    assert panel.current().label == "item 3"
    panel.backspace_filter()
    panel.backspace_filter()
    assert panel.query == "item"
    assert len(panel.visible_items()) == 5
    assert 0 <= panel.selected < 5


def test_panel_move_wraps_and_skips_disabled_rows() -> None:
    panel = SelectPanel(
        "Pick",
        [
            PanelItem("a", "a"),
            PanelItem("b", "b", disabled=True),
            PanelItem("c", "c"),
        ],
    )
    assert panel.selected == 0
    panel.move(1)
    assert panel.current().key == "c"  # skips the disabled row
    panel.move(1)
    assert panel.current().key == "a"  # wraps
    panel.move(-1)
    assert panel.current().key == "c"


def test_panel_set_items_resets_and_clamps() -> None:
    panel = SelectPanel("Pick", _items(10))
    panel.move(5)
    panel.set_items(_items(2))
    assert panel.selected == 0
    assert panel.current().key == "0"
    panel.set_items([])
    assert panel.current() is None


def test_panel_render_has_title_footer_query_and_empty_state() -> None:
    panel = SelectPanel("Title")
    rows = panel.render(40, 10, THEME, footer="hint")
    assert rows[0].plain.startswith("Title")
    assert rows[1].plain == "hint"
    assert rows[2].plain == t("panel.select.empty")
    panel.set_items(_items(1))
    panel.set_query("item")
    rows = panel.render(40, 10, THEME, footer="hint")
    assert rows[1].plain == "hint"
    assert "item" in rows[2].plain  # query line
    assert "item 0" in rows[3].plain


def test_panel_render_scrolls_window_to_the_selection() -> None:
    panel = SelectPanel("Pick", _items(20), page_size=3)
    for _ in range(7):
        panel.move(1)
    assert panel.current().key == "7"
    rows = panel.render(40, 20, THEME)
    labels = [row.plain for row in rows[1:]]
    assert any("item 7" in label for label in labels)
    assert "item 0" not in " ".join(labels)
    assert len(rows) == 4  # title + 3 rows


def test_panel_rows_never_exceed_width() -> None:
    panel = SelectPanel(
        "A very long panel title that must be clipped",
        [
            PanelItem(
                "a",
                "label " * 30,
                description="description " * 30,
                meta="meta " * 30,
            ),
            PanelItem("b", "short", disabled=True),
        ],
        page_size=10,
    )
    panel.set_query("x" * 100)
    for width in (8, 20, 40, 80):
        _assert_bounds(panel.render(width, 10, THEME, footer="footer " * 20), width)


def test_panel_selection_uses_the_shared_selection_style() -> None:
    panel = SelectPanel("Pick", _items(2))
    rows = panel.render(30, 10, THEME)
    selected = rows[1]
    styles = [span.style or "" for span in selected.spans]
    assert any("on #0e7490" in style for style in styles)
    assert selected.cell_len == 30  # padded to a solid bar


# --------------------------------------------------------------------------- #
# options
# --------------------------------------------------------------------------- #
def test_provider_options_mark_configured_and_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(KEY_ENV, "present")
    options = {option.name: option for option in provider_options(_settings())}
    assert options["alpha"].configured is True
    assert options["alpha"].current is True
    assert options["beta"].configured is True
    assert options["beta"].current is False
    assert options["gamma"].current is False


def test_provider_options_treat_missing_key_and_disabled_as_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = {option.name: option for option in provider_options(_settings())}
    assert options["beta"].configured is False  # env var absent
    monkeypatch.setenv(OFF_ENV, "present")
    monkeypatch.setenv(KEY_ENV, "present")
    settings = _settings()
    settings.models.providers["off"] = ModelProviderConfig(
        model="off-1", enabled=False, api_key_env=OFF_ENV
    )
    options = {option.name: option for option in provider_options(settings)}
    assert options["off"].configured is False
    assert options["off"].model == "off-1"


def test_model_options_and_unknown_provider() -> None:
    options = model_options(_settings(), "alpha")
    assert [(option.provider, option.model, option.current) for option in options] == [
        ("alpha", "alpha-1", True)
    ]
    assert model_options(_settings(), "missing") == []
    empty = _settings()
    empty.models.providers["alpha"] = ModelProviderConfig(model="")
    assert model_options(empty, "alpha") == []


def test_effort_options_full_ladder_and_provider_clamp() -> None:
    from leo.models.reasoning import EFFORT_LADDER

    assert effort_options(_settings()) == list(EFFORT_LADDER)
    assert effort_options(_settings(), "gamma") == ["low", "high"]
    assert effort_options(_settings(), "alpha") == list(EFFORT_LADDER)
    assert effort_options(_settings(), "missing") == list(EFFORT_LADDER)


# --------------------------------------------------------------------------- #
# ModelPicker
# --------------------------------------------------------------------------- #
def _picker() -> ModelPicker:
    return ModelPicker(_settings())


def test_picker_provider_model_effort_transition() -> None:
    picker = _picker()
    assert picker.stage == "provider"
    assert picker.enter() is None
    assert picker.stage == "model"
    assert picker.pending_provider == "alpha"
    assert picker.enter() is None
    assert picker.stage == "effort"
    assert picker.pending_model == "alpha-1"
    choice = picker.enter()
    assert isinstance(choice, ModelChoice)
    assert choice.provider == "alpha"
    assert choice.model == "alpha-1"
    assert choice.effort == "none"
    assert choice.scope == "session"
    assert choice.activate_provider is False


def _selected_provider(picker: ModelPicker) -> str:
    rows = provider_options(picker.settings)
    return rows[picker.selected].name


def test_picker_unconfigured_provider_needs_a_key() -> None:
    picker = _picker()
    picker.move(1)  # beta, whose key env is unset
    assert _selected_provider(picker) == "beta"
    assert picker.enter() == "need_key"
    assert picker.stage == "provider"


def test_picker_activate_provider_flags_and_never_leaks_the_secret() -> None:
    picker = _picker()
    pasted = "placeholder-key-value"
    choice = picker.activate_provider("beta", pasted)
    assert isinstance(choice, ModelChoice)
    assert choice.activate_provider is True
    assert choice.provider == "beta"
    assert choice.model == "beta-1"
    assert pasted not in repr(choice)
    # No stage renders the pasted key.
    for width in (20, 40):
        for stage in ("provider", "model", "effort"):
            picker.stage = stage
            rendered = "\n".join(row.plain for row in picker.render(width, 20, THEME))
            assert pasted not in rendered
    assert picker.activate_provider("unknown", pasted) is None


def test_picker_scope_toggle() -> None:
    picker = _picker()
    assert picker.scope == "session"
    assert picker.toggle_scope() == "global"
    assert picker.scope == "global"
    assert picker.toggle_scope() == "session"


def test_picker_type_filter_and_backspace() -> None:
    picker = _picker()
    picker.type_filter("bet")
    assert picker._filtered()[0].name == "beta"
    picker.backspace_filter()
    assert [row.name for row in picker._filtered()] == ["beta"]  # "be"
    picker.backspace_filter()
    picker.backspace_filter()
    assert picker.filter == ""
    assert len(picker._filtered()) == 4
    picker.type_filter("zzz")
    assert picker._filtered() == []
    assert picker.enter() is None
    for _ in range(3):
        picker.backspace_filter()
    assert picker.filter == ""


def test_picker_back_steps_stages() -> None:
    picker = _picker()
    picker.enter()          # -> model
    picker.enter()          # -> effort
    picker.back()
    assert picker.stage == "model"
    picker.back()
    assert picker.stage == "provider"
    picker.back()           # caller closes; state is untouched
    assert picker.stage == "provider"


def test_picker_render_marks_current_and_prompts_for_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    picker = _picker()
    text = "\n".join(row.plain for row in picker.render(60, 20, THEME))
    assert t("panel.model.providers") in text
    assert t("panel.model.scope_session") in text
    assert t("panel.model.current") in text

    picker.move(1)
    assert _selected_provider(picker) == "beta"
    text = "\n".join(row.plain for row in picker.render(60, 20, THEME))
    assert t("panel.model.paste_key", provider="beta") in text
    assert t("panel.model.unavailable") in text

    monkeypatch.setenv(KEY_ENV, "present")
    text = "\n".join(row.plain for row in picker.render(60, 20, THEME))
    assert t("panel.model.paste_key", provider="beta") not in text


def test_picker_rows_never_exceed_width() -> None:
    settings = _settings()
    settings.models.providers = {
        "provider-with-a-very-long-slot-name-" * 2: ModelProviderConfig(
            model="model-name-" * 10, api_key_env=KEY_ENV
        )
    }
    picker = ModelPicker(settings)
    for stage in ("provider", "model", "effort"):
        picker.stage = stage
        picker.pending_provider = next(iter(settings.models.providers))
        picker.pending_model = "model"
        for width in (10, 24, 48):
            _assert_bounds(picker.render(width, 20, THEME), width)


def test_model_choice_defaults() -> None:
    choice = ModelChoice(provider="p", model="m")
    assert choice.effort is None
    assert choice.scope == "session"
    assert choice.activate_provider is False


# --------------------------------------------------------------------------- #
# sessions / agents
# --------------------------------------------------------------------------- #
def test_session_items_from_dicts() -> None:
    items = session_items(
        [
            {
                "id": "c1",
                "subject": "Fix the build",
                "preview": "the tests fail",
                "message_count": 4,
                "updated_at": "2026-01-02",
            },
            {"id": "c2", "preview": "", "message_count": 0},
        ]
    )
    assert items[0] == PanelItem(
        key="c1",
        label="Fix the build",
        description="the tests fail",
        meta="4 · 2026-01-02",
    )
    assert items[1].label == "c2"  # empty title falls back to the id
    assert items[1].meta == "0"


def test_session_items_from_objects_and_session_option() -> None:
    option = SessionOption(
        id="c9", title="Title", preview="p", messages=3, when="now"
    )
    items = session_items([option])
    assert items[0].key == "c9"
    assert items[0].label == "Title"
    assert items[0].description == "p"
    assert items[0].meta == "3 · now"


def test_agent_items_from_live_activity_rows() -> None:
    items = agent_items(
        [
            {
                "agent_id": "agent-1",
                "role": "reviewer",
                "status": "recent",
                "prompt_excerpt": "check the diff",
            },
            {
                "agent_id": "agent-2",
                "role": "",
                "status": "idle",
                "prompt_excerpt": "",
                "findings": ["one", "two"],
            },
        ]
    )
    assert items[0].label == "reviewer"
    assert items[0].description == "agent-1 · check the diff"
    assert items[0].meta == "recent"
    assert items[0].disabled is False
    assert items[1].label == "two"  # last finding is the current item
    assert items[1].description == "agent-2 · two"


# --------------------------------------------------------------------------- #
# goals / todos
# --------------------------------------------------------------------------- #
def test_goal_lines_progress_plus_objective_bounded_to_three() -> None:
    goal = SimpleNamespace(
        status="active",
        continuation_count=1,
        max_continuations=3,
        text="first\nsecond\nthird\nfourth",
    )
    rows = goal_lines(goal)
    assert len(rows) == 3
    assert rows[0].plain == "1/3 turns · active"
    assert [row.plain for row in rows[1:]] == ["first", "second"]


def test_goal_lines_accepts_a_strings_catalog_and_empty_goal() -> None:
    assert goal_lines(None)[0].plain == t("panel.goals.empty")
    catalog = Strings({"panel.goals.progress": "G {used}/{limit} {status}"})
    goal = SimpleNamespace(status="paused", continuation_count=2,
                           max_continuations=5, text="objective")
    rows = goal_lines(goal, catalog)
    assert rows[0].plain == "G 2/5 paused"
    assert rows[1].plain == "objective"
    # A status enum value works too.
    enum_status = SimpleNamespace(value="completed")
    rows = goal_lines(
        SimpleNamespace(status=enum_status, continuation_count=0,
                        max_continuations=3, text="done")
    )
    assert rows[0].plain.endswith("completed")


def test_todo_lines_marks_done_and_pending() -> None:
    plan = [
        {"text": "write tests", "status": "done"},
        {"step": "run tests", "status": "pending"},
        "ship it",
        {"text": "already", "done": True},
    ]
    rows = todo_lines(plan, THEME)
    assert [row.plain for row in rows] == [
        t("panel.todos.item", mark="x", text="write tests"),
        t("panel.todos.item", mark=" ", text="run tests"),
        t("panel.todos.item", mark=" ", text="ship it"),
        t("panel.todos.item", mark="x", text="already"),
    ]


def test_todo_lines_empty_plan() -> None:
    rows = todo_lines([], THEME)
    assert len(rows) == 1
    assert rows[0].plain == t("panel.todos.empty")


# --------------------------------------------------------------------------- #
# QueueEditor
# --------------------------------------------------------------------------- #
def test_queue_add_move_and_edit_roundtrip() -> None:
    queue = QueueEditor()
    queue.add("first")
    queue.add("second")
    queue.add("   ")  # refused
    assert queue.messages == ["first", "second"]
    queue.move(1)
    assert queue.selected == 1
    assert queue.begin_edit() == "second"
    queue.update_edit("second edited")
    queue.submit_edit()
    assert queue.editing is None
    assert queue.messages[1] == "second edited"


def test_queue_cancel_keeps_the_original() -> None:
    queue = QueueEditor(["one"])
    assert queue.begin_edit() == "one"
    queue.update_edit("changed")
    queue.cancel_edit()
    assert queue.editing is None
    assert queue.messages == ["one"]


def test_queue_dequeue_removes_the_selection_and_handles_empty() -> None:
    queue = QueueEditor(["a", "b"])
    queue.move(1)
    assert queue.dequeue() == "b"
    assert queue.messages == ["a"]
    assert queue.dequeue() == "a"
    assert queue.messages == []
    assert queue.dequeue() is None
    assert queue.begin_edit() is None


def test_queue_render_bounds_and_selection() -> None:
    queue = QueueEditor(["short", "long message " * 20])
    wide = queue.render(60, THEME)
    assert wide[0].plain == t("panel.queue.title")
    assert wide[1].plain == t("panel.queue.hint")
    rows = queue.render(18, THEME)
    _assert_bounds(rows, 18)
    assert any("on #0e7490" in (span.style or "") for span in rows[2].spans)


# --------------------------------------------------------------------------- #
# DraftStash
# --------------------------------------------------------------------------- #
def test_draft_stash_refuses_blank_and_duplicate_drafts() -> None:
    stash = DraftStash()
    assert stash.add("idea") is True
    assert stash.add("   ") is False
    assert stash.add("idea") is False
    assert stash.add("other") is True
    assert stash.drafts == ["idea", "other"]
    assert stash.current() == "idea"


def test_draft_stash_take_and_delete() -> None:
    stash = DraftStash(["a", "b"])
    stash.move(1)
    assert stash.take() == "b"
    assert stash.drafts == ["a"]
    assert stash.take() == "a"
    assert stash.drafts == []
    assert stash.current() is None
    assert stash.delete() is None


def test_draft_stash_render_bounds_and_empty_state() -> None:
    stash = DraftStash()
    wide = stash.render(60, THEME)
    assert wide[0].plain == t("panel.drafts.title")
    assert wide[1].plain == t("panel.drafts.empty")
    _assert_bounds(stash.render(14, THEME), 14)

    stash.add("a very long draft that will not fit")
    stash.add("second")
    rows = stash.render(14, THEME)
    _assert_bounds(rows, 14)
    assert any("on #0e7490" in (span.style or "") for span in rows[1].spans)

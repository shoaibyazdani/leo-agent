"""Contract tests for the pure TUI foundation modules.

These run without a tty: every module under test takes plain data. The three
things pinned here are the ones that break interactively and are painful to
debug there — escape-sequence chunking, multi-line editing, and status-bar
width tiers.
"""

from __future__ import annotations

import io

import pytest
from rich.console import Console
from rich.text import Text

from leo.config import Settings
from leo.tui.composer import Composer
from leo.tui.history import HistoryStore
from leo.tui.keys import Key, KeyParser, decode_modifier, key
from leo.tui.statusbar import (
    StatusData,
    compose_status,
    context_bar,
    context_token,
    format_elapsed,
    format_tokens,
)
from leo.tui.strings import PLACEHOLDERS, STRINGS, Strings, placeholder_for_launch, t
from leo.tui.terminal import LineScreen, Screen, Size, Terminal
from leo.tui.theme import (
    REQUIRED_TOKENS,
    SKINS,
    TOKENS,
    Theme,
    ansi_foreground,
    resolve_skin,
    theme_for,
)


# --------------------------------------------------------------------------- #
# theme
# --------------------------------------------------------------------------- #
def test_every_shipped_skin_defines_every_token() -> None:
    for skin in SKINS.values():
        assert set(skin.styles) == set(TOKENS), skin.name
        assert set(REQUIRED_TOKENS) <= set(skin.styles), skin.name


def test_unknown_skin_falls_back_to_the_default_identity() -> None:
    assert resolve_skin("nope").name == "leo"
    assert resolve_skin(None).name == "leo"
    assert resolve_skin("MONO").name == "mono"


def test_theme_resolves_from_settings_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings()
    settings.display.skin = "mono"
    assert theme_for(settings).name == "mono"
    monkeypatch.setenv("LEO_TUI_SKIN", "contrast")
    plain = Settings()
    plain.display.skin = ""
    assert theme_for(plain).name == "contrast"


def test_theme_style_builds_rich_fragments() -> None:
    theme = Theme(resolve_skin("leo"))
    assert "#22d3ee" in theme.style("primary")
    assert theme.style("primary", bold=True).startswith("bold ")
    assert "on #083344" in theme.style_on("statusFg", "statusBg")
    assert ansi_foreground(theme) == "\x1b[38;2;34;211;238m"


# --------------------------------------------------------------------------- #
# strings
# --------------------------------------------------------------------------- #
def test_catalog_formats_and_survives_bad_placeholders() -> None:
    assert t("tool.ok", name="read", duration="1.0s") == "✓ read — 1.0s"
    assert t("does.not.exist") == "does.not.exist"
    # Missing kwarg must not raise inside a turn.
    assert t("banner.counts", tools=1) == STRINGS["banner.counts"]
    assert "banner.title" in STRINGS


def test_strings_only_language_is_indirect() -> None:
    catalog = Strings({"banner.title": "chat"})
    assert catalog("banner.title") == "chat"
    assert catalog("missing") == "missing"


def test_placeholder_rotation_is_seeded() -> None:
    assert placeholder_for_launch(1) == placeholder_for_launch(1)
    assert placeholder_for_launch(1) in PLACEHOLDERS
    assert len(set(placeholder_for_launch(seed) for seed in range(50))) > 1


# --------------------------------------------------------------------------- #
# keys
# --------------------------------------------------------------------------- #
def _names(events: list[Key]) -> list[str]:
    return [event.name or event.text for event in events]


def test_parser_handles_plain_text_controls_and_arrows() -> None:
    parser = KeyParser()
    assert [event.text for event in parser.feed(b"hi")] == ["h", "i"]
    assert _names(parser.feed(b"\r")) == ["enter"]
    assert _names(parser.feed(b"\x7f")) == ["backspace"]
    assert _names(parser.feed(b"\x01")) == ["a"]
    assert parser.feed(b"\x01")[0].ctrl is True
    assert _names(parser.feed(b"\x1b[A")) == ["up"]
    assert _names(parser.feed(b"\x1b[3~")) == ["delete"]
    assert _names(parser.feed(b"\x1b[5~")) == ["pgup"]


def test_shift_enter_arrives_in_both_common_encodings() -> None:
    assert _names(KeyParser().feed(b"\x1b[13;2u")) == ["enter"]
    event = KeyParser().feed(b"\x1b[13;2u")[0]
    assert event.shift is True and not event.ctrl
    # xterm modifyOtherKeys
    other = KeyParser().feed(b"\x1b[27;2;13~")[0]
    assert other.is_key("enter") and other.shift is True
    # ctrl+enter
    ctrl = KeyParser().feed(b"\x1b[27;5;13~")[0]
    assert ctrl.is_key("enter") and ctrl.ctrl is True


def test_escape_sequences_split_across_reads_are_held_until_complete() -> None:
    parser = KeyParser()
    assert parser.feed(b"\x1b[") == []
    assert parser.feed(b"1;5") == []
    events = parser.feed(b"C")
    assert events[0].is_key("right") and events[0].ctrl is True


def test_multibyte_character_split_across_reads() -> None:
    parser = KeyParser()
    payload = "é".encode()
    assert parser.feed(payload[:1]) == []
    assert parser.feed(payload[1:])[0].text == "é"


def test_lone_escape_resolves_on_flush() -> None:
    parser = KeyParser()
    assert parser.feed(b"\x1b") == []
    assert parser.flush()[0].is_key("esc")
    assert parser.flush() == []


def test_bracketed_paste_survives_chunk_boundaries() -> None:
    parser = KeyParser()
    assert parser.feed(b"\x1b[200~line one\nli") == []
    events = parser.feed(b"ne two\x1b[20")
    assert events == []
    events = parser.feed(b"1~")
    assert len(events) == 1 and events[0].kind == "paste"
    assert events[0].text == "line one\nline two"


def test_alt_character_and_function_keys() -> None:
    parser = KeyParser()
    assert parser.feed(b"\x1bb")[0].text == "b"
    assert parser.feed(b"\x1bb")[0].alt is True
    assert _names(parser.feed(b"\x1bOP")) == ["f1"]
    assert _names(parser.feed(b"\x1b[Z")) == ["tab"]
    assert KeyParser().feed(b"\x1b[Z")[0].shift is True


def test_modifier_decoding() -> None:
    assert decode_modifier(1) == (False, False, False)
    assert decode_modifier(2) == (True, False, False)
    assert decode_modifier(5) == (False, False, True)
    assert decode_modifier(6) == (True, False, True)


# --------------------------------------------------------------------------- #
# composer
# --------------------------------------------------------------------------- #
def test_composer_multiline_editing_and_submit() -> None:
    composer = Composer()
    composer.insert("one")
    composer.newline()
    composer.insert("two")
    composer.newline()
    composer.insert("three")
    assert composer.line_count == 3
    assert composer.row() == 2
    composer.home()
    assert composer.row() == 2 and composer.text[composer.cursor:] == "three"
    composer.move_left()
    # Left from the start of the last line lands on the preceding newline.
    assert composer.text[composer.cursor] == "\n"
    assert composer.submitted_text() == "one\ntwo\nthree"


def test_composer_vertical_movement_then_history() -> None:
    composer = Composer(history=["older", "newer"])
    composer.insert("draft")
    composer.home()
    assert composer.up() is False          # first row -> history
    assert composer.text == "newer"
    composer.up()
    assert composer.text == "older"
    composer.down()
    assert composer.text == "newer"
    composer.down()
    assert composer.text == "draft"
    assert composer.cursor == len("draft")


def test_composer_backslash_continuation() -> None:
    composer = Composer()
    composer.insert("first \\")
    assert composer.add_continuation() is True
    assert composer.text == "first \n"
    composer.insert("second")
    assert composer.submitted_text() == "first \nsecond"


def test_composer_word_movement_and_kills() -> None:
    composer = Composer()
    composer.insert("alpha beta gamma")
    composer.home()
    composer.move_word_right()
    assert composer.text[composer.cursor:].lstrip().startswith("beta")
    composer.kill_to_end()
    assert composer.text == "alpha"
    composer.end()
    composer.insert("delta")
    composer.kill_to_start()
    assert composer.text == ""


def test_composer_paste_collapse_and_expand() -> None:
    composer = Composer(paste_collapse_lines=4)
    composer.insert_paste("\n".join(f"line {i}" for i in range(50)))
    assert composer.pastes
    assert composer.display_text().startswith("📎 pasted 50 lines")
    assert "line 49" not in composer.display_text()
    # Arrows and backspace treat the chip atomically.
    composer.move_left()
    assert composer.cursor == 0
    composer.move_right()
    assert composer.cursor == len(composer.text)
    assert composer.submitted_text().count("\n") == 49
    # Expand that same chip back into editable text.
    assert composer.expand_paste_at_cursor() is True
    assert "line 49" in composer.text


def test_short_paste_is_inserted_verbatim() -> None:
    composer = Composer(paste_collapse_lines=10)
    composer.insert_paste("a\nb\nc")
    assert composer.pastes == {}
    assert composer.text == "a\nb\nc"


def test_composer_strips_marker_forging_controls() -> None:
    composer = Composer()
    composer.insert("\x00P9\x00evil\x07")
    assert "\x00" not in composer.text
    assert composer.text == "P9evil"


# --------------------------------------------------------------------------- #
# history
# --------------------------------------------------------------------------- #
def test_history_roundtrips_multiline_and_dedupes(tmp_path) -> None:
    path = tmp_path / "history"
    store = HistoryStore(path, limit=3)
    assert store.append("hello") is True
    assert store.append("hello") is False
    assert store.append("line one\nline two") is True
    store.append("three")
    store.append("four")  # limit 3 drops "hello"
    again = HistoryStore(path, limit=3)
    assert again.entries == ["line one\nline two", "three", "four"]
    assert path.stat().st_mode & 0o777 == 0o600


def test_history_survives_corrupt_lines(tmp_path) -> None:
    path = tmp_path / "history"
    path.write_text('"good"\nnot json\n\n"also good"\n', encoding="utf-8")
    assert HistoryStore(path).entries == ["good", "also good"]


def test_history_path_honours_config_and_env(tmp_path, monkeypatch) -> None:
    from leo.tui.history import history_path

    settings = Settings()
    settings.display.history_file = str(tmp_path / "custom")
    assert history_path(settings) == tmp_path / "custom"
    monkeypatch.setenv("LEO_TUI_HISTORY", str(tmp_path / "env"))
    settings.display.history_file = ""
    assert history_path(settings) == tmp_path / "env"


# --------------------------------------------------------------------------- #
# status bar
# --------------------------------------------------------------------------- #
def test_context_bar_and_colour_thresholds() -> None:
    assert context_bar(0) == "[░░░░░░░░░░] 0%"
    assert context_bar(42) == "[████░░░░░░] 42%"
    assert context_bar(100) == "[██████████] 100%"
    assert context_bar(150) == "[██████████] 100%"
    assert context_token(10) == "contextGood"
    assert context_token(60) == "contextWarn"
    assert context_token(85) == "contextBad"
    assert context_token(99) == "contextCritical"


def test_elapsed_and_token_formatting() -> None:
    assert format_elapsed(9) == "9s"
    assert format_elapsed(62) == "1m02s"
    assert format_elapsed(3720) == "1h02m"
    assert format_tokens(999) == "999"
    assert format_tokens(1234) == "1.2k"
    assert format_tokens(1_234_567) == "1.2m"


def _render(row: Text) -> str:
    return row.plain


def test_status_bar_drops_whole_segments_at_narrow_widths() -> None:
    theme = theme_for(None)
    data = StatusData(
        model="deepseek-v4.1-flash",
        context_pct=42,
        session="~/LEO",
        elapsed_s=12,
        tokens=12_345,
        latency_s=1.2,
        compressions=2,
        tasks=1,
        subagents=3,
    )
    wide = _render(compose_status(data, 130, theme)[0])
    assert "deepseek" in wide and "42%" in wide and "12.3k" in wide
    assert "⧉3" in wide and "⚙1" in wide
    medium = _render(compose_status(data, 95, theme)[0])
    assert "latency" not in medium and "12.3k" in medium
    core = _render(compose_status(data, 75, theme)[0])
    assert "deepseek" in core and "42%" in core and "~/LEO" in core
    assert "12.3k" not in core
    narrow = _render(compose_status(data, 60, theme)[0])
    assert "deepseek" not in narrow and "12.3k" in narrow


def test_status_bar_busy_segment_replaces_elapsed() -> None:
    theme = theme_for(None)
    data = StatusData(model="mock-1", busy=True, busy_face="◐", busy_verb="Working",
                      busy_elapsed_s=3)
    row = _render(compose_status(data, 90, theme)[0])
    assert "◐ Working 3s" in row


def test_status_bar_rows_never_exceed_width() -> None:
    theme = theme_for(None)
    data = StatusData(model="m" * 120, context_pct=99, session="x" * 120)
    for width in (30, 60, 80, 100, 160):
        row = compose_status(data, width, theme)[0]
        assert row.cell_len <= width, (width, row.cell_len)
        assert len(row.plain) <= width


# --------------------------------------------------------------------------- #
# terminal / screen (no tty)
# --------------------------------------------------------------------------- #
def test_terminal_reports_non_interactive_for_string_streams() -> None:
    out = io.StringIO()
    terminal = Terminal(stdin=io.StringIO(), stdout=out,
                        console=Console(file=out, force_terminal=False))
    assert terminal.interactive is False
    assert terminal.enter() is False
    terminal.restore()  # no-op, must not raise
    screen = LineScreen(terminal.console)
    screen.emit(Text("hello"))
    assert "hello" in out.getvalue()
    screen.set_bottom([Text("ignored")])
    assert "ignored" not in out.getvalue()


class _FakeTerminal(Terminal):
    """A Terminal that pretends its StringIO streams are a tty."""

    def __init__(self, width: int = 40, height: int = 24) -> None:
        out = io.StringIO()
        super().__init__(
            stdin=io.StringIO(), stdout=out,
            console=Console(file=out, force_terminal=True, width=width, color_system=None),
        )
        self._fake_size = Size(width, height)

    @property
    def interactive(self) -> bool:  # type: ignore[override]
        return True

    def size(self) -> Size:  # type: ignore[override]
        return self._fake_size


def test_screen_erases_exactly_the_rows_it_painted() -> None:
    terminal = _FakeTerminal(width=40)
    screen = Screen(terminal)
    screen.set_bottom([Text("a" * 90), Text("status")])
    painted = terminal.stdout.getvalue()
    assert painted.count("\r\n") == 4  # 90 chars wraps to 3 rows + 1 status row
    terminal.stdout.seek(0)
    terminal.stdout.truncate(0)
    screen.set_bottom([Text("short")])
    erased = terminal.stdout.getvalue()
    assert erased.startswith("\x1b[4F\x1b[J")
    # An embedded newline counts as two rows, not one.
    terminal2 = _FakeTerminal(width=40)
    screen2 = Screen(terminal2)
    screen2.set_bottom([Text("a\nb")])
    assert terminal2.stdout.getvalue().count("\r\n") == 2
    terminal2.stdout.seek(0)
    terminal2.stdout.truncate(0)
    screen2.set_bottom([Text("c")])
    assert terminal2.stdout.getvalue().startswith("\x1b[2F\x1b[J")


def test_screen_never_fails_on_an_unknown_renderable() -> None:
    out = io.StringIO()
    console = Console(file=out, force_terminal=False)
    terminal = Terminal(stdin=io.StringIO(), stdout=out, console=console)
    screen = Screen(terminal)
    screen.emit("plain string")
    assert "plain string" in out.getvalue()

"""Arrow-key selector: non-TTY fallback, key handling and windowing."""

from __future__ import annotations

import os

import pytest

from leo.interfaces import prompt


def test_non_interactive_uses_numbered_choice(monkeypatch):
    monkeypatch.setattr(prompt, "interactive", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "2")
    assert prompt.select("Pick", ("a", "b", "c"), "a") == "b"


def test_non_interactive_accepts_name_and_default(monkeypatch):
    monkeypatch.setattr(prompt, "interactive", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "c")
    assert prompt.select("Pick", ("a", "b", "c")) == "c"
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    assert prompt.select("Pick", ("a", "b", "c"), "b") == "b"


def test_non_interactive_retries_invalid_then_accepts(monkeypatch, capsys):
    monkeypatch.setattr(prompt, "interactive", lambda: False)
    answers = iter(["9", "b"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    assert prompt.select("Pick", ("a", "b"), "a") == "b"
    assert "Choose 1-2." in capsys.readouterr().out


def test_non_interactive_eof_falls_back_to_default(monkeypatch):
    monkeypatch.setattr(prompt, "interactive", lambda: False)

    def eof(_prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert prompt.select("Pick", ("a", "b"), "b") == "b"


def test_arrow_keys_move_and_enter_selects(monkeypatch):
    keys = iter(["down", "down", "up", "enter"])
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", lambda: next(keys))
    assert prompt.select("Pick", ("a", "b", "c"), "a") == "b"


def test_home_end_and_escape(monkeypatch):
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", iter(["down", "down", "home", "enter"]).__next__)
    assert prompt.select("Pick", ("a", "b", "c"), "c") == "a"
    monkeypatch.setattr(prompt, "_read_key", iter(["down", "escape"]).__next__)
    assert prompt.select("Pick", ("a", "b", "c"), "c") == "c"


def test_jk_aliases_and_ignored_keys(monkeypatch):
    keys = iter(["j", "x", "k", "enter"])
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", lambda: next(keys))
    assert prompt.select("Pick", ("a", "b"), "a") == "a"


def test_empty_options_is_rejected():
    with pytest.raises(ValueError):
        prompt.select("Pick", ())


def test_q_cancels_back_to_the_default(monkeypatch):
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", iter(["down", "q"]).__next__)
    assert prompt.select("Pick", ("a", "b", "c"), "c") == "c"


def test_escape_sequences_parse_as_named_keys():
    assert prompt._parse_escape_sequence("[A") == "up"
    assert prompt._parse_escape_sequence("[B") == "down"
    assert prompt._parse_escape_sequence("[H") == "home"
    assert prompt._parse_escape_sequence("[F") == "end"
    # Home/End on many terminals end in '~', not a letter.
    assert prompt._parse_escape_sequence("[1~") == "home"
    assert prompt._parse_escape_sequence("[7~") == "home"
    assert prompt._parse_escape_sequence("[4~") == "end"
    assert prompt._parse_escape_sequence("[8~") == "end"
    # Application-cursor mode uses SS3.
    assert prompt._parse_escape_sequence("OA") == "up"
    # A lone ESC cancels; an unknown complete sequence is consumed and ignored.
    assert prompt._parse_escape_sequence("") == "escape"
    assert prompt._parse_escape_sequence("[3~") == ""


class _Screen:
    """Minimal cursor-tracking stdout: enough for the selector's sequences."""

    def __init__(self) -> None:
        self.lines = [""]
        self.row = 0

    def write(self, text: str) -> None:
        import re

        cursor = 0
        while cursor < len(text):
            match = re.match(r"\x1b\[(\d+)A", text[cursor:])
            if match:
                self.row = max(0, self.row - int(match.group(1)))
                cursor += match.end()
                continue
            if text.startswith("\x1b[2K", cursor):
                self.lines[self.row] = ""
                cursor += 4
                continue
            char = text[cursor]
            if char == "\r":
                self.lines[self.row] = ""
            elif char == "\n":
                self.row += 1
                if self.row == len(self.lines):
                    self.lines.append("")
            else:
                self.lines[self.row] += char
            cursor += 1

    def flush(self) -> None:
        pass


def test_redraw_moves_up_by_the_whole_block(monkeypatch):
    """Each render writes prompt + items, so the next one must move up size+1."""
    screen = _Screen()
    monkeypatch.setattr(prompt.sys, "stdout", screen)
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    keys = iter(["down", "down", "up", "enter"])
    monkeypatch.setattr(prompt, "_read_key", lambda: next(keys))
    assert prompt.select("Pick", ("a", "b", "c"), "a") == "b"
    prompt_lines = [line for line in screen.lines if "Pick" in line]
    assert prompt_lines == ["Pick: b"]


def test_option_text_cannot_inject_terminal_escapes(monkeypatch, capsys):
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", iter(["enter"]).__next__)
    hostile = "evil\x1b]0;title\x07\x1b[2J"
    assert prompt.select("Pick\x1b[31m", (hostile, "b")) == hostile
    out = capsys.readouterr().out
    assert "\x1b]0;title" not in out
    assert "\x07" not in out
    assert "\x1b[2J" not in out
    assert "evil" in out


def test_numbered_fallback_does_not_render_control_characters(monkeypatch, capsys):
    monkeypatch.setattr(prompt, "interactive", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "1")
    hostile = "a\x1b[2Jb"
    assert prompt.select("Pick", (hostile, "b")) == hostile
    assert "\x1b[2J" not in capsys.readouterr().out


def test_read_key_parses_raw_terminal_sequences(monkeypatch):
    """_read_key against a real pty: a lone ESC must not block forever."""
    if os.name == "nt":
        pytest.skip("pty is POSIX-only")
    import pty
    import select

    def feed(master: int, data: bytes) -> None:
        os.write(master, data)
        # Canonical-mode echo lands in the master's read queue; drain it or
        # tcsetattr(TCSADRAIN) on restore waits for output nobody reads.
        while select.select([master], [], [], 0)[0]:
            os.read(master, 1024)

    master, slave = pty.openpty()
    fake_stdin = os.fdopen(slave, "r", encoding="utf-8", closefd=False)
    monkeypatch.setattr(prompt.sys, "stdin", fake_stdin)
    try:
        feed(master, b"\x1b[A")
        assert prompt._read_key() == "up"
        feed(master, b"\x1b[1~")
        assert prompt._read_key() == "home"
        feed(master, b"\x1b")
        assert prompt._read_key() == "escape"
    finally:
        fake_stdin.close()
        os.close(master)
        os.close(slave)


def test_enter_without_a_choice_is_ignored_when_default_is_disallowed(monkeypatch):
    """A menu without a default must not select anything on a bare Enter."""
    keys = iter(["enter", "down", "down", "enter"])
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", lambda: next(keys))
    assert prompt.select("Pick", ("a", "b", "c"), allow_default=False) == "b"


def test_non_interactive_without_default_requires_an_answer(monkeypatch, capsys):
    monkeypatch.setattr(prompt, "interactive", lambda: False)
    answers = iter(["", "2"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    assert prompt.select("Pick", ("a", "b"), allow_default=False) == "b"
    assert "Choose 1-2." in capsys.readouterr().out


def test_cancellable_escape_returns_empty(monkeypatch):
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", iter(["escape"]).__next__)
    assert prompt.select("Pick", ("a", "b"), "a", cancellable=True) == ""


def test_non_interactive_back_letter_cancels(monkeypatch):
    monkeypatch.setattr(prompt, "interactive", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "b")
    assert prompt.select("Pick", ("a", "b"), cancellable=True) == ""


def test_long_list_is_windowed_and_wraps(monkeypatch, capsys):
    options = tuple(f"opt-{i}" for i in range(40))
    keys = iter(["up", "enter"])  # wraps to the last item
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", lambda: next(keys))
    assert prompt.select("Pick", options, "opt-0") == "opt-39"
    out = capsys.readouterr().out
    assert "opt-39" in out
    assert "opt-0" not in out.split("Pick:")[-1]


def test_selector_strips_format_characters_and_surrogates_preserving_joiners(monkeypatch, capsys):
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", iter(["enter"]).__next__)
    hostile_prompt = "Pick\u202e\u2066\u200b\ufeff\udc9b"
    hostile_option = "model\u202e-v1\u2066\u200b\ufeff\udc80\u200cok\u200d!"
    assert prompt.select(hostile_prompt, (hostile_option, "other")) == hostile_option
    out = capsys.readouterr().out
    for bad in ("\u202e", "\u2066", "\u200b", "\ufeff", "\udc9b", "\udc80"):
        assert bad not in out
    assert "model-v1\u200cok\u200d!" in out

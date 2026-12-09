"""Arrow-key selector: non-TTY fallback, key handling and windowing."""

from __future__ import annotations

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


def test_long_list_is_windowed_and_wraps(monkeypatch, capsys):
    options = tuple(f"opt-{i}" for i in range(40))
    keys = iter(["up", "enter"])  # wraps to the last item
    monkeypatch.setattr(prompt, "interactive", lambda: True)
    monkeypatch.setattr(prompt, "_read_key", lambda: next(keys))
    assert prompt.select("Pick", options, "opt-0") == "opt-39"
    out = capsys.readouterr().out
    assert "opt-39" in out
    assert "opt-0" not in out.split("Pick:")[-1]

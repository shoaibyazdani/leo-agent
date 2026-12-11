"""Untrusted display text cannot smuggle terminal controls.

Model output, tool results, transcript previews and approval bodies are data.
An ESC byte left in a Rich ``Text`` reaches the terminal and can move the
cursor, recolour the screen or erase it, so every renderer input passes
through :func:`leo.tui.safety.clean`.
"""

from __future__ import annotations

from rich.text import Text

from leo.tui import safety
from leo.tui.approval import ApprovalPanel
from leo.tui.completion import slash_items
from leo.tui.render import ResponseBox, ThinkingSection, tool_finished, tool_started, user_echo
from leo.tui.sessions import format_when
from leo.tui.statusbar import StatusData, compose_status
from leo.tui.theme import theme_for

THEME = theme_for(None)
EVIL = "safe\x1b[2J\x1b]0;owned\x07 text\x00\x9b31m"


def _plain(rows: list[Text]) -> str:
    return "\n".join(row.plain for row in rows)


def test_clean_keeps_layout_and_drops_controls() -> None:
    cleaned = safety.clean("a\nb\tc\x1b[31md\x07e‮")
    assert "\x1b" not in cleaned and "\x07" not in cleaned and "‮" not in cleaned
    assert cleaned == "a\nb\tcde"
    assert safety.one_line("a\nb  c") == "a b c"


def test_renderers_never_emit_escape_bytes() -> None:
    assert "\x1b" not in _plain(user_echo(EVIL, THEME))
    assert "\x1b" not in tool_started("evil", {"cmd": EVIL}, THEME).plain
    assert "\x1b" not in tool_finished(
        "evil", ok=False, seconds=1.0, detail=EVIL, theme=THEME
    ).plain
    box = ResponseBox(THEME, markdown=False)
    box.add(EVIL)
    box.set_text(EVIL)
    assert "\x1b" not in _plain(box.render(40))
    thinking = ThinkingSection(THEME)
    thinking.add(EVIL)
    assert "\x1b" not in _plain(thinking.render())


def test_approval_card_body_and_labels_are_clean() -> None:
    panel = ApprovalPanel.from_payload({
        "approval_id": "apr_1",
        "title": "t" + EVIL,
        "body": "rm " + EVIL,
        "choices": [{"value": "once", "label": "Once " + EVIL}],
        "jobs": [{"index": 1, "name": "job " + EVIL, "status": "pending"}],
    })
    assert "\x1b" not in panel.title and "\x1b" not in panel.body
    assert all("\x1b" not in choice.label for choice in panel.choices)
    assert all("\x1b" not in str(job.get("name")) for job in panel.jobs)
    assert "\x1b" not in _plain(panel.render(80, THEME))


def test_completion_descriptions_status_and_previews_are_clean() -> None:
    items = slash_items([("evil", "help " + EVIL)])
    assert "\x1b" not in items[0].description
    assert "\x1b" not in format_when("junk" + EVIL)
    row = compose_status(
        StatusData(model=EVIL, session=EVIL, context_pct=10), 120, THEME
    )[0]
    assert "\x1b" not in row.plain


def test_shell_output_is_stripped_of_bidi_overrides() -> None:
    """Shell output goes through the one safety boundary: a bidi override
    in program output must not reach the screen, or a name/path could read
    as something else (R34-adjacent; the shell module once had its own
    stripper that dropped ANSI + C0/C1 but kept bidi)."""
    from leo.tui.shell import ShellResult, _strip_controls, shell_row

    evil = "safe\u202e" + "evil" + "\u202d" + " text"
    assert "\u202e" not in _strip_controls(evil)
    assert "\u202d" not in _strip_controls(evil)
    assert _strip_controls("a\nb\tc") == "a\nb\tc"
    rows = shell_row("echo hi", ShellResult(code=0, stdout=evil), THEME)
    assert all("\u202e" not in row.plain and "\u202d" not in row.plain for row in rows)
    assert "safe" in "\n".join(row.plain for row in rows)

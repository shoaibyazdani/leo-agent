"""Contract tests for the transcript renderers (R1, R3, R4, R5, R14-R16).

All renderers are pure: build a Theme, pass plain data, inspect the returned
Rich ``Text`` rows. No tty, no console, no engine.
"""

from __future__ import annotations

import inspect
import re

import pytest
from rich.markdown import Markdown
from rich.text import Text

from leo.tui import render as render_module
from leo.tui.render import (
    ECHO_RULE_WIDTH,
    SPINNER_FRAMES,
    BannerInfo,
    ResponseBox,
    ThinkingSection,
    TurnStats,
    duration,
    footer,
    markdown_renderable,
    spinner_frame,
    startup_banner,
    tool_finished,
    tool_started,
    user_echo,
)
from leo.tui.strings import t
from leo.tui.theme import TOKENS, Theme, resolve_skin

THEME = Theme(resolve_skin("leo"))


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def plain(rows: list[Text]) -> str:
    return "\n".join(row.plain for row in rows)


def _allowed_styles(theme: Theme) -> set[str]:
    styles = {""}
    for token in TOKENS:
        styles.add(theme.style(token))
        styles.add(theme.style(token, bold=True))
    fur = [token for token in TOKENS if token.startswith("puppy")]
    styles.update(theme.style_on(a, b) for a in fur for b in fur)
    return styles


def _style_fragments(row: Text) -> list[str]:
    return [row.style, *(span.style for span in row.spans)]


# --------------------------------------------------------------------------- #
# R1: startup banner
# --------------------------------------------------------------------------- #
def _logo_lines() -> list[str]:
    return t("banner.logo").split("\n")


def _header_row(rows: list[Text]) -> Text:
    # The puppy logo sits above the header, so find the header by content.
    return next(row for row in rows if row.plain.startswith(t("banner.wordmark")))


def test_banner_shows_pixel_puppy_first() -> None:
    rows = startup_banner(BannerInfo(), THEME, timestamps=False)
    assert rows.index(_header_row(rows)) == 8
    assert all(row.cell_len == 24 for row in rows[:8])
    assert all(set(row.plain) <= set(" ▄▀█") for row in rows[:8])
    styles = {span.style for row in rows[:8] for span in row.spans}
    assert THEME.style("puppyFur") in styles
    assert THEME.style_on("puppyInk", "puppyMuzzle") in styles


@pytest.mark.parametrize("skin", ["leo", "contrast", "mono"])
def test_banner_compact_puppy(skin: str) -> None:
    theme = Theme(resolve_skin(skin))
    rows = startup_banner(BannerInfo(), theme, timestamps=False, pixel_logo=skin != "leo")
    logo = _logo_lines()

    assert len(logo) == 6
    assert [row.plain for row in rows[: len(logo)]] == logo
    # Every logo line is 12 cells wide so the mark stays aligned.
    from rich.cells import cell_len

    assert all(cell_len(line) == 12 for line in logo)
    # The logo wears the same accent as the wordmark.
    accent = "puppyFur" if skin == "leo" else "primary"
    assert all(row.style == theme.style(accent, bold=True) for row in rows[: len(logo)])
    assert _header_row(rows).spans[0].style == theme.style(accent, bold=True)


def test_banner_shows_identity_environment_and_capabilities() -> None:
    info = BannerInfo(
        model="deepseek-v4.1-flash",
        cwd="/Users/x/LEO",
        conversation_id="conv-123",
        tools=12,
        skills=3,
        agents=2,
    )
    rows = startup_banner(info, THEME, timestamps=False)
    text = plain(rows)

    assert _header_row(rows).plain.startswith(t("banner.wordmark"))
    assert t("banner.title") in text
    assert "deepseek-v4.1-flash" in text
    assert "/Users/x/LEO" in text
    assert "conv-123" in text
    assert t("banner.model") in text
    assert t("banner.cwd") in text
    assert t("banner.conversation") in text
    assert t("banner.counts", tools=12, skills=3, agents=2) in text
    assert t("banner.hint") in text


def test_banner_marks_a_new_conversation_and_survives_empty_values() -> None:
    rows = startup_banner(BannerInfo(), THEME, timestamps=False)
    text = plain(rows)

    assert t("banner.new_conversation") in text
    assert t("banner.counts", tools=0, skills=0, agents=0) in text
    assert t("banner.wordmark") in text
    # Empty model/cwd are skipped rather than rendered as blank labels.
    assert t("banner.model") not in text
    assert t("banner.cwd") not in text


def test_banner_hint_override_and_suppression() -> None:
    custom = startup_banner(BannerInfo(hint="custom hint"), THEME, timestamps=False)
    assert "custom hint" in plain(custom)
    assert t("banner.hint") not in plain(custom)

    suppressed = startup_banner(BannerInfo(hint=""), THEME, timestamps=False)
    assert t("banner.hint") not in plain(suppressed)


def test_banner_timestamps_toggle() -> None:
    stamped = startup_banner(BannerInfo(model="m"), THEME, timestamps=True)
    assert re.search(r"\b\d{2}:\d{2}\b", _header_row(stamped).plain)
    assert t("banner.wordmark") in _header_row(stamped).plain

    plain_header = startup_banner(BannerInfo(model="m"), THEME, timestamps=False)
    assert not re.search(r"\b\d{2}:\d{2}\b", _header_row(plain_header).plain)
    assert _header_row(plain_header).plain.startswith(t("banner.wordmark"))


@pytest.mark.parametrize(
    ("status", "token"),
    [
        ("live", "puppyFur"),
        ("simulated", "warn"),
        ("blocked", "error"),
        ("unknown", "puppyFur"),
        ("", "puppyFur"),
    ],
)
def test_banner_status_selects_a_theme_token(status: str, token: str) -> None:
    rows = startup_banner(BannerInfo(status=status), THEME, timestamps=False)
    assert any(
        span.style == THEME.style(token, bold=True)
        for span in _header_row(rows).spans
    )


# --------------------------------------------------------------------------- #
# R4: user echo
# --------------------------------------------------------------------------- #
def test_user_echo_rule_and_single_line() -> None:
    rows = user_echo("hello", THEME)
    assert len(rows) == 2
    assert rows[0].plain == "─" * ECHO_RULE_WIDTH
    assert set(rows[0].plain) == {"─"}
    assert rows[0].style == THEME.style("border")
    assert rows[1].plain == t("response.user_echo", text="hello")
    assert rows[1].plain.startswith("● ")


def test_user_echo_keeps_a_three_line_message_in_one_block() -> None:
    rows = user_echo("one\ntwo\nthree", THEME)
    assert len(rows) == 4
    assert sum(1 for row in rows if row.plain and set(row.plain) == {"─"}) == 1
    assert rows[1].plain == t("response.user_echo", text="one")
    assert rows[2].plain == t("prompt.continuation") + "two"
    assert rows[3].plain == t("prompt.continuation") + "three"


def test_user_echo_empty_text_and_timestamp() -> None:
    empty = user_echo("", THEME)
    assert len(empty) == 2
    assert empty[1].plain == t("response.user_echo", text="")

    stamped = user_echo("hi", THEME, when="09:41")
    assert "09:41" in stamped[1].plain
    assert any(span.style == THEME.style("muted") for span in stamped[1].spans)


# --------------------------------------------------------------------------- #
# R16: footer
# --------------------------------------------------------------------------- #
def test_footer_keeps_the_existing_shape() -> None:
    stats = TurnStats(status="ok", provider="deepseek", model="v4", elapsed_s=1.2)
    assert footer(stats, THEME).plain == "— ok · deepseek/v4 · 1.2s"
    assert "tokens" not in footer(stats, THEME).plain
    assert "ctx" not in footer(stats, THEME).plain


def test_footer_without_a_provider_keeps_status_and_elapsed() -> None:
    stats = TurnStats(status="done", elapsed_s=0.4)
    assert footer(stats, THEME).plain == "— done · 0.4s"

    model_only = TurnStats(status="ok", model="solo", elapsed_s=3.2)
    assert footer(model_only, THEME).plain == "— ok · solo · 3.2s"


def test_footer_appends_tokens_and_context_only_when_known() -> None:
    stats = TurnStats(
        status="ok", provider="p", model="m", elapsed_s=3.2,
        tokens=1234, context_pct=42,
    )
    expected = (
        t("footer.elapsed", status="ok", provider="p/m", elapsed="3.2s")
        + " · "
        + t("footer.tokens", tokens="1.2k")
        + " · "
        + t("footer.context", pct="42")
    )
    assert footer(stats, THEME).plain == expected

    zero = TurnStats(status="ok", tokens=0)
    assert t("footer.tokens", tokens="0") in footer(zero, THEME).plain

    clamped = TurnStats(context_pct=150)
    assert t("footer.context", pct="100") in footer(clamped, THEME).plain


def test_footer_degenerate_stats_do_not_raise() -> None:
    assert footer(TurnStats(), THEME).plain == ""
    assert footer(TurnStats(status="ok"), THEME).plain == "— ok"


# --------------------------------------------------------------------------- #
# spinner frames and duration
# --------------------------------------------------------------------------- #
def test_spinner_frames_advance_and_cycle() -> None:
    assert spinner_frame(0) == SPINNER_FRAMES[0]
    assert spinner_frame(0.1) == SPINNER_FRAMES[1]
    assert spinner_frame(1.0) == SPINNER_FRAMES[0]
    assert spinner_frame(-5) == SPINNER_FRAMES[0]
    assert set(spinner_frame(i / 10) for i in range(len(SPINNER_FRAMES))) == set(
        SPINNER_FRAMES
    )


def test_duration_formats_seconds_minutes_and_hours() -> None:
    assert duration(0.4) == "0.4s"
    assert duration(3.24) == "3.2s"
    assert duration(62) == "1m02s"
    assert duration(3720) == "1h02m"
    assert duration(-3) == "0.0s"
    assert duration(None) == "0.0s"  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# R15: tool rows
# --------------------------------------------------------------------------- #
def test_tool_started_carries_the_spinner_and_arguments() -> None:
    row = tool_started("read", {"path": "leo/tui/render.py"}, THEME)
    assert row.plain.startswith("⠋ ")
    assert "read" in row.plain
    assert "path=leo/tui/render.py" in row.plain
    assert "⚙" not in row.plain
    assert any(span.style == THEME.style("tool") for span in row.spans)
    assert row.spans[0].style == THEME.style("busy")


def test_tool_started_without_arguments_and_custom_frame() -> None:
    assert tool_started("shell", None, THEME).plain == "⠋ shell"
    assert tool_started("shell", {}, THEME).plain == "⠋ shell"
    custom = tool_started("shell", None, THEME, frame="X")
    assert custom.plain.startswith("X ")
    assert "shell" in custom.plain


def test_tool_finished_success_prints_the_duration() -> None:
    row = tool_finished("read", ok=True, seconds=3.2, theme=THEME)
    assert row.plain == t("tool.ok", name="read", duration="3.2s")
    assert row.plain == "✓ read — 3.2s"
    assert row.style == THEME.style("toolOk")

    unknown = tool_finished("read", ok=True, seconds=None, theme=THEME)
    assert unknown.plain == "✓ read"


def test_tool_finished_failure_uses_only_a_bounded_first_line() -> None:
    row = tool_finished(
        "shell", ok=False, seconds=3.2, detail="boom\nsecond line", theme=THEME
    )
    assert row.plain == "✗ shell — boom (3.2s)"
    assert "second line" not in row.plain
    assert row.style == THEME.style("toolError")

    long = tool_finished("shell", ok=False, seconds=3.2, detail="x" * 500, theme=THEME)
    detail = long.plain.split(" — ", 1)[1].rsplit(" (", 1)[0]
    assert len(detail) <= 140
    assert detail.endswith("…")
    assert "x" * 139 in detail


def test_tool_finished_degenerate_inputs_do_not_raise() -> None:
    no_seconds = tool_finished("read", ok=False, seconds=None, detail="oops", theme=THEME)
    assert no_seconds.plain == t("tool.error", name="read", detail="oops")

    empty_detail = tool_finished("read", ok=False, seconds=3.2, theme=THEME)
    assert empty_detail.plain == "✗ read — 3.2s"

    nothing = tool_finished("read", ok=False, seconds=None, theme=THEME)
    assert nothing.plain == "✗ read"


# --------------------------------------------------------------------------- #
# R14: thinking section
# --------------------------------------------------------------------------- #
def test_thinking_accumulates_deltas() -> None:
    section = ThinkingSection(THEME)
    section.add("abc")
    section.add("de")
    assert section.chars == 5
    assert section.text == "abcde"


def test_thinking_live_and_done_headers() -> None:
    section = ThinkingSection(THEME)
    section.add("abcde")

    live = section.render()
    assert live[0].plain == t("thinking.live", chars=5)
    assert live[0].style == THEME.style("thinking")
    assert live[1].plain == "abcde"
    assert live[1].style == THEME.style("thinkingBody")

    done = section.render(seconds=1.23)
    assert done[0].plain == t("thinking.done", chars=5, seconds="1.2")
    assert done[0].plain == "Thinking (5 chars, 1.2s)"


def test_thinking_collapsed_render_is_one_line_and_toggles() -> None:
    section = ThinkingSection(THEME)
    section.add("abcde")
    section.collapse()

    collapsed = section.render(seconds=1.2)
    assert len(collapsed) == 1
    assert collapsed[0].plain == t("thinking.collapsed", chars=5)
    assert "abcde" not in plain(collapsed)

    section.toggle()
    assert section.expanded is True
    assert "abcde" in plain(section.render())

    section.toggle()
    assert section.expanded is False
    assert len(section.render()) == 1


def test_thinking_empty_section_renders_header_only() -> None:
    section = ThinkingSection(THEME)
    assert len(section.render()) == 1
    assert section.render()[0].plain == t("thinking.live", chars=0)
    assert len(section.render(seconds=0.4)) == 1


def test_thinking_and_the_answer_never_mix() -> None:
    section = ThinkingSection(THEME)
    section.add("SECRET-REASONING")
    box = ResponseBox(THEME)
    box.set_text("ANSWER")

    assert "SECRET-REASONING" not in plain(box.render(40))
    assert "ANSWER" not in plain(section.render())


# --------------------------------------------------------------------------- #
# R3: response box
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("width", [8, 10, 20, 40, 80])
def test_box_has_a_header_and_stays_exactly_width_cells(width: int) -> None:
    box = ResponseBox(THEME)
    box.set_text("hello world")
    rows = box.render(width)

    assert rows[0].plain.startswith("╭")
    assert t("response.header") in rows[0].plain
    assert rows[-1].plain.startswith("╰") and rows[-1].plain.endswith("╯")
    assert all(row.cell_len == width for row in rows)
    assert all(row.plain.startswith("│") for row in rows[1:-1])


def test_box_timestamp_only_appears_when_provided() -> None:
    timed = ResponseBox(THEME, timestamp="09:41")
    top = timed.render(40)[0].plain
    assert t("response.header_timed", time="09:41") in top
    assert "09:41" in top

    plain_box = ResponseBox(THEME)
    plain_top = plain_box.render(40)[0].plain
    assert "·" not in plain_top
    assert "09:41" not in plain_top


def test_box_wraps_long_lines_within_the_width() -> None:
    text = "word " * 30
    box = ResponseBox(THEME)
    box.set_text(text)
    width = 24
    rows = box.render(width)

    assert all(row.cell_len == width for row in rows)
    assert len(rows) > 3
    inner = "".join(row.plain[2:-2] for row in rows[1:-1])
    assert inner.count("word") == 30
    assert inner.replace(" ", "") == text.replace(" ", "")


def test_box_non_streaming_strips_fence_markers() -> None:
    box = ResponseBox(THEME)
    box.set_text("Intro\n```python\nprint('hi')\n```\nDone")
    rendered = plain(box.render(40, streaming=False))

    assert "print('hi')" in rendered
    assert "```" not in rendered
    assert "Intro" in rendered and "Done" in rendered


def test_box_add_set_text_and_empty_render() -> None:
    box = ResponseBox(THEME)
    box.add("a")
    box.add("b")
    assert box.text == "ab"
    box.add(None)  # type: ignore[arg-type]
    assert box.text == "ab"
    box.set_text("z")
    assert box.text == "z"

    empty = ResponseBox(THEME).render(20)
    assert all(row.cell_len == 20 for row in empty)
    assert len(empty) >= 3


@pytest.mark.parametrize("width", [1, 2, 3, 4, 5, 7])
def test_box_degenerate_widths_never_overflow(width: int) -> None:
    box = ResponseBox(THEME)
    box.set_text("hello")
    rows = box.render(width)
    assert rows
    assert all(row.cell_len == width for row in rows)


# --------------------------------------------------------------------------- #
# R5: markdown
# --------------------------------------------------------------------------- #
def test_render_markdown_returns_markdown_or_text() -> None:
    markup = ResponseBox(THEME)
    markup.set_text("# title")
    assert isinstance(markup.render_markdown(), Markdown)
    assert isinstance(markup.render_markdown(), Markdown)  # idempotent

    plain_box = ResponseBox(THEME, markdown=False)
    plain_box.set_text("# title")
    result = plain_box.render_markdown()
    assert isinstance(result, Text)
    assert result.plain == "# title"


def test_markdown_renderable_toggle_and_degenerate_input() -> None:
    assert isinstance(markdown_renderable("**bold**"), Markdown)
    disabled = markdown_renderable("**bold**", enabled=False)
    assert isinstance(disabled, Text)
    assert disabled.plain == "**bold**"
    assert isinstance(markdown_renderable(None), Markdown)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# theme-only colour rule
# --------------------------------------------------------------------------- #
def test_every_row_only_uses_theme_styles() -> None:
    allowed = _allowed_styles(THEME)
    section = ThinkingSection(THEME)
    section.add("reasoning")
    box = ResponseBox(THEME, timestamp="09:41")
    box.set_text("answer")

    rows: list[Text] = []
    rows.extend(startup_banner(BannerInfo(model="m", cwd="/x"), THEME))
    rows.extend(user_echo("hello", THEME, when="09:41"))
    rows.append(footer(TurnStats(status="ok", provider="p", model="m",
                                 elapsed_s=1.2, tokens=10, context_pct=5), THEME))
    rows.append(tool_started("read", {"path": "a"}, THEME))
    rows.append(tool_finished("read", ok=True, seconds=1.0, theme=THEME))
    rows.append(tool_finished("read", ok=False, seconds=1.0, detail="no", theme=THEME))
    rows.extend(section.render(seconds=1.2))
    rows.extend(box.render(40))

    for row in rows:
        for style in _style_fragments(row):
            assert style in allowed, (row.plain, style)


def test_module_contains_no_colour_literals() -> None:
    source = inspect.getsource(render_module)
    assert not re.search(r"#[0-9a-fA-F]{6}\b", source)

"""Contract tests for the resume picker, operator shell mode and plain errors.

Everything here runs without a tty. Database tests create a private SQLite
file through ``leo.db.initialize`` and close the pool afterwards so the global
database path does not leak into the next test. Shell tests run real
``printf``/``sh`` commands (present on macOS and Linux) plus one short timeout.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from leo import db
from leo.tui.errors import CATEGORIES, classify, loggable_detail, plain_error
from leo.tui.sessions import (
    ResumeArming,
    SessionRow,
    format_when,
    recent_conversations,
)
from leo.tui.shell import (
    MAX_OUTPUT_LINES,
    MAX_ROW_CELLS,
    ShellResult,
    expand_interpolations,
    interpolation_refs,
    run_shell,
    shell_command,
    shell_row,
)
from leo.tui.strings import t
from leo.tui.theme import theme_for


# --------------------------------------------------------------------------- #
# database helpers
# --------------------------------------------------------------------------- #
@pytest.fixture
async def session_db(tmp_path):
    """A private database, closed and unset again when the test ends."""
    await db.initialize(tmp_path / "leo.db")
    try:
        yield db
    finally:
        await db.close_pool()
        db._db_path = None


async def _seed(conversations: list[dict]) -> None:
    async with db.transaction() as conn:
        for item in conversations:
            await conn.execute(
                "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
                "VALUES(?,?,?,?,?)",
                (
                    item["id"],
                    item.get("channel", "terminal"),
                    item.get("subject", ""),
                    item.get("created_at", item["updated_at"]),
                    item["updated_at"],
                ),
            )
            for role, content in item.get("messages", ()):
                await conn.execute(
                    "INSERT INTO messages(conversation_id,role,content,created_at) "
                    "VALUES(?,?,?,?)",
                    (item["id"], role, content, item["updated_at"]),
                )


# --------------------------------------------------------------------------- #
# sessions: recent_conversations
# --------------------------------------------------------------------------- #
def test_session_row_defaults_and_is_frozen() -> None:
    row = SessionRow(id="c1")
    assert row.channel == "" and row.subject == "" and row.updated_at == ""
    assert row.messages == 0 and row.preview == ""
    with pytest.raises(Exception):
        row.id = "other"  # type: ignore[misc]


async def test_recent_conversations_orders_newest_first_with_counts(session_db) -> None:
    await _seed(
        [
            {"id": "old", "updated_at": "2026-12-11T09:00:00+00:00",
             "messages": [("user", "old question")]},
            {"id": "new", "updated_at": "2026-12-11T11:00:00+00:00",
             "messages": [("user", "hello there"), ("assistant", "hi")]},
            {"id": "mid", "updated_at": "2026-12-11T10:00:00+00:00"},
        ]
    )
    rows = await recent_conversations()
    assert [row.id for row in rows] == ["new", "mid", "old"]
    assert rows[0].messages == 2
    assert rows[1].messages == 0
    assert rows[0].channel == "terminal"
    assert rows[0].updated_at.startswith("2026-12-11T11:00")


async def test_recent_conversations_preview_uses_newest_user_message(session_db) -> None:
    await _seed(
        [
            {"id": "c1", "updated_at": "2026-12-11T10:00:00+00:00",
             "messages": [("user", "older question"), ("assistant", "reply"),
                          ("user", "newest question")]},
        ]
    )
    [row] = await recent_conversations()
    assert row.preview == "newest question"


async def test_recent_conversations_preview_falls_back_to_subject(session_db) -> None:
    await _seed(
        [
            {"id": "c1", "subject": "Deploy notes", "updated_at": "2026-12-11T10:00:00+00:00",
             "messages": [("assistant", "only an answer")]},
        ]
    )
    [row] = await recent_conversations()
    assert row.preview == "Deploy notes"
    assert row.subject == "Deploy notes"


async def test_recent_conversations_preview_is_bounded_to_80_chars(session_db) -> None:
    long_question = "q" * 120
    await _seed(
        [
            {"id": "c1", "updated_at": "2026-12-11T10:00:00+00:00",
             "messages": [("user", long_question)]},
        ]
    )
    [row] = await recent_conversations()
    assert row.preview == "q" * 80
    assert len(row.preview) == 80


async def test_recent_conversations_honours_limit(session_db) -> None:
    await _seed(
        [
            {"id": f"c{i}", "updated_at": f"2026-12-11T1{i}:00:00+00:00"}
            for i in range(3)
        ]
    )
    assert len(await recent_conversations(limit=2)) == 2
    assert await recent_conversations(limit=0) == []


async def test_recent_conversations_missing_table_returns_empty() -> None:
    class MissingTable:
        async def fetchall(self, sql, params=()):
            raise sqlite3.OperationalError("no such table: conversations")

    assert await recent_conversations(db_module=MissingTable()) == []


# --------------------------------------------------------------------------- #
# sessions: format_when
# --------------------------------------------------------------------------- #
def test_format_when_relative_buckets() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    assert format_when(now - timedelta(seconds=5), now=now) == "just now"
    assert format_when(now - timedelta(minutes=3, seconds=50), now=now) == "3m ago"
    assert format_when(now - timedelta(hours=2), now=now) == "2h ago"
    assert format_when(now - timedelta(days=4), now=now) == "4d ago"


def test_format_when_old_values_and_junk() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    assert format_when(now - timedelta(days=20), now=now) == "2026-11-21"
    assert format_when(now + timedelta(seconds=30), now=now) == "just now"
    assert format_when("not-a-date", now=now) == ""
    assert format_when(None, now=now) == ""
    assert format_when(12345, now=now) == ""


def test_format_when_accepts_iso_strings_and_naive_datetimes() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    assert format_when("2026-12-11T11:57:00Z", now=now) == "3m ago"
    assert format_when("2026-12-11T11:57:00+00:00", now=now) == "3m ago"
    assert format_when(datetime(2026, 12, 11, 11, 57), now=now) == "3m ago"


# --------------------------------------------------------------------------- #
# sessions: ResumeArming
# --------------------------------------------------------------------------- #
def _rows() -> list[SessionRow]:
    return [SessionRow(id=f"c{i}", preview=f"p{i}") for i in range(1, 4)]


def test_resume_arming_arms_cancels_and_copies_rows() -> None:
    arming = ResumeArming()
    assert arming.armed is False and arming.count == 0
    rows = _rows()
    arming.arm(rows)
    assert arming.armed is True and arming.count == 3
    copy = arming.rows()
    copy.clear()
    assert arming.rows() == rows  # the picker keeps its own copy
    arming.cancel()
    assert arming.armed is False and arming.rows() == []
    arming.arm([])
    assert arming.armed is False


def test_resume_arming_accepts_bare_number_forms() -> None:
    for pick, expected in (("1", "c1"), ("3", "c3"), ("3.", "c3"),
                           ("#3", "c3"), (" #3. ", "c3")):
        arming = ResumeArming()
        arming.arm(_rows())
        row = arming.feed(pick)
        assert row is not None, pick
        assert row.id == expected, pick
        assert arming.armed is False  # a successful pick is consumed once


def test_resume_arming_rejects_and_cancels_other_input() -> None:
    for text in ("", "hello", "4", "0", "3.5", "-1"):
        arming = ResumeArming()
        arming.arm(_rows())
        assert arming.feed(text) is None, text
        assert arming.armed is False, text
    unarmed = ResumeArming()
    assert unarmed.feed("1") is None
    assert unarmed.armed is False


# --------------------------------------------------------------------------- #
# shell: parsing
# --------------------------------------------------------------------------- #
def test_shell_command_parses_and_escapes() -> None:
    assert shell_command("!pwd") == "pwd"
    assert shell_command("  ! echo hi  ") == "echo hi"
    assert shell_command("!") is None
    assert shell_command("!!") is None
    assert shell_command("!   ") is None
    assert shell_command("pwd") is None
    assert shell_command(r"\!pwd") is None
    assert shell_command("!!pwd") is None


def test_interpolation_refs_in_order_and_skips_escapes() -> None:
    assert interpolation_refs("a {!date} b {!pwd -P}") == ["date", "pwd -P"]
    assert interpolation_refs(r"literal \{!nope} then {!yes}") == ["yes"]
    assert interpolation_refs("{!pwd") == []
    assert interpolation_refs("plain text") == []


# --------------------------------------------------------------------------- #
# shell: execution
# --------------------------------------------------------------------------- #
async def test_run_shell_reports_success_and_failure() -> None:
    ok = await run_shell("printf hello")
    assert ok.code == 0 and ok.stdout == "hello" and ok.timed_out is False
    bad = await run_shell("printf oops >&2; exit 7")
    assert bad.code == 7 and bad.stderr == "oops" and bad.timed_out is False


async def test_run_shell_timeout_kills_the_process_group() -> None:
    started = time.monotonic()
    result = await run_shell("sleep 2", timeout=0.1)
    elapsed = time.monotonic() - started
    assert result.timed_out is True
    assert result.code == 124
    assert elapsed < 1.5  # the sleep was killed, not awaited


async def test_run_shell_bounds_combined_output_with_a_marker() -> None:
    result = await run_shell(
        "yes a | head -c 400; printf bbbbbb >&2", limit=200
    )
    assert len(result.stdout) + len(result.stderr) <= 200
    assert "truncated" in result.stdout + result.stderr


# --------------------------------------------------------------------------- #
# shell: interpolation
# --------------------------------------------------------------------------- #
async def test_expand_interpolations_strips_ansi_and_controls() -> None:
    coloured = r"x={!printf '\033[31mred\033[0m'}"
    assert await expand_interpolations(coloured) == "x=red"
    controls = r"{!printf 'a\001b\007c'}"
    assert await expand_interpolations(controls) == "abc"
    trailing = "{!printf 'hi\\n\\n'}"
    assert await expand_interpolations(trailing) == "hi"


async def test_expand_interpolations_failure_uses_stderr_or_catalog() -> None:
    failed = r"{!sh -c 'printf bad >&2; exit 3'}"
    assert await expand_interpolations(failed) == "bad"
    silent = await expand_interpolations("{!false}")
    assert silent == t("shell.failed", code=1)


async def test_expand_interpolations_supports_a_fake_runner_and_escapes() -> None:
    calls: list[str] = []

    async def runner(command, *, cwd=None, timeout=30.0, limit=4000):
        calls.append(command)
        return ShellResult(code=0, stdout=f"<{command}>")

    text = r"a {!one} b \{!literal} c {!two}"
    assert await expand_interpolations(text, runner=runner) == "a <one> b {!literal} c <two>"
    assert calls == ["one", "two"]


# --------------------------------------------------------------------------- #
# shell: rendering
# --------------------------------------------------------------------------- #
def test_shell_row_success_renders_header_and_output() -> None:
    theme = theme_for(None)
    rows = shell_row("printf hi", ShellResult(code=0, stdout="a\nb\n"), theme)
    assert rows[0].plain == "! printf hi"
    assert [row.plain for row in rows[1:]] == ["a", "b"]
    assert all(isinstance(row, type(rows[0])) for row in rows)


def test_shell_row_failure_controls_bounds_and_width() -> None:
    theme = theme_for(None)
    output = "\x1b[31mred\x1b[0m\x00\x07\n" + "\n".join(
        f"line {i}" for i in range(30)
    ) + "\n" + "x" * 1000
    rows = shell_row("bad", ShellResult(code=2, stdout=output, stderr="boom"), theme)
    assert rows[-1].plain == t("shell.failed", code=2)
    body = rows[1:-1]
    assert len(body) <= MAX_OUTPUT_LINES
    assert all("\x1b" not in row.plain for row in rows)
    assert all(row.cell_len <= MAX_ROW_CELLS for row in rows)
    assert any("red" in row.plain for row in rows)
    assert any("boom" in row.plain for row in rows)


# --------------------------------------------------------------------------- #
# errors: classify
# --------------------------------------------------------------------------- #
def test_classify_rate_limit_by_status_and_message() -> None:
    assert classify(SimpleNamespace(status_code=429)) == "rate_limit"
    assert classify(Exception("Too many requests, slow down")) == "rate_limit"


def test_classify_auth_by_status_and_api_key_text() -> None:
    assert classify(SimpleNamespace(status_code=401)) == "auth"
    assert classify(SimpleNamespace(status_code=403)) == "auth"
    assert classify(Exception("Invalid API key for this provider")) == "auth"


def test_classify_network_errors() -> None:
    assert classify(ConnectionError("connection refused")) == "network"
    assert classify(Exception("getaddrinfo failed for api.example")) == "network"
    assert classify(SimpleNamespace(status_code=503)) == "network"


def test_classify_timeout_beats_connection_text() -> None:
    assert classify(TimeoutError("timed out")) == "timeout"
    assert classify(Exception("connection attempt timed out")) == "timeout"
    assert classify(SimpleNamespace(status_code=504)) == "timeout"


def test_classify_no_provider_and_context() -> None:
    assert classify(Exception("No model provider is configured")) == "no_provider"
    assert classify(Exception("maximum context length exceeded")) == "context"
    assert classify(SimpleNamespace(status_code=413)) == "context"


def test_classify_tool_failure_and_unknown() -> None:
    class ToolError(Exception):
        pass

    assert classify(ToolError("read_file failed")) == "tool_failed"
    assert classify(Exception("tool execution error")) == "tool_failed"
    assert classify(ValueError("something odd")) == "unknown"
    assert classify(None) == "unknown"
    assert set(CATEGORIES) == {
        "rate_limit", "auth", "network", "timeout", "no_provider",
        "context", "tool_failed", "unknown",
    }


# --------------------------------------------------------------------------- #
# errors: plain_error / loggable_detail
# --------------------------------------------------------------------------- #
def test_plain_error_uses_the_catalog_only() -> None:
    assert plain_error(SimpleNamespace(status_code=429)) == t("error.rate_limit")
    assert plain_error(Exception("network unreachable")) == t("error.network")
    assert plain_error(Exception("No provider configured")) == t("error.no_provider")
    assert plain_error(Exception("context window exceeded")) == t("error.context")
    assert plain_error(Exception("unrecognized failure")) == t("error.unknown")


def test_plain_error_auth_names_the_provider_and_sanitizes_it() -> None:
    assert plain_error(SimpleNamespace(status_code=401), provider="openai") == t(
        "error.auth", provider="openai"
    )
    hostile = plain_error(
        SimpleNamespace(status_code=401), provider="openai\nSECRET_TOKEN"
    )
    assert hostile == t("error.auth", provider="the provider")
    assert "SECRET_TOKEN" not in hostile


def test_plain_error_never_echoes_raw_error_text() -> None:
    error = Exception("Traceback (most recent call last) RPC payload secret=SECRET123")
    message = plain_error(error)
    assert message == t("error.unknown")
    assert "SECRET123" not in message
    assert "Traceback" not in message


def test_plain_error_blames_tools_only_when_tools_exist() -> None:
    class ToolError(Exception):
        pass

    error = ToolError("tool read_file failed")
    assert plain_error(error, has_tools=False) == t("error.unknown")
    assert plain_error(error, has_tools=True) == t("error.tool_failed")


def test_loggable_detail_is_single_line_and_bounded() -> None:
    detail = loggable_detail(ValueError("bad\nline\there"))
    assert "\n" not in detail
    assert "bad\\nline\\there" in detail
    assert detail.startswith("ValueError: ")

    huge = loggable_detail(Exception("x" * 5_000))
    assert len(huge) <= 2_000
    assert huge.endswith("...")

    mapping = loggable_detail({"code": "x", "message": "boom\nnow"})
    assert '"message"' in mapping and "boom\\nnow" in mapping
    assert "\n" not in mapping

    assert loggable_detail(None) == ""

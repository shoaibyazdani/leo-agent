"""Contract tests for the terminal chat (`leo chat` / `leo tui`)."""

from __future__ import annotations

import io
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import RiskLevel
from leo.core import LeoApp
from leo.interfaces import cli as cli_mod
from leo.interfaces import tui as tui_mod


def _console() -> tuple[Console, io.StringIO]:
    stream = io.StringIO()
    return Console(file=stream, force_terminal=False, width=120, highlight=False), stream


async def _mock_app() -> LeoApp:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    app = LeoApp(settings)
    await app.initialize()
    return app


def test_parse_command_recognizes_slash_forms() -> None:
    assert tui_mod.parse_command("  /approve apr_123 ") == ("approve", ["apr_123"])
    assert tui_mod.parse_command("/DENY apr_9") == ("deny", ["apr_9"])
    assert tui_mod.parse_command("/quit") == ("quit", [])
    assert tui_mod.parse_command("hello there") is None
    assert tui_mod.parse_command("/") is None
    assert tui_mod.parse_command("   ") is None


def test_tool_line_is_one_bounded_line_for_any_shape() -> None:
    assert tui_mod.tool_line("read_file", '{"path": "a.txt"}') == "Read a.txt"
    assert tui_mod.tool_line("shell", {"command": "pytest -q"}) == "Run pytest -q"
    assert tui_mod.tool_line("t", {"a": 1}) == "T"
    assert tui_mod.tool_line("t", None) == "T"
    assert tui_mod.tool_line("shell", None) == "Shell"
    long = tui_mod.tool_line("shell", {"command": "x" * 500})
    assert len(long) <= 135 and "…" in long


@pytest.mark.asyncio
async def test_turn_streams_a_complete_answer_and_tracks_conversation() -> None:
    app = await _mock_app()
    try:
        console, stream = _console()
        tui = tui_mod.ChatTUI(app, console=console)
        result = await tui.turn("hello")
        output = stream.getvalue()
        assert result.get("status") == "completed"
        assert "mock: hello" in output
        assert tui.conversation_id, "a conversation id must be assigned by run.started"
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_approve_command_resolves_as_operator_principal() -> None:
    app = await _mock_app()
    try:
        decision = await app.permissions.authorize(
            "learning:engine", "learning.note", None, RiskLevel.HIGH
        )
        assert decision.approval_id
        console, stream = _console()
        tui = tui_mod.ChatTUI(app, console=console)
        assert await tui.run_command("approve", [decision.approval_id]) is True
        rows = await app.permissions.pending_approvals()
        assert all(row["id"] != decision.approval_id for row in rows)
        assert "approved" in stream.getvalue().lower()
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_tui_presents_and_resolves_a_schedule_card_with_a_choice() -> None:
    from leo import db

    app = await _mock_app()
    try:
        card = await app.permissions.create_schedule_card(
            kind="schedule_create",
            body='Schedule "Water" (every day at 8am): Drink water.',
            proposal_digest="tui-digest",
            requested_by="chat:web",
            conversation_id="conv-tui",
        )
        console, stream = _console()
        tui = tui_mod.ChatTUI(app, console=console)

        assert await tui.run_command("approvals", []) is True
        row = await db.fetchone(
            "SELECT shown_at FROM approvals WHERE id=?", (card.approval_id,)
        )
        assert row["shown_at"], "listing the full card on the TUI is presentation"
        assert "Allow for this chat [session]" in stream.getvalue()

        assert await tui.run_command(
            "approve", [card.approval_id, "session"]
        ) is True
        row = await db.fetchone(
            "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
        )
        assert row["status"] == "approved"
        grants = await db.fetchall(
            "SELECT subject_type, subject_id FROM approval_grants"
        )
        assert [dict(item) for item in grants] == [{
            "subject_type": "conversation", "subject_id": "conv-tui"
        }]
        assert "approved" in stream.getvalue().lower()
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_unknown_command_is_answered_by_the_registry_and_approve_needs_an_id() -> None:
    app = await _mock_app()
    try:
        console, stream = _console()
        tui = tui_mod.ChatTUI(app, console=console)
        # The backend registry owns unknown names and answers with a hint.
        assert await tui.run_command("bogus", []) is True
        assert "Unknown command '/bogus'" in stream.getvalue()
        assert await tui.run_command("approve", []) is True
        assert "usage" in stream.getvalue()
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_slash_catalog_merges_registry_and_local_commands() -> None:
    app = await _mock_app()
    try:
        catalog = dict(tui_mod.slash_catalog(app))
        assert {"help", "approve", "quit"} <= set(catalog)
        # Registry commands join the same list instead of a second /help.
        registry = app.commands.catalog(principal="local", surface="cli")
        for entry in registry:
            assert entry["name"] in catalog
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_unknown_command_falls_through_to_the_backend_registry() -> None:
    app = await _mock_app()
    try:
        console, stream = _console()
        tui = tui_mod.ChatTUI(app, console=console)
        # A registry command the TUI does not special-case must still run.
        handled = await tui.run_command("commands", [])
        assert handled is True
    finally:
        await app.shutdown()


def test_completer_offers_slash_commands_only_at_the_command_word(monkeypatch: Any) -> None:
    readline = pytest.importorskip("readline")
    buffer = {"text": "/mo"}
    monkeypatch.setattr(readline, "get_line_buffer", lambda: buffer["text"])
    monkeypatch.setattr(readline, "get_endidx", lambda: len(buffer["text"]))

    tui_mod.install_completer(["help", "model", "voice"])
    assert readline.get_completer()("/mo", 0) == "/model"
    assert readline.get_completer()("/model", 1) is None  # no second match
    buffer["text"] = "/model x"
    assert readline.get_completer()("/model x", 0) is None


def test_cli_exposes_chat_and_tui_commands() -> None:
    import inspect

    from typer.main import get_command

    commands = {command.name: command for command in cli_mod.cli.registered_commands}
    assert {"chat", "tui"} <= set(commands)
    # Click builds the real help path from the command's parameter objects.
    # Rich elides long option names when it detects a narrow console (CI has
    # no TTY), so inspect the declaration rather than rendered help text.
    root = get_command(cli_mod.cli)
    runner = CliRunner()
    for name in ("chat", "tui"):
        signature = inspect.signature(commands[name].callback)
        assert "conversation" in signature.parameters
        options = [
            param for param in root.commands[name].params
            if getattr(param, "name", None) == "conversation"
        ]
        assert len(options) == 1
        assert "--conversation" in options[0].opts
        assert "-c" in options[0].opts
        # Rendered Rich help elides long option names on a non-TTY console, so
        # the declaration above is the deterministic contract. Invoke help only
        # to prove the command remains dispatchable.
        help_result = runner.invoke(cli_mod.cli, [name, "--help"])
        assert help_result.exit_code == 0


def test_cli_conversation_option_is_not_tty_width_dependent() -> None:
    """The option is declared in the command object, independent of console width."""
    from typer.main import get_command

    for width in ("30", "120"):
        help_result = CliRunner().invoke(
            cli_mod.cli, ["chat", "--help"], env={"COLUMNS": width}
        )
        assert help_result.exit_code == 0
    command = get_command(cli_mod.cli).commands["chat"]
    assert any(
        "--conversation" in getattr(param, "opts", ()) for param in command.params
    )


@pytest.mark.asyncio
async def test_stop_command_targets_the_running_conversation() -> None:
    app = await _mock_app()
    try:
        console, stream = _console()
        tui = tui_mod.ChatTUI(app, console=console, conversation_id="conv-tui")

        # Idle: nothing to stop, and no durable request is left behind.
        assert await tui.run_command("stop", []) is True
        assert "no turn is running" in stream.getvalue().lower()

        # Busy: the command writes the turn stop for this conversation.
        tui._turning = True
        assert await tui.run_command("stop", []) is True
        assert await app._turn_stop_requested("conv-tui", "2000-01-01T00:00:00+00:00")
        assert "stop requested" in stream.getvalue().lower()
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_stop_typed_while_a_turn_streams_interrupts_it() -> None:
    """The TUI keeps reading input during a turn: /stop dispatches inline."""
    import asyncio
    import time

    class _SlowApp:
        def __init__(self) -> None:
            self.stopped = asyncio.Event()

        async def initialize(self) -> None:
            return None

        async def request_turn_stop(self, conversation_id: str, requested_by: str = "") -> bool:
            self.stopped.set()
            return True

        async def ask_stream(self, text, channel="cli", subject=None, conversation_id=None):
            yield {"type": "run.started", "conversation_id": "conv-tui-stream"}
            try:
                await asyncio.wait_for(self.stopped.wait(), timeout=5)
                yield {"type": "message.finished", "content": "stopped", "status": "cancelled"}
                yield {"type": "run.finished", "status": "cancelled"}
            except asyncio.TimeoutError:
                yield {"type": "message.finished", "content": "done", "status": "completed"}
                yield {"type": "run.finished", "status": "completed"}

    calls = {"n": 0}

    def fake_input(_prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return "do something long"
        if calls["n"] == 2:
            time.sleep(0.1)  # let the turn start and claim its conversation id
            return "/stop"
        raise EOFError

    app = _SlowApp()
    console, stream = _console()
    tui = tui_mod.ChatTUI(app, console=console, input_fn=fake_input)

    assert await asyncio.wait_for(tui.run(), timeout=10) == 0
    assert app.stopped.is_set()
    output = stream.getvalue().lower()
    assert "stop requested" in output
    assert "cancelled" in output

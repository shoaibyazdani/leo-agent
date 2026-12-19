"""End-to-end tests for the interactive terminal session (no tty required).

A fake terminal captures the bottom-region drawing and a queue feeds parsed
key events, so the real session loop — composer, popup, panels, turn
rendering, approvals, steering, shell mode and shutdown — runs exactly as it
does for a human. Nothing here starts a model, a recorder or a real shell
command that could hang.
"""

from __future__ import annotations

import asyncio
import io
from typing import Any, Callable

import pytest
from rich.console import Console

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.interfaces.tui_interactive import InteractiveTUI
from leo.tui import sessions as sessions_mod
from leo.tui.approval import ApprovalPanel
from leo.tui.checkpoints import Checkpoint
from leo.tui.keys import Key
from leo.tui.render import ResponseBox, ThinkingSection
from leo.tui.terminal import Size, Terminal


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #
class _FakeTerminal(Terminal):
    """A Terminal whose StringIO streams look like a tty at a fixed width."""

    def __init__(self, width: int = 100, height: int = 30) -> None:
        out = io.StringIO()
        console = Console(
            file=out, force_terminal=True, width=width, color_system=None,
            highlight=False,
        )
        super().__init__(stdin=io.StringIO(), stdout=out, console=console)
        self._fake_size = Size(width, height)
        self.entered = False

    @property
    def interactive(self) -> bool:  # type: ignore[override]
        return True

    def size(self) -> Size:  # type: ignore[override]
        return self._fake_size

    def enter(self) -> bool:  # type: ignore[override]
        self.entered = True
        return True

    def restore(self) -> None:  # type: ignore[override]
        self.entered = False

    def start_reader(self, queue: Any, loop: Any) -> None:  # type: ignore[override]
        return None

    def output(self) -> str:
        return self.stdout.getvalue()


class _FakeApp:
    """An engine stub: scripted events, no model, no database writes."""

    def __init__(
        self,
        settings: Settings,
        *,
        script: list[dict[str, Any]] | None = None,
        block: asyncio.Event | None = None,
        content: str = "the answer",
    ) -> None:
        self.settings = settings
        self.script = script or []
        self.block = block
        self.content = content
        self.asked: list[str] = []
        self.stops: list[str] = []
        self.approvals: list[tuple[str, bool]] = []
        self.events = None
        self.registry = _Registry()
        self.skills = None
        self.agent_registry = None
        self.commands = _Commands()
        self.permissions = None

    async def initialize(self) -> None:
        return None

    async def ask_stream(
        self, text: str, channel: str = "cli", subject: Any = None,
        conversation_id: str | None = None, **kwargs: Any,
    ):
        self.asked.append(text)
        yield {"type": "run.started", "conversation_id": "conv-test"}
        for event in self.script:
            yield event
        if self.block is not None:
            await self.block.wait()
        yield {
            "type": "message.finished", "content": self.content,
            "status": "completed", "provider": "mock", "model": "mock-1",
            "usage": {"output_tokens": 12}, "reasoning_seen": False,
        }
        yield {"type": "run.finished", "status": "completed"}

    async def request_turn_stop(self, conversation_id: str, requested_by: str = "") -> bool:
        self.stops.append(conversation_id)
        return True

    async def operator_resolve_approval(self, approval_id: str, approved: bool, *, actor: str = "") -> dict[str, Any]:
        self.approvals.append((approval_id, approved))
        return {"success": True}


class _Registry:
    def list_specs(self) -> list[Any]:
        return []


class _Commands:
    def catalog(self, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def dispatch(self, text: str, **kwargs: Any) -> Any:
        return type("Result", (), {"message": ""})()


class _Driver:
    """A key source tests push into from the outside."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Key | None] = asyncio.Queue()

    def send(self, *events: Key) -> None:
        for event in events:
            self.queue.put_nowait(event)

    def done(self) -> None:
        self.queue.put_nowait(None)

    async def __call__(self) -> Key | None:
        return await self.queue.get()


def _settings(tmp_path: Any) -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    settings.display.history_file = str(tmp_path / "history")
    return settings


def _tui(tmp_path: Any, app: Any, *, width: int = 100) -> tuple[InteractiveTUI, _FakeTerminal, _Driver]:
    terminal = _FakeTerminal(width=width)
    driver = _Driver()
    tui = InteractiveTUI(app, terminal=terminal, key_source=driver)
    return tui, terminal, driver


def _text(value: str) -> list[Key]:
    return [Key(kind="text", text=char) for char in value]


async def _until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached before the timeout")


async def _run(tui: InteractiveTUI, driver: _Driver, task: asyncio.Task[Any]) -> int:
    driver.done()
    return await asyncio.wait_for(task, timeout=10)


# --------------------------------------------------------------------------- #
# banner, composer and status
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "width,colors,disabled,pixels",
    [
        (80, "truecolor", False, True),
        (24, "256", False, True),
        (23, "truecolor", False, False),
        (80, "truecolor", True, False),
        (80, "standard", False, False),
    ],
)
async def test_banner_terminal_capabilities(tmp_path, width, colors, disabled, pixels) -> None:
    terminal = _FakeTerminal(width=width)
    terminal.console = Console(
        file=terminal.stdout, force_terminal=True, color_system=colors,
        no_color=disabled, width=width, highlight=False,
    )
    tui = InteractiveTUI(_FakeApp(_settings(tmp_path)), terminal=terminal, key_source=_Driver())
    await tui._commit_banner()
    output = terminal.output()
    assert ("▄" in output) is pixels
    assert ("▽" in output) is not pixels
    if pixels:
        assert "48;" in output  # Mixed cells use a background for the lower pixel.


@pytest.mark.asyncio
async def test_banner_status_and_composer_are_visible_before_the_first_prompt(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    await _until(lambda: terminal.output() != "")
    assert await _run(tui, driver, task) == 0
    output = terminal.output()
    assert "LEO" in output
    assert "mock" in output                      # model segment in the status bar
    assert str(app.settings.root) in output       # cwd
    assert "tools" in output and "agents" in output
    assert "you ›" in output                      # the composer prompt


@pytest.mark.asyncio
async def test_slash_completion_popup_filters_and_tab_accepts(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/ap"))
    await _until(lambda: tui._popup is not None and tui._popup.visible)
    names = [item.name for item in tui._popup.items]
    assert {"approve", "approvals"} <= set(names)
    assert "/approve" in terminal.output()
    driver.send(Key(name="tab"))
    await _until(lambda: tui.composer.text.startswith("/approv"))
    assert tui.composer.text.startswith("/approv")
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_completion_popup_lists_the_new_tui_commands(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/th"))
    await _until(lambda: tui._popup is not None and tui._popup.visible)
    assert "thinking" in [item.name for item in tui._popup.items]
    driver.send(Key(name="esc"))
    await _until(lambda: tui._popup is None or not tui._popup.visible)
    driver.send(Key(name="u", ctrl=True))
    await _until(lambda: not tui.composer.text)
    driver.send(*_text("/la"))
    await _until(lambda: tui._popup is not None and tui._popup.visible)
    assert "last" in [item.name for item in tui._popup.items]
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_shift_enter_composes_one_multiline_message(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("one"), Key(name="enter", shift=True), *_text("two"), Key(name="enter"))
    await _until(lambda: bool(app.asked) and not tui._turning)
    assert app.asked == ["one\ntwo"]
    assert await _run(tui, driver, task) == 0
    assert terminal.output().count("● one") == 1


@pytest.mark.asyncio
async def test_esc_esc_discards_the_draft_and_up_recalls_it(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("draft text"))
    await _until(lambda: tui.composer.text == "draft text")
    driver.send(Key(name="esc"), Key(name="esc"))
    await _until(lambda: not tui.composer.text)
    assert "draft text" in tui.history.entries
    driver.send(Key(name="up"))
    await _until(lambda: tui.composer.text == "draft text")
    assert tui.composer.text == "draft text"
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_paste_collapses_to_a_chip_and_ctrl_p_expands_it(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    payload = "\n".join(f"line {index}" for index in range(50))
    driver.send(Key(kind="paste", text=payload))
    await _until(lambda: "pasted 50 lines" in tui.composer.display_text())
    assert "line 49" not in tui.composer.display_text()
    driver.send(Key(name="p", ctrl=True))
    await _until(lambda: "line 49" in tui.composer.text)
    assert "line 49" in tui.composer.text
    await _run(tui, driver, task)


# --------------------------------------------------------------------------- #
# turns, steering, approvals
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_midturn_steer_is_applied_inline_and_never_queued(tmp_path, monkeypatch) -> None:
    corrections: list[str] = []

    async def fake_steer(app, conversation_id, correction, *, source="tui"):
        corrections.append(correction)
        return {"ok": True, "steer_id": "steer-1", "error": None}

    monkeypatch.setattr("leo.tui.steer.steer_turn", fake_steer)
    release = asyncio.Event()
    app = _FakeApp(_settings(tmp_path), block=release)
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("do work"), Key(name="enter"))
    await _until(lambda: tui._turning and bool(tui.conversation_id))
    driver.send(*_text("/steer focus on tests"), Key(name="enter"))
    await _until(lambda: corrections == ["focus on tests"])
    assert tui._queued == []
    assert "steering the running turn" in terminal.output()
    release.set()
    await _until(lambda: not tui._turning)
    await _run(tui, driver, task)
    assert corrections == ["focus on tests"]


@pytest.mark.asyncio
async def test_approval_panel_digit_decides_as_operator(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)
    panel = ApprovalPanel.from_payload({
        "approval_id": "apr_1", "title": "Approval needed",
        "body": "rm -rf ./build", "choices": ["approve", "deny"], "jobs": [],
    })
    tui._approvals.append(panel)
    driver.send(Key(kind="text", text="1"))
    await _until(lambda: bool(app.approvals))
    assert app.approvals == [("apr_1", True)]
    assert tui._approvals == []
    assert "approved apr_1" in terminal.output()
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_tell_instead_steers_before_denying(tmp_path, monkeypatch) -> None:
    order: list[str] = []

    async def fake_steer(app, conversation_id, correction, *, source="tui"):
        order.append(f"steer:{correction}")
        return {"ok": True, "steer_id": "s1", "error": None}

    monkeypatch.setattr("leo.tui.steer.steer_turn", fake_steer)

    class TellApp(_FakeApp):
        async def operator_resolve_approval(self, approval_id, approved, *, actor=""):
            order.append(f"resolve:{approved}")
            return {"success": True}

    app = TellApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    tui.conversation_id = "conv-test"
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)
    tui._approvals.append(ApprovalPanel.from_payload({
        "approval_id": "apr_tell", "body": "rm -rf build",
        "choices": ["approve", "deny"], "jobs": [],
    }))
    driver.send(Key(name="tab"), *_text("use npm run build"), Key(name="enter"))
    await _until(lambda: len(order) >= 2)
    assert order == ["steer:use npm run build", "resolve:False"]
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_untouched_approval_denies_and_esc_denies(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)

    # A stray Enter on an untouched panel must deny, not approve.
    tui._approvals.append(ApprovalPanel.from_payload({
        "approval_id": "apr_enter", "body": "rm -rf build",
        "choices": ["approve", "deny"], "jobs": [],
    }))
    driver.send(Key(name="enter"))
    await _until(lambda: ("apr_enter", False) in app.approvals)

    # Esc is a deny too: it must resolve the held approval, not just hide it.
    tui._approvals.append(ApprovalPanel.from_payload({
        "approval_id": "apr_esc", "body": "rm -rf build",
        "choices": ["approve", "deny"], "jobs": [],
    }))
    driver.send(Key(name="esc"))
    await _until(lambda: ("apr_esc", False) in app.approvals)
    assert app.approvals == [("apr_enter", False), ("apr_esc", False)]
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_update_opens_a_confirmation_and_esc_cancels(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)
    driver.send(*_text("/update"), Key(name="enter"))
    await _until(lambda: tui._panel is not None)
    output = terminal.output()
    assert "Update LEO" in output
    assert "Update Now" in output and "Cancel" in output
    driver.send(Key(name="esc"))
    await _until(lambda: tui._panel is None)
    assert "update cancelled" in terminal.output()
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_update_confirmation_runs_the_command_only_on_apply(tmp_path, monkeypatch) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    calls: list[tuple[str, list[str]]] = []

    async def fake_run(name: str, args: list[str]) -> None:
        calls.append((name, list(args)))

    monkeypatch.setattr(tui, "_run_command_captured", fake_run)
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)
    driver.send(*_text("/update apply"), Key(name="enter"))
    await _until(lambda: tui._panel is not None)
    driver.send(Key(name="enter"))  # the default choice is Update Now
    await _until(lambda: calls == [("update", ["apply"])])
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_update_check_is_not_gated_by_the_confirmation(tmp_path, monkeypatch) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    calls: list[tuple[str, list[str]]] = []

    async def fake_run(name: str, args: list[str]) -> None:
        calls.append((name, list(args)))

    monkeypatch.setattr(tui, "_run_command_captured", fake_run)
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)
    driver.send(*_text("/update check"), Key(name="enter"))
    await _until(lambda: calls == [("update", ["check"])])
    assert tui._panel is None
    await _run(tui, driver, task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    ["/update check yes", "/update status apply", "/update channel apply", "/update history apply"],
)
async def test_update_confirmation_catches_an_apply_token_after_a_read_only_verb(
    tmp_path, monkeypatch, command
) -> None:
    # The backend parser scans every token, so a read-only verb first does not
    # make the invocation read-only. The gate must reach the same verdict.
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    calls: list[tuple[str, list[str]]] = []

    async def fake_run(name: str, args: list[str]) -> None:
        calls.append((name, list(args)))

    monkeypatch.setattr(tui, "_run_command_captured", fake_run)
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)
    driver.send(*_text(command), Key(name="enter"))
    await _until(lambda: tui._panel is not None)
    assert calls == []
    driver.send(Key(name="esc"))
    await _until(lambda: tui._panel is None)
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_update_confirmation_cancel_by_number_never_runs_the_command(tmp_path, monkeypatch) -> None:
    # Issue #372: the card is the only gate before an install. Choosing Cancel
    # (number 2) must close it without dispatching /update.
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    calls: list[tuple[str, list[str]]] = []

    async def fake_run(name: str, args: list[str]) -> None:
        calls.append((name, list(args)))

    monkeypatch.setattr(tui, "_run_command_captured", fake_run)
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)
    driver.send(*_text("/update apply"), Key(name="enter"))
    await _until(lambda: tui._panel is not None)
    driver.send(*_text("2"))  # Cancel
    await _until(lambda: tui._panel is None)
    assert calls == []
    assert "update cancelled" in terminal.output()
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_esc_timer_resets_when_the_operator_types(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(Key(name="esc"), *_text("still here"), Key(name="esc"))
    await _until(lambda: tui.composer.text == "still here")
    assert tui.composer.text == "still here"
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_ctrl_u_kills_the_line_when_nothing_is_queued(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("discard me"))
    await _until(lambda: tui.composer.text == "discard me")
    driver.send(Key(name="u", ctrl=True))
    await _until(lambda: tui.composer.text == "")
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_queue_edit_is_saved_back_to_the_queue(tmp_path) -> None:
    release = asyncio.Event()
    app = _FakeApp(_settings(tmp_path), block=release)
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("first"), Key(name="enter"))
    await _until(lambda: tui._turning)
    driver.send(*_text("second"), Key(name="enter"))
    await _until(lambda: tui._queued == ["second"])
    driver.send(*_text("/queue"), Key(name="enter"))
    await _until(lambda: tui._panel is not None)
    driver.send(Key(name="enter"))        # begin edit
    driver.send(*_text(" edited"))
    driver.send(Key(name="enter"))        # save edit
    await _until(lambda: tui._queued == ["second edited"])
    driver.send(Key(name="esc"))
    release.set()
    await _until(lambda: not tui._turning)
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_shutdown_does_not_start_a_queued_message(tmp_path) -> None:
    release = asyncio.Event()
    app = _FakeApp(_settings(tmp_path), block=release)
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("first"), Key(name="enter"))
    await _until(lambda: tui._turning)
    driver.send(*_text("second"), Key(name="enter"))
    await _until(lambda: tui._queued == ["second"])
    driver.done()
    assert await asyncio.wait_for(task, timeout=10) == 0
    await asyncio.sleep(0.2)
    assert app.asked == ["first"]


@pytest.mark.asyncio
async def test_ctrl_g_restarts_the_key_reader(tmp_path, monkeypatch) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    calls = {"start": 0}
    original = terminal.start_reader

    def counting_start(queue, loop):
        calls["start"] += 1
        original(queue, loop)

    monkeypatch.setattr(terminal, "start_reader", counting_start)
    monkeypatch.setattr("leo.interfaces.tui_interactive.subprocess.call", lambda *a, **k: 0)
    monkeypatch.setenv("EDITOR", "true")
    tui._keys = asyncio.Queue()
    await tui._open_editor()
    assert calls["start"] == 1  # suspend stopped the reader; the editor restart restored it
    assert tui._exit_requested is False


def test_bottom_region_never_exceeds_the_viewport(tmp_path) -> None:
    terminal = _FakeTerminal(width=60, height=10)
    driver = _Driver()
    app = _FakeApp(_settings(tmp_path))
    tui = InteractiveTUI(app, terminal=terminal, key_source=driver)
    tui._approvals.append(ApprovalPanel.from_payload({
        "approval_id": "apr_big",
        "body": "line\n" * 40,
        "choices": ["approve", "deny"],
        "jobs": [{"index": i, "name": f"job {i}", "status": "pending"} for i in range(1, 41)],
    }))
    tui._draw()
    assert len(tui.screen.bottom) <= terminal.size().height - 1
    # A resize must clear at the old width and repaint at the new one.
    terminal._fake_size = Size(40, 12)
    tui._draw()
    assert len(tui.screen.bottom) <= 11


@pytest.mark.asyncio
async def test_turn_error_is_plain_language(tmp_path) -> None:
    app = _FakeApp(
        _settings(tmp_path),
        script=[{"type": "error", "message": "429 Too Many Requests"}],
    )
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("hello"), Key(name="enter"))
    await _until(lambda: bool(app.asked) and not tui._turning)
    assert await _run(tui, driver, task) == 0
    output = terminal.output()
    assert "rate-limiting" in output
    assert "Traceback" not in output


@pytest.mark.asyncio
async def test_busy_indicator_rotates_while_a_turn_runs(tmp_path) -> None:
    release = asyncio.Event()
    app = _FakeApp(_settings(tmp_path), block=release)
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("work"), Key(name="enter"))
    await _until(lambda: tui._turning)
    await asyncio.sleep(0.35)
    output = terminal.output()
    assert any(face in output for face in "◐◓◑◒")
    release.set()
    await _until(lambda: not tui._turning)
    await _run(tui, driver, task)


# --------------------------------------------------------------------------- #
# panels
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_ctrl_o_opens_the_model_picker_and_esc_closes_it(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(Key(name="o", ctrl=True))
    await _until(lambda: tui._panel is not None)
    assert "Providers" in terminal.output()
    driver.send(Key(name="esc"))
    await _until(lambda: tui._panel is None)
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_ctrl_x_lists_sessions_and_enter_resumes(tmp_path, monkeypatch) -> None:
    async def fake_recent(limit: int = 10, **kwargs: Any) -> list[Any]:
        return [sessions_mod.SessionRow(id="conv-a", subject="first", preview="hello", messages=2)]

    monkeypatch.setattr("leo.tui.sessions.recent_conversations", fake_recent)
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(Key(name="x", ctrl=True))
    await _until(lambda: tui._panel is not None)
    assert "first" in terminal.output()
    driver.send(Key(name="enter"))
    await _until(lambda: tui.conversation_id == "conv-a")
    assert tui.conversation_id == "conv-a"
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_ctrl_t_shows_live_agents(tmp_path, monkeypatch) -> None:
    async def fake_activity(*, limit: int = 50, **kwargs: Any) -> dict[str, Any]:
        return {"agents": [{
            "agent_id": "agent-1", "role": "reviewer", "status": "recent",
            "prompt_excerpt": "checking the diff",
        }]}

    monkeypatch.setattr("leo.agents.activity.list_activity", fake_activity)
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(Key(name="t", ctrl=True))
    await _until(lambda: tui._panel is not None)
    assert "reviewer" in terminal.output()
    driver.send(Key(name="esc"))
    await _until(lambda: tui._panel is None)
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_checkpoints_list_and_rewind_fork(tmp_path, monkeypatch) -> None:
    async def fake_list(conversation_id: str, *, limit: int = 20) -> list[Checkpoint]:
        return [Checkpoint(id=7, conversation_id=conversation_id, upto_message_id=42,
                           label="before refactor", created_at="2026-12-11T09:00:00Z")]

    async def fake_fork(conversation_id: str, boundary: int, **kwargs: Any) -> str | None:
        assert boundary == 42
        return "conv-fork"

    monkeypatch.setattr("leo.tui.checkpoints.list_checkpoints", fake_list)
    monkeypatch.setattr("leo.tui.checkpoints.fork_from_checkpoint", fake_fork)
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    tui.conversation_id = "conv-test"
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/checkpoints"), Key(name="enter"))
    await _until(lambda: "before refactor" in terminal.output())
    driver.send(*_text("/rewind 1"), Key(name="enter"))
    await _until(lambda: tui.conversation_id == "conv-fork")
    assert tui.conversation_id == "conv-fork"
    await _run(tui, driver, task)


# --------------------------------------------------------------------------- #
# resume, shell and exit
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_resume_lists_recent_and_a_bare_number_resumes(tmp_path, monkeypatch) -> None:
    async def fake_recent(limit: int = 10, **kwargs: Any) -> list[Any]:
        return [
            sessions_mod.SessionRow(id="conv-1", subject="one", preview="p1"),
            sessions_mod.SessionRow(id="conv-2", subject="two", preview="p2"),
        ]

    monkeypatch.setattr("leo.tui.sessions.recent_conversations", fake_recent)
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/resume"), Key(name="enter"))
    await _until(lambda: "Recent conversations" in terminal.output())
    driver.send(Key(kind="text", text="2"), Key(name="enter"))
    await _until(lambda: tui.conversation_id == "conv-2")
    assert tui.conversation_id == "conv-2"
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_shell_mode_runs_without_starting_a_turn(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("!printf shell-ok"), Key(name="enter"))
    await _until(lambda: "shell-ok" in terminal.output())
    assert app.asked == []
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_double_ctrl_c_exits_the_session(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    await _until(lambda: tui._keys is not None)
    driver.send(Key(name="c", ctrl=True), Key(name="c", ctrl=True))
    assert await asyncio.wait_for(task, timeout=10) == 0


@pytest.mark.asyncio
async def test_quit_command_exits_the_session(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/quit"), Key(name="enter"))
    assert await asyncio.wait_for(task, timeout=10) == 0


@pytest.mark.asyncio
async def test_model_picker_walks_three_stages_and_applies_the_choice(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(Key(name="o", ctrl=True))
    await _until(lambda: tui._panel is not None and tui._panel.panel.stage == "provider")
    driver.send(Key(name="enter"))       # provider -> model
    await _until(lambda: tui._panel.panel.stage == "model")
    driver.send(Key(name="enter"))       # model -> effort
    await _until(lambda: tui._panel.panel.stage == "effort")
    driver.send(Key(name="enter"))       # effort -> ModelChoice
    await _until(lambda: tui._panel is None)
    assert app.settings.models.default == "mock"
    assert app.settings.models.providers["mock"].model == "mock-1"
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_ctrl_k_dequeues_a_queued_message(tmp_path) -> None:
    release = asyncio.Event()
    app = _FakeApp(_settings(tmp_path), block=release)
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("first"), Key(name="enter"))
    await _until(lambda: tui._turning)
    driver.send(*_text("second"), Key(name="enter"))
    await _until(lambda: tui._queued == ["second"])
    driver.send(Key(name="k", ctrl=True))
    await _until(lambda: tui._queued == [])
    assert "dequeued: second" in terminal.output()
    release.set()
    await _until(lambda: not tui._turning)
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_palette_filters_and_inserts_a_command(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/palette"), Key(name="enter"))
    await _until(lambda: tui._panel is not None)
    driver.send(*_text("skin"))
    driver.send(Key(name="enter"))
    await _until(lambda: tui._panel is None and tui.composer.text.startswith("/skin"))
    assert tui.composer.text.startswith("/skin")
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_skin_switch_recolours_the_surface(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/skin mono"), Key(name="enter"))
    await _until(lambda: tui.theme.name == "mono")
    assert app.settings.display.skin == "mono"
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_draft_stash_parks_and_restores_a_message(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("remember this"))
    await _until(lambda: tui.composer.text == "remember this")
    driver.send(Key(name="s", ctrl=True))
    await _until(lambda: not tui.composer.text and bool(tui._drafts.drafts))
    driver.send(Key(name="s", ctrl=True))
    await _until(lambda: tui._panel is not None)
    driver.send(Key(name="enter"))
    await _until(lambda: tui.composer.text == "remember this")
    await _run(tui, driver, task)


@pytest.mark.asyncio
async def test_checkpoint_is_saved_on_demand_and_before_a_turn(tmp_path, monkeypatch) -> None:
    saved: list[tuple[str, str]] = []

    async def fake_save(conversation_id: str, *, label: str = ""):
        saved.append((conversation_id, label))
        return Checkpoint(id=len(saved), conversation_id=conversation_id,
                          upto_message_id=1, label=label, created_at="2026-12-11T09:00:00Z")

    monkeypatch.setattr("leo.tui.checkpoints.save_checkpoint", fake_save)
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    tui.conversation_id = "conv-test"
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/checkpoint"), Key(name="enter"))
    await _until(lambda: len(saved) == 1)
    await _until(lambda: "checkpoint 1 saved" in terminal.output())
    # The next turn snapshots the boundary it starts from.
    driver.send(*_text("hello"), Key(name="enter"))
    await _until(lambda: len(saved) == 2 and not tui._turning)
    assert saved[1][0] == "conv-test" and saved[1][1] == "hello"
    await _run(tui, driver, task)


# --------------------------------------------------------------------------- #
# #253 follow-ups: steer copy, answer box, thinking, /last, status, R23
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_idle_steer_says_queued_not_steering(tmp_path, monkeypatch) -> None:
    async def fake_steer(app, conversation_id, correction, *, source="tui"):
        return {"ok": True, "steer_id": "steer-1", "error": None}

    monkeypatch.setattr("leo.tui.steer.steer_turn", fake_steer)
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    tui.conversation_id = "conv-test"
    await tui._steer_command(["focus", "on", "tests"])
    assert "queued for the next model step" in terminal.output()
    assert "steering the running turn" not in terminal.output()


def test_commit_keeps_answer_box_when_markdown_on(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    assert tui._markdown_on()  # the default path is the one that lost the box
    box = ResponseBox(tui.theme, markdown=True, timestamp="11:38")
    box.set_text("the answer")
    tui._box = box
    tui._final = {
        "status": "completed", "provider": "mock", "model": "mock-1",
        "usage": {"output_tokens": 12},
    }
    tui._commit_turn_tail()
    output = terminal.output()
    assert "╭─" in output and "╰" in output
    assert "LEO" in output and "the answer" in output


def test_commit_respects_collapsed_thinking(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    thinking = ThinkingSection(tui.theme)
    thinking.add("let me think about this")
    thinking.collapse()
    tui._thinking = thinking
    box = ResponseBox(tui.theme, markdown=True, timestamp="11:38")
    box.set_text("the answer")
    tui._box = box
    tui._final = {
        "status": "completed", "provider": "mock", "model": "mock-1",
        "usage": {"output_tokens": 12},
    }
    tui._commit_turn_tail()
    output = terminal.output()
    assert "Thinking (" in output
    assert "let me think about this" not in output


def test_last_command_reshows_the_answer(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    tui.conversation_id = "conv-test"
    tui._last_answer_text = "the answer"
    tui._last_answer_stamp = "11:38"
    tui._last_answer_conversation = "conv-test"
    tui._last_command()
    output = terminal.output()
    assert "╭─" in output and "╰" in output
    assert "the answer" in output

    tui2, terminal2, _ = _tui(tmp_path, app)
    tui2._last_command()
    assert "no finished answer yet" in terminal2.output()

    # After switching conversation there is no last answer here yet: /last
    # must not re-show the previous conversation's answer.
    tui._switch_conversation("conv-other")
    tui._last_command()
    assert "no finished answer yet" in terminal.output()


def test_pre_turn_status_shows_zero_percent_context_bar(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    line = tui._status_line(100)
    assert "[░░░░░░░░░░] 0%" in line.plain


@pytest.mark.asyncio
async def test_ctrl_y_collapses_the_live_thinking_section(tmp_path) -> None:
    release = asyncio.Event()
    app = _FakeApp(
        _settings(tmp_path), block=release,
        script=[{"type": "thinking.delta", "delta": "let me think"}],
    )
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("do work"), Key(name="enter"))
    await _until(lambda: tui._thinking is not None and tui._thinking.expanded)
    driver.send(Key(name="y", ctrl=True))
    await _until(lambda: tui._thinking is not None and not tui._thinking.expanded)
    release.set()
    await _until(lambda: not tui._turning)
    assert await _run(tui, driver, task) == 0


@pytest.mark.asyncio
async def test_approval_fallback_prefers_the_full_command(tmp_path, monkeypatch) -> None:
    import json

    row = {
        "metadata": json.dumps({
            "command": "rm -rf ./build --force",
            "command_preview": "rm -rf ./build…",
        }),
        "reason": "shell",
        "action": "shell",
        "expires_at": None,
    }

    class _FakeDB:
        async def fetchone(self, *args, **kwargs):
            return row

    def boom(_row):
        raise ValueError("cannot project")

    monkeypatch.setattr("leo.interfaces.tui_interactive.db", _FakeDB())
    monkeypatch.setattr("leo.interfaces.tui_interactive.card_from_row", boom)
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    await tui._open_tool_approval({"approval_id": "apr_x"})
    assert len(tui._approvals) == 1
    assert tui._approvals[0].body == "rm -rf ./build --force"


@pytest.mark.asyncio
async def test_approval_fallback_shows_the_preview_for_new_rows(tmp_path, monkeypatch) -> None:
    """New rows store only command_preview (the full command is unredacted
    and deliberately never persisted), so for a new approval the fallback
    shows the preview. That is the stored limit, not a lookup bug."""
    import json

    row = {
        "metadata": json.dumps({"command_preview": "rm -rf ./build…"}),
        "reason": "shell",
        "action": "shell",
        "expires_at": None,
    }

    class _FakeDB:
        async def fetchone(self, *args, **kwargs):
            return row

    def boom(_row):
        raise ValueError("cannot project")

    monkeypatch.setattr("leo.interfaces.tui_interactive.db", _FakeDB())
    monkeypatch.setattr("leo.interfaces.tui_interactive.card_from_row", boom)
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    await tui._open_tool_approval({"approval_id": "apr_y"})
    assert len(tui._approvals) == 1
    assert tui._approvals[0].body == "rm -rf ./build…"

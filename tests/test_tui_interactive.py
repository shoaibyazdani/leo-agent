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
async def test_skin_switch_recolours_the_surface(tmp_path) -> None:
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("/skin mono"), Key(name="enter"))
    await _until(lambda: tui.theme.name == "mono")
    assert app.settings.display.skin == "mono"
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

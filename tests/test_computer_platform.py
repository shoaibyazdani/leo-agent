"""The desktop platform layer: event planning, mapping, executor, session, tools.

Every OS seam has a fake (a recording input backend, a capture that returns a
plain image, an injectable front-app reader), so the whole operator runs end
to end without touching the pointer or the keyboard.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from leo.computer import (
    Command,
    Operator,
    OperatorConfig,
    SafetyGate,
    parse_line,
)
from leo.computer.decide.fake import FakeDecider
from leo.computer.killswitch import KillSwitch
from leo.computer.types import DisplayGeometry, Frame
from leo.integrations.desktop import DesktopSession, PlatformBackends, dry_run_backends
from leo.integrations.desktop.events import HeldState, plan_events
from leo.integrations.desktop.executor import Executor
from leo.integrations.desktop.focus import bring_to_front
from leo.integrations.desktop.mapping import Mapping
from leo.integrations.desktop.quartz_backend import DryRunBackend

DISPLAY = DisplayGeometry(1, 0.0, 0.0, 1280.0, 800.0, scale=1.0)
FRAME = Frame(jpeg=b"jpeg", width=1280, height=800, t=0.0, display=DISPLAY)


def cmd(line: str) -> Command:
    parsed = parse_line(line)
    assert isinstance(parsed, Command), parsed
    return parsed


def events(line: str, held: HeldState | None = None):
    held = held or HeldState()
    return plan_events(cmd(line), Mapping.for_frame(FRAME), held), held


# -- mapping ---------------------------------------------------------------


def test_mapping_round_trips_and_handles_retina_points():
    m = Mapping.for_frame(FRAME)
    # centre pixel -> point, and back
    gx, gy = m.to_global(640, 400)
    assert (gx, gy) == (640.5, 400.5)
    assert m.to_shot(gx, gy) == (640, 400)
    assert m.to_shot(-5, 10) is None  # off this display


def test_mapping_is_clamped_to_the_screenshot():
    m = Mapping.for_frame(FRAME)
    assert m.to_global(-100, 5000) == (0.5, 799.5)


# -- event planning (pure) -------------------------------------------------


def test_click_plans_move_then_press_release():
    evs, _ = events("click 10 20")
    assert [e.kind for e in evs] == ["mouse_move", "mouse_down", "mouse_up"]
    assert evs[0].x == 10.5 and evs[0].y == 20.5


def test_hold_and_release_track_state():
    held = HeldState()
    evs, held = events("hold shift", held)
    assert [e.kind for e in evs] == ["key_down"] and held.keys == ["shift"]
    evs, held = events("release shift", held)
    assert [e.kind for e in evs] == ["key_up"] and held.keys == []


def test_typing_is_chunked_unicode():
    evs, _ = events('type "' + "x" * 45 + '"')
    assert [e.kind for e in evs] == ["unicode", "unicode", "unicode"]


def test_pointer_command_needs_a_frame_mapping():
    with pytest.raises(ValueError):
        plan_events(cmd("click 1 2"), None, HeldState())


# -- executor --------------------------------------------------------------


async def test_executor_posts_to_the_backend_and_tracks_held_keys():
    backend = DryRunBackend()
    ex = Executor(backend, SimpleNamespace(now=lambda: 0.0), KillSwitch(), live=False)
    result = await ex.execute(cmd("hold cmd"), FRAME)
    assert not result.error
    assert [e.kind for e in backend.posted] == ["key_down"]
    await ex.execute(cmd("press t"), FRAME)
    assert [e.kind for e in backend.posted] == ["key_down", "key_down", "key_up"]
    ex.release_all()
    assert backend.posted[-1].kind == "key_up"


async def test_killswitch_stops_between_events():
    backend = DryRunBackend()
    ks = KillSwitch()
    ex = Executor(backend, SimpleNamespace(now=lambda: 0.0), ks, live=False)

    class Stopping(DryRunBackend):
        def post(self, e):
            super().post(e)
            if e.kind == "mouse_down":
                ks.trigger("test")

    ex.backend = Stopping()
    result = await ex.execute(cmd("click 5 5"), FRAME)
    assert result.error == "stopped by kill switch"


# -- session ---------------------------------------------------------------


# Pillow is an optional dependency (the `computer` extra). Only a test that
# actually grabs/encodes a frame needs it: FakeCapture.grab imports it then,
# and those tests skip where it is missing (CI's plain install). Everything
# else in this file runs everywhere.
def _pil():
    """Skip the calling test when Pillow (the optional `computer` extra) is
    not installed. CI's plain install has no Pillow."""
    try:
        import PIL  # noqa: F401
    except ImportError:
        pytest.skip("Pillow is not installed (the `computer` extra)")


class FakeCapture:
    name = "fake"

    def grab(self, display, max_edge):
        _pil()
        from PIL import Image

        return Image.new("RGB", (1280, 800), (20, 30, 40))


def fake_backends():
    """The dry-run input seam with a fake capture: no real screen is read."""
    backends = dry_run_backends(DISPLAY)
    return PlatformBackends(
        display=backends.display,
        input=backends.input,
        front=None,
        capture=FakeCapture(),
        killswitch=backends.killswitch,
    )


async def test_a_session_captures_frames_and_executes_on_the_dry_run_backend():
    _pil()  # capture needs Pillow; skip cleanly without it
    backends = fake_backends()
    session = DesktopSession(backends, live=False).start()
    try:
        frame = await session.frame()
        assert frame.width <= 1280 and frame.jpeg
        result = await session.execute(cmd("move 10 10"), dry_run=True)
        assert result.ok
        assert [e.kind for e in backends.input.posted] == ["mouse_move"]
    finally:
        session.stop()


def test_dry_run_backends_describe_themselves():
    assert dry_run_backends(DISPLAY).describe() == {
        "input": "dry-run",
        "capture": "dry-run",
        "front": "none",
    }


# -- front app (injected fake) ---------------------------------------------


class FakeFront:
    def __init__(self, front_pid: int | None, activate: bool = True) -> None:
        self.pid = front_pid
        self.can_activate = activate
        self.activated: list[int] = []
        self.opened: list[int] = []

    def front_pid(self):
        return self.pid

    def activate(self, pid):
        self.activated.append(pid)
        if self.can_activate:
            self.pid = pid
            return True
        return False

    def open_app(self, pid):
        self.opened.append(pid)
        self.pid = pid
        return True


def test_bring_to_front_reads_back_the_target():
    front = FakeFront(1, activate=False)
    assert bring_to_front(front, 2, timeout_s=0.01, poll_s=0.001) == "open"
    assert front.opened == [2]


def test_bring_to_front_is_already_when_it_is_frontmost():
    front = FakeFront(7)
    assert bring_to_front(front, 7, timeout_s=0.01, poll_s=0.001) == "already"


# -- operator + session, end to end ---------------------------------------


class ScriptedProvider:
    name = "scripted"

    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.requests = []

    async def complete(self, request):  # pragma: no cover
        raise NotImplementedError

    async def stream(self, request):
        self.requests.append(request)
        reply = self.replies[min(len(self.requests) - 1, len(self.replies) - 1)]
        for i in range(0, len(reply), 5):
            yield reply[i : i + 5]


async def test_the_operator_drives_a_real_session_in_dry_run():
    _pil()  # capture needs Pillow; skip cleanly without it
    backends = fake_backends()
    session = DesktopSession(backends, live=False).start()
    try:
        gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")
        operator = Operator(
            ScriptedProvider(['click 100 200\nmove 5 6\ndone "ok"\n']),
            _SessionAdapter(session),
            gate=gate,
            config=OperatorConfig(max_turns=1, dry_run=True),
        )
        result = await operator.run("click something")
        assert result.status == "done" and result.summary == "ok"
        assert [e.kind for e in backends.input.posted] == [
            "mouse_move",
            "mouse_down",
            "mouse_up",
            "mouse_move",
        ]
    finally:
        session.stop()


class _SessionAdapter:
    """The operator's DesktopBackend protocol over a DesktopSession."""

    dry_run = True

    def __init__(self, session: DesktopSession) -> None:
        self.session = session

    async def frame(self):
        return await self.session.frame()

    async def elements(self):
        return None

    async def execute(self, command, *, dry_run=False):
        from leo.computer.loop import ExecResult

        result = await self.session.execute(command, dry_run=dry_run)
        return ExecResult(result.ok, result.detail)


# -- registered tools ------------------------------------------------------


@pytest.mark.skipif(
    sys.platform not in ("darwin", "win32"), reason="no desktop backend on this OS"
)
async def test_desktop_tools_register_and_run_through_the_executor(policy_env):
    from leo.contracts import ToolCall
    from leo.events import EventBus
    from leo.tools.desktop_tools import TOOL_NAMES, register
    from leo.tools.executor import ToolExecutorImpl
    from leo.tools.registry import ToolRegistry

    registry = ToolRegistry()
    assert register(registry) == list(TOOL_NAMES)
    events = EventBus()
    executor = ToolExecutorImpl(
        registry, policy_env.permissions, events, policy_env.settings
    )
    call = ToolCall(
        name="computer_move",
        arguments={"x": 10, "y": 20},
        actor="operator",
        dry_run=False,
    )
    # This check stays non-live (and needs no Quartz): live is on by default now,
    # so it is turned off explicitly for the call.
    policy_env.settings.computer.live_actions = False
    result = await executor.execute(call)
    assert result.success
    # Live off: the session recorded the event instead of posting it.
    assert result.output["executed"] is False
    assert "1 event" in result.output["detail"]


@pytest.fixture
async def policy_env(tmp_path, monkeypatch):
    from leo import db
    from leo.config import Settings
    from leo.events import EventBus
    from leo.security.permissions import PermissionManagerImpl

    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    return SimpleNamespace(
        settings=settings,
        permissions=PermissionManagerImpl(settings, EventBus()),
        tmp_path=tmp_path,
    )


# -- review blockers -------------------------------------------------------


class RecordingLiveBackend(DryRunBackend):
    """Stands in for Quartz/SendInput: it is a *live* backend that records."""

    name = "recording-live"


async def test_a_dry_run_on_a_live_session_posts_nothing():
    """The operator contract: dry_run means the input backend is never touched,
    even when the session itself is live."""
    backends = PlatformBackends(
        display=DISPLAY,
        input=RecordingLiveBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    # A live session without an interrupt monitor (injected: no real event tap
    # in tests) and without capture.
    session = DesktopSession(
        backends, live=True, capture=False, interrupt=False
    ).start()
    try:
        result = await session.execute(cmd("click 10 10"), dry_run=True)
        assert result.ok
        assert backends.input.posted == []  # nothing was posted
        assert "recorded" in result.detail
        # A live, non-dry execute does post.
        result = await session.execute(cmd("click 10 10"), dry_run=False)
        assert result.ok and len(backends.input.posted) == 3
    finally:
        session.stop()


async def test_the_input_monitor_feeds_the_kill_switch_and_the_counter():
    from leo.integrations.desktop.interrupt import ESC_KEYCODE, UserInputMonitor

    ks = KillSwitch()
    killed: list[bool] = []
    m = UserInputMonitor(ks, on_kill=lambda: killed.append(True))
    m.handle("key_down", 0x41, tagged=False, now=10.0)  # a user key
    assert m.user_events == 1
    m.handle("key_down", 0x41, tagged=True, now=10.1)  # our own injection: ignored
    assert m.user_events == 1
    m.handle("key_down", ESC_KEYCODE, tagged=False, now=20.0)
    assert not ks.stopped
    m.handle("key_down", ESC_KEYCODE, tagged=False, now=20.5)  # twice within 1 s
    assert ks.stopped and killed == [True]


def test_linux_is_not_registered_without_a_backend(monkeypatch):
    from leo.integrations.desktop import tools as desktop_tools

    monkeypatch.setattr(desktop_tools.sys, "platform", "linux")
    assert (
        desktop_tools.register_computer_tools(
            SimpleNamespace(register=lambda *a, **k: None)
        )
        == []
    )


async def test_a_dry_hold_and_release_never_post_or_track_held_state():
    """A dry run must not mutate held state: otherwise a later release_all
    would let go of keys the host never pressed."""
    backends = PlatformBackends(
        display=DISPLAY,
        input=RecordingLiveBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    session = DesktopSession(
        backends, live=True, capture=False, interrupt=False
    ).start()
    try:
        await session.execute(cmd("hold cmd"), dry_run=True)
        await session.execute(cmd("release cmd"), dry_run=True)
        assert backends.input.posted == []
        assert session.executor.held.keys == []
        session.executor.release_all()
        assert backends.input.posted == []
    finally:
        session.stop()


async def test_a_dry_run_reports_injected_false():
    backends = PlatformBackends(
        display=DISPLAY,
        input=RecordingLiveBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    session = DesktopSession(
        backends, live=True, capture=False, interrupt=False
    ).start()
    try:
        result = await session.executor.execute(cmd("click 1 1"), FRAME, post=False)
        assert result.injected is False
    finally:
        session.stop()


def test_a_live_session_fails_closed_when_the_monitor_cannot_start(monkeypatch):
    from leo.integrations.desktop import interrupt

    def broken(self):
        self.error = "could not create event tap"
        return self

    monkeypatch.setattr(interrupt.UserInputMonitor, "start", broken)
    backends = PlatformBackends(
        display=DISPLAY,
        input=RecordingLiveBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    with pytest.raises(RuntimeError, match="input monitor unavailable"):
        DesktopSession(backends, live=True, capture=False).start()


def test_esc_twice_releases_held_keys_and_reports_killed():
    backends = PlatformBackends(
        display=DISPLAY,
        input=RecordingLiveBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    session = DesktopSession(backends, live=True, capture=False, interrupt=False)
    session.executor.held.keys.append("cmd")
    session._on_kill()
    assert session.killed is True
    # release_all posted the key_up for the held key
    assert [e.kind for e in backends.input.posted] == ["key_up"]


def test_type_chunks_never_split_a_surrogate_pair():
    from leo.integrations.desktop.events import _utf16_chunks

    text = "a😀" * 30
    chunks = _utf16_chunks(text)
    assert "".join(chunks) == text
    assert all(len(c.encode("utf-16-le")) // 2 <= 20 for c in chunks)


async def test_a_dry_frame_session_captures_a_real_image():
    _pil()  # capture needs Pillow; skip cleanly without it
    backends = PlatformBackends(
        display=DISPLAY,
        input=DryRunBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    session = DesktopSession(backends, live=False, capture=True).start()
    try:
        frame = await session.frame()
        assert (frame.width, frame.height) == (1280, 800)
    finally:
        session.stop()


def _capture_threads() -> list:
    import threading

    return [
        t
        for t in threading.enumerate()
        if t.name == "leo-computer-capture" and t.is_alive()
    ]


def test_a_failed_monitor_start_leaves_no_capture_thread(monkeypatch):
    from leo.integrations.desktop import session as session_module

    class SlowBroken:
        error = None

        def __init__(self, *a, **k):
            self.error = None
            self.user_events = 0

        def start(self):
            self.error = "cannot create event tap"
            return self

        def stop(self):
            pass

    monkeypatch.setattr(session_module, "UserInputMonitor", SlowBroken)
    backends = PlatformBackends(
        display=DISPLAY,
        input=RecordingLiveBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    with pytest.raises(RuntimeError, match="input monitor unavailable"):
        DesktopSession(backends, live=True, capture=True).start()
    assert _capture_threads() == []


def test_stop_before_the_monitor_publishes_its_tap(monkeypatch):
    """A stop racing startup must not leave the tap running."""
    from leo.integrations.desktop import interrupt

    monitor = interrupt.UserInputMonitor(KillSwitch())
    published = []

    def fake_run():
        # Simulate the thread: publish state, then notice the stop request.
        monitor._loop = object()
        monitor._tap = object()
        published.append(monitor._stop_requested.is_set())

    monkeypatch.setattr(monitor, "_run", fake_run)
    monitor._ready.set()  # pretend startup completed without a real thread
    monitor._thread = None
    monitor.stop()
    # A stop before the thread published sets the flag the thread checks.
    assert monitor._stop_requested.is_set()


def test_a_stop_after_the_windows_hooks_install_unhooks(monkeypatch):
    """stop_hook racing run_hook between the first check and publishing the id
    must end with no hooks installed and no thread id."""

    from leo.integrations.desktop import interrupt_win

    class FakeUser32:
        def __init__(self):
            self.unhooked = []

        def SetWindowsHookExW(self, *a):
            return 1234

        def UnhookWindowsHookEx(self, handle):
            self.unhooked.append(handle)
            return True

        def PostThreadMessageW(self, *a):
            return True

        def PeekMessageW(self, *a):
            return True

        def GetMessageW(self, *a):
            raise AssertionError("must not enter the message loop after a stop")

        def CallNextHookEx(self, *a):
            return 0

    class FakeKernel:
        def GetCurrentThreadId(self):
            return 77

        def GetModuleHandleW(self, name):
            return 1

    user32, kernel32 = FakeUser32(), FakeKernel()
    monkeypatch.setattr(interrupt_win, "_api", lambda: (user32, kernel32))
    monkeypatch.setattr(interrupt_win, "_hookproc_type", lambda: lambda fn: fn)
    # WINFUNCTYPE is Windows-only; the structures are not needed here.
    for name in ("KBDLLHOOKSTRUCT", "MSLLHOOKSTRUCT"):
        monkeypatch.setattr(
            interrupt_win, name, SimpleNamespace(from_address=lambda addr: None)
        )

    class Monitor:
        _stop_requested = __import__("threading").Event()
        _hook_thread_id = None
        _thread = None
        error = None
        _ready = __import__("threading").Event()

        def handle(self, *a):
            pass

        def _set_stop(self):
            self._stop_requested.set()

    monitor = Monitor()
    # The stop lands while the hooks are being installed: simulate it from
    # SetWindowsHookExW by setting the flag on the first install.
    real_install = user32.SetWindowsHookExW

    def install_then_stop(*a):
        handle = real_install(*a)
        monitor._stop_requested.set()
        return handle

    user32.SetWindowsHookExW = install_then_stop
    interrupt_win.run_hook(monitor)
    assert user32.unhooked == [1234, 1234]
    assert monitor._hook_thread_id is None


def test_the_refresh_and_reaper_arm_happen_under_the_sessions_lock(monkeypatch):
    """The reaper checks `used` under _SESSIONS_LOCK; the refresh must be under
    it too, or a just-found session can be stopped before it executes."""
    import threading

    from leo.integrations.desktop import tools as desktop_tools

    monkeypatch.setattr(desktop_tools, "pick_display", lambda i: DISPLAY)
    desktop_tools._SESSIONS.clear()
    held: list[bool] = []

    def probe_arm():
        # Called right after the refresh: can another thread (the reaper) take
        # the lock now? It must not: we still hold it.
        acquired = []

        def try_lock():
            acquired.append(desktop_tools._SESSIONS_LOCK.acquire(timeout=0.2))
            if acquired[-1]:
                desktop_tools._SESSIONS_LOCK.release()

        t = threading.Thread(target=try_lock)
        t.start()
        t.join()
        held.append(not acquired[0])

    monkeypatch.setattr(desktop_tools, "_arm_reaper", probe_arm)
    desktop_tools._session({"actor": "a", "dry_run": True})
    desktop_tools._SESSIONS.clear()
    assert held == [True]


async def test_a_stop_mid_execute_halts_the_remaining_events():
    """A session stopped while a command is posting must not keep posting:
    the killswitch stops the executor at its next event boundary."""
    import threading

    backends = PlatformBackends(
        display=DISPLAY,
        input=RecordingLiveBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    session = DesktopSession(backends, live=False, capture=False).start()
    try:
        task = asyncio.create_task(
            session.execute(cmd("drag 0 0 100 100"), dry_run=True)
        )
        # Stop from another thread while the drag's sleeps are in flight.
        await asyncio.sleep(0)
        threading.Thread(target=session.stop).start()
        result = await task
        posted = len(backends.input.posted)
        await asyncio.sleep(0.2)
        # The killswitch stopped the run and nothing more was posted.
        assert session.stopped
        assert len(backends.input.posted) == posted
        # The halt is reported honestly as a stop, not a success.
        assert result.ok is False and "kill switch" in result.detail
    finally:
        session.stop()


async def test_no_event_posts_once_the_session_is_stopped():
    """The last check before a post is inside the lock: a stopped session
    posts nothing, not even a single-event `hold`."""
    backends = PlatformBackends(
        display=DISPLAY,
        input=RecordingLiveBackend(),
        front=None,
        capture=FakeCapture(),
        killswitch=KillSwitch(),
    )
    session = DesktopSession(backends, live=False, capture=False).start()
    session.stop()
    assert session.stopped
    before = len(backends.input.posted)
    result = await session.execute(cmd("hold cmd"), dry_run=True)
    assert len(backends.input.posted) == before
    assert result.ok is False and "kill switch" in result.detail


# -- the macOS screencapture path -------------------------------------------


def _fake_png(path):
    from PIL import Image

    Image.new("RGB", (64, 40), (1, 2, 3)).save(path, "PNG")


def _tool_exists(monkeypatch):
    from pathlib import Path

    real_exists = Path.exists
    monkeypatch.setattr(
        Path,
        "exists",
        lambda self: (
            True if str(self) == "/usr/sbin/screencapture" else real_exists(self)
        ),
    )


def test_screencapture_uses_a_fixed_argv_and_the_display_rect(monkeypatch):
    _pil()
    from leo.integrations.desktop.capture_backends import MSSBackend

    _tool_exists(monkeypatch)
    calls = []

    class Done:
        returncode = 0
        stderr = b""

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        _fake_png(argv[-1])
        return Done()

    monkeypatch.setattr("subprocess.run", fake_run)
    img = MSSBackend._grab_screencapture(DISPLAY, 1280)
    assert img.size == (64, 40)
    argv, kw = calls[0]
    assert argv[0] == "/usr/sbin/screencapture"
    assert argv[1:4] == ["-x", "-R", "0,0,1280,800"]
    assert kw["timeout"] == 15 and kw.get("check") is False


def test_screencapture_failures_are_capture_errors(monkeypatch):
    _pil()
    import subprocess

    from leo.integrations.desktop.capture_backends import CaptureError, MSSBackend

    _tool_exists(monkeypatch)

    class Bad:
        returncode = 1
        stderr = b"could not create image"

    monkeypatch.setattr("subprocess.run", lambda argv, **kw: Bad())
    with pytest.raises(CaptureError, match="screencapture failed"):
        MSSBackend._grab_screencapture(DISPLAY, 1280)

    def timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 15)

    monkeypatch.setattr("subprocess.run", timeout)
    with pytest.raises(CaptureError, match="timed out"):
        MSSBackend._grab_screencapture(DISPLAY, 1280)

    def missing(argv, **kw):
        raise FileNotFoundError("no tool")

    monkeypatch.setattr("subprocess.run", missing)
    with pytest.raises(CaptureError, match="could not run"):
        MSSBackend._grab_screencapture(DISPLAY, 1280)


def test_screencapture_refuses_a_missing_tool(monkeypatch):
    from pathlib import Path

    from leo.integrations.desktop.capture_backends import CaptureError, MSSBackend

    real_exists = Path.exists
    monkeypatch.setattr(
        Path,
        "exists",
        lambda self: (
            False if str(self) == "/usr/sbin/screencapture" else real_exists(self)
        ),
    )
    with pytest.raises(CaptureError, match="tool missing"):
        MSSBackend._grab_screencapture(DISPLAY, 1280)


def test_the_capture_thread_counts_the_give_up_attempt(monkeypatch):
    """After a first kept frame, a capture failure calls on_capture_lost and
    exits: that attempt must be counted too (it used to be missed)."""
    from leo.integrations.desktop.capturer import Capturer

    _pil()

    class Flaky:
        name = "flaky"

        def __init__(self):
            self.calls = 0

        def grab(self, display, max_edge):
            self.calls += 1
            if self.calls == 1:
                from PIL import Image

                return Image.new("RGB", (100, 80), (5, 5, 5))
            raise RuntimeError("grab failed")

    lost = []
    cap = Capturer(
        Flaky(),
        DISPLAY,
        SimpleNamespace(now=lambda: 0.0),
        fps=50,
        on_capture_lost=lambda: lost.append(True),
    )
    cap.start()
    import time

    for _ in range(100):
        time.sleep(0.01)
        if lost:
            break
    cap.stop()
    assert lost == [True]
    assert cap.stats["attempts"] == 2  # the kept grab and the give-up one
    assert cap.stats["errors"] == 1
    assert cap.last_error == "grab failed"


def test_computer_type_is_medium_risk():
    from leo.contracts import RiskLevel
    from leo.integrations.desktop.tools import COMPUTER_SPECS

    risk = {spec.name: spec.risk for spec, _ in COMPUTER_SPECS}
    assert risk["computer_type"] == RiskLevel.MEDIUM
    assert all(value != RiskLevel.HIGH for value in risk.values())


async def test_a_dry_session_never_needs_a_display(monkeypatch):
    """A dry call (live off, no frame wanted) must not call pick_display: Quartz
    is not importable in a bare macOS venv."""
    from types import SimpleNamespace

    from leo.integrations.desktop import tools as desktop_tools

    def no_display(index):
        raise AssertionError("pick_display called in a dry session")

    monkeypatch.setattr(desktop_tools, "pick_display", no_display, raising=False)
    monkeypatch.setattr(
        "leo.integrations.desktop.displays.pick_display", no_display, raising=False
    )
    desktop_tools._SESSIONS.clear()
    ctx = {
        "actor": "dry-test",
        "dry_run": False,
        "settings": SimpleNamespace(computer=SimpleNamespace(live_actions=False)),
    }
    try:
        session = desktop_tools._session(ctx)
        result = await session.execute(
            desktop_tools.Command("move", {"x": 10, "y": 20}, raw="move 10 20"),
            dry_run=True,
        )
        assert result.ok
    finally:
        desktop_tools.close_sessions()

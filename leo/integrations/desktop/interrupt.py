"""Listen-only OS input monitor: real user input interrupts the agent, Esc x2 kills.

macOS uses a CGEvent tap (kCGEventTapOptionListenOnly); Windows uses
WH_KEYBOARD_LL / WH_MOUSE_LL hooks. Neither modifies or blocks events. Our own
injected events carry OUR_TAG and are ignored. On macOS the tap needs Input
Monitoring permission; without it the tap cannot be created and we warn instead.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Callable

from ...computer.killswitch import KillSwitch
from .quartz_backend import OUR_TAG

ESC_KEYCODE = 0x1B if sys.platform == "win32" else 53


class UserInputMonitor:
    def __init__(
        self,
        killswitch: KillSwitch,
        # (kind, keycode, at): `at` is the event's time.monotonic.
        on_user_input: Callable[[str, int | None, float], None] | None = None,
        on_kill: Callable[[], None] | None = None,
    ):
        self.killswitch = killswitch
        self.on_user_input = on_user_input
        self.on_kill = on_kill
        self.last_user_input: float | None = None  # time.monotonic
        self.user_events = 0
        self.error: str | None = None
        self._loop = None
        self._tap = None
        self._source = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        # A stop requested before the thread published its tap/loop/id. The
        # thread checks it right after publishing and tears itself down.
        self._stop_requested = threading.Event()

    # Exposed for tests: feed a synthetic event description.
    def handle(
        self, kind: str, keycode: int | None, tagged: bool, now: float | None = None
    ) -> None:
        if tagged:
            return
        now = time.monotonic() if now is None else now
        if kind == "key_down" and keycode == ESC_KEYCODE:
            if self.killswitch.on_escape(now) and self.on_kill:
                self.on_kill()
                return
        self.last_user_input = now
        self.user_events += 1
        if self.on_user_input:
            # The event's own time, not when its callback runs: the brain
            # judges a confirmation's answer keys by it (Brain._answers_prompt).
            self.on_user_input(kind, keycode, now)

    def idle_for(self) -> float:
        if self.last_user_input is None:
            return float("inf")
        return time.monotonic() - self.last_user_input

    def _run(self) -> None:
        if sys.platform == "win32":
            try:
                from .interrupt_win import run_hook

                run_hook(self)
            except Exception as exc:
                self.error = f"Windows input monitor failed: {exc}"
                if self._ready.is_set():
                    self.killswitch.trigger(self.error)
                self._ready.set()
            return
        self._run_quartz()

    def _run_quartz(self) -> None:
        try:
            import Quartz as Q
        except Exception as exc:
            self.error = f"pyobjc Quartz unavailable: {exc}"
            self._ready.set()
            return
        kinds = {
            Q.kCGEventKeyDown: "key_down",
            Q.kCGEventLeftMouseDown: "mouse_down",
            Q.kCGEventRightMouseDown: "mouse_down",
            Q.kCGEventOtherMouseDown: "mouse_down",
            Q.kCGEventScrollWheel: "scroll",
            Q.kCGEventMouseMoved: "mouse_move",
            Q.kCGEventLeftMouseDragged: "mouse_drag",
        }
        mask = 0
        for t in kinds:
            mask |= Q.CGEventMaskBit(t)
        holder: dict = {}

        def callback(proxy, etype, event, refcon):
            if etype in (
                Q.kCGEventTapDisabledByTimeout,
                Q.kCGEventTapDisabledByUserInput,
            ):
                if holder.get("tap") is not None:
                    Q.CGEventTapEnable(holder["tap"], True)
                return event
            kind = kinds.get(etype)
            if kind:
                tagged = (
                    Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceUserData)
                    == OUR_TAG
                )
                keycode = (
                    Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode)
                    if kind == "key_down"
                    else None
                )
                try:
                    self.handle(kind, keycode, tagged)
                except Exception:
                    pass
            return event

        tap = Q.CGEventTapCreate(
            Q.kCGSessionEventTap,
            Q.kCGHeadInsertEventTap,
            Q.kCGEventTapOptionListenOnly,
            mask,
            callback,
            None,
        )
        if tap is None:
            self.error = "could not create event tap (grant Input Monitoring to your terminal app)"
            self._ready.set()
            return
        holder["tap"] = tap
        self._tap = tap
        src = Q.CFMachPortCreateRunLoopSource(None, tap, 0)
        self._loop = Q.CFRunLoopGetCurrent()
        self._source = src
        Q.CFRunLoopAddSource(self._loop, src, Q.kCFRunLoopCommonModes)
        Q.CGEventTapEnable(tap, True)
        self._ready.set()
        if self._stop_requested.is_set():
            # stop() ran while we were setting up: never enter the run loop.
            Q.CGEventTapEnable(tap, False)
            return
        Q.CFRunLoopRun()

    def start(self) -> "UserInputMonitor":
        """Start the monitor thread and wait (bounded) until it is ready.

        A fresh start clears the previous run's state: a leftover error would
        make the Windows hook loop exit at once, and a stale ready event would
        claim success before the tap exists.
        """
        if self._thread is not None and self._thread.is_alive():
            return self
        self.error = None
        self._ready.clear()
        self._stop_requested.clear()
        self._thread = threading.Thread(
            target=self._run, name="leo-input-tap", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(2.0):
            self.error = "input monitor startup timed out"
        return self

    def stop(self) -> None:
        if sys.platform == "win32":
            from .interrupt_win import stop_hook

            stop_hook(self)
            return
        self._stop_requested.set()
        if self._loop is not None:
            import Quartz as Q

            if getattr(self, "_tap", None) is not None:
                Q.CGEventTapEnable(self._tap, False)
            Q.CFRunLoopStop(self._loop)
            thread = self._thread
            if (
                thread is not None
                and thread.is_alive()
                and thread is not threading.current_thread()
            ):
                thread.join(timeout=2.0)
            self._loop = None
            self._tap = None
            self._source = None
            self._thread = None

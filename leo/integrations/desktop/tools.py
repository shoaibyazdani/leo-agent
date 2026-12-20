"""Conversation-callable desktop tools for the computer operator.

A small, permission-gated surface on top of :class:`DesktopSession`: a
screenshot, a pointer move/click, a key press and typed text. Each tool goes
through the executor's normal path (``leo.tools`` registry -> executor ->
PermissionManager -> audit), and live actions still need
``settings.computer.live_actions``.

The full planner-driven operator (the model writing command lines) is exposed
through the ``Operator`` loop, not as one tool per verb.
"""

from __future__ import annotations

import atexit
import sys
import threading
import time
from typing import Any

from ...computer.commands import Command
from ...contracts import RiskLevel, ToolSpec
from .displays import pick_display
from .registry import (
    PlatformBackends,
    capture_backends,
    dry_run_backends,
    live_backends,
)
from .session import DesktopSession

_SESSIONS: dict[str, tuple[DesktopSession, float]] = {}
# A live session holds the capture thread and the input monitor, so it is
# closed when it has been idle this long: a background timer reaps it even if
# no further tool call ever comes.
SESSION_IDLE_SECONDS = 15 * 60
_REAPER: threading.Timer | None = None
_ATEXIT_REGISTERED = False
# Guards _SESSIONS and _REAPER: the reaper runs on its own thread while a tool
# call may be refreshing (and executing on) the same session.
_SESSIONS_LOCK = threading.RLock()


def _live_enabled(settings: Any, ctx: dict[str, Any]) -> bool:
    if bool(ctx.get("dry_run", True)):
        return False
    computer = getattr(settings, "computer", None)
    return bool(getattr(computer, "live_actions", False))


def _session(ctx: dict[str, Any], *, need_frame: bool = False) -> DesktopSession:
    actor = str(ctx.get("actor") or "computer")
    live = _live_enabled(ctx.get("settings"), ctx)
    capture = live or need_frame
    key = f"{actor}:{'live' if live else 'dry'}:{'capture' if capture else 'record'}"
    now = time.monotonic()
    # Only this actor's sessions: a dry call must never stop another actor's
    # live session mid-execute.
    prefix = f"{actor}:"
    with _SESSIONS_LOCK:
        stale = [
            k
            for k, (s, used) in _SESSIONS.items()
            if k.startswith(prefix)
            and (
                now - used > SESSION_IDLE_SECONDS
                or (k.endswith(":live:capture") and not live)
            )
        ]
        for k in stale:
            _SESSIONS.pop(k)[0].stop()
        entry = _SESSIONS.get(key)
        if entry is not None and entry[0].stopped:
            # Esc twice stopped it: let go of what it holds and start a new one.
            entry[0].stop()
            _SESSIONS.pop(key)
            entry = None
        if entry is None:
            # Created under the lock too: two concurrent calls for the same
            # key must not each start a live session and leak one.
            if live:
                # A live session reads displays, taps input and captures the
                # screen: it needs the platform dependencies and permissions.
                display = pick_display(0)
                backends: PlatformBackends = live_backends(display)
            else:
                # A dry session only records events: no display lookup (Quartz
                # is not importable everywhere, e.g. a bare macOS venv) and no
                # capture unless a frame was asked for. The synthetic display is
                # 1280x800, so dry-run coordinates map against that size rather
                # than the real display's geometry.
                from ...computer.types import DisplayGeometry

                display = DisplayGeometry(0, 0.0, 0.0, 1280.0, 800.0, 1.0)
                if need_frame:
                    display = pick_display(0)
                    # Screen capture is read-only: a dry session may capture,
                    # while its input stays on the recording backend.
                    backends = capture_backends(display)
                else:
                    backends = dry_run_backends(display)
            session = DesktopSession(backends, live=live, capture=capture).start()
            entry = (session, now)
        # Refresh under the lock: the reaper checks `used` under it, so it can
        # never stop a session between this lookup and its use.
        _SESSIONS[key] = (entry[0], now)
        _arm_reaper()
        return entry[0]


def close_sessions() -> None:
    global _REAPER
    with _SESSIONS_LOCK:
        if _REAPER is not None:
            _REAPER.cancel()
            _REAPER = None
        for session, _ in _SESSIONS.values():
            session.stop()
        _SESSIONS.clear()


def _reap_idle() -> None:
    """Close sessions idle for SESSION_IDLE_SECONDS, then re-arm the timer."""
    global _REAPER
    with _SESSIONS_LOCK:
        _REAPER = None
        now = time.monotonic()
        # Re-read `used` under the lock: a call that refreshed a session after
        # this timer was armed must not have it stopped mid-execute.
        for key, (session, used) in list(_SESSIONS.items()):
            if now - used >= SESSION_IDLE_SECONDS:
                _SESSIONS.pop(key, None)
                session.stop()
        if _SESSIONS:
            _arm_reaper()


def _arm_reaper() -> None:
    """Arm the reaper timer (caller holds _SESSIONS_LOCK)."""
    global _REAPER
    if _REAPER is None and _SESSIONS:
        # Wake at the earliest possible expiry instead of a full window.
        oldest = min(used for _, used in _SESSIONS.values())
        delay = max(1.0, oldest + SESSION_IDLE_SECONDS - time.monotonic())
        _REAPER = threading.Timer(delay, _reap_idle)
        _REAPER.daemon = True
        _REAPER.start()


async def _screenshot(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    session = _session(ctx, need_frame=True)
    frame = await session.frame()
    return {
        "width": frame.width,
        "height": frame.height,
        "mime": frame.mime,
        "jpeg_base64": frame.b64(),
        "captured_at": round(frame.t, 3),
    }


async def _act(cmd: Command, ctx: dict[str, Any]) -> Any:
    session = _session(ctx)
    result = await session.execute(cmd, dry_run=bool(ctx.get("dry_run", True)))
    return {
        "executed": bool(result.ok)
        and session.live
        and not bool(ctx.get("dry_run", True)),
        "detail": result.detail,
    }


def _spec(
    name: str,
    description: str,
    schema: dict[str, Any],
    risk: RiskLevel = RiskLevel.MEDIUM,
) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        category="computer",
        risk=risk,
        permissions=["computer"],
        input_schema=schema,
    )


COMPUTER_SPECS: list[tuple[ToolSpec, Any]] = [
    (
        _spec(
            "computer_frame",
            "Capture the screen (a screenshot) the desktop operator sees.",
            {"type": "object", "properties": {}, "additionalProperties": False},
            # Screen contents are sensitive, like the existing screenshot tool.
            RiskLevel.MEDIUM,
        ),
        _screenshot,
    ),
    (
        _spec(
            "computer_move",
            "Move the pointer to a pixel in the screenshot.",
            {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "minimum": 0},
                    "y": {"type": "integer", "minimum": 0},
                },
                "required": ["x", "y"],
                "additionalProperties": False,
            },
        ),
        lambda args, ctx: _act(
            Command(
                "move",
                {"x": int(args["x"]), "y": int(args["y"])},
                raw=f"move {args['x']} {args['y']}",
            ),
            ctx,
        ),
    ),
    (
        _spec(
            "computer_click",
            "Click at a pixel in the screenshot.",
            {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "minimum": 0},
                    "y": {"type": "integer", "minimum": 0},
                    "button": {"type": "string", "enum": ["left", "right", "middle"]},
                },
                "required": ["x", "y"],
                "additionalProperties": False,
            },
        ),
        lambda args, ctx: _act(
            Command(
                "click",
                {
                    "x": int(args["x"]),
                    "y": int(args["y"]),
                    "button": args.get("button", "left"),
                    "count": 1,
                },
                raw=f"click {args['x']} {args['y']}",
            ),
            ctx,
        ),
    ),
    (
        _spec(
            "computer_press",
            "Press a key or key combination, e.g. 'cmd+t' or 'return'.",
            {
                "type": "object",
                "properties": {"keys": {"type": "string", "minLength": 1}},
                "required": ["keys"],
                "additionalProperties": False,
            },
        ),
        lambda args, ctx: _act(
            Command(
                "press",
                {"keys": [k.strip() for k in str(args["keys"]).split("+")]},
                raw=f"press {args['keys']}",
            ),
            ctx,
        ),
    ),
    (
        _spec(
            "computer_type",
            "Type text into the focused field.",
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1, "maxLength": 2000}
                },
                "required": ["text"],
                "additionalProperties": False,
            },
            # MEDIUM, like the other desktop tools: it runs and is audited,
            # without an approval for every keystroke. This direct tool path
            # does not go through the operator's safety gate (that gate guards
            # the planner loop's lines), so the protection here is the tool's
            # permission/audit trail and the deployment's live_actions switch.
            RiskLevel.MEDIUM,
        ),
        lambda args, ctx: _act(
            Command("type", {"text": str(args["text"])}, raw='type "<text>"'), ctx
        ),
    ),
]


def register_computer_tools(registry: Any) -> list[str]:
    """Register the desktop tools when this OS has an input backend."""
    # Linux has no input backend yet (the Rust client is reference only):
    # registering there would only fail on a Quartz import.
    if sys.platform not in ("darwin", "win32"):
        return []
    global _ATEXIT_REGISTERED
    if not _ATEXIT_REGISTERED:
        atexit.register(close_sessions)
        _ATEXIT_REGISTERED = True
    names: list[str] = []
    for spec, invoke in COMPUTER_SPECS:

        async def handler(
            args: dict[str, Any], ctx: dict[str, Any], _invoke=invoke
        ) -> Any:
            result = _invoke(args, ctx)
            if hasattr(result, "__await__"):
                result = await result
            return result

        registry.register(spec, handler)
        names.append(spec.name)
    return names

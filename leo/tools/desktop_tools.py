"""Desktop computer-use tools for the operator.

A small, permission-gated surface on top of the ``leo.integrations.desktop``
session: the screen frame, a pointer move/click, a key press and typed text.
Each tool executes through the normal path (registry -> executor ->
PermissionManager -> audit), and a live action still needs
``settings.computer.live_actions``; otherwise the session records the input
events without posting them.

The planner-driven operator (the model writing command lines) runs through
``leo.computer.Operator``; these tools are the conversational, one-step form.
"""

from __future__ import annotations

import sys
from typing import Any

from ..integrations.desktop.tools import close_sessions, register_computer_tools

TOOL_NAMES = (
    "computer_frame",
    "computer_move",
    "computer_click",
    "computer_press",
    "computer_type",
)


def register(registry: Any, services: Any = None) -> list[str]:
    """Register the desktop tools where there is a desktop backend."""
    if sys.platform not in ("darwin", "win32", "linux"):
        return []
    return register_computer_tools(registry)


__all__ = ["TOOL_NAMES", "close_sessions", "register"]

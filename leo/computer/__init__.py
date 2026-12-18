"""LEO computer operator: the voice-and-screen agent core.

The command grammar (:mod:`.commands`), the accessibility element table
(:mod:`.elements`), the deterministic instant-command planner (:mod:`.instant`)
and the safety gate (:mod:`.gate`) that decides allow / confirm / deny before
any desktop action runs.

Ported into LEO from the MIT-licensed Freefall project; see
``THIRD_PARTY_NOTICES.md`` for attribution. The gate's confirmation step is
routed through LEO's own permission manager, so an approval is an ordinary
LEO approval (cards, audit trail, grants) rather than a second consent system.
"""

from __future__ import annotations

from .approvals import (
    ApprovalRequester,
    LeoApprovalRequester,
    build_gate,
    gate_confirm,
)
from .commands import Command, LineParser, Rejected, parse_all, parse_line
from .gate import SafetyGate, Verdict
from .loop import (
    DesktopBackend,
    DryRunBackend,
    ExecResult,
    Operator,
    OperatorConfig,
    RunResult,
    TurnEvent,
)
from .types import DisplayGeometry, Frame, Message, ToolSpec

__all__ = [
    "ApprovalRequester",
    "Command",
    "DesktopBackend",
    "DisplayGeometry",
    "DryRunBackend",
    "ExecResult",
    "Frame",
    "LeoApprovalRequester",
    "LineParser",
    "Message",
    "Operator",
    "OperatorConfig",
    "Rejected",
    "RunResult",
    "SafetyGate",
    "ToolSpec",
    "TurnEvent",
    "Verdict",
    "build_gate",
    "gate_confirm",
    "parse_all",
    "parse_line",
]

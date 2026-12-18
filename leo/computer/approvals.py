"""Route the safety gate's confirmations through LEO's approval protocol.

The gate (:mod:`.gate`) decides whether a computer command may run, must ask,
or is denied. In LEO, "must ask" is not a terminal prompt of its own: it is the
same durable approval every other tool goes through
(:class:`leo.security.permissions.PermissionManagerImpl`), so the operator sees
one kind of card, one audit trail and one set of grants, whichever surface
asked.

This module is the single seam between the two:

* :class:`LeoApprovalRequester` implements the gate's
  ``confirm(cmd, verdict) -> bool`` callback by calling
  ``PermissionManager.authorize`` with the computer action class and a HIGH
  risk tier (an on-screen click or keystroke can delete, send or pay).
* :func:`gate_confirm` is the adapter for a caller that already holds a
  permission manager.

The approval context carries only what a human needs to judge the action: the
command line, the reason the gate asked, and the risk score. It never carries
screen contents or typed text beyond the command preview the gate already
printed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from ..contracts import Decision, PermissionManager, RiskLevel
from .commands import Command, describe_command
from .gate import SafetyGate, Verdict

# The policy action class for desktop actions. It is registered in
# ``leo.security.policy.ACTION_CLASSES`` so an operator policy row can target
# it like any other class.
COMPUTER_ACTION_CLASS = "computer"

# Every confirmation is HIGH risk: the gate only asks when the line may be
# irreversible (delete, send, pay, credentials) or the target is unknown.
COMPUTER_RISK = RiskLevel.HIGH

_MAX_PREVIEW_CHARS = 500


class ApprovalRequester(Protocol):
    """The gate's confirmation callback."""

    async def __call__(self, cmd: Command, verdict: Verdict) -> bool: ...


def _preview(cmd: Command) -> str:
    text = describe_command(cmd)
    return text[:_MAX_PREVIEW_CHARS]


class LeoApprovalRequester:
    """Ask through LEO's permission manager; True only on a verified approval.

    ``authorize`` may return an allow with no approval (a live grant already
    covers the call), a pending approval (``requires_approval``), or a denial.
    Only ``allowed`` is a yes: a pending request is not an approval, and a
    denied one is a no.
    """

    def __init__(
        self,
        permissions: PermissionManager,
        *,
        actor: str = "local",
        action_class: str = COMPUTER_ACTION_CLASS,
    ) -> None:
        self.permissions = permissions
        self.actor = actor
        self.action_class = action_class

    async def __call__(self, cmd: Command, verdict: Verdict) -> bool:
        decision = await self.request(cmd, verdict)
        return bool(decision.allowed)

    async def request(self, cmd: Command, verdict: Verdict) -> Decision:
        context: dict[str, Any] = {
            "action_class": self.action_class,
            "command_preview": _preview(cmd),
            "computer_reason": str(verdict.reason or "")[:300],
        }
        if verdict.risk is not None:
            context["risk_score"] = round(float(verdict.risk), 4)
        return await self.permissions.authorize(
            self.actor,
            "computer.exec",
            self.action_class,
            COMPUTER_RISK,
            **context,
        )


def gate_confirm(
    permissions: PermissionManager, *, actor: str = "local"
) -> Callable[[Command, Verdict], Awaitable[bool]]:
    """A ready-to-pass ``confirm=`` callback for :class:`SafetyGate`."""
    return LeoApprovalRequester(permissions, actor=actor)


def build_gate(
    decider: Any,
    permissions: PermissionManager,
    *,
    actor: str = "local",
    platform: str | None = None,
    **gate_kwargs: Any,
) -> SafetyGate:
    """A :class:`SafetyGate` wired to LEO's approvals.

    ``live=True`` is the point: in the library default a confirmation is only
    labelled, and LEO's approval protocol is what actually asks the operator.
    """
    return SafetyGate(
        decider,
        confirm=gate_confirm(permissions, actor=actor),
        live=True,
        platform=platform,
        **gate_kwargs,
    )

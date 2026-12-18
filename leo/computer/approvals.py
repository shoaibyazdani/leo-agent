"""Route the safety gate's confirmations through LEO's approval protocol.

The gate (:mod:`.gate`) decides whether a computer command may run, must ask,
or is denied. In LEO, "must ask" is not a terminal prompt of its own: it is the
same durable approval every other tool goes through
(:class:`leo.security.permissions.PermissionManagerImpl`), so the operator sees
one kind of card, one audit trail and one set of grants, whichever surface
asked.

This module is the single seam between the two:

* :class:`LeoApprovalRequester` implements the gate's
  ``confirm(cmd, verdict) -> bool`` callback: it authorizes a HIGH-risk
  ``computer.exec`` call, waits for the operator to resolve the card (bounded
  by the approval timeout, like the tool executor does), re-authorizes with
  the verified approval id, and consumes it so one approval runs one command.
* :func:`gate_confirm` and :func:`build_gate` are the adapters for a caller
  that already holds a permission manager.

Every approval is scoped to the exact command: ``computer.exec`` is an
argument-scoped action, keyed by the digest of the command line, so an
"Always" grant covers that command and no other desktop action.

The approval context carries only what a human needs to judge the action: the
command line with typed text redacted, the reason the gate asked, and the risk
score. It never carries screen contents or typed text.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .. import db
from ..contracts import Decision, PermissionManager, RiskLevel, RiskReason
from .commands import Command, describe_command, quote
from .gate import SafetyGate, Verdict

# The policy action class for desktop actions. It is registered in
# ``leo.security.policy.ACTION_CLASSES`` so an operator policy row can target
# it like any other class.
COMPUTER_ACTION_CLASS = "computer"

# The action name every desktop command is authorized under. Its grants are
# exact-digest scoped (see ``ALWAYS_ARG_SCOPED_ACTIONS``).
COMPUTER_ACTION = "computer.exec"

# Every confirmation is HIGH risk: the gate only asks when the line may be
# irreversible (delete, send, pay, credentials) or the target is unknown.
COMPUTER_RISK = RiskLevel.HIGH

_MAX_PREVIEW_CHARS = 500
# Approvals resolved this long ago are not ours to consume any more.
_POLL_FLOOR_S = 0.05


class ApprovalRequester(Protocol):
    """The gate's confirmation callback."""

    async def __call__(self, cmd: Command, verdict: Verdict) -> bool: ...


def _preview(cmd: Command) -> str:
    """The command line for a human, with typed text kept out of it.

    ``describe_command`` adds the element's name, which helps the operator
    judge the target. A ``type`` line's text may be a password or a message
    body, so it is replaced by its length.
    """
    if cmd.verb in ("type", "el_type"):
        text = str(cmd.args.get("text") or "")
        target = cmd.raw.split('"', 1)[0].rstrip() or cmd.verb
        shown = f"{target} {quote(f'<{len(text)} characters>')}"
    else:
        shown = describe_command(cmd)
    return shown[:_MAX_PREVIEW_CHARS]


class LeoApprovalRequester:
    """Ask through LEO's permission manager; True only on a verified approval.

    ``authorize`` may return an allow with no approval (a live exact grant
    already covers the call), a pending approval (``requires_approval``), or a
    denial. A pending card is waited for, then re-authorized with its id; only
    ``allowed`` is a yes.
    """

    def __init__(
        self,
        permissions: PermissionManager,
        *,
        actor: str = "local",
        action_class: str = COMPUTER_ACTION_CLASS,
        timeout_s: float = 900.0,
        poll_s: float = 2.0,
    ) -> None:
        self.permissions = permissions
        self.actor = actor
        self.action_class = action_class
        self.timeout_s = max(1.0, float(timeout_s))
        self.poll_s = max(_POLL_FLOOR_S, float(poll_s))

    async def __call__(self, cmd: Command, verdict: Verdict) -> bool:
        decision = await self.request(cmd, verdict)
        return bool(decision.allowed)

    async def request(self, cmd: Command, verdict: Verdict) -> Decision:
        context = self._context(cmd, verdict)
        decision = await self.permissions.authorize(
            self.actor, COMPUTER_ACTION, self.action_class, COMPUTER_RISK, **context
        )
        if not decision.allowed and decision.requires_approval and decision.approval_id:
            decision = await self._await_approval(decision.approval_id, context)
        # One approval, one command: a replay cannot run it twice.
        if (
            decision.allowed
            and decision.verified_approval
            and not await self.permissions.consume_approval(decision.approval_id or "")
        ):
            return Decision(
                allowed=False, reason="approval already consumed", risk=COMPUTER_RISK
            )
        return decision

    def _context(self, cmd: Command, verdict: Verdict) -> dict[str, Any]:
        from ..security.permissions import arguments_digest

        preview = _preview(cmd)
        context: dict[str, Any] = {
            "action_class": self.action_class,
            "command_preview": preview,
            "computer_reason": str(verdict.reason or "")[:300],
            # The reason comes from our own gate (never from model text), so
            # an exact operator grant may be consulted for this call.
            "risk_reason": RiskReason(
                f"computer: {verdict.reason or 'confirmation'}", trustable=True
            ),
            # The exact command is the grant scope. Only the digest is sent:
            # ``authorize`` persists the whole context in the approval row's
            # metadata, and the raw line may carry typed text (a password, a
            # message). The human judges from ``command_preview``, redacted.
            "arguments_digest": arguments_digest(
                {"command": cmd.raw, "verb": cmd.verb}
            ),
        }
        if verdict.risk is not None:
            context["risk_score"] = round(float(verdict.risk), 4)
        return context

    async def _await_approval(
        self, approval_id: str, context: dict[str, Any]
    ) -> Decision:
        """Wait for the operator, bounded by the approval timeout.

        Approval lives in the same database for a single-process app and a
        split worker/gateway, so polling the row is enough. Approved ->
        re-authorize with the id so the ordinary verified path continues.
        Denied, expired, consumed or missing -> an ordinary denial.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout_s
        while True:
            row = await db.fetchone(
                "SELECT status FROM approvals WHERE id=?", (approval_id,)
            )
            status = str(row["status"]) if row is not None else ""
            if status == "approved":
                decision = await self.permissions.authorize(
                    self.actor,
                    COMPUTER_ACTION,
                    self.action_class,
                    COMPUTER_RISK,
                    approval_id=approval_id,
                    arguments_digest=context.get("arguments_digest"),
                )
                if decision.allowed:
                    return decision
                return Decision(
                    allowed=False,
                    reason=decision.reason or "approval is no longer valid",
                    risk=COMPUTER_RISK,
                )
            if status in {"denied", "expired", "consumed"}:
                return Decision(
                    allowed=False, reason=f"approval {status}", risk=COMPUTER_RISK
                )
            if row is None:
                return Decision(
                    allowed=False, reason="approval not found", risk=COMPUTER_RISK
                )
            if loop.time() >= deadline:
                minutes = max(1, int(self.timeout_s // 60))
                return Decision(
                    allowed=False,
                    reason=f"approval timed out after {minutes} min",
                    risk=COMPUTER_RISK,
                )
            await asyncio.sleep(self.poll_s)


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
    live: bool = True,
) -> SafetyGate:
    """A :class:`SafetyGate` wired to LEO's approvals.

    With ``live=True`` (a real run) a confirmation goes to the operator
    through LEO's approval protocol. With ``live=False`` (a dry run, which
    executes nothing) the gate is not live: it reports the confirmation as
    "would ask" and the line does not run, without creating an approval card.
    There is deliberately no ``**gate_kwargs``: ``confirmations=False`` would
    turn every confirmation into an allow (except close combos), which this
    helper must never allow.
    """
    return SafetyGate(
        decider,
        confirm=gate_confirm(permissions, actor=actor) if live else None,
        live=live,
        confirmations=True,
        platform=platform,
    )

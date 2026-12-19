"""Approval decisions shared by the HTTP route and the TUI gateway protocol.

Both surfaces are local-operator transports, but only the HTTP route owns
origin checks. Keeping the decision itself here means the TUI cannot drift
from the dashboard's binding rules (digest-bound schedule choices, echoed
action strings, resolver identity chosen by the server).
"""

from __future__ import annotations

from typing import Any, Sequence

from .. import db
from ..security.approval_cards import is_schedule_kind


class ApprovalActionError(Exception):
    """A decision the approval service refused, with its HTTP-equivalent code."""

    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status = int(status)
        self.detail = detail


async def resolve_approval_decision(
    app: Any,
    approval_id: str,
    *,
    principal: str,
    approved: bool | None = None,
    confirm_action: str | None = None,
    choice: str | None = None,
    confirm_proposal_digest: str | None = None,
    deny_reason: str | None = None,
    include: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Apply one approval decision and return the route's response body.

    Raises :class:`ApprovalActionError` with the status the HTTP wrapper would
    have used. No authority is inferred from the caller: ``principal`` is the
    already-authenticated transport identity.
    """
    row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if not row:
        raise ApprovalActionError(404, "approval not found")

    if is_schedule_kind(row["kind"]):
        if not choice or not confirm_proposal_digest:
            raise ApprovalActionError(
                409, "schedule approval requires choice and confirm_proposal_digest"
            )
        try:
            resolution = await app.permissions.resolve_schedule_card(
                approval_id,
                choice=choice,
                resolver=f"operator:{principal}",
                confirm_proposal_digest=confirm_proposal_digest,
                deny_reason=deny_reason,
                include=list(include) if include is not None else None,
            )
        except KeyError:
            raise ApprovalActionError(404, "approval not found")
        except PermissionError as exc:
            raise ApprovalActionError(403, str(exc))
        except ValueError as exc:
            raise ApprovalActionError(409, str(exc))
        if resolution.status == "expired":
            raise ApprovalActionError(
                409,
                {
                    "status": resolution.status,
                    "outcome": resolution.outcome,
                    "decline_message": resolution.decline_message,
                    "approval_id": approval_id,
                },
            )
        card = await app.permissions.get_schedule_card(approval_id)
        return {
            **resolution.as_dict(),
            "protocol_version": row["protocol_version"],
            "card": card.model_dump(mode="json") if card is not None else None,
        }

    # Legacy command-kind compatibility wrapper: unchanged wording, binding and
    # resolver identity except that a missing boolean is now explicit.
    if approved is None:
        raise ApprovalActionError(409, "command approval requires approved: true/false")
    if not confirm_action or str(confirm_action) != str(row["action"]):
        raise ApprovalActionError(
            409,
            f"approval confirmation required: resend with confirm_action={row['action']!r}",
        )
    try:
        decision = await app.permissions.resolve_approval(
            approval_id, approved, principal
        )
    except KeyError:
        raise ApprovalActionError(404, "approval not found")
    except ValueError as exc:
        raise ApprovalActionError(409, str(exc))
    return decision.model_dump(mode="json")


async def deny_with_instruction(
    app: Any,
    approval_id: str,
    *,
    principal: str,
    conversation_id: str,
    instruction: str,
) -> dict[str, Any]:
    """Steer the held turn with an instruction, then deny the approval.

    The steer is durable and is applied at the turn's next model boundary, so
    the operator's correction is not lost if the turn is between tool rounds.
    A failed steer never denies silently: the error is reported and the card
    stays pending.
    """
    import contextlib

    from ..security.approval_cards import card_from_row, normalize_choice
    from ..tui.steer import steer_turn

    text = str(instruction or "").strip()
    if not text:
        raise ApprovalActionError(400, "instruction must not be empty")
    row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
    if not row:
        raise ApprovalActionError(404, "approval not found")

    steered = await steer_turn(app, conversation_id, text, source="tui:tell")
    if not steered.get("ok"):
        raise ApprovalActionError(409, str(steered.get("error") or "steer failed"))

    if is_schedule_kind(row["kind"]):
        card = card_from_row(row)
        canonical = normalize_choice("deny", card.kind)
        if canonical is None:
            raise ApprovalActionError(409, "this card has no deny choice")
        if not row.get("shown_at"):
            try:
                await app.permissions.present_schedule_card(
                    approval_id, surface="tui"
                )
            except Exception as exc:  # noqa: BLE001 - reported to the operator
                raise ApprovalActionError(409, str(exc))
        with contextlib.suppress(Exception):
            await app.permissions.acknowledge_schedule_card(
                approval_id, surface="tui"
            )
        try:
            resolution = await app.permissions.resolve_schedule_card(
                approval_id,
                choice=canonical,
                resolver=f"operator:{principal}",
                confirm_proposal_digest=str(card.proposal_digest or ""),
                deny_reason=text,
            )
        except Exception as exc:  # noqa: BLE001 - reported to the operator
            raise ApprovalActionError(409, str(exc))
        decision: Any = resolution.as_dict()
    else:
        try:
            resolved = await app.permissions.resolve_approval(
                approval_id, False, principal
            )
        except KeyError:
            raise ApprovalActionError(404, "approval not found")
        except ValueError as exc:
            raise ApprovalActionError(409, str(exc))
        decision = resolved.model_dump(mode="json")

    return {"steer": steered, "approval": decision}


__all__ = [
    "ApprovalActionError",
    "deny_with_instruction",
    "resolve_approval_decision",
]

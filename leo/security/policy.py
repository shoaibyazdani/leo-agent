"""Operator-editable per-action policy above the risk tiers and approval grants.

The rows in ``action_policies`` are an operator's explicit, per-action-class
instructions. They are layered *above* the per-call risk classifier
(:mod:`leo.security.risk_policy`), the workspace/path floors and the durable
approval-grant service (:class:`leo.security.permissions.PermissionManagerImpl`).
A policy row may tighten what those layers already decided. It may never widen
them.

Precedence contract
-------------------
``evaluate()`` applies the rules below in order. A later rule can only tighten,
never loosen, an earlier one:

1. **Hardline floors always win.** A denylisted or dangerous shell command (the
   shell policy's static blocklist or ``security.deny_commands``) is ``block``.
   The floor action classes -- ``password_change``, ``money_transfer`` and
   ``self_modify`` -- are never below ``ask`` while HIGH-risk work is
   approval-gated: an ``allow``/``preapprove`` row for one of them still
   requires an approval, while a ``block``/``ask`` row applies as written. The
   floor bounds the policy row, not the operator: a setting that already
   disabled the HIGH gate (``approval_mode: off``,
   ``high_risk_requires_approval: false``) keeps its effect.
2. **Path floors.** A resource outside the allowed workspace roots is
   ``block``. No policy row can widen a workspace restriction.
3. **``block`` denies.** An operator ``block`` row denies the action even when
   a verified approval or a live grant exists.
4. **``preapprove`` mints a bounded grant.** It reuses the existing
   approval-grants service (it never writes ``approval_grants`` itself) and
   only for a call the classifier marked delegable. The call is allowed only
   when a grant was actually minted or already covers it. Otherwise the
   decision degrades to ``ask``.
5. **``ask`` forces an approval**, even for a MEDIUM (or LOW) action. A
   verified approval or a live scoped grant already satisfies it.
6. **``allow`` never lowers a HIGH action below approval** unless a valid
   scoped approval grant or a verified approval already covers the call. It
   also never overrides a global operator floor (``allow_medium_risk: false``,
   ``approval_mode: manual``, a path rule): those keep their ordinary effect.
7. **No row means ``default``**: the ordinary risk-tier behaviour is unchanged.

Scope
-----
Every row is scoped (``operator`` by default) and only the requested scope is
read. The API edits the ``operator`` scope. A row is one decision per
(action class, scope): the table has a unique constraint on that pair.

Fail-closed notes
-----------------
* A policy read is by action class, never by free text supplied by a model.
* ``preapprove`` needs an explicit delegation flag from the classifier. A HIGH
  reason is always tagged untrustable, so the policy layer cannot use a grant
  where the ordinary grant path would refuse one.
* A policy row is consulted only after the path floor, so it can never turn an
  out-of-workspace resource into an allowed one.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

from .. import db
from ..contracts import RiskLevel, new_id, utcnow

# The complete policy vocabulary. The API and the proposal tools validate
# against these two tuples, so a typo can never become a silent no-op row.
DECISIONS: tuple[str, ...] = ("allow", "ask", "block", "preapprove")

ACTION_CLASSES: dict[str, str] = {
    "general": "tools without a more specific class",
    "shell": "run shell/terminal commands",
    "file_write": "write or modify files",
    "delete": "delete files or durable data",
    "network": "make outbound network requests",
    "send_message": "send messages to people or channels",
    "install": "install or remove dependencies",
    "browser": "drive a browser surface",
    "computer": "act on the desktop: clicks, typing, shortcuts",
    "memory_write": "write durable memory",
    "self_modify": "change LEO's own configuration, models or skills",
    "password_change": "change credentials or passwords",
    "money_transfer": "move money or make a purchase",
    "policy_change": "change action-policy rows",
}

# Classes the hardline floor keeps at ``ask`` or stricter, whatever the row says.
FLOOR_ACTION_CLASSES: frozenset[str] = frozenset(
    {"password_change", "money_transfer", "self_modify"}
)

DEFAULT_SCOPE = "operator"

# A preapprove grant is bounded in time. The row may request a shorter or
# longer lifetime through metadata.ttl_seconds, but never outside this window.
PREAPPROVE_DEFAULT_SECONDS = 60 * 60
PREAPPROVE_MAX_SECONDS = 24 * 60 * 60
PREAPPROVE_MIN_SECONDS = 60

_MAX_METADATA_CHARS = 4096
_MAX_REASON_CHARS = 500

# Ordering used only to compare policy outcomes (a floor raises, never lowers).
_SEVERITY: dict[str, int] = {"default": 0, "allow": 1, "ask": 2, "block": 3}


@dataclass(frozen=True)
class PolicyDecision:
    """What the policy layer decided for one call.

    ``decision`` is the effective instruction: ``block`` (deny), ``ask``
    (require an approval), ``allow`` (proceed) or ``default`` (no row, keep the
    ordinary tier). ``rule`` is the stored row value that applied, if any, and
    ``grant_id`` names a grant minted by a ``preapprove`` row.
    """

    action_class: str
    decision: str = "default"
    reason: str = ""
    source: str = "default"  # floor | policy | default
    rule: str | None = None
    policy_id: str | None = None
    grant_id: str | None = None
    risk: str | None = None

    @property
    def blocked(self) -> bool:
        return self.decision == "block"

    @property
    def requires_approval(self) -> bool:
        return self.decision == "ask"


def validate_action_class(value: Any) -> str:
    """Return a canonical action class or raise ``ValueError``."""
    text = str(value or "").strip()
    if text not in ACTION_CLASSES:
        raise ValueError(
            f"unknown action class: {text!r}; valid classes: "
            + ", ".join(sorted(ACTION_CLASSES))
        )
    return text


def validate_decision(value: Any) -> str:
    """Return a canonical policy decision or raise ``ValueError``."""
    text = str(value or "").strip().lower()
    if text not in DECISIONS:
        raise ValueError(
            f"unknown policy decision: {text!r}; valid decisions: "
            + ", ".join(DECISIONS)
        )
    return text


def validate_metadata(value: Any) -> dict[str, Any]:
    """Bound and JSON-check operator metadata attached to a policy row."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("policy metadata must be a JSON object")
    clean: dict[str, Any] = {}
    for raw_key, item in value.items():
        key = str(raw_key).strip()
        if not key or len(key) > 64:
            raise ValueError("policy metadata keys must be 1-64 characters")
        if item is not None and not isinstance(
            item, (str, int, float, bool, list, dict)
        ):
            raise ValueError(f"policy metadata value for {key!r} is not JSON")
        clean[key] = item
    try:
        encoded = json.dumps(clean, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"policy metadata is not JSON-serializable: {exc}") from None
    if len(encoded) > _MAX_METADATA_CHARS:
        raise ValueError(
            f"policy metadata exceeds {_MAX_METADATA_CHARS} characters"
        )
    return clean


def _decoded_metadata(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _row_view(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["metadata"] = _decoded_metadata(data.get("metadata"))
    return data


# -- action-class classification ------------------------------------------

_TOOL_ACTION_CLASSES: dict[str, str] = {
    "shell": "shell",
    "terminal": "shell",
    "channel_send": "send_message",
    "send_message": "send_message",
    "gateway.send": "send_message",
    "write_file": "file_write",
    "patch": "file_write",
    "file_copy": "file_write",
    "file_move": "file_write",
    "edit_file": "file_write",
    "memory_forget": "delete",
    "memory_add": "memory_write",
    "memory_propose": "memory_write",
    "model_add": "self_modify",
    "apply_improvement": "self_modify",
    "skill_manage": "self_modify",
    "http_get": "network",
    "http_json": "network",
    "http_json_paths": "network",
    "web_search": "network",
    "web_fetch": "network",
    "policy_propose": "policy_change",
    "policy_list": "general",
}


def classify_action(
    action: str, context: Mapping[str, Any] | None = None
) -> str:
    """Map an internal action name (``tool:shell``) to a policy action class.

    An explicit ``action_class`` in the context wins when it names a known
    class -- that is how a caller with better knowledge (a future integration)
    can classify precisely without this table growing a second roster.
    """
    ctx = context or {}
    explicit = str(ctx.get("action_class") or "").strip()
    if explicit:
        return validate_action_class(explicit)
    name = str(action or "").strip()
    if name.startswith("tool:"):
        name = name[len("tool:"):]
    mapped = _TOOL_ACTION_CLASSES.get(name)
    if mapped is not None:
        return mapped
    if name.startswith("browser_"):
        return "browser"
    if name.startswith("computer_") or name == "computer.exec":
        return "computer"
    if name.startswith("policy."):
        return "policy_change"
    return "general"


# -- durable rows ---------------------------------------------------------

async def list_policies(scope: str = DEFAULT_SCOPE) -> list[dict[str, Any]]:
    """Every policy row in one scope, ordered by action class."""
    rows = await db.fetchall(
        "SELECT * FROM action_policies WHERE scope=? ORDER BY action_class",
        (str(scope),),
    )
    return [_row_view(row) for row in rows or []]


async def get_policy(
    action_class: str, scope: str = DEFAULT_SCOPE
) -> dict[str, Any] | None:
    """The row for one (action class, scope), or ``None``."""
    row = await db.fetchone(
        "SELECT * FROM action_policies WHERE action_class=? AND scope=?",
        (validate_action_class(action_class), str(scope)),
    )
    return _row_view(row) if row is not None else None


async def set_policy(
    action_class: str,
    decision: str,
    *,
    actor: str,
    metadata: Mapping[str, Any] | None = None,
    scope: str = DEFAULT_SCOPE,
    reason: str = "",
) -> dict[str, Any]:
    """Create or replace one row and write its audit trail.

    The unique (action_class, scope) pair is the identity: a second write
    updates the same row instead of stacking a shadow policy. Every accepted
    change is one ``audit_log`` row naming the previous and the new decision.
    """
    cls = validate_action_class(action_class)
    dec = validate_decision(decision)
    scope_name = str(scope or DEFAULT_SCOPE).strip() or DEFAULT_SCOPE
    actor_name = str(actor or "").strip() or "operator"
    extra = validate_metadata(metadata)
    extra["updated_by"] = actor_name
    now = utcnow()

    existing = await db.fetchone(
        "SELECT * FROM action_policies WHERE action_class=? AND scope=?",
        (cls, scope_name),
    )
    if existing is not None:
        policy_id = str(existing["id"])
        previous = str(existing["decision"])
        merged = _decoded_metadata(existing["metadata"])
        merged.update(extra)
        await db.execute(
            "UPDATE action_policies SET decision=?, updated_at=?, metadata=? WHERE id=?",
            (dec, now, json.dumps(merged, ensure_ascii=False), policy_id),
        )
    else:
        policy_id = new_id("pol")
        previous = ""
        await db.execute(
            "INSERT INTO action_policies"
            "(id,created_at,updated_at,action_class,decision,scope,metadata) "
            "VALUES(?,?,?,?,?,?,?)",
            (policy_id, now, now, cls, dec, scope_name,
             json.dumps(extra, ensure_ascii=False)),
        )

    transition = f"{previous or 'unset'} -> {dec}"
    audit_reason = f"action policy {cls}: {transition}"
    if reason:
        audit_reason += f" ({str(reason)[:_MAX_REASON_CHARS]})"
    await db.execute(
        "INSERT INTO audit_log(ts,actor,action,resource,risk,decision,reason,metadata) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            now, actor_name, "policy.set", cls, "medium", "allowed", audit_reason,
            json.dumps(
                {
                    "policy_id": policy_id,
                    "action_class": cls,
                    "decision": dec,
                    "previous": previous or None,
                    "scope": scope_name,
                },
                ensure_ascii=False,
            ),
        ),
    )
    stored = await get_policy(cls, scope_name)
    if stored is None:  # pragma: no cover - the row was just written
        raise RuntimeError(f"action policy row for {cls!r} disappeared after write")
    return stored


async def propose_policy(
    action_class: str,
    decision: str,
    *,
    permissions: Any,
    actor: str,
    rationale: str = "",
    scope: str = DEFAULT_SCOPE,
) -> dict[str, Any]:
    """Ask for a policy change through the ordinary HIGH-risk approval path.

    This is the only model-facing write: it creates a pending proposal on the
    ``approvals`` table via ``PermissionManager.authorize`` and never touches
    ``action_policies``. The operator applies the change through the API,
    optionally presenting the resulting approval id.
    """
    cls = validate_action_class(action_class)
    dec = validate_decision(decision)
    if permissions is None:
        raise RuntimeError("policy proposals require the PermissionManager service")
    scope_name = str(scope or DEFAULT_SCOPE).strip() or DEFAULT_SCOPE
    actor_name = str(actor or "").strip() or "local"
    rationale_text = str(rationale or "").strip()[:_MAX_REASON_CHARS]
    decision_obj = await permissions.authorize(
        actor_name,
        "policy.set",
        cls,
        RiskLevel.HIGH,
        policy_action_class=cls,
        policy_decision=dec,
        policy_scope=scope_name,
        policy_rationale=rationale_text,
        command_preview=f"policy {cls} = {dec}",
    )
    return {
        "action_class": cls,
        "decision": dec,
        "scope": scope_name,
        "rationale": rationale_text,
        "applied": False,
        "allowed": bool(decision_obj.allowed),
        "requires_approval": bool(decision_obj.requires_approval),
        "approval_id": decision_obj.approval_id,
        "reason": decision_obj.reason,
    }


# -- evaluation -----------------------------------------------------------

def _risk_level(value: Any) -> RiskLevel | None:
    if isinstance(value, RiskLevel):
        return value
    try:
        return RiskLevel(str(value))
    except (TypeError, ValueError):
        return None


def _hardline_block(context: Mapping[str, Any]) -> str | None:
    """The command floor, as a denial reason, or ``None``.

    The shell policy owns the blocklist and the operator deny globs. We call its
    preflight with the real settings when the integration provides them, so the
    floor is the same one the executor enforces -- never a second copy. A
    caller that already knows the command is hardline may pass ``hardline``.
    """
    declared = context.get("hardline")
    if declared:
        return f"hardline floor: {declared}"
    command = str(context.get("command") or "")
    settings = context.get("settings")
    if not command or settings is None:
        return None
    from ..tools import shell_policy  # local: tools imports this package at load

    return shell_policy.preflight("shell", {"command": command}, settings)


def _may_preapprove(context: Mapping[str, Any], action: str) -> bool:
    """Preapprove obeys the same delegation flag as every other grant scope."""
    from .permissions import delegation_allowed, trust_flag  # local: cycle

    flag = context.get("risk_trustable")
    if flag is None:
        flag = trust_flag(context.get("risk_reason"))
    if flag is None:
        return False  # fail closed: no explicit delegation, no preapproval
    return delegation_allowed(action, bool(flag))


def _preapprove_seconds(metadata: Mapping[str, Any]) -> int:
    raw = metadata.get("ttl_seconds", PREAPPROVE_DEFAULT_SECONDS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = PREAPPROVE_DEFAULT_SECONDS
    return max(PREAPPROVE_MIN_SECONDS, min(value, PREAPPROVE_MAX_SECONDS))


async def _preapprove(
    action_class: str,
    resource: str | None,
    context: Mapping[str, Any],
    risk: RiskLevel | None,
    policy_id: str | None,
    metadata: Mapping[str, Any],
) -> PolicyDecision:
    risk_text = risk.value if risk is not None else None

    def outcome(decision: str, reason: str, grant_id: str | None = None) -> PolicyDecision:
        return PolicyDecision(
            action_class=action_class, decision=decision, reason=reason,
            source="policy", rule="preapprove", policy_id=policy_id,
            grant_id=grant_id, risk=risk_text,
        )

    if action_class in FLOOR_ACTION_CLASSES:
        # The floor owns these: preapprove can never mint authority for them.
        return outcome("ask", "hardline floor: preapprove cannot cover this action class")
    if context.get("grant_covered") or context.get("verified_approval"):
        return outcome("allow", "a valid approval or grant already covers this call")
    if risk is None:
        return outcome("ask", "preapprove needs a classified risk")
    if risk is not RiskLevel.HIGH:
        # Below HIGH the ordinary tier already runs it: there is nothing to
        # pre-approve and no durable authority to mint.
        return outcome("allow", "no approval is needed below HIGH")
    permissions = context.get("permissions")
    action = str(context.get("grant_action") or context.get("action") or "").strip()
    actor = str(context.get("actor") or "").strip()
    if permissions is None or not action or not actor:
        return outcome(
            "ask",
            "preapprove needs the approval-grants service, an action and an actor",
        )
    if not _may_preapprove(context, action):
        return outcome(
            "ask",
            "preapprove cannot cover a HIGH action the classifier did not mark delegable",
        )
    seconds = _preapprove_seconds(metadata)
    try:
        # ``*`` is the class-wide resource: the policy row is about an action
        # class, so the minted grant must cover the class, not one path. Shell
        # grants ignore it and stay bound to the exact arguments digest.
        grant_id = await permissions.grant_session(
            action,
            "*",
            seconds,
            actor,
            scope=f"policy:{policy_id}" if policy_id else "policy",
            arguments_digest=context.get("arguments_digest"),
        )
    except (TypeError, ValueError) as exc:
        return outcome("ask", f"preapprove grant refused: {exc}")
    return outcome("allow", f"preapprove minted a {seconds}s grant", grant_id)


async def evaluate(
    action_class: str,
    resource: str | None = None,
    context: Mapping[str, Any] | None = None,
) -> PolicyDecision:
    """Apply the precedence contract to one call.

    ``context`` understands: ``risk`` (RiskLevel or name), ``scope``,
    ``settings`` (needed for the command floor), ``command`` (shell text),
    ``risk_reason``/``risk_trustable`` (the classifier's delegation flag),
    ``grant_covered`` / ``verified_approval`` (an existing authority already
    covers the call), ``path_violation``, ``permissions`` (the grants service,
    required for a ``preapprove`` mint), ``actor``, ``grant_action`` (the action
    name stored on a grant, e.g. ``tool:shell``), ``arguments_digest``,
    ``approvals_required`` and ``approval_mode`` (the operator's HIGH-risk gate
    settings the floor respects).
    """
    ctx: dict[str, Any] = dict(context or {})
    cls = validate_action_class(action_class)
    risk = _risk_level(ctx.get("risk"))
    risk_text = risk.value if risk is not None else None

    # 1. Hardline command floor and 2. the workspace path floor come first.
    hardline = _hardline_block(ctx)
    if hardline:
        return PolicyDecision(
            action_class=cls, decision="block", reason=hardline,
            source="floor", risk=risk_text,
        )
    violation = str(ctx.get("path_violation") or "").strip()
    if violation:
        return PolicyDecision(
            action_class=cls, decision="block",
            reason=f"workspace floor: {violation}", source="floor", risk=risk_text,
        )

    scope = str(ctx.get("scope") or DEFAULT_SCOPE)
    row = await get_policy(cls, scope)
    rule = str(row["decision"]) if row is not None else None
    policy_id = str(row["id"]) if row is not None else None
    metadata = row["metadata"] if row is not None else {}
    covered = bool(ctx.get("grant_covered") or ctx.get("verified_approval"))

    if rule == "block":
        base = PolicyDecision(
            cls, "block", "operator policy blocks this action", "policy", rule,
            policy_id, risk=risk_text,
        )
    elif rule == "preapprove":
        base = await _preapprove(cls, resource, ctx, risk, policy_id, metadata)
    elif rule == "ask":
        base = PolicyDecision(
            cls, "ask", "operator policy requires an approval", "policy", rule,
            policy_id, risk=risk_text,
        )
    elif rule == "allow":
        if risk is RiskLevel.HIGH and not covered:
            base = PolicyDecision(
                cls, "ask",
                "allow cannot lower a HIGH action below approval without a covering grant",
                "policy", rule, policy_id, risk=risk_text,
            )
        else:
            base = PolicyDecision(
                cls, "allow", "operator policy allows this action", "policy", rule,
                policy_id, risk=risk_text,
            )
    else:
        base = PolicyDecision(
            cls, "default", "no action policy row", "default", risk=risk_text,
        )

    # The floor classes are never below ``ask`` while HIGH-risk work is
    # approval-gated, whatever the row said. A caller that explicitly relaxed
    # the HIGH gate (``approval_mode: off`` or ``high_risk_requires_approval:
    # false``) is not overruled here: the floor bounds the policy row, not the
    # operator's own setting.
    if (
        cls in FLOOR_ACTION_CLASSES
        and risk is RiskLevel.HIGH
        and _SEVERITY[base.decision] < _SEVERITY["ask"]
        and ctx.get("approvals_required") is not False
        and str(ctx.get("approval_mode") or "") != "off"
    ):
        return PolicyDecision(
            action_class=cls, decision="ask",
            reason=f"hardline floor ({cls}): {base.reason}",
            source="floor", rule=base.rule, policy_id=base.policy_id,
            grant_id=base.grant_id, risk=risk_text,
        )
    return base


__all__ = [
    "ACTION_CLASSES",
    "DECISIONS",
    "DEFAULT_SCOPE",
    "FLOOR_ACTION_CLASSES",
    "PREAPPROVE_DEFAULT_SECONDS",
    "PREAPPROVE_MAX_SECONDS",
    "PolicyDecision",
    "classify_action",
    "evaluate",
    "get_policy",
    "list_policies",
    "propose_policy",
    "set_policy",
    "validate_action_class",
    "validate_decision",
    "validate_metadata",
]

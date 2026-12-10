"""Model-facing action-policy tools: read rows, propose changes.

A model can never apply a policy row. ``policy_propose`` routes the proposal
through the ordinary HIGH-risk approval path
(``PermissionManager.authorize``) and returns the pending approval id. The
operator applies the change through the API (``PUT /policies/{action_class}``),
optionally presenting that approval id. ``policy_list`` is read-only.
"""

from __future__ import annotations

from typing import Any

from ..contracts import RiskLevel, ToolSpec
from ..security import policy as action_policy

POLICY_LIST = "policy_list"
POLICY_PROPOSE = "policy_propose"

_MAX_RATIONALE = 500


def _permissions(ctx: dict[str, Any]) -> Any:
    services = ctx.get("services")
    manager = ctx.get("permissions") or (
        services.get("permissions") if isinstance(services, dict) else None
    )
    if manager is None:
        raise RuntimeError(
            "policy tools require the PermissionManager service "
            "(ctx['permissions'] or ctx['services']['permissions'])"
        )
    return manager


def _model_specs() -> list[ToolSpec]:
    """Fresh specs for the model-callable policy surface."""
    return [
        ToolSpec(
            name=POLICY_LIST,
            description=(
                "List the operator's per-action policy rows (allow/ask/block/"
                "preapprove) with the valid action classes and decisions."
            ),
            category="policy",
            risk=RiskLevel.LOW,
            permissions=["policy"],
            resource_field="",
            input_schema={
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "minLength": 1, "maxLength": 64},
                },
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            name=POLICY_PROPOSE,
            description=(
                "Propose a change to one action policy row. This never applies "
                "the change: it creates a pending approval through the ordinary "
                "HIGH-risk gate and returns its id. Only the operator API can "
                "apply it."
            ),
            category="policy",
            risk=RiskLevel.MEDIUM,
            permissions=["policy"],
            resource_field="",
            input_schema={
                "type": "object",
                "properties": {
                    "action_class": {
                        "type": "string",
                        "enum": sorted(action_policy.ACTION_CLASSES),
                    },
                    "decision": {
                        "type": "string",
                        "enum": list(action_policy.DECISIONS),
                    },
                    "rationale": {
                        "type": "string",
                        "maxLength": _MAX_RATIONALE,
                    },
                },
                "required": ["action_class", "decision"],
                "additionalProperties": False,
            },
        ),
    ]


async def _policy_list(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    scope = str(args.get("scope") or action_policy.DEFAULT_SCOPE).strip()
    rows = await action_policy.list_policies(scope)
    return {
        "scope": scope,
        "count": len(rows),
        "policies": rows,
        "action_classes": [
            {"name": name, "description": text}
            for name, text in sorted(action_policy.ACTION_CLASSES.items())
        ],
        "decisions": list(action_policy.DECISIONS),
    }


async def _policy_propose(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    permissions = _permissions(ctx)
    actor = str(ctx.get("actor") or "local").strip() or "local"
    return await action_policy.propose_policy(
        args.get("action_class"),
        args.get("decision"),
        permissions=permissions,
        actor=actor,
        rationale=str(args.get("rationale") or ""),
    )


_HANDLERS = {
    POLICY_LIST: _policy_list,
    POLICY_PROPOSE: _policy_propose,
}


def register(registry: Any, services: Any = None) -> list[str]:
    """Register the model-safe policy tools and return their names."""
    names: list[str] = []
    for spec in _model_specs():
        registry.register(spec, _HANDLERS[spec.name])
        names.append(spec.name)
    return names


__all__ = ["POLICY_LIST", "POLICY_PROPOSE", "register"]

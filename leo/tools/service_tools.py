"""Owner-only tools for the LEO service: status, restart and log tail.

These are deliberately narrow. ``service_status`` and ``service_logs`` only
observe; ``service_restart`` asks for a HIGH-risk approval, refuses every
unattended or delegated turn before that approval can be parked, and then
delegates a graceful, bounded stop-and-start to :mod:`leo.service_control`.

The supervisor (systemd user unit or launchd LaunchAgent) and its unit name
come from the operator's environment or a fixed default -- never from model
input -- and no command is ever passed through a shell.
"""

from __future__ import annotations

from typing import Any, Mapping

from .. import service_control
from ..contracts import RiskLevel, ToolSpec, current_turn_context, is_internal_principal

TOOL_NAMES = ("service_status", "service_restart", "service_logs")

# A turn from one of these sources has no human at the gate: it can neither
# obtain a fresh approval nor be trusted to bounce the process everyone shares.
_UNATTENDED_SOURCES = frozenset(
    {"scheduled", "schedule", "unattended", "agent", "subagent", "automation", "worker", "system"}
)
# Live human surfaces. Anything else (a generated prompt re-entering chat, a
# webhook, a goal continuation) is refused.
_LIVE_OWNER_SOURCES = frozenset(
    {"chat", "gateway", "api", "cli", "web", "tui", "operator"}
)
# A subagent's actor/principal is namespaced (``agent:<id>``). The bare
# namespaces are internal too, so match whole names rather than prefixes:
# a human principal called "agentic" is not a delegated agent.
_INTERNAL_NAMESPACES = frozenset(
    {"agent", "subagent", "automation", "scheduler", "worker", "system", "goal", "scheduled"}
)


def _refusal(ctx: Mapping[str, Any], *, write: bool = False) -> str | None:
    """Why this turn may not control the service, or None for a live owner turn.

    Observation (status/logs) is allowed from any live human turn. Acting on
    the service (restart) additionally needs an owner principal: a delegated
    agent inherits its parent's principal, so the source check alone would let
    a nested agent restart the process from inside an owner chat.
    """
    turn = current_turn_context()
    source = str(
        (getattr(turn, "source", "") if turn is not None else "")
        or ctx.get("source")
        or ""
    ).strip().lower()
    principal = str(
        (getattr(turn, "principal", "") if turn is not None else "")
        or ctx.get("principal")
        or ""
    ).strip().lower()
    actor = str(ctx.get("actor") or "").strip().lower()

    # Depth is the trusted signal for delegated work; the source/principal
    # checks below cover the rest (scheduled jobs, generated prompts).
    try:
        depth = int(ctx.get("agent_depth") or 0)
    except (TypeError, ValueError):
        depth = 0
    if depth > 0:
        return f"service control is refused inside a subagent (depth {depth})"
    if source in _UNATTENDED_SOURCES:
        return f"service control is refused for an unattended or delegated turn (source: {source})"
    if source and source not in _LIVE_OWNER_SOURCES:
        return f"service control requires a live owner turn (source: {source})"
    for identity in (principal, actor):
        if not identity:
            continue
        if is_internal_principal(identity):
            return f"service control is refused for a delegated agent ({identity})"
        if identity in _INTERNAL_NAMESPACES or identity.startswith(
            tuple(f"{name}:" for name in _INTERNAL_NAMESPACES)
        ):
            return f"service control is refused for an internal principal ({identity})"
    if write and not _owner_principal(principal, actor):
        return (
            "restarting the service requires an owner principal "
            f"(got {principal or actor or 'unknown'})"
        )
    return None


def _owner_principal(principal: str, actor: str) -> bool:
    """True when one of the identities is the operator's own session.

    ``operator`` (and ``operator:*``) is the explicit operator namespace; the
    bare ``local``/``cli``/``chat``/``api-token`` principals are the owner's own
    channels, which LEO's chats are (1:1 with the owner). A channel sender id
    or a namespaced agent is neither.
    """
    owner = frozenset({"operator", "local", "cli", "chat", "api-token"})
    for identity in (principal, actor):
        if not identity:
            continue
        if identity in owner or identity.startswith("operator:"):
            return True
    return False


def _app(ctx: Mapping[str, Any]) -> Any:
    services = ctx.get("services")
    if isinstance(services, Mapping):
        return services.get("app")
    return None


def _platform(ctx: Mapping[str, Any]) -> str | None:
    app = _app(ctx)
    value = getattr(app, "platform", None) if app is not None else None
    return str(value) if value else None


async def service_status(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Report the installed service's running state, pid, uptime and version."""
    refusal = _refusal(ctx)
    if refusal:
        return {"success": False, "error": refusal}
    snapshot = service_control.status(platform=_platform(ctx))
    return {"success": True, **snapshot.as_dict()}


async def service_logs(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Tail a bounded number of lines from the service log."""
    refusal = _refusal(ctx)
    if refusal:
        return {"success": False, "error": refusal}
    lines = args.get("lines", service_control.DEFAULT_LOG_LINES)
    result = service_control.logs(lines, platform=_platform(ctx))
    return {"success": result.get("error") is None, **result}


async def service_restart(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Gracefully restart the service after an owner approval.

    The executor has already enforced HIGH risk + approval before this runs;
    this handler re-checks the turn class, because an approval row must never
    be created for a turn that could never legitimately answer it.
    """
    refusal = _refusal(ctx, write=True)
    if refusal:
        return {"success": False, "error": refusal}
    report = service_control.restart(platform=_platform(ctx))
    ok = bool(report.get("restarted"))
    return {
        "success": ok,
        **report,
        "message": (
            f"{report.get('name') or 'service'} restarted"
            + (f" (pid {report['pid']}, version {report.get('version')})" if report.get("pid") else "")
            if ok
            else f"restart failed: {report.get('error') or 'unknown error'}"
        ),
    }


_SCHEMA_EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}


def _specs() -> list[tuple[ToolSpec, Any]]:
    return [
        (
            ToolSpec(
                name="service_status",
                description=(
                    "Report the LEO service's running state, pid, uptime and version "
                    "from the installed service manager."
                ),
                category="ops",
                risk=RiskLevel.LOW,
                permissions=["ops:read"],
                input_schema=dict(_SCHEMA_EMPTY),
                resource_field="",
            ),
            service_status,
        ),
        (
            ToolSpec(
                name="service_logs",
                description=(
                    "Tail the most recent lines of the LEO service log "
                    "(journalctl on Linux, the LaunchAgent log files on macOS)."
                ),
                category="ops",
                risk=RiskLevel.LOW,
                permissions=["ops:read"],
                input_schema={
                    "type": "object",
                    "properties": {
                        "lines": {"type": "integer", "minimum": 1,
                                  "maximum": service_control.MAX_LOG_LINES},
                    },
                    "additionalProperties": False,
                },
                resource_field="",
            ),
            service_logs,
        ),
        (
            ToolSpec(
                name="service_restart",
                description=(
                    "Gracefully restart the LEO service: request a stop, wait a "
                    "bounded time, then start, reporting the new pid and version. "
                    "Requires owner approval; refused for delegated or unattended turns."
                ),
                category="ops",
                risk=RiskLevel.HIGH,
                permissions=["ops:restart"],
                input_schema=dict(_SCHEMA_EMPTY),
                resource_field="",
            ),
            service_restart,
        ),
    ]


def register(registry: Any, services: Any = None) -> list[str]:
    """Register the service tools and return their names in order."""
    registered: list[str] = []
    for spec, implementation in _specs():

        async def handler(args: dict[str, Any], ctx: dict[str, Any], _impl=implementation) -> Any:
            return await _impl(args, ctx)

        registry.register(spec, handler)
        registered.append(spec.name)
    return registered


__all__ = ["register", "TOOL_NAMES"]

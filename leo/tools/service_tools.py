"""Owner-only tools for the LEO service: status, restart and log tail.

These are deliberately narrow. ``service_status`` and ``service_logs`` only
observe; ``service_restart`` asks for a HIGH-risk approval, refuses every
unattended or delegated turn before that approval can be parked, and then
delegates a graceful, bounded stop-and-start to :mod:`leo.service_control`.

The supervisor (systemd unit or launchd LaunchAgent), the systemd scope the
unit lives in and the unit name come from the operator's environment or are
detected -- never from model input -- and no command is ever passed through a
shell.
"""

from __future__ import annotations

from typing import Any, Mapping

from .. import service_control
from ..config import Settings
from ..contracts import RiskLevel, ToolSpec, current_turn_context, is_internal_principal

TOOL_NAMES = ("service_status", "service_restart", "service_logs")

# A turn from one of these sources has no human at the gate: it can neither
# obtain a fresh approval nor be trusted to bounce the process everyone shares.
_UNATTENDED_SOURCES = frozenset(
    {"scheduled", "schedule", "unattended", "agent", "subagent", "automation", "worker", "system"}
)
# Live human surfaces. Anything else (a generated prompt re-entering chat, a
# webhook, a goal continuation) is refused.
# The HTTP API is deliberately absent: a loopback request with no token is
# admitted as ``local`` (see the API auth middleware), so an ``api`` source
# proves a local caller, not the owner. Restart over HTTP is not offered; the
# CLI or a chat turn is. Observation still goes through ``_refusal``'s source
# check, so api callers get the same answer as everyone else.
_LIVE_OWNER_SOURCES = frozenset(
    {"chat", "gateway", "cli", "web", "tui", "operator"}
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
    """True only for the operator's own session, never a generic channel.

    ``operator``/``operator:*`` is the explicit operator namespace. Beyond it,
    an identity is the owner only when it is one of the owner's configured ids
    (``security.owner`` or the ``security.notify.target`` the owner receives
    approvals at), or a bare local process principal (``local``/``cli``) --
    code running as the owner on the owner's machine.

    ``chat`` and ``api-token`` are deliberately NOT owners: ``chat`` is every
    chat turn (any admitted sender), and a loopback HTTP caller is admitted as
    ``local``/``api-token`` without proving it is the owner. Restarting the
    shared process needs more than "some turn" -- the explicit operator, a
    configured owner id, or a local CLI process.
    """
    owner_ids = _configured_owner_ids()
    for identity in (principal, actor):
        text = _principal_name(identity)
        if not text:
            continue
        if text == "operator" or text.startswith("operator:"):
            return True
        if text in {"local", "cli"}:
            return True
        if text in owner_ids:
            return True
    return False


def _principal_name(identity: str) -> str:
    """The bare id of an identity: ``channel:123`` / ``chat:123`` -> ``123``."""
    text = str(identity or "").strip().lower()
    for prefix in ("channel:", "chat:"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def _configured_owner_ids() -> frozenset[str]:
    """Owner ids configured in ``security.owner`` / ``security.notify.target``.

    Read from the app's live settings when the composition root wired one in;
    otherwise from the same ``leo.yaml`` every other component loads. A missing
    or broken config yields no extra owners -- the allowlist only ever shrinks.
    """
    values: list[str] = []
    settings = _app_settings()
    if settings is None:
        try:
            settings = Settings.load()
        except Exception:  # noqa: BLE001 - an unreadable config grants nothing
            return frozenset()
    security = getattr(settings, "security", None)
    values.append(str(getattr(security, "owner", "") or ""))
    values.append(str(getattr(getattr(security, "notify", None), "target", "") or ""))
    ids: set[str] = set()
    for value in values:
        for part in str(value).replace(",", " ").split():
            name = _principal_name(part)
            if name:
                ids.add(name)
    return frozenset(ids)


def _app(ctx: Mapping[str, Any]) -> Any:
    services = ctx.get("services")
    if isinstance(services, Mapping):
        return services.get("app")
    return None


# The services mapping this registrar was called with (see register()).
_SERVICES: Mapping[str, Any] = {}


def _app_settings() -> Any:
    """The live settings from the app service, when one is wired in."""
    app = _app({"services": _SERVICES})
    return getattr(app, "settings", None) if app is not None else None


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
    if ok:
        message = f"{report.get('name') or 'service'} restarted"
        if report.get("pid"):
            message += f" (pid {report['pid']}, version {report.get('version')})"
    elif report.get("restart_aborted"):
        message = (
            "restart aborted: "
            f"{report.get('error') or 'unknown error'}"
            + (
                ", service started again"
                if report.get("started_again")
                else ", service could NOT be started again"
            )
        )
    else:
        message = f"restart failed: {report.get('error') or 'unknown error'}"
    return {"success": ok, **report, "message": message}


_SCHEMA_EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}


def _specs() -> list[tuple[ToolSpec, Any]]:
    return [
        (
            ToolSpec(
                name="service_status",
                description=(
                    "Report the LEO service's running state, pid and uptime from the "
                    "installed service manager. ``version`` is this client's version "
                    "(``version_source: client``), not the running service's."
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
    global _SERVICES
    # The composition root passes its live services here; the owner check reads
    # the owner ids from the same settings the rest of the process uses.
    _SERVICES = dict(services) if isinstance(services, Mapping) else {}
    registered: list[str] = []
    for spec, implementation in _specs():

        async def handler(args: dict[str, Any], ctx: dict[str, Any], _impl=implementation) -> Any:
            return await _impl(args, ctx)

        registry.register(spec, handler)
        registered.append(spec.name)
    return registered


__all__ = ["register", "TOOL_NAMES"]

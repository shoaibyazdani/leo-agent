"""Built-in slash commands implemented against real LEO services.

Nothing here calls a model: every handler either reads durable state through an
existing service or performs a mutation through an existing, audited path. The
dispatcher in :mod:`leo.commands.registry` runs ``PermissionManager.authorize``
before the handler, so the risk declared on each spec is enforced for chat, CLI,
API and gateway callers alike.

Commands LEO cannot honestly perform are registered as *unavailable* specs with
a reason. They stay visible in ``/help`` and ``GET /commands`` but dispatch
returns an explicit ``unsupported`` result instead of pretending to work.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .. import db, maintenance, service_control
from ..config import Settings
from ..contracts import MemoryCategory, MemoryKind, RiskLevel, ToolCall, new_id, utcnow
from ..security.permissions import ApprovalRequired
from ..skills import staging
from ..tools import conversation_tools
from ..tools.mcp_client import register_mcp_tools
from ..update import UpdateDeps, UpdateManager
from ..update.channels import DEFAULT_CHANNEL, GitRunner, resolve_channel
from ..update.check import UpdateCheck, check_for_update
from ..update.install_source import detect_install_source
from ..update.standalone import apply_standalone, check_standalone, is_standalone_source
from .registry import (
    ALL_SURFACES,
    ArgumentSpec,
    CHAT_SURFACES,
    CommandContext,
    CommandRegistry,
    CommandResult,
    CommandSpec,
)

# Read-only command output is bounded: a slash result travels into chat panels
# and SSE frames, so one command must never stream an unbounded table.
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_MESSAGE = 12_000

# Tool/gateway payload topics contain user content and tool output. Without an
# authenticated operator principal they are filtered out of /events and /debug.
SENSITIVE_TOPICS = ("tool.", "gateway.")


# ---------------------------------------------------------------------------
# helpers


def _dump(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, (list, tuple)):
        return [_dump(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _dump(item) for key, item in value.items()}
    return value


def _truncate(text: str, limit: int = MAX_MESSAGE) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "\n… [truncated]"


def _token_limit(ctx: CommandContext, default: int = DEFAULT_LIMIT, cap: int = MAX_LIMIT) -> int:
    raw = ctx.option("--limit", "-n")
    if raw is None and ctx.argv and ctx.argv[-1].isdigit():
        raw = ctx.argv[-1]
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError) as exc:
        raise ValueError("limit must be an integer") from exc
    return max(1, min(value, cap))


def _kv(argv: Iterable[str]) -> tuple[list[str], dict[str, str]]:
    """Split free words from ``key=value`` options (no shell interpolation)."""
    words: list[str] = []
    values: dict[str, str] = {}
    for token in argv:
        if "=" in token and not token.startswith("--"):
            key, value = token.split("=", 1)
            if key:
                values[key.strip()] = value
        else:
            words.append(token)
    return words, values


def _redact(ctx: CommandContext, text: str, limit: int = MAX_MESSAGE) -> str:
    redact = getattr(ctx.app, "_redact", None)
    try:
        return str(redact(text))[:limit] if callable(redact) else str(text)[:limit]
    except Exception:  # noqa: BLE001 - redaction must never break a response
        return str(text)[:limit]


async def _audit(
    ctx: CommandContext,
    action: str,
    resource: str,
    reason: str,
    *,
    risk: RiskLevel | str = RiskLevel.LOW,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    """Record the durable side effect itself, beyond the dispatch decision."""
    await db.execute(
        "INSERT INTO audit_log(ts,actor,action,resource,risk,decision,reason,metadata) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            utcnow(), ctx.actor, action, resource,
            RiskLevel(risk).value, "allowed", reason,
            json.dumps(dict(metadata or {}), default=str),
        ),
    )


async def _check_risk(
    ctx: CommandContext, action: str, resource: str, risk: RiskLevel,
    arguments: dict[str, Any],
) -> CommandResult | None:
    """Finer-grained gate for a mutating subcommand inside a mixed-risk spec.

    The dispatcher checks the spec's baseline risk. A single spec can contain
    both read-only and mutating subcommands (``/memory``, ``/agents``), so the
    mutating branch makes its own decision through the same PermissionManager.
    """
    permissions = getattr(ctx.app, "permissions", None)
    if permissions is None or not hasattr(permissions, "authorize"):
        return None
    decision = await permissions.authorize(
        ctx.actor, action, resource, risk,
        approval_id=ctx.approval_id, arguments=arguments,
        command=action, surface=ctx.surface, channel=ctx.channel,
    )
    if getattr(decision, "requires_approval", False):
        return CommandResult.pending(
            ctx.raw.split()[0].lstrip("/") or action,
            f"Approval required for {action}. "
            "An operator can approve it in the CLI (/approvals), then retry with ",
            decision.approval_id,
        )
    if not getattr(decision, "allowed", False):
        return CommandResult.denied(action, f"Permission denied: {decision.reason}")
    return None


async def _check_high_risk(
    ctx: CommandContext, action: str, resource: str, arguments: dict[str, Any]
) -> CommandResult | None:
    return await _check_risk(ctx, action, resource, RiskLevel.HIGH, arguments)


async def _emit(app: Any, topic: str, **payload: Any) -> None:
    emit = getattr(getattr(app, "events", None), "emit", None)
    if callable(emit):
        try:
            await emit(topic, **payload)
        except Exception:  # noqa: BLE001 - observability cannot fail a mutation
            pass


def _require_service(ctx: CommandContext, name: str) -> Any:
    service = getattr(ctx.app, name, None)
    if service is None:
        raise RuntimeError(f"LEO service {name!r} is not available")
    return service


def _operator(ctx: CommandContext) -> bool:
    registry = ctx.registry
    return (
        ctx.principal in registry.operator_principals
        and ctx.surface in registry.operator_surfaces
    )


def _summary(
    ctx: CommandContext, command: str, message: str, data: dict[str, Any] | None = None,
    *, limit: int = MAX_MESSAGE,
) -> CommandResult:
    return CommandResult.ok(command, _redact(ctx, _truncate(message, limit), limit), data or {})


# ---------------------------------------------------------------------------
# help / identity / health


async def help_command(ctx: CommandContext) -> CommandResult:
    filter_text = ""
    page = 1
    for token in ctx.argv:
        if token in ("--page", "-p"):
            continue
        if token.isdigit() and not filter_text:
            page = int(token)
        elif token.startswith("-"):
            continue
        elif not filter_text:
            filter_text = token
    catalog = ctx.registry.help(
        filter_text or None, principal=ctx.principal, surface=ctx.surface, page=page
    )
    return _summary(ctx, "help", catalog["text"], catalog, limit=25_000)


async def commands_command(ctx: CommandContext) -> CommandResult:
    page = ctx.argv[0] if ctx.argv and ctx.argv[0].isdigit() else ctx.option("--page", "-p", default="1")
    catalog = ctx.registry.help(
        principal=ctx.principal, surface=ctx.surface, page=page or 1, per_page=100
    )
    return _summary(ctx, "commands", catalog["text"], catalog, limit=25_000)


async def status_command(ctx: CommandContext) -> CommandResult:
    app = ctx.app
    health = await app.health()
    pending = await app.permissions.pending_approvals()
    reported = getattr(getattr(app, "router", None), "status", None)
    model = reported() if callable(reported) else app.settings.model_status()
    reasoning: dict[str, Any] = {}
    selector = getattr(app, "reasoning_selection", None)
    if callable(selector):
        try:
            selection = await selector(ctx.conversation_id)
            reasoning = {
                key: selection.get(key)
                for key in ("effort", "effort_source", "show", "show_source", "scope")
            }
        except Exception:  # status must survive a broken settings read
            reasoning = {}
    data = {
        "health": health,
        "pending_approvals": len(pending),
        "model": {k: model.get(k) for k in ("status", "simulated", "default", "routable_live_providers") if k in model},
        "reasoning": reasoning,
    }
    message = (
        f"LEO {health.get('status', 'unknown')} (v{health.get('version', '?')}); "
        f"tools={health.get('tools', '?')}, skills={health.get('skills', '?')}, "
        f"agents={health.get('agents', '?')}; pending approvals={len(pending)}; "
        f"model={model.get('status', 'unknown')}"
    )
    if reasoning:
        display = "on" if reasoning.get("show") else "off"
        message += (
            f"; reasoning={reasoning.get('effort') or 'unset'}"
            f" ({reasoning.get('effort_source') or 'unset'}), display={display}"
        )
    return _summary(ctx, "status", message, data)


async def whoami_command(ctx: CommandContext) -> CommandResult:
    allowed = ctx.registry.catalog(principal=ctx.principal, surface=ctx.surface)
    data = {
        "principal": ctx.principal,
        "surface": ctx.surface,
        "channel": ctx.channel,
        "actor": ctx.actor,
        "admin": ctx.principal in ctx.registry.admin_principals,
        "operator": _operator(ctx),
        "allowed_commands": [item["name"] for item in allowed if item["allowed_for_caller"]],
    }
    message = (
        f"principal={ctx.principal}, surface={ctx.surface}, channel={ctx.channel}, "
        f"actor={ctx.actor}; {len(data['allowed_commands'])} commands permitted"
    )
    if ctx.surface == "chat":
        message += "; chat actors cannot resolve approvals"
    return _summary(ctx, "whoami", message, data)


async def version_command(ctx: CommandContext) -> CommandResult:
    health = await ctx.app.health()
    message = f"LEO v{health.get('version', '0.1.0')} (status={health.get('status', 'unknown')})"
    return _summary(ctx, "version", message, {"version": health.get("version")})


_CONFIG_KEYS = {
    "app_name": lambda s: s.app_name,
    "environment": lambda s: s.environment,
    "default_provider": lambda s: s.models.default,
    "fallback_provider": lambda s: s.models.fallback,
    "reasoning_effort": lambda s: s.models.reasoning_effort,
    "reasoning_show": lambda s: s.models.reasoning_show,
    "db_path": lambda s: str(s.db_path),
    "workspace_only": lambda s: s.security.workspace_only,
    "allow_medium_risk": lambda s: s.security.allow_medium_risk,
    "high_risk_requires_approval": lambda s: s.security.high_risk_requires_approval,
    "approval_timeout_seconds": lambda s: s.security.approval_timeout_seconds,
    "max_tool_calls_per_task": lambda s: s.security.max_tool_calls_per_task,
    "max_agent_depth": lambda s: s.security.max_agent_depth,
    "tick_seconds": lambda s: s.automation.tick_seconds,
    "max_concurrent_tasks": lambda s: s.automation.max_concurrent_tasks,
    "server.host": lambda s: s.server.host,
    "server.port": lambda s: s.server.port,
    "live_actions": lambda s: s.computer.live_actions,
}


async def config_command(ctx: CommandContext) -> CommandResult:
    settings = ctx.app.settings
    sub = ctx.argv[0].lower() if ctx.argv else "show"
    if sub in ("set", "unset"):
        return CommandResult.unsupported(
            "config",
            "LEO does not support runtime configuration writes through slash commands; "
            "edit leo.yaml and restart. No value was changed.",
        )
    if sub == "get":
        key = ctx.require(1, "config key")
        if key not in _CONFIG_KEYS:
            raise ValueError(f"unknown config key {key!r}; available: {', '.join(sorted(_CONFIG_KEYS))}")
        value = _CONFIG_KEYS[key](settings)
        return _summary(ctx, "config", f"{key} = {value}", {"key": key, "value": value})
    values = {key: getter(settings) for key, getter in sorted(_CONFIG_KEYS.items())}
    return _summary(ctx, "config", "Read-only LEO configuration snapshot", values)


def _provider_list(providers: Mapping[str, Any], current: str, *, columns: int = 3) -> str:
    """Models in columns, the current one marked — scannable in a chat panel.

    Each provider entry carries exactly one model, so listing the provider name
    AND the model name doubled every row. One name per cell, ``*`` on the
    default, disabled entries named once at the end.
    """
    enabled = [name for name, cfg in sorted(providers.items()) if getattr(cfg, "enabled", True)]
    disabled = [name for name, cfg in sorted(providers.items()) if not getattr(cfg, "enabled", True)]
    width = min(28, max((len(name) for name in enabled), default=8))
    rows: list[str] = []
    step = max(1, columns)
    for index in range(0, len(enabled), step):
        cells = [
            ("* " if name == current else "  ") + name.ljust(width)
            for name in enabled[index:index + step]
        ]
        rows.append(" ".join(cells).rstrip())
    if disabled:
        rows.append("")
        rows.append("hidden: " + ", ".join(disabled))
    return "\n".join(rows) or "(none)"


def _model_picker(
    providers: Mapping[str, Any], current: str, *, page: int = 0,
    page_size: int = 8, columns: int = 2,
) -> dict[str, Any]:
    """Inline keyboard: one button per model, the default marked with a tick.

    A tap sends ``/model <name>`` back through the queue, so the switch still
    runs in the process that owns settings — the gateway only relays the tap.
    Models are paginated (``page_size`` per page) with Back/Next nav buttons
    whose callback_data is ``mdl:pg:<n>``.
    """
    enabled = [name for name, cfg in sorted(providers.items()) if getattr(cfg, "enabled", True)]
    total = len(enabled)
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, pages - 1))
    chunk = enabled[page * page_size:(page + 1) * page_size]
    rows: list[list[dict[str, str]]] = []
    step = max(1, columns)
    for index in range(0, len(chunk), step):
        row = []
        for name in chunk[index:index + step]:
            label = ("\u2713 " if name == current else "") + name
            row.append({"text": label[:48], "callback_data": f"mdl:{name}"[:64]})
        rows.append(row)
    nav: list[dict[str, str]] = []
    if page > 0:
        nav.append({"text": "\u2190 Back", "callback_data": f"mdl:pg:{page - 1}"})
    if page < pages - 1:
        nav.append({"text": "Next \u2192", "callback_data": f"mdl:pg:{page + 1}"})
    if nav:
        rows.append(nav)
    # Cancel is always last and always present: a picker left open holds the
    # operator's attention until it is dismissed, and there was no way to
    # dismiss it without choosing a model. The token is one no model button
    # can produce (a model's payload is always "mdl:<name>"), so a provider
    # literally named "close" stays selectable.
    rows.append([{"text": "\u2716 Cancel", "callback_data": "mdl:__cancel__"}])
    return {"inline_keyboard": rows}


def _model_listing_message(
    providers: Mapping[str, Any], current: str, *, page: int = 0,
    page_size: int = 8, columns: int = 3,
) -> str:
    """Bare ``/model`` body: current line, the model grid, one footer line."""
    cfg_current = providers.get(current)
    current_model = str(getattr(cfg_current, "model", "") or current)
    enabled_names = [name for name, cfg in sorted(providers.items())
                     if getattr(cfg, "enabled", True)]
    total = len(enabled_names)
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, pages - 1))
    chunk = enabled_names[page * page_size:(page + 1) * page_size]
    # Build a providers view restricted to this page so _provider_list only
    # renders the current page's models.
    page_providers = {name: providers[name] for name in chunk}
    header = f"Current: * {current_model}  ({total} models, page {page + 1}/{pages})"
    body = _provider_list(page_providers, current, columns=columns)
    # Hidden providers belong to the catalogue, not to the page being shown:
    # restricting the list to one page must not make them disappear.
    hidden = [name for name, cfg in sorted(providers.items())
              if not getattr(cfg, "enabled", True)]
    footer = "`/model <name>` switch · `/model list <n>` page · `/model status` details"
    parts = [header, "", body]
    if hidden:
        parts += ["", "hidden: " + ", ".join(hidden)]
    parts += ["", footer]
    return "\n".join(parts)


def _join_body(header: str, body: str) -> str:
    """Header, blank line, body, blank line, one-line footer."""
    return "\n".join([header, "", body, "", "`/model <name>` switch · `/model status` details"])


def _persist_default_provider(provider: str) -> tuple[bool, str | None]:
    """Rewrite only the ``models.default`` scalar, preserving the rest of leo.yaml.

    A full YAML round-trip would expand the catalog's anchors and drop the
    operator's comments, so this edits the single line in place.
    """
    cfg_path = Path(os.getenv("LEO_CONFIG", "leo.yaml"))
    try:
        original = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return False, "leo.yaml is not readable"
    lines = original.splitlines()
    in_models = False
    replaced = False
    for index, line in enumerate(lines):
        if not in_models:
            if line.rstrip() == "models:":
                in_models = True
            continue
        if line and not line[0].isspace():
            break  # next top-level section
        match = re.match(r"^(\s+)default\s*:", line)
        if match:
            lines[index] = f"{match.group(1)}default: {provider}"
            replaced = True
            break
    if not replaced:
        return False, "no models.default entry found in leo.yaml"
    updated = "\n".join(lines) + ("\n" if original.endswith("\n") else "")
    try:
        cfg_path.with_name(cfg_path.name + ".bak").write_text(original, encoding="utf-8")
        temporary = cfg_path.with_name(cfg_path.name + ".tmp")
        temporary.write_text(updated, encoding="utf-8")
        os.replace(temporary, cfg_path)
    except OSError:
        return False, "could not write leo.yaml"
    return True, None


async def chatgpt_command(ctx: CommandContext) -> CommandResult:
    from ..gateway.device_login import LOCKED, command

    # Remote operations must originate at authenticated adapter ingress.
    if not _operator(ctx):
        return CommandResult.denied("chatgpt", LOCKED)
    response = asyncio.get_running_loop().create_future()

    async def show(message, rows=None):
        if not response.done():
            response.set_result(message)

    async def erase(message_id):
        pass

    await command(ctx.app.settings.paths.data.resolve(), " ".join(ctx.argv).lower() or "status",
                  ("cli", ctx.principal), show, erase)
    message = await response
    await ctx.app.router.reload_chatgpt()
    return CommandResult.ok("chatgpt", message)


async def model_command(ctx: CommandContext) -> CommandResult:
    app = ctx.app
    router = getattr(app, "router", None)
    from ..codex_device import PREFIX
    from ..gateway.device_login import ensure_device_model

    sub = ctx.argv[0].lower() if ctx.argv else "list"
    device = sub.startswith(PREFIX)
    if device:
        slug = sub[len(PREFIX):]
        available = await ensure_device_model(app.settings.paths.data.resolve(), slug)
    # A separate UI or CLI process can add or revoke the host grant.
    if callable(getattr(router, "reload_chatgpt", None)):
        await router.reload_chatgpt()
    reported = getattr(router, "status", None)
    status = reported() if callable(reported) else app.settings.model_status()
    providers = app.settings.models.providers
    current = app.settings.models.default
    if device:
        from ..models.codex_device import CodexProvider

        route = getattr(router, "providers", {}).get(sub)
        if (not available or not isinstance(route, CodexProvider) or route.model != slug
                or getattr(providers.get(sub), "kind", None) != "chatgpt-device"):
            return CommandResult.error(
                "model", f"⚠️ Could not switch to {sub}. Default remains {current}. "
                "Check /chatgpt status and /chatgpt models. If connected, restart the gateway "
                "and worker with the same user and data directory.",
                code="device_model_unavailable",
            )
    if sub == "list":
        page = 0
        if len(ctx.argv) > 1:
            try:
                page = int(ctx.argv[1])
            except (ValueError, TypeError):
                page = 0
        data = {
            name: {"model": cfg.model, "kind": cfg.kind, "enabled": cfg.enabled,
                   "default": name == current}
            for name, cfg in sorted(providers.items())
        }
        return _summary(
            ctx, "model",
            _model_listing_message(providers, current, page=page),
            {**data, "reply_markup": _model_picker(providers, current, page=page)},
        )
    if sub == "status":
        data = dict(status)
        data.setdefault("configured_default", current)
        return _summary(
            ctx, "model",
            f"model status={status.get('status', 'unknown')}, default={current}",
            data,
        )
    if sub == "reset":
        return CommandResult.unsupported(
            "model",
            "There is no implicit reset. Switch explicitly with /model <name>, "
            "or set models.default in leo.yaml and restart; no setting was changed.",
            data={"status": status},
        )
    # /model <name> switches the live default the same way the web UI control
    # does: the router reads settings.models.default per turn, so it applies to
    # the next message, and the choice is persisted so it survives a restart.
    target = providers.get(sub)
    if target is None:
        known = ", ".join(sorted(providers)) or "(none)"
        raise ValueError(f"unknown provider {sub!r}; configured: {known}")
    if not target.enabled:
        return CommandResult.unsupported(
            "model", f"provider {sub!r} is disabled; nothing was changed.",
            data={"status": status},
        )
    if not target.model:
        return CommandResult.unsupported(
            "model", f"provider {sub!r} has no model; nothing was changed.",
            data={"status": status},
        )
    app.settings.models.default = sub
    persisted, warning = _persist_default_provider(sub)
    await _audit(ctx, "slash.model.switch", sub, "default provider switched via slash")
    message = f"Default model: {sub} -> {target.model} (applies to the next turn)"
    if persisted:
        message += "; saved to leo.yaml"
    else:
        message += f"; NOT persisted ({warning or 'unknown reason'})"
    return _summary(
        ctx, "model", message,
        {"default_provider": sub, "model": target.model,
         "persisted": persisted, "warning": warning},
    )


def _reasoning_keyboard(selection: Mapping[str, Any]) -> dict[str, Any]:
    """Inline keyboard for the full /reasoning menu.

    Every button sends a plain action token back through the gateway; the brain
    turns it into the same slash command a typed request uses. No tap writes
    state directly, so CLI, API and Telegram share one mutation path.
    """
    from ..models.reasoning import EFFORT_LADDER

    rows: list[list[dict[str, str]]] = []
    active = selection.get("effort")
    levels = list(EFFORT_LADDER)
    for index in range(0, len(levels), 2):
        row: list[dict[str, str]] = []
        for level in levels[index:index + 2]:
            label = ("✓ " if level == active else "") + level
            row.append({"text": label[:48], "callback_data": f"rsn:level:{level}"[:64]})
        rows.append(row)
    scope = str(selection.get("scope") or "session")
    other = "global" if scope == "session" else "session"
    rows.append([{
        "text": f"Scope: {scope} → {other}"[:48],
        "callback_data": f"rsn:scope:{other}"[:64],
    }])
    if selection.get("show"):
        rows.append([{"text": "Hide summaries", "callback_data": "rsn:hide"}])
    else:
        rows.append([{"text": "Show summaries", "callback_data": "rsn:show"}])
    rows.append([{
        "text": "Detail: detailed" if selection.get("full") else "Detail: concise",
        "callback_data": "rsn:detail",
    }])
    rows.append([{"text": "Reset session overrides", "callback_data": "rsn:reset"}])
    rows.append([{"text": "Reset global default", "callback_data": "rsn:reset-global"}])
    return {"inline_keyboard": rows}


def _reasoning_message(app: Any, selection: Mapping[str, Any]) -> str:
    """Truthful status: effective value, its source, edit scope and display."""
    effort = selection.get("effort") or "unset"
    source = selection.get("effort_source") or "unset"
    show = "summaries on" if selection.get("show") else "summaries off"
    detail = "detailed" if selection.get("full") else "concise"
    lines = [
        "🧠 Reasoning",
        f"Active effort: {effort} ({source})",
        f"Display: {show} ({selection.get('show_source') or 'config'}); detail: {detail}",
        f"Edit scope: {selection.get('scope') or 'session'}",
        "Levels: " + ", ".join(selection.get("levels") or []),
    ]
    provider = _reasoning_provider_line(app, selection)
    if provider:
        lines.append(provider)
    return "\n".join(lines)


def _reasoning_provider_line(app: Any, selection: Mapping[str, Any]) -> str:
    """What the configured default provider will do with the next request."""
    try:
        models = app.settings.models
        name = str(getattr(models, "default", "") or "")
        cfg = (getattr(models, "providers", {}) or {}).get(name)
        provider = (getattr(getattr(app, "router", None), "providers", {}) or {}).get(name)
        parts = [f"Provider: {name or 'unset'}"]
        if cfg is not None:
            model = str(getattr(cfg, "model", "") or "")
            if model:
                parts.append(model)
        describe = getattr(provider, "describe_reasoning", None)
        preview_note = ""
        if callable(describe):
            preview = describe(selection.get("effort")) or {}
            applied = preview.get("applied")
            style = preview.get("style")
            parts.append(
                f"sends: {applied or 'nothing'}" + (f" ({style})" if style else "")
            )
            preview_note = str(preview.get("note") or "")
            if preview_note:
                parts.append(preview_note)
        elif cfg is not None:
            parts.append(f"style={getattr(cfg, 'reasoning_style', 'auto')}")

        reporter = getattr(getattr(app, "router", None), "reasoning_report", None)
        report = reporter() if callable(reporter) else {}
        requested = report.get("requested") if isinstance(report, Mapping) else None
        if requested:
            applied = report.get("applied")
            last = f"last request: {requested}"
            if applied and applied != requested:
                last += f" → {applied}"
            if report.get("style"):
                last += f" ({report['style']})"
            parts.append(last)
            note = str(report.get("note") or "")
            if note and note != preview_note:
                parts.append(note)
        return " · ".join(parts)
    except Exception:  # status rendering must never break the menu
        return ""


async def reasoning_command(ctx: CommandContext) -> CommandResult:
    """Show/set reasoning effort, scope and summary display.

    Session changes apply only to the current conversation; global changes are
    persisted in the database and survive a restart. Effort is translated to
    each provider's own parameter at request time, and an unsupported level is
    clamped downward and reported rather than silently escalated.
    """
    from ..models.reasoning import EFFORT_LADDER, parse_effort

    app = ctx.app
    state = getattr(app, "reasoning_state", None)
    if state is None:
        return CommandResult.unsupported(
            "reasoning", "Reasoning state service is not available; nothing was changed."
        )
    argv = list(ctx.argv)
    global_flag = "--global" in argv
    session_flag = "--session" in argv
    argv = [a for a in argv if a not in ("--global", "--session")]
    conversation_id = ctx.conversation_id or ""

    async def resolve() -> dict[str, Any]:
        # Read the config default at call time: clearing the global value
        # restores the YAML default, and the menu must show that immediately.
        return await state.resolve(
            conversation_id or None,
            default_effort=getattr(app.settings.models, "reasoning_effort", None),
            default_show=bool(getattr(app.settings.models, "reasoning_show", False)),
        )

    def respond(message: str, selection: Mapping[str, Any], **extra: Any) -> CommandResult:
        data = dict(selection)
        data.update(extra)
        data["reply_markup"] = _reasoning_keyboard(selection)
        # Every mutation also re-renders the current state. A one-line
        # confirmation alone would leave the human guessing what the menu now
        # says, especially after a scope switch.
        status = _reasoning_message(app, selection)
        text = f"{message}\n\n{status}" if message.strip() else status
        return _summary(ctx, "reasoning", text, data)

    selection = await resolve()
    target_scope = "global" if global_flag else "session" if session_flag else str(
        selection.get("scope") or "session"
    )

    def session_required() -> CommandResult | None:
        """Refuse a session write with no conversation instead of widening it.

        Silently turning a session-scoped tap into a global write would leak
        one user's choice into every other conversation.
        """
        if target_scope != "session" or conversation_id:
            return None
        return CommandResult.unsupported(
            "reasoning",
            "This surface has no conversation id, so a session change cannot be stored. "
            "Use --global to change the global default.",
            data={"reply_markup": _reasoning_keyboard(selection)},
        )

    arg = argv[0].lower() if argv else ""

    # -- read-only menu / status -----------------------------------------
    if arg in ("", "status", "menu", "list"):
        return respond("", selection)

    # -- edit scope -------------------------------------------------------
    if arg in ("scope", "config", "target"):
        desired = argv[1].lower() if len(argv) > 1 else (
            "global" if selection.get("scope") == "session" else "session"
        )
        if desired not in ("global", "session"):
            return CommandResult.unsupported(
                "reasoning", "scope must be global or session", data={
                    "reply_markup": _reasoning_keyboard(selection)})
        if not conversation_id:
            return CommandResult.unsupported(
                "reasoning",
                "This surface has no conversation id, so the edit scope cannot be stored. "
                "Pass --global to edit the global default.",
                data={"reply_markup": _reasoning_keyboard(selection)},
            )
        await state.set_scope(conversation_id, desired)
        selection = await resolve()
        await _audit(ctx, "slash.reasoning.scope", desired, "reasoning edit scope changed")
        return respond(f"Reasoning edit scope: {desired}", selection)
    if arg in ("global", "session"):
        if not conversation_id and arg == "session":
            return CommandResult.unsupported(
                "reasoning", "This surface has no conversation id; session scope is unavailable.",
                data={"reply_markup": _reasoning_keyboard(selection)},
            )
        await state.set_scope(conversation_id, arg)
        selection = await resolve()
        await _audit(ctx, "slash.reasoning.scope", arg, "reasoning edit scope changed")
        return respond(f"Reasoning edit scope: {arg}", selection)

    # -- display ----------------------------------------------------------
    if arg in ("show", "on", "hide", "off"):
        refused = session_required()
        if refused is not None:
            return refused
        show = arg in ("show", "on")
        if target_scope == "global":
            await state.set_global_display(show)
            await _audit(ctx, "slash.reasoning.display.global", str(show),
                         "global reasoning summary display changed")
        else:
            await state.set_display(conversation_id, show=show)
            await _audit(ctx, "slash.reasoning.display", "show" if show else "hide",
                         "reasoning summary display changed")
        selection = await resolve()
        where = "global" if target_scope == "global" else "this session"
        return respond(f"Reasoning summaries: {'on' if show else 'off'} ({where})", selection)
    if arg in ("full", "all", "detailed", "clamp", "collapse", "short", "detail", "concise"):
        if not conversation_id:
            return CommandResult.unsupported(
                "reasoning", "Detail is a per-session display setting; no conversation id here.",
                data={"reply_markup": _reasoning_keyboard(selection)},
            )
        if arg in ("full", "all", "detailed"):
            full = True
        elif arg in ("clamp", "collapse", "short", "concise"):
            full = False
        else:
            full = not bool(selection.get("full"))
        await state.set_display(conversation_id, full=full)
        selection = await resolve()
        await _audit(ctx, "slash.reasoning.display.detail", str(full),
                     "reasoning summary detail changed")
        return respond(f"Reasoning detail: {'detailed' if full else 'concise'}", selection)

    # -- reset ------------------------------------------------------------
    if arg in ("reset", "clear"):
        if target_scope == "global":
            await state.clear_global()
            sync = getattr(app, "sync_reasoning_defaults", None)
            if callable(sync):
                await sync()
            await _audit(ctx, "slash.reasoning.global.reset", "global",
                         "global reasoning settings cleared")
            selection = await resolve()
            return respond("Global reasoning settings cleared (config default applies).", selection)
        if not conversation_id:
            return CommandResult.unsupported(
                "reasoning", "No active conversation to reset.",
                data={"reply_markup": _reasoning_keyboard(selection)},
            )
        await state.clear(conversation_id)
        await _audit(ctx, "slash.reasoning.reset", conversation_id,
                     "session reasoning overrides cleared")
        selection = await resolve()
        return respond("Session reasoning overrides cleared (global default applies).", selection)

    # -- effort -----------------------------------------------------------
    level = parse_effort(arg)
    if level is None:
        return CommandResult.unsupported(
            "reasoning",
            f"unknown reasoning level {arg!r}; valid: {', '.join(EFFORT_LADDER)} "
            "(aliases: off, min, med, hi, xh, extreme). Nothing was changed.",
            data={"reply_markup": _reasoning_keyboard(selection)},
        )

    if target_scope == "session":
        refused = session_required()
        if refused is not None:
            return refused

    if target_scope == "global":
        await state.set_global(level)
        sync = getattr(app, "sync_reasoning_defaults", None)
        if callable(sync):
            await sync()
        await _audit(ctx, "slash.reasoning.global", level, "global reasoning effort set")
        selection = await resolve()
        return respond(
            f"Global reasoning effort: {level} (persisted; applies to this and new sessions)",
            selection, scope="global",
        )

    await state.set_effort(conversation_id, level)
    await _audit(ctx, "slash.reasoning.effort", level, "session reasoning effort set")
    selection = await resolve()
    return respond(
        f"Reasoning effort: {level} (this session only; applies to the next request)",
        selection, scope="session",
    )


async def usage_command(ctx: CommandContext) -> CommandResult:
    router = _require_service(ctx, "router")
    report = await router.usage_report()
    total_in = sum(int(row.get("input_tokens") or 0) for row in report)
    total_out = sum(int(row.get("output_tokens") or 0) for row in report)
    cost = sum(float(row.get("cost") or 0) for row in report)
    data = {"calls": len(report), "input_tokens": total_in, "output_tokens": total_out, "cost": cost,
            "recent": report[:_token_limit(ctx)]}
    calls = "call" if len(report) == 1 else "calls"
    message = (
        f"All recorded usage · {len(report):,} model {calls}\n"
        f"Tokens: {total_in:,} in / {total_out:,} out\n"
        f"Estimated cost: ${cost:,.2f} (assuming USD rates)"
    )
    by_model: dict[tuple[str, str], tuple[int, int, float]] = {}
    for row in report:
        key = (row.get("provider") or "Unknown provider", row.get("model") or "Unknown model")
        tokens_in, tokens_out, subtotal = by_model.get(key, (0, 0, 0.0))
        by_model[key] = (
            tokens_in + int(row.get("input_tokens") or 0),
            tokens_out + int(row.get("output_tokens") or 0),
            subtotal + float(row.get("cost") or 0),
        )
    if len(by_model) > 1:
        for (provider, model), (tokens_in, tokens_out, subtotal) in sorted(by_model.items()):
            message += f"\n{provider} / {model} · {tokens_in:,} in / {tokens_out:,} out · ${subtotal:,.2f}"
    return _summary(ctx, "usage", message, data)


async def context_command(ctx: CommandContext) -> CommandResult:
    app = ctx.app
    budget_fn = getattr(app, "_context_budget", None)
    budget = budget_fn() if callable(budget_fn) else 1024
    history_limit = getattr(app, "CONVERSATION_HISTORY_LIMIT", 50)
    conversation = ctx.conversation_id
    rows: list[Any] = []
    if conversation:
        rows = await db.fetchall(
            "SELECT role, content FROM messages WHERE conversation_id=? ORDER BY id", (conversation,)
        )
    memories = await app.memory.list(limit=1)
    tools = app.registry.list_specs()
    data = {
        "budget_tokens": budget,
        "history_limit": history_limit,
        "stored_turns": len(rows),
        "memory_records": len(await app.memory.list(limit=MAX_LIMIT)),
        "tool_specs": len(tools),
        "conversation_id": conversation,
        "compaction": "durable: /compact summarizes older turns once and replays the summary",
    }
    message = (
        f"context budget={budget} tokens; history limit={history_limit}; "
        f"stored turns={len(rows)}; memory records={data['memory_records']}; "
        f"tools={len(tools)}. Older turns are compacted durably with /compact; "
        f"each turn is also optimized to fit the budget."
    )
    return _summary(ctx, "context", message, data)


# ---------------------------------------------------------------------------
# sessions and local state


async def new_command(ctx: CommandContext) -> CommandResult:
    explicit = ctx.rest().strip()[:200] or None
    # A channel turn is keyed by (channel, subject) — usually the sender id. A
    # bare /new used to insert subject=NULL, which the gateway can never match,
    # so the command created a conversation nothing would ever use. Reuse the
    # subject of the conversation this command arrived on.
    subject = explicit
    if subject is None and ctx.conversation_id:
        row = await db.fetchone("SELECT subject FROM conversations WHERE id=?", (ctx.conversation_id,))
        subject = str(row["subject"]) if row and row["subject"] else None
    conversation_id = new_id("conv")
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) VALUES(?,?,?,?,?)",
        (conversation_id, ctx.channel, subject, utcnow(), utcnow()),
    )
    await _audit(ctx, "slash.new", conversation_id, "new conversation created")
    await _emit(ctx.app, "slash.session.new", conversation_id=conversation_id, actor=ctx.actor)
    if subject is None:
        return _summary(
            ctx, "new",
            "Fresh start ✨ New conversation is ready. "
            "Your previous chats are still saved.",
            {"conversation_id": conversation_id, "subject": subject},
        )
    return _summary(
        ctx, "new",
        "Fresh start ✨ New conversation is ready. "
        "Your previous chats are still saved — send your next message here.",
        {"conversation_id": conversation_id, "subject": subject},
    )


_UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9@._-]+\.service$")


def _own_units() -> list[str]:
    """Units that actually supervise this process, taken from our own cgroup.

    A hardcoded default unit is a guess. On this host LEO runs as three
    siblings (leo-gateway / leo-ui / leo-brain); leo-agent.service is a
    disabled leftover that cannot bind port 8765, so restarting the guessed
    unit restarted nothing and instead kick-started a crash loop each boot.
    /proc/self/cgroup is authoritative about the slice we actually live in.
    """
    units: list[str] = []
    try:
        text = Path("/proc/self/cgroup").read_text()
    except OSError:
        return []
    for line in text.splitlines():
        _, sep, path = line.partition("::")
        if not sep or not path:
            continue
        name = path.rstrip("/").rsplit("/", 1)[-1]
        if _UNIT_NAME_RE.match(name):
            units.append(name)
    return sorted(set(units))


def _unit_belongs_to_install(unit: str, install_root: str) -> bool:
    """True when this unit actually runs code from our checkout.

    FragmentPath is useless here: it is always /etc/systemd/system/foo.service,
    regardless of which checkout the unit launches. WorkingDirectory and
    ExecStart are what name the install.
    """
    if not install_root:
        return False
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["systemctl", "show", "-p", "WorkingDirectory", "-p", "ExecStart", "--value", unit],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if done.returncode != 0:
        return False
    return install_root in (done.stdout or "")


def _active_leo_units() -> list[str]:
    """Active leo* units whose unit file comes from this checkout.

    Gateways, API and brain are separate units, so restarting only the one we
    happen to live in leaves the others serving the previous config.
    """
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["systemctl", "list-units", "--type=service", "--state=active",
             "--no-legend", "--plain", "--no-pager"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if done.returncode != 0:
        return []
    root = str(_install_root())
    return sorted({
        parts[0] for parts in (line.split() for line in (done.stdout or "").splitlines())
        if parts and _UNIT_NAME_RE.match(parts[0]) and parts[0].startswith("leo")
        and _unit_belongs_to_install(parts[0], root)
    })


def _restart_targets() -> tuple[list[str], str]:
    """Resolve which units a restart must cover, and how they were chosen.

    Precedence: LEO_SERVICE_UNITS > LEO_SERVICE_UNIT > auto-detection, so an
    explicit operator setting is never overridden.
    """
    multi = (os.getenv("LEO_SERVICE_UNITS") or "").strip()
    if multi:
        return [u.strip() for u in multi.split(",") if u.strip()], "LEO_SERVICE_UNITS"
    single = (os.getenv("LEO_SERVICE_UNIT") or "").strip()
    if single:
        return [single], "LEO_SERVICE_UNIT"
    # The desktop shell supervises the backend on Windows: there are no
    # systemd units to discover, and naming one in the reply would be a lie.
    if service_control.resolve_target().manager == "desktop":
        return [service_control._desktop_pid_name()], "desktop shell"
    discovered = _active_leo_units()
    for unit in _own_units():
        if unit not in discovered:
            discovered.append(unit)
    if discovered:
        return sorted(set(discovered)), "auto-detected"
    return [_platform_default_target(platform=None)], "fallback default"


def _platform_default_target(platform: str | None = None) -> str:
    """Fallback unit/label when no env var and no auto-detection finds anything."""
    target = service_control.resolve_target(platform)
    if target.manager == "launchd":
        return service_control.DEFAULT_LAUNCHD_LABEL
    return service_control.DEFAULT_SYSTEMD_UNIT


def _can_restart_on(platform: str | None = None) -> tuple[bool, str]:
    """Return (True, reason) if a restart can be attempted on this host.

    Checks the actual supervisor, not a single binary. ``service_control``
    already knows both systemd and launchd; this just asks it.
    """
    target = service_control.resolve_target(platform)
    if target.manager == "none":
        return False, "no service manager available"
    return True, target.manager


def _spawn_restart(units: list[str], delay: int, platform: str | None = None) -> bool:
    """Detached child that restarts the units once this reply has landed.

    Uses ``service_control`` to choose the right supervisor (systemd or launchd)
    instead of hardcoding ``systemctl``.
    """
    if not units:
        return False
    can_restart, _ = _can_restart_on(platform)
    if not can_restart:
        return False
    target = service_control.resolve_target(platform)
    if target.manager == "systemd":
        joined = " ".join(units)
        # Respect the scope the unit was detected in (system units need no --user).
        scope = "--user " if target.user_scope else ""
        cmd = ["/bin/sh", "-c", f"sleep {delay}; systemctl {scope}restart {joined}"]
    elif target.manager == "launchd":
        # kickstart -k kills the running instance and starts it again, which
        # is launchd's restart (plain kickstart is a no-op while it runs).
        joined = " ".join(f"{service_control._gui_domain()}/{u}" for u in units)
        cmd = ["/bin/sh", "-c",
               f"sleep {delay}; launchctl kickstart -k {joined}"]
    elif target.manager == "desktop":
        # The desktop shell supervises this backend; the only way to bounce it
        # is to ask the shell, which is what service_control.restart does.
        # Sleep first so this reply is delivered before the reload lands.
        cmd = [sys.executable, "-c",
               f"import time; time.sleep({delay}); "
               "from leo.service_control import restart; restart()"]
    else:
        return False
    # The child must outlive this process. Windows has no setsid: there the
    # detached console is a creation flag (start_new_session is POSIX-only).
    if os.name == "nt":
        import _winapi

        extra: dict[str, Any] = {
            "creationflags": _winapi.CREATE_NEW_PROCESS_GROUP | _winapi.DETACHED_PROCESS
        }
    else:
        extra = {"start_new_session": True}
    try:
        subprocess.Popen(  # noqa: S603 - fixed argv, no shell, no user input
            cmd,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **extra,
        )
    except OSError:
        return False
    return True


async def _schedule_restart(ctx: CommandContext, command: str = "restart") -> bool:
    """Spawn a detached child that restarts the service once this reply lands."""
    units, source = _restart_targets()
    delay = max(1, int(os.getenv("LEO_RESTART_DELAY_SECONDS") or 3))
    if not _spawn_restart(units, delay):
        return False
    await _audit(
        ctx, f"slash.{command}.restart", ",".join(units),
        f"scheduled restart in {delay}s ({source})",
    )
    return True


def _install_root() -> Path:
    """The checkout LEO runs from: env override, else two levels above the package."""
    override = os.getenv("LEO_INSTALL_ROOT")
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parents[2]


def _git(*args: str, cwd: Path) -> tuple[int, str]:
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=120, check=False
    )
    return done.returncode, (done.stdout or done.stderr or "").strip()


def _update_home() -> Path:
    """LEO home for receipts/snapshots - same convention as the identity files."""
    return Path(os.getenv("LEO_HOME") or (Path.home() / ".config" / "leo"))


def _update_db_path() -> Path | None:
    """The live SQLite path, or None when this host has not chosen one."""
    return db.get_db_path() if db.database_path_configured() else None


def _update_manager() -> UpdateManager:
    """Wire the update pipeline to LEO's existing install/restart helpers."""
    return UpdateManager(UpdateDeps(
        install_root=_install_root(),
        home=_update_home(),
        git=_git,
        restart_targets=_restart_targets,
        spawn_restart=_spawn_restart,
        db_path=_update_db_path,
        restart_delay=lambda: max(1, int(os.getenv("LEO_RESTART_DELAY_SECONDS") or 3)),
    ))


_UPDATE_USAGE = (
    "Usage: /update [check [channel] [--offline] | "
    "apply [--no-snapshot] [--offline] [--no-stash] [--switch-main] [channel] | "
    "channel [name] | status | history [--limit N] | rollback yes]"
)


def _update_settings(ctx: CommandContext) -> Settings | None:
    """Live settings for this invocation, or None in a bare test context."""
    app = getattr(ctx, "app", None)
    return getattr(app, "settings", None) if app is not None else None


def _update_git(root: Path) -> GitRunner:
    """Adapt LEO's cwd-bound git helper to the update layer's runner shape."""
    def git(*args: str) -> tuple[int, str]:
        return _git(*args, cwd=root)
    return git


def _update_channel_name(ctx: CommandContext, override: str | None) -> str:
    """The channel a check will use: explicit argument, else live config."""
    if override:
        return override
    settings = _update_settings(ctx)
    return settings.updates.channel if settings is not None else DEFAULT_CHANNEL


def _update_install_hint(root: Path, *, applying: bool) -> tuple[str, dict[str, Any]]:
    """Explain how a non-git install updates, from the detected source.

    Rewriting a checkout is only honest for a git install. pip/uv-tool/brew/
    standalone installs belong to their manager, so the operator gets that
    manager's exact command instead of a vague "use your package manager".
    """
    source = detect_install_source(install_root=root)
    verdict = "Apply is refused" if applying else "No update check is possible"
    message = (
        f"Not a git checkout ({root}) - this LEO install is {source.kind}. "
        f"{verdict}: {source.update_hint}"
    )
    return message, {
        "updated": False,
        "install_kind": source.kind,
        "install_root": str(source.root),
        "update_hint": source.update_hint,
        "can_self_update": source.can_self_update,
    }


def _update_history_limit(ctx: CommandContext) -> int:
    try:
        raw = ctx.option("--limit", "-n")
    except ValueError:
        return 10
    if raw is None:
        for token in reversed(ctx.argv):
            if str(token).isdigit():
                raw = str(token)
                break
    try:
        return max(1, min(int(raw), 100)) if raw is not None else 10
    except (TypeError, ValueError):
        return 10


@dataclass(frozen=True)
class _UpdateArgs:
    """Parsed /update arguments; one field per documented surface token."""

    action: str = "apply"
    no_snapshot: bool = False
    confirmed: bool = False
    offline: bool = False
    stash: bool = True
    switch_main: bool = False
    channel: str | None = None
    unknown: tuple[str, ...] = ()


def parse_update_args(argv: Iterable[str]) -> _UpdateArgs:
    """Parse the subcommand surface without inventing flags.

    ``yes`` keeps its historical meaning (apply) unless ``rollback`` was named,
    where it is the explicit confirmation that command requires. A positional
    token is the channel override for check/apply (or the name for
    ``channel``); anything that fits no documented slot is reported, not
    guessed. Channel tokens keep their original case because git refs are
    case-sensitive.

    This is pure so every surface that wants to know what /update would do -
    the dispatcher and the TUI's confirmation gate - reads the same answer
    instead of guessing from the first token.
    """
    action = "apply"
    no_snapshot = False
    confirmed = False
    offline = False
    # Local work is parked by default: a non-technical operator should never
    # be blocked on a dirty checkout. --no-stash restores the old strictness.
    stash = True
    switch_main = False
    channel: str | None = None
    unknown: list[str] = []
    for raw in (str(arg) for arg in argv):
        token = raw.lower()
        if token in ("apply", "install"):
            action = "apply"
        elif token in ("check", "status", "history", "rollback", "channel"):
            action = token
        elif token == "--no-snapshot":
            no_snapshot = True
        elif token == "--offline":
            offline = True
        elif token == "--stash":
            stash = True
        elif token == "--no-stash":
            stash = False
        elif token == "--switch-main":
            switch_main = True
        elif token == "yes":
            confirmed = True
        elif token in ("--limit", "-n"):
            continue
        elif token.isdigit():
            continue
        elif token.startswith("--no-snapshot="):
            no_snapshot = True
        elif token.startswith("--offline="):
            offline = True
        elif token.startswith("--stash="):
            stash = token.split("=", 1)[1] not in ("0", "false", "no", "off")
        elif token.startswith("--no-stash="):
            stash = token.split("=", 1)[1] in ("0", "false", "no", "off")
        elif token.startswith("--switch-main="):
            switch_main = token.split("=", 1)[1] not in ("0", "false", "no", "off")
        elif token.startswith("-"):
            unknown.append(raw)
        elif channel is None and action in ("check", "apply", "channel"):
            channel = raw
        else:
            unknown.append(raw)
    if action == "check" and confirmed:
        action = "apply"
    return _UpdateArgs(
        action=action, no_snapshot=no_snapshot, confirmed=confirmed,
        offline=offline, stash=stash, switch_main=switch_main,
        channel=channel, unknown=tuple(unknown),
    )


def _update_action(ctx: CommandContext) -> _UpdateArgs:
    """Parse /update arguments from the command context."""
    return parse_update_args(ctx.argv)


def _update_check_report(
    name: str, result: UpdateCheck,
) -> tuple[str, dict[str, Any]]:
    """Render one channel check: what was compared, which way, and what's next.

    The downgrade warning is separate from "behind" because a target older
    than HEAD has zero incoming commits yet is exactly the case apply must
    refuse - reporting it as "up to date" would hide the direction.
    """
    target = (result.target or "")[:7] or "?"
    data: dict[str, Any] = {
        "updated": False, "channel": name, "ref": result.ref,
        "head": result.head, "target": result.target,
        "behind": result.behind, "ahead": result.ahead,
        "is_downgrade": result.is_downgrade,
        "commits": list(result.commits), "checked_at": result.checked_at,
    }
    if result.error:
        data["error"] = result.error
        return f"Update check failed (channel {name}): {result.error}", data

    ref = result.ref or "?"
    lines = [f"Channel {name} → {ref} (target {target})"]
    if result.is_downgrade:
        lines.append(
            f"⚠️ {ref} is behind HEAD by {result.ahead} commit(s): applying would "
            "downgrade. /update apply refuses this."
        )
    elif result.behind == 0:
        lines.append(
            f"Already up to date at {target} "
            f"({result.behind} behind, {result.ahead} ahead)."
        )
    else:
        lines.append(
            f"{result.behind} update(s) available "
            f"({result.behind} behind, {result.ahead} ahead)."
        )
        if result.ahead:
            lines.append("History has diverged: /update apply refuses; rebase manually.")
        if result.commits:
            lines.append("Incoming commits (newest first):")
            lines.extend(f"  • {line}" for line in result.commits)
        if result.behind > len(result.commits):
            lines.append(f"  … and {result.behind - len(result.commits)} more")
        lines.append("Send /update apply to install and restart.")
    return "\n".join(lines), data


async def _update_check(
    ctx: CommandContext, *, channel: str | None, offline: bool,
) -> CommandResult:
    root = _install_root()
    if not (root / ".git").exists():
        if is_standalone_source(root):
            from .. import __version__

            report = await asyncio.to_thread(
                check_standalone, current_version=__version__, offline=offline)
            return _summary(ctx, "update", report.message, report.data)
        message, data = _update_install_hint(root, applying=False)
        return _summary(ctx, "update", message, data)
    name = _update_channel_name(ctx, channel)
    result = await asyncio.to_thread(
        check_for_update, channel, settings=_update_settings(ctx), git=_update_git(root),
        offline=offline,
    )
    message, data = _update_check_report(name, result)
    if result.error is None and result.behind:
        await _audit(
            ctx, "slash.update.check", str(root),
            f"channel {name} ({result.ref}): {result.behind} commit(s) available",
        )
    return _summary(ctx, "update", message, data)


async def _standalone_update_apply(
    ctx: CommandContext, root: Path, *, no_snapshot: bool, offline: bool = False,
) -> CommandResult:
    """Archive installs update by release download/swap, same approval gate."""
    from .. import __version__
    from ..update.manager import _install_deps_default

    storage = getattr(_update_settings(ctx), "storage", None)
    units, source = _restart_targets()
    can_restart, _ = _can_restart_on()
    delay = max(1, int(os.getenv("LEO_RESTART_DELAY_SECONDS") or 3))
    report = await asyncio.to_thread(
        apply_standalone,
        root=root, home=_update_home(), current_version=__version__,
        db_path=_update_db_path(),
        restart=lambda: _spawn_restart(units, delay),
        install_deps=_install_deps_default,
        no_snapshot=no_snapshot,
        snapshot_keep=getattr(storage, "snapshot_keep", 2),
        snapshot_compress=getattr(storage, "snapshot_compress", False),
        snapshot_policy=getattr(storage, "snapshot_policy", "auto"),
        offline=offline,
        # The supervisor only watches when a restart can actually happen;
        # otherwise the apply reports the update unverified, like git.
        units=list(units) if can_restart else [],
        restart_delay=delay,
    )
    if report.data.get("receipt_id"):
        await _audit(
            ctx, "slash.update.apply", str(root),
            f"standalone {report.data.get('from_version')} -> "
            f"{report.data.get('to_version')}; receipt {report.data['receipt_id']}; "
            f"restarted={bool(report.data.get('restarted'))}",
        )
        if report.data.get("restarted"):
            from ..update.notices import remember

            await remember(report.data["receipt_id"])
        if report.data.get("supervisor_pid"):
            await _audit(
                ctx, "slash.update.verify", str(report.data.get("receipt_id")),
                f"supervisor pid {report.data['supervisor_pid']} watching "
                f"{report.data.get('health_url')} for "
                f"{int(report.data.get('verify_timeout') or 0)}s",
            )
    return _summary(ctx, "update", report.message, report.data)


async def _update_apply(
    ctx: CommandContext, *, no_snapshot: bool, offline: bool, channel: str | None,
    stash: bool = False, switch_main: bool = False,
) -> CommandResult:
    root = _install_root()
    if not (root / ".git").exists():
        if is_standalone_source(root):
            return await _standalone_update_apply(
                ctx, root, no_snapshot=no_snapshot, offline=offline)
        message, data = _update_install_hint(root, applying=True)
        return _summary(ctx, "update", message, data)
    resolved = resolve_channel(
        channel, settings=_update_settings(ctx), git=_update_git(root),
    )
    if not resolved.ok or resolved.ref is None:
        return _summary(
            ctx, "update",
            f"Update refused: channel {resolved.channel!r} did not resolve: "
            f"{resolved.reason or 'unknown reason'}. Nothing was changed.",
            {"updated": False, "channel": resolved.channel, "ref": None},
        )
    target_ref = resolved.ref
    expected = ctx.metadata.get("update_target") if ctx.surface == "api" else None
    if expected:
        # Compare against the configured channel again and install the exact
        # commit reviewed in the dialog, even if another fetch moves the ref.
        check = await asyncio.to_thread(
            check_for_update, channel, settings=_update_settings(ctx), git=_update_git(root),
        )
        if check.error or check.target != expected or check.ahead or not check.behind:
            return CommandResult.error("update", "Update target changed or unavailable. Check again.")
        target_ref = check.target
    storage = getattr(_update_settings(ctx), "storage", None)
    report = await asyncio.to_thread(
        _update_manager().apply,
        snapshot_keep=getattr(storage, "snapshot_keep", 2),
        snapshot_compress=getattr(storage, "snapshot_compress", False),
        no_snapshot=no_snapshot, target_ref=target_ref,
        channel=resolved.channel, offline=offline,
        stash=stash, switch_main=switch_main,
        snapshot_policy=getattr(storage, "snapshot_policy", "auto"),
    )
    data = report.data
    if data.get("receipt_id"):
        deps = data.get("deps_ok")
        deps_note = "ok" if deps else ("FAILED" if deps is False else "not needed")
        await _audit(
            ctx, "slash.update.apply", str(data.get("root") or root),
            f"channel {resolved.channel} ({resolved.ref}); "
            f"{data.get('behind', 0)} commit(s) → {data.get('head', '?')}; "
            f"receipt {data['receipt_id']}; deps {deps_note}; "
            f"restarted={bool(data.get('restarted'))}",
        )
    if data.get("restarted"):
        await _audit(
            ctx, "slash.update.restart", ",".join(data.get("units") or []),
            f"scheduled restart in {data.get('restart_delay')}s "
            f"({data.get('restart_source')})",
        )
    if data.get("supervisor_pid"):
        if data.get("restarted") and data.get("receipt_id"):
            from ..update.notices import remember

            await remember(data["receipt_id"])
        await _audit(
            ctx, "slash.update.verify", str(data.get("receipt_id")),
            f"supervisor pid {data['supervisor_pid']} watching "
            f"{data.get('health_url')} for {int(data.get('verify_timeout') or 0)}s",
        )
    return _summary(ctx, "update", report.message, data)


async def _update_channel(ctx: CommandContext, *, name: str | None) -> CommandResult:
    """Validate and select a release channel for this process.

    LEO has no runtime config writer (``/config set`` refuses by design), so a
    choice can only live in the live settings object: mutating it is honest
    for this process, and the reply says plainly that leo.yaml is unchanged.
    """
    settings = _update_settings(ctx)
    current = settings.updates.channel if settings is not None else DEFAULT_CHANNEL
    if not name:
        return _summary(
            ctx, "update", f"Current channel: {current}. {_UPDATE_USAGE}",
            {"channel": current},
        )
    root = _install_root()
    if not (root / ".git").exists():
        message, data = _update_install_hint(root, applying=False)
        return _summary(ctx, "update", message, data)
    resolved = resolve_channel(name, settings=settings, git=_update_git(root))
    if not resolved.ok or resolved.ref is None:
        return _summary(
            ctx, "update",
            f"Channel {name!r} not accepted: {resolved.reason}. Nothing changed.",
            {"channel": current, "requested": name},
        )
    if settings is None:
        return _summary(
            ctx, "update",
            f"Channel {name} resolves to {resolved.ref}, but this invocation has no "
            "live settings to hold it. Nothing was changed.",
            {"channel": current, "requested": name, "ref": resolved.ref},
        )
    previous = settings.updates.channel
    settings.updates.channel = resolved.channel
    await _audit(
        ctx, "slash.update.channel", str(root),
        f"{previous} -> {resolved.channel} ({resolved.ref}); "
        "in-memory only, leo.yaml unchanged",
        metadata={"from": previous, "to": resolved.channel, "ref": resolved.ref},
    )
    return _summary(
        ctx, "update",
        f"Channel set to {resolved.channel} → {resolved.ref} for this process. "
        "LEO has no runtime config writer, so leo.yaml is unchanged: edit "
        "updates.channel and restart to persist it.",
        {"channel": resolved.channel, "ref": resolved.ref, "persisted": False},
    )


async def _update_rollback(
    ctx: CommandContext, manager: UpdateManager, *, confirmed: bool,
) -> CommandResult:
    report = await asyncio.to_thread(manager.rollback, confirmed=confirmed)
    if confirmed:
        await _audit(
            ctx, "slash.update.rollback", str(_install_root()),
            ("rolled back " if report.updated else "did not roll back: ")
            + report.message[:400],
            risk=RiskLevel.HIGH,
            metadata={
                "from": report.data.get("from"),
                "to": report.data.get("to"),
                "receipt_id": report.data.get("receipt_id"),
            },
        )
    return _summary(ctx, "update", report.message, report.data)


async def update_command(ctx: CommandContext) -> CommandResult:
    """/update: check (read-only), apply, channel, status, history, rollback.

    A bare /update checks the configured release channel and applies available
    updates through the same guarded pipeline as explicit ``apply`` (lock,
    receipt, snapshot, fast-forward, dependency install, verify-and-rollback
    restart). Explicit ``check`` remains read-only;
    ``channel`` selects one for this process; ``status``/``history`` read the
    durable receipts; ``rollback`` needs the literal word ``yes`` because it
    moves the checkout backwards. Every precondition fails closed and every
    message only claims what the receipt can prove.
    """
    from ..update.progress import stage

    args = _update_action(ctx)
    if args.action in {"status", "history"}:
        stage("status")
    if args.unknown:
        return _summary(
            ctx, "update",
            f"Unknown /update argument(s): {', '.join(args.unknown)}. {_UPDATE_USAGE}",
            {"updated": False},
        )
    if args.action == "apply":
        return await _update_apply(
            ctx, no_snapshot=args.no_snapshot,
            offline=args.offline, channel=args.channel,
            stash=args.stash, switch_main=args.switch_main,
        )
    if args.action == "channel":
        return await _update_channel(ctx, name=args.channel)
    if args.action == "status":
        report = _update_manager().status()
        return _summary(ctx, "update", report.message, report.data)
    if args.action == "history":
        report = _update_manager().history(_update_history_limit(ctx))
        return _summary(ctx, "update", report.message, report.data)
    if args.action == "rollback":
        return await _update_rollback(
            ctx, _update_manager(), confirmed=args.confirmed,
        )
    return await _update_check(ctx, channel=args.channel, offline=args.offline)


async def restart_command(ctx: CommandContext) -> CommandResult:
    """Restart the LEO service from chat.

    A process cannot restart itself in place: the reload has to happen after
    this reply is delivered, and it must survive the process dying. So the
    restart is an independent, detached child that sleeps first - the same
    pattern the operator used before there was a command for it.
    """
    units, source = _restart_targets()
    delay = max(1, int(os.getenv("LEO_RESTART_DELAY_SECONDS") or 3))
    can_restart, reason = _can_restart_on()
    if not can_restart:
        return _summary(
            ctx, "restart",
            f"Cannot restart: {reason}. "
            f"Restart the process that runs 'leo serve' manually (targets: {', '.join(units)}).",
            {"units": units, "scheduled": False},
        )
    # Whoever asked gets told when the process is actually back.
    from ..core.restart_notice import mark_restart_pending

    target = None
    if ctx.conversation_id:
        target = await db.fetchone(
            "SELECT channel, subject FROM conversations WHERE id=?", (ctx.conversation_id,)
        )
    if target is not None:
        await mark_restart_pending(
            str(target["channel"] or ""), str(target["subject"] or ""), units=units,
            conversation_id=ctx.conversation_id,
        )
    if not _spawn_restart(units, delay):
        return _summary(
            ctx, "restart",
            f"Cannot restart {', '.join(units)}: the detached restart could not be spawned.",
            {"units": units, "scheduled": False, "source": source},
        )
    await _audit(
        ctx, "slash.restart", ",".join(units),
        f"scheduled restart in {delay}s ({source})",
    )
    return _summary(
        ctx, "restart",
        f"♻️ Restarting {', '.join(units)} — back in a few seconds. "
        "Anything you send meanwhile arrives once I'm up.",
        {"units": units, "scheduled": True, "delay_seconds": delay, "source": source},
    )


async def reset_command(ctx: CommandContext) -> CommandResult:
    conversation_id = ctx.conversation_id
    if not conversation_id:
        raise ValueError("/reset needs a conversation_id in the command context")
    row = await db.fetchone("SELECT id FROM conversations WHERE id=?", (conversation_id,))
    if row is None:
        raise ValueError(f"unknown conversation: {conversation_id}")
    async with db.transaction() as conn:
        removed = await conn.execute("DELETE FROM messages WHERE conversation_id=?", (conversation_id,))
        await conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (utcnow(), conversation_id))
    await _audit(
        ctx, "slash.reset", conversation_id, "conversation messages cleared in place",
        risk=RiskLevel.HIGH, metadata={"removed": removed.rowcount},
    )
    await _emit(ctx.app, "slash.session.reset", conversation_id=conversation_id, actor=ctx.actor)
    return _summary(
        ctx, "reset",
        f"Cleared {removed.rowcount} messages from conversation {conversation_id} in place; "
        "the conversation id is unchanged.",
        {"conversation_id": conversation_id, "removed": removed.rowcount},
    )


async def sessions_command(ctx: CommandContext) -> CommandResult:
    limit = _token_limit(ctx)
    rows = await db.fetchall(
        "SELECT c.id, c.channel, c.subject, c.created_at, c.updated_at, "
        "(SELECT COUNT(*) FROM messages m WHERE m.conversation_id=c.id) AS message_count "
        "FROM conversations c ORDER BY c.updated_at DESC LIMIT ?",
        (limit,),
    )
    items = [dict(row) for row in rows]
    return _summary(ctx, "sessions", f"{len(items)} conversations", {"sessions": items})



async def recall_command(ctx: CommandContext) -> CommandResult:
    """Search the durable transcript (FTS5) and show ranked hits.

    Usage: /recall <query> [--in <conversation_id>] [--limit N]. Unlike
    /history, which reads one conversation in order, /recall searches every
    stored conversation and returns pointers, so an operator can find the turn
    where something was decided without remembering which channel it happened
    in.
    """
    words: list[str] = []
    conversation_id: str | None = None
    limit = _token_limit(ctx)
    index = 0
    while index < len(ctx.argv):
        token = str(ctx.argv[index])
        if token in ("--in", "-c"):
            if index + 1 >= len(ctx.argv):
                raise ValueError("--in needs a conversation id")
            conversation_id = str(ctx.argv[index + 1])
            index += 2
            continue
        if token.startswith("--in="):
            conversation_id = token.split("=", 1)[1]
            index += 1
            continue
        if token in ("--limit", "-l"):
            if index + 1 >= len(ctx.argv):
                raise ValueError("--limit needs an integer")
            try:
                limit = max(1, min(int(ctx.argv[index + 1]), 100))
            except ValueError as exc:
                raise ValueError("--limit needs an integer") from exc
            index += 2
            continue
        if token.startswith("--limit="):
            try:
                limit = max(1, min(int(token.split("=", 1)[1]), 100))
            except ValueError as exc:
                raise ValueError("--limit needs an integer") from exc
            index += 1
            continue
        words.append(token)
        index += 1
    query = " ".join(words).strip()
    if not query:
        raise ValueError("usage: /recall <query> [--in <conversation_id>] [--limit N]")
    rows = await db.search_messages(query, limit=limit, conversation_id=conversation_id)
    header = f"{len(rows)} transcript hit(s) for '{query}'"
    if conversation_id:
        header += f" in {conversation_id}"
    return _summary(
        ctx,
        "recall",
        header,
        {"query": query, "conversation_id": conversation_id, "limit": limit,
         "results": rows},
    )


async def plugins_command(ctx: CommandContext) -> CommandResult:
    """Report declarative plugins: what loaded, what was rejected, and why.

    Plugins are configuration, not code: a manifest references tools, channels
    and MCP servers that already exist. This command is the visibility half of
    that promise — an operator should never have to guess what a plugin
    granted or why one was refused.
    """
    app = ctx.app
    plugins = list(getattr(app, "plugins", []) or [])
    problems = list(getattr(app, "plugin_problems", []) or [])
    settings = getattr(app, "settings", None)
    enabled = bool(getattr(settings, "plugins", None) and settings.plugins.enabled)
    if not enabled:
        return _summary(ctx, "plugins", "plugins are disabled (plugins.enabled: false)",
                        {"enabled": False, "plugins": [], "problems": []})
    lines: list[str] = []
    for record in plugins:
        lines.append(
            f"{record.name} {record.version} ({record.risk} risk): "
            f"tools={list(record.resolved_tools or record.tools)} "
            f"channels={list(record.channels)}"
        )
    if problems:
        rejected = [p for p in problems if not p.startswith("warning: ")]
        warned = [p for p in problems if p.startswith("warning: ")]
        if rejected:
            lines.append(f"{len(rejected)} manifest(s) rejected:")
            lines.extend(f"  - {problem}" for problem in rejected)
        if warned:
            lines.append(f"{len(warned)} loaded with a warning:")
            lines.extend(f"  - {problem.removeprefix('warning: ')}" for problem in warned)
    if not lines:
        lines.append("no plugins loaded; drop a plugin.yaml into plugins.paths")
    return _summary(
        ctx, "plugins", "\n".join(lines),
        {
            "enabled": True,
            "plugins": [record.summary() for record in plugins],
            "problems": [p for p in problems if not p.startswith("warning: ")],
            "warnings": [p.removeprefix("warning: ") for p in problems if p.startswith("warning: ")],
        },
    )


async def history_command(ctx: CommandContext) -> CommandResult:
    conversation_id = ctx.conversation_id
    if not conversation_id:
        raise ValueError("/history needs a conversation_id in the command context")
    limit = _token_limit(ctx)
    rows = await db.fetchall(
        "SELECT role, content, created_at FROM messages WHERE conversation_id=? "
        "ORDER BY id DESC LIMIT ?",
        (conversation_id, limit),
    )
    items = [dict(row) for row in reversed(rows)]
    return _summary(
        ctx, "history", f"{len(items)} transcript rows for {conversation_id}",
        {"conversation_id": conversation_id, "messages": items},
    )


async def export_command(ctx: CommandContext) -> CommandResult:
    """Export this conversation in one call, via the shared tool implementation.

    Output is always redacted here (chat surfaces can reach this command), and
    the returned path/size come from the real file that was written.
    """
    conversation_id = ctx.conversation_id
    if not conversation_id:
        raise ValueError("/export needs a conversation_id in the command context")

    words: list[str] = []
    out: str | None = None
    index = 0
    while index < len(ctx.argv):
        token = str(ctx.argv[index])
        if token in ("--out", "-o"):
            if index + 1 >= len(ctx.argv):
                raise ValueError("--out needs a file name; usage: /export [md|json|txt] [--out name]")
            out = str(ctx.argv[index + 1])
            index += 2
            continue
        if token.startswith("--out="):
            out = token.split("=", 1)[1]
            index += 1
            continue
        if token.startswith("-"):
            raise ValueError(f"unknown option {token!r}; usage: /export [md|json|txt] [--out name]")
        words.append(token)
        index += 1
    if len(words) > 1:
        raise ValueError("usage: /export [md|json|txt] [--out name]")
    fmt = words[0] if words else "md"

    result = await conversation_tools.write_export(
        conversation_id=conversation_id,
        fmt=fmt,
        redact=True,
        out=out,
        ctx={"settings": ctx.app.settings},
    )
    await _audit(
        ctx, "slash.export", conversation_id, "conversation transcript exported",
        metadata={"format": result["format"], "bytes": result["bytes"],
                  "count": result["count"], "path": result["path"]},
    )
    await _emit(
        ctx.app, "slash.session.export", conversation_id=conversation_id,
        path=result["path"], bytes=result["bytes"], format=result["format"],
    )
    message = (
        f"Exported {result['count']} message(s) to {result['path']} "
        f"({result['bytes']} bytes, format={result['format']}, redacted=True)"
    )
    return _summary(ctx, "export", message, result)


async def compact_command(ctx: CommandContext) -> CommandResult:
    """Summarize older turns once and persist the boundary.

    The transcript is never rewritten: only what the model is shown changes.
    ``--preview`` shows the summary without committing; ``--clear`` drops the
    stored boundary so the full history is replayed again.
    """
    conversation_id = ctx.conversation_id
    if not conversation_id:
        raise ValueError("/compact needs a conversation_id in the command context")

    preview = False
    clear = False
    focus_words: list[str] = []
    for token in ctx.argv:
        text = str(token)
        if text in ("--preview", "-n"):
            preview = True
        elif text in ("--clear", "--reset"):
            clear = True
        elif text in ("--focus", "-f"):
            continue
        elif text.startswith("-"):
            raise ValueError(
                f"unknown option {text!r}; usage: /compact [focus text] [--preview|--clear]"
            )
        else:
            focus_words.append(text)
    focus = " ".join(focus_words).strip()

    if clear:
        from ..models import compaction as compaction_module

        removed = await compaction_module.clear(conversation_id)
        await _audit(
            ctx, "slash.compact.clear", conversation_id,
            "durable compaction boundary cleared",
            metadata={"removed": removed},
        )
        await _emit(ctx.app, "slash.session.compact_cleared",
                    conversation_id=conversation_id, removed=removed)
        message = (
            f"Cleared {removed} compaction record(s). Full history replays again; "
            "the transcript was never modified."
        )
        return _summary(ctx, "compact", message,
                        {"conversation_id": conversation_id, "cleared": removed})

    data = await ctx.app.compact_conversation(
        conversation_id, focus=focus, preview=preview
    )
    if not data.get("ok"):
        reason = str(data.get("reason") or "compaction did not run")
        await _audit(
            ctx, "slash.compact", conversation_id, "compaction declined",
            metadata={"reason": reason, "preview": preview},
        )
        return CommandResult(
            command="compact",
            status="error",
            success=False,
            message=_redact(ctx, f"Compaction did not run: {reason}", MAX_MESSAGE),
            data=data,
        )

    summarized = int(data.get("messages_summarized") or 0)
    before = int(data.get("tokens_before") or 0)
    after = int(data.get("tokens_after") or 0)
    degraded = bool(data.get("degraded"))
    await _audit(
        ctx, "slash.compact" if not preview else "slash.compact.preview",
        conversation_id,
        "older turns summarized" if not preview else "compaction previewed",
        metadata={
            "messages_summarized": summarized,
            "tokens_before": before,
            "tokens_after": after,
            "degraded": degraded,
            "focus": focus[:200] or None,
        },
    )
    if not preview:
        await _emit(
            ctx.app, "slash.session.compacted", conversation_id=conversation_id,
            messages_summarized=summarized, tokens_before=before,
            tokens_after=after, degraded=degraded,
        )
    from ..models.compaction import compaction_notice

    message = compaction_notice(
        summarized=summarized,
        kept=int(data.get("messages_kept") or 0),
        before=before,
        after=after,
        degraded=degraded,
        preview=preview,
    )
    return _summary(ctx, "compact", message, data)


async def reload_mcp_command(ctx: CommandContext) -> CommandResult:
    """Reload MCP servers from configuration and re-register their tools.

    The honest scope: stdio servers configured under ``mcp.servers``. One
    unreachable server is reported as a problem line; the rest still load,
    mirroring the plugin-manifest contract. Tools register with an ``mcp_``
    prefix through the ordinary executor, so permissions and audit apply.
    """
    manager = getattr(ctx.app, "mcp", None)
    if manager is None:
        return _summary(
            ctx, "reload-mcp",
            "no MCP servers configured; add them under mcp.servers in leo.yaml",
            {"configured": 0, "tools": [], "problems": []},
        )
    descriptors, problems = await manager.reload()
    registered = register_mcp_tools(ctx.app.registry, manager)
    lines = [f"{len(registered)} MCP tool(s) from {len(manager.clients)} server(s)"]
    lines.extend(f"  - {name}" for name in registered[:20])
    if problems:
        lines.append(f"{len(problems)} server(s) failed:")
        lines.extend(f"  - {problem}" for problem in problems)
    return _summary(
        ctx, "reload-mcp", "\n".join(lines),
        {"configured": len(manager.config.servers), "tools": registered,
         "problems": problems},
    )


async def title_command(ctx: CommandContext) -> CommandResult:
    conversation_id = ctx.conversation_id
    if not conversation_id:
        raise ValueError("/title needs a conversation_id in the command context")
    title = ctx.rest().strip()
    if not title:
        row = await db.fetchone("SELECT subject FROM conversations WHERE id=?", (conversation_id,))
        if row is None:
            raise ValueError(f"unknown conversation: {conversation_id}")
        return _summary(ctx, "title", f"title: {row['subject'] or '(untitled)'}",
                        {"conversation_id": conversation_id, "title": row["subject"]})
    title = title[:200]
    result = await db.execute(
        "UPDATE conversations SET subject=?, updated_at=? WHERE id=?",
        (title, utcnow(), conversation_id),
    )
    if result.rowcount < 1:
        raise ValueError(f"unknown conversation: {conversation_id}")
    await _audit(ctx, "slash.title", conversation_id, "conversation title set", metadata={"title": title})
    await _emit(ctx.app, "slash.session.title", conversation_id=conversation_id, title=title)
    return _summary(ctx, "title", f"Title set to {title!r}",
                    {"conversation_id": conversation_id, "title": title})


async def stop_command(ctx: CommandContext) -> CommandResult:
    """Stop the turn that is running in this conversation.

    Bare ``/stop`` always targets the conversation, never ``ctx.run_id``: when a
    slash command is dispatched through a streaming turn, ``ctx.run_id`` is the
    stop command's *own* run, so treating it as the target cancelled the request
    itself and left the working turn untouched. An explicit id
    (``/stop <run_id>``) remains the way to cancel a specific run.

    The stop is also in-process immediate: the live turn's model call, stream and
    tool wait all wake on the app's stop event, while the durable ``turn_cancels``
    row keeps it working across workers.
    """
    if ctx.argv:
        run_id = ctx.argv[0]
        outcome = await ctx.app.cancel_run(run_id, exclude_run_id=ctx.run_id)
        return _summary(ctx, "stop", f"Run {run_id}: {outcome}", {"run_id": run_id, "status": outcome})
    conversation_id = ctx.conversation_id
    if not conversation_id:
        raise ValueError("/stop needs a run id here; no conversation is attached to this surface")
    stopping = await ctx.app.request_turn_stop(
        conversation_id,
        requested_by=f"slash:{ctx.principal or ctx.channel}",
        exclude_run_id=ctx.run_id,
    )
    active = stopping or await ctx.app._conversation_turn_active(conversation_id)
    if not active:
        # Nothing is running: never leave a request that would silently
        # cancel the next turn.
        await ctx.app._clear_turn_stop(conversation_id)
    await _audit(ctx, "slash.stop", conversation_id, "turn stop requested via slash")
    # Never claim more than was observed: a live turn in this process is being
    # stopped; otherwise only the durable request exists (another worker may
    # own the turn).
    message = (
        "⏹ Stopping the running turn."
        if stopping
        else "⏹ Stop requested."
    )
    return _summary(
        ctx, "stop", message,
        {"conversation_id": conversation_id, "stopping": bool(stopping),
         "active": bool(active)},
    )


async def steer_command(ctx: CommandContext) -> CommandResult:
    """Queue an operator correction for the turn running in this conversation.

    The correction is durable, so it crosses processes: the running turn claims
    it atomically before its next model call. This never stops the turn and
    never touches its in-flight tool calls.
    """
    text = ctx.rest().strip()
    if not text:
        raise ValueError("usage: /steer <text>")
    conversation_id = ctx.conversation_id
    if not conversation_id:
        raise ValueError("/steer needs a conversation_id in the command context")
    from ..gateway.steer import enqueue_steer

    steer_id = await enqueue_steer(
        conversation_id,
        text,
        metadata={
            "source": "slash",
            "channel": ctx.channel,
            "principal": ctx.principal,
        },
    )
    await _audit(
        ctx, "slash.steer", conversation_id,
        "operator correction queued for the live turn",
        metadata={"steer_id": steer_id},
    )
    await _emit(ctx.app, "chat.steer", conversation_id=conversation_id,
                steer_id=steer_id)
    return _summary(
        ctx, "steer",
        f"Steer queued ({steer_id}); it lands at the next model step.",
        {"steer_id": steer_id, "conversation_id": conversation_id},
    )


async def diff_command(ctx: CommandContext) -> CommandResult:
    staged = False
    stat = False
    paths: list[str] = []
    for token in ctx.argv:
        if token == "--staged":
            staged = True
        elif token == "--stat":
            stat = True
        elif token in ("session", "all"):
            return CommandResult.unsupported(
                "diff",
                f"/diff {token} is unavailable: LEO has no session-scoped or all-changes "
                "snapshot; the git_diff tool reads workspace changes only.",
            )
        elif not token.startswith("-"):
            paths.append(token)
    if len(paths) > 1:
        raise ValueError("/diff accepts at most one path")
    arguments: dict[str, Any] = {"staged": staged, "stat": stat}
    if paths:
        arguments["path"] = paths[0]
    call = ToolCall(name="git_diff", arguments=arguments, actor=ctx.actor,
                    correlation_id=ctx.conversation_id)
    result = await ctx.app.executor.execute(call)
    data = result.model_dump(mode="json")
    if not result.success:
        return CommandResult.error("diff", f"git_diff failed: {result.error or result.decision}",
                                   code="tool_failed", data=data)
    output = _dump(result.output)
    text = output if isinstance(output, str) else json.dumps(output, default=str)
    return _summary(ctx, "diff", text or "(no diff)", data)


# ---------------------------------------------------------------------------
# skills


async def _coerce_skill_arguments(
    skills: Any, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Turn slash text into the JSON types declared by the skill's schema.

    Slash arguments arrive as strings; LEO skill handlers validate declared
    integer/boolean fields strictly. Coercion is limited to the schema and
    never evaluates the value.
    """
    record = await skills.get(name)
    schema = getattr(record, "input_schema", None) or {}
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    coerced = dict(arguments)
    for key, value in list(coerced.items()):
        spec = properties.get(key)
        if not isinstance(spec, dict) or not isinstance(value, str):
            continue
        kind = spec.get("type")
        if kind == "integer":
            try:
                coerced[key] = int(value)
            except ValueError:
                pass
        elif kind == "number":
            try:
                coerced[key] = float(value)
            except ValueError:
                pass
        elif kind == "boolean" and value.lower() in ("true", "false", "1", "0", "on", "off"):
            coerced[key] = value.lower() in ("true", "1", "on")
    return coerced


async def _run_skill(ctx: CommandContext, name: str, arguments: dict[str, Any]) -> CommandResult:
    skills = _require_service(ctx, "skills")
    arguments = await _coerce_skill_arguments(skills, name, arguments)
    result = await skills.run(
        name, arguments,
        context={"approval_id": ctx.approval_id, "actor": ctx.actor, "surface": ctx.surface},
    )
    data = _dump(result)
    if getattr(result, "decision", "allowed") == "pending":
        return CommandResult.pending(
            "skill", f"Skill {name} requires approval: {getattr(result, 'error', '')}",
            getattr(result, "approval_id", None), data=data,
        )
    if getattr(result, "decision", "allowed") == "denied":
        return CommandResult.denied("skill", f"Skill {name}: {getattr(result, 'error', '')}", data=data)
    if not getattr(result, "success", False):
        return CommandResult.error("skill", getattr(result, "error", None) or "skill failed",
                                   code="skill_failed", data=data)
    output = getattr(result, "output", None)
    text = output if isinstance(output, str) else json.dumps(output, default=str)
    return _summary(ctx, "skill", text or f"Skill {name} completed", data)


async def _approve_consolidation(
    ctx: CommandContext, proposal_id: str, record: dict[str, Any]
) -> CommandResult:
    """Replay a staged consolidation plan operation by operation."""
    operations = list(record.get("operations") or [])
    results: list[dict[str, Any]] = []
    try:
        with staging.bypass_staging():
            for index, operation in enumerate(operations):
                op = str(operation.get("op") or "")
                if op == "read":
                    arguments: dict[str, Any] = {"name": operation.get("name")}
                    if operation.get("file_path"):
                        arguments["file_path"] = operation["file_path"]
                    call = ToolCall(
                        name="skill_read", arguments=arguments, actor=ctx.actor,
                        correlation_id=ctx.conversation_id,
                    )
                elif op == "manage":
                    call = ToolCall(
                        name="skill_manage",
                        arguments=dict(operation.get("arguments") or {}),
                        actor=ctx.actor, correlation_id=ctx.conversation_id,
                    )
                elif op == "archive":
                    skills = getattr(ctx.app, "skills", None)
                    if skills is None:
                        raise RuntimeError("skills service is unavailable")
                    await skills.set_state(str(operation.get("name") or ""), "archived")
                    results.append({
                        "op": "archive", "name": operation.get("name"), "success": True,
                    })
                    continue
                else:
                    raise ValueError(f"operation {index} has unsupported op {op!r}")
                result = await ctx.app.executor.execute(call)
                success = bool(getattr(result, "success", False))
                results.append({
                    "op": op,
                    "name": (operation.get("name") or (operation.get("arguments") or {}).get("name")),
                    "success": success,
                    "error": None if success else getattr(result, "error", None),
                })
                if not success:
                    raise RuntimeError(
                        getattr(result, "error", None) or f"operation {index} ({op}) failed"
                    )
    except Exception as exc:  # noqa: BLE001 - report partial progress truthfully
        await staging.resolve(
            proposal_id, "failed", by=ctx.actor, error=str(exc),
            result={"operations": results},
        )
        return CommandResult.error(
            "skills",
            f"applying {proposal_id} failed after {len(results)} operation(s): {exc}",
            code="apply_failed", data={"operations": results},
        )
    await staging.resolve(
        proposal_id, "applied", by=ctx.actor, result={"operations": results},
    )
    await _audit(
        ctx, "slash.skills.approve", proposal_id,
        f"applied consolidation plan ({len(results)} operations)",
    )
    return _summary(
        ctx, "skills", f"Applied consolidation plan {proposal_id}",
        {"operations": results},
    )


def _skill_audit(
    rows: list[dict[str, Any]], *, top: int = 5, dead_limit: int = 10,
) -> dict[str, Any]:
    """Usage health for the skill library: totals, spread, dead weight, churn.

    ``views`` counts every time the model read a skill; ``invocations`` only
    counts executable native handlers, so authored (documentation-only) skills
    legitimately show zero. A skill is *dead* when it was never viewed, and
    *churn* when it is patched far more often than it is read - the learning
    loop keeps rewriting something it never uses. Both are curator candidates,
    not deletions: the audit only reports.
    """
    def num(row: dict[str, Any], key: str) -> int:
        return int(row.get(key) or 0)

    buckets = {"never": 0, "1-4": 0, "5-14": 0, "15-29": 0, "30+": 0}
    for row in rows:
        views = num(row, "views")
        if views == 0:
            buckets["never"] += 1
        elif views < 5:
            buckets["1-4"] += 1
        elif views < 15:
            buckets["5-14"] += 1
        elif views < 30:
            buckets["15-29"] += 1
        else:
            buckets["30+"] += 1

    def by_creator(name: str) -> str:
        return name if name in {"agent", "native"} else "other"

    creators = {"agent": 0, "native": 0, "other": 0}
    states = {"active": 0, "stale": 0, "archived": 0}
    for row in rows:
        creators[by_creator(str(row.get("created_by") or "native"))] += 1
        state = str(row.get("state") or "active")
        states[state if state in states else "active"] += 1

    ranked = sorted(
        rows,
        key=lambda item: (-num(item, "views"), -num(item, "patches"), str(item.get("skill_name"))),
    )
    churn = [
        {"skill": str(row.get("skill_name")), "views": num(row, "views"), "patches": num(row, "patches")}
        for row in ranked
        if num(row, "patches") >= 5 and num(row, "patches") > 4 * max(1, num(row, "views"))
    ][:dead_limit]
    stamps = [
        str(row.get(key) or "")
        for row in rows
        for key in ("last_viewed_at", "last_used_at", "last_patched_at")
    ]
    return {
        "skills": len(rows),
        "by_creator": creators,
        "by_state": states,
        "totals": {
            "views": sum(num(row, "views") for row in rows),
            "patches": sum(num(row, "patches") for row in rows),
            "invocations": sum(num(row, "invocations") for row in rows),
            "failures": sum(num(row, "failures") for row in rows),
        },
        "spread": buckets,
        "top": [
            {"skill": str(row.get("skill_name")), "views": num(row, "views"), "patches": num(row, "patches")}
            for row in ranked[:top]
        ],
        "never_viewed": [
            str(row.get("skill_name")) for row in ranked if num(row, "views") == 0
        ][:dead_limit],
        "churn": churn,
        "last_activity": max(stamps) if stamps else "",
    }


async def skills_command(ctx: CommandContext) -> CommandResult:
    skills = _require_service(ctx, "skills")
    sub = ctx.argv[0].lower() if ctx.argv else "list"
    if sub in ("list", "browse"):
        records = await skills.list(format="dicts")
        query = ctx.option("--search", "-q", default="")
        if query:
            needle = str(query).lower()
            records = [r for r in records if needle in json.dumps(r, default=str).lower()]
        items = [_dump(item) for item in records][:_token_limit(ctx)]
        return _summary(ctx, "skills", f"{len(items)} skills", {"skills": items})
    if sub == "search":
        query = ctx.rest(1).strip()
        if not query:
            raise ValueError("usage: /skills search <query>")
        needle = query.lower()
        records = await skills.list(format="dicts")
        items = [
            r for r in records
            if needle in str(r.get("name", "")).lower()
            or needle in str(r.get("description", "")).lower()
            or needle in str(r.get("category", "")).lower()
        ][:_token_limit(ctx)]
        return _summary(ctx, "skills", f"{len(items)} skills match {query!r}", {"skills": items})
    if sub in ("inspect", "show", "get"):
        name = ctx.require(1, "skill name")
        record = await skills.get(name)
        if record is None:
            raise ValueError(f"unknown skill: {name}")
        return _summary(ctx, "skills", f"Skill {name}", {"skill": _dump(record)})
    if sub == "history":
        name = ctx.argv[1] if len(ctx.argv) > 1 else None
        rows = await skills.history(name, limit=_token_limit(ctx))
        return _summary(ctx, "skills", f"{len(rows)} skill history rows", {"history": rows})
    if sub == "snapshots":
        name = ctx.require(1, "skill name")
        rows = await skills.snapshots(name, limit=_token_limit(ctx))
        items = [
            {
                "id": item.get("id"), "kind": item.get("kind"),
                "action": item.get("action"), "created_at": item.get("created_at"),
            }
            for item in rows
        ]
        return _summary(
            ctx, "skills", f"{len(items)} snapshots for {name}", {"snapshots": items},
        )
    if sub == "rollback":
        if not _operator(ctx):
            return CommandResult.denied("skills", "only an operator may roll back a skill")
        snapshot_id = ctx.require(1, "snapshot id")
        restored = await skills.rollback(snapshot_id)
        await _audit(
            ctx, "slash.skills.rollback", snapshot_id,
            f"rolled back {restored.get('kind')} for {restored.get('skill')}",
        )
        return _summary(
            ctx, "skills",
            f"Restored {restored.get('kind')} for {restored.get('skill')}",
            restored,
        )
    if sub == "run":
        name = ctx.require(1, "skill name")
        _, values = _kv(ctx.argv[2:])
        return await _run_skill(ctx, name, values)
    if sub in ("enable", "disable"):
        name = ctx.require(1, "skill name")
        record = await skills.enable(name) if sub == "enable" else await skills.disable(name)
        await _audit(ctx, f"slash.skills.{sub}", name, f"skill {sub} via slash")
        return _summary(ctx, "skills", f"Skill {name} {sub}d", {"skill": _dump(record)})
    if sub == "correct":
        # A real chat correction signal for a skill this engine learned: the
        # engine itself refuses native/foreign skills and dedupes by source id.
        name = ctx.require(1, "skill name")
        engine = _require_service(ctx, "self_improvement")
        source_id = f"skills-correct:{ctx.conversation_id or ctx.channel}:{new_id()}"
        outcome = await engine.record_correction(name, source_id=source_id)
        await _audit(
            ctx, "slash.skills.correct", name,
            f"correction {outcome['corrections']} for a learned skill via chat",
            metadata={"retired": outcome["retired"]},
        )
        return _summary(ctx, "skills", f"Correction recorded for {name}", outcome)
    if sub == "usage":
        rows = await skills.usage_list()
        rows.sort(
            key=lambda item: str(
                item.get("last_used_at") or item.get("last_viewed_at")
                or item.get("last_patched_at") or item.get("updated_at") or ""
            ),
            reverse=True,
        )
        items = rows[:_token_limit(ctx)]
        return _summary(ctx, "skills", f"{len(items)} skill usage rows", {"usage": items})
    if sub == "audit":
        # Report-only: totals, how usage is spread, never-viewed skills and
        # patch churn. Cleanup stays with the curator (archive/consolidate).
        report = _skill_audit(await skills.usage_list())
        totals = report["totals"]
        return _summary(
            ctx, "skills",
            f"{report['skills']} skills: {totals['views']} views, "
            f"{totals['patches']} patches, {report['spread']['never']} never viewed",
            report,
        )
    if sub in ("pin", "unpin", "lock", "unlock"):
        if not _operator(ctx):
            return CommandResult.denied("skills", f"only an operator may {sub} a skill")
        name = ctx.require(1, "skill name")
        flag = sub in ("pin", "lock")
        record = (
            await skills.set_pinned(name, flag)
            if sub in ("pin", "unpin")
            else await skills.set_locked(name, flag)
        )
        await _audit(ctx, f"slash.skills.{sub}", name, f"skill {sub} via slash")
        return _summary(ctx, "skills", f"Skill {name} {sub}ned", {"skill": _dump(record)})
    if sub in ("archive", "restore"):
        if not _operator(ctx):
            return CommandResult.denied("skills", f"only an operator may {sub} a skill")
        name = ctx.require(1, "skill name")
        record = await skills.set_state(name, "archived" if sub == "archive" else "active")
        await _audit(ctx, f"slash.skills.{sub}", name, f"skill {sub} via slash")
        return _summary(ctx, "skills", f"Skill {name} {sub}d", {"skill": _dump(record)})
    if sub == "curator":
        curator = getattr(ctx.app, "curator", None)
        if curator is None:
            return CommandResult.unsupported(
                "skills", "The skill curator is not attached in this composition root.",
            )
        action = ctx.argv[1].lower() if len(ctx.argv) > 1 else "status"
        if action == "status":
            data = {**curator.status(), "last_run": await curator.last_run()}
            return _summary(ctx, "skills", "Skill curator status", data)
        if action == "candidates":
            groups = await curator.candidates()
            return _summary(
                ctx, "skills",
                f"{len(groups)} consolidation candidate groups",
                {"candidates": groups},
            )
        if action == "run":
            if not _operator(ctx):
                return CommandResult.denied("skills", "only an operator may run the curator")
            counts = await curator.scan()
            await _audit(
                ctx, "slash.skills.curator.run", "skills",
                f"curator pass: {counts.get('archived', 0)} archived",
            )
            return _summary(ctx, "skills", "Skill curator run complete", counts)
        if action == "consolidate":
            if not _operator(ctx):
                return CommandResult.denied(
                    "skills", "only an operator may propose consolidations",
                )
            consolidation = getattr(ctx.app, "consolidation", None)
            if consolidation is None:
                return CommandResult.unsupported(
                    "skills",
                    "The consolidation planner is not attached in this composition root.",
                )
            if not consolidation.enabled:
                return CommandResult.error(
                    "skills",
                    "Consolidation is opt-in; set skills.curator.consolidate to true.",
                    code="consolidation_disabled",
                )
            dry_run = any(
                token in ("--dry-run", "--dry_run") for token in ctx.argv[2:]
            )
            counts = await consolidation.propose(dry_run=dry_run)
            await _audit(
                ctx, "slash.skills.curator.consolidate", "skills",
                f"consolidation plan: {counts.get('proposed', 0)} proposed",
            )
            return _summary(
                ctx, "skills",
                "Consolidation plan staged" if not dry_run else "Consolidation preview",
                counts,
            )
        raise ValueError(
            "usage: /skills curator [status|run|candidates|consolidate [--dry-run]]"
        )
    if sub == "pending":
        records = await staging.pending(limit=_token_limit(ctx))
        items = staging.summarize(records, limit=_token_limit(ctx))
        return _summary(
            ctx, "skills",
            f"{len(items)} staged skill writes" if items else "no staged skill writes",
            {"proposals": items},
        )
    if sub == "diff":
        proposal_id = ctx.require(1, "proposal id")
        record = await staging.load(proposal_id)
        if record is None:
            raise ValueError(f"unknown staged skill write: {proposal_id}")
        if str(record.get("kind") or "write") == "consolidate":
            operations = []
            for operation in list(record.get("operations") or [])[:12]:
                if operation.get("op") == "manage":
                    arguments = operation.get("arguments") or {}
                    operations.append({
                        "op": "manage",
                        "action": arguments.get("action"),
                        "name": arguments.get("name"),
                        "file_path": arguments.get("file_path"),
                        "preview": str(
                            arguments.get("content") or arguments.get("file_content") or ""
                        )[:1_500],
                    })
                else:
                    operations.append(operation)
            preview = {
                "id": record.get("id"),
                "kind": "consolidate",
                "status": record.get("status"),
                "title": record.get("title"),
                "digest": record.get("arguments_digest"),
                "created_at": record.get("created_at"),
                "operations": operations,
            }
        else:
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
            preview = {
                "id": record.get("id"),
                "kind": "write",
                "status": record.get("status"),
                "action": record.get("action"),
                "skill": record.get("skill"),
                "digest": record.get("arguments_digest"),
                "created_at": record.get("created_at"),
                "file_path": payload.get("file_path"),
                "old": str(payload.get("old_string") or "")[:2_000],
                "new": str(payload.get("new_string") or "")[:2_000],
                "content": str(payload.get("content") or payload.get("file_content") or "")[:4_000],
            }
        return _summary(ctx, "skills", f"Staged skill write {proposal_id}", preview)
    if sub in ("approve", "reject") and not _operator(ctx):
        return CommandResult.denied(
            "skills",
            f"only an operator may {sub} staged skill writes",
        )
    if sub == "approve":
        proposal_id = ctx.require(1, "proposal id")
        record = await staging.claim(proposal_id, by=ctx.actor)
        if record is None:
            existing = await staging.load(proposal_id)
            if existing is None:
                raise ValueError(f"unknown staged skill write: {proposal_id}")
            return CommandResult.error(
                "skills",
                f"staged write {proposal_id} is {existing.get('status')}, not pending",
                code="not_pending",
            )
        if str(record.get("kind") or "write") == "consolidate":
            return await _approve_consolidation(ctx, proposal_id, record)
        payload = dict(record.get("payload") or {})
        action = str(payload.pop("action", "") or record.get("action") or "")
        call = ToolCall(
            name="skill_manage",
            arguments={"action": action, **payload},
            actor=ctx.actor,
            correlation_id=ctx.conversation_id,
        )
        try:
            with staging.bypass_staging():
                result = await ctx.app.executor.execute(call)
        except Exception as exc:  # noqa: BLE001 - report the real failure, keep the row
            await staging.resolve(proposal_id, "failed", by=ctx.actor, error=str(exc))
            return CommandResult.error(
                "skills", f"applying {proposal_id} failed: {exc}", code="apply_failed",
            )
        data = result.model_dump(mode="json")
        if not result.success:
            await staging.resolve(
                proposal_id, "failed", by=ctx.actor, error=result.error or "tool failed",
            )
            return CommandResult.error(
                "skills",
                f"applying {proposal_id} failed: {result.error or result.decision}",
                code="apply_failed", data=data,
            )
        await staging.resolve(proposal_id, "applied", by=ctx.actor, result={"decision": result.decision})
        await _audit(
            ctx, "slash.skills.approve", proposal_id,
            f"applied staged skill write ({action})",
        )
        return _summary(ctx, "skills", f"Applied staged skill write {proposal_id}", data)
    if sub == "reject":
        proposal_id = ctx.require(1, "proposal id")
        record = await staging.resolve(proposal_id, "rejected", by=ctx.actor)
        if record is None:
            raise ValueError(f"unknown staged skill write: {proposal_id}")
        await _audit(ctx, "slash.skills.reject", proposal_id, "rejected staged skill write")
        return _summary(
            ctx, "skills", f"Rejected staged skill write {proposal_id}",
            {"id": proposal_id, "status": record.get("status")},
        )
    if sub in ("install", "audit", "approval"):
        return CommandResult.unsupported(
            "skills",
            f"/skills {sub} is not wired in LEO: skill installation and provenance review "
            "are CLI/API operations with their own approval flow.",
        )
    raise ValueError(
        f"unknown /skills subcommand {sub!r}; try list, search, inspect, run, enable, "
        "disable, history, pending, diff, approve, reject"
    )


async def journey_command(ctx: CommandContext) -> CommandResult:
    """Timeline of what LEO learned: authored skills and memory notes."""
    limit = _token_limit(ctx)
    items: list[dict[str, Any]] = []
    skill_rows = await db.fetchall(
        "SELECT name, description, created_at FROM skills "
        "WHERE created_by='agent' ORDER BY created_at DESC LIMIT ?",
        (limit,),
    )
    for row in skill_rows:
        items.append({
            "kind": "skill",
            "id": row["name"],
            "label": row["name"],
            "detail": str(row["description"] or "")[:120],
            "created_at": row["created_at"],
        })
    memory_rows = await db.fetchall(
        "SELECT id, category, content, created_at FROM memory_items "
        "ORDER BY created_at DESC LIMIT ?",
        (limit,),
    )
    for row in memory_rows:
        items.append({
            "kind": "memory",
            "id": row["id"],
            "label": str(row["category"] or "memory"),
            "detail": " ".join(str(row["content"] or "").split())[:120],
            "created_at": row["created_at"],
        })
    items.sort(key=lambda item: str(item.get("created_at") or ""))
    items = items[-limit:]
    return _summary(
        ctx, "journey",
        f"{len(items)} learned items (oldest first)" if items else "no learned items yet",
        {"items": items},
    )


async def skill_command(ctx: CommandContext) -> CommandResult:
    name = ctx.require(0, "skill name")
    _, values = _kv(ctx.argv[1:])
    if values:
        arguments: dict[str, Any] = values
    else:
        instruction = ctx.rest(1).strip()
        if not instruction:
            arguments = {}
        else:
            # A bare instruction is mapped onto the skill's first declared
            # input, which is how /<skill-name> <text> stays useful without
            # pretending to interpret arbitrary free-form skill parameters.
            record = await _require_service(ctx, "skills").get(name)
            schema = getattr(record, "input_schema", None) or {}
            properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
            required = schema.get("required", []) if isinstance(schema, dict) else []
            target = next((key for key in required if key in properties), None)
            if target is None and properties:
                target = next(iter(properties))
            arguments = {target: instruction} if target else {"instruction": instruction}
    result = await _run_skill(ctx, name, arguments)
    result.command = "skill"
    return result


# ---------------------------------------------------------------------------
# review


async def refine_command(ctx: CommandContext) -> CommandResult:
    """Start one bounded post-turn review for the current conversation.

    This reports that a review *started*; the outcome arrives as an artifact,
    audit row and ``review.completed``/``review.failed`` event. The review can
    only act through validated tools, so the command itself grants nothing.
    """
    review = getattr(ctx.app, "review", None)
    if review is None:
        return CommandResult.unsupported(
            "refine",
            "The post-turn review engine is not attached in this composition root.",
        )
    if not ctx.conversation_id:
        return CommandResult.error(
            "refine", "No conversation is active; start a chat turn first.",
            code="no_conversation",
        )
    focus = " ".join(ctx.argv).strip() or None
    if not review.trigger(ctx.conversation_id, focus=focus):
        return CommandResult.error(
            "refine", "The review engine is stopping; no review was started.",
            code="review_unavailable",
        )
    return CommandResult.ok(
        "refine",
        "Post-turn review started in the background. Its artifact and audit row "
        "name exactly what it changed (or that there was nothing to save).",
        data={"conversation_id": ctx.conversation_id, "focus": focus},
    )


async def learn_command(ctx: CommandContext) -> CommandResult:
    """Start an explicit skill-authoring run from a source the user named."""
    review = getattr(ctx.app, "review", None)
    if review is None:
        return CommandResult.unsupported(
            "learn", "The skill-authoring engine is not attached in this composition root.",
        )
    source = " ".join(ctx.argv).strip()
    if not source:
        raise ValueError("usage: /learn <path, URL, or procedure>")
    if not review.trigger_learn(ctx.conversation_id, source):
        return CommandResult.error(
            "learn", "Skill authoring could not be started.", code="learn_unavailable",
        )
    return CommandResult.ok(
        "learn",
        "Skill authoring started in the background. It gathers the source with "
        "read-only tools and saves through skill_manage; the result is named in "
        "the review artifact and audit row.",
        data={"conversation_id": ctx.conversation_id, "source": source},
    )


# ---------------------------------------------------------------------------
# memory


async def memory_command(ctx: CommandContext) -> CommandResult:
    memory = _require_service(ctx, "memory")
    sub = ctx.argv[0].lower() if ctx.argv else "list"
    if sub == "list":
        category = ctx.option("--category")
        records = await memory.list(category=category, limit=_token_limit(ctx))
        items = [_dump(record) for record in records]
        return _summary(ctx, "memory", f"{len(items)} memories", {"memories": items})
    if sub == "search":
        query = ctx.rest(1).strip()
        if not query:
            raise ValueError("usage: /memory search <query>")
        results = await _require_service(ctx, "search").search(
            query, limit=_token_limit(ctx), conversation_id=ctx.conversation_id
        )
        items = [_dump(record) for record in results]
        return _summary(ctx, "memory", f"{len(items)} memories match {query!r}", {"results": items})
    if sub == "recall":
        from ..memory.provenance import (
            STATUS_MISSING,
            MemoryProvenance,
            ProvenanceResolver,
        )
        from ..memory.recall import format_recall

        # Attribution is opt-in: the default answer and payload stay exactly
        # as they were. --provenance is a switch, not part of the topic.
        with_provenance = ctx.has_flag("--provenance")
        words = [token for token in ctx.argv[1:] if token != "--provenance"]
        query = " ".join(words).strip()
        if not query:
            raise ValueError("usage: /memory recall <topic> [--provenance]")
        results = await _require_service(ctx, "search").search(
            query, limit=_token_limit(ctx), conversation_id=ctx.conversation_id
        )
        details = None
        resolved = []
        renderable = results
        payload_results = results
        if with_provenance:
            # One resolver per app keeps the bounded cache useful without
            # ever widening what this caller may see: every id is re-read and
            # authorized for this conversation before an answer is served.
            resolver = getattr(ctx.app, "_memory_provenance", None)
            if resolver is None:
                resolver = ProvenanceResolver(memory)
                # Subscribe so a correction, forget or re-scope drops cached
                # attribution immediately; the version fingerprint still
                # guards against a missed event.
                await resolver.attach(memory.bus)
                ctx.app._memory_provenance = resolver
            resolved = await resolver.resolve_many(
                results, conversation_id=ctx.conversation_id
            )
            details = {item.memory_id: item for item in resolved}
            # The provenance pass is authoritative for what this caller may
            # see now. Re-read available rows so a correction between search
            # and attribution is never rendered as stale content under fresh
            # attribution, and keep unavailable rows out of the payload
            # entirely -- their rendered line is content-free.
            renderable = []
            current_details = []
            for record, detail in zip(results, resolved):
                if not detail.available:
                    renderable.append(record)
                    current_details.append(detail)
                    continue
                current = await memory.get(record.id)
                if current is None:
                    # Deleted between the two reads: report it as missing
                    # instead of pairing stale content with a live label.
                    detail = MemoryProvenance(
                        memory_id=record.id, status=STATUS_MISSING
                    )
                    details[record.id] = detail
                    renderable.append(record)
                else:
                    current.score = record.score
                    renderable.append(current)
                current_details.append(detail)
            resolved = current_details
            payload_results = [
                record
                for record, detail in zip(renderable, resolved)
                if detail.available
            ]
        answer = format_recall(query, renderable, details=details)
        data = {"query": query,
                "results": [_dump(record) for record in payload_results],
                "answer": answer}
        if details is not None:
            data["provenance"] = [item.to_dict() for item in resolved]
        return _summary(ctx, "memory", answer, data)
    if sub in ("instructions", "standing"):
        store = getattr(ctx.app, "instructions", None)
        if store is None:
            raise ValueError("the instruction store is not attached")
        action = ctx.argv[1].lower() if len(ctx.argv) > 1 else "list"
        if action == "list":
            items = [item.model_dump() for item in await store.list()]
            return _summary(
                ctx, "memory", f"{len(items)} standing instructions",
                {"instructions": items},
            )
        if action in ("add", "set"):
            content = ctx.rest(2).strip()
            if not content:
                raise ValueError("usage: /memory instructions add <text>")
            item = await store.add(
                content, conversation_id=ctx.conversation_id, source="operator"
            )
            return _summary(
                ctx, "memory", f"Standing instruction {item.id} saved",
                {"instruction": item.model_dump()},
            )
        if action in ("remove", "forget", "delete"):
            target = ctx.rest(2).strip() or ctx.require(2, "instruction id or words")
            if await store.remove(target):
                return _summary(
                    ctx, "memory", f"Removed standing instruction {target}",
                    {"instruction_id": target, "removed": True},
                )
            removed = await store.remove_matching(target)
            if not removed:
                raise ValueError(f"no standing instruction matched {target!r}")
            return _summary(
                ctx, "memory",
                f"Removed {len(removed)} standing instruction(s) matching {target!r}",
                {"removed_ids": removed},
            )
        raise ValueError("usage: /memory instructions [list|add <text>|remove <id|words>]")
    if sub == "get":
        memory_id = ctx.require(1, "memory id")
        record = await memory.get(memory_id)
        if record is None:
            raise ValueError(f"unknown memory: {memory_id}")
        return _summary(ctx, "memory", f"Memory {memory_id}", {"memory": _dump(record)})
    if sub in ("import-identity", "import_identity"):
        counts = await ctx.app.import_identity_instructions()
        await _audit(
            ctx, "slash.memory.import_identity", "identity",
            "imported standing instructions from identity files",
            metadata=counts,
        )
        return _summary(
            ctx, "memory",
            f"Imported {counts['added']} standing instruction(s); "
            f"{counts['skipped']} already present or too short",
            counts,
        )
    if sub in ("recall-enabled", "recall_enabled", "auto-recall", "auto_recall"):
        # Per-conversation recall setting. It only affects recall for this
        # chat; no memory is deleted and the global default is untouched.
        action = ctx.argv[1].lower() if len(ctx.argv) > 1 else "status"
        state = getattr(ctx.app, "recall_state", None)
        if state is None:
            raise ValueError("memory recall state is not available in this runtime")
        decision = await ctx.app._recall_decision(None, ctx.conversation_id)
        if action in ("on", "enable", "enabled", "true"):
            await state.set(ctx.conversation_id, True)
            decision = await ctx.app._recall_decision(None, ctx.conversation_id)
            await _audit(ctx, "slash.memory.recall", "on", "enabled recall for this conversation")
        elif action in ("off", "disable", "disabled", "false"):
            await state.set(ctx.conversation_id, False)
            decision = await ctx.app._recall_decision(None, ctx.conversation_id)
            await _audit(ctx, "slash.memory.recall", "off", "disabled recall for this conversation")
        elif action in ("clear", "reset", "default"):
            await state.set(ctx.conversation_id, None)
            decision = await ctx.app._recall_decision(None, ctx.conversation_id)
            await _audit(ctx, "slash.memory.recall", "clear", "cleared the conversation recall setting")
        elif action not in ("status", "show"):
            raise ValueError("usage: /memory recall-enabled [on|off|clear|status]")
        verb = "on" if decision["enabled"] else "off"
        return _summary(
            ctx, "memory",
            f"Memory recall is {verb} (source: {decision.get('source')})",
            {"recall": decision},
        )
    if sub == "add":
        words, options = _kv(ctx.argv[1:])
        # Option values are consumed by ctx.option separately; remove them from
        # the content text so --category semantic only configures the record.
        content_words: list[str] = []
        index = 0
        while index < len(words):
            token = words[index]
            if token in ("--category", "--kind", "--tags", "-t") and index + 1 < len(words):
                index += 2
                continue
            if token.startswith("--") and "=" in token:
                index += 1
                continue
            content_words.append(token)
            index += 1
        content = " ".join(content_words).strip()
        if not content:
            raise ValueError("usage: /memory add <text> [--category c] [--kind k] [--tags a,b]")
        category = MemoryCategory(ctx.option("--category", default="semantic") or "semantic")
        kind = MemoryKind(ctx.option("--kind", default="fact") or "fact")
        tags_raw = ctx.option("--tags", "-t", default=options.get("tags", ""))
        tags = [tag.strip() for tag in str(tags_raw).split(",") if tag.strip()]
        scope = ctx.option("--scope", default="user") or "user"
        record = await ctx.app.remember(
            content, category=category, kind=kind, tags=tags,
            scope=scope, conversation_id=ctx.conversation_id,
        )
        await _audit(ctx, "slash.memory.add", record.id, "memory added via slash", metadata={"category": category.value})
        await _emit(ctx.app, "slash.memory.added", memory_id=record.id, actor=ctx.actor)
        return _summary(ctx, "memory", f"Stored memory {record.id}", {"memory": _dump(record)})
    if sub in ("forget", "delete"):
        memory_id = ctx.require(1, "memory id")
        gate = await _check_high_risk(
            ctx, "slash.memory.forget", f"memory:{memory_id}",
            {"argv": list(ctx.argv), "subcommand": sub, "memory_id": memory_id},
        )
        if gate is not None:
            gate.command = "memory"
            return gate
        deleted = await memory.delete(memory_id)
        if not deleted:
            raise ValueError(f"unknown memory: {memory_id}")
        await _audit(ctx, "slash.memory.forget", memory_id, "memory forgotten via slash",
                     risk=RiskLevel.HIGH)
        await _emit(ctx.app, "slash.memory.forgotten", memory_id=memory_id, actor=ctx.actor)
        return _summary(ctx, "memory", f"Forgot memory {memory_id}", {"memory_id": memory_id, "deleted": True})
    raise ValueError(
        f"unknown /memory subcommand {sub!r}; try list, search, get, add, forget, "
        "recall-enabled"
    )


async def remember_command(ctx: CommandContext) -> CommandResult:
    content = ctx.rest().strip()
    if not content:
        raise ValueError("usage: /remember <text>")
    record = await ctx.app.remember(
        content,
        scope=ctx.option("--scope", default="user") or "user",
        conversation_id=ctx.conversation_id,
    )
    await _audit(ctx, "slash.memory.add", record.id, "memory added via /remember")
    result = _summary(ctx, "remember", f"Stored memory {record.id}", {"memory": _dump(record)})
    result.command = "remember"
    return result


# ---------------------------------------------------------------------------
# tasks and agents


async def tasks_command(ctx: CommandContext) -> CommandResult:
    tasks = _require_service(ctx, "tasks")
    sub = ctx.argv[0].lower() if ctx.argv else "list"
    if sub in ("list", "ls"):
        status = ctx.option("--status")
        records = await tasks.list(status=status, limit=_token_limit(ctx))
        items = [_dump(record) for record in records]
        return _summary(ctx, "tasks", f"{len(items)} tasks", {"tasks": items})
    if sub in ("create", "add", "new"):
        objective = ctx.rest(1).strip()
        if not objective:
            raise ValueError("usage: /tasks create <objective>")
        owner = ctx.option("--owner")
        plan_raw = ctx.option("--plan", default="")
        plan = [step.strip() for step in str(plan_raw).split(",") if step.strip()]
        record = await tasks.create(objective, plan=plan or None, owner_agent=owner)
        await _audit(ctx, "slash.tasks.create", record.id, "task created via slash")
        await _emit(ctx.app, "slash.task.created", task_id=record.id, actor=ctx.actor)
        return _summary(ctx, "tasks", f"Created task {record.id} ({record.status.value})",
                        {"task": _dump(record)})
    if sub in ("status", "get", "show"):
        task_id = ctx.require(1, "task id")
        record = await tasks.get(task_id)
        if record is None:
            raise ValueError(f"unknown task: {task_id}")
        return _summary(ctx, "tasks", f"Task {task_id}: {record.status.value}", {"task": _dump(record)})
    if sub in ("receipt", "report"):
        from ..tasks.receipt import collect_task_receipt, render_task_receipt

        task_id = ctx.require(1, "task id")
        try:
            receipt = await collect_task_receipt(
                task_id,
                engine=tasks,
                memory=getattr(ctx.app, "memory", None),
                permissions=getattr(ctx.app, "permissions", None),
                conversation_id=ctx.conversation_id,
            )
        except KeyError as exc:
            raise ValueError(f"unknown task: {task_id}") from exc
        return _summary(ctx, "tasks", render_task_receipt(receipt), {"receipt": receipt})
    if sub == "cancel":
        task_id = ctx.require(1, "task id")
        await tasks.cancel(task_id)
        await _audit(ctx, "slash.tasks.cancel", task_id, "task cancellation requested via slash")
        return _summary(ctx, "tasks", f"Cancellation requested for task {task_id}",
                        {"task_id": task_id, "cancelled": True})
    if sub == "run":
        task_id = ctx.require(1, "task id")
        worker = getattr(ctx.app, "_default_task_worker", None)
        if not callable(worker):
            return CommandResult.unsupported("tasks", "No default task worker is registered in this app.")
        record = await tasks.get(task_id)
        if record is None:
            raise ValueError(f"unknown task: {task_id}")
        finished = await tasks.run(task_id, worker)
        await _audit(ctx, "slash.tasks.run", task_id, "task run via slash")
        return _summary(ctx, "tasks", f"Task {task_id}: {finished.status.value}",
                        {"task": _dump(finished)})
    if sub in ("blocked", "ready", "needs-attention"):
        limit = _token_limit(ctx)
        entries = await tasks.blocked_tasks(limit=limit)
        return _summary(
            ctx, "tasks", f"{len(entries)} blocked/ready tasks", {"tasks": entries, "limit": limit}
        )
    if sub in ("continue", "resume", "retry"):
        # Resuming a recovered task can replay side effects: operators only.
        if not _operator(ctx):
            return CommandResult.denied(
                "tasks", "only an operator may continue a recovered task"
            )
        task_id = ctx.require(1, "task id")
        reason = (ctx.option("--reason") or "").strip()
        if not reason:
            raise ValueError("usage: /tasks continue <id> --reason <why> [--wait]")
        worker = await tasks.resolve_worker(task_id)
        if worker is None:
            return CommandResult.unsupported(
                "tasks", f"No worker registered for task {task_id}; continuation never replays implicitly."
            )
        finished = await tasks.continue_task(
            task_id,
            actor=ctx.actor,
            reason=reason,
            worker=worker,
            wait=ctx.has_flag("--wait"),
        )
        await _audit(
            ctx, "slash.tasks.continue", task_id, reason,
            risk=RiskLevel.MEDIUM,
            metadata={"status": finished.status.value, "wait": ctx.has_flag("--wait")},
        )
        return _summary(ctx, "tasks", f"Task {task_id}: {finished.status.value}",
                        {"task": _dump(finished)})
    raise ValueError(
        f"unknown /tasks subcommand {sub!r}; try list, blocked, create, status, receipt, cancel, run, continue"
    )


async def goal_command(ctx: CommandContext) -> CommandResult:
    """Create or control this conversation's durable standing goal.

    The service owns state and events; the command only parses the familiar
    ``<text|status|pause|resume|clear>`` form and renders the durable result.
    """
    goals = _require_service(ctx, "goals")
    conversation = str(ctx.conversation_id or "")
    if not conversation:
        raise ValueError("goal commands require a conversation context")
    sub = ctx.argv[0].lower() if ctx.argv else "status"
    if sub in ("status", "show", "get"):
        goal = await goals.status(conversation)
        if goal is None:
            latest = await goals.latest(conversation)
            if latest is None:
                return _summary(ctx, "goal", "No standing goal in this conversation. Operator goals live in /goals.",
                                {"goal": None})
            return _summary(
                ctx, "goal",
                f"No active goal; latest is {latest.status.value}: {latest.text}",
                {"goal": _dump(latest), "live": False},
            )
        return _summary(ctx, "goal", _goal_line(goal), {"goal": _dump(goal), "live": True})
    if sub in ("pause", "resume", "clear", "cancel"):
        if await goals.status(conversation) is None:
            raise ValueError(
                "this conversation has no active standing goal; operator goals "
                "are managed with /goals (try /goals list)"
            )
    if sub == "pause":
        goal = await goals.pause(conversation)
        await _audit(ctx, "slash.goal.pause", goal.id, "goal paused via slash")
        return _summary(ctx, "goal", f"Paused: {goal.text}", {"goal": _dump(goal)})
    if sub == "resume":
        goal = await goals.resume(conversation)
        await _audit(ctx, "slash.goal.resume", goal.id, "goal resumed via slash")
        return _summary(ctx, "goal", f"Resumed: {goal.text}", {"goal": _dump(goal)})
    if sub in ("clear", "cancel"):
        goal = await goals.clear(conversation)
        await _audit(ctx, "slash.goal.clear", goal.id, "goal cleared via slash")
        return _summary(ctx, "goal", f"Cleared: {goal.text}", {"goal": _dump(goal)})
    text = ctx.rest(0).strip()
    if not text:
        raise ValueError("usage: /goal <text> | /goal status | pause | resume | clear")
    goal = await goals.create(
        conversation, text,
        metadata={"channel": ctx.channel, "surface": ctx.surface, "created_by": "slash"},
    )
    await _audit(ctx, "slash.goal.create", goal.id, "standing goal created via slash")
    return _summary(ctx, "goal", _goal_line(goal), {"goal": _dump(goal)})


async def subgoal_command(ctx: CommandContext) -> CommandResult:
    """Manage the acceptance criteria the goal judge reasons over."""
    goals = _require_service(ctx, "goals")
    conversation = str(ctx.conversation_id or "")
    if not conversation:
        raise ValueError("subgoal commands require a conversation context")
    sub = ctx.argv[0].lower() if ctx.argv else ""
    if not sub:
        goal = await goals.status(conversation)
        if goal is None:
            return _summary(ctx, "subgoal", "No active goal in this conversation.",
                            {"criteria": []})
        return _summary(ctx, "subgoal", _criteria_text(goal.criteria),
                        {"criteria": list(goal.criteria)})
    if sub == "clear":
        goal = await goals.clear_criteria(conversation)
        await _audit(ctx, "slash.subgoal.clear", goal.id, "goal criteria cleared via slash")
        return _summary(ctx, "subgoal", "Criteria cleared.", {"goal": _dump(goal)})
    if sub == "remove":
        index = ctx.require(1, "criterion number")
        goal = await goals.remove_criteria(conversation, int(index))
        await _audit(ctx, "slash.subgoal.remove", goal.id,
                     f"goal criterion {index} removed via slash")
        return _summary(ctx, "subgoal", _criteria_text(goal.criteria),
                        {"goal": _dump(goal)})
    text = ctx.rest(0).strip()
    if not text:
        raise ValueError("usage: /subgoal <text> | remove N | clear")
    goal = await goals.add_criteria(conversation, [text])
    await _audit(ctx, "slash.subgoal.add", goal.id, "goal criterion added via slash")
    return _summary(ctx, "subgoal", _criteria_text(goal.criteria),
                    {"goal": _dump(goal)})


def _goal_line(goal: Any) -> str:
    """One-line status shared by /goal create and /goal status."""
    status = getattr(goal.status, "value", goal.status)
    return (
        f"[{status}] {goal.text} "
        f"(turn {goal.continuation_count}/{goal.max_continuations}, "
        f"tokens {goal.tokens_used}/{goal.token_budget}"
        + (f", {len(goal.criteria)} criteria" if goal.criteria else "")
        + ")"
    )


async def goals_command(ctx: CommandContext) -> CommandResult:
    """Manage the operator's global standing-goal list and plan view.

    ``/goal`` is one conversation's goal; ``/goals`` addresses the operator list
    by id. It never starts a turn: ``judge`` records progress in place, and the
    continuation story is reported with the result instead of being implied.
    """
    goals = _require_service(ctx, "goals")
    sub = ctx.argv[0].lower() if ctx.argv else "list"
    continuation = (
        "manual: judge records progress in place; no turn is enqueued"
    )
    if sub in ("list", "ls"):
        status = ctx.option("--status")
        # Handles are positions in the full operator list - the same view the
        # resolver addresses - so filtering or truncating for display can
        # never renumber them.
        everything = await goals.list(
            scope="operator", limit=goals.OPERATOR_HANDLE_LIMIT
        )
        numbered = list(enumerate(everything, start=1))
        if status:
            numbered = [
                (index, goal) for index, goal in numbered
                if str(getattr(goal.status, "value", goal.status)) == status
            ]
        numbered = numbered[: _token_limit(ctx)]
        records = [goal for _, goal in numbered]
        lines = "\n".join(
            f"#{index} {goal.id[:12]} [{getattr(goal.status, 'value', goal.status)}] {goal.text}"
            for index, goal in numbered
        )
        message = f"{len(records)} operator goals" + (f"\n{lines}" if lines else "")
        return _summary(ctx, "goals", message, {
            "goals": [_dump(goal) for goal in records],
            "continuation": continuation,
        })
    if sub in ("show", "get", "status"):
        goal_id = ctx.require(1, "goal id")
        goal = await goals.resolve_operator(goal_id)
        scope = getattr(goal.scope, "value", goal.scope)
        plan = "\n".join(
            f"{index}. {item}" for index, item in enumerate(goal.criteria, start=1)
        ) or "(no plan steps)"
        return _summary(
            ctx, "goals",
            f"{_goal_line(goal)}\nscope: {scope}\nplan:\n{plan}\ncontinuation: {continuation}",
            {"goal": _dump(goal), "plan": list(goal.criteria),
             "continuation": continuation},
        )
    if sub in ("new", "create", "add"):
        text = ctx.rest(1).strip()
        if not text:
            raise ValueError("usage: /goals new <text>")
        goal = await goals.create_operator(
            text,
            metadata={
                "channel": ctx.channel, "surface": ctx.surface,
                "created_by": "slash",
            },
        )
        await _audit(ctx, "slash.goals.create", goal.id, "operator goal created via slash")
        return _summary(ctx, "goals", _goal_line(goal), {"goal": _dump(goal)})
    if sub in ("pause", "resume", "complete"):
        resolved = await goals.resolve_operator(ctx.require(1, "goal id"))
        goal_id = resolved.id
        if sub == "pause":
            goal = await goals.pause_goal(goal_id)
        elif sub == "resume":
            goal = await goals.resume_goal(goal_id)
        else:
            goal = await goals.complete_goal(goal_id)
        await _audit(ctx, f"slash.goals.{sub}", goal.id, f"operator goal {sub} via slash")
        return _summary(ctx, "goals", f"{sub}: {goal.text}", {"goal": _dump(goal)})
    if sub == "judge":
        resolved = await goals.resolve_operator(ctx.require(1, "goal id"))
        goal_id = resolved.id
        decision = await goals.judge_goal(goal_id, transcript=ctx.rest(2).strip())
        goal = await goals.get(goal_id)
        await _audit(ctx, "slash.goals.judge", goal_id, "operator goal judged via slash")
        return _summary(
            ctx, "goals",
            f"done={decision.done} confidence={decision.confidence:.2f}: "
            f"{decision.reason}",
            {"goal": _dump(goal), "decision": _dump(decision),
             "continuation": continuation},
        )
    raise ValueError(
        "usage: /goals [list|show <id|#n|prefix|text>|new <text>|"
        "pause <id|#n|prefix|text>|resume <...>|complete <...>|judge <...> [transcript]]"
    )


def _criteria_text(criteria: list[str]) -> str:
    if not criteria:
        return "No acceptance criteria."
    return "\n".join(f"{index}. {item}" for index, item in enumerate(criteria, start=1))


async def agents_command(ctx: CommandContext) -> CommandResult:
    registry = _require_service(ctx, "agent_registry")
    sub = ctx.argv[0].lower() if ctx.argv else "list"
    if sub in ("list", "ls"):
        enabled_only = ctx.has_flag("--enabled")
        records = await registry.list(enabled_only=enabled_only)
        items = [_dump(record) for record in records][:_token_limit(ctx)]
        return _summary(ctx, "agents", f"{len(items)} agents", {"agents": items})
    if sub in ("status", "get", "show"):
        agent_id = ctx.require(1, "agent id")
        record = await registry.get(agent_id)
        if record is None:
            raise ValueError(f"unknown agent: {agent_id}")
        history = await registry.history(agent_id, limit=10)
        return _summary(ctx, "agents", f"Agent {agent_id}",
                        {"agent": _dump(record), "history": history})
    if sub == "history":
        agent_id = ctx.argv[1] if len(ctx.argv) > 1 else None
        history = await registry.history(agent_id, limit=_token_limit(ctx))
        return _summary(ctx, "agents", f"{len(history)} agent runs", {"history": history})
    if sub in ("delegate", "send"):
        objective = ctx.rest(1).strip()
        if not objective:
            raise ValueError("usage: /agents delegate <objective> [--agent id]")
        agent_id = ctx.option("--agent", "-a")
        gate = await _check_risk(
            ctx, "slash.agents.delegate", f"agent:{agent_id or 'auto'}", RiskLevel.MEDIUM,
            {"argv": list(ctx.argv), "agent_id": agent_id or "auto"},
        )
        if gate is not None:
            gate.command = "agents"
            return gate
        engine = _require_service(ctx, "agent_engine")
        result = await engine.delegate(
            objective,
            agent_id=agent_id,
            context={"source": "slash", "actor": ctx.actor, "conversation_id": ctx.conversation_id},
            verify=not ctx.has_flag("--no-verify"),
        )
        outcomes = result if isinstance(result, (list, tuple)) else [result]
        data = {"results": [_dump(item) for item in outcomes]}
        await _audit(ctx, "slash.agents.delegate", agent_id or "auto", "agent delegation via slash")
        first = outcomes[0] if outcomes else None
        success = bool(getattr(first, "success", False))
        message = f"Delegated to {agent_id or 'auto-selected'} agent: {len(outcomes)} result(s), success={success}"
        return CommandResult(
            command="agents", status="ok" if success else "error", success=success,
            message=_redact(ctx, message), data=data,
        )
    raise ValueError(f"unknown /agents subcommand {sub!r}; try list, status, history, delegate")


async def tools_command(ctx: CommandContext) -> CommandResult:
    registry = _require_service(ctx, "registry")
    sub = ctx.argv[0].lower() if ctx.argv and not ctx.argv[0].startswith("-") else "list"
    if sub in ("enable", "disable"):
        return CommandResult.unsupported(
            "tools",
            "LEO toolsets are registered at composition time; per-session tool enable/disable "
            "is not implemented. /tools list is read-only.",
        )
    query = ctx.rest(1).strip().lower() if sub == "search" else ctx.option("--search", "-q", default="")
    specs = registry.list_specs()
    items = [
        {"name": spec.name, "description": spec.description, "category": spec.category,
         "risk": spec.risk.value if hasattr(spec.risk, "value") else str(spec.risk),
         "permissions": list(getattr(spec, "permissions", []) or [])}
        for spec in specs
    ]
    if query:
        items = [item for item in items if query in json.dumps(item, default=str).lower()]
    items = items[:_token_limit(ctx)]
    return _summary(ctx, "tools", f"{len(items)} tools", {"tools": items})


# ---------------------------------------------------------------------------
# approvals (trusted operator only)


async def approvals_command(ctx: CommandContext) -> CommandResult:
    if not _operator(ctx):
        return CommandResult.denied(
            "approvals",
            "Approval review requires the trusted operator CLI principal and surface.",
        )
    sub = ctx.argv[0].lower() if ctx.argv else "list"
    if sub in ("mode", "set"):
        return CommandResult.unsupported(
            "approvals",
            "Approval modes are configured in leo.yaml; no runtime mode switch is implemented.",
        )
    pending = await ctx.app.permissions.pending_approvals()
    cards = []
    try:
        cards = [
            card.model_dump(mode="json")
            for card in await ctx.app.permissions.schedule_cards(
                status="pending", include_command=False
            )
        ]
    except Exception:  # noqa: BLE001 - the raw list is still truthful
        cards = []
    return _summary(
        ctx, "approvals", f"{len(pending)} pending approvals",
        {"approvals": pending, "cards": cards},
    )


async def _resolve(ctx: CommandContext, approved: bool) -> CommandResult:
    if not _operator(ctx):
        return CommandResult.denied(
            "approve" if approved else "deny",
            "Only the trusted operator CLI principal can resolve an approval; "
            "chat actors can never resolve their own approvals.",
        )
    approval_id = ctx.require(0, "approval id")
    # A schedule card needs a full-text surface that can present and rewrite
    # it. The blocking CLI is intentionally incapable; refuse here instead of
    # pretending the choice was shown. Ordinary command approvals are unchanged.
    row = await db.fetchone("SELECT kind FROM approvals WHERE id=?", (approval_id,))
    if row is not None and str(row["kind"] or "") in {
        "schedule_create", "schedule_edit"
    }:
        return CommandResult.error(
            "approve" if approved else "deny",
            "Schedule cards must be decided on the TUI, desktop/web card view or "
            "an answerable Telegram card; the CLI surface cannot present the full "
            "job. Open /approvals in the TUI to decide it.",
            code="schedule_card_requires_surface",
        )
    result = await ctx.app.operator_resolve_approval(
        approval_id, approved, actor=f"operator:{ctx.principal}"
    )
    if not result.get("success", False):
        return CommandResult.error(
            "approve" if approved else "deny",
            str(result.get("error") or "approval resolution failed"),
            code="approval_failed", data=result,
        )
    return _summary(
        ctx, "approve" if approved else "deny",
        f"Approval {approval_id} {'approved' if approved else 'denied'} via operator executor",
        {"approval": result},
    )


async def approve_command(ctx: CommandContext) -> CommandResult:
    return await _resolve(ctx, True)


async def deny_command(ctx: CommandContext) -> CommandResult:
    return await _resolve(ctx, False)


# ---------------------------------------------------------------------------
# observability


def _visible(events: list[Any], ctx: CommandContext) -> list[Any]:
    if _operator(ctx) or ctx.surface in ("cli",):
        return events
    return [
        event for event in events
        if not str(getattr(event, "topic", "") or "").startswith(SENSITIVE_TOPICS)
    ]


async def events_command(ctx: CommandContext) -> CommandResult:
    bus = _require_service(ctx, "events")
    sub = ctx.argv[0].lower() if ctx.argv and ctx.argv[0] in ("stats", "list") else "list"
    limit = _token_limit(ctx)
    if sub == "stats":
        data = await bus.stats()
        return _summary(ctx, "events", "Event durability statistics", data)
    topic = ctx.option("--topic")
    if not topic and ctx.argv and ctx.argv[0] not in ("list", "stats"):
        topic = ctx.argv[0]
    rows = _visible(await bus.history(topic=topic, limit=limit), ctx)
    items = [_dump(event) for event in rows]
    return _summary(ctx, "events", f"{len(items)} events", {"events": items})


async def metrics_command(ctx: CommandContext) -> CommandResult:
    data = await ctx.app.metrics()
    return _summary(ctx, "metrics", "LEO metrics snapshot", data)


async def debug_command(ctx: CommandContext) -> CommandResult:
    sub = ctx.argv[0].lower() if ctx.argv else "local"
    if sub in ("upload", "nous"):
        return CommandResult.unsupported(
            "debug",
            "LEO never uploads diagnostic reports to an external service; use /debug local.",
        )
    health = await ctx.app.health()
    durability = await ctx.app.events.stats()
    metrics = await ctx.app.metrics()
    data = {"health": health, "events": durability,
            "counts": {key: len(value) for key, value in metrics.items() if isinstance(value, list)}}
    return _summary(ctx, "debug", "Local diagnostics only; nothing was uploaded", data)


async def audit_command(ctx: CommandContext) -> CommandResult:
    rows = await db.fetchall(
        "SELECT ts, actor, action, resource, risk, decision, reason FROM audit_log "
        "ORDER BY id DESC LIMIT ?",
        (_token_limit(ctx),),
    )
    return _summary(ctx, "audit", f"{len(rows)} audit rows", {"audit": [dict(row) for row in rows]})


async def insights_command(ctx: CommandContext) -> CommandResult:
    usage = await ctx.app.router.usage_report()
    tasks = await ctx.app.tasks.list(limit=MAX_LIMIT)
    events = await ctx.app.events.history(limit=MAX_LIMIT)
    data = {
        "model_calls": len(usage),
        "tasks": len(tasks),
        "events": len(events),
        "completed_tasks": sum(1 for task in tasks if str(getattr(task.status, "value", task.status)) == "completed"),
    }
    return _summary(ctx, "insights", f"{len(usage)} model calls, {len(tasks)} tasks", data)


async def maintenance_command(ctx: CommandContext) -> CommandResult:
    """/maintenance [status|retention]: durable-state housekeeping.

    ``retention`` runs the same pruning the nightly schedule runs and reports
    the counts per table; ``status`` only reports the configured windows and
    current table sizes, so inspecting never deletes anything.
    """
    args = [str(item).lower() for item in ctx.argv]
    dry_run = "--dry-run" in args or "dry-run" in args
    sub = next((item for item in args if not item.startswith("-")), "status")
    settings = getattr(ctx.app, "settings", Settings())
    cfg = settings.storage
    if sub in ("status", "show"):
        from ..update.snapshot import snapshot_status
        snapshots = snapshot_status(_update_home(), cfg)
        sizes: dict[str, int] = {}
        for table in ("events", "event_deliveries", "event_outbox", "tasks", "agent_runs", "messages", "model_usage"):
            try:
                row = await db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608 - fixed names
            except Exception:  # noqa: BLE001 - a missing table is simply zero
                row = None
            sizes[table] = int(row["n"] or 0) if row is not None else 0
        storage = await maintenance.storage_stats(max_age=0)
        data = {
            "policy": {
                "event_days": cfg.event_days,
                "delivery_days": cfg.delivery_days,
                "failed_delivery_days": getattr(cfg, "failed_delivery_days", 30),
                "task_days": cfg.task_days,
                "large_output_hours": getattr(cfg, "large_output_hours", 0),
                "retention_batch_size": getattr(cfg, "retention_batch_size", 50),
                "task_retention_days": getattr(cfg, "task_retention_days", 0),
                "agent_run_days": getattr(cfg, "agent_run_days", 0),
                "message_days": getattr(cfg, "message_days", 0),
                "message_keep_recent": getattr(cfg, "message_keep_recent", 200),
                "task_payload_chars": cfg.task_payload_chars,
                "tool_content_days": cfg.tool_content_days,
                "tool_content_chars": cfg.tool_content_chars,
                "tool_keep_recent_turns": cfg.tool_keep_recent_turns,
                "usage_days": cfg.usage_days,
                "vacuum_enabled": getattr(cfg, "vacuum_enabled", False),
                "scheduled": bool(cfg.retention_enabled),
                "cron": cfg.retention_cron,
                "timezone": getattr(cfg, "retention_timezone", "Asia/Karachi"),
            },
            "snapshots": snapshots,
            "rows": sizes,
            "storage": storage,
        }
        mib = float(storage.get("total_bytes") or 0) / (1024 * 1024)
        largest = ", ".join(
            f"{item['name']} {float(item['bytes']) / (1024 * 1024):.1f} MiB"
            for item in (storage.get("largest_tables") or [])[:3]
        )
        return _summary(
            ctx, "maintenance",
            f"Database {mib:.1f} MiB"
            + (f" (largest: {largest})" if largest else "")
            + f". Retention: events>{cfg.event_days}d, deliveries>{cfg.delivery_days}d, "
            f"large output window {getattr(cfg, 'large_output_hours', 0)}h (0 disables), "
            f"terminal tasks>{getattr(cfg, 'task_retention_days', 0)}d, "
            f"agent runs>{getattr(cfg, 'agent_run_days', 0)}d, "
            f"messages>{getattr(cfg, 'message_days', 0)}d, "
            f"tool output>{cfg.tool_content_days}d "
            f"(keeping {cfg.tool_keep_recent_turns} recent turns). "
            f"Snapshots protected: {len(snapshots['unmanaged'])} unmarked, "
            f"{len(snapshots['sidecars'])} with SQLite sidecars. "
            f"{sum(sizes.values())} rows stored. Run /maintenance retention to prune.",
            data,
        )
    if sub not in ("retention", "prune", "run"):
        raise ValueError("usage: /maintenance [status|retention] [--dry-run]")
    report = await maintenance.run_retention(settings, dry_run=dry_run)
    counts = report.as_dict()
    verb = "would prune" if dry_run else "pruned"
    message = (
        f"Retention {verb} "
        f"{counts['events']} events, {counts['deliveries']} deliveries, "
        f"{counts['outbox']} outbox rows, {counts['agent_runs']} agent runs, "
        f"{counts['tasks_deleted']} tasks, {counts['messages_deleted']} messages, "
        f"{counts['usage']} usage rows, {counts['inbound_updates']} inbound updates, "
        f"{counts['gateway_dedupe']} gateway dedupe keys; "
        f"{'would compact' if dry_run else 'compacted'} {counts['tasks']} tasks and "
        f"{counts['messages']} tool rows. "
        f"~{report.reclaimed_bytes} bytes reclaimable "
        f"({report.reclaim.status}: {report.reclaim.message or 'no action'})."
    )
    return _summary(ctx, "maintenance", message, counts)


# ---------------------------------------------------------------------------
# scheduling and channels


def _schedule_name(ctx: CommandContext) -> str:
    name = ctx.require(1, "schedule name")
    if not all(char.isalnum() or char in "-_" for char in name):
        raise ValueError("schedule name must contain only letters, digits, '-' and '_'")
    return name


async def schedule_command(ctx: CommandContext) -> CommandResult:
    scheduler = _require_service(ctx, "scheduler")
    sub = ctx.argv[0].lower() if ctx.argv else "list"
    if sub in ("list", "ls"):
        items = await scheduler.list_schedules()
        return _summary(ctx, "schedule", f"{len(items)} schedules", {"schedules": items})
    if sub in ("status", "lease", "lock"):
        # Which scheduler owns this database, plus the schedules it would
        # fire: status is the operator overview, not only the lease. A stale
        # lease is reported as reclaimable rather than as a live holder.
        lease = await scheduler.lease.status()
        items = await scheduler.list_schedules()
        if lease["owner"] is None:
            message = "scheduler lease: free (no scheduler has claimed this database)"
        elif lease["held"]:
            who = "this process" if lease["held_by_me"] else lease["owner"]
            message = (
                f"scheduler lease: held by {who} "
                f"({lease['expires_in_seconds']:.0f}s left)"
            )
        else:
            message = (
                f"scheduler lease: stale lease from {lease['owner']} "
                "(reclaimable by a waiting scheduler)"
            )
        return _summary(
            ctx,
            "schedule",
            f"{message}; {len(items)} schedules",
            {"lease": lease, "schedules": items},
        )
    if sub in ("add", "create", "interval"):
        name = _schedule_name(ctx)
        seconds = ctx.require(2, "interval seconds")
        objective = ctx.rest(3).strip()
        if not objective:
            raise ValueError("usage: /schedule add <name> <seconds> <objective>")
        created = await scheduler.register_interval(
            name, float(seconds), objective, created_by=ctx.principal
        )
        await _audit(ctx, "slash.schedule.add", name, "interval schedule created via slash")
        return _summary(ctx, "schedule", f"Created interval schedule {name}", {"schedule": created})
    if sub == "cron":
        name = _schedule_name(ctx)
        expression = ctx.require(2, "cron expression")
        objective = ctx.rest(3).strip()
        if not objective:
            raise ValueError("usage: /schedule cron <name> <expression> <objective>")
        created = await scheduler.register_cron(
            name, expression, objective, created_by=ctx.principal
        )
        await _audit(ctx, "slash.schedule.add", name, "cron schedule created via slash")
        return _summary(ctx, "schedule", f"Created cron schedule {name}", {"schedule": created})
    if sub in ("enable", "disable", "pause", "resume"):
        name = _schedule_name(ctx)
        enabled = sub in ("enable", "resume")
        updated = await scheduler.set_enabled(name, enabled)
        await _audit(ctx, "slash.schedule.set_enabled", name,
                     f"schedule {'enabled' if enabled else 'disabled'} via slash")
        return _summary(ctx, "schedule", f"Schedule {name}: enabled={enabled}", {"schedule": updated})
    if sub in ("run", "trigger"):
        name = _schedule_name(ctx)
        created = await scheduler.trigger(name)
        await _audit(ctx, "slash.schedule.trigger", name, "schedule triggered via slash")
        return _summary(ctx, "schedule", f"Triggered {name}: {len(created)} task(s)",
                        {"tasks": [_dump(task) for task in created]})
    if sub in ("remove", "delete", "rm"):
        name = _schedule_name(ctx)
        try:
            retired = await scheduler.retire(
                name, principal=ctx.principal, operator=_operator(ctx)
            )
        except KeyError as exc:
            raise ValueError(str(exc).strip("'\"")) from exc
        await _audit(
            ctx, "slash.schedule.delete", name, "schedule removed via slash",
            risk=RiskLevel.MEDIUM,
            metadata={
                "name": name,
                "schedule_id": retired.get("id"),
                "cancelled_runs": list(retired.get("cancelled_runs") or []),
            },
        )
        await _emit(
            ctx.app, "schedule.deleted", name=name,
            cancelled_runs=len(retired.get("cancelled_runs") or []),
        )
        return _summary(
            ctx, "schedule",
            f"Removed schedule {name} and retired its pending runs",
            {"deleted": name, **retired},
        )
    raise ValueError(
        f"unknown /schedule subcommand {sub!r}; try list, status, add, cron, "
        "enable, disable, run, remove"
    )


async def briefing_command(ctx: CommandContext) -> CommandResult:
    """Create an opt-in briefing through the ordinary schedule consent path."""
    from ..schedules.briefing import BriefingError, BriefingRequest, briefing_create_arguments

    sub = ctx.argv[0].lower() if ctx.argv else "help"
    usage = (
        "usage: /briefing create --sources <urls/paths/topics> "
        "[--cadence daily|weekdays|weekly|hourly] [--at 08:00] "
        "[--deliver home] [--name brief] [--prompt text] [--timezone tz] [--important]"
    )
    if sub in ("help", "usage"):
        return _summary(ctx, "briefing", usage, {})
    if sub not in ("create", "add", "new"):
        raise ValueError(usage)
    raw_sources = ctx.option("--sources", "--source", "-s")
    if not raw_sources:
        raise ValueError(usage)
    try:
        arguments = briefing_create_arguments(
            BriefingRequest(
                sources=raw_sources,
                cadence=ctx.option("--cadence", default="daily") or "daily",
                at=ctx.option("--at", default="08:00") or "08:00",
                deliver=ctx.option("--deliver"),
                name=ctx.option("--name"),
                prompt=ctx.option("--prompt"),
                important=ctx.has_flag("--important"),
                timezone=ctx.option("--timezone"),
            )
        )
    except BriefingError as exc:
        raise ValueError(f"{exc.message} ({exc.code})") from None
    service = _require_service(ctx, "schedule_service")
    outcome = await service.create(
        arguments, actor=ctx.actor, operator=_operator(ctx)
    )
    await _audit(
        ctx,
        "slash.briefing.create",
        str(arguments.get("name") or "briefing"),
        "briefing requested through the schedule consent path",
        metadata={
            "schedule_id": outcome.get("schedule_id"),
            "status": outcome.get("status"),
            "sources": arguments["briefing"]["sources"],
        },
    )
    return _summary(
        ctx,
        "briefing",
        str(outcome.get("message") or "Briefing requested"),
        {"outcome": outcome, "arguments": arguments},
    )


async def proactive_look_command(ctx: CommandContext) -> CommandResult:
    """Control the opt-in proactive look; changes take effect immediately."""
    service = _require_service(ctx, "proactive_look")
    sub = ctx.argv[0].lower() if ctx.argv else "status"
    usage = ("usage: /proactive-look [status|on|off|dismiss|"
             "topic <approvals|deadlines|stale_goals|failures> on|off]")
    if sub == "status":
        status = await service.status()
        destination = status.get("destination")
        destination_text = (f"{destination['channel']}:{destination['target']}"
                            if destination else "none configured")
        return _summary(ctx, "proactive-look",
                        f"Proactive look enabled={status['enabled']} "
                        f"destination={destination_text} "
                        f"times={status['times']} window={status['window']} "
                        f"disabled_topics={status['disabled_topics']}",
                        {"status": status})
    if sub == "dismiss":
        dismissed = await service.dismiss_last()
        await _audit(ctx, "slash.proactive_look.dismiss", "last",
                     "proactive item dismissed via slash")
        return _summary(ctx, "proactive-look",
                        "Dismissed — I won't raise that item again unchanged."
                        if dismissed else
                        "Nothing to dismiss: no proactive item has been raised.",
                        {"dismissed": dismissed})
    if sub in ("on", "off"):
        await service.set_enabled(sub == "on")
        await _audit(ctx, "slash.proactive_look.set_enabled", sub,
                     "proactive look toggled via slash")
        message = (f"Proactive look {'on' if sub == 'on' else 'off'} "
                   "(effective immediately)")
        if sub == "on" and not (await service.status()).get("destination"):
            message += (" — but no destination is configured, so looks "
                        "will send nothing until channel/target (or "
                        "home_channels / approval-notify) is set")
        return _summary(ctx, "proactive-look", message, {})
    if sub == "topic" and len(ctx.argv) >= 3 and ctx.argv[2].lower() in ("on", "off"):
        topic, state = ctx.argv[1].lower(), ctx.argv[2].lower()
        try:
            await service.set_topic(topic, state == "on")
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        await _audit(ctx, "slash.proactive_look.set_topic", topic,
                     f"proactive topic {state} via slash")
        return _summary(ctx, "proactive-look",
                        f"Proactive topic {topic} {state} (effective immediately)", {})
    raise ValueError(usage)


async def lookback_command(ctx: CommandContext) -> CommandResult:
    """Control the opt-in conversation look-back; next scan applies it."""
    service = _require_service(ctx, "lookback")
    sub = ctx.argv[0].lower() if ctx.argv else "status"
    usage = "usage: /lookback [status|on|off]"
    if sub == "status":
        status = await service.status()
        return _summary(ctx, "lookback",
                        f"Look-back enabled={status['enabled']} "
                        f"idle_minutes={status['idle_minutes']} "
                        f"window={status['window']} "
                        f"last_lookback_at={status['last_lookback_at']}",
                        {"status": status})
    if sub in ("on", "off"):
        await service.set_enabled(sub == "on")
        await _audit(ctx, "slash.lookback.set_enabled", sub,
                     "conversation look-back toggled via slash")
        return _summary(ctx, "lookback",
                        f"Look-back {'on' if sub == 'on' else 'off'} "
                        "(effective on the next look-back scan)", {})
    raise ValueError(usage)


async def loop_command(ctx: CommandContext) -> CommandResult:
    """Map /loop onto the durable scheduler, without claiming in-session loops."""
    scheduler = _require_service(ctx, "scheduler")
    sub = ctx.argv[0].lower() if ctx.argv else "list"
    if sub in ("list", "status"):
        items = await scheduler.list_schedules()
        return _summary(
            ctx, "loop", f"{len(items)} durable recurring schedules (not in-session loops)",
            {"schedules": items},
        )
    if sub in ("stop", "pause", "resume"):
        name = ctx.require(1, "schedule name")
        updated = await scheduler.set_enabled(name, sub == "resume")
        await _audit(ctx, "slash.loop.set_enabled", name, "loop schedule toggled via slash")
        return _summary(ctx, "loop", f"Schedule {name}: enabled={sub == 'resume'}", {"schedule": updated})
    name = ctx.option("--name", default="")
    if not name:
        raise ValueError("usage: /loop <seconds> <prompt> --name <schedule>")
    seconds = ctx.argv[0]
    # Strip the --name option pair from the recurring objective; the scheduler
    # stores exactly the prompt the caller asked to repeat.
    prompt_tokens: list[str] = []
    tokens = ctx.argv[1:]
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--name" and index + 1 < len(tokens):
            index += 2
            continue
        if token.startswith("--name="):
            index += 1
            continue
        prompt_tokens.append(token)
        index += 1
    prompt = " ".join(prompt_tokens).strip()
    if not prompt:
        raise ValueError("usage: /loop <seconds> <prompt> --name <schedule>")
    created = await scheduler.register_interval(
        str(name), float(seconds), prompt, created_by=ctx.principal
    )
    await _audit(ctx, "slash.loop.add", str(name), "recurring objective scheduled via slash")
    return _summary(
        ctx, "loop",
        f"Created durable schedule {name}; it runs as a LEO scheduled task, not inside this chat.",
        {"schedule": created},
    )


async def channels_command(ctx: CommandContext) -> CommandResult:
    gateway = _require_service(ctx, "gateway")
    records = [_dump(record) for record in gateway.integration_records()]
    rows = await db.fetchall("SELECT name, kind, status, verification FROM integrations ORDER BY name")
    outbox = await gateway.outbox_stats()
    query = ctx.argv[0].lower() if ctx.argv else ""
    if query and query not in ("list", "status"):
        records = [item for item in records if str(item.get("name", "")).lower() == query]
    data = {
        "adapters": records,
        "integrations": [dict(row) for row in rows],
        "outbox": outbox,
        "note": "credential values are never returned by /channels",
    }
    return _summary(ctx, "channels", f"{len(records)} channel adapters; outbox={outbox}", data)


async def voice_command(ctx: CommandContext) -> CommandResult:
    """Toggle spoken replies (text-to-speech) for this conversation.

    The preference is per conversation and layered on top of the deployment
    switch ``speech.enabled``. Turning it on never pretends audio is available:
    the reply names the provider or says why LEO cannot speak.
    """
    from ..integrations.speech import SpeechService

    speech = SpeechService(ctx.app.settings)
    arg = ctx.argv[0].lower() if ctx.argv else "status"
    conversation_id = ctx.conversation_id or ""

    async def report(message: str) -> CommandResult:
        resolved = await speech.state.resolve(conversation_id or None)
        config = speech.config
        data = {
            "spoken": resolved["spoken"],
            "source": resolved["source"],
            "config_enabled": bool(getattr(config, "enabled", False)),
            "provider": speech.provider_name(),
            "available": speech.available(),
            "max_chars": int(getattr(config, "max_chars", 0) or 0),
        }
        lines = [
            message,
            f"spoken replies: {'on' if data['spoken'] else 'off'} ({data['source']})",
            (
                f"provider: {data['provider'] or 'none'} "
                f"({'available' if data['available'] else 'unavailable'})"
            ),
        ]
        if not data["config_enabled"]:
            lines.append("speech is disabled in configuration (speech.enabled=false)")
        return _summary(ctx, "voice", "\n".join(lines), data)

    if arg in ("", "status", "menu"):
        return await report("Voice status")
    if arg in ("on", "tts", "say", "speak"):
        if not conversation_id:
            return CommandResult.unsupported(
                "voice",
                "Spoken replies are per conversation and this surface has no "
                "conversation id yet; send one message first.",
            )
        await speech.state.set(conversation_id, True)
        await _audit(ctx, "slash.voice.tts", conversation_id, "spoken replies enabled")
        return await report("Spoken replies enabled for this conversation")
    if arg in ("off", "mute"):
        if conversation_id:
            await speech.state.set(conversation_id, False)
            await _audit(ctx, "slash.voice.off", conversation_id, "spoken replies disabled")
        return await report("Spoken replies disabled")
    return CommandResult.unsupported(
        "voice", f"unknown /voice subcommand {arg!r}; use on, off, tts or status"
    )


# ---------------------------------------------------------------------------
# unavailable catalog: visible in help, explicit at dispatch time


def _spec(
    name: str,
    help_text: str,
    handler: Any,
    *,
    aliases: tuple[str, ...] = (),
    args_hint: str = "",
    args: tuple[ArgumentSpec, ...] = (),
    category: str = "general",
    risk: RiskLevel = RiskLevel.LOW,
    min_args: int = 0,
    resource_arg: int | None = None,
    surfaces: frozenset[str] = ALL_SURFACES,
    admin_only: bool = False,
    operator_only: bool = False,
    busy_policy: str = "any",
) -> CommandSpec:
    return CommandSpec(
        name=name, help=help_text, aliases=aliases, args=args, args_hint=args_hint,
        category=category, risk=risk, handler=handler, surfaces=surfaces,
        admin_only=admin_only, operator_only=operator_only, min_args=min_args,
        resource_arg=resource_arg, busy_policy=busy_policy,
    )


# name, aliases, args_hint, help, reason
UNAVAILABLE: tuple[tuple[str, tuple[str, ...], str, str, str], ...] = (
    ("resume", (), "[name]", "Switch to a saved session",
     "Session switching is owned by the chat client; the backend cannot change the active UI conversation. Use /sessions list."),
    ("import", (), "<archive>", "Import a shared profile or session archive",
     "LEO has no profile archive import service."),
    ("retry", (), "", "Resend the last user message",
     "No message-level retry primitive exists; only whole conversations can be created or cleared."),
    ("undo", (), "[N]", "Back up N user turns and re-prompt",
     "No message-level rewind primitive exists in LEO."),
    ("rewind", (), "[N|fork N]", "Rewind to an earlier prompt to edit or fork",
     "No message-level fork or rewind primitive exists in LEO."),
    ("branch", ("fork",), "[--here] [name]", "Branch or fork the current conversation",
     "LEO can create a new conversation (/new) but cannot copy an existing transcript into a branch."),
    ("queue", ("q",), "<prompt>|list|rm N|clear", "Queue prompts for later turns",
     "LEO has no shared prompt queue; tasks are durable objectives (/tasks create)."),
    ("bg", ("background",), "<prompt>", "Run a prompt in a background session",
     "LEO has no background chat-session primitive; /tasks create schedules durable work."),
    ("btw", ("side",), "<question>", "Ask a side question without changing context",
     "No side-question/snapshot model path exists in LEO."),
    ("personality", (), "[name]", "Set a session personality overlay",
     "LEO has no personality overlay service."),
    ("fast", (), "[status|auto|on|off]", "Set provider fast/priority mode",
     "LEO has no runtime priority-processing override."),
    ("verbose", (), "[on|off|full]", "Set tool-output verbosity",
     "LEO has no per-session output verbosity toggle; /v is the short alias of /version."),
    ("yolo", ("elevated", "elev"), "[on|off]", "Bypass approval requirements",
     "LEO deliberately has no approval bypass flag; use the operator approval flow."),
    ("approvals_mode", ("allowlist",), "[manual|smart|off]", "Change approval policy mode",
     "Approval policy is configured in leo.yaml; no runtime mode switch is implemented."),
    ("memory_review", (), "[pending|approve|reject]", "Review staged memory writes",
     "LEO memory writes are authorized and audited at write time; there is no staged-memory review queue."),
    ("plan", (), "[task]", "Write an implementation plan file without executing",
     "No plan-file writer exists in LEO; /tasks create stores an objective."),
    ("review", (), "[instructions]", "Spawn an independent reviewer subagent",
     "LEO has a verification engine but no dedicated slash-triggered reviewer subagent. Use /refine for the bounded post-turn learning pass."),
    ("init", (), "[notes]", "Generate AGENTS.md from a repository scan",
     "No repository instruction-file generator exists in LEO."),
    ("insights_upload", (), "[days]", "Upload usage analytics",
     "LEO never uploads analytics; /insights reads local counters only."),
    ("reload", (), "", "Reload .env variables into the running session",
     "Runtime .env reload is not implemented; restart the process."),
    ("reload-skills", ("reload_skills",), "", "Rescan skills on disk at runtime",
     "LEO skills are registered declaratively at startup; no runtime rescan exists."),
    ("pause", (), "[reason|off]", "Globally pause new work",
     "LEO has no global work-pause switch."),
    ("start", (), "", "Acknowledge platform start pings",
     "This is a messaging-gateway-only control with no LEO handler."),
    ("discard", (), "<admission_id>", "Drop a lost turn so the queue runs again",
     "No gateway admission replay control is exposed to slash commands."),
    ("answer", (), "<id> <text>", "Answer a pending clarify prompt",
     "LEO has no clarify-prompt queue in the slash layer."),
    ("topic", (), "[off|session-id]", "Configure Telegram DM topic sessions",
     "Messaging-platform topic control is not implemented in LEO."),
    ("sethome", ("set-home",), "", "Set the platform home channel",
     "Messaging-platform home-channel control is not implemented in LEO."),
    ("platform", (), "<list|pause|resume> [name]", "Manage a gateway messaging platform",
     "LEO can report channel status (/channels) but cannot pause or resume platforms from slash."),
    ("handoff", (), "<platform>", "Hand the session off to a messaging platform",
     "No cross-platform session handoff service exists in LEO."),
    ("login", (), "[provider|refresh|cancel]", "Provider sign-in flow",
     "LEO uses local configuration and environment references; no interactive login flow exists."),
    ("subscription", ("upgrade",), "", "Manage a hosted plan",
     "LEO is self-hosted; hosted billing surfaces do not apply."),
    ("topup", (), "", "Manage hosted balance",
     "LEO is self-hosted; hosted billing surfaces do not apply."),
    ("wake", (), "[on|off|status]", "Toggle a wake-word listener",
     "No wake-word listener exists in LEO."),
    ("pet", ("pets",), "[toggle|list|scale n]", "Manage a desktop mascot",
     "LEO has no mascot/pet feature."),
    ("hatch", ("generate-pet",), "[description]", "Generate a mascot",
     "LEO has no mascot/pet generator."),
    ("skin", (), "[name]", "Change display skin",
     "Display theming is client-local; no backend slash handler exists."),
    ("theme", (), "[auto|light|dark]", "Pin the client color theme",
     "Display theming is client-local; no backend slash handler exists."),
    ("bundles", (), "", "List skill bundles",
     "LEO skills have declarative bundles but no slash-visible bundle hub."),
    ("curator", (), "[status|run|pause]", "Background skill maintenance",
     "No skill curator service exists in LEO."),
    ("moa", (), "<prompt>", "Run a mixture-of-agents preset",
     "No preset mixture-of-agents runner exists; /agents delegate runs one objective."),
    ("blueprint", ("bp",), "[name] [slot=value]", "Create or browse cron blueprints",
     "LEO has direct schedules (/schedule) but no blueprint catalog."),
    ("kanban", (), "[subcommand]", "Multi-profile collaboration board",
     "LEO has no shared kanban board service."),
    ("worktree", (), "[new|list|prune]", "Manage isolated git worktrees",
     "No worktree service is registered in the LEO composition root."),
    ("rollback", (), "[number|--all]", "Restore filesystem checkpoints",
     "LEO task checkpoints are state snapshots, not filesystem restore points."),
    ("snapshot", ("snap",), "[create|restore|prune]", "Snapshot LEO config/state",
     "No config/state snapshot service exists in LEO."),
    ("browser", (), "[connect|disconnect|status]", "Attach browser tools to a live browser",
     "Browser/computer tools are model-mediated operator tools; slash must not bypass that gate."),
    ("image", (), "<path>", "Attach a local image to the next prompt",
     "Attachments are uploaded through the API; no local-file slash attachment path exists."),
    ("paste", (), "", "Attach a clipboard image",
     "Clipboard access is client-local; no backend slash handler exists."),
    ("copy", (), "[number]", "Copy an answer to the clipboard",
     "Clipboard access is client-local; no backend slash handler exists."),
    ("prompt", ("compose",), "[initial text]", "Compose the next prompt in an editor",
     "Local editor composition is client-local; no backend slash handler exists."),
    ("palette", (), "", "Open the command palette",
     "The command palette is a client-local UI overlay."),
    ("history_ui", ("history-clear",), "", "Clear the client screen",
     "Screen clearing is client-local; /reset clears durable messages in place."),
    ("quit", ("exit",), "[--delete]", "Exit the CLI",
     "Exiting the client process cannot be done from the backend slash dispatcher."),
    ("autoprune", (), "[on|off|later|status]", "Toggle automatic session pruning",
     "LEO has no automatic session pruning policy."),
    ("codex-runtime", ("codex_runtime",), "[auto|on|off]", "Toggle a Codex runtime",
     "LEO is provider-independent and has no Codex app-server runtime switch."),
    ("egress", (), "[status]", "Show Docker egress proxy status",
     "LEO has no Docker egress proxy subsystem."),
    ("profile", (), "", "Show or switch LEO profile",
     "LEO has a single local profile; no profile switching service exists."),
    ("statusbar", ("sb",), "", "Toggle the client status bar",
     "Status-bar display is client-local."),
    ("timestamps", ("ts",), "[on|off|status]", "Toggle message timestamps",
     "Timestamp display is client-local."),
    ("focus", (), "[on|off|status]", "Toggle reduced transcript view",
     "Focus view is client-local."),
    ("footer", (), "[on|off|status]", "Toggle the gateway footer",
     "Runtime metadata footer is a client/gateway display option, not a backend command."),
    ("battery", (), "[on|off|status]", "Toggle the battery readout",
     "Status-bar display is client-local."),
    ("indicator", (), "[style]", "Set the busy-indicator style",
     "Busy-indicator display is client-local."),
    ("redraw", (), "", "Force a full UI repaint",
     "Terminal repaint is client-local."),
    ("density", (), "[on|off|toggle]", "Toggle compact TUI display",
     "TUI-only display control; no backend handler exists."),
    ("details", ("detail",), "[hidden|collapsed|expanded]", "Control transcript detail visibility",
     "TUI-only display control; no backend handler exists."),
    ("logs", (), "[N]", "Show gateway log buffer",
     "TUI-only log buffer; /events reads durable LEO events."),
    ("mouse", ("scroll",), "[on|off|toggle]", "Set terminal mouse tracking",
     "TUI-only terminal control; no backend handler exists."),
    ("fortune", (), "[daily|random]", "Print a fortune cookie",
     "TUI-only local novelty command; no backend handler exists."),
    ("terminal-setup", (), "[auto|cursor|vscode]", "Configure IDE keybindings",
     "TUI/IDE setup is client-local."),
    ("setup", (), "", "Launch the external setup wizard",
     "Setup is a client-side wizard process; no backend slash handler exists."),
    ("replay", (), "[N|list|load path]", "Replay a subagent spawn tree",
     "TUI-only replay of client transcripts; no backend handler exists."),
    ("replay-diff", (), "<baseline> <candidate>", "Diff two spawn trees",
     "TUI-only replay of client transcripts; no backend handler exists."),
    ("connectors", (), "", "Open connector accounts overlay",
     "TUI-only overlay; /channels reports LEO integration status."),
    ("heapdump", (), "", "Write a V8 heap snapshot",
     "TUI Node.js debug command; not applicable to the Python LEO backend."),
    ("mem", (), "", "Print V8 heap numbers",
     "TUI Node.js debug command; not applicable to the Python LEO backend."),
    ("widgets-reload", (), "", "Rescan TUI widget apps",
     "TUI-only widget registry; no backend handler exists."),
    ("theme-info", (), "", "Print terminal theme probe",
     "TUI-only terminal probe; no backend handler exists."),
)


def register_builtins(registry: CommandRegistry | None = None) -> CommandRegistry:
    """Register every built-in spec on ``registry`` (or a fresh one)."""
    registry = registry or CommandRegistry()

    # -- help and identity ---------------------------------------------------
    registry.register(_spec(
        "help", "List commands; /help skills or /help <filter>, /help 2 for page two",
        help_command, aliases=("h",), args_hint="[filter|page]", category="help",
    ))
    registry.register(_spec(
        "commands", "Show the full command catalog with paging",
        commands_command, aliases=("catalog",), args_hint="[page]", category="help",
    ))
    registry.register(_spec(
        "status", "Session, model, capability and approval status",
        status_command, category="info",
    ))
    registry.register(_spec(
        "whoami", "Show the trusted principal, surface and effective command permissions",
        whoami_command, aliases=("id",), category="info",
    ))
    registry.register(_spec(
        "version", "Show the LEO version",
        version_command, aliases=("v",), category="info",
    ))
    registry.register(_spec(
        "config", "Read configuration; runtime set/unset is explicitly unsupported",
        config_command, args_hint="[show|get <key>]", args=(
            ArgumentSpec("subcommand", "show or get", variadic=True),
        ), category="config",
    ))
    registry.register(_spec(
        "chatgpt", "🐶 Manage the ChatGPT device connection in a private owner chat",
        chatgpt_command, args_hint="[login|status|models|usage|cancel|logout]", category="models",
    ))
    registry.register(_spec(
        "model", "List providers or switch the shared default model",
        model_command, aliases=("models",), args_hint="[status|list|<name>]", category="models",
    ))
    from ..models.reasoning import EFFORT_LADDER
    reasoning_choices = tuple(EFFORT_LADDER) + (
        "status", "menu", "scope", "session", "global", "show", "hide",
        "detail", "full", "clamp", "reset", "--global", "--session",
    )
    registry.register(_spec(
        "reasoning", "Reasoning effort, scope and summary display (interactive menu)",
        reasoning_command, aliases=("think", "thinking", "t"),
        args_hint="[level|scope <global|session>|show|hide|detail|reset] [--global]",
        category="models",
        args=(ArgumentSpec("level", "effort level, scope or display action", variadic=True,
                           choices=reasoning_choices),),
    ))
    registry.register(_spec(
        "usage", "Show recorded model token/cost usage (read-only)",
        usage_command, args_hint="[--limit N]", category="models",
    ))
    registry.register(_spec(
        "context", "Explain context budget, transcript size and memory usage",
        context_command, aliases=("ctx",), category="models",
    ))

    # -- sessions ------------------------------------------------------------
    registry.register(_spec(
        "new", "Create a fresh durable conversation; the client switches to the returned id",
        new_command, aliases=("clear",), args_hint="[title]", category="session",
        risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "restart", "Restart the LEO service (delivery-safe: restarts after this reply)",
        restart_command, aliases=("reboot",), args_hint="", category="session",
        risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "update",
        "Check and apply updates automatically; '/update check' only checks",
        update_command,
        args_hint="[check [channel] [--offline]|apply [--no-snapshot] [--offline] [channel]|channel [name]|status|history|rollback yes]",
        category="session", risk=RiskLevel.HIGH,
    ))
    registry.register(_spec(
        "reset", "Clear this conversation's messages in place (destructive, approval-gated)",
        reset_command, args_hint="", category="session", risk=RiskLevel.HIGH,
    ))
    registry.register(_spec(
        "sessions", "List durable conversations (switching is client-side)",
        sessions_command, aliases=("session", "switch"), args_hint="[--limit N]",
        category="session",
    ))
    registry.register(_spec(
        "history", "Show recent durable transcript rows for this conversation",
        history_command, args_hint="[limit]", category="session",
    ))
    registry.register(_spec(
        "recall", "Search every stored conversation (full-text, ranked)",
        recall_command, args_hint="<query> [--in <id>] [--limit N]",
        category="session",
    ))
    registry.register(_spec(
        "plugins", "List loaded declarative plugins and any rejected manifests",
        plugins_command, args_hint="", category="system",
    ))
    registry.register(_spec(
        "export", "Export this conversation to one redacted md/json/txt file",
        export_command, aliases=("save", "export-session", "save-format"),
        args_hint="[md|json|txt] [--out name]", category="session",
        risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "compact", "Summarize older turns durably; /compact <focus> guides the summary",
        compact_command, aliases=("compress",), args_hint="[focus text] [--preview|--clear]",
        category="session", risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "title", "Show or set this conversation's title",
        title_command, aliases=("name",), args_hint="[title]", category="session",
        risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "reload-mcp", "Reload MCP servers from mcp.servers and re-register their tools",
        reload_mcp_command, args_hint="", category="system",
        risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "stop", "Stop the turn that is running in this conversation (or a run by id)",
        stop_command, aliases=("cancel",), args_hint="[run_id]", category="session",
        risk=RiskLevel.MEDIUM, busy_policy="interrupt",
    ))
    registry.register(_spec(
        "steer", "Queue guidance for the turn running in this conversation",
        steer_command, aliases=("tell", "s"), args_hint="<text>", category="session",
        min_args=1,
        # "interrupt" means "dispatch inline while a turn is live", not "stop
        # it": the handler only queues a correction the live turn claims.
        busy_policy="interrupt",
    ))
    registry.register(_spec(
        "diff", "Read workspace git changes through the audited git_diff tool",
        diff_command, args_hint="[--staged] [--stat] [path]", category="development",
    ))

    # -- skills --------------------------------------------------------------
    registry.register(_spec(
        "skills",
        "List, search, inspect, run, enable/disable, correct a learned skill, "
        "review history, approve staged writes or manage lifecycle",
        skills_command,
        args_hint=(
            "[list|search <q>|inspect <name>|run <name> [k=v]|enable|disable|correct <name>|history|"
            "snapshots <name>|rollback <id>|usage|audit|pin|unpin|lock|unlock|archive|restore|"
            "pending|diff <id>|approve <id>|reject <id>|"
            "curator [status|run|candidates|consolidate [--dry-run]]]"
        ),
        category="skills",
    ))
    registry.register(_spec(
        "skill", "Explicitly invoke a named skill (also the fallback for /<skill-name>)",
        skill_command, args_hint="<name> [instruction]", category="skills",
        min_args=1, resource_arg=0,
    ))
    registry.register(_spec(
        "refine",
        "Run a bounded post-turn skill/memory review for this conversation",
        refine_command, args_hint="[focus]", category="skills",
    ))
    registry.register(_spec(
        "learn",
        "Distill a reusable skill from a path, URL, or procedure",
        learn_command, args_hint="<path|url|procedure>", category="skills",
        min_args=1,
    ))
    registry.register(_spec(
        "journey",
        "Timeline of authored skills and memory notes, oldest first",
        journey_command, aliases=("learning", "memory-graph"),
        args_hint="[limit]", category="skills",
    ))

    # -- memory --------------------------------------------------------------
    registry.register(_spec(
        "memory", "List, search, get, add or forget durable memories; toggle recall",
        memory_command,
        args_hint="[list|search <q>|get <id>|add <text>|forget <id>|recall <topic> [--provenance]|recall-enabled on|off|clear]",
        args=(ArgumentSpec("subcommand", "memory operation", variadic=True),),
        category="memory", risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "remember", "Store a memory directly (/memory add shorthand)",
        remember_command, args_hint="<text>", category="memory", min_args=1,
        risk=RiskLevel.MEDIUM,
    ))

    # -- tasks, agents, tools ------------------------------------------------
    registry.register(_spec(
        "tasks", "List, create, inspect, cancel or run durable tasks",
        tasks_command, aliases=("task",), args_hint="[list|blocked|create <objective>|status <id>|receipt <id>|cancel <id>|run <id>|continue <id> --reason <why>]",
        category="tasks",
    ))
    registry.register(_spec(
        "agents", "List, inspect, review or delegate to LEO agents",
        agents_command, aliases=("subagents",),
        args_hint="[list|status <id>|history [id]|delegate <objective> [--agent id]]",
        category="agents",
    ))
    registry.register(_spec(
        "tools", "List registered tools; enable/disable is not supported",
        tools_command, args_hint="[list|search <q>]", category="tools",
    ))
    registry.register(_spec(
        "goal", "Create, inspect, pause, resume or clear this conversation's standing goal",
        goal_command, args_hint="[text|status|pause|resume|clear]", category="goals",
        risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "subgoal", "Add, list, remove or clear acceptance criteria on the active goal",
        subgoal_command, args_hint="[text|remove N|clear]", category="goals",
        risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "goals", "List, inspect, create or control operator-scoped standing goals",
        goals_command,
        args_hint="[list|show <id>|new <text>|pause <id>|resume <id>|complete <id>|judge <id>]",
        category="goals", risk=RiskLevel.MEDIUM,
    ))

    # -- approvals (trusted operator only) ----------------------------------
    registry.register(_spec(
        "approvals", "List pending approvals (operator CLI only)",
        approvals_command, aliases=("pending",), args_hint="[list]", category="security",
        surfaces=frozenset({"cli", "api"}), admin_only=True, operator_only=True,
    ))
    registry.register(_spec(
        "approve", "Approve a pending approval through the operator executor",
        approve_command, args_hint="<approval_id>", category="security",
        min_args=1, resource_arg=0, surfaces=frozenset({"cli", "api"}),
        admin_only=True, operator_only=True, busy_policy="idle",
    ))
    registry.register(_spec(
        "deny", "Deny a pending approval through the operator executor",
        deny_command, args_hint="<approval_id>", category="security",
        min_args=1, resource_arg=0, surfaces=frozenset({"cli", "api"}),
        admin_only=True, operator_only=True, busy_policy="idle",
    ))

    # -- observability -------------------------------------------------------
    registry.register(_spec(
        "events", "Read durable events (sensitive topics hidden from chat)",
        events_command, aliases=("event",), args_hint="[list|stats] [--topic t] [--limit N]",
        category="observability",
    ))
    registry.register(_spec(
        "metrics",
        "Show LEO metrics, model usage and tool call counters; pages carry "
        "next_cursors (positional hints, re-send after/before bounds with them)",
        metrics_command, category="observability",
    ))
    registry.register(_spec(
        "debug", "Local diagnostics only; uploads are explicitly unsupported",
        debug_command, aliases=("diagnostics",), args_hint="[local]", category="observability",
        admin_only=True,
    ))
    registry.register(_spec(
        "audit", "Read recent audit-log rows",
        audit_command, args_hint="[limit]", category="observability", admin_only=True,
    ))
    registry.register(_spec(
        "insights", "Summarize local usage counters",
        insights_command, args_hint="[days]", category="observability",
    ))
    registry.register(_spec(
        "maintenance",
        "Durable-state housekeeping: retention policy, row counts, or a pruning run",
        maintenance_command, aliases=("retain",), args_hint="[status|retention]",
        category="observability", admin_only=True,
        args=(ArgumentSpec("subcommand", "status or retention", variadic=True),),
    ))

    # -- scheduling and integrations ----------------------------------------
    registry.register(_spec(
        "schedule", "Manage durable schedules (interval and cron-lite)",
        schedule_command, aliases=("cron", "schedules"),
        args_hint="[list|add <name> <seconds> <objective>|cron <name> <expr> <objective>|enable|disable|run|remove]",
        category="automation", risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "briefing", "Create an opt-in briefing/digest schedule through the consent path",
        briefing_command,
        args_hint="create --sources <urls/paths/topics> [--cadence daily] [--at 08:00] [--deliver home]",
        category="automation", risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "proactive-look", "Control the opt-in proactive look (status/on/off/dismiss/topic)",
        proactive_look_command,
        args_hint="[status|on|off|dismiss|topic <topic> on|off]",
        category="automation", risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "lookback", "Control the opt-in conversation look-back (status/on/off)",
        lookback_command,
        args_hint="[status|on|off]",
        category="automation", risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "loop", "Create a durable recurring task (not an in-session loop)",
        loop_command, aliases=("proactive",),
        args_hint="[list|<seconds> <prompt> --name <schedule>|stop <name>]",
        category="automation", risk=RiskLevel.MEDIUM,
    ))
    registry.register(_spec(
        "channels", "Show channel adapters, integration records and outbox status",
        channels_command, aliases=("platforms", "gateway", "integrations"),
        args_hint="[list|<channel>]", category="integrations",
        admin_only=True,
    ))
    registry.register(_spec(
        "voice", "Toggle spoken replies (text-to-speech) for this conversation",
        voice_command, args_hint="[on|off|tts|status]", category="integrations",
    ))

    # -- explicitly unavailable, but discoverable ---------------------------
    categories = {
        "session": {"resume", "import", "retry", "undo", "rewind", "branch",
                    "steer", "queue", "bg", "btw", "quit"},
        "goals": {"personality", "reasoning", "fast", "verbose", "yolo",
                  "approvals_mode", "memory_review", "plan", "review"},
        "maintenance": {"init", "insights_upload", "reload", "reload-mcp", "reload-skills",
                        "update", "restart", "pause", "start", "discard", "answer", "topic",
                        "sethome", "platform", "handoff", "codex-runtime", "egress",
                        "profile", "snapshot"},
        "integrations": {"login", "subscription", "topup", "wake", "pet", "hatch",
                         "skin", "theme", "plugins", "bundles", "curator", "moa", "blueprint",
                         "kanban", "browser", "image", "paste", "copy", "prompt",
                         "palette", "connectors"},
        "development": {"worktree", "rollback"},
        "display": {"statusbar", "timestamps", "focus", "footer", "battery", "indicator",
                    "redraw", "density", "details", "logs", "mouse", "fortune", "terminal-setup",
                    "setup", "replay", "replay-diff", "heapdump", "mem", "widgets-reload",
                    "theme-info", "history_ui"},
    }
    category_for = {name: category for category, names in categories.items() for name in names}
    for name, aliases, args_hint, help_text, reason in UNAVAILABLE:
        registry.register(CommandSpec(
            name=name,
            help=help_text,
            aliases=aliases,
            args_hint=args_hint,
            category=category_for.get(name, "unavailable"),
            available=False,
            unavailable_reason=reason,
            handler=None,
        ))
    return registry


__all__ = ["UNAVAILABLE", "register_builtins"]

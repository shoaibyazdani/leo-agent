"""Resolve validated plugin manifests against LEO's live registries.

A manifest that parses is not yet a plugin: its tool references must name
something the live registry actually has, and its channel references must name
a real adapter. This module performs that second gate and produces the
resolved, auditable view the ``/plugins`` command reports. Resolution never
mutates anything — it grants visibility, exactly as if the operator had typed
the same references by hand.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .manifest import PluginRecord, load_plugins


def _tool_names(registry: Any) -> set[str]:
    specs = getattr(registry, "list_specs", None)
    if callable(specs):
        return {str(spec.name) for spec in specs()}
    return set()


def _registrar_modules(roster: Any) -> set[str]:
    return {str(key) for key in (roster or {})}


def _channel_names(channels: Any) -> set[str]:
    """Real adapter names, from the integration registry if reachable."""
    try:
        from ..integrations.channels import integration_records
    except Exception:  # pragma: no cover - the adapters are always importable
        return set()
    try:
        return {str(record.name).lower() for record in integration_records()}
    except Exception:
        return set()


def resolve_plugins(
    records: list[PluginRecord],
    *,
    registry: Any,
    tool_roster: Any,
    channel_names: Iterable[str] | None = None,
) -> tuple[list[PluginRecord], list[str]]:
    """Validate every record's references against live state.

    Returns (resolved records, problem lines). A record with an unresolvable
    reference is dropped with a problem that names the plugin, the field and
    the missing entry — it never half-loads.

    Problem lines are of two kinds: fatal rejections ("plugin 'x' ...: reason")
    and non-fatal warnings ("warning: plugin 'x' ...: reason"), currently only
    inert mcp_servers declarations. A warning never blocks the plugin; the
    prefix is the contract /plugins and the boot log rely on.
    """
    known_tools = _tool_names(registry)
    known_modules = _registrar_modules(tool_roster)
    known_channels = (
        {str(name).lower() for name in channel_names}
        if channel_names is not None
        else _channel_names(None)
    )
    resolved: list[PluginRecord] = []
    problems: list[str] = []
    for record in records:
        bad: list[str] = []
        unknown_tools = [
            name for name in record.tools
            if name not in known_tools and name not in known_modules
        ]
        if unknown_tools:
            bad.append(
                f"tools {', '.join(unknown_tools)} name neither a registered tool "
                "nor a registrar module"
            )
        unknown_channels = [
            name for name in record.channels if name.lower() not in known_channels
        ]
        if unknown_channels:
            bad.append(f"channels {', '.join(unknown_channels)} are not real adapters")
        if record.mcp_servers:
            # MCP support does not exist yet; declaring servers is allowed so a
            # manifest can be written today. The references are recorded and
            # inert, and the plugin still loads with whatever tools and
            # channels it declares — an MCP wish-list must not veto the parts
            # of the manifest that resolve today. This is a warning, not a
            # rejection: warning lines carry the "warning: " prefix so /plugins
            # and the boot log can tell "loaded with a warning" from
            # "rejected", instead of showing the same plugin as both.
            problems.append(
                f"warning: plugin {record.name!r} ({record.path}): mcp_servers "
                f"{', '.join(record.mcp_servers)} are declared but LEO has no "
                "MCP client yet; the references are recorded and inert"
            )
        if bad:
            problems.append(
                f"plugin {record.name!r} ({record.path}): " + "; ".join(bad)
            )
            continue
        resolved.append(
            PluginRecord(
                **{
                    **record.__dict__,
                    "resolved_tools": tuple(
                        name for name in record.tools
                        if name in known_tools or name in known_modules
                    ),
                }
            )
        )
    return resolved, problems


def load_and_resolve(
    paths: list[Path], *, registry: Any, tool_roster: Any,
    channel_names: Iterable[str] | None = None,
) -> tuple[list[PluginRecord], list[str]]:
    """Discover, parse and resolve; the one entry point the app wires in."""
    records, problems = load_plugins(paths)
    resolved, resolve_problems = resolve_plugins(
        records, registry=registry, tool_roster=tool_roster,
        channel_names=channel_names,
    )
    return resolved, problems + resolve_problems


__all__ = ["load_and_resolve", "resolve_plugins"]

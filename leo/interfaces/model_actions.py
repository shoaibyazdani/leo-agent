"""Model catalog and selection shared by the HTTP route and the TUI protocol.

Both surfaces are local-operator transports, but only the HTTP route owns
origin checks. Keeping the catalog shape and the live/persisted switch here
means the Ink picker cannot drift from `POST /models/default`.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any


class ModelActionError(Exception):
    """A selection the model service refused, with its HTTP-equivalent code."""

    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status = int(status)
        self.detail = detail


def persist_default_provider(provider: str) -> tuple[bool, str | None]:
    """Rewrite only the ``models.default`` line, preserving comments/anchors.

    A full YAML round-trip would expand the catalog's anchors and drop the
    operator's comments, so this edits the single scalar in place.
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
        match = re.match(r"^(\s+)default:\s*\S.*$", line)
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


_UNSET = object()


async def model_catalog(app: Any, conversation_id: str | None = None) -> dict[str, Any]:
    """Provider rows, the live default, and the effort vocabulary.

    Rows mirror the rich picker: a vendor with sibling endpoints folds into one
    drill-in row, present providers only (an unconfigured preset is not
    selectable), and the current provider is marked.

    Each provider carries the effort a turn would actually send: session
    override > global override > provider config > global config > unset. The
    picker highlights that, so reopening it after a pick shows the pick.
    """
    from ..models.presets import (
        PROVIDER_DESCRIPTIONS,
        PROVIDER_GROUPS,
        PROVIDER_ORDER,
        provider_label,
    )
    from ..models.reasoning import EFFORT_LADDER

    settings = app.settings
    providers = {
        name: provider
        for name, provider in settings.models.providers.items()
        if getattr(provider, "enabled", True) and getattr(provider, "model", "")
    }
    current = str(settings.models.default or "")
    group_of = {member: group for group, _label, _desc, members in PROVIDER_GROUPS for member in members}
    group_info = {group: (label, desc, members) for group, label, desc, members in PROVIDER_GROUPS}
    order = [slug for slug in PROVIDER_ORDER if slug in providers]
    order += [name for name in providers if name not in PROVIDER_ORDER]

    rows: list[dict[str, Any]] = []
    consumed: set[str] = set()
    for slug in order:
        if slug in consumed:
            continue
        group = group_of.get(slug)
        if group:
            members = [member for member in group_info[group][2] if member in providers]
            if members and slug == members[0] and len(members) > 1:
                label, desc, _members = group_info[group]
                rows.append(
                    {
                        "key": group,
                        "label": label,
                        "description": desc,
                        "members": members,
                    }
                )
                consumed.update(members)
                continue
        rows.append(
            {
                "key": slug,
                "label": provider_label(slug),
                "description": PROVIDER_DESCRIPTIONS.get(slug, ""),
                "members": [slug],
            }
        )
        consumed.add(slug)

    payload: dict[str, Any] = {}
    state = getattr(app, "reasoning_state", None)
    session_effort = await state.effort_for(conversation_id) if state is not None else None
    global_effort = await state.global_effort() if state is not None else None
    configured_effort = getattr(settings.models, "reasoning_effort", None)
    for name, provider in providers.items():
        declared = list(getattr(provider, "reasoning_efforts", None) or [])
        provider_effort = getattr(provider, "reasoning_effort", None)
        effective = session_effort or global_effort or provider_effort or configured_effort
        source = (
            "session"
            if session_effort
            else "global"
            if global_effort
            else "provider"
            if provider_effort
            else "config"
            if configured_effort
            else "unset"
        )
        payload[name] = {
            "name": name,
            "label": provider_label(name),
            "model": str(getattr(provider, "model", "") or ""),
            "kind": str(getattr(provider, "kind", "") or ""),
            "enabled": bool(getattr(provider, "enabled", True)),
            "reasoning_effort": provider_effort,
            "effective_effort": effective,
            "effective_source": source,
            "reasoning_efforts": declared,
        }

    return {
        "current": current,
        "reasoning_effort": session_effort or global_effort or configured_effort,
        "reasoning_source": (
            "session"
            if session_effort
            else "global"
            if global_effort
            else "config"
            if configured_effort
            else "unset"
        ),
        "session_effort": session_effort,
        "global_effort": global_effort,
        "efforts": [effort for effort in EFFORT_LADDER if effort != "ultra"],
        "rows": rows,
        "providers": payload,
    }


async def select_model(
    app: Any,
    provider: str,
    reasoning_effort: Any = _UNSET,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Make ``provider`` the live default and optionally set the effort.

    The routers read ``settings.models.default`` per turn, so the switch applies
    to the next message without a restart; the choice is also written back to
    leo.yaml. Effort goes through ``reasoning_state`` -- the same session/global
    override the ``/reasoning`` menu writes and every turn request reads -- so a
    per-provider config effort cannot silently outrank the picker.
    """
    from ..models.reasoning import parse_effort

    name = str(provider or "").strip()
    entry = app.settings.models.providers.get(name)
    if entry is None or not entry.enabled:
        raise ModelActionError(404, f"unknown or disabled provider: {name}")
    if not entry.model:
        raise ModelActionError(400, f"provider {name} has no model")

    # Validate the effort before mutating anything: a refused selection must
    # leave both the live default and the persisted config untouched.
    effort_update: Any = _UNSET
    if reasoning_effort is not _UNSET:
        raw = str(reasoning_effort or "").strip().lower()
        if raw in ("", "default", "unset"):
            effort_update = None
        else:
            parsed = parse_effort(raw)
            if parsed is None:
                raise ModelActionError(
                    400, f"unknown reasoning effort: {reasoning_effort}"
                )
            effort_update = parsed

    app.settings.models.default = name
    reasoning: dict[str, Any] | None = None
    if effort_update is not _UNSET:
        state = getattr(app, "reasoning_state", None)
        if state is not None:
            if conversation_id:
                await state.set_effort(conversation_id, effort_update)
            else:
                await state.set_global(effort_update)
            reasoning = await state.resolve(
                conversation_id,
                default_effort=getattr(app.settings.models, "reasoning_effort", None),
                default_show=bool(
                    getattr(app.settings.models, "reasoning_show", False)
                ),
            )

    persisted, warning = persist_default_provider(name)
    return {
        "default_provider": name,
        "model": entry.model,
        "reasoning": reasoning,
        "persisted": persisted,
        "warning": warning,
    }


__all__ = [
    "ModelActionError",
    "model_catalog",
    "persist_default_provider",
    "select_model",
]

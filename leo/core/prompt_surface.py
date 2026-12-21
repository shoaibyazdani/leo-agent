"""Assembled prompt + tool-schema snapshot per conversation surface.

Prompt growth is a real per-turn cost, and nothing used to flag it in
review: a guidance paragraph or a fat tool schema lands silently and every
turn pays for it forever (Hermes measured +224 stable tokens per
interactive surface for its cron-consent guidance alone, #158289). This
module assembles the stable part of each conversation surface exactly as
production does - ``LeoApp._conversation_system_prompt`` plus the full
advertised tool catalogue (#143) - and reduces it to counts, an estimated
token cost and a digest. ``tests/test_prompt_surface_snapshot.py`` compares
that against the committed snapshot in CI and fails with the per-surface
delta on an unreviewed change; updating the snapshot is the deliberate,
reviewed step (``scripts/prompt_surface_snapshot.py --write``).

Scope is the stable surface: identity files, standing instructions, skill
recommendations and recalled memory are per-operator/per-turn content, not
code, so the assembly here runs with none of them. The always-loaded skills
index block is included, seeded with the shipped native skills only (the
registry constructor seeds those in memory; ``LEO_HOME`` points at an empty
directory so no operator/workspace skill leaks in). What remains is exactly
what a code change can grow.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

SNAPSHOT_PATH = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "fixtures"
    / "prompt_surface_snapshot.json"
)


def _estimate_tokens(chars: int) -> int:
    """Chars/4 estimate, matching ``estimate_tool_spec_tokens``."""
    return int(math.ceil(chars / 4.0)) if chars else 0


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tool_catalogue() -> list[dict[str, Any]]:
    """Every shipped tool spec, composed as the app composes it."""
    from ..config import Settings
    from ..events import EventBus
    from ..security.permissions import PermissionManagerImpl
    from ..tools import register_all_toolsets
    from ..tools.builtins import register_builtins
    from ..tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_builtins(registry)
    settings = Settings()
    register_all_toolsets(
        registry,
        {},
        settings=settings,
        permissions=PermissionManagerImpl(settings, EventBus()),
    )
    specs = [spec.model_dump(mode="json") for spec in registry.list_specs()]
    # Registration order is deterministic, but the digest should mean "the
    # same catalogue", not "the same import order".
    return sorted(specs, key=lambda item: str(item.get("name") or ""))


def _surface_prompt(*, proactive_mode: str, create_grant: bool, source: str) -> str:
    from ..contracts import TurnContext, turn_context
    from .app import LeoApp

    from ..events import EventBus
    from ..skills.registry import SkillRegistry

    app = LeoApp.__new__(LeoApp)
    # The always-loaded skills index is part of every turn's stable cost;
    # seed it with the shipped native skills so its growth is snapshotted.
    app.skills = SkillRegistry(
        events=EventBus(), permissions=None, actor="prompt-surface"
    )
    app.settings = SimpleNamespace(
        automation=SimpleNamespace(proactive_mode=proactive_mode)
    )
    turn = TurnContext(
        principal="chat",
        channel="web",
        surface="web",
        source=source,
    )
    with turn_context(turn):
        return app._conversation_system_prompt(create_grant=create_grant)


def build_prompt_surface_snapshot() -> dict[str, Any]:
    """The current stable prompt surface, per conversation variant.

    ``LEO_HOME`` is pointed at an empty directory for the assembly so the
    operator's identity files (SOUL/USER/MEMORY) and config never leak into
    what is meant to be a code snapshot.
    """
    previous = os.environ.get("LEO_HOME")
    with tempfile.TemporaryDirectory(prefix="leo-prompt-surface-") as home:
        os.environ["LEO_HOME"] = home
        try:
            tools = _tool_catalogue()
            serialized_tools = json.dumps(
                tools, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            variants = {
                "interactive_proactive": dict(
                    proactive_mode="offer", create_grant=False, source="chat"
                ),
                "interactive_grant": dict(
                    proactive_mode="offer", create_grant=True, source="chat"
                ),
                "interactive_proactive_off": dict(
                    proactive_mode="off", create_grant=False, source="chat"
                ),
                "unattended_conversation": dict(
                    proactive_mode="offer", create_grant=False, source="scheduled"
                ),
            }
            surfaces: dict[str, Any] = {}
            for name, kwargs in variants.items():
                prompt = _surface_prompt(**kwargs)
                surfaces[name] = {
                    "prompt_chars": len(prompt),
                    "prompt_tokens_est": _estimate_tokens(len(prompt)),
                    "prompt_sha256": _digest(prompt),
                    "tool_count": len(tools),
                    "tool_chars": len(serialized_tools),
                    "tool_tokens_est": _estimate_tokens(len(serialized_tools)),
                    "tools_sha256": _digest(serialized_tools),
                }
            return {"platform": sys.platform, "surfaces": surfaces}
        finally:
            if previous is None:
                os.environ.pop("LEO_HOME", None)
            else:
                os.environ["LEO_HOME"] = previous


def load_committed_snapshot(path: Path = SNAPSHOT_PATH) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def snapshot_deltas(
    committed: dict[str, Any], current: dict[str, Any]
) -> list[str]:
    """Human-readable per-surface deltas; empty means no change.

    Tool-schema fields are only compared on the platform the snapshot was
    recorded on: some toolsets register only on macOS/Windows, so a Linux
    snapshot cannot judge a Mac catalogue. CI runs Linux, which is where
    the snapshot is recorded, so the check is enforced there in full.
    Prompt fields are platform-independent and always compared.
    """
    deltas: list[str] = []
    same_platform = committed.get("platform") == current.get("platform")
    committed_surfaces = committed.get("surfaces") or {}
    current_surfaces = current.get("surfaces") or {}
    for name in sorted(set(committed_surfaces) | set(current_surfaces)):
        before = committed_surfaces.get(name)
        after = current_surfaces.get(name)
        if before is None:
            deltas.append(f"{name}: new surface")
            continue
        if after is None:
            deltas.append(f"{name}: surface removed")
            continue
        fields = ["prompt_chars", "prompt_tokens_est", "prompt_sha256"]
        if same_platform:
            fields += ["tool_count", "tool_chars", "tool_tokens_est", "tools_sha256"]
        for field in fields:
            if before.get(field) == after.get(field):
                continue
            if field.endswith("_sha256"):
                deltas.append(f"{name}: {field} changed")
            else:
                delta = int(after.get(field) or 0) - int(before.get(field) or 0)
                deltas.append(
                    f"{name}: {field} {before.get(field)} -> {after.get(field)} "
                    f"({delta:+d})"
                )
    return deltas


__all__ = [
    "SNAPSHOT_PATH",
    "build_prompt_surface_snapshot",
    "load_committed_snapshot",
    "snapshot_deltas",
]

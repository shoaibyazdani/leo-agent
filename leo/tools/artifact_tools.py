"""Artifact Library tools: list and save the outputs the agent produces.

``artifact_list`` is a LOW-risk metadata read; ``artifact_save`` is a
MEDIUM-risk registration of an existing workspace file. Both resolve the real
:class:`~leo.artifacts.ArtifactService` from the executor context, so the same
allowed-root confinement, size cap and retention apply as on the HTTP surface -
a tool can never widen what a path may reach.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..artifacts import ArtifactService
from ..contracts import RiskLevel, ToolSpec
from .registry import ToolRegistry

_MAX_LIMIT = 200
_MAX_PATH_ARG = 4_096


def _schema(properties: dict[str, dict[str, Any]], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _service(ctx: Mapping[str, Any]) -> ArtifactService:
    settings = ctx.get("settings")
    if settings is None:
        raise RuntimeError("artifact tools require settings in the tool context")
    permissions = None
    services = ctx.get("services")
    if isinstance(services, Mapping):
        permissions = services.get("permissions")
    return ArtifactService(settings, permissions=permissions)


def _limit(value: Any, default: int = 50) -> int:
    raw = default if value is None else value
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("limit must be an integer")
    if not 1 <= raw <= _MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {_MAX_LIMIT}")
    return raw


def _offset(value: Any) -> int:
    raw = 0 if value is None else value
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("offset must be an integer")
    if not 0 <= raw <= 100_000:
        raise ValueError("offset must be between 0 and 100000")
    return raw


def _optional_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string when provided")
    return value.strip()


async def artifact_list(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """List registered artifacts, newest first, with optional filters."""
    service = _service(ctx)
    limit = _limit(args.get("limit"))
    offset = _offset(args.get("offset"))
    items = await service.list(
        conversation_id=_optional_str(args.get("conversation_id"), "conversation_id"),
        task_id=_optional_str(args.get("task_id"), "task_id"),
        retention=_optional_str(args.get("retention"), "retention"),
        limit=limit,
        offset=offset,
    )
    return {"artifacts": items, "count": len(items), "limit": limit, "offset": offset}


async def artifact_save(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Register an existing workspace file as a first-class artifact."""
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path must be a non-empty string")
    if len(path) > _MAX_PATH_ARG:
        raise ValueError("path is too long")
    origin = ctx.get("origin_context")
    origin = origin if isinstance(origin, Mapping) else {}
    conversation_id = args.get("conversation_id") or origin.get("conversation_id")
    service = _service(ctx)
    return await service.register(
        path.strip(),
        conversation_id=conversation_id,
        task_id=args.get("task_id"),
        tool_name="artifact_save",
        filename=args.get("filename"),
        mime=args.get("mime"),
        retention=args.get("retention"),
        metadata=args.get("metadata"),
        base_dir=ctx.get("workdir"),
    )


def register(registry: ToolRegistry, services: Any = None) -> list[str]:
    """Register the artifact tools and return the names added."""

    definitions: list[tuple[ToolSpec, Any]] = [
        (
            ToolSpec(
                name="artifact_list",
                description=(
                    "List the Artifact Library: generated outputs registered with "
                    "their id, filename, MIME type, size, preview kind and retention."
                ),
                category="artifacts",
                risk=RiskLevel.LOW,
                permissions=["artifact:read"],
                input_schema=_schema(
                    {
                        "conversation_id": {"type": "string", "minLength": 1},
                        "task_id": {"type": "string", "minLength": 1},
                        "retention": {"type": "string", "minLength": 1},
                        "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_LIMIT},
                        "offset": {"type": "integer", "minimum": 0, "maximum": 100_000},
                    },
                    [],
                ),
                resource_field="",  # metadata read, not a caller-supplied path
            ),
            artifact_list,
        ),
        (
            ToolSpec(
                name="artifact_save",
                description=(
                    "Register an existing workspace file the agent produced as an "
                    "Artifact Library record (path is confined to allowed roots). For a photo in desktop chat, "
                    "include ![description](/artifacts/ID/content) in your reply using the returned record ID."
                ),
                category="artifacts",
                risk=RiskLevel.MEDIUM,
                permissions=["artifact:write"],
                input_schema=_schema(
                    {
                        "path": {"type": "string", "minLength": 1, "maxLength": _MAX_PATH_ARG},
                        "filename": {"type": "string", "minLength": 1, "maxLength": 255},
                        "mime": {"type": "string", "minLength": 1, "maxLength": 200},
                        "retention": {"type": "string", "minLength": 1, "maxLength": 64},
                        "conversation_id": {"type": "string", "minLength": 1},
                        "task_id": {"type": "string", "minLength": 1},
                        "metadata": {"type": "object"},
                    },
                    ["path"],
                ),
                resource_field="path",
            ),
            artifact_save,
        ),
    ]
    registered: list[str] = []
    for spec, handler in definitions:
        try:
            registry.register(spec, handler)
        except ValueError:  # keep a caller's existing tool of the same name
            continue
        registered.append(spec.name)
    return registered


__all__ = ["register", "artifact_list", "artifact_save"]

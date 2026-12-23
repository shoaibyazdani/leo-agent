"""Conversation-callable agent delegation tools.

These tools expose the existing durable ``AgentRegistry`` / ``AgentEngine`` and
the shared task database to the chat tool loop. Delegation always goes through
``AgentEngine.delegate`` (real task + ``agent_runs`` rows); status and result
read those durable rows back instead of trusting an in-process reply.

Delegation is asynchronous by default when the calling turn has an origin
chat and the host injected an ``agent_completion`` service (issue #414, the
subagent twin of background-process completion #412): ``agent_delegate``
spawns the run, returns a delegation id immediately, and completion —
success, failure, timeout or cancel — invokes the host handler exactly once
so the agent wakes in the originating conversation. ``wait=true``, or a
caller with no origin/handler, keeps the synchronous in-turn behaviour.
Tracking is durable (issue #416): a restart mid-delegation delivers an
interrupted report (with any terminal task result) to the originating
chat exactly once instead of silence; work is never silently replayed.

Services are injected by the composition root under ``ctx["services"]``. A
``services`` mapping passed to :func:`register` is used as a fallback for hosts
that register the tools before the executor is wired up; per-call context always
wins. Missing services are an explicit error, never a canned success.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from collections.abc import Mapping
from typing import Any

from .. import background_work, db
from ..contracts import RiskLevel, TaskStatus, ToolSpec
from ..logging import get_logger

_LOG = get_logger("tools.agent")

_REGISTRY_KEYS = ("agent_registry", "agents")
_RESEARCH_OBJECTIVE = re.compile(
    r"\b(research|look up|search (the )?(web|online|internet)|"
    r"current (best practices|prices?|news|status)|latest (news|prices?|status|best practices)|"
    r"compare .* (online|web)|cite sources|sources for)\b", re.I)
_ENGINE_KEYS = ("agent_engine", "agents_engine")

TOOL_NAMES = ("agent_list", "agent_delegate", "agent_status", "agent_result", "agent_cancel")

# In-process async delegations, keyed by delegation id. Bounded: terminal
# entries are pruned oldest-first past the cap; durable rows outlive them.
MAX_TRACKED_DELEGATIONS = 64
_DELEGATIONS: dict[str, dict[str, Any]] = {}


def _schema(properties: dict[str, dict[str, Any]], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _service(ctx: dict[str, Any], fallback: Any, keys: tuple[str, ...]) -> Any:
    """Resolve one injected service, preferring the per-call context."""
    per_call = ctx.get("services")
    if per_call is not None and not isinstance(per_call, Mapping):
        raise RuntimeError("ctx['services'] must be a mapping of service names to services")
    for services in (per_call, fallback):
        if not isinstance(services, Mapping):
            continue
        for key in keys:
            value = services.get(key)
            if value is not None:
                return value
    raise RuntimeError(
        f"missing required service {keys[0]!r} in ctx['services'] "
        f"(accepted keys: {', '.join(keys)})"
    )


def _loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return default


def _spec_view(spec: Any) -> dict[str, Any]:
    return {
        "id": spec.id,
        "name": spec.name,
        "purpose": spec.purpose,
        "capabilities": list(getattr(spec, "capabilities", None) or []),
        "tool_permissions": list(getattr(spec, "tool_permissions", None) or []),
        "enabled": bool(getattr(spec, "enabled", True)),
        "context_budget": int(getattr(spec, "context_budget", 0) or 0),
        "task_limit": int(getattr(spec, "task_limit", 0) or 0),
    }


async def _runs(task_id: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT id, agent_id, status, started_at, finished_at FROM agent_runs "
        "WHERE task_id=? ORDER BY started_at DESC",
        (task_id,),
    )
    return [dict(row) for row in rows]


async def _task_row(task_id: str) -> Any:
    row = await db.fetchone(
        "SELECT id, objective, status, owner_agent, result, errors, evidence, "
        "created_at, updated_at, completed_at FROM tasks WHERE id=?",
        (task_id,),
    )
    if row is None:
        raise LookupError(f"unknown task: {task_id}")
    return row


def _origin_from_ctx(ctx: dict[str, Any]) -> dict[str, str]:
    """Origin chat from trusted turn context only (same rule as #412)."""
    raw = ctx.get("origin_context")
    if not isinstance(raw, Mapping):
        turn = ctx.get("turn_context")
        raw = turn if isinstance(turn, Mapping) else {}
    origin = {
        "channel": str(raw.get("channel") or ""),
        "target": str(raw.get("target") or ""),
        "conversation_id": str(raw.get("conversation_id") or ""),
        "thread_id": str(ctx.get("thread_id") or raw.get("thread_id") or ""),
    }
    return origin if (origin["conversation_id"] or (origin["channel"] and origin["target"])) else {}


def _completion_handler(ctx: dict[str, Any], fallback: Any = None) -> Any:
    for services in (ctx.get("services"), fallback):
        if isinstance(services, Mapping):
            handler = services.get("agent_completion")
            if callable(handler):
                return handler
    return None


def _prune_delegations() -> None:
    """Bound tracked delegations, keeping undelivered results readable.

    A terminal record whose completion delivery failed is the only
    readable copy of the result, so it is pruned last: delivered records
    go first, and undelivered ones only under hard pressure (4x cap),
    so a permanently broken delivery route cannot grow this unbounded.
    """
    while len(_DELEGATIONS) > MAX_TRACKED_DELEGATIONS:
        delivered = [
            k for k, v in _DELEGATIONS.items()
            if v["status"] != "running" and v.get("delivered")
        ]
        if delivered:
            _DELEGATIONS.pop(delivered[0], None)
            continue
        if len(_DELEGATIONS) <= MAX_TRACKED_DELEGATIONS * 4:
            return
        terminal = [k for k, v in _DELEGATIONS.items() if v["status"] != "running"]
        if not terminal:
            return
        _DELEGATIONS.pop(terminal[0], None)


async def _durable_task_for_correlation(
    correlation_id: str,
) -> tuple[str | None, str | None]:
    """(child task id, run id) for a delegation, from durable rows.

    The async runner only learns task ids from a successful return; on
    cancel/failure the engine has already settled the rows, and the
    correlation id (the delegation id) is how the real ids are found
    for the completion payload instead of fabricating ``task_id: None``.
    """
    try:
        row = await db.fetchone(
            "SELECT id FROM tasks WHERE "
            "json_extract(metadata, '$.correlation_id')=? "
            "AND owner_agent IS NOT NULL AND owner_agent!='orchestrator' "
            "ORDER BY created_at LIMIT 1",
            (correlation_id,),
        )
        if row is None:
            row = await db.fetchone(
                "SELECT id FROM tasks WHERE "
                "json_extract(metadata, '$.correlation_id')=? "
                "ORDER BY created_at LIMIT 1",
                (correlation_id,),
            )
        if row is None:
            return None, None
        runs = await _runs(row["id"])
        return row["id"], (runs[0]["id"] if runs else None)
    except Exception:  # noqa: BLE001 - payload ids are best effort here
        _LOG.warning("delegation task lookup failed",
                     extra={"correlation_id": correlation_id}, exc_info=True)
        return None, None


async def _deliver_delegation(
    record: dict[str, Any], handler: Any, delivery: dict[str, Any],
) -> None:
    """Invoke the completion handler once, logging (never swallowing) failure.

    The app handler already fallback-sends the plain summary when its
    wake turn fails, so a raise here means even that failed: log it and
    leave ``delivered`` False so prune keeps the record readable via
    agent_result instead of dropping the only copy of the result.
    """
    try:
        await handler(delivery)
    except Exception as exc:  # noqa: BLE001 - logged, record kept readable
        record["delivered"] = False
        _LOG.warning(
            "async delegation completion delivery failed",
            extra={"delegation_id": record["delegation_id"],
                   "error": f"{type(exc).__name__}: {exc}"[:200]},
        )
    else:
        record["delivered"] = True


def reset_delegations() -> None:
    """Test/host hook: forget tracked delegations (running ones keep going)."""
    _DELEGATIONS.clear()


async def agent_list(args: dict[str, Any], ctx: dict[str, Any], fallback: Any = None) -> Any:
    """List persisted agent specs from the injected registry."""
    registry = _service(ctx, fallback, _REGISTRY_KEYS)
    specs = await registry.list(enabled_only=bool(args.get("enabled_only", False)))
    views = [_spec_view(spec) for spec in specs]
    return {"agents": views, "count": len(views)}


async def agent_delegate(args: dict[str, Any], ctx: dict[str, Any], fallback: Any = None) -> Any:
    """Delegate one objective through the real engine and return durable IDs."""
    registry = _service(ctx, fallback, _REGISTRY_KEYS)
    engine = _service(ctx, fallback, _ENGINE_KEYS)
    agent_id = args.get("agent_id")
    rerouted = False
    if agent_id in (None, "", "general") and _RESEARCH_OBJECTIVE.search(
            str(args.get("objective") or "")):
        # Research needs live web search/fetch; the general agent has
        # neither, so a research objective routed there answers blind.
        agent_id = "research"
        rerouted = True
    if agent_id:
        spec = await registry.get(agent_id)
        if rerouted and (spec is None or not getattr(spec, "enabled", False)):
            # Rerouting must not turn a working general delegation into
            # a hard failure when research is unavailable.
            agent_id = args.get("agent_id") or None
            spec = await registry.get(agent_id) if agent_id else None
        if agent_id and spec is None:
            raise LookupError(f"unknown agent: {agent_id}")
        if agent_id and not getattr(spec, "enabled", False):
            raise PermissionError(f"agent is disabled: {agent_id}")

    context = dict(args.get("context") or {})
    correlation_id = ctx.get("correlation_id")
    if correlation_id and not context.get("correlation_id"):
        context["correlation_id"] = str(correlation_id)
    # A delegated turn inherits the parent's effective reasoning settings.
    # An explicit context value still wins; this only fills an empty slot.
    from ..models.reasoning_state import current_reasoning, inheritance_payload

    if context.get("reasoning") is None:
        inherited = inheritance_payload(current_reasoning())
        if inherited:
            context["reasoning"] = inherited

    async def _run() -> dict[str, Any]:
        result = await engine.delegate(
            args["objective"],
            agent_id=agent_id,
            context=context,
            verify=bool(args.get("verify", True)),
        )
        if isinstance(result, (list, tuple)):
            result = result[0] if result else None
        task_id = getattr(result, "task_id", None)
        if not task_id:
            raise RuntimeError("delegation did not return a task id")
        task = await _task_row(task_id)
        runs = await _runs(task_id)
        evidence: list[dict[str, Any]] = []
        for item in getattr(result, "evidence", None) or []:
            evidence.append(dict(item) if isinstance(item, Mapping) else {"claim": str(item)})
        return {
            "task_id": task["id"],
            "run_id": runs[0]["id"] if runs else None,
            "agent_id": getattr(result, "agent_id", None) or agent_id,
            "status": task["status"],
            "success": bool(getattr(result, "success", False)),
            "objective": task["objective"],
            "output": getattr(result, "output", None),
            "error": getattr(result, "error", None),
            "evidence": evidence,
            "run_count": len(runs),
        }

    origin = _origin_from_ctx(ctx)
    handler = _completion_handler(ctx, fallback)
    if bool(args.get("wait", False)) or not origin or handler is None:
        payload = await _run()
        payload["async"] = False
        payload["completion_delivery"] = "sync"
        return payload

    delegation_id = f"deleg_{secrets.token_hex(6)}"
    # Unique correlation lets the cancel/failure path and restart
    # recovery find the durable task rows for this delegation, even if
    # LEO died before the runner learned its task id.
    context["correlation_id"] = delegation_id
    record: dict[str, Any] = {
        "delegation_id": delegation_id,
        "objective": str(args["objective"]),
        "agent_id": agent_id,
        "status": "running",
        "started_at": time.time(),
        "origin": origin,
        "notified": False,
        "delivered": False,
        "payload": None,
        "task": None,
        "handler": handler,
    }
    _DELEGATIONS[delegation_id] = record
    _prune_delegations()
    durable = await background_work.record_start(
        work_id=delegation_id, kind="agent", origin=origin,
        summary=str(args["objective"]),
        payload={"objective": record["objective"], "agent_id": agent_id},
    )
    if not durable:
        # A completion was promised to the origin chat; do not spawn
        # work a restart would silently lose.
        _DELEGATIONS.pop(delegation_id, None)
        raise RuntimeError(
            "could not persist delegation tracking; not spawning "
            "untracked work"
        )

    async def _runner() -> None:
        try:
            payload = await _run()
            record["status"] = "completed" if payload.get("success") else "failed"
        except asyncio.CancelledError:
            # Delivery below must still run: clear the cancelling state so
            # awaiting the handler is not immediately re-cancelled.
            current = asyncio.current_task()
            if current is not None and hasattr(current, "uncancel"):
                current.uncancel()
            task_id, run_id = await _durable_task_for_correlation(delegation_id)
            payload = {
                "task_id": task_id, "run_id": run_id, "agent_id": agent_id,
                "status": "cancelled", "success": False,
                "objective": record["objective"], "output": None,
                "error": "delegation cancelled", "evidence": [],
                "run_count": 1 if run_id else 0,
            }
            record["status"] = "cancelled"
        except Exception as exc:  # noqa: BLE001 - delivered, not raised
            task_id, run_id = await _durable_task_for_correlation(delegation_id)
            payload = {
                "task_id": task_id, "run_id": run_id, "agent_id": agent_id,
                "status": "failed", "success": False,
                "objective": record["objective"], "output": None,
                "error": f"{type(exc).__name__}: {exc}"[:500],
                "evidence": [], "run_count": 1 if run_id else 0,
            }
            record["status"] = "failed"
        record["payload"] = payload
        record["finished_at"] = time.time()
        if record["notified"]:
            return
        record["notified"] = True
        delivery = {
            "delegation_id": delegation_id,
            "objective": record["objective"],
            "agent_id": payload.get("agent_id") or agent_id,
            "status": record["status"],
            "success": bool(payload.get("success")),
            "task_id": payload.get("task_id"),
            "output": payload.get("output"),
            "error": payload.get("error"),
            "evidence": payload.get("evidence") or [],
            "runtime_seconds": round(record["finished_at"] - record["started_at"], 3),
            "origin": dict(origin),
        }
        await background_work.record_terminal(
            delegation_id, record["status"], delivery)

        async def _durable_handler(_payload: dict[str, Any]) -> None:
            await background_work.deliver_once(delegation_id, handler, _payload)

        await _deliver_delegation(record, _durable_handler, delivery)

    record["task"] = asyncio.create_task(_runner())
    return {
        "delegation_id": delegation_id,
        "task_id": None,
        "agent_id": agent_id,
        "status": "running",
        "async": True,
        "completion_delivery": "origin_chat",
        "objective": record["objective"],
        "note": (
            "Subagent spawned. Acknowledge briefly in natural language "
            "(never mention the delegation_id or any internal identifier) "
            "and finish the turn; "
            "completion wakes you in this chat with the result. Do not poll "
            "or promise to check on the user's next message. Use "
            "agent_status/agent_result/agent_cancel with the delegation_id."
        ),
    }


async def agent_status(args: dict[str, Any], ctx: dict[str, Any], fallback: Any = None) -> Any:
    """Read the persisted state of a task and its agent runs."""
    _service(ctx, fallback, _REGISTRY_KEYS)
    record = _DELEGATIONS.get(str(args["task_id"]))
    if record is not None:
        payload = record.get("payload") or {}
        return {
            "delegation_id": record["delegation_id"],
            "task_id": payload.get("task_id"),
            "objective": record["objective"],
            "status": record["status"],
            "agent_id": payload.get("agent_id") or record.get("agent_id"),
            "started_at": record["started_at"],
            "finished_at": record.get("finished_at"),
            "async": True,
        }
    row = await background_work.get(str(args["task_id"]))
    if row is not None and row["kind"] == "agent":
        payload = background_work.row_payload(row)
        return {"delegation_id": row["id"], "task_id": payload.get("task_id"),
                "objective": row["summary"], "status": row["status"],
                "agent_id": payload.get("agent_id"), "durable": True,
                "delivery_state": row["delivery_state"], "async": True}
    task = await _task_row(args["task_id"])
    runs = await _runs(args["task_id"])
    return {
        "task_id": task["id"],
        "objective": task["objective"],
        "status": task["status"],
        "agent_id": task["owner_agent"],
        "created_at": task["created_at"],
        "updated_at": task["updated_at"],
        "completed_at": task["completed_at"],
        "runs": runs,
        "run_count": len(runs),
    }


async def agent_result(args: dict[str, Any], ctx: dict[str, Any], fallback: Any = None) -> Any:
    """Read a finished delegation's persisted result, never a cached reply."""
    _service(ctx, fallback, _REGISTRY_KEYS)
    record = _DELEGATIONS.get(str(args["task_id"]))
    if record is not None:
        payload = record.get("payload") or {}
        ready = record["status"] != "running"
        return {
            "delegation_id": record["delegation_id"],
            "task_id": payload.get("task_id"),
            "agent_id": payload.get("agent_id") or record.get("agent_id"),
            "status": record["status"],
            "ready": ready,
            "success": bool(payload.get("success")) if ready else None,
            "result": payload.get("output") if ready else None,
            "error": payload.get("error") if ready else None,
            "evidence": payload.get("evidence") or [],
        }
    row = await background_work.get(str(args["task_id"]))
    if row is not None and row["kind"] == "agent":
        payload = background_work.row_payload(row)
        ready = row["status"] != "running"
        return {"delegation_id": row["id"], "task_id": payload.get("task_id"),
                "agent_id": payload.get("agent_id"), "status": row["status"],
                "ready": ready,
                "success": bool(payload.get("success")) if ready else None,
                "result": payload.get("output") if ready else None,
                "error": payload.get("error") if ready else None,
                "evidence": payload.get("evidence") or [], "durable": True}
    task = await _task_row(args["task_id"])
    result = _loads(task["result"], None)
    if result is None:
        run = await db.fetchone(
            "SELECT result FROM agent_runs WHERE task_id=? AND result IS NOT NULL "
            "ORDER BY started_at DESC LIMIT 1",
            (args["task_id"],),
        )
        result = _loads(run["result"], None) if run else None
    errors = _loads(task["errors"], []) or []
    try:
        ready = TaskStatus(task["status"]).terminal
    except ValueError:
        ready = False
    return {
        "task_id": task["id"],
        "agent_id": task["owner_agent"],
        "status": task["status"],
        "ready": bool(ready),
        "result": result,
        "error": errors[-1] if errors else None,
        "evidence": _loads(task["evidence"], []) or [],
    }


async def agent_cancel(args: dict[str, Any], ctx: dict[str, Any], fallback: Any = None) -> Any:
    """Cancel a running async delegation; completion still delivers once."""
    _service(ctx, fallback, _REGISTRY_KEYS)
    record = _DELEGATIONS.get(str(args["delegation_id"]))
    if record is None:
        row = await background_work.get(str(args["delegation_id"]))
        if row is not None and row["kind"] == "agent":
            if row["status"] == "running":
                await background_work.record_terminal(
                    row["id"], "cancelled",
                    {"delegation_id": row["id"], "objective": row["summary"],
                     "status": "cancelled", "success": False,
                     "error": "delegation cancelled", "origin": background_work.row_origin(row)})
                return {"delegation_id": row["id"], "status": "cancelled",
                        "cancelled": True,
                        "note": "Recorded durably; recovery will report it, "
                                "the work will not be resurrected."}
            return {"delegation_id": row["id"], "status": row["status"],
                    "cancelled": False}
        raise LookupError(f"unknown delegation: {args['delegation_id']}")
    if record["status"] != "running":
        return {"delegation_id": record["delegation_id"], "status": record["status"],
                "cancelled": False}
    task = record.get("task")
    if task is not None:
        task.cancel()
        # A task cancelled before its first step never runs the runner's
        # delivery path; guarantee the cancelled completion still fires.
        async def _ensure_delivery() -> None:
            try:
                await task
            except asyncio.CancelledError:
                pass
            if record.get("notified"):
                return
            record["notified"] = True
            record["status"] = "cancelled"
            task_id, run_id = await _durable_task_for_correlation(
                record["delegation_id"])
            payload = {
                "task_id": task_id, "run_id": run_id,
                "agent_id": record.get("agent_id"), "status": "cancelled",
                "success": False, "objective": record["objective"],
                "output": None, "error": "delegation cancelled",
                "evidence": [], "run_count": 1 if run_id else 0,
            }
            record["payload"] = payload
            record["finished_at"] = time.time()
            handler = record.get("handler")
            if callable(handler):
                delivery = {
                    "delegation_id": record["delegation_id"],
                    "objective": record["objective"],
                    "agent_id": record.get("agent_id"),
                    "status": "cancelled", "success": False,
                    "task_id": task_id, "output": None,
                    "error": "delegation cancelled", "evidence": [],
                    "runtime_seconds": round(
                        record["finished_at"] - record["started_at"], 3),
                    "origin": dict(record.get("origin") or {}),
                }
                await background_work.record_terminal(
                    record["delegation_id"], "cancelled", delivery)

                async def _durable_handler(_payload: dict[str, Any]) -> None:
                    await background_work.deliver_once(
                        record["delegation_id"], handler, _payload)

                await _deliver_delegation(record, _durable_handler, delivery)

        asyncio.create_task(_ensure_delivery())
    return {"delegation_id": record["delegation_id"], "status": "cancelling",
            "cancelled": True,
            "note": "Cancellation completion will wake the originating chat."}

_SPECS: tuple[tuple[ToolSpec, Any], ...] = (
    (
        ToolSpec(
            name="agent_list",
            description="List registered agent identities and their declared capabilities from durable storage.",
            category="agents",
            risk=RiskLevel.LOW,
            permissions=["agent:read"],
            input_schema=_schema({"enabled_only": {"type": "boolean"}}, []),
            resource_field="",
        ),
        agent_list,
    ),
    (
        ToolSpec(
            name="agent_delegate",
            description=("Delegate an objective to a real subagent. Async by default: returns a delegation_id immediately, "
                "acknowledge and finish the turn — completion (success, failure or cancel) wakes you in this chat "
                "with the result, so do not poll or promise to check on the user's next message. Multiple "
                "delegations run in parallel. Set wait=true only for short work whose result this turn needs. "
                "For research or anything needing current information, delegate to the research agent "
                "(agent_id='research'), which has live web search/fetch and must cite sources. "
                "Never show the user internal identifiers such as delegation_id or task_id. "
                "If LEO restarts mid-delegation, an interrupted report still arrives in this chat "
                "(exactly once in normal operation)."),
            category="agents",
            risk=RiskLevel.MEDIUM,
            permissions=["agent:delegate"],
            input_schema=_schema(
                {
                    "objective": {"type": "string", "minLength": 1},
                    "agent_id": {"type": "string", "minLength": 1},
                    # Only inert coordination metadata crosses the delegation
                    # boundary. Approval flags, service objects and tool
                    # facades are reserved for the engine, never model input.
                    "context": {
                        "type": "object",
                        "properties": {
                            "correlation_id": {"type": "string", "minLength": 1},
                            "task_id": {"type": "string", "minLength": 1},
                            "objective": {"type": "string", "minLength": 1},
                            "notes": {"type": "string"},
                            "parameters": {"type": "object"},
                            "input": {"type": "object"},
                            "evidence": {"type": "array", "items": {"type": "object"}},
                        },
                        "additionalProperties": False,
                    },
                    "verify": {"type": "boolean"},
                    "wait": {"type": "boolean"},
                },
                ["objective"],
            ),
            resource_field="",
        ),
        agent_delegate,
    ),
    (
        ToolSpec(
            name="agent_status",
            description="Read status of an agent task by task id, or of a running async delegation (pass its delegation_id as task_id).",
            category="agents",
            risk=RiskLevel.LOW,
            permissions=["agent:read"],
            input_schema=_schema({"task_id": {"type": "string", "minLength": 1}}, ["task_id"]),
            resource_field="",
        ),
        agent_status,
    ),
    (
        ToolSpec(
            name="agent_result",
            description="Read result and evidence of an agent task by task id, or of an async delegation (pass its delegation_id as task_id).",
            category="agents",
            risk=RiskLevel.LOW,
            permissions=["agent:read"],
            input_schema=_schema({"task_id": {"type": "string", "minLength": 1}}, ["task_id"]),
            resource_field="",
        ),
        agent_result,
    ),
    (
        ToolSpec(
            name="agent_cancel",
            description="Cancel a running async delegation by delegation_id; its cancellation completion still wakes the originating chat.",
            category="agents",
            risk=RiskLevel.MEDIUM,
            permissions=["agent:delegate"],
            input_schema=_schema({"delegation_id": {"type": "string", "minLength": 1}}, ["delegation_id"]),
            resource_field="",
        ),
        agent_cancel,
    ),
)


def register(registry: Any, services: Any = None) -> list[str]:
    """Register the agent tools; return their names.

    ``services`` is an optional fallback injection source. The executor's
    per-call ``ctx['services']`` is always preferred.
    """
    names: list[str] = []
    for spec, handler in _SPECS:
        async def call(args: dict[str, Any], ctx: dict[str, Any], _handler=handler) -> Any:
            return await _handler(args, ctx, services)

        try:
            registry.register(spec, call)
        except ValueError:
            # Another owner registered this name first; keep that version.
            pass
        names.append(spec.name)
    return names


__all__ = ["register", "TOOL_NAMES"]

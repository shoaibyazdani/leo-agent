"""One consistent task receipt: outcome, evidence, time, usage, open actions.

The receipt is a *projection*, never a second source of truth. Every field is
read from rows the rest of LEO already writes:

* ``tasks`` -- status, objective, evidence, result, errors, timestamps,
  delivery receipts and the task's own metadata;
* ``model_usage`` -- token/cost/latency totals keyed by ``task_id``;
* ``approvals`` -- pending approvals that name this task or its conversation;
* ``memory_items`` + ``memory_versions`` -- authorized attribution for memory
  ids that already appear in the task record (through
  :class:`leo.memory.provenance.ProvenanceResolver`, which mirrors recall's
  authorization exactly).

Nothing here writes a row, starts a run or claims a success the store does not
support. Usage that the provider never reported is rendered as ``unknown``,
not as zero. A memory reference is rendered only after provenance authorizes
it for this task's conversation; an unavailable memory keeps its id and
status but no metadata.

The result is transport-neutral: :func:`build_task_receipt` returns one JSON
object (schema ``leo.task-receipt.v1``) that Telegram/CLI render as text with
:func:`render_task_receipt`, and the web can consume unchanged.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ..contracts import TaskStatus
from ..logging import get_logger
from ..memory.secrets import redact_secrets
from ..models.output_guard import extract_tool_markup, strip_internal_markers

_LOG = get_logger("tasks.receipt")

SCHEMA = "leo.task-receipt.v1"

# Every bound is a delivery budget, not a data limit: the durable rows keep
# everything, the receipt is what fits in one readable message.
MAX_TEXT_CHARS = 3500
MAX_EVIDENCE = 6
MAX_UNRESOLVED = 8
MAX_MEMORY_REFS = 8
MAX_USAGE_ROWS = 500
MAX_FIELD_CHARS = 200
MAX_WALK_NODES = 400
MAX_WALK_STRINGS = 120
MAX_WALK_DEPTH = 6

_TERMINAL = frozenset({"completed", "failed", "cancelled"})
_MEMORY_ID = re.compile(r"\bmem_[0-9a-f]{32}\b")
_SUMMARY_KEYS = (
    "claim", "detail", "summary", "output", "content", "result", "message",
    "test", "check", "path", "artifact", "file",
)
_RESULT_KEYS = ("summary", "content", "answer", "output", "result", "message", "reminder")
_ERROR_KEYS = ("error", "message", "detail", "reason")
# Approval metadata is written by different call sites. Task-scoping ids win
# whenever they exist; conversation ids are only a fallback for approvals that
# carry no task scope at all (otherwise a sibling task's approval would leak
# into this receipt and flip its outcome to "awaiting approval").
_APPROVAL_TASK_KEYS = ("task_id", "root_task_id", "parent_task_id", "run_id", "schedule_id")
_APPROVAL_CHAT_KEYS = ("conversation_id", "origin_conversation_id")


# ---------------------------------------------------------------------------
# small readers
# ---------------------------------------------------------------------------


def _value(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _status_value(task: Any) -> str:
    status = _value(task, "status", "")
    return str(getattr(status, "value", status) or "")


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _parse_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds") if moment is not None else None


def _duration_text(seconds: float) -> str:
    value = max(0.0, float(seconds))
    if value < 60:
        text = f"{value:.1f}".rstrip("0").rstrip(".")
        return f"{text or '0'}s"
    total = int(round(value))
    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m {sec}s" if sec else f"{minutes}m"


def _clean_text(value: Any, limit: int = MAX_FIELD_CHARS) -> str:
    """One bounded, redacted, markup-free line from an untrusted field.

    Tool markup is removed through the same guard the answer path uses, so a
    receipt can never show ``<invoke>``/DSML syntax. Non-string containers are
    dropped instead of serialized: a receipt renders named fields, never a
    raw payload.
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)[:limit]
    if not isinstance(value, str):
        return ""
    text = extract_tool_markup(value).text
    text = strip_internal_markers(text)
    text = redact_secrets(text)
    text = " ".join(text.split())
    return text[:limit].rstrip()


def _first_text(
    mapping: Mapping[str, Any], keys: Iterable[str], limit: int = MAX_FIELD_CHARS
) -> str:
    for key in keys:
        text = _clean_text(mapping.get(key), limit)
        if text:
            return text
    return ""


# ---------------------------------------------------------------------------
# outcome
# ---------------------------------------------------------------------------


def _error_text(errors: Any) -> str:
    items = _as_list(errors)
    for item in reversed(items):
        if isinstance(item, str):
            text = _clean_text(item, 240)
        elif isinstance(item, Mapping):
            text = _first_text(item, _ERROR_KEYS, 240)
        else:
            text = ""
        if text:
            return text
    return ""


def _result_text(result: Any) -> str:
    if isinstance(result, str):
        return _clean_text(result, 240)
    if isinstance(result, Mapping):
        for key in _RESULT_KEYS:
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return _clean_text(value, 240)
            if isinstance(value, Mapping):
                nested = _result_text(value)
                if nested:
                    return nested
    return ""


def _outcome(
    task: Any,
    approvals: Sequence[Mapping[str, Any]],
    verified_evidence: bool,
) -> dict[str, Any]:
    status = _status_value(task)
    try:
        terminal = TaskStatus(status).terminal
    except ValueError:
        terminal = status in _TERMINAL
    verified = status == "completed" and verified_evidence
    if status == "completed":
        kind = "success" if verified else "unverified"
        label = "Success" if verified else "Completed without evidence"
    elif status == "cancelled":
        kind, label = "cancellation", "Cancellation"
    elif status == "failed":
        kind, label = "failure", "Failure"
    elif approvals:
        kind, label = "awaiting_approval", "Awaiting approval"
    elif status in ("waiting", "blocked"):
        kind, label = "waiting", "Waiting"
    else:
        kind, label = "in_progress", "In progress"

    if status == "completed":
        detail = _result_text(_value(task, "result"))
    elif status == "failed":
        detail = _error_text(_value(task, "errors"))
    elif status == "cancelled":
        detail = _error_text(_value(task, "errors"))
    elif approvals:
        detail = "a pending approval must be resolved before this task can continue"
    else:
        metadata = _json_object(_value(task, "metadata"))
        detail = _clean_text(
            metadata.get("blocked_reason")
            or metadata.get("recovery_reason")
            or metadata.get("last_error"),
            240,
        )
    return {
        "status": status or "unknown",
        "label": label,
        "kind": kind,
        "terminal": bool(terminal),
        "verified": bool(verified),
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# elapsed
# ---------------------------------------------------------------------------


def _terminal_time(task: Any) -> datetime | None:
    """When the last recorded step happened, for terminals without a stamp."""
    for entry in reversed(_as_list(_value(task, "history"))):
        if isinstance(entry, Mapping):
            moment = _parse_time(entry.get("at"))
            if moment is not None:
                return moment
    return None


def _elapsed(task: Any, now: datetime) -> dict[str, Any]:
    started = _parse_time(_value(task, "created_at"))
    finished = _parse_time(_value(task, "completed_at"))
    status = _status_value(task)
    terminal = status in _TERMINAL
    if finished is None and terminal:
        # failed tasks do not stamp completed_at: the last history entry is
        # the terminal write; updated_at is only the fallback (delivery
        # bookkeeping can touch it after the task itself ended).
        finished = _terminal_time(task) or _parse_time(_value(task, "updated_at"))
    opened = not terminal
    if opened:
        finished = now
    if started is None or finished is None:
        return {
            "known": False,
            "open": opened,
            "seconds": None,
            "text": "unknown",
            "started_at": _iso(started),
            "finished_at": _iso(finished),
        }
    seconds = max(0.0, (finished - started).total_seconds())
    return {
        "known": True,
        "open": opened,
        "seconds": round(seconds, 1),
        "text": _duration_text(seconds),
        "started_at": _iso(started),
        "finished_at": _iso(finished),
    }


# ---------------------------------------------------------------------------
# usage
# ---------------------------------------------------------------------------


def _usage(
    rows: Sequence[Mapping[str, Any]], *, truncated: bool = False
) -> dict[str, Any]:
    calls = len(rows)
    shown_calls = f"{calls}+" if truncated else str(calls)
    input_tokens = sum(_int(row.get("input_tokens")) for row in rows)
    output_tokens = sum(_int(row.get("output_tokens")) for row in rows)
    cost = sum(_float(row.get("cost")) for row in rows)
    latency_ms = sum(_float(row.get("latency_ms")) for row in rows)
    providers = sorted({str(row.get("provider") or "") for row in rows if row.get("provider")})
    models = sorted({str(row.get("model") or "") for row in rows if row.get("model")})
    total = input_tokens + output_tokens
    # A row with no token counts is not evidence of zero usage: the provider
    # simply did not report. Only real counts make the usage known.
    known = calls > 0 and total > 0
    if not known:
        reason = (
            "no model usage recorded"
            if calls == 0
            else f"{shown_calls} call(s) recorded without token counts"
        )
        text = f"unknown ({reason})"
    else:
        parts = [f"{total:,} tokens ({input_tokens:,} in · {output_tokens:,} out)"]
        if cost > 0:
            parts.append(f"${cost:.4f}")
        if latency_ms > 0:
            parts.append(f"{_duration_text(latency_ms / 1000)} model time")
        parts.append(f"{shown_calls} call(s)")
        text = " · ".join(parts)
    return {
        "known": bool(known),
        "truncated": bool(truncated),
        "model_calls": calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total,
        "cost": round(cost, 6),
        "latency_ms": round(latency_ms, 1),
        "providers": providers,
        "models": models,
        "text": text,
    }


# ---------------------------------------------------------------------------
# evidence
# ---------------------------------------------------------------------------


def _evidence_item(item: Any) -> dict[str, str]:
    if not isinstance(item, Mapping):
        return {"source": "", "kind": "", "summary": _clean_text(item)}
    source = _first_text(item, ("source", "tool", "provider", "agent"), 80)
    kind = _first_text(item, ("kind", "type", "category"), 40)
    summary = _first_text(item, _SUMMARY_KEYS)
    if not summary:
        # Never dump the payload: name what is known instead.
        known = [
            f"{key} {_clean_text(item.get(key), 60)}"
            for key in ("id", "name", "status")
            if _clean_text(item.get(key), 60)
        ]
        summary = ", ".join(known) or "recorded"
    return {"source": source, "kind": kind, "summary": summary}


def _evidence_substantive(item: Any) -> bool:
    """A completion claim needs evidence that names something, not a stub."""
    if not isinstance(item, Mapping):
        return bool(_clean_text(item))
    if _first_text(item, _SUMMARY_KEYS):
        return True
    return any(
        item.get(key) not in (None, "", [], {}, (), False, 0)
        for key in ("source", "kind", "type", "path", "artifact", "id", "name", "test", "check")
    )


# ---------------------------------------------------------------------------
# unresolved actions
# ---------------------------------------------------------------------------


def _approval_scope(metadata: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """Split approval ids into (task-scoped, conversation-scoped).

    Tool calls from a durable task record ``task:<id>``; chat turns record
    ``correlation:<conversation>``. A bare id stays in the task set because a
    task id is the stronger claim; it can still match when it names this task.
    """
    task_values: set[str] = set()
    chat_values: set[str] = set()
    for key in _APPROVAL_TASK_KEYS:
        raw = str(metadata.get(key) or "").strip()
        if not raw:
            continue
        if raw.startswith("correlation:"):
            chat_values.add(raw.split(":", 1)[1])
        elif raw.startswith("task:"):
            task_values.add(raw.split(":", 1)[1])
        else:
            task_values.add(raw)
    for key in _APPROVAL_CHAT_KEYS:
        raw = str(metadata.get(key) or "").strip()
        if raw:
            chat_values.add(raw)
    return task_values, chat_values


def _approval_matches(
    approval: Any,
    task_ids: set[str],
    conversation_id: str | None,
) -> bool:
    if not task_ids and not conversation_id:
        return False
    metadata = _json_object(_value(approval, "metadata"))
    resource = str(_value(approval, "resource") or "")
    if resource and resource in task_ids:
        return True
    task_values, chat_values = _approval_scope(metadata)
    if task_values:
        # A task-scoping id is authoritative: matching the chat is not enough.
        return bool(task_values & task_ids)
    if chat_values:
        return bool(conversation_id) and conversation_id in chat_values
    return False


def _approval_entry(approval: Any) -> dict[str, str]:
    action = _clean_text(_value(approval, "action"), 80) or "approval"
    risk = _clean_text(_value(approval, "risk"), 20)
    reason = _clean_text(_value(approval, "reason"), 120)
    parts = [action]
    if risk:
        parts.append(f"{risk} risk")
    if reason:
        parts.append(reason)
    return {
        "kind": "approval",
        "ref": _clean_text(_value(approval, "id"), 80),
        "summary": " · ".join(parts),
    }


def _unresolved(
    task: Any,
    approvals: Sequence[Any],
) -> tuple[list[dict[str, str]], int]:
    metadata = _json_object(_value(task, "metadata"))
    status = _status_value(task)
    entries: list[dict[str, str]] = []

    for approval in sorted(approvals, key=lambda row: str(_value(row, "id") or "")):
        entries.append(_approval_entry(approval))

    pending = sorted({
        _clean_text(name, 80)
        for name in _as_list(metadata.get("tool_calls_pending"))
        if _clean_text(name, 80)
    })
    for name in pending:
        entries.append({
            "kind": "tool_call",
            "ref": name,
            "summary": f"{name} did not run (approval or round cap)",
        })

    receipts = metadata.get("task.delivery")
    if isinstance(receipts, Mapping):
        for key in sorted(receipts):
            receipt = receipts[key]
            if not isinstance(receipt, Mapping):
                continue
            delivery_status = str(receipt.get("status") or "")
            if delivery_status not in ("failed", "nowhere"):
                continue
            platform = str(key).split(":", 1)[0] or "target"
            detail = _clean_text(receipt.get("detail"), 120)
            summary = f"delivery to {platform} {delivery_status}"
            if detail:
                summary += f": {detail}"
            entries.append({"kind": "delivery", "ref": platform, "summary": summary})

    if status not in _TERMINAL:
        for key, kind in (
            ("blocked_reason", "decision"),
            ("recovery_reason", "decision"),
            ("last_error", "error"),
        ):
            text = _clean_text(metadata.get(key), 160)
            if text:
                entries.append({"kind": kind, "ref": key, "summary": text})
    return entries[:MAX_UNRESOLVED], len(entries)


# ---------------------------------------------------------------------------
# memory references
# ---------------------------------------------------------------------------


def _memory_ids_in(value: Any) -> list[str]:
    """Exact memory ids already present in one record, bounded and deduped."""
    found: list[str] = []
    seen: set[str] = set()
    nodes = 0
    strings = 0

    def visit(item: Any, depth: int) -> None:
        nonlocal nodes, strings
        if len(found) >= MAX_MEMORY_REFS or nodes >= MAX_WALK_NODES:
            return
        if depth > MAX_WALK_DEPTH:
            return
        nodes += 1
        if isinstance(item, str):
            strings += 1
            if strings > MAX_WALK_STRINGS:
                return
            for match in _MEMORY_ID.findall(item[:4000]):
                if match not in seen:
                    seen.add(match)
                    found.append(match)
            return
        if isinstance(item, Mapping):
            for entry in list(item.values())[:50]:
                visit(entry, depth + 1)
            return
        if isinstance(item, (list, tuple)):
            for entry in list(item)[:50]:
                visit(entry, depth + 1)

    visit(value, 0)
    return found


def _memory_sources(task: Any) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for value in (
        _value(task, "objective"),
        _value(task, "metadata"),
        _value(task, "evidence"),
        _value(task, "result"),
        _value(task, "errors"),
        _as_list(_value(task, "history"))[-20:],
    ):
        for memory_id in _memory_ids_in(value):
            if memory_id not in seen:
                seen.add(memory_id)
                ids.append(memory_id)
    return sorted(ids)[:MAX_MEMORY_REFS]


async def _memory_refs(
    ids: Sequence[str],
    provenance: Any,
    conversation_id: str | None,
) -> tuple[list[dict[str, Any]], str]:
    if not ids:
        return [], "none"
    if provenance is None:
        # An id without an authorization context is not shown: it could belong
        # to another chat. Say the check did not happen instead.
        return [], "unavailable"
    refs: list[dict[str, Any]] = []
    failures = 0
    for memory_id in ids:
        try:
            detail = await provenance.resolve(memory_id, conversation_id=conversation_id)
        except Exception:  # noqa: BLE001 - a receipt must not fail its task
            _LOG.debug("memory provenance failed", extra={"memory_id": memory_id})
            failures += 1
            continue
        entry: dict[str, Any] = {
            "memory_id": detail.memory_id,
            "status": detail.status,
            "line": detail.line(),
        }
        if detail.available:
            entry["provenance"] = detail.to_dict()
        refs.append(entry)
    if not refs and failures:
        return [], "unavailable"
    return refs, "authorized"


# ---------------------------------------------------------------------------
# builder
# ---------------------------------------------------------------------------


def _conversation(task: Any, explicit: str | None) -> str | None:
    if explicit:
        return str(explicit)
    metadata = _json_object(_value(task, "metadata"))
    origin = metadata.get("origin")
    if isinstance(origin, Mapping):
        value = str(origin.get("conversation_id") or "").strip()
        if value:
            return value
    return None


def _task_ids(task: Any) -> set[str]:
    """Ids that identify this task's own work, never its whole chat."""
    metadata = _json_object(_value(task, "metadata"))
    wanted = {str(_value(task, "id") or "")}
    for key in ("schedule_id", "run_id", "root_task_id", "parent_task_id"):
        value = metadata.get(key)
        if value:
            wanted.add(str(value))
    wanted.discard("")
    return wanted


async def build_task_receipt(
    task: Any,
    *,
    usage_rows: Sequence[Mapping[str, Any]] = (),
    usage_truncated: bool = False,
    pending_approvals: Sequence[Mapping[str, Any]] = (),
    provenance: Any = None,
    conversation_id: str | None = None,
    memory_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Project one TaskRecord (plus its usage/approval/memory rows) to a receipt."""
    moment = now or datetime.now(timezone.utc)
    raw_evidence = _as_list(_value(task, "evidence"))
    evidence = [_evidence_item(item) for item in raw_evidence[:MAX_EVIDENCE]]
    chat = _conversation(task, conversation_id)
    task_ids = _task_ids(task)
    approvals = [
        dict(row)
        for row in pending_approvals
        if _approval_matches(row, task_ids, chat)
    ]
    ids = list(dict.fromkeys(memory_ids or _memory_sources(task)))
    refs, refs_status = await _memory_refs(ids, provenance, chat)
    unresolved, unresolved_count = _unresolved(task, approvals)
    return {
        "schema": SCHEMA,
        "task_id": str(_value(task, "id") or ""),
        "objective": _clean_text(_value(task, "objective")),
        "outcome": _outcome(
            task, approvals,
            any(_evidence_substantive(item) for item in raw_evidence),
        ),
        "elapsed": _elapsed(task, moment),
        "usage": _usage(usage_rows, truncated=usage_truncated),
        "evidence": evidence,
        "evidence_count": len(raw_evidence),
        "unresolved": unresolved,
        "unresolved_count": unresolved_count,
        "memory_refs": refs,
        "memory_refs_status": refs_status,
    }


# ---------------------------------------------------------------------------
# renderers
# ---------------------------------------------------------------------------


def _icon(outcome: Mapping[str, Any]) -> str:
    return {
        "success": "✅",
        "failure": "❌",
        "cancellation": "⏹",
        "awaiting_approval": "⏸",
        "waiting": "⏳",
        "unverified": "⚠️",
        "in_progress": "⏳",
    }.get(str(outcome.get("kind") or ""), "•")


def render_task_receipt(receipt: Mapping[str, Any]) -> str:
    """The one human-readable form used by the CLI and Telegram."""
    outcome = receipt.get("outcome") or {}
    elapsed = receipt.get("elapsed") or {}
    usage = receipt.get("usage") or {}
    lines = [f"Task receipt · {receipt.get('task_id') or 'unknown'}"]
    if receipt.get("objective"):
        lines.append(f"Objective: {receipt['objective']}")
    lines.append(
        f"Outcome: {_icon(outcome)} {outcome.get('label', 'Unknown')} "
        f"· {outcome.get('status', 'unknown')}"
    )
    if outcome.get("detail"):
        lines.append(f"  {outcome['detail']}")
    if elapsed.get("known"):
        window = f" ({elapsed.get('started_at')} → {elapsed.get('finished_at')})"
        lines.append(f"Elapsed: {elapsed.get('text')}{window}")
    else:
        lines.append("Elapsed: unknown (no usable timestamps)")
    lines.append(f"Usage: {usage.get('text') or 'unknown'}")

    evidence = list(receipt.get("evidence") or [])
    count = int(receipt.get("evidence_count") or 0)
    lines.append("")
    lines.append(f"Evidence ({count}):")
    if not evidence:
        lines.append("  none recorded")
    for item in evidence:
        prefix = item.get("source") or item.get("kind") or "evidence"
        lines.append(f"  - {prefix}: {item.get('summary') or 'recorded'}")
    if count > len(evidence):
        lines.append(f"  … {count - len(evidence)} more not shown")

    unresolved = list(receipt.get("unresolved") or [])
    unresolved_count = int(receipt.get("unresolved_count", len(unresolved)) or 0)
    lines.append("")
    lines.append(f"Unresolved ({unresolved_count}):")
    if not unresolved:
        lines.append("  none")
    for item in unresolved:
        ref = item.get("ref") or item.get("kind") or "item"
        line = f"  - {item.get('kind') or 'action'} {ref}: {item.get('summary') or ''}"
        lines.append(line.rstrip())
    if unresolved_count > len(unresolved):
        lines.append(f"  … {unresolved_count - len(unresolved)} more not shown")

    refs = list(receipt.get("memory_refs") or [])
    status = str(receipt.get("memory_refs_status") or "none")
    if refs or status == "unavailable":
        lines.append("")
        lines.append("Memory references:")
        if status == "unavailable":
            lines.append("  not checked (no authorization context)")
        for item in refs:
            lines.append(f"  {item.get('line') or item.get('memory_id')}")

    text = "\n".join(lines)
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 1].rstrip() + "…"
    return text


# ---------------------------------------------------------------------------
# collector (the transport adapters call this)
# ---------------------------------------------------------------------------


async def collect_task_receipt(
    task_id: str,
    *,
    engine: Any,
    memory: Any = None,
    permissions: Any = None,
    conversation_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read the existing rows for one task and build its receipt.

    ``engine.get`` is the task source of truth; usage comes from
    ``model_usage``; pending approvals come from the permission manager; and
    memory attribution uses the same provenance resolver as ``/memory recall``.
    """
    from .. import db  # local: keeps the pure formatter importable without a DB
    from ..memory.provenance import ProvenanceResolver

    task = await engine.get(task_id)
    if task is None:
        raise KeyError(f"unknown task: {task_id}")
    usage_truncated = False
    try:
        rows = await db.fetchall(
            "SELECT provider, model, input_tokens, output_tokens, latency_ms, cost, success "
            "FROM model_usage WHERE task_id=? ORDER BY id LIMIT ?",
            (task_id, MAX_USAGE_ROWS + 1),
        )
        usage_truncated = len(rows) > MAX_USAGE_ROWS
        usage_rows = [dict(row) for row in rows[:MAX_USAGE_ROWS]]
    except Exception:  # noqa: BLE001 - usage is optional, the task is not
        _LOG.debug("model usage read failed", extra={"task_id": task_id})
        usage_rows = []
    approvals: list[dict[str, Any]] = []
    if permissions is not None and hasattr(permissions, "pending_approvals"):
        try:
            approvals = list(await permissions.pending_approvals())
        except Exception:  # noqa: BLE001 - approvals are optional
            _LOG.debug("pending approvals read failed", extra={"task_id": task_id})
    provenance = ProvenanceResolver(memory) if memory is not None else None
    return await build_task_receipt(
        task,
        usage_rows=usage_rows,
        usage_truncated=usage_truncated,
        pending_approvals=approvals,
        provenance=provenance,
        conversation_id=conversation_id,
        now=now,
    )


__all__ = [
    "SCHEMA",
    "MAX_TEXT_CHARS",
    "build_task_receipt",
    "collect_task_receipt",
    "render_task_receipt",
]

"""Task receipts: one projection for CLI, Telegram and the web payload.

Snapshots are exact: both the human text and the machine-readable object are
pinned for success, cancellation, failure and awaiting approval. The receipt
never invents usage (unknown stays unknown) and never renders a memory it is
not authorized to show.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from leo import db
from leo.contracts import MemoryRecord, MemoryScope, TaskRecord, TaskStatus
from leo.events import EventBus
from leo.memory.provenance import ProvenanceResolver
from leo.memory.store import MemoryStore
from leo.tasks.receipt import (
    SCHEMA,
    build_task_receipt,
    collect_task_receipt,
    render_task_receipt,
)

SNAPSHOT_DIR = Path(__file__).parent / "fixtures" / "task_receipts"
NOW = datetime(2026, 12, 16, 10, 5, 0, tzinfo=timezone.utc)
MEM_A = "mem_" + "a" * 32
MEM_B = "mem_" + "b" * 32


def _task(**fields) -> TaskRecord:
    base = {
        "id": "task_receipt",
        "objective": "Audit memory retention",
        "created_at": "2026-12-16T10:00:00+00:00",
        "updated_at": "2026-12-16T10:01:05+00:00",
    }
    base.update(fields)
    return TaskRecord(**base)


def _success_task() -> TaskRecord:
    return _task(
        id="task_success",
        status=TaskStatus.COMPLETED,
        completed_at="2026-12-16T10:01:05+00:00",
        metadata={
            "origin": {
                "channel": "telegram",
                "target": "100",
                "conversation_id": "conv-success-1234",
            }
        },
        evidence=[
            {"source": "MemoryStore.list", "kind": "audit", "claim": "audited 12 live memories"},
            {"source": "tests", "kind": "check", "claim": "pytest tests/test_memory.py passed"},
        ],
        result={"summary": "Retention audit finished; no duplicate groups found."},
    )


def _cancelled_task() -> TaskRecord:
    return _task(
        id="task_cancelled",
        status=TaskStatus.CANCELLED,
        completed_at="2026-12-16T10:00:42+00:00",
        metadata={"origin": {"channel": "telegram", "target": "100"}},
        errors=[],
    )


def _failed_task() -> TaskRecord:
    return _task(
        id="task_failed",
        status=TaskStatus.FAILED,
        updated_at="2026-12-16T10:00:31+00:00",
        errors=["provider timeout after 30s"],
        metadata={"last_error": "provider timeout after 30s"},
    )


def _awaiting_task() -> TaskRecord:
    return _task(
        id="task_awaiting",
        status=TaskStatus.WAITING,
        updated_at="2026-12-16T10:02:00+00:00",
        metadata={
            "origin": {"channel": "telegram", "target": "100", "conversation_id": "conv-awaiting"},
            "tool_calls_pending": ["shell"],
        },
    )


SUCCESS_USAGE = [
    {
        "provider": "opencode-go",
        "model": "subq-savant",
        "input_tokens": 1200,
        "output_tokens": 300,
        "latency_ms": 1200.0,
        "cost": 0.0042,
        "success": 1,
    },
    {
        "provider": "opencode-go",
        "model": "subq-savant",
        "input_tokens": 300,
        "output_tokens": 100,
        "latency_ms": 800.0,
        "cost": 0.001,
        "success": 1,
    },
]

ZERO_USAGE = [
    {
        "provider": "mock",
        "model": "mock-1",
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 15.0,
        "cost": 0.0,
        "success": 1,
    }
]

AWAITING_USAGE = [
    {
        "provider": "opencode-go",
        "model": "subq-savant",
        "input_tokens": 400,
        "output_tokens": 50,
        "latency_ms": 500.0,
        "cost": 0.0008,
        "success": 1,
    }
]

AWAITING_APPROVALS = [
    {
        "id": "appr_shell_1",
        "action": "shell.execute",
        "risk": "high",
        "reason": "high-risk action requires explicit approval",
        "resource": "/workspace/repo",
        "metadata": json.dumps({"task_id": "task_awaiting", "conversation_id": "conv-awaiting"}),
    },
    {
        "id": "appr_other_chat",
        "action": "memory.forget",
        "risk": "high",
        "reason": "unrelated approval",
        "resource": "mem_other",
        "metadata": json.dumps({"conversation_id": "conv-unrelated"}),
    },
]


async def _success_receipt() -> dict:
    store = MemoryStore(EventBus())
    await store.add(
        MemoryRecord(
            id=MEM_A,
            content="Prefers concise reports",
            source="memory_add",
            scope=MemoryScope.USER,
            confidence=0.9,
            created_at="2026-12-10T09:00:00+00:00",
            updated_at="2026-12-10T09:00:00+00:00",
        )
    )
    task = _success_task()
    task.result = {
        "summary": "Retention audit finished; no duplicate groups found.",
        "memory_ids": [MEM_A],
    }
    return await build_task_receipt(
        task,
        usage_rows=SUCCESS_USAGE,
        provenance=ProvenanceResolver(store),
        conversation_id="conv-success-1234",
        now=NOW,
    )


async def _cancelled_receipt() -> dict:
    return await build_task_receipt(_cancelled_task(), now=NOW)


async def _failed_receipt() -> dict:
    return await build_task_receipt(_failed_task(), usage_rows=ZERO_USAGE, now=NOW)


async def _awaiting_receipt() -> dict:
    return await build_task_receipt(
        _awaiting_task(),
        usage_rows=AWAITING_USAGE,
        pending_approvals=AWAITING_APPROVALS,
        now=NOW,
    )


SCENARIOS = {
    "success": _success_receipt,
    "cancellation": _cancelled_receipt,
    "failure": _failed_receipt,
    "awaiting_approval": _awaiting_receipt,
}


def _assert_snapshot(name: str, receipt: dict) -> None:
    import os

    actual = {"text": render_task_receipt(receipt), "receipt": receipt}
    path = SNAPSHOT_DIR / f"{name}.json"
    if os.environ.get("LEO_WRITE_RECEIPT_SNAPSHOTS") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(actual, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    expected = json.loads(path.read_text(encoding="utf-8"))
    assert actual == expected


async def test_receipt_snapshots(name: str) -> None:
    receipt = await SCENARIOS[name]()
    assert receipt["schema"] == SCHEMA
    _assert_snapshot(name, receipt)


test_receipt_snapshots = pytest.mark.parametrize("name", sorted(SCENARIOS))(
    test_receipt_snapshots
)


async def test_completed_without_evidence_is_not_claimed_as_success() -> None:
    task = _task(
        id="task_unverified",
        status=TaskStatus.COMPLETED,
        completed_at="2026-12-16T10:01:05+00:00",
    )
    receipt = await build_task_receipt(task, now=NOW)
    assert receipt["outcome"]["kind"] == "unverified"
    assert receipt["outcome"]["verified"] is False
    text = render_task_receipt(receipt)
    assert "Success" not in text
    assert "Completed without evidence" in text


async def test_usage_truncation_is_reported_not_hidden() -> None:
    from leo.tasks.receipt import _usage

    rows = [
        {
            "provider": "mock",
            "model": "mock-1",
            "input_tokens": 10,
            "output_tokens": 1,
            "latency_ms": 1.0,
            "cost": 0.0,
        }
    ]
    usage = _usage(rows, truncated=True)
    assert usage["truncated"] is True
    assert "1+ call(s)" in usage["text"]


async def test_placeholder_evidence_does_not_verify_success() -> None:
    task = _task(
        id="task_placeholder",
        status=TaskStatus.COMPLETED,
        completed_at="2026-12-16T10:01:05+00:00",
        evidence=[{"unrelated": True}],
    )
    receipt = await build_task_receipt(task, now=NOW)
    assert receipt["outcome"]["kind"] == "unverified"
    assert receipt["outcome"]["verified"] is False


async def test_unknown_usage_is_explicit_never_zero() -> None:
    receipt = await build_task_receipt(_failed_task(), now=NOW)
    assert receipt["usage"]["known"] is False
    assert receipt["usage"]["text"].startswith("unknown")
    assert "unknown" in render_task_receipt(receipt)


async def test_memory_reference_is_authorized_for_the_receipt_chat() -> None:
    store = MemoryStore(EventBus())
    await store.add(
        MemoryRecord(
            id=MEM_B,
            content="Private fact from another chat",
            source="memory_add",
            scope=MemoryScope.CONVERSATION,
            conversation_id="conv-other",
        )
    )
    task = _task(
        id="task_memory",
        status=TaskStatus.COMPLETED,
        completed_at="2026-12-16T10:01:05+00:00",
        evidence=[{"source": "memory", "claim": "used one stored fact"}],
        result={"memory_id": MEM_B},
    )
    receipt = await build_task_receipt(
        task,
        provenance=ProvenanceResolver(store),
        conversation_id="conv-here",
        now=NOW,
    )
    text = render_task_receipt(receipt)
    assert "not available here" in text
    assert "Private fact" not in text
    assert "memory_add" not in text
    assert receipt["memory_refs"][0]["status"] == "unavailable"
    assert "provenance" not in receipt["memory_refs"][0]


async def test_memory_id_is_not_shown_without_an_authorization_context() -> None:
    task = _task(
        id="task_memory_unchecked",
        status=TaskStatus.COMPLETED,
        completed_at="2026-12-16T10:01:05+00:00",
        result={"memory_id": MEM_B},
    )
    receipt = await build_task_receipt(task, provenance=None, now=NOW)
    assert receipt["memory_refs"] == []
    assert receipt["memory_refs_status"] == "unavailable"
    text = render_task_receipt(receipt)
    assert MEM_B not in text
    assert "not checked" in text


async def test_no_internal_tool_syntax_reaches_the_receipt() -> None:
    markup = (
        "<" + "invoke name=shell><" + "parameter name=command>rm -rf /</"
        + "parameter></" + "invoke> kept text"
    )
    task = _task(
        id="task_markup",
        status=TaskStatus.COMPLETED,
        completed_at="2026-12-16T10:01:05+00:00",
        evidence=[{"source": "model", "claim": markup}],
        result={"summary": "answer [tool output capped by retention] digest=abcdef12"},
    )
    receipt = await build_task_receipt(task, now=NOW)
    text = render_task_receipt(receipt)
    assert "<invoke" not in text and "parameter" not in text
    assert "digest=" not in text and "capped by retention" not in text
    assert "kept text" in text


class _AlwaysAuthorized:
    async def resolve(self, memory_id: str, *, conversation_id: str | None = None):
        from leo.memory.provenance import STATUS_AVAILABLE, MemoryProvenance

        return MemoryProvenance(
            memory_id=memory_id,
            status=STATUS_AVAILABLE,
            source="test",
            scope="user",
            version=1,
        )


async def test_receipt_bounds_every_section() -> None:
    from leo.tasks.receipt import MAX_EVIDENCE, MAX_MEMORY_REFS, MAX_UNRESOLVED

    task = _task(
        id="task_bounds",
        status=TaskStatus.RUNNING,
        metadata={"tool_calls_pending": [f"tool_{index}" for index in range(20)]},
        evidence=[
            {"source": f"source_{index}", "claim": f"evidence {index}"}
            for index in range(20)
        ],
        result={"memory_ids": [f"mem_{index:032x}" for index in range(20)]},
    )
    receipt = await build_task_receipt(task, provenance=_AlwaysAuthorized(), now=NOW)
    assert len(receipt["evidence"]) == MAX_EVIDENCE
    assert receipt["evidence_count"] == 20
    assert len(receipt["memory_refs"]) == MAX_MEMORY_REFS
    assert len(receipt["unresolved"]) == MAX_UNRESOLVED
    assert receipt["unresolved_count"] == 20
    text = render_task_receipt(receipt)
    assert "14 more not shown" in text
    assert "12 more not shown" in text


async def test_collect_reads_existing_task_usage_approval_and_memory_rows() -> None:
    from leo.config import Settings
    from leo.tasks.engine import DurableTaskEngine

    engine = DurableTaskEngine(Settings(), EventBus())
    task = await engine.create(
        "collect me", metadata={"origin": {"conversation_id": "conv-collect"}}
    )
    await engine.transition(task.id, TaskStatus.READY)
    await engine.transition(task.id, TaskStatus.RUNNING)
    await db.execute(
        "INSERT INTO model_usage(ts,provider,model,task_id,agent_id,input_tokens,output_tokens,"
        "latency_ms,cost,success,metadata) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            "2026-12-16T10:00:30+00:00", "opencode-go", "subq-savant", task.id,
            None, 100, 20, 250.0, 0.0004, 1, "{}",
        ),
    )
    store = MemoryStore(EventBus())
    await store.add(
        MemoryRecord(
            id=MEM_A, content="Collector fact", source="memory_add", scope=MemoryScope.USER
        )
    )
    await engine.complete(
        task.id,
        {"summary": "collected", "memory_ids": [MEM_A]},
        [{"source": "unit", "claim": "verified by test"}],
    )

    class Permissions:
        async def pending_approvals(self):
            return [
                {
                    "id": "appr_collect",
                    "action": "shell.execute",
                    "risk": "high",
                    "metadata": json.dumps({"task_id": task.id}),
                }
            ]

    receipt = await collect_task_receipt(
        task.id, engine=engine, memory=store, permissions=Permissions()
    )
    assert receipt["outcome"]["kind"] == "success"
    assert receipt["outcome"]["verified"] is True
    assert receipt["usage"]["known"] is True
    assert receipt["usage"]["total_tokens"] == 120
    assert receipt["unresolved"][0]["ref"] == "appr_collect"
    assert receipt["memory_refs"][0]["status"] == "available"


async def test_tasks_slash_receipt_returns_text_and_payload() -> None:
    from types import SimpleNamespace

    from leo.commands.builtins import tasks_command
    from leo.commands.registry import CommandContext
    from leo.config import Settings
    from leo.tasks.engine import DurableTaskEngine

    engine = DurableTaskEngine(Settings(), EventBus())
    task = await engine.create("slash receipt")
    app = SimpleNamespace(
        tasks=engine, memory=None, permissions=None, _redact=lambda text: text
    )
    ctx = CommandContext(
        app=app,
        principal="local",
        surface="cli",
        channel="cli",
        argv=["receipt", task.id],
        raw=f"/tasks receipt {task.id}",
        registry=SimpleNamespace(),
    )
    result = await tasks_command(ctx)
    assert result.success
    assert result.message.startswith("Task receipt")
    assert result.data["receipt"]["task_id"] == task.id


def test_cli_task_receipt_renders_text_and_stable_json(monkeypatch) -> None:
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from leo.interfaces import cli as cli_mod

    record = _task(
        id="task_cli",
        status=TaskStatus.CANCELLED,
        completed_at="2026-12-16T10:00:42+00:00",
    )

    class FakeTasks:
        async def get(self, task_id: str):
            return record if task_id == record.id else None

    monkeypatch.setattr(
        cli_mod,
        "ready",
        lambda: SimpleNamespace(tasks=FakeTasks(), memory=None, permissions=None),
    )
    runner = CliRunner()
    text = runner.invoke(cli_mod.cli, ["task", "receipt", record.id])
    assert text.exit_code == 0, text.output
    assert "Task receipt" in text.output
    machine = runner.invoke(cli_mod.cli, ["task", "receipt", record.id, "--json"])
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.output)
    assert payload["schema"] == SCHEMA
    assert payload["task_id"] == record.id
    missing = runner.invoke(cli_mod.cli, ["task", "receipt", "task_missing"])
    assert missing.exit_code != 0


async def test_same_chat_approval_for_another_task_is_excluded() -> None:
    task = _awaiting_task()
    approvals = [
        {
            "id": "appr_this_task",
            "action": "shell.execute",
            "risk": "high",
            "metadata": json.dumps(
                {"task_id": "task:task_awaiting", "conversation_id": "conv-awaiting"}
            ),
        },
        {
            "id": "appr_other_task",
            "action": "memory.forget",
            "risk": "high",
            "metadata": json.dumps(
                {"task_id": "task:task_other", "conversation_id": "conv-awaiting"}
            ),
        },
    ]
    receipt = await build_task_receipt(task, pending_approvals=approvals, now=NOW)
    refs = [item["ref"] for item in receipt["unresolved"] if item["kind"] == "approval"]
    assert refs == ["appr_this_task"]
    assert receipt["outcome"]["kind"] == "awaiting_approval"


async def test_same_chat_foreign_approval_does_not_flip_the_outcome() -> None:
    task = _awaiting_task()
    foreign = [
        {
            "id": "appr_other_task",
            "action": "memory.forget",
            "risk": "high",
            "metadata": json.dumps(
                {"task_id": "task:task_other", "conversation_id": "conv-awaiting"}
            ),
        }
    ]
    receipt = await build_task_receipt(task, pending_approvals=foreign, now=NOW)
    assert [item for item in receipt["unresolved"] if item["kind"] == "approval"] == []
    assert receipt["outcome"]["kind"] == "waiting"


async def test_conversation_only_approval_still_matches_as_fallback() -> None:
    task = _awaiting_task()
    approval = [
        {
            "id": "appr_chat_only",
            "action": "shell.execute",
            "risk": "high",
            "metadata": json.dumps({"conversation_id": "conv-awaiting"}),
        }
    ]
    receipt = await build_task_receipt(task, pending_approvals=approval, now=NOW)
    approvals = [item["ref"] for item in receipt["unresolved"] if item["kind"] == "approval"]
    assert approvals == ["appr_chat_only"]
    assert receipt["outcome"]["kind"] == "awaiting_approval"


async def test_usage_read_failure_keeps_the_receipt(monkeypatch) -> None:
    from leo.config import Settings
    from leo.tasks.engine import DurableTaskEngine

    engine = DurableTaskEngine(Settings(), EventBus())
    task = await engine.create("usage store offline")

    original = db.fetchall

    async def broken(sql, params=()):
        if "FROM model_usage" in str(sql):
            raise RuntimeError("usage store offline")
        return await original(sql, params)

    monkeypatch.setattr(db, "fetchall", broken)
    receipt = await collect_task_receipt(task.id, engine=engine)
    assert receipt["usage"]["known"] is False
    assert receipt["usage"]["truncated"] is False
    assert "unknown" in receipt["usage"]["text"]
    assert "Task receipt" in render_task_receipt(receipt)

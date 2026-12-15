#!/usr/bin/env python3
"""Repeatable offline benchmark of LEO's tool batching (M09 evidence).

Measures the behaviour merged in #292 -- one model round's tool calls execute
concurrently, and ``ToolPhases`` reports batch sizes plus a wall span from the
first tool start to the last tool end -- and formats every trial as a
sanitized trace for the timing parser merged in #301.

Everything here is synthetic and local:

* a scripted router stands in for the model (no provider is contacted and no
  credentials are read);
* fake tools stand in for the executor (``app.executor.execute`` is replaced
  on the instance only -- the executor source is untouched);
* approval gating is the real app code path. The fake mutation tools raise
  ``ApprovalRequired`` at exactly the boundary the real executor would, so
  ``_safe_calls_before_wait`` still decides the order with the same settings
  and permission lookups. No approval is resolved, granted or bypassed.

Scenarios:

* ``independent_reads`` -- four read-only calls in one model round. The wall
  span should be about one call, while the summed call durations are about
  four calls.
* ``dependency`` -- round 2's call is built from round 1's tool output. Two
  rounds of one call each: no overlap is possible across the model boundary.
* ``cancellation`` -- /stop while a batch is in flight. The finished sibling
  keeps its result, the cancelled call gets an explicit not-executed row, and
  the cancelled handler unwinds before the turn ends.
* ``permission_order`` -- a safe read and two permission-gated mutations in
  one round. The app's stable partition must put the read before the
  mutations, and the gated calls must still report ``approval_required``.

Reported per trial: wall span versus summed durations (and their overlap),
observed batch sizes, model rounds and tool rounds, plus the timing parser's
category split and whether it agrees with the observed batch sizes. Repeated
trials are aggregated with median/min/max.

Usage:
    python -m scripts.bench_leo_tool_batches
    python -m scripts.bench_leo_tool_batches --trials 9 --tool-ms 50 --mode both
    python -m scripts.bench_leo_tool_batches --scenario independent_reads --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, Sequence

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, ToolCall, ToolResult, Usage
from leo.core import LeoApp
from leo.security import ApprovalRequired

from scripts import leo_turn_timing as timing

READ_TOOL = "read_file"
MUTATION_TOOL = "shell"
READS_PER_ROUND = 4
DEPENDENCY_TOKEN = "dep-token-7"
DEFAULT_TOOL_MS = 25.0
DEFAULT_TRIALS = 5
TRIAL_TIMEOUT = 30.0
MODES = ("ask", "stream")
SCENARIOS = ("independent_reads", "dependency", "cancellation", "permission_order")
GATED_ORDER = ["read-safe", "mutate-a", "mutate-b"]


def _epoch_ms() -> float:
    """Wall-clock milliseconds, for the sanitized parser trace only."""
    return time.time() * 1000.0


def _call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"id": call_id, "name": name, "arguments": arguments}


def _settings(*, wait_for_approval: bool = False) -> Settings:
    settings = Settings(
        models=ModelConfig(
            default="bench",
            providers={"bench": ModelProviderConfig(kind="mock", model="bench-1")},
        ),
        max_chat_tool_rounds=8,
    )
    settings.security.wait_for_approval = wait_for_approval
    return settings


@contextmanager
def _isolated_runtime(root: Path) -> Iterator[None]:
    """Pin the app to one scratch database and restore the host afterwards."""
    keys = ("LEO_DB_PATH", "LEO_HOME", "LEO_NO_NOTIFY")
    previous = {key: os.environ.get(key) for key in keys}
    saved_db = db.get_db_path() if db.database_path_configured() else None
    os.environ["LEO_DB_PATH"] = str(root / "bench.db")
    os.environ["LEO_HOME"] = str(root)
    os.environ["LEO_NO_NOTIFY"] = "1"
    db.set_db_path(root / "bench.db")
    try:
        yield
    finally:
        if saved_db is not None:
            db.set_db_path(saved_db)
        else:
            # Match tests/conftest.py: there is no public "unset" call, and
            # leaving the scratch path configured would outlive its directory.
            db._db_path = None
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class ScriptedRouter:
    """Deterministic model stand-in: a fixed script, no network, no provider."""

    providers: dict = {}

    def __init__(self, script: Sequence[Callable[[Any], Any]]) -> None:
        self._script = list(script)
        self.calls = 0
        self.rounds: list[dict[str, Any]] = []
        self.last_stream_provider = "fake"
        self.last_stream_model = "fake-bench"
        self.last_stream_content = ""
        self.last_stream_tool_calls: list[dict] = []
        self.last_stream_usage = Usage()

    def _plan(self, request: Any) -> Any:
        index = min(self.calls, len(self._script) - 1)
        self.calls += 1
        return self._script[index](request)

    async def complete(self, request: Any) -> ModelResponse:
        started, started_perf = _epoch_ms(), time.perf_counter()
        plan = self._plan(request)
        tool_calls = [] if isinstance(plan, str) else list(plan)
        content = plan if isinstance(plan, str) else ""
        self.rounds.append({
            "round": self.calls,
            "start": started,
            "end": _epoch_ms(),
            "duration_ms": round((time.perf_counter() - started_perf) * 1000.0, 3),
            "tool_calls": len(tool_calls),
        })
        return ModelResponse(
            content=content, model="fake-bench", provider="fake",
            tool_calls=tool_calls, usage=Usage(input_tokens=1, output_tokens=1),
        )

    async def stream(self, request: Any):
        response = await self.complete(request)
        self.last_stream_provider = "fake"
        self.last_stream_model = "fake-bench"
        self.last_stream_content = response.content
        self.last_stream_tool_calls = list(response.tool_calls)
        self.last_stream_usage = response.usage
        yield response.content


@dataclass
class CallRecord:
    call_id: str
    tool: str
    round: int
    start: float
    end: float
    start_perf: float
    end_perf: float
    outcome: str
    read_only: bool = False
    read_key: str | None = None

    @property
    def duration_ms(self) -> float:
        return (self.end_perf - self.start_perf) * 1000.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool": self.tool,
            "round": self.round,
            "outcome": self.outcome,
            "read_only": self.read_only,
            "read_key": self.read_key,
            "duration_ms": round(self.duration_ms, 3),
        }


@dataclass
class RunState:
    tool_ms: float
    conversation_id: str
    app: LeoApp | None = None
    start_order: list[str] = field(default_factory=list)
    predicted_inputs: list[dict[str, Any]] = field(default_factory=list)
    predicted_order: list[str] | None = None
    dependency_seen: list[bool] = field(default_factory=list)
    fast_done: asyncio.Event = field(default_factory=asyncio.Event)
    unwound: asyncio.Event = field(default_factory=asyncio.Event)
    stop_task: asyncio.Task | None = None


Behavior = Callable[[ToolCall], Awaitable[ToolResult]]
# One fake tool's behaviour plus the stable label used in the report. Labels
# never come from the app's generated call ids: those are random per run and
# would make the benchmark output unrepeatable.
LabelledBehavior = tuple[str, Behavior]
Plan = tuple[list[Callable[[Any], Any]], dict[str, LabelledBehavior]]


def _arguments_key(arguments: dict[str, Any]) -> str:
    """Identity of a synthetic workload call, independent of generated ids."""
    return json.dumps(arguments, sort_keys=True, default=str)


def _read_result(call: ToolCall, output: Any) -> ToolResult:
    return ToolResult(call_id=call.id, tool=call.name, success=True, output=output)


def _plan_independent(state: RunState) -> Plan:
    ids = [f"read-{index}" for index in range(1, READS_PER_ROUND + 1)]

    def first(_request: Any) -> list[dict[str, Any]]:
        return [_call(call_id, READ_TOOL, {"path": f"docs/note-{index}.md"})
                for index, call_id in enumerate(ids, 1)]

    def done(_request: Any) -> str:
        return "done"

    def behavior(call_id: str) -> Behavior:
        async def run(call: ToolCall) -> ToolResult:
            await asyncio.sleep(state.tool_ms / 1000.0)
            return _read_result(call, {"content": f"bench:{call_id}"})
        return run

    behaviors = {
        _arguments_key({"path": f"docs/note-{index}.md"}): (call_id, behavior(call_id))
        for index, call_id in enumerate(ids, 1)
    }
    return [first, done], behaviors


def _plan_dependency(state: RunState) -> Plan:
    def first(_request: Any) -> list[dict[str, Any]]:
        return [_call("read-a", READ_TOOL, {"path": "docs/source.md"})]

    def second(request: Any) -> list[dict[str, Any]]:
        tool_text = "\n".join(
            str(message.content) for message in request.messages if message.role == "tool"
        )
        satisfied = DEPENDENCY_TOKEN in tool_text
        state.dependency_seen.append(satisfied)
        return [_call("read-b", READ_TOOL,
                      {"path": "docs/derived.md" if satisfied else "docs/missing.md"})]

    def done(_request: Any) -> str:
        return "done"

    async def read_a(call: ToolCall) -> ToolResult:
        await asyncio.sleep(state.tool_ms / 1000.0)
        return _read_result(call, {"content": DEPENDENCY_TOKEN})

    async def read_b(call: ToolCall) -> ToolResult:
        await asyncio.sleep(state.tool_ms / 1000.0)
        if call.arguments.get("path") != "docs/derived.md":
            raise ValueError("round 2 ran without round 1's output")
        return _read_result(call, {"content": "derived-from-a"})

    return [first, second, done], {
        _arguments_key({"path": "docs/source.md"}): ("read-a", read_a),
        _arguments_key({"path": "docs/derived.md"}): ("read-b", read_b),
        _arguments_key({"path": "docs/missing.md"}): ("read-b", read_b),
    }


def _plan_cancellation(state: RunState) -> Plan:
    def first(_request: Any) -> list[dict[str, Any]]:
        return [
            _call("fast", READ_TOOL, {"path": "docs/fast.md"}),
            _call("slow", READ_TOOL, {"path": "docs/slow.md"}),
        ]

    def done(_request: Any) -> str:
        return "done"

    async def fast(call: ToolCall) -> ToolResult:
        await asyncio.sleep(state.tool_ms / 1000.0)
        state.fast_done.set()
        return _read_result(call, {"content": "fast finished"})

    async def slow(call: ToolCall) -> ToolResult:
        await state.fast_done.wait()
        assert state.app is not None
        state.stop_task = asyncio.create_task(
            state.app.request_turn_stop(state.conversation_id)
        )
        try:
            await asyncio.shield(state.stop_task)
            await asyncio.Event().wait()
        finally:
            state.unwound.set()
        raise AssertionError("a stopped call must be cancelled, not return")  # pragma: no cover

    return [first, done], {
        _arguments_key({"path": "docs/fast.md"}): ("fast", fast),
        _arguments_key({"path": "docs/slow.md"}): ("slow", slow),
    }


def _plan_permission(state: RunState) -> Plan:
    calls = [
        _call("mutate-a", MUTATION_TOOL, {"command": "git push --force origin main"}),
        _call("read-safe", READ_TOOL, {"path": "README.md"}),
        _call("mutate-b", MUTATION_TOOL, {"command": "rm -rf build"}),
    ]
    state.predicted_inputs = [dict(call) for call in calls]

    def first(_request: Any) -> list[dict[str, Any]]:
        return calls

    def done(_request: Any) -> str:
        return "done"

    async def gated(call: ToolCall) -> ToolResult:
        await asyncio.sleep(0)
        raise ApprovalRequired(f"bench-{call.id}", "bench mutation needs a human")

    async def safe(call: ToolCall) -> ToolResult:
        await asyncio.sleep(state.tool_ms / 1000.0)
        return _read_result(call, {"content": "README read"})

    return [first, done], {
        _arguments_key({"command": "git push --force origin main"}): ("mutate-a", gated),
        _arguments_key({"path": "README.md"}): ("read-safe", safe),
        _arguments_key({"command": "rm -rf build"}): ("mutate-b", gated),
    }


_PLANS: dict[str, Callable[[RunState], Plan]] = {
    "independent_reads": _plan_independent,
    "dependency": _plan_dependency,
    "cancellation": _plan_cancellation,
    "permission_order": _plan_permission,
}
_WAITS_FOR_APPROVAL = frozenset({"permission_order"})


def _trace_records(
    turn_start: float,
    turn_end: float,
    rounds: Sequence[dict[str, Any]],
    calls: Sequence[CallRecord],
) -> list[dict[str, Any]]:
    """Sanitized JSONL-shaped records for the #301 timing parser.

    Timing and non-secret keys only: no prompts, arguments, outputs or ids
    beyond the synthetic call ids this benchmark invented.
    """
    records: list[dict[str, Any]] = [{"type": "turn", "start": turn_start, "end": turn_end}]
    for item in rounds:
        records.append({
            "type": "provider_round",
            "start": item["start"],
            "end": item["end"],
            "round": item["round"],
            "attempt": 1,
            "success": True,
        })
    for call in calls:
        record: dict[str, Any] = {
            "type": "tool_call",
            "call_id": call.call_id,
            "tool": call.tool,
            "start": call.start,
            "end": call.end,
            "round": call.round,
            "read_only": call.read_only,
            "status": call.outcome,
            "attempt": 1,
        }
        if call.read_key:
            record["read_key"] = call.read_key
        records.append(record)
    return records


def _row_not_executed(row: Any) -> bool:
    try:
        metadata = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        return False
    return metadata.get("not_executed") is True


def _parser_agrees(
    *,
    parser_total: float,
    turn_ms: float,
    parser_tool_calls: int,
    observed_calls: int,
    parser_batches: list[int] | None,
    batch_sizes: list[int],
) -> bool:
    """The #301 parser must agree on the total, the call count and the batches.

    ``parser_batches`` being absent is not agreement: the parser reports it as
    None when tool round numbers are missing, and that is exactly the case the
    benchmark exists to rule out.
    """
    return (
        abs(parser_total - turn_ms) <= 0.01
        and parser_tool_calls == observed_calls
        and parser_batches is not None
        and parser_batches == batch_sizes
    )


def _verdict(record: dict[str, Any]) -> bool:
    if not record["timing_parser"]["consistent"]:
        return False
    outcomes = {call["call_id"]: call["outcome"] for call in record["calls"]}
    all_ok = bool(outcomes) and all(outcome == "ok" for outcome in outcomes.values())
    scenario = record["scenario"]
    if scenario == "independent_reads":
        return (
            record["status"] == "completed"
            and record["batch_sizes"] == [READS_PER_ROUND]
            and record["tool_rounds"] == 1
            and record["overlap_ms"] > 0
            and all_ok
        )
    if scenario == "dependency":
        return (
            record["status"] == "completed"
            and record["batch_sizes"] == [1, 1]
            and record["dependency_seen"] == [True]
            and record["overlap_ms"] <= 1.0
            and all_ok
        )
    if scenario == "cancellation":
        return (
            record["status"] == "cancelled"
            and record["unwound"]
            and "ok" in outcomes.values()
            and "cancelled" in outcomes.values()
            and record["unexecuted_rows"] == 1
            and record["remaining_tasks"] == 0
        )
    if scenario == "permission_order":
        return (
            record["predicted_order"] == GATED_ORDER
            and record["start_order"] == GATED_ORDER
            and outcomes.get("read-safe") == "ok"
            and outcomes.get("mutate-a") == "approval_required"
            and outcomes.get("mutate-b") == "approval_required"
        )
    return False  # pragma: no cover - every scenario is covered above


async def _stream_events(app: LeoApp, conversation_id: str) -> list[dict[str, Any]]:
    """Drain ask_stream so the whole stream can be bounded by one timeout."""
    return [
        event async for event in app.ask_stream(
            "benchmark turn", channel="bench", conversation_id=conversation_id
        )
    ]


async def run_trial(scenario: str, mode: str, tool_ms: float, trial: int) -> dict[str, Any]:
    """Run one scenario once through the real app loop with fake tools."""
    if scenario not in _PLANS:
        raise ValueError(f"unknown scenario {scenario!r}")
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")
    state = RunState(tool_ms=tool_ms, conversation_id=f"bench-{scenario}-{mode}-{trial}")
    with tempfile.TemporaryDirectory(prefix="leo-bench-") as root_text:
        root = Path(root_text)
        with _isolated_runtime(root):
            app = LeoApp(
                _settings(wait_for_approval=scenario in _WAITS_FOR_APPROVAL),
                announces_boot=False,
            )
            try:
                await app.initialize()
            except BaseException:
                # A failed initialize may still have opened SQLite workers.
                try:
                    await app.shutdown()
                except Exception:  # noqa: BLE001 - keep the initialize error
                    pass
                finally:
                    await db.close_pool()
                raise
            state.app = app
            try:
                script, behaviors = _PLANS[scenario](state)
                router = ScriptedRouter(script)
                app.router = router
                calls: list[CallRecord] = []

                async def execute(call: ToolCall) -> ToolResult:
                    label, behavior = behaviors[_arguments_key(call.arguments)]
                    state.start_order.append(label)
                    started, started_perf = _epoch_ms(), time.perf_counter()
                    outcome = "ok"
                    try:
                        return await behavior(call)
                    except ApprovalRequired:
                        outcome = "approval_required"
                        raise
                    except asyncio.CancelledError:
                        outcome = "cancelled"
                        raise
                    except BaseException:
                        outcome = "error"
                        raise
                    finally:
                        path = call.arguments.get("path")
                        calls.append(CallRecord(
                            call_id=label,
                            tool=call.name,
                            round=router.calls,
                            start=started,
                            end=_epoch_ms(),
                            start_perf=started_perf,
                            end_perf=time.perf_counter(),
                            outcome=outcome,
                            read_only=call.name == READ_TOOL,
                            read_key=f"path:{path}" if call.name == READ_TOOL and path else None,
                        ))

                app.executor.execute = execute
                if state.predicted_inputs:
                    ordered = await app._safe_calls_before_wait(state.predicted_inputs)
                    state.predicted_order = [str(item["id"]) for item in ordered]
                turn_start = _epoch_ms()
                try:
                    if mode == "ask":
                        response = await asyncio.wait_for(
                            app.ask(
                                "benchmark turn",
                                channel="bench",
                                conversation_id=state.conversation_id,
                            ),
                            timeout=TRIAL_TIMEOUT,
                        )
                        status = response.get("status")
                        tool_timing = dict(response.get("tool_timing") or {})
                    else:
                        # Same bound as ask(): a hanging stream (a stuck
                        # cancellation, an unyielding fake tool) must fail the
                        # trial instead of hanging the benchmark.
                        events = await asyncio.wait_for(
                            _stream_events(app, state.conversation_id),
                            timeout=TRIAL_TIMEOUT,
                        )
                        finished = next(
                            (event for event in reversed(events)
                             if event.get("type") == "message.finished"),
                            {},
                        )
                        run_finished = next(
                            (event for event in reversed(events)
                             if event.get("type") == "run.finished"),
                            {},
                        )
                        status = finished.get("status") or run_finished.get("status")
                        tool_timing = dict(finished.get("tool_timing") or {})
                finally:
                    turn_end = _epoch_ms()
                if state.stop_task is not None:
                    await state.stop_task
                # A stopped batch must leave no task running after the turn.
                remaining_tasks = [
                    task for task in asyncio.all_tasks()
                    if task is not asyncio.current_task()
                ]
                rows = await db.fetchall(
                    "SELECT metadata FROM messages WHERE conversation_id=? AND role='tool'",
                    (state.conversation_id,),
                )
                span = tool_timing.get("wall_ms")
                span_source = "tool_timing"
                if span is None:
                    span_source = "call_records"
                    span = (
                        round(
                            (max(call.end_perf for call in calls)
                             - min(call.start_perf for call in calls)) * 1000.0,
                            3,
                        )
                        if calls else 0.0
                    )
                summed = round(sum(call.duration_ms for call in calls), 3)
                batch_sizes = list(
                    tool_timing.get("batch_sizes")
                    or ([len(calls)] if calls else [])
                )
                parser_report = timing.analyze(
                    _trace_records(turn_start, turn_end, router.rounds, calls)
                )
                parser_total = round(
                    sum(entry["ms"] for entry in parser_report["categories"].values()), 3
                )
                parser_batches = parser_report["counts"]["calls_per_round"]
                record = {
                    "scenario": scenario,
                    "mode": mode,
                    "trial": trial,
                    "status": status,
                    "wall_span_ms": round(float(span), 3),
                    "span_source": span_source,
                    "summed_tool_ms": summed,
                    "overlap_ms": round(summed - float(span), 3),
                    "batch_sizes": batch_sizes,
                    "tool_rounds": sum(1 for item in router.rounds if item["tool_calls"]),
                    "model_rounds": len(router.rounds),
                    "calls": [call.as_dict() for call in calls],
                    "start_order": list(state.start_order),
                    "predicted_order": state.predicted_order,
                    "dependency_seen": list(state.dependency_seen),
                    "unwound": state.unwound.is_set(),
                    "remaining_tasks": len(remaining_tasks),
                    "unexecuted_rows": sum(1 for row in rows if _row_not_executed(row)),
                    "timing_parser": {
                        "turn_ms": parser_report["turn_ms"],
                        "categories_ms": {
                            name: entry["ms"]
                            for name, entry in parser_report["categories"].items()
                        },
                        "provider_rounds": parser_report["counts"]["provider_rounds"],
                        "tool_calls": parser_report["counts"]["tool_calls"],
                        "calls_per_round": parser_batches,
                        "consistent": _parser_agrees(
                            parser_total=parser_total,
                            turn_ms=parser_report["turn_ms"],
                            parser_tool_calls=parser_report["counts"]["tool_calls"],
                            observed_calls=len(calls),
                            parser_batches=parser_batches,
                            batch_sizes=batch_sizes,
                        ),
                        "missing_evidence": parser_report["missing_evidence"],
                    },
                }
                record["pass"] = _verdict(record)
                return record
            finally:
                await app.shutdown()
                # Close this trial's idle SQLite workers while its loop is
                # still running; the scratch database is about to disappear.
                await db.close_pool()


def _aggregate(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    def stats(key: str) -> dict[str, float] | None:
        values = [
            float(record[key]) for record in records
            if isinstance(record.get(key), (int, float))
        ]
        if not values:
            return None
        return {
            "median": round(statistics.median(values), 3),
            "min": round(min(values), 3),
            "max": round(max(values), 3),
        }

    return {
        "trials": len(records),
        "passed": sum(1 for record in records if record["pass"]),
        "wall_span_ms": stats("wall_span_ms"),
        "summed_tool_ms": stats("summed_tool_ms"),
        "overlap_ms": stats("overlap_ms"),
        "batch_sizes": sorted({tuple(record["batch_sizes"]) for record in records}),
        "model_rounds": sorted({record["model_rounds"] for record in records}),
    }


async def run_benchmark(
    *,
    trials: int = DEFAULT_TRIALS,
    tool_ms: float = DEFAULT_TOOL_MS,
    mode: str = "both",
    scenarios: Sequence[str] = SCENARIOS,
) -> dict[str, Any]:
    if trials < 1:
        raise ValueError("trials must be at least 1")
    if tool_ms <= 0:
        raise ValueError("tool-ms must be positive")
    results = []
    for scenario in scenarios:
        for current in (MODES if mode == "both" else (mode,)):
            records = [
                await run_trial(scenario, current, tool_ms, trial)
                for trial in range(1, trials + 1)
            ]
            results.append({
                "scenario": scenario,
                "mode": current,
                "trials": records,
                "aggregate": _aggregate(records),
            })
    return {
        "benchmark": "leo_tool_batches",
        "config": {
            "trials": trials,
            "tool_ms": tool_ms,
            "mode": mode,
            "scenarios": list(scenarios),
            "reads_per_round": READS_PER_ROUND,
        },
        "results": results,
        "passed": all(
            record["pass"] for group in results for record in group["trials"]
        ),
    }


def _format_text(report: dict[str, Any]) -> str:
    config = report["config"]
    lines = [
        "LEO tool batching benchmark "
        f"({config['trials']} trial(s)/scenario, {config['tool_ms']} ms synthetic call, "
        f"mode={config['mode']})"
    ]
    for group in report["results"]:
        for trial in group["trials"]:
            lines.append(
                f"  {group['scenario']:<18} {group['mode']:<6} trial {trial['trial']}: "
                f"span {trial['wall_span_ms']} ms vs sum {trial['summed_tool_ms']} ms "
                f"(overlap {trial['overlap_ms']} ms) "
                f"batches {trial['batch_sizes']} "
                f"model rounds {trial['model_rounds']} "
                f"({'pass' if trial['pass'] else 'FAIL'})"
            )
        aggregate = group["aggregate"]
        lines.append(
            f"  {group['scenario']:<18} {group['mode']:<6} "
            f"{aggregate['passed']}/{aggregate['trials']} passed  "
            f"span median {aggregate['wall_span_ms']['median']} ms  "
            f"sum median {aggregate['summed_tool_ms']['median']} ms  "
            f"overlap median {aggregate['overlap_ms']['median']} ms"
        )
    lines.append("all scenario groups passed" if report["passed"] else "FAILURES present")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--trials", type=int, default=DEFAULT_TRIALS,
                        help="repeated trials per scenario (default: %(default)s)")
    parser.add_argument("--tool-ms", type=float, default=DEFAULT_TOOL_MS,
                        help="synthetic duration of one fake tool call (default: %(default)s)")
    parser.add_argument("--mode", choices=("ask", "stream", "both"), default="both",
                        help="which entry point to drive (default: %(default)s)")
    parser.add_argument("--scenario", action="append", choices=SCENARIOS,
                        dest="scenarios", help="limit to one scenario (repeatable)")
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    parser.add_argument("--out", type=Path, help="also write the JSON report here")
    args = parser.parse_args(argv)
    report = asyncio.run(run_benchmark(
        trials=args.trials,
        tool_ms=args.tool_ms,
        mode=args.mode,
        scenarios=tuple(args.scenarios or SCENARIOS),
    ))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else _format_text(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

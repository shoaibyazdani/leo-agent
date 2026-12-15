"""Offline checks for scripts/bench_leo_tool_batches.py.

The benchmark drives the real tool loop with fake tools and a scripted router:
no provider is contacted, the executor is untouched, and approvals are never
resolved. These tests pin the measured shapes, not exact millisecond values.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from scripts import bench_leo_tool_batches as bench
from scripts import leo_turn_timing as timing


async def test_independent_reads_overlap_and_report_batches() -> None:
    record = await bench.run_trial("independent_reads", "ask", 10.0, 1)

    assert record["pass"]
    assert record["status"] == "completed"
    assert record["batch_sizes"] == [bench.READS_PER_ROUND]
    assert record["tool_rounds"] == 1
    assert record["model_rounds"] == 2
    # Wall span is one call, summed durations are four: the reads overlapped.
    assert record["span_source"] == "tool_timing"
    assert record["wall_span_ms"] < record["summed_tool_ms"]
    assert record["overlap_ms"] > 0
    assert [call["outcome"] for call in record["calls"]] == ["ok"] * bench.READS_PER_ROUND
    assert record["timing_parser"]["consistent"]
    assert record["timing_parser"]["calls_per_round"] == [bench.READS_PER_ROUND]


async def test_dependency_waits_for_the_previous_round() -> None:
    record = await bench.run_trial("dependency", "stream", 10.0, 1)

    assert record["pass"]
    # Round 2's call was built from round 1's tool output ...
    assert record["dependency_seen"] == [True]
    # ... so the two calls could not share a batch or overlap.
    assert record["batch_sizes"] == [1, 1]
    assert record["tool_rounds"] == 2
    assert record["overlap_ms"] <= 1.0
    assert [call["outcome"] for call in record["calls"]] == ["ok", "ok"]
    assert record["timing_parser"]["calls_per_round"] == [1, 1]


async def test_cancellation_keeps_partial_results_and_unwinds() -> None:
    record = await bench.run_trial("cancellation", "ask", 10.0, 1)

    assert record["pass"]
    assert record["status"] == "cancelled"
    assert record["unwound"] is True
    # The finished sibling keeps its result; the stopped one gets an explicit
    # not-executed row instead of a fabricated answer.
    outcomes = {call["call_id"]: call["outcome"] for call in record["calls"]}
    assert outcomes == {"fast": "ok", "slow": "cancelled"}
    assert record["unexecuted_rows"] == 1
    # No ghost task outlived the cancelled batch.
    assert record["remaining_tasks"] == 0
    # A cancelled turn exposes no tool_timing; the benchmark falls back to the
    # measured call records and says so.
    assert record["span_source"] == "call_records"
    assert record["timing_parser"]["consistent"]


async def test_permission_gated_mutations_keep_their_order() -> None:
    record = await bench.run_trial("permission_order", "ask", 10.0, 1)

    assert record["pass"]
    # The real partition puts the safe read before both waiting mutations,
    # and that full order is what actually started.
    assert record["predicted_order"] == bench.GATED_ORDER
    assert record["start_order"] == bench.GATED_ORDER
    outcomes = {call["call_id"]: call["outcome"] for call in record["calls"]}
    assert outcomes == {
        "mutate-a": "approval_required",
        "read-safe": "ok",
        "mutate-b": "approval_required",
    }
    # No approval was resolved or bypassed: the gated calls still waited.
    assert record["status"] == "completed"


def test_parser_agreement_requires_observed_batches() -> None:
    base = {
        "parser_total": 100.0,
        "turn_ms": 100.0,
        "parser_tool_calls": 2,
        "observed_calls": 2,
        "batch_sizes": [2],
    }

    assert bench._parser_agrees(**base, parser_batches=[2])
    # An absent batch list is missing evidence, never agreement.
    assert not bench._parser_agrees(**base, parser_batches=None)
    assert not bench._parser_agrees(**base, parser_batches=[1, 1])
    assert not bench._parser_agrees(**{**base, "parser_total": 90.0}, parser_batches=[2])
    assert not bench._parser_agrees(**{**base, "parser_tool_calls": 1}, parser_batches=[2])


async def test_stream_mode_is_bounded_by_the_trial_timeout(monkeypatch) -> None:
    async def hanging(app, conversation_id):
        await asyncio.Event().wait()

    monkeypatch.setattr(bench, "_stream_events", hanging)
    monkeypatch.setattr(bench, "TRIAL_TIMEOUT", 0.2)

    with pytest.raises(asyncio.TimeoutError):
        await bench.run_trial("dependency", "stream", 5.0, 1)


def test_trace_records_carry_timing_only() -> None:
    calls = [
        bench.CallRecord(
            call_id="read-1", tool=bench.READ_TOOL, round=1,
            start=10.0, end=25.0, start_perf=0.0, end_perf=0.015,
            outcome="ok", read_only=True, read_key="path:docs/a.md",
        ),
        bench.CallRecord(
            call_id="read-2", tool=bench.READ_TOOL, round=1,
            start=12.0, end=27.0, start_perf=0.002, end_perf=0.017,
            outcome="ok", read_only=True, read_key="path:docs/b.md",
        ),
    ]
    rounds = [{"round": 1, "start": 9.0, "end": 10.0, "duration_ms": 1.0, "tool_calls": 2}]

    records = bench._trace_records(0.0, 40.0, rounds, calls)
    serialized = json.dumps(records)
    # The parser's sanitization contract: no prompts, arguments or outputs.
    for unsafe in ("arguments", "output", "command", "content"):
        assert f'"{unsafe}"' not in serialized
    report = timing.analyze(records)
    assert report["counts"]["tool_calls"] == 2
    assert report["counts"]["calls_per_round"] == [2]
    assert report["counts"]["provider_rounds"] == 1
    assert sum(entry["ms"] for entry in report["categories"].values()) == report["turn_ms"]


def test_aggregate_reports_median_min_max_and_pass_count() -> None:
    records = [
        {"pass": True, "wall_span_ms": 10.0, "summed_tool_ms": 30.0,
         "overlap_ms": 20.0, "batch_sizes": [2], "model_rounds": 2},
        {"pass": False, "wall_span_ms": 14.0, "summed_tool_ms": 34.0,
         "overlap_ms": 20.0, "batch_sizes": [2], "model_rounds": 2},
    ]

    aggregate = bench._aggregate(records)

    assert aggregate["trials"] == 2
    assert aggregate["passed"] == 1
    assert aggregate["wall_span_ms"] == {"median": 12.0, "min": 10.0, "max": 14.0}
    assert aggregate["summed_tool_ms"] == {"median": 32.0, "min": 30.0, "max": 34.0}
    assert aggregate["batch_sizes"] == [(2,)]
    assert aggregate["model_rounds"] == [2]


def test_cli_runs_one_offline_trial_and_prints_json(capsys) -> None:
    code = bench.main([
        "--scenario", "independent_reads",
        "--mode", "ask",
        "--trials", "1",
        "--tool-ms", "5",
        "--json",
    ])

    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["benchmark"] == "leo_tool_batches"
    assert report["passed"] is True
    # JSON turns the aggregate's tuple keys back into lists.
    assert report["results"][0]["aggregate"]["batch_sizes"] == [[bench.READS_PER_ROUND]]

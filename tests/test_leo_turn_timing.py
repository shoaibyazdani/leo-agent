"""Synthetic regression fixtures for scripts/leo_turn_timing.py.

Every trace here is invented: no production or private trace is involved.
Each test pins one accounting rule (overlap, nesting, rounds, retries,
approval containment) so the parser cannot silently double count elapsed time.
"""

import json

import pytest

from scripts import leo_turn_timing as timing

BASE = 1_700_000_000_000  # epoch milliseconds; offsets below are relative


def _span(kind, start, end, **extra):
    return {"type": kind, "start": BASE + start, "end": BASE + end, **extra}


def _write(tmp_path, records, name="trace.jsonl"):
    path = tmp_path / name
    path.write_text(
        "\n".join(record if isinstance(record, str) else json.dumps(record) for record in records)
        + "\n",
        encoding="utf-8",
    )
    return path


def _ms(report, category):
    return report["categories"][category]["ms"]


def _total(report):
    return sum(data["ms"] for data in report["categories"].values())


def test_splits_one_turn_and_attributes_each_instant_once(tmp_path):
    report = timing.analyze([
        _span("turn", 0, 10_000),
        _span("provider_round", 0, 2_000, round=1),
        _span("tool_call", 2_000, 5_000, call_id="c1", tool="shell", round=1, read_only=True),
        _span("permission_check", 2_100, 2_600, call_id="c1"),
        {"type": "approval", "approval_id": "a1", "call_id": "c1",
         "requested_at": BASE + 3_000, "resolved_at": BASE + 4_000, "status": "approved"},
        _span("provider_round", 5_000, 6_000, round=2),
        {"type": "config", "approval_poll_seconds": 2.0, "approval_timeout_seconds": 900},
    ])

    assert report["turn_ms"] == 10_000
    # The 3 s tool span contains a 0.5 s permission check and a 1 s human wait.
    assert _ms(report, "provider_wait") == 3_000
    assert _ms(report, "permission_check") == 500
    assert _ms(report, "human_wait") == 1_000
    assert _ms(report, "tool_exec") == 1_500
    assert _ms(report, "other") == 4_000
    assert _total(report) == pytest.approx(10_000)
    assert report["counts"]["provider_calls"] == 2
    assert report["counts"]["tool_calls"] == 1
    assert report["counts"]["calls_per_round"] == [1]
    assert report["counts"]["singleton_read_rounds"] == 1
    assert report["approval"]["share_of_tool_span"] == pytest.approx(1 / 3, abs=1e-4)
    # A 1 s wait is below the 2 s poll interval: detection lag matters here.
    assert report["approval"]["waits_below_poll_ms"] == 1
    assert report["approval"]["timeout_ms"] == 900_000
    assert report["critical_path"]["idle_gap_ms"] == 4_000
    assert report["warnings"] == []


def test_parallel_calls_overlap_without_double_counting():
    report = timing.analyze([
        _span("turn", 0, 8_000),
        _span("tool_call", 1_000, 4_000, call_id="c1", tool="shell", round=1, read_only=True),
        _span("tool_call", 2_000, 5_000, call_id="c2", tool="read", round=1, read_only=True),
    ])

    assert _ms(report, "tool_exec") == 4_000  # union, not 6 s
    counts = report["counts"]
    assert counts["tool_call_sum_ms"] == 6_000
    assert counts["tool_span_ms"] == 4_000
    assert counts["parallel_overlap_ms"] == 2_000
    assert counts["calls_per_round"] == [2]
    assert counts["batch_size_histogram"] == {2: 1}
    assert counts["singleton_read_rounds"] == 0


def test_aggregate_tool_span_does_not_absorb_provider_time():
    # ToolPhases.wall_ms runs first start -> last end and contains model gaps.
    report = timing.analyze([
        _span("turn", 0, 12_000),
        _span("tool_call", 0, 10_000, call_id="c1", tool="shell", round=1),
        _span("provider_round", 2_000, 8_000, round=2),
    ])

    assert _ms(report, "provider_wait") == 6_000
    assert _ms(report, "tool_exec") == 4_000
    assert any("overlap provider rounds" in warning for warning in report["warnings"])


def test_singleton_rounds_serialize_where_one_batch_does_not():
    """Matched before/after: the same five tool calls, five rounds vs one."""
    def trace(rounds):
        records = []
        offset = 0
        for number, calls in enumerate(rounds, 1):
            records.append(_span("provider_round", offset, offset + 2_000, round=number))
            offset += 2_000
            for call in calls:
                records.append(
                    _span("tool_call", offset, offset + 1_000, call_id=f"c{call}",
                          tool="shell", round=number, read_only=True)
                )
            if calls:
                offset += 1_000
        # The model always gets one final round to consume the last results.
        records.append(_span("provider_round", offset, offset + 2_000, round=len(rounds) + 1))
        offset += 2_000
        records.insert(0, _span("turn", 0, offset))
        return records

    serial = timing.analyze(trace([[0], [1], [2], [3], [4]]))
    batched = timing.analyze(trace([[0, 1, 2, 3, 4]]))

    assert serial["counts"]["tool_calls"] == batched["counts"]["tool_calls"] == 5
    assert serial["counts"]["provider_rounds"] == 6
    assert batched["counts"]["provider_rounds"] == 2
    assert serial["counts"]["batch_size_histogram"] == {1: 5}
    assert batched["counts"]["batch_size_histogram"] == {5: 1}
    assert serial["categories"]["provider_wait"]["ms"] == 12_000
    assert batched["categories"]["provider_wait"]["ms"] == 4_000
    assert serial["categories"]["tool_exec"]["ms"] == 5_000
    assert batched["categories"]["tool_exec"]["ms"] == 1_000
    assert serial["turn_ms"] == 17_000
    assert batched["turn_ms"] == 5_000


def test_rounds_retries_repeat_reads_and_batches():
    report = timing.analyze([
        _span("turn", 0, 1_000),
        _span("provider_round", 0, 100, round=1),
        _span("provider_round", 100, 200, round=2),
        _span("provider_round", 200, 300, round=2, attempt=2),
        _span("tool_call", 300, 400, call_id="c1", tool="read", round=1,
              read_only=True, read_key="path:/repo/a.py"),
        _span("tool_call", 400, 500, call_id="c2", tool="read", round=2,
              read_only=True, read_key="path:/repo/a.py", attempt=2),
        _span("tool_call", 500, 600, call_id="c3", tool="write", round=2,
              read_only=False, read_key="path:/repo/b.py"),
    ])

    counts = report["counts"]
    assert counts["provider_calls"] == 3
    assert counts["provider_rounds"] == 2  # retry shares round 2
    assert counts["provider_retries"] == 1
    assert counts["tool_calls"] == 3
    assert counts["calls_per_round"] == [1, 2]
    assert counts["batch_size_histogram"] == {1: 1, 2: 1}
    assert counts["singleton_read_rounds"] == 1
    assert counts["repeat_reads"] == 1
    assert counts["retried_tool_calls"] == 1


def test_approval_outside_tool_span_is_separated_not_double_counted():
    report = timing.analyze([
        _span("turn", 0, 6_000),
        _span("tool_call", 1_000, 2_000, call_id="c1", tool="shell", round=1),
        {"type": "approval", "approval_id": "a1", "call_id": "c1",
         "requested_at": BASE + 1_500, "resolved_at": BASE + 4_000},
    ])

    assert _ms(report, "human_wait") == 2_500
    # 0.5 s of the wait overlaps the 1 s tool span; it is attributed to the
    # human once, so the tool residual is 0.5 s and the total is still 6 s.
    assert _ms(report, "tool_exec") == 500
    assert report["counts"]["tool_span_ms"] == 1_000
    assert report["approval"]["containment_violation_ms"] == 2_000
    assert any("outside its tool call" in warning for warning in report["warnings"])
    assert _total(report) == pytest.approx(6_000)


def test_approval_matches_exact_call_id_not_substring():
    # c1 must match its own 1-2 s call, never c10's 0-5 s call by substring.
    report = timing.analyze([
        _span("turn", 0, 6_000),
        _span("tool_call", 0, 5_000, call_id="c10", tool="shell", round=1),
        _span("tool_call", 1_000, 2_000, call_id="c1", tool="shell", round=2),
        {"type": "approval", "approval_id": "a1", "call_id": "c1",
         "requested_at": BASE + 500, "resolved_at": BASE + 4_000},
    ])

    # 500 ms before c1 + 2000 ms after it. Substring matching against c10
    # (0-5000) reported zero.
    assert report["approval"]["containment_violation_ms"] == 2_500


def test_approval_matches_exact_approval_id():
    report = timing.analyze([
        _span("turn", 0, 5_000),
        _span("tool_call", 1_000, 2_000, call_id="c1", tool="shell", round=1,
              approval_id="apr1"),
        {"type": "approval", "approval_id": "apr1",
         "requested_at": BASE + 800, "resolved_at": BASE + 2_500},
    ])

    # 200 ms before + 500 ms after the call it names by approval id.
    assert report["approval"]["containment_violation_ms"] == 700
    assert not any("containment only" in warning for warning in report["warnings"])


def test_out_of_window_values_agree_with_categories():
    report = timing.analyze([
        _span("turn", 0, 2_000),
        _span("tool_call", 0, 1_000, call_id="c1", tool="shell", round=1),
        _span("provider_round", 3_000, 4_000, round=2),
        _span("tool_call", 5_000, 6_000, call_id="c2", tool="shell", round=2),
        {"type": "approval", "approval_id": "a1", "call_id": "c1",
         "requested_at": BASE, "resolved_at": BASE + 10_000},
    ])

    # Every derived value comes from the clipped spans, not the raw records.
    assert report["categories"]["human_wait"]["ms"] == 2_000
    assert report["approval"]["wait_ms"] == 2_000
    assert report["approval"]["share_of_tool_span"] == 2.0
    assert report["counts"]["provider_calls"] == 0
    assert report["counts"]["tool_calls"] == 1
    assert report["counts"]["calls_per_round"] == [1]


@pytest.mark.parametrize(
    "record",
    [
        _span("provider_round", float("nan"), 1_000, round=1),
        _span("provider_round", 0, float("inf"), round=1),
        {"type": "config", "approval_poll_seconds": float("inf")},
        {"type": "config", "approval_timeout_seconds": float("nan")},
    ],
)
def test_non_finite_values_are_rejected(record):
    with pytest.raises(timing.TraceError, match="finite"):
        timing.analyze([record])


def test_analyze_rejects_unsanitized_records_directly():
    # analyze() is a public entry point too, not only load_trace().
    with pytest.raises(timing.TraceError, match="unsanitized field"):
        timing.analyze([{"type": "turn", "start": BASE, "end": BASE + 1,
                         "access_token": "x"}])


def test_pending_approval_is_reported_but_not_counted_as_wait():
    report = timing.analyze([
        _span("turn", 0, 1_000),
        _span("tool_call", 0, 500, call_id="c1", tool="shell", round=1),
        {"type": "approval", "approval_id": "a1", "call_id": "c1",
         "requested_at": BASE + 100},
    ])

    assert report["approval"]["count"] == 1
    assert report["approval"]["resolved"] == 0
    assert report["approval"]["pending"] == 1
    assert report["approval"]["wait_ms"] == 0


def test_window_is_inferred_and_overlap_warned_when_turn_is_missing():
    report = timing.analyze([
        _span("provider_round", 1_000, 3_000, round=1),
        _span("tool_call", 2_500, 5_000, call_id="c1", tool="shell", round=1),
    ])

    assert report["window"]["inferred"] is True
    assert report["turn_ms"] == 4_000
    assert _ms(report, "provider_wait") == 2_000
    assert _ms(report, "tool_exec") == 2_000
    assert any("window inferred" in warning for warning in report["warnings"])
    assert any("overlap provider rounds" in warning for warning in report["warnings"])


def test_span_outside_turn_is_ignored_with_a_warning():
    report = timing.analyze([
        _span("turn", 0, 2_000),
        _span("provider_round", 0, 1_000, round=1),
        _span("provider_round", 3_000, 4_000, round=2),
    ])

    assert _ms(report, "provider_wait") == 1_000
    assert any("outside the turn window" in warning for warning in report["warnings"])


def test_iso_timestamps_and_naive_times_are_utc():
    report = timing.analyze([
        {"type": "turn", "start": "2026-12-14T10:00:00", "end": "2026-12-14T10:00:02"},
        {"type": "provider_round", "start": "2026-12-14T10:00:00Z",
         "end": "2026-12-14T10:00:01Z", "round": 1},
    ])

    assert report["turn_ms"] == 2_000
    assert _ms(report, "provider_wait") == 1_000


@pytest.mark.parametrize(
    ("records", "message"),
    [
        ([_span("provider_round", 1_000, 0, round=1)], "ends before it starts"),
        ([{"type": "mystery", "start": BASE, "end": BASE + 1}], "unknown record type"),
        ([_span("turn", 0, 1), _span("turn", 0, 1)], "duplicate turn"),
        ([{"type": "provider_round", "start": BASE, "end": BASE + 1,
           "round": True}], "round must be an integer"),
    ],
)
def test_malformed_records_fail_loudly(records, message):
    with pytest.raises(timing.TraceError, match=message):
        timing.analyze(records)


def test_unsanitized_fields_are_rejected_at_any_depth(tmp_path):
    for record in (
        [{"type": "turn", "start": BASE, "end": BASE + 1, "prompt": "raw"}],
        [{"type": "turn", "start": BASE, "end": BASE + 1,
          "metadata": {"nested": {"content": "raw"}}}],
    ):
        with pytest.raises(timing.TraceError, match="unsanitized field"):
            timing.load_trace(_write(tmp_path, record))


def test_empty_and_invalid_jsonl_are_rejected(tmp_path):
    with pytest.raises(timing.TraceError, match="trace is empty"):
        timing.load_trace(_write(tmp_path, [""]))
    with pytest.raises(timing.TraceError, match="invalid JSON"):
        timing.load_trace(_write(tmp_path, ["{not json"]))


def test_cli_prints_json_and_reports_missing_file(tmp_path, capsys):
    path = _write(tmp_path, [_span("turn", 0, 1_000), _span("provider_round", 0, 500, round=1)])

    assert timing.main([str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["turn_ms"] == 1_000
    assert payload["counts"]["provider_calls"] == 1

    assert timing.main([str(path)]) == 0
    assert "turn 1.000 s" in capsys.readouterr().out

    assert timing.main([str(tmp_path / "missing.jsonl")]) == 2
    assert "leo_turn_timing" in capsys.readouterr().err

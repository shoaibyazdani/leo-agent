#!/usr/bin/env python3
"""Offline breakdown of one LEO turn from a sanitized trace.

Why this exists: a turn's elapsed time mixes provider rounds, tool execution,
permission checks and human approval waits. Per-call averages cannot be added
into an elapsed-time claim, and several LEO timers overlap:

* ``tool.called`` payload ``duration_ms`` covers the whole executor call, i.e.
  validation, permission evaluation, any approval wait, quota and the handler.
* ``ToolPhases.wall_ms`` runs from the first tool start to the last tool end,
  so it contains the model gaps between tool phases.
* calls in one model round run concurrently, so their durations overlap.
* the approval wait is nested inside its tool call, and resolution is observed
  by polling every ``approval_poll_seconds`` (default 2.0 s in LEO).

This parser therefore keeps every span, merges overlaps, and attributes each
instant once. It reads timing and non-secret keys only: no prompts, tool
arguments, outputs or credentials.

Input: JSONL, one record per line, describing ONE turn. Timestamps are
ISO-8601 strings or numbers (epoch milliseconds). Naive ISO times are UTC.
Unknown fields are ignored; unknown record types are an error.

    {"type": "turn", "start": "...", "end": "..."}
    {"type": "provider_round", "start": "...", "end": "...",
     "round": 1, "attempt": 1, "success": true}
    {"type": "tool_call", "call_id": "c1", "tool": "shell",
     "start": "...", "end": "...", "round": 1,
     "read_only": true, "read_key": "path:/repo/a.py",
     "status": "ok", "attempt": 1, "approval_id": "apr1"}
    {"type": "permission_check", "call_id": "c1", "start": "...", "end": "..."}
    {"type": "approval", "approval_id": "apr1", "call_id": "c1",
     "requested_at": "...", "resolved_at": "...", "status": "approved"}
    {"type": "config", "approval_poll_seconds": 2.0,
     "approval_timeout_seconds": 900}

Existing LEO telemetry that can supply records without new instrumentation:
``model_usage`` (ts + latency_ms -> provider_round), ``tool.called`` events
(created_at + payload duration_ms -> tool_call end/start), ``approvals``
(created_at/resolved_at -> approval) and ``tool_timing`` (batch_sizes ->
round sizes). ``permission_check`` spans are NOT recorded anywhere yet: that
is the smallest missing instrumentation. Until they exist, permission time
stays inside the tool-execution residual and the report says so.

Reading the report:

* ``categories`` are exclusive and sum to ``turn_ms``; nested spans (approval
  inside a tool call, a review model call inside a permission check) are
  counted once, by the priority human_wait > provider_wait >
  permission_check > tool_exec, with the rest as ``other``.
* ``counts.provider_rounds`` is model invocations, separate from
  ``counts.tool_calls``; ``calls_per_round`` is the observed batch size.
* ``singleton_read_rounds`` is a read-only call alone in its round: a
  batching candidate, not proof that it could have been batched.
* ``repeat_reads`` repeats a non-secret ``read_key``; ``retried_*`` counts
  records with ``attempt`` > 1.
* ``approval.share_of_tool_span`` divides unioned human wait by unioned tool
  span. With polling, a wait can only be observed up to one poll late, so
  ``waits_below_poll_ms`` is a lower-bound sanity check, not precision proof.

Usage:
    python -m scripts.leo_turn_timing trace.jsonl [--json]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


class TraceError(ValueError):
    """A trace record is malformed or carries unsanitized content."""


# Exact key names that timing analysis never needs: prompt text, tool
# arguments/results and credentials. Matching is by exact key, at any depth, so
# ordinary counters such as "token_count" are still allowed.
UNSAFE_KEYS = frozenset({
    "prompt", "system_prompt", "content", "messages", "arguments", "command",
    "output", "stdout", "stderr", "authorization", "api_key", "apikey", "token",
    "access_token", "refresh_token", "secret", "password", "credentials", "cookie",
})

CATEGORIES = ("provider_wait", "tool_exec", "permission_check", "human_wait", "other")

# Lower number wins when spans overlap: externally imposed waits stay visible
# instead of being absorbed by an enclosing aggregate tool span.
PRIORITY = {"human_wait": 0, "provider_wait": 1, "permission_check": 2, "tool_exec": 3}


@dataclass(frozen=True)
class Span:
    start: float
    end: float
    category: str
    label: str
    call_id: str | None = None
    approval_id: str | None = None

    @property
    def duration(self) -> float:
        return self.end - self.start


def _timestamp(value: Any, where: str) -> float:
    """Parse an ISO-8601 string or epoch milliseconds into milliseconds."""
    if isinstance(value, bool) or value is None:
        raise TraceError(f"{where}: missing or invalid timestamp {value!r}")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise TraceError(f"{where}: timestamp must be finite, got {value!r}")
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise TraceError(f"{where}: invalid timestamp {value!r}") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp() * 1000.0
    raise TraceError(f"{where}: invalid timestamp {value!r}")


def _iso(timestamp_ms: float) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc).isoformat()


def _required(record: Mapping[str, Any], key: str, where: str) -> Any:
    value = record.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise TraceError(f"{where}: missing required field {key!r}")
    return value


def _optional_int(value: Any, where: str, default: int = 1) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise TraceError(f"{where}: expected a positive integer, got {value!r}")
    return value


def _check_sanitized(value: Any, where: str, depth: int = 0) -> None:
    if depth > 6:
        raise TraceError(f"{where}: record nests too deeply to verify sanitization")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key).lower() in UNSAFE_KEYS:
                raise TraceError(
                    f"{where}: unsanitized field {key!r}; traces carry timing and "
                    "non-secret keys only"
                )
            _check_sanitized(item, where, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_sanitized(item, where, depth + 1)


def load_trace(path: Path | str) -> list[dict[str, Any]]:
    """Read JSONL records, rejecting malformed or unsanitized lines."""
    records: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            where = f"line {number}"
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise TraceError(f"{where}: invalid JSON ({exc.msg})") from exc
            if not isinstance(record, dict):
                raise TraceError(f"{where}: each line must be a JSON object")
            _check_sanitized(record, where)
            records.append(record)
    if not records:
        raise TraceError("trace is empty")
    return records


def _merge(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[list[float]] = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _attribute(spans: Sequence[Span], window: tuple[float, float]) -> dict[str, float]:
    """Attribute each instant of the window to exactly one category.

    Segments between consecutive boundaries are either uncovered ("other") or
    covered by one or more spans; the highest-priority covering span wins.
    """
    totals: dict[str, float] = defaultdict(float)
    points = sorted({window[0], window[1], *(p for s in spans for p in (s.start, s.end))})
    for start, end in zip(points, points[1:]):
        if end <= start:
            continue
        active = [s for s in spans if s.start <= start and s.end >= end]
        if not active:
            totals["other"] += end - start
            continue
        winner = min(active, key=lambda s: (PRIORITY[s.category], s.start))
        totals[winner.category] += end - start
    return dict(totals)


def _round(value: float) -> float:
    return round(value, 3)


def analyze(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Build the timing report for one turn from sanitized trace records."""
    records = list(records)
    for index, record in enumerate(records, 1):
        _check_sanitized(record, f"record {index}")
    turn: tuple[float, float] | None = None
    spans: list[Span] = []
    provider_records: list[dict[str, Any]] = []
    tool_records: list[dict[str, Any]] = []
    approval_records: list[dict[str, Any]] = []
    permission_spans: list[Span] = []
    config: dict[str, float] = {}
    warnings: list[str] = []
    missing: list[str] = []

    for index, record in enumerate(records, 1):
        where = f"record {index}"
        kind = record.get("type")
        if kind == "turn":
            if turn is not None:
                raise TraceError(f"{where}: duplicate turn record")
            start = _timestamp(_required(record, "start", where), where)
            end = _timestamp(_required(record, "end", where), where)
            if end < start:
                raise TraceError(f"{where}: turn ends before it starts")
            turn = (start, end)
        elif kind == "provider_round":
            start = _timestamp(_required(record, "start", where), where)
            end = _timestamp(_required(record, "end", where), where)
            if end < start:
                raise TraceError(f"{where}: provider round ends before it starts")
            round_no = record.get("round")
            if round_no is not None and (
                isinstance(round_no, bool) or not isinstance(round_no, int)
            ):
                raise TraceError(f"{where}: round must be an integer")
            attempt = _optional_int(record.get("attempt"), where)
            span = Span(start, end, "provider_wait", f"provider round {round_no}")
            provider_records.append({"round": round_no, "attempt": attempt, "span": span})
            spans.append(span)
        elif kind == "tool_call":
            call_id = str(_required(record, "call_id", where))
            tool = str(_required(record, "tool", where))
            start = _timestamp(_required(record, "start", where), where)
            end = _timestamp(_required(record, "end", where), where)
            if end < start:
                raise TraceError(f"{where}: tool call ends before it starts")
            read_only = record.get("read_only")
            if read_only is not None and not isinstance(read_only, bool):
                raise TraceError(f"{where}: read_only must be a boolean")
            read_key = record.get("read_key")
            if read_key is not None and not isinstance(read_key, str):
                raise TraceError(f"{where}: read_key must be a string")
            round_no = record.get("round")
            if round_no is not None and (
                isinstance(round_no, bool) or not isinstance(round_no, int)
            ):
                raise TraceError(f"{where}: round must be an integer")
            attempt = _optional_int(record.get("attempt"), where)
            approval_id = record.get("approval_id")
            if approval_id is not None:
                approval_id = str(approval_id)
            span = Span(
                start, end, "tool_exec", f"tool {tool} ({call_id})",
                call_id=call_id, approval_id=approval_id,
            )
            tool_records.append({
                "call_id": call_id,
                "tool": tool,
                "read_only": read_only,
                "read_key": read_key,
                "round": round_no,
                "attempt": attempt,
                "approval_id": approval_id,
                "span": span,
            })
            spans.append(span)
        elif kind == "permission_check":
            call_id = str(_required(record, "call_id", where))
            start = _timestamp(_required(record, "start", where), where)
            end = _timestamp(_required(record, "end", where), where)
            if end < start:
                raise TraceError(f"{where}: permission check ends before it starts")
            span = Span(
                start, end, "permission_check", f"permission check ({call_id})",
                call_id=call_id,
            )
            permission_spans.append(span)
            spans.append(span)
        elif kind == "approval":
            approval_id = str(_required(record, "approval_id", where))
            requested = _timestamp(_required(record, "requested_at", where), where)
            resolved_raw = record.get("resolved_at")
            resolved = None if resolved_raw is None else _timestamp(resolved_raw, where)
            if resolved is not None and resolved < requested:
                raise TraceError(f"{where}: approval resolved before it was requested")
            call_id = record.get("call_id")
            if call_id is not None:
                call_id = str(call_id)
            approval_records.append({
                "approval_id": approval_id,
                "call_id": call_id,
                "requested": requested,
                "resolved": resolved,
                "status": record.get("status"),
            })
            if resolved is not None:
                spans.append(
                    Span(requested, resolved, "human_wait", f"approval {approval_id}")
                )
        elif kind == "config":
            for key in ("approval_poll_seconds", "approval_timeout_seconds"):
                value = record.get(key)
                if value is None:
                    continue
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or value < 0
                ):
                    raise TraceError(f"{where}: {key} must be a finite non-negative number")
                config[key] = float(value)
        else:
            raise TraceError(f"{where}: unknown record type {kind!r}")

    if not spans:
        raise TraceError("trace has no timed records")

    if turn is None:
        window = (min(s.start for s in spans), max(s.end for s in spans))
        warnings.append("no turn record: window inferred from the first span start to the last span end")
    else:
        window = turn

    def _clip(span: Span) -> Span | None:
        if span.end <= window[0] or span.start >= window[1]:
            warnings.append(f"{span.label} lies outside the turn window and was ignored")
            return None
        if span.start < window[0] or span.end > window[1]:
            warnings.append(f"{span.label} extends outside the turn window and was clipped")
            return Span(
                max(span.start, window[0]), min(span.end, window[1]),
                span.category, span.label, span.call_id, span.approval_id,
            )
        return span

    # Clip every record's own span, then rebuild the report from the clipped
    # set so counts, waits and shares agree with the category split.
    kept_providers = []
    for item in provider_records:
        span = _clip(item["span"])
        if span is not None:
            kept_providers.append({**item, "span": span})
    provider_records = kept_providers

    kept_tools = []
    for item in tool_records:
        span = _clip(item["span"])
        if span is not None:
            kept_tools.append({**item, "span": span})
    tool_records = kept_tools

    permission_spans = [span for span in (_clip(s) for s in permission_spans) if span is not None]

    kept_approvals = []
    for item in approval_records:
        if item["resolved"] is None:
            kept_approvals.append(item)
            continue
        span = _clip(
            Span(
                item["requested"], item["resolved"], "human_wait",
                f"approval {item['approval_id']}",
            )
        )
        if span is not None:
            kept_approvals.append({**item, "requested": span.start, "resolved": span.end})
    approval_records = kept_approvals

    spans = (
        [item["span"] for item in provider_records]
        + [item["span"] for item in tool_records]
        + permission_spans
        + [
            Span(item["requested"], item["resolved"], "human_wait", f"approval {item['approval_id']}")
            for item in approval_records
            if item["resolved"] is not None
        ]
    )

    turn_ms = window[1] - window[0]
    totals = _attribute(spans, window)
    categories = {
        name: {
            "ms": _round(totals.get(name, 0.0)),
            "share": round(totals.get(name, 0.0) / turn_ms, 4) if turn_ms else 0.0,
        }
        for name in CATEGORIES
    }

    # --- provider rounds versus tool calls -------------------------------
    provider_calls = len(provider_records)
    provider_retries = sum(1 for item in provider_records if item["attempt"] > 1)
    round_numbers = [item["round"] for item in provider_records]
    provider_rounds = (
        len(set(round_numbers)) if round_numbers and None not in round_numbers else provider_calls
    )
    tool_rounds = [item["round"] for item in tool_records]
    if tool_rounds and None not in tool_rounds:
        per_round = Counter(tool_rounds)
        calls_per_round = [per_round[key] for key in sorted(per_round)]
        histogram = dict(sorted(Counter(calls_per_round).items()))
    else:
        calls_per_round = None
        histogram = None
        if tool_records:
            missing.append("tool round numbers: batch sizes cannot be measured")

    read_keys = [item["read_key"] for item in tool_records if item["read_key"]]
    repeat_reads = sum(count - 1 for count in Counter(read_keys).values() if count > 1)

    tool_intervals = [(s.start, s.end) for s in spans if s.category == "tool_exec"]
    tool_union = _merge(tool_intervals)
    tool_span_ms = sum(end - start for start, end in tool_union)
    tool_sum_ms = sum(end - start for start, end in tool_intervals)

    # --- approval coverage ------------------------------------------------
    resolved = [item for item in approval_records if item["resolved"] is not None]
    approval_waits = [item["resolved"] - item["requested"] for item in resolved]
    wait_union = _merge(
        (item["requested"], item["resolved"]) for item in resolved
    )
    human_wait_ms = sum(end - start for start, end in wait_union)
    containment_violation = 0.0
    unmatched = 0
    for item in resolved:
        # Exact ids only: c1 must never match c10 by substring.
        match = next(
            (
                tool["span"]
                for tool in tool_records
                if (item["call_id"] and tool["call_id"] == item["call_id"])
                or (item["approval_id"] and tool["approval_id"] == item["approval_id"])
            ),
            None,
        )
        if match is None and not item["call_id"]:
            # No id at all: containment is the only signal left, and it is
            # reported as a heuristic rather than silently trusted.
            match = next(
                (
                    tool["span"]
                    for tool in tool_records
                    if tool["span"].start <= item["requested"]
                    and tool["span"].end >= item["resolved"]
                ),
                None,
            )
            if match is not None:
                warnings.append(
                    f"approval {item['approval_id']} matched a tool call by containment only (no id)"
                )
        if match is None:
            unmatched += 1
            continue
        outside = max(0.0, match.start - item["requested"]) + max(
            0.0, item["resolved"] - match.end
        )
        containment_violation = max(containment_violation, outside)
    if unmatched:
        warnings.append(f"{unmatched} resolved approval(s) have no matching tool call span")
    if containment_violation > 0:
        warnings.append(
            f"approval wait extends {_round(containment_violation)} ms outside its tool call; "
            "human wait is attributed separately, so tool time is not double counted"
        )

    poll_ms = config.get("approval_poll_seconds", 0.0) * 1000.0
    waits_below_poll = (
        sum(1 for wait in approval_waits if wait < poll_ms) if poll_ms else 0
    )
    if approval_records and "approval_poll_seconds" not in config:
        missing.append(
            "approval poll interval (config.approval_poll_seconds): detection lag up to one "
            "poll is not represented; LEO's default is 2.0 s"
        )

    # --- critical path ----------------------------------------------------
    blocking = _merge((s.start, s.end) for s in spans)
    blocking_ms = sum(end - start for start, end in blocking)
    gaps: list[dict[str, float]] = []
    cursor = window[0]
    for start, end in blocking:
        if start > cursor:
            gaps.append({"offset_ms": _round(cursor - window[0]), "ms": _round(start - cursor)})
        cursor = max(cursor, end)
    if window[1] > cursor:
        gaps.append({"offset_ms": _round(cursor - window[0]), "ms": _round(window[1] - cursor)})
    ranked = sorted(
        (
            {"category": name, "ms": _round(totals.get(name, 0.0))}
            for name in CATEGORIES
            if name != "other"
        ),
        key=lambda item: item["ms"],
        reverse=True,
    )

    # --- consistency warnings --------------------------------------------
    provider_intervals = [(s.start, s.end) for s in spans if s.category == "provider_wait"]
    if len(_merge(provider_intervals)) < len(provider_intervals):
        warnings.append("provider rounds overlap: provider wait is counted once, but rounds overlap")
    if _merge(provider_intervals) and tool_union:
        overlaps = sum(
            max(0.0, min(pe, te) - max(ps, ts))
            for ps, pe in _merge(provider_intervals)
            for ts, te in tool_union
        )
        if overlaps > 0:
            warnings.append(
                f"tool spans overlap provider rounds by {_round(overlaps)} ms; provider time is "
                "attributed to provider_wait (aggregate tool span suspected)"
            )

    if not provider_records:
        missing.append("provider round spans: provider wait is unmeasured")
    if not tool_records:
        missing.append("tool call spans: tool execution is unmeasured")
    if not permission_spans:
        missing.append(
            "permission check spans: permission time is inside the tool_exec residual"
        )
    if not approval_records:
        missing.append("approval records: human wait is unmeasured")
    if tool_records and not read_keys:
        missing.append("read_key values: repeat reads are unmeasurable")

    return {
        "turn_ms": _round(turn_ms),
        "window": {"start": _iso(window[0]), "end": _iso(window[1]), "inferred": turn is None},
        "categories": categories,
        "counts": {
            "provider_calls": provider_calls,
            "provider_rounds": provider_rounds,
            "provider_retries": provider_retries,
            "tool_calls": len(tool_records),
            "calls_per_round": calls_per_round,
            "batch_size_histogram": histogram,
            "singleton_read_rounds": (
                sum(
                    1
                    for round_no, count in Counter(tool_rounds).items()
                    if count == 1
                    and next(
                        item
                        for item in tool_records
                        if item["round"] == round_no
                    )["read_only"]
                    is True
                )
                if calls_per_round is not None
                else None
            ),
            "repeat_reads": repeat_reads,
            "retried_tool_calls": sum(1 for item in tool_records if item["attempt"] > 1),
            "tool_call_sum_ms": _round(tool_sum_ms),
            "tool_span_ms": _round(tool_span_ms),
            "parallel_overlap_ms": _round(tool_sum_ms - tool_span_ms),
        },
        "approval": {
            "count": len(approval_records),
            "resolved": len(resolved),
            "pending": len(approval_records) - len(resolved),
            "wait_ms": _round(human_wait_ms),
            "share_of_tool_span": (
                round(human_wait_ms / tool_span_ms, 4) if tool_span_ms else None
            ),
            "containment_violation_ms": _round(containment_violation),
            "poll_ms": _round(poll_ms) if poll_ms else None,
            "waits_below_poll_ms": waits_below_poll if poll_ms else None,
            "timeout_ms": (
                _round(config["approval_timeout_seconds"] * 1000.0)
                if "approval_timeout_seconds" in config
                else None
            ),
        },
        "critical_path": {
            "blocking_ms": _round(blocking_ms),
            "idle_gap_ms": _round(turn_ms - blocking_ms),
            "longest_gap_ms": _round(max((gap["ms"] for gap in gaps), default=0.0)),
            "gaps": gaps,
            "ranked_categories": ranked,
        },
        "warnings": warnings,
        "missing_evidence": missing,
    }


def analyze_file(path: Path | str) -> dict[str, Any]:
    return analyze(load_trace(path))


def _summary(report: Mapping[str, Any]) -> str:
    lines = [f"turn {report['turn_ms'] / 1000.0:.3f} s  ({report['window']['start']} -> {report['window']['end']})"]
    parts = [
        f"{name} {data['ms'] / 1000.0:.3f} s ({data['share'] * 100:.1f}%)"
        for name, data in report["categories"].items()
    ]
    lines.append("  ".join(parts))
    counts = report["counts"]
    batches = counts["calls_per_round"]
    lines.append(
        f"provider calls {counts['provider_calls']} (retries {counts['provider_retries']}) | "
        f"tool calls {counts['tool_calls']} | batches {batches if batches is not None else 'unmeasured'} | "
        f"repeat reads {counts['repeat_reads']}"
    )
    approval = report["approval"]
    if approval["count"]:
        lines.append(
            f"approval waits {approval['resolved']} resolved, {approval['pending']} pending, "
            f"{approval['wait_ms'] / 1000.0:.3f} s total"
            + (
                f" (poll {approval['poll_ms'] / 1000.0:.3f} s)"
                if approval["poll_ms"]
                else " (poll interval unmeasured)"
            )
        )
    if report["warnings"]:
        lines.append("warnings: " + "; ".join(report["warnings"]))
    if report["missing_evidence"]:
        lines.append("missing: " + "; ".join(report["missing_evidence"]))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace", type=Path, help="sanitized JSONL trace for one turn")
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    args = parser.parse_args(argv)
    try:
        report = analyze_file(args.trace)
    except (OSError, TraceError) as exc:
        print(f"leo_turn_timing: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_summary(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

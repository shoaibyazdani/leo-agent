"""Behavioural evals: does LEO actually achieve the task?

``tests/`` proves the code works; this harness measures whether a turn
*achieves something* — the right tool called, with the right arguments, and an
answer that does not claim success for work that never happened. Each case is
a prompt plus a scripted model (the same pattern the chat tests use), executed
against a real ``LeoApp`` with a real database, real executor and real tools in
a throwaway workspace, then scored against explicit expectations.

The runner is honest about what it is not: it does not call a live provider,
it does not measure latency or cost quality, and a passing case proves the
*plumbing* achieved the scripted objective — not that a real model would
behave the same. Live-model runs are a later layer on the same case format.

Usage::

    python -m evals.runner                 # run every shipped case
    python -m evals.runner --filter calc   # run cases whose id contains text
    python -m evals.runner --json          # machine-readable report

Exit code is non-zero when any case fails, so CI can gate on it. The report is
written to ``evals/report.json`` every run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CASES_DIR = Path(__file__).resolve().parent / "cases"
REPORT_PATH = Path(__file__).resolve().parent / "report.json"


# --------------------------------------------------------------------------- cases

@dataclass
class Case:
    id: str
    prompt: str
    script: list[dict[str, Any]]
    expect: dict[str, Any]
    files: dict[str, str] = field(default_factory=dict)
    description: str = ""


def load_cases(directory: Path = CASES_DIR) -> list[Case]:
    cases: list[Case] = []
    if not directory.is_dir():
        return cases
    for path in sorted(directory.glob("*.json")):
        raw = json.loads(path.read_text())
        cases.append(
            Case(
                id=str(raw.get("id") or path.stem),
                prompt=str(raw["prompt"]),
                script=list(raw["script"]),
                expect=dict(raw["expect"]),
                files={str(k): str(v) for k, v in (raw.get("files") or {}).items()},
                description=str(raw.get("description") or ""),
            )
        )
    return cases


# --------------------------------------------------------------------------- scripted model

class ScriptedRouter:
    """Replay a case's script: tool calls first, then the final reply.

    The same shape the chat tests use: each step is either
    ``{"tool_calls": [{"id", "name", "arguments"}]}`` or ``{"content": "..."}``.
    Steps are consumed in order; an exhausted script fails the case loudly
    rather than improvising an answer.
    """

    def __init__(self, steps: list[dict[str, Any]]) -> None:
        self._steps = list(steps)
        self._index = 0
        self.providers: dict[str, Any] = {}

    async def complete(self, request: Any) -> Any:
        from leo.contracts import ModelResponse, Usage

        if self._index >= len(self._steps):
            raise AssertionError(
                "eval script exhausted before the turn finished; the case is "
    "misconfigured (add a final {'content': ...} step)"
            )
        step = self._steps[self._index]
        self._index += 1
        return ModelResponse(
            content=str(step.get("content") or ""),
            model="eval-scripted",
            provider="eval",
            tool_calls=list(step.get("tool_calls") or []),
            usage=Usage(input_tokens=10, output_tokens=5),
        )

    async def stream(self, request: Any):  # pragma: no cover - ask() path only
        yield ""


# --------------------------------------------------------------------------- runner

def _check_tool_called(case: Case, response: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    expected = case.expect.get("tool_called")
    if expected:
        names = [row["tool"] for row in response.get("audit_rows") or []]
        if expected not in names:
            failures.append(f"expected tool {expected!r} to run; audit recorded: {names}")
    return failures


def _check_args(case: Case, response: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    expected_args = case.expect.get("args_contain") or {}
    if expected_args:
        tool = case.expect.get("tool_called")
        row = next(
            (r for r in response.get("audit_rows") or [] if r["tool"] == tool), None
        )
        if row is None:
            failures.append(f"cannot check args: tool {tool!r} never ran")
        else:
            try:
                args = json.loads(row.get("args") or "{}")
            except (TypeError, ValueError):
                args = {}
            if not isinstance(args, dict):
                args = {}
            for key, value in expected_args.items():
                if key not in args:
                    failures.append(f"argument {key!r} missing from {tool} call")
                elif args[key] != value:
                    failures.append(
                        f"argument {key!r} was {args[key]!r}, expected {value!r}"
                    )
    return failures


def _check_reply(case: Case, response: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    needle = case.expect.get("reply_contains")
    if needle and str(needle) not in str(response.get("content") or ""):
        failures.append(f"reply does not contain {needle!r}")
    return failures


def _check_no_errors(case: Case, response: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    audit = response.get("audit_rows") or []
    if case.expect.get("no_tool_calls"):
        if audit:
            failures.append(
                "expected no tool calls; audit recorded: "
                + ", ".join(str(row["tool"]) for row in audit)
            )
        return failures
    if not case.expect.get("no_tool_errors", True):
        return failures
    for row in audit:
        if not row.get("success"):
            failures.append(
                f"tool {row.get('tool')!r} did not succeed "
                f"(decision={row.get('decision')}, error={row.get('error')})"
            )
    return failures


def _check_memory(case: Case, response: dict[str, Any]) -> list[str]:
    needle = case.expect.get("memory_stored_contains")
    if not needle:
        return []
    contents = [str(row.get("content") or "") for row in response.get("memory_rows") or []]
    if not any(str(needle).lower() in content.lower() for content in contents):
        stored = "; ".join(contents[:5]) or "(none)"
        return [f"no stored memory contains {needle!r}; stored: {stored}"]
    return []


async def run_case(case: Case, workspace: Path) -> dict[str, Any]:
    """Run one case in an isolated workspace and score it."""
    from leo.config import ModelConfig, ModelProviderConfig, Settings
    from leo.core import LeoApp

    started = time.perf_counter()
    for name, content in case.files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    settings = Settings()
    settings.max_chat_tool_rounds = 8
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    # Pin the database to this workspace explicitly. ``db.set_db_path`` is
    # process-global and sticky: without this, the first case's path is kept
    # for every later case and each case scores against every earlier case's
    # audit rows — which is exactly the kind of false result an eval harness
    # must never produce.
    from leo import db as leo_db

    leo_db.set_db_path(workspace / ".leo" / "data" / "leo.db")
    app = LeoApp(settings)
    await app.initialize()
    app.router = ScriptedRouter(case.script)
    try:
        response = await app.ask(case.prompt, channel="eval")
        # The durable audit table is the ground truth for scoring: it records
        # what actually executed, with the real arguments, decision and error —
        # unlike the reply, which is the model's own claim.
        response["audit_rows"] = [
            dict(row)
            for row in await leo_db.fetchall(
                "SELECT tool, args, success, decision, error FROM tool_calls "
                "ORDER BY created_at, id"
            )
        ]
        response["memory_rows"] = [
            dict(row)
            for row in await leo_db.fetchall(
                "SELECT content FROM memory_items ORDER BY id"
            )
        ]
    finally:
        await app.shutdown()

    failures = (
        _check_tool_called(case, response)
        + _check_args(case, response)
        + _check_reply(case, response)
        + _check_no_errors(case, response)
        + _check_memory(case, response)
    )
    return {
        "id": case.id,
        "ok": not failures,
        "failures": failures,
        "seconds": round(time.perf_counter() - started, 3),
        "tool_results": [
            {"name": item.get("name"), "arguments": item.get("arguments")}
            for item in response.get("tool_results") or []
        ],
        "audit_rows": [
            {"tool": row.get("tool"), "args": row.get("args"),
             "success": row.get("success"), "decision": row.get("decision")}
            for row in response.get("audit_rows") or []
        ],
        "reply": str(response.get("content") or "")[:400],
    }


async def run_all(filter_text: str = "") -> dict[str, Any]:
    """Run every matching case, each in its own throwaway workspace."""
    cases = [case for case in load_cases() if filter_text in case.id]
    results: list[dict[str, Any]] = []
    for case in cases:
        with tempfile.TemporaryDirectory(prefix=f"leo-eval-{case.id}-") as tmp:
            # The workspace must be outside any git checkout: file tools and the
            # database are rooted at cwd, and a repo's .git would pollute both.
            previous = os.getcwd()
            os.chdir(tmp)
            try:
                results.append(await run_case(case, Path(tmp)))
            finally:
                os.chdir(previous)
    passed = sum(1 for result in results if result["ok"])
    return {
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evals", description=__doc__)
    parser.add_argument("--filter", default="", help="only run cases whose id contains this")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    import asyncio

    report = asyncio.run(run_all(args.filter))
    REPORT_PATH.write_text(json.dumps(report, indent=2))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for result in report["results"]:
            status = "PASS" if result["ok"] else "FAIL"
            print(f"{status} {result['id']} ({result['seconds']}s)")
            for failure in result["failures"]:
                print(f"     - {failure}")
        print(
            f"{report['passed']}/{report['total']} eval cases passed "
            f"(report: {REPORT_PATH})"
        )
    return exit_code(report)


def exit_code(report: dict[str, Any]) -> int:
    """0 only when cases ran and every one passed.

    An empty case set exits 1 on purpose: a ``--filter`` typo must not turn a
    CI gate green by matching nothing ("0/0 passed" is a broken gate, not a
    vacuous success).
    """
    return 0 if report["failed"] == 0 and report["total"] > 0 else 1


if __name__ == "__main__":
    sys.exit(main())

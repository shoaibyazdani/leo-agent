"""The eval harness must hold itself to its own standard.

The shipped cases are asserted to pass here, so a case that stops matching
reality fails the unit suite and cannot rot silently in ``evals/``. A
deliberately wrong case is asserted to fail, so the scorer itself is tested —
a harness that cannot fail is not a harness.
"""

from __future__ import annotations

from evals.runner import Case, exit_code, run_all, run_case
from evals.runner import _check_reply, _check_tool_called


async def test_every_shipped_case_passes() -> None:
    report = await run_all()
    assert report["total"] >= 4, "the shipped case set must not shrink silently"
    failed = [r for r in report["results"] if not r["ok"]]
    assert not failed, f"shipped eval cases failed: {failed}"


async def test_a_wrong_expectation_fails_the_case(tmp_path) -> None:
    case = Case(
        id="self-test-wrong-tool",
        prompt="What is 21 times 2?",
        script=[
            {"tool_calls": [{"id": "c1", "name": "calculator", "arguments": {"expression": "21*2"}}]},
            {"content": "The answer is 42."},
        ],
        expect={"tool_called": "tool_that_never_runs"},
    )
    import os

    previous = os.getcwd()
    os.chdir(tmp_path)
    try:
        result = await run_case(case, tmp_path)
    finally:
        os.chdir(previous)
    assert result["ok"] is False
    assert any("tool_that_never_runs" in failure for failure in result["failures"])


def test_reply_check_is_a_plain_substring() -> None:
    case = Case(id="x", prompt="", script=[], expect={"reply_contains": "42"})
    assert _check_reply(case, {"content": "the answer is 42."}) == []
    assert _check_reply(case, {"content": "nope"}) != []


def test_tool_check_reads_the_audit_not_the_reply() -> None:
    case = Case(id="x", prompt="", script=[], expect={"tool_called": "calculator"})
    assert _check_tool_called(case, {"audit_rows": [{"tool": "calculator"}]}) == []
    assert _check_tool_called(case, {"audit_rows": []}) != []



async def test_filter_with_no_matches_is_a_failure_not_a_pass() -> None:
    """`--filter` matching nothing must exit non-zero.

    A typo in a CI gate — `--filter calculatr` — previously produced
    "0/0 eval cases passed" and exit 0: the gate passed because nothing ran.
    An empty case set is a failure of the run, not a vacuous success.
    """
    report = await run_all(filter_text="no-case-matches-this-string-xyzzy")
    assert report["total"] == 0
    assert exit_code(report) == 1

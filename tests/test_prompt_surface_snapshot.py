"""Prompt-surface token check (#213 item 8, successor issue).

The assembled system prompt and advertised tool schemas are a per-turn
cost every surface pays. This test snapshots their size per conversation
surface and fails on an unreviewed change, printing the delta, so prompt
growth is a reviewed decision instead of a silent tax. It runs in the
ordinary CI test job.

To accept an intended change, run
``python scripts/prompt_surface_snapshot.py --write`` and commit the
updated snapshot with the change.
"""

from __future__ import annotations

from leo.core.prompt_surface import (
    build_prompt_surface_snapshot,
    load_committed_snapshot,
    snapshot_deltas,
)


def test_prompt_surface_matches_the_committed_snapshot() -> None:
    committed = load_committed_snapshot()
    current = build_prompt_surface_snapshot()
    deltas = snapshot_deltas(committed, current)
    assert not deltas, (
        "prompt surface changed (unreviewed prompt/tool-schema growth):\n"
        + "\n".join(f"  {delta}" for delta in deltas)
        + "\nIf intended, run `python scripts/prompt_surface_snapshot.py "
        "--write` and commit the snapshot with the change."
    )


def test_snapshot_deltas_report_token_growth() -> None:
    committed = {
        "platform": "linux",
        "surfaces": {
            "interactive_proactive": {
                "prompt_chars": 400,
                "prompt_tokens_est": 100,
                "prompt_sha256": "a",
                "tool_count": 3,
                "tool_chars": 800,
                "tool_tokens_est": 200,
                "tools_sha256": "b",
            }
        },
    }
    current = {
        "platform": "linux",
        "surfaces": {
            "interactive_proactive": {
                "prompt_chars": 1296,
                "prompt_tokens_est": 324,
                "prompt_sha256": "c",
                "tool_count": 3,
                "tool_chars": 800,
                "tool_tokens_est": 200,
                "tools_sha256": "b",
            }
        },
    }
    deltas = snapshot_deltas(committed, current)
    assert any("prompt_tokens_est 100 -> 324 (+224)" in item for item in deltas)
    assert any("prompt_sha256 changed" in item for item in deltas)
    # Identical surfaces report nothing; a different platform does not
    # judge the tool catalogue but still judges the prompt.
    assert snapshot_deltas(committed, committed) == []
    other_platform = {
        "platform": "darwin",
        "surfaces": {
            "interactive_proactive": {
                **committed["surfaces"]["interactive_proactive"],
                "tool_count": 9,
                "tools_sha256": "z",
            }
        },
    }
    assert snapshot_deltas(committed, other_platform) == []

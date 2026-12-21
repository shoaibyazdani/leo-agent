#!/usr/bin/env python3
"""Check or deliberately update the prompt-surface snapshot.

Usage:
    python scripts/prompt_surface_snapshot.py           # print deltas, exit 1 on change
    python scripts/prompt_surface_snapshot.py --write   # record the current surface

``--write`` is the reviewed step: run it only when a prompt or tool-schema
change is intended, and commit the snapshot with the change so the token
delta is visible in the PR diff.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from leo.core.prompt_surface import (  # noqa: E402
    SNAPSHOT_PATH,
    build_prompt_surface_snapshot,
    load_committed_snapshot,
    snapshot_deltas,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="record the current prompt surface as the committed snapshot",
    )
    args = parser.parse_args()
    current = build_prompt_surface_snapshot()
    if args.write:
        SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT_PATH.write_text(
            json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(f"wrote {SNAPSHOT_PATH}")
        return 0
    deltas = snapshot_deltas(load_committed_snapshot(), current)
    if not deltas:
        print("prompt surface unchanged")
        return 0
    print("prompt surface changed:")
    for delta in deltas:
        print(f"  {delta}")
    print(
        "If this change is intended, run "
        "`python scripts/prompt_surface_snapshot.py --write` and commit the "
        "snapshot with it."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

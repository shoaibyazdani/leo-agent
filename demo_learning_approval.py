"""Live proof: approving a learning-note card now really writes the note.

Isolation is done the way LeoApp.initialize() actually honours it: call
db.set_db_path() in-process BEFORE constructing the app. Setting LEO_DB_PATH in
the environment is ignored here, and getting that wrong writes into the live
database.

    .venv/bin/python demo_learning_approval.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ["LEO_NO_NOTIFY"] = "1"

from leo import db  # noqa: E402

SANDBOX = Path(tempfile.mkdtemp(prefix="leo-demo-")) / "state.db"
db.set_db_path(SANDBOX)
assert db.database_path_configured(), "sandbox db was not wired in-process"

from leo.config import ModelConfig, ModelProviderConfig, Settings  # noqa: E402
from leo.contracts import utcnow  # noqa: E402
from leo.core import LeoApp  # noqa: E402
from leo.learning import AutoNotePolicy  # noqa: E402


def head(title: str) -> None:
    print(f"\n=== {title} ===")


async def emit_completions(app: LeoApp, count: int, conversation_id: str) -> None:
    for index in range(count):
        stamp = utcnow()
        await db.execute(
            "INSERT OR IGNORE INTO conversations(id,channel,subject,created_at,updated_at)"
            " VALUES(?,?,?,?,?)",
            (conversation_id, "chat", None, stamp, stamp),
        )
        await db.execute(
            "INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)",
            (conversation_id, "user",
             f"Remember that the deploy runbook for service {index} lives in "
             f"docs/runbooks/service-{index}.md", stamp),
        )
        await app.events.emit(
            "chat.completed", conversation_id=conversation_id, channel="chat"
        )


async def main() -> int:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", fallback="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    app = LeoApp(settings)
    await app.initialize()
    print(f"sandbox db: {db.get_db_path()}")
    try:
        if db.get_db_path() != SANDBOX:
            print("ABORT: app did not use the sandbox db")
            return 2

        app.learning.auto_policy = AutoNotePolicy(enabled=False)
        app._evolution_learning_scans = 0
        app._evolution_hooks["learning_scans"] = 0

        head("1. 200 real chat completions -> digest proposal + approval card")
        await emit_completions(app, 200, "demo-approval-proof")
        proposals = await app.learning.proposals()
        print(f"proposals: {len(proposals)}")
        for item in proposals:
            print(f"  {item['id']}  status={item['status']}  "
                  f"approval_id={item['approval_id']}")

        linked = [p for p in proposals if p.get("approval_id")]
        assert linked, "no proposal is bound to an approval card"
        proposal = linked[0]
        card = await db.fetchone(
            "SELECT id,action,risk,status FROM approvals WHERE id=?",
            (proposal["approval_id"],),
        )
        print(f"card: {card['id']} action={card['action']} "
              f"risk={card['risk']} status={card['status']}")

        head("2. Before the human tap")
        before = len(await app.memory.list(limit=500))
        print(f"memory rows: {before}")

        head("3. Human taps Approve (real executor path)")
        result = await app.operator_resolve_approval(card["id"], True)
        print(f"executor success={result.get('success')} error={result.get('error')}")

        after = await app.memory.list(limit=500)
        head("4. After the tap")
        print(f"memory rows: {len(after)} (was {before}, +{len(after) - before})")
        status = await db.fetchone(
            "SELECT status FROM approvals WHERE id=?", (card["id"],)
        )
        print(f"card status now: {status['status']}")

        head("5. A second tap must not double-write")
        again = await app.operator_resolve_approval(card["id"], True)
        rows_now = len(await app.memory.list(limit=500))
        print(f"executor success={again.get('success')} error={again.get('error')}")
        print(f"memory rows: {rows_now} "
              f"({'unchanged' if rows_now == len(after) else 'GREW - BUG'})")

        ok = len(after) > before and rows_now == len(after)
        print(f"\nRESULT: {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1
    finally:
        await app.shutdown()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

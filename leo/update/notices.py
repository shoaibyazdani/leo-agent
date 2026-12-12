"""Deliver the detached verifier's result to the chat that installed the update."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from .. import db
from ..contracts import current_turn_context, utcnow
from .receipt import ReceiptStore

_LOG = logging.getLogger(__name__)
_PREFIX = "update.notice."


async def remember(receipt_id: str) -> None:
    turn = current_turn_context()
    if not turn or turn.source != "gateway" or not turn.target:
        return
    record = {"channel": turn.channel, "target": turn.target, "thread": turn.thread_id,
              "expires": time.time() + 3600}
    try:
        await db.execute("INSERT OR IGNORE INTO kv(key,value,updated_at) VALUES(?,?,?)",
                         (_PREFIX + receipt_id, json.dumps(record), utcnow()))
    except Exception:
        _LOG.warning("Could not save update notification destination")


async def deliver(adapters) -> None:
    """Gateway and worker share the database and the update receipt directory."""
    try:
        rows = await db.fetchall("SELECT key,value FROM kv WHERE key GLOB 'update.notice.*' LIMIT 10")
        store = ReceiptStore(Path(os.getenv("LEO_HOME") or Path.home() / ".config" / "leo"))
        for row in rows:
            key, value = row["key"], row["value"]
            dest = json.loads(value)
            if time.time() > dest["expires"]:
                await db.execute("DELETE FROM kv WHERE key=?", (key,))
                continue
            adapter = adapters.get(dest["channel"])
            if not adapter:
                continue
            rid = key[len(_PREFIX):]
            path = store.path_for(rid)
            receipt = store.load(path) if path else None
            if not receipt or receipt.id != rid or receipt.outcome == "running":
                continue
            if receipt.data.get("rolled_back"):
                text = "↩️ The update failed verification and LEO rolled back."
            elif receipt.outcome == "success" and receipt.data.get("verified"):
                text = "✅ LEO restarted and passed the health check."
            else:
                text = "⚠️ LEO could not verify this update."
            claimed = await db.execute("DELETE FROM kv WHERE key=? AND value=?", (key, value))
            if not claimed.rowcount:
                continue
            extra = {}
            if dest["thread"] and getattr(adapter, "supports_threaded_text", False):
                extra["thread_id"] = dest["thread"]
            try:
                result = await asyncio.wait_for(adapter.send(
                    dest["target"], f"{text}\nReceipt {rid} · /update status", **extra,
                ), timeout=5)
                if isinstance(result, dict) and result.get("success") is False:
                    raise RuntimeError("delivery declined")
            except (Exception, asyncio.CancelledError):
                await db.execute("INSERT OR IGNORE INTO kv(key,value,updated_at) VALUES(?,?,?)",
                                 (key, value, utcnow()))
                raise
    except Exception:
        _LOG.warning("Update notification deferred")

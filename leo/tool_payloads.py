"""Keep large tool outputs once, in the same transaction and backup as chat."""

import asyncio
import hashlib
import json
import zlib

from . import db

PREVIEW = "[stored tool output] "


def _pack(raw):
    return hashlib.sha256(raw).hexdigest(), zlib.compress(raw, 3)


async def save_tool_output(conversation_id, content, metadata, created_at, limit=16384):
    raw = content.encode()
    chars = len(content)
    packed = None
    if len(raw) > limit:
        packed = await asyncio.to_thread(_pack, raw)
        content = PREVIEW + raw[:limit - len(PREVIEW)].decode(errors="ignore")
    async with db.connection() as conn:
        cursor = await conn.execute(
            "INSERT INTO messages(conversation_id,role,content,metadata,created_at) VALUES(?,?,?,?,?)",
            (conversation_id, "tool", content, json.dumps(metadata, default=str), created_at),
        )
        if packed:
            key, data = packed
            await conn.execute(
                "INSERT OR IGNORE INTO tool_payloads(digest, data) VALUES(?,?)", (key, data)
            )
            await conn.execute(
                "INSERT INTO tool_payload_links(message_id,digest,chars) VALUES(?,?,?)",
                (cursor.lastrowid, key, chars),
            )


async def restore_outputs(rows):
    """Resolve by message ID, never by a digest supplied in chat text."""
    ids = [r["id"] for r in rows if r["role"] == "tool" and r["content"].startswith(PREVIEW)]
    if not ids:
        return rows
    restored = {}
    for offset in range(0, len(ids), 256):
        batch = ids[offset:offset + 256]
        links = await db.fetchall(
            "SELECT message_id, digest FROM tool_payload_links WHERE message_id IN ("
            + ",".join("?" for _ in batch) + ")", tuple(batch),
        )
        cache = {}
        for message_id, key in links:
            if key not in cache:
                row = await db.fetchone("SELECT data FROM tool_payloads WHERE digest=?", (key,))
                if not row:
                    continue
                raw = await asyncio.to_thread(zlib.decompress, row[0])
                cache[key] = raw.decode()
            restored[message_id] = cache[key]
    return [dict(r, content=restored[r["id"]]) if r["id"] in restored else r for r in rows]

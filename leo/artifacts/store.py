"""SQLite persistence for the Artifact Library.

The ``artifacts`` table is owned by this module (its schema lives in
:mod:`leo.db`). A row is an index record over a file on disk, never a blob:
the service owns path confinement, retention policy and sharing, this store
only reads and writes rows with fixed column lists.
"""

from __future__ import annotations

from typing import Any, Mapping

from .. import db

# Every column of the contract table, in one place so a SELECT and the INSERT
# can never drift apart.
COLUMNS: tuple[str, ...] = (
    "id",
    "created_at",
    "conversation_id",
    "task_id",
    "tool_name",
    "filename",
    "mime",
    "path",
    "size",
    "sha256",
    "preview_kind",
    "retention",
    "shared_at",
    "metadata",
)

_SELECT = "SELECT " + ",".join(COLUMNS) + " FROM artifacts"


class ArtifactStore:
    """CRUD over the durable ``artifacts`` table."""

    async def get(self, artifact_id: str) -> dict[str, Any] | None:
        row = await db.fetchone(f"{_SELECT} WHERE id=?", (str(artifact_id),))
        return dict(row) if row is not None else None

    async def list(
        self,
        *,
        conversation_id: str | None = None,
        task_id: str | None = None,
        retention: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id=?")
            params.append(str(conversation_id))
        if task_id:
            clauses.append("task_id=?")
            params.append(str(task_id))
        if retention:
            clauses.append("retention=?")
            params.append(str(retention))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = await db.fetchall(
            f"{_SELECT}{where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(int(limit), 1000)), max(0, int(offset))),
        )
        return [dict(row) for row in rows]

    async def find_by_path_digest(self, path: str, sha256: str) -> dict[str, Any] | None:
        """The existing row for identical bytes at the identical path."""
        row = await db.fetchone(
            f"{_SELECT} WHERE path=? AND sha256=? ORDER BY created_at LIMIT 1",
            (str(path), str(sha256)),
        )
        return dict(row) if row is not None else None

    async def insert(self, record: Mapping[str, Any]) -> None:
        values = [record.get(column) for column in COLUMNS]
        await db.execute(
            "INSERT INTO artifacts(" + ",".join(COLUMNS) + ") VALUES("
            + ",".join("?" for _ in COLUMNS) + ")",
            tuple(values),
        )

    async def delete(self, artifact_id: str) -> bool:
        cursor = await db.execute("DELETE FROM artifacts WHERE id=?", (str(artifact_id),))
        return bool(getattr(cursor, "rowcount", 0))

    async def expired(self, retention: str, cutoff: str, limit: int = 500) -> list[dict[str, Any]]:
        """Rows of one retention class created before ``cutoff``, oldest first."""
        rows = await db.fetchall(
            f"{_SELECT} WHERE retention=? AND created_at<? "
            "ORDER BY created_at ASC, id ASC LIMIT ?",
            (str(retention), str(cutoff), max(1, min(int(limit), 5000))),
        )
        return [dict(row) for row in rows]

    async def oldest(self, limit: int = 1) -> list[dict[str, Any]]:
        rows = await db.fetchall(
            f"{_SELECT} ORDER BY created_at ASC, id ASC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [dict(row) for row in rows]

    async def stats(self) -> dict[str, int]:
        """Row count and stored bytes, for the library-wide caps."""
        row = await db.fetchone(
            "SELECT COUNT(*) AS rows, COALESCE(SUM(size), 0) AS bytes FROM artifacts"
        )
        return {
            "rows": int(row["rows"] if row is not None else 0),
            "bytes": int(row["bytes"] if row is not None else 0),
        }


__all__ = ["ArtifactStore", "COLUMNS"]

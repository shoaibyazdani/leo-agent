"""Consistent SQLite snapshots taken just before an update moves code.

A code rollback is worthless if the new code already migrated the database.
``sqlite3.Connection.backup`` copies a live database page by page under the
source's own locking (WAL included), which a plain file copy cannot promise.
The copy is then opened and integrity-checked before it is accepted: an
unreadable "backup" is worse than none, because it would be trusted during an
incident.

Retention is deliberately tiny (newest five). These files contain the whole
personal agent database, and an unbounded pile of them is both a disk and a
privacy problem.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .receipt import utc_stamp

_log = logging.getLogger("leo.update.snapshot")

KEEP_DEFAULT = 5


@dataclass(frozen=True)
class SnapshotResult:
    ok: bool
    path: Path | None = None
    size: int = 0
    reason: str = ""
    pruned: int = 0


def snapshot_dir(home: Path) -> Path:
    return Path(home) / "update-snapshots"


def _short(commit: str) -> str:
    safe = "".join(ch for ch in str(commit or "unknown") if ch.isalnum())
    return (safe[:12] or "unknown")


def snapshot_database(
    db_path: Path | None,
    home: Path,
    from_commit: str,
    *,
    keep: int = KEEP_DEFAULT,
    now: datetime | None = None,
) -> SnapshotResult:
    """Copy ``db_path`` into the snapshot dir and verify the copy.

    Returns a result instead of raising: the caller decides whether a missing
    snapshot blocks the update (it does, unless the operator passed
    ``--no-snapshot``). A source database that does not exist is a failure,
    not a silent skip - "there was nothing to back up" is an assumption the
    updater is not allowed to make during an incident.
    """
    if db_path is None:
        return SnapshotResult(False, reason="no database path is available in this process")
    source_path = Path(db_path)
    if not source_path.exists():
        return SnapshotResult(False, reason=f"database not found at {source_path}")

    directory = snapshot_dir(home)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return SnapshotResult(False, reason=f"cannot create {directory}: {exc}")

    target = directory / f"{utc_stamp(now)}_{_short(from_commit)}.db"
    if target.exists():
        target = target.with_name(f"{target.stem}-{os.getpid()}.db")

    source: sqlite3.Connection | None = None
    destination: sqlite3.Connection | None = None
    try:
        # Read-only URI: the live agent keeps writing, and the updater must not
        # be the process that checkpoints or mutates the source.
        source = sqlite3.connect(f"{source_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        destination = sqlite3.connect(str(target), timeout=30)
        source.backup(destination)
        row = destination.execute("PRAGMA integrity_check").fetchone()
        verdict = str(row[0]) if row else "no result"
        if verdict.lower() != "ok":
            raise sqlite3.DatabaseError(f"integrity_check said {verdict!r}")
    except (sqlite3.Error, OSError, ValueError) as exc:
        for handle in (source, destination):
            if handle is not None:
                try:
                    handle.close()
                except sqlite3.Error:
                    pass
        source = destination = None
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return SnapshotResult(False, reason=f"snapshot failed: {exc}")
    finally:
        for handle in (source, destination):
            if handle is not None:
                try:
                    handle.close()
                except sqlite3.Error:
                    pass

    try:
        size = target.stat().st_size
    except OSError as exc:
        return SnapshotResult(False, reason=f"snapshot written but unreadable: {exc}")

    pruned = _prune(directory, keep=max(1, int(keep)))
    return SnapshotResult(True, path=target, size=size, pruned=pruned)


def _prune(directory: Path, keep: int) -> int:
    """Keep the newest ``keep`` snapshots; never let pruning fail an update."""
    removed = 0
    try:
        snapshots = sorted(directory.glob("*.db"), key=lambda p: p.name, reverse=True)
    except OSError:
        return 0
    for stale in snapshots[keep:]:
        try:
            stale.unlink()
            removed += 1
        except OSError as exc:
            _log.warning("could not prune old snapshot %s: %s", stale, exc)
    return removed

"""Online backup and restore for LEO's single SQLite database.

Everything durable lives in one file under WAL. ``create_backup`` uses the
SQLite backup API through a separate connection, which is safe against a
running LEO: the copy is a consistent point-in-time snapshot, not a file copy,
so no lock and no stop is required. ``restore_backup`` is the dangerous
direction and behaves like it: it refuses to touch a database that looks live
(a ``-wal``/``-shm`` sidecar is present) or that already exists, unless the
operator passes ``--force``, and it verifies the source is actually a LEO
database and passes ``integrity_check`` before and after.

Backups are named ``<utc>.db`` so lexicographic order is chronological, kept in
``<db_dir>/backups/``, and pruned to a retention count — oldest first, never
the newest one.

This module does not claim disaster recovery beyond the file: it restores the
database, not the workspace, skills on disk or the private env file. Those are
documented operator responsibilities, stated here so the command never implies
more than it does.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_KEEP = 7
_SIDECARS = ("-wal", "-shm")


class BackupError(RuntimeError):
    """A backup or restore could not proceed; the message says what to do."""


def backup_dir(db_path: str | Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / "backups"


def _stamp() -> str:
    # Microsecond precision: two backups in the same second must not collide
    # on one file name. The fixed-width digits keep lexicographic order
    # identical to chronological order, which retention pruning relies on.
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f") + "Z"


def _integrity(path: Path) -> str:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = con.execute("PRAGMA integrity_check").fetchone()
    finally:
        con.close()
    return str(row[0]) if row else "unknown"


def _looks_like_leo(path: Path) -> bool:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('tasks','conversations','schedules','kv')"
        ).fetchone()
    except sqlite3.DatabaseError:
        return False
    finally:
        con.close()
    return bool(row) and int(row[0]) >= 2


def _sidecars(db_path: Path) -> list[str]:
    return [name for name in _SIDECARS if Path(str(db_path) + name).exists()]


def list_backups(db_path: str | Path) -> list[dict[str, object]]:
    """Every backup for this database, newest first."""
    directory = backup_dir(db_path)
    if not directory.is_dir():
        return []
    rows: list[dict[str, object]] = []
    for path in sorted(directory.glob("*.db"), reverse=True):
        rows.append({"path": str(path), "bytes": path.stat().st_size})
    return rows


def create_backup(db_path: str | Path, *, keep: int = DEFAULT_KEEP) -> dict[str, object]:
    """Snapshot the database to ``<db_dir>/backups/<utc>.db`` and prune old ones.

    Safe while LEO is running: the SQLite backup API copies page-by-page under
    a read lock and yields a consistent snapshot even against WAL writers.
    """
    source = Path(db_path).expanduser().resolve()
    if not source.exists():
        raise BackupError(f"no database at {source}; run leo onboard or leo doctor first")
    directory = backup_dir(source)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{_stamp()}.db"

    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

    integrity = _integrity(target)
    if integrity != "ok":
        target.unlink(missing_ok=True)
        raise BackupError(
            f"backup failed its integrity check ({integrity}); the partial file "
            "was deleted and nothing was pruned"
        )

    pruned: list[str] = []
    existing = sorted(directory.glob("*.db"))  # oldest first
    for stale in existing[:-max(1, int(keep))]:
        stale.unlink(missing_ok=True)
        pruned.append(stale.name)

    return {
        "path": str(target),
        "bytes": target.stat().st_size,
        "integrity": integrity,
        "kept": len(existing) - len(pruned),
        "pruned": pruned,
    }


def restore_backup(
    db_path: str | Path,
    backup: str | Path,
    *,
    force: bool = False,
) -> dict[str, object]:
    """Replace the live database with a backup, after the safety checks.

    Refuses when the target already exists (pass ``--force`` to overwrite) and
    when a ``-wal``/``-shm`` sidecar suggests a process still holds it —
    restoring underneath a running LEO corrupts both. The source must be a
    real LEO database and pass ``integrity_check`` before anything is touched.
    """
    target = Path(db_path).expanduser().resolve()
    source = Path(backup).expanduser().resolve()
    if not source.exists():
        raise BackupError(f"no backup file at {source}")
    if not _looks_like_leo(source):
        raise BackupError(
            f"{source.name} is not a LEO database (missing the tasks/conversations/"
            "schedules/kv tables); refusing to restore it"
        )
    integrity = _integrity(source)
    if integrity != "ok":
        raise BackupError(f"backup {source.name} failed its integrity check ({integrity})")
    live = _sidecars(target)
    if live and not force:
        raise BackupError(
            "a WAL sidecar is present (" + ", ".join(live) + "), so a process may "
            "still hold this database; stop LEO, or pass --force to restore anyway"
        )
    if target.exists() and not force:
        raise BackupError(
            f"{target} already exists; pass --force to overwrite it "
            "(stop LEO first)"
        )

    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        # The copy never touches the live file directly. sqlite3's backup API
        # reads the destination's header (page size), so a corrupt live file
        # would break the copy exactly when an operator needs it most — and
        # unlinking the live file before the copy would leave the operator
        # with NO database at all if the copy then failed (disk full, I/O
        # error). Instead: copy into a temp file in the same directory,
        # integrity-check the copy, and only then atomically replace the
        # live file. Sidecars go after the replacement succeeds; removing
        # them earlier would lose data a WAL checkpoint still holds.
        tmp = target.with_name(target.name + ".restore-tmp")
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
        copied_integrity = _integrity(tmp)
        if copied_integrity != "ok":
            tmp.unlink(missing_ok=True)
            raise BackupError(
                f"the restored copy failed its integrity check ({copied_integrity}); "
                "the live database is untouched"
            )
        os.replace(tmp, target)
        for sidecar in _sidecars(target):
            Path(sidecar).unlink(missing_ok=True)
    finally:
        src.close()

    after = _integrity(target)
    if after != "ok":
        raise BackupError(
            f"restore wrote {source.name} but the result failed its integrity "
            f"check ({after}); the database may be damaged — restore again from "
            "another backup"
        )

    counts: dict[str, int] = {}
    con = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    try:
        for table in ("tasks", "schedules", "conversations", "messages", "memory_items"):
            try:
                counts[table] = int(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            except sqlite3.DatabaseError:  # table absent in an older snapshot
                continue
    finally:
        con.close()

    return {
        "restored_from": str(source),
        "bytes": target.stat().st_size,
        "integrity": after,
        "counts": counts,
        "forced": force,
    }


__all__ = [
    "BackupError",
    "DEFAULT_KEEP",
    "backup_dir",
    "create_backup",
    "list_backups",
    "restore_backup",
]

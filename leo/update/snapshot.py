"""Consistent SQLite snapshots taken just before an update moves code.

A code rollback is worthless if the new code already migrated the database.
``sqlite3.Connection.backup`` copies a live database page by page under the
source's own locking (WAL included), which a plain file copy cannot promise.
The copy is then opened and integrity-checked before it is accepted: an
unreadable "backup" is worse than none, because it would be trusted during an
incident.

Retention is deliberately tiny (newest two automatic copies). These files contain the whole
personal agent database, and an unbounded pile of them is both a disk and a
privacy problem.
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zlib
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .receipt import utc_stamp

_log = logging.getLogger("leo.update.snapshot")

KEEP_DEFAULT = 2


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
    compress: bool = True,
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

    try:
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            raw = Path(staging) / "snapshot.db"
            with closing(sqlite3.connect(f"{source_path.resolve().as_uri()}?mode=ro", uri=True,
                                         timeout=30)) as source, closing(sqlite3.connect(raw)) as dest:
                source.backup(dest)
                dest.execute("PRAGMA journal_mode=DELETE")
            _verify(raw)
            artifact = raw
            if compress:
                artifact = raw.with_suffix(".db.gz")
                with raw.open("rb") as inp, gzip.open(artifact, "xb", compresslevel=1) as out:
                    shutil.copyfileobj(inp, out)
                with gzip.open(artifact, "rb") as archive, raw.open("rb") as original:
                    if _digest(archive) != _digest(original):
                        raise ValueError("snapshot verification failed")

            stem = f"{utc_stamp(now)}_{_short(from_commit)}"
            suffix = ".db.gz" if compress else ".db"
            for index in range(1000):
                name = stem if not index else f"{stem}-{index}"
                target = directory / (name + suffix)
                if not any((directory / (name + ext)).exists() for ext in (".db", ".db.gz")):
                    _publish(artifact, target)
                    break
            else:
                raise ValueError("too many snapshots in the same second")
            size = target.stat().st_size
    except (sqlite3.Error, OSError, EOFError, zlib.error, ValueError) as exc:
        return SnapshotResult(False, reason=f"snapshot failed: {exc}")

    pruned = _prune(directory, max(1, int(keep)), target)
    return SnapshotResult(True, path=target, size=size, pruned=pruned)


def _digest(stream) -> bytes:
    return hashlib.file_digest(stream, "sha256").digest()


def _verify(path: Path) -> None:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("SQLite integrity check failed")


def _publish(source: Path, target: Path) -> None:
    source.chmod(0o600)
    with source.open("rb") as stream:
        os.fsync(stream.fileno())
    os.link(source, target)  # Atomic publication, never overwrite another snapshot.
    if os.name == "posix":
        fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def restore_snapshot(source: Path, target: Path) -> None:
    """Stage a verified standalone DB, never replace an existing database."""
    if not source.name.endswith((".db", ".db.gz")) or _sidecars(source):
        raise ValueError("expected a standalone .db or .db.gz snapshot")
    if target.exists() or _sidecars(target):
        raise ValueError("choose a new destination without SQLite sidecars")
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        raw = Path(staging) / "restore.db"
        opener = gzip.open if source.suffix == ".gz" else open
        with opener(source, "rb") as inp, raw.open("xb") as out:
            if inp.read(16) != b"SQLite format 3\x00":
                raise ValueError("invalid SQLite header")
            out.write(b"SQLite format 3\x00")
            shutil.copyfileobj(inp, out)
        _verify(raw)
        _publish(raw, target)


def _sidecars(path: Path) -> bool:
    return any(Path(str(path) + ext).exists() for ext in ("-wal", "-shm", "-journal"))


_AUTO = re.compile(r"(\d{8}T\d{6}Z)_[a-fA-F0-9]{7,12}(?:-\d+)?\.db(?:\.gz)?")


def _prune(directory: Path, keep: int, current: Path) -> int:
    """Only rotate updater-owned names. Always protect this update's rollback."""
    removed = 0
    try:
        candidates = []
        for path in directory.iterdir():
            match = _AUTO.fullmatch(path.name)
            if match and path != current and not path.is_symlink() and path.is_file():
                try:
                    datetime.strptime(match[1], "%Y%m%dT%H%M%SZ")
                except ValueError:
                    continue
                if not _sidecars(path):
                    candidates.append((match[1], path.stat().st_mtime_ns, path))
    except OSError:
        return 0
    for _, _, stale in sorted(candidates, reverse=True)[keep - 1:]:
        try:
            if not _sidecars(stale):
                stale.unlink()
                removed += 1
        except OSError as exc:
            _log.warning("Could not prune %s: %s", stale, exc)
    return removed

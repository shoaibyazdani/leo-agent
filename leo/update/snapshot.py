"""Consistent SQLite snapshots taken just before an update moves code.

A code rollback is worthless if the new code already migrated the database.
``sqlite3.Connection.backup`` copies a live database page by page under the
source's own locking (WAL included), which a plain file copy cannot promise.
The copy is then opened and integrity-checked before it is accepted: an
unreadable "backup" is worse than none, because it would be trusted during an
incident.

Retention is deliberately tiny (newest five automatic copies). These files contain the whole
personal agent database, and an unbounded pile of them is both a disk and a
privacy problem.
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import zlib
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import space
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
    # The budget that was judged, when the space check ran: an operator should
    # see needed/available/shortfall instead of only "not enough space".
    space: dict[str, Any] | None = None


@dataclass(frozen=True)
class SnapshotInventory:
    """Bytes in the snapshot directory, one inode counted once.

    Categories are exclusive for each inode: a ``.leo-owner`` marker belongs
    to its snapshot's category, a SQLite sidecar is its own sidecar category
    while its base snapshot is classified separately, and anything under a
    staging directory is staging. Hard links (the staging file and its
    published name, a marker and its published name) share one inode and are
    therefore counted once.
    """

    managed_bytes: int = 0
    legacy_bytes: int = 0
    unknown_bytes: int = 0
    staging_bytes: int = 0
    sidecar_bytes: int = 0
    managed_files: int = 0
    legacy_files: int = 0
    unknown_files: int = 0
    staging_files: int = 0
    sidecar_files: int = 0
    error: str | None = None

    @property
    def total_bytes(self) -> int:
        return (
            self.managed_bytes + self.legacy_bytes + self.unknown_bytes
            + self.staging_bytes + self.sidecar_bytes
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "managed_bytes": self.managed_bytes,
            "legacy_bytes": self.legacy_bytes,
            "unknown_bytes": self.unknown_bytes,
            "staging_bytes": self.staging_bytes,
            "sidecar_bytes": self.sidecar_bytes,
            "managed_files": self.managed_files,
            "legacy_files": self.legacy_files,
            "unknown_files": self.unknown_files,
            "staging_files": self.staging_files,
            "sidecar_files": self.sidecar_files,
            "total_bytes": self.total_bytes,
            "error": self.error,
        }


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
    compress: bool = False,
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

    # Budget before staging: a complete database copy, the worst-case archive
    # when compression is on, the owner marker and the documented reserve.
    # Existing snapshots are not credited - pruning happens after a success.
    plan = space.plan_snapshot_space(db_path=source_path, home=Path(home), compress=compress)
    if not plan.ok:
        return SnapshotResult(
            False,
            reason=f"Insufficient snapshot space: {plan.reason()}. Nothing was copied.",
            space=plan.as_dict(),
        )

    try:
        with tempfile.TemporaryDirectory(
            prefix=space.STAGING_PREFIX, dir=directory,
        ) as staging:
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
                if _marker(target).exists() or _sidecars(target):
                    continue
                if not any((directory / (name + ext)).exists() for ext in (".db", ".db.gz")):
                    _publish(artifact, target)
                    break
            else:
                raise ValueError("too many snapshots in the same second")
            size = target.stat().st_size
            marker = Path(staging) / "owner"
            marker.write_text(_identity(target), encoding="ascii")
            _publish(marker, _marker(target))
    except (sqlite3.Error, OSError, EOFError, zlib.error, ValueError) as exc:
        if _disk_full(exc):
            need = "raw database and gzip archive simultaneously" if compress else "raw database"
            return SnapshotResult(
                False,
                reason=(
                    f"Insufficient disk space for {need} while staging the copy: "
                    "the pre-copy check passed but the filesystem filled up. "
                    "No pruning was performed; previously published snapshots "
                    "are intact."
                ),
                space=plan.as_dict(),
            )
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


def _disk_full(exc: BaseException) -> bool:
    """True when an error means the filesystem (or a quota) is exhausted.

    The pre-copy budget can be correct and the filesystem can still fill from
    another writer between the check and the write, so the failure path must
    name that honestly instead of reporting a generic snapshot error.
    """
    full_errnos = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
    if getattr(exc, "errno", None) in full_errnos:
        return True
    return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL


def _inventory_kind(path: Path, *, staged: bool) -> str:
    """Exclusive category for one regular file in the snapshot directory."""
    if staged:
        return "staging"
    name = path.name
    if name.endswith(("-wal", "-shm", "-journal")):
        return "sidecar"
    if name.endswith(".leo-owner"):
        base = path.with_name(name[: -len(".leo-owner")])
        if _AUTO.fullmatch(base.name):
            return "managed" if _managed(base) else "legacy"
        return "unknown"
    if _AUTO.fullmatch(name):
        return "managed" if _managed(path) else "legacy"
    return "unknown"


def inventory_snapshot_dir(home: Path) -> SnapshotInventory:
    """Byte accounting of the snapshot directory without following links.

    Durable names are classified before staging names, and every inode is
    counted once: a staging file hard-linked to its published name (or a
    marker linked to its snapshot's marker) must not be reported twice.
    """
    directory = snapshot_dir(home)
    durable: list[Path] = []
    staging: list[Path] = []
    errors: list[str] = []

    def on_error(exc: OSError) -> None:
        errors.append(str(exc))

    for dirpath, _dirnames, filenames in os.walk(directory, onerror=on_error):
        base = Path(dirpath)
        try:
            relative = base.relative_to(directory)
        except ValueError:
            relative = Path()
        staged = bool(relative.parts) and relative.parts[0].startswith(space.STAGING_PREFIX)
        for filename in filenames:
            (staging if staged else durable).append(base / filename)

    sizes = {kind: 0 for kind in ("managed", "legacy", "unknown", "staging", "sidecar")}
    counts = dict(sizes)
    seen: set[tuple[int, int]] = set()
    for path, staged in [(path, False) for path in durable] + [(path, True) for path in staging]:
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        key = (int(info.st_dev), int(info.st_ino))
        if key in seen:
            continue
        seen.add(key)
        kind = _inventory_kind(path, staged=staged)
        # A marker is bookkeeping for its snapshot: its bytes belong to the
        # category, but counting it as another snapshot file would mislead.
        if not path.name.endswith(".leo-owner"):
            counts[kind] += 1
        sizes[kind] += int(info.st_size)

    return SnapshotInventory(
        managed_bytes=sizes["managed"], legacy_bytes=sizes["legacy"],
        unknown_bytes=sizes["unknown"], staging_bytes=sizes["staging"],
        sidecar_bytes=sizes["sidecar"], managed_files=counts["managed"],
        legacy_files=counts["legacy"], unknown_files=counts["unknown"],
        staging_files=counts["staging"], sidecar_files=counts["sidecar"],
        error="; ".join(errors) or None,
    )


_AUTO = re.compile(r"(\d{8}T\d{6}Z)_[a-fA-F0-9]{7,12}(?:-\d+)?\.db(?:\.gz)?")


def _marker(path: Path) -> Path:
    return path.with_name(path.name + ".leo-owner")


def _identity(path: Path) -> str:
    stat = path.stat()
    return f"{path.name}:{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"


def _managed(path: Path) -> bool:
    marker = _marker(path)
    try:
        return (not path.is_symlink() and path.is_file() and not marker.is_symlink()
                and marker.is_file() and marker.stat().st_size < 512
                and marker.read_bytes() == _identity(path).encode("ascii"))
    except OSError:
        return False


def snapshot_status(home: Path, cfg) -> dict:
    """List protected exceptions without opening any database."""
    status = {"keep": cfg.snapshot_keep, "compress": cfg.snapshot_compress,
              "managed": 0, "unmanaged": [], "sidecars": []}
    directory = snapshot_dir(home)
    try:
        for path in sorted(directory.iterdir()):
            if not _AUTO.fullmatch(path.name):
                continue
            if _sidecars(path):
                status["sidecars"].append(path.name)
            elif not _managed(path):
                status["unmanaged"].append(path.name)
            else:
                status["managed"] += 1
    except FileNotFoundError:
        pass
    except OSError:
        status["unavailable"] = True
    status["bytes"] = inventory_snapshot_dir(home).as_dict()
    total, free = space.disk_usage(directory)
    status["volume"] = {"path": str(directory), "total_bytes": total, "free_bytes": free}
    return status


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
                if not _sidecars(path) and _managed(path):
                    candidates.append((match[1], path.stat().st_mtime_ns, path))
    except OSError:
        return 0
    for _, _, stale in sorted(candidates, reverse=True)[keep - 1:]:
        try:
            if not _sidecars(stale) and _managed(stale):
                stale.unlink()
                removed += 1
                _marker(stale).unlink(missing_ok=True)
        except OSError as exc:
            _log.warning("Could not prune %s: %s", stale, exc)
    return removed

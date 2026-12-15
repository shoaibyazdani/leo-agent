"""Disk-space budgeting for an update, before anything large is written.

An update writes to up to three different filesystems, and each one can fill
up separately:

* the **install root** - fetched git objects, the fast-forward checkout, a
  stash of tracked work, and a reinstall of the Python environment;
* **LEO home** - the SQLite snapshot staging copy, its optional gzip archive,
  the owner marker, receipts and parked untracked files;
* the **database volume** - SQLite WAL growth while the snapshot's read
  transaction prevents a checkpoint, and while the new code migrates.

The budget below is deliberately pessimistic. It never credits expected
compression (a gzip archive is budgeted at the raw size plus worst-case
stored-block overhead), never credits the pruning of old snapshots, and never
treats a missing estimate as zero: an estimate that could not be measured is
reported as unknown and makes the plan fail closed.

Documented reserve: every touched volume keeps :data:`RESERVE_BYTES` (256 MiB)
free after the update. The reserve covers the running service's logs, temp
files, SQLite shared-memory files and the restart's own bookkeeping - small,
unbounded writes that must not be what fills the disk. It is a constant, not a
setting: the storage settings that exist are about retention, not headroom.

All functions are pure with respect to the inputs they are given: they read
stats and disk usage, and never create, move or delete a file.
"""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

MIB = 1024 * 1024

# Headroom kept free on every volume an update touches (see module docstring).
RESERVE_BYTES = 256 * MIB

# Fixed allowance for ``uv pip install -e .`` when dependency files move. A
# reinstall is not measurable in advance; the allowance is stated in the plan
# so an operator sees it instead of it hiding inside a reserve.
DEPS_ALLOWANCE_BYTES = 512 * MIB

# Fixed allowances for a post-merge desktop rebuild when a built renderer
# exists and its sources changed. ``npm ci`` downloads and installs, a plain
# build only writes output; both are stated, never measured.
DESKTOP_CI_ALLOWANCE_BYTES = 1024 * MIB
DESKTOP_BUILD_ALLOWANCE_BYTES = 256 * MIB

# A migration may rewrite every page. While the snapshot backup holds a read
# transaction SQLite cannot checkpoint, so the WAL can grow by the whole
# database before the copy finishes. Never less than this floor.
WAL_GROWTH_FLOOR = 16 * MIB

# gzip worst case is every byte plus stored-block framing; never assume that
# a database compresses. This is an upper bound, not an expectation.
GZIP_OVERHEAD_DIVISOR = 100
GZIP_OVERHEAD_FIXED = 64 * 1024

# Room for the .leo-owner marker, directory entries and filesystem slack.
MARKER_ALLOWANCE_BYTES = 64 * 1024

# Staging directory prefix used by snapshot_database. A directory left behind
# by a killed updater is reported as staging, never as a managed snapshot.
STAGING_PREFIX = ".leo-update-staging-"

# git(*args, cwd=root) -> (returncode, stdout-or-stderr), same shape as the
# guard's runner so the manager can pass one through.
GitRunner = Callable[..., tuple[int, str]]


# ---------------------------------------------------------------------------
# volumes


def _existing_ancestor(path: Path) -> Path | None:
    """Nearest existing path at or above ``path`` (a file's own parent chain)."""
    current = Path(path)
    while True:
        try:
            if current.exists():
                return current
        except OSError:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def filesystem_id(path: Path) -> int | None:
    """Identity of the filesystem holding ``path`` (``st_dev``), or None.

    Paths that do not exist yet are judged by their nearest existing ancestor:
    the staging directory of a volume is the volume of its parent. Grouping by
    device is what keeps one filesystem from being budgeted twice under two
    different purposes (e.g. snapshots and the checkout both under /).
    """
    ancestor = _existing_ancestor(Path(path))
    if ancestor is None:
        return None
    try:
        return int(os.stat(ancestor).st_dev)
    except OSError:
        return None


def disk_usage(path: Path) -> tuple[int | None, int | None]:
    """``(total, free)`` for the filesystem holding ``path``; None if unknown.

    Only ``free`` is required from ``shutil.disk_usage`` - a fake or an odd
    platform that cannot report ``total`` still yields a usable free figure,
    while a missing free figure is unknown, never zero.
    """
    ancestor = _existing_ancestor(Path(path))
    if ancestor is None:
        return None, None
    try:
        usage = shutil.disk_usage(ancestor)
        free = int(usage.free)
    except (OSError, AttributeError, TypeError, ValueError):
        return None, None
    try:
        total: int | None = int(usage.total)
    except (AttributeError, TypeError, ValueError):
        total = None
    return total, free


# ---------------------------------------------------------------------------
# estimates


@dataclass(frozen=True)
class DatabaseFootprint:
    """Bytes the live SQLite database occupies, including its sidecars."""

    path: Path
    main: int = 0
    wal: int = 0
    shm: int = 0
    journal: int = 0

    @property
    def total(self) -> int:
        return self.main + self.wal + self.shm + self.journal

    @property
    def copy_bytes(self) -> int:
        """Upper bound for a consistent copy: every page, WAL included."""
        return self.main + self.wal

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path), "main": self.main, "wal": self.wal,
            "shm": self.shm, "journal": self.journal, "total": self.total,
            "copy": self.copy_bytes,
        }


def database_footprint(db_path: Path | None) -> DatabaseFootprint | None:
    """Size of the live database and its sidecars, or None if unreadable.

    A missing main file is unknown, not zero: the snapshot layer refuses a
    missing database on its own, and a budget must not pretend an absent file
    means there is nothing to copy.
    """
    if db_path is None:
        return None
    path = Path(db_path)
    try:
        main = os.stat(path).st_size
    except OSError:
        return None
    sizes = {"wal": 0, "shm": 0, "journal": 0}
    for suffix in sizes:
        try:
            sizes[suffix] = os.stat(f"{path}-{suffix}").st_size
        except OSError:
            sizes[suffix] = 0
    return DatabaseFootprint(path=path, main=int(main), **sizes)


def archive_worst_case(raw: int) -> int:
    """gzip archive worst case: never less than the raw copy."""
    raw = max(0, int(raw))
    return raw + raw // GZIP_OVERHEAD_DIVISOR + GZIP_OVERHEAD_FIXED


def is_disk_full(exc: BaseException) -> bool:
    """True when an error means the filesystem (or a quota) is exhausted.

    The pre-copy budget can be correct and the filesystem can still fill from
    another writer between the check and the write, so failure paths must name
    that honestly instead of reporting a generic error.
    """
    full_errnos = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
    if getattr(exc, "errno", None) in full_errnos:
        return True
    return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL


def wal_growth_estimate(footprint: DatabaseFootprint | None) -> int | None:
    """WAL headroom for one update: a full rewrite, at least the floor."""
    if footprint is None:
        return None
    return max(footprint.total, WAL_GROWTH_FLOOR)


def _tree_sizes(
    git: GitRunner, root: Path, revision: str,
) -> dict[str, tuple[str, int]] | None:
    """``path -> (blob id, size)`` for every blob in a tree, or None on error."""
    try:
        code, out = git("ls-tree", "-r", "-l", str(revision), cwd=Path(root))
    except (OSError, subprocess.SubprocessError, TypeError):
        # A runner that raises is still an unknown estimate, never zero.
        return None
    try:
        failed = int(code) != 0
    except (TypeError, ValueError):
        failed = True
    if failed:
        return None
    entries: dict[str, tuple[str, int]] = {}
    for line in str(out or "").splitlines():
        meta, sep, path = line.partition("\t")
        if not sep:
            continue
        fields = meta.split()
        if len(fields) < 4 or fields[1] != "blob":
            continue
        try:
            size = int(fields[3])
        except ValueError:
            continue
        entries[path] = (fields[2], size)
    return entries


def incoming_checkout_bytes(
    git: GitRunner, root: Path, target_ref: str,
) -> int | None:
    """Bytes the fast-forward will write: incoming blobs that differ from HEAD.

    Overwritten files are written once (git writes a new file, then renames),
    so the sum of the new blob sizes is an upper bound for the checkout. A
    path that is deleted needs nothing. None means the estimate could not be
    made - callers must treat that as unknown, not as zero.
    """
    before = _tree_sizes(git, root, "HEAD")
    after = _tree_sizes(git, root, target_ref)
    if before is None or after is None:
        return None
    total = 0
    for path, (blob, size) in after.items():
        current = before.get(path)
        if current is None or current[0] != blob:
            total += size
    return total


def stash_bytes(
    root: Path, tracked_changes: Iterable[tuple[str, str]],
) -> int:
    """Upper bound for stashing tracked work: the working files' own bytes.

    A deleted tracked path contributes zero - git records the deletion, not a
    blob. A path that vanished between status and stat is skipped for the same
    reason: there is nothing left to stash.
    """
    total = 0
    for _status, relative in tracked_changes:
        try:
            info = os.lstat(Path(root) / str(relative))
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += int(info.st_size)
    return total


def parked_bytes(root: Path, untracked: Iterable[str]) -> int:
    """Bytes moved from the checkout to the park directory under LEO home.

    A cross-device move copies before it deletes, so the bytes are budgeted on
    the destination without crediting the source.
    """
    total = 0
    for relative in untracked:
        path = Path(root) / str(relative).rstrip("/")
        try:
            if path.is_dir() and not path.is_symlink():
                for dirpath, _dirs, files in os.walk(path):
                    for name in files:
                        try:
                            total += int(os.lstat(Path(dirpath) / name).st_size)
                        except OSError:
                            continue
            else:
                total += int(os.lstat(path).st_size)
        except OSError:
            continue
    return total


# ---------------------------------------------------------------------------
# the plan


@dataclass(frozen=True)
class VolumeNeed:
    """What one filesystem must hold, and whether it can.

    ``needs`` maps a purpose to bytes; ``unknown`` names purposes that could
    not be measured. ``free`` None means the volume itself is unreadable.
    """

    path: Path
    device: int | None
    total: int | None
    free: int | None
    needs: dict[str, int] = field(default_factory=dict)
    unknown: tuple[str, ...] = ()

    @property
    def needed(self) -> int:
        return sum(self.needs.values())

    @property
    def shortfall(self) -> int | None:
        if self.free is None:
            return None
        return max(0, self.needed - self.free)

    @property
    def ok(self) -> bool:
        return self.free is not None and not self.unknown and self.needed <= self.free

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path), "device": self.device,
            "total": self.total, "free": self.free,
            "needed": self.needed, "shortfall": self.shortfall,
            "needs": dict(sorted(self.needs.items())),
            "unknown": list(self.unknown), "ok": self.ok,
        }


@dataclass(frozen=True)
class SpacePlan:
    """One budget across every volume an update touches."""

    volumes: tuple[VolumeNeed, ...] = ()

    @property
    def ok(self) -> bool:
        return all(volume.ok for volume in self.volumes)

    @property
    def complete(self) -> bool:
        """True when nothing was left unestimated."""
        return all(not volume.unknown for volume in self.volumes)

    @property
    def shortfall(self) -> int | None:
        values = [volume.shortfall for volume in self.volumes]
        if any(value is None for value in values):
            return None
        return sum(value or 0 for value in values)

    def reason(self) -> str:
        """Human explanation with needed, available and shortfall per volume."""
        if self.ok:
            return ""
        parts: list[str] = []
        for volume in self.volumes:
            if volume.ok:
                continue
            if volume.free is None:
                parts.append(
                    f"cannot determine free space for {volume.path} "
                    f"(known needs {volume.needed} bytes)"
                )
            elif volume.unknown:
                parts.append(
                    f"{volume.path}: cannot estimate {', '.join(volume.unknown)}; "
                    f"known needs {volume.needed} bytes, available {volume.free} bytes"
                )
            else:
                breakdown = ", ".join(
                    f"{name} {size}" for name, size in sorted(volume.needs.items())
                )
                parts.append(
                    f"{volume.path}: needed {volume.needed} bytes ({breakdown}), "
                    f"available {volume.free} bytes, shortfall {volume.shortfall} bytes"
                )
        return "; ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "complete": self.complete, "shortfall": self.shortfall,
            "volumes": [volume.as_dict() for volume in self.volumes],
        }


class _PlanBuilder:
    """Accumulate per-purpose needs on the filesystem each path lives on."""

    def __init__(self) -> None:
        self._volumes: dict[Any, dict[str, Any]] = {}

    def _entry(self, path: Path) -> dict[str, Any]:
        path = Path(path)
        device = filesystem_id(path)
        key: Any = ("device", device) if device is not None else ("path", str(path))
        entry = self._volumes.get(key)
        if entry is None:
            total, free = disk_usage(path)
            entry = {
                "path": path, "device": device, "total": total, "free": free,
                "needs": {}, "unknown": [],
            }
            self._volumes[key] = entry
        return entry

    def add(self, path: Path, purpose: str, amount: int | None) -> None:
        entry = self._entry(path)
        if amount is None:
            if purpose not in entry["unknown"]:
                entry["unknown"].append(purpose)
            return
        entry["needs"][purpose] = entry["needs"].get(purpose, 0) + max(0, int(amount))

    def reserve(self, path: Path) -> None:
        """Keep the documented reserve free - once per filesystem, not per purpose."""
        self._entry(path)["needs"].setdefault("reserve", RESERVE_BYTES)

    def build(self) -> SpacePlan:
        volumes = tuple(
            VolumeNeed(
                path=entry["path"], device=entry["device"], total=entry["total"],
                free=entry["free"], needs=dict(entry["needs"]),
                unknown=tuple(entry["unknown"]),
            )
            for entry in self._volumes.values()
        )
        return SpacePlan(volumes=volumes)


def _add_snapshot_needs(
    builder: _PlanBuilder, footprint: DatabaseFootprint | None, *,
    home: Path, compress: bool,
) -> None:
    """Budget the staging copy: raw database, worst-case archive, marker."""
    builder.reserve(home)
    if footprint is None:
        builder.add(home, "database copy", None)
        builder.add(home, "SQLite WAL growth", None)
        return
    builder.add(home, "database copy", footprint.copy_bytes)
    if compress:
        # The raw copy and the archive exist at the same time while the
        # archive is written and verified; compression is never credited.
        builder.add(home, "temporary gzip space", archive_worst_case(footprint.copy_bytes))
    builder.add(home, "owner marker", MARKER_ALLOWANCE_BYTES)
    builder.reserve(footprint.path)
    wal = wal_growth_estimate(footprint)
    if wal is None:
        builder.add(footprint.path, "SQLite WAL growth", None)
    else:
        builder.add(footprint.path, "SQLite WAL growth", wal)


def plan_snapshot_space(
    *, db_path: Path | None, home: Path, compress: bool = False,
) -> SpacePlan:
    """Budget one snapshot publication on the volumes it actually writes.

    The copy is staged under LEO home; WAL growth belongs to the database's
    own volume. They coincide when home and the database share a filesystem,
    and the builder then sums both needs there instead of counting it twice
    as two filesystems.
    """
    builder = _PlanBuilder()
    _add_snapshot_needs(
        builder, database_footprint(db_path), home=Path(home), compress=compress,
    )
    return builder.build()


def plan_update_space(
    *,
    root: Path,
    home: Path,
    db_path: Path | None,
    snapshot: bool = True,
    compress: bool = False,
    git: GitRunner | None = None,
    target_ref: str | None = None,
    tracked_changes: Iterable[tuple[str, str]] = (),
    untracked_collisions: Iterable[str] = (),
    deps_moved: bool = False,
    extra_writes: Iterable[tuple[Path, str, int]] = (),
) -> SpacePlan:
    """Budget a whole update before it stages, parks or merges anything.

    ``snapshot`` False is ``--no-snapshot``: no database copy or archive is
    budgeted, but WAL growth still is when a database path is known - the
    update itself may migrate the database. ``target_ref``/``git`` enable the
    checkout estimate; without them the checkout is unknown and the plan
    fails closed rather than assuming it is free. ``extra_writes`` lets the
    caller charge allowances it owns (desktop rebuild, package caches) to the
    filesystem each path actually lives on.
    """
    builder = _PlanBuilder()
    builder.reserve(Path(root))
    builder.reserve(Path(home))

    footprint = database_footprint(db_path)
    if snapshot:
        _add_snapshot_needs(builder, footprint, home=Path(home), compress=compress)
    elif db_path is not None:
        if footprint is None:
            builder.add(Path(db_path), "SQLite WAL growth", None)
        else:
            builder.add(footprint.path, "SQLite WAL growth", wal_growth_estimate(footprint))
    # db_path None: this process knows no database, so there is no WAL to
    # estimate. That is not applicable, not a zero and not an unknown - a
    # required snapshot is refused by the snapshot layer with its own reason.

    tracked = tuple(tracked_changes)
    if git is not None and target_ref:
        checkout = incoming_checkout_bytes(git, Path(root), str(target_ref))
    else:
        checkout = None
    builder.add(Path(root), "incoming checkout", checkout)
    if tracked:
        builder.add(Path(root), "stash of local changes", stash_bytes(Path(root), tracked))
    parked = parked_bytes(Path(root), untracked_collisions)
    if parked:
        builder.add(Path(home), "parked untracked files", parked)
    if deps_moved:
        builder.add(Path(root), "dependency reinstall (allowance)", DEPS_ALLOWANCE_BYTES)
    for path, purpose, amount in extra_writes:
        builder.add(Path(path), str(purpose), int(amount))
    return builder.build()

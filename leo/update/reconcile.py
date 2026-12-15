"""Read-only preview of legacy snapshot reconciliation.

The snapshot directory accumulates files the updater itself would never
publish: copies from older versions without a ``.leo-owner`` marker, operator
backups with arbitrary names, SQLite sidecars, hard-linked staging leftovers
and snapshots whose marker no longer matches the file. Pruning stays
deliberately conservative - it rotates only marker-verified files - so those
copies remain until a human decides what to do with them.

This module answers one question without doing any of it: *which copies would
a reconciled retention window keep, and which ones would it propose to
remove?* Every function here only reads directory entries, stats and markers.
Nothing is renamed, linked, adopted, deleted or pruned, and no retention
setting is changed. A later apply step would have to revalidate this preview,
which is why the preview records the identity it saw.

Rules (all fail-closed):

* Only a top-level name the pruner's own pattern recognizes, with a valid
  timestamp in the name, can enter the window. The timestamp is the *proven*
  creation time; ``mtime`` is not, because a copy or restore rewrites it.
* A file is eligible only when it is marker-verified managed, or when the
  caller explicitly confirms a markerless legacy copy (:param:`confirmed_legacy`).
  Confirmation is a read-only input: no marker is written.
* Sidecars, hard links (``nlink > 1``), symlinks, staging leftovers, arbitrary
  names and files whose marker no longer matches are preserved, never proposed
  for removal. A changed identity invalidates the whole preview instead of
  producing a plan from stale evidence. Every name is judged on its own:
  sharing an inode with an already-seen name never skips the identity check,
  because a marker identity embeds the file name. The reported inventory is
  what counts an inode once.
* The current rollback is protected and counts once toward ``keep``, exactly
  like :func:`leo.update.snapshot._prune`'s ``current`` argument.
* Ties on the proven timestamp are ordered by numeric collision suffix
  descending - the publisher appends ``-1``, ``-2`` ... in creation order, so
  ``-10`` is newer than ``-2`` - then by name ascending. Every tie is
  deterministic.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import snapshot, space

# Reuse the pruner's vocabulary: a name the pruner would not recognize can
# never be part of a retention proposal.
_AUTO = snapshot._AUTO
_STAGING_PREFIX = space.STAGING_PREFIX
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
_COLLISION = re.compile(r"-(\d+)\.db(?:\.gz)?$")


def _collision_index(name: str) -> int:
    """Numeric ``-N`` collision suffix of a snapshot name (0 for the base)."""
    match = _COLLISION.search(name)
    return int(match[1]) if match else 0


@dataclass(frozen=True)
class SnapshotCandidate:
    """One file eligible for the reconciled retention window."""

    path: Path
    created: datetime
    size: int
    inode: tuple[int, int]
    kind: str  # "managed" (marker-verified) or "legacy" (explicitly confirmed)
    confirmed_legacy: bool = False
    current: bool = False

    @property
    def name(self) -> str:
        return self.path.name

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "created": self.created.isoformat(),
            "size": self.size,
            "device": self.inode[0],
            "inode": self.inode[1],
            "kind": self.kind,
            "confirmed_legacy": self.confirmed_legacy,
            "current": self.current,
        }


@dataclass(frozen=True)
class PreservedFile:
    """A file the preview never proposes to remove, and why.

    One entry per directory name: two hard links to one inode are still two
    names with their own identities. ``size`` is per entry; the preview's
    ``inventory`` is the authoritative one-inode-once byte accounting.
    """

    path: Path
    reason: str  # staging | linked | sidecar | marker | changed | legacy | unknown
    size: int

    @property
    def name(self) -> str:
        return self.path.name

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "path": str(self.path),
                "reason": self.reason, "size": self.size}


@dataclass(frozen=True)
class ReconciliationPreview:
    """The proposal, or an invalidated preview with the reason.

    ``survivors`` is the keep window itself; ``preserved`` files also stay on
    disk but are outside the window (they are never proposed for removal).
    When ``ok`` is false both proposal lists are empty: an invalid preview
    must not look like a plan.
    """

    ok: bool
    reason: str = ""
    keep: int = snapshot.KEEP_DEFAULT
    survivors: tuple[SnapshotCandidate, ...] = ()
    proposed_removals: tuple[SnapshotCandidate, ...] = ()
    preserved: tuple[PreservedFile, ...] = ()
    unmatched_confirmations: tuple[str, ...] = ()
    inventory: snapshot.SnapshotInventory = field(
        default_factory=snapshot.SnapshotInventory,
    )

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "keep": self.keep,
            "survivors": [item.as_dict() for item in self.survivors],
            "proposed_removals": [item.as_dict() for item in self.proposed_removals],
            "preserved": [item.as_dict() for item in self.preserved],
            "unmatched_confirmations": list(self.unmatched_confirmations),
            "inventory": self.inventory.as_dict(),
        }


def preview_snapshot_reconciliation(
    home: Path,
    *,
    keep: int = snapshot.KEEP_DEFAULT,
    current: Path | str | None = None,
    confirmed_legacy: Iterable[Path | str] = (),
    inventory: snapshot.SnapshotInventory | None = None,
) -> ReconciliationPreview:
    """Preview a reconciled retention window over raw and gzip snapshots.

    ``current`` is the rollback snapshot of the running version, if known; it
    is matched by file name inside the snapshot directory and is counted once
    toward ``keep``. ``confirmed_legacy`` names markerless copies the operator
    explicitly confirmed as snapshots; only their names are read. ``inventory``
    lets a caller pass an accounting it already has; by default the directory
    is inventoried here.

    Read-only: no file or directory is created, renamed, linked or removed.
    """
    keep = max(1, int(keep))
    directory = snapshot.snapshot_dir(home)
    confirmed = {Path(item).name for item in confirmed_legacy}
    current_name = Path(current).name if current is not None else None
    if inventory is None:
        inventory = snapshot.inventory_snapshot_dir(home)

    preserved: list[PreservedFile] = []
    eligible: list[SnapshotCandidate] = []
    errors: list[str] = []
    invalid: list[str] = []
    changed: list[str] = []
    present: set[str] = set()

    def preserve(path: Path, reason: str, size: int) -> None:
        preserved.append(PreservedFile(path=path, reason=reason, size=size))

    def on_error(exc: OSError) -> None:
        errors.append(str(exc))

    for dirpath, _dirnames, filenames in os.walk(
        directory, onerror=on_error, followlinks=False,
    ):
        base = Path(dirpath)
        try:
            relative = base.relative_to(directory)
        except ValueError:
            relative = Path()
        top_level = not relative.parts
        staged = bool(relative.parts) and relative.parts[0].startswith(_STAGING_PREFIX)
        for filename in sorted(filenames):
            path = base / filename
            present.add(filename)
            try:
                info = os.lstat(path)
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                continue
            if not stat.S_ISREG(info.st_mode):
                # A symlink (or any special file) is never followed or judged
                # by the name it points at.
                preserve(
                    path, "linked" if stat.S_ISLNK(info.st_mode) else "unknown",
                    int(info.st_size),
                )
                continue
            key = (int(info.st_dev), int(info.st_ino))
            # No inode dedupe here: a marker identity includes the file name,
            # so every name must be judged against its own marker even when a
            # twin name shared the inode first. Byte accounting stays
            # one-inode-once in the inventory, not in this per-name report.
            size = int(info.st_size)
            if staged:
                preserve(path, "staging", size)
                continue
            if not top_level:
                preserve(path, "unknown", size)  # never judge a nested file by name
                continue
            name = path.name
            if name.endswith(_SIDECAR_SUFFIXES):
                preserve(path, "sidecar", size)
                continue
            if name.endswith(".leo-owner"):
                preserve(path, "marker", size)
                continue
            match = _AUTO.fullmatch(name)
            if match is None:
                preserve(path, "unknown", size)
                continue
            try:
                created = datetime.strptime(match[1], _TIME_FORMAT).replace(
                    tzinfo=timezone.utc,
                )
            except ValueError:
                preserve(path, "unknown", size)  # unproven time, not a candidate
                continue
            marker_present = os.path.lexists(snapshot._marker(path))
            if marker_present and not snapshot._managed(path):
                # Identity is judged before sidecars or links: a changed file
                # must invalidate the preview even when it is also preserved
                # for another reason (sidecar, hard link).
                preserve(path, "changed", size)
                changed.append(name)
                continue
            if snapshot._sidecars(path):
                # A snapshot with live sidecars is not a standalone rollback
                # and restoring it is refused; keep it for a human.
                preserve(path, "sidecar", size)
                continue
            if info.st_nlink > 1:
                # Another name shares these bytes; removing one link frees
                # nothing and the other name may be in active use.
                preserve(path, "linked", size)
                continue
            if marker_present:
                kind, confirmed_legacy = "managed", False
            elif name in confirmed:
                kind, confirmed_legacy = "legacy", True
            else:
                preserve(path, "legacy", size)  # manual copy, preserved by default
                continue
            eligible.append(SnapshotCandidate(
                path=path, created=created, size=size, inode=key, kind=kind,
                confirmed_legacy=confirmed_legacy, current=name == current_name,
            ))

    if current_name is not None and not any(item.current for item in eligible):
        # A rollback the caller named but the preview cannot protect is a
        # broken premise, not something to silently drop from the window.
        invalid.append(f"current rollback {current_name!r} is not an eligible snapshot")

    # Newest first by proven creation time. Within one timestamp the numeric
    # collision suffix decides (-10 is newer than -2), then name ascending;
    # three stable passes keep every tie deterministic.
    ordered = sorted(eligible, key=lambda item: item.name)
    ordered.sort(key=lambda item: _collision_index(item.name), reverse=True)
    ordered.sort(key=lambda item: item.created, reverse=True)

    if any(item.current for item in ordered):
        current_item = next(item for item in ordered if item.current)
        others = [item for item in ordered if not item.current]
        keep_window = [current_item, *others[: keep - 1]]
    else:
        keep_window = ordered[:keep]

    kept_names = {item.name for item in keep_window}
    survivors = tuple(item for item in ordered if item.name in kept_names)
    removals = tuple(item for item in ordered if item.name not in kept_names)

    reasons: list[str] = []
    if inventory.error:
        reasons.append(f"snapshot inventory failed: {inventory.error}")
    for error in errors:
        if error == inventory.error:
            continue  # the inventory already named this failed scan
        reasons.append(error)
    reasons.extend(invalid)
    if changed:
        reasons.append("changed snapshot identity: " + ", ".join(sorted(changed)))
    ok = not reasons

    return ReconciliationPreview(
        ok=ok,
        reason="; ".join(reasons),
        keep=keep,
        survivors=survivors if ok else (),
        proposed_removals=removals if ok else (),
        preserved=tuple(sorted(preserved, key=lambda item: item.name)),
        unmatched_confirmations=tuple(sorted(name for name in confirmed if name not in present)),
        inventory=inventory,
    )

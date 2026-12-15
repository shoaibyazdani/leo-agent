"""Legacy snapshot reconciliation preview: read-only, fail-closed proposals.

Every case is synthetic and isolated under ``tmp_path``. The preview must
never adopt, rename, link or delete anything: the tests check both the
proposal and that the directory is byte-for-byte unchanged afterwards.
"""

from __future__ import annotations

import errno
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from leo.update import reconcile, snapshot

MOMENT = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# helpers


def _home(tmp_path: Path) -> Path:
    return tmp_path / "home"


def _directory(tmp_path: Path) -> Path:
    directory = snapshot.snapshot_dir(_home(tmp_path))
    directory.mkdir(parents=True)
    return directory


def _stamp(index: int) -> str:
    return (MOMENT + timedelta(minutes=index)).strftime("%Y%m%dT%H%M%SZ")


def _copy(
    directory: Path, index: int, commit: str, *, gz: bool = False, marker: bool = True,
) -> Path:
    path = directory / f"{_stamp(index)}_{commit}.db{'.gz' if gz else ''}"
    path.write_bytes(f"snapshot copy {index}".encode())
    if marker:
        snapshot._marker(path).write_text(snapshot._identity(path), encoding="ascii")
    return path


def _state(directory: Path) -> list[tuple[str, int, int, int, bytes | None]]:
    """Names, inodes, sizes, mtimes and contents - no atime (reads may touch it)."""
    result = []
    for path in sorted(directory.iterdir()):
        info = path.lstat()
        content = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        result.append((path.name, info.st_ino, info.st_size, info.st_mtime_ns, content))
    return result


def _proposed(preview: reconcile.ReconciliationPreview) -> set[str]:
    return {item.name for item in preview.survivors} | {
        item.name for item in preview.proposed_removals
    }


# ---------------------------------------------------------------------------
# acceptance: 8 eligible copies, 4 explicit legacy confirmations, keep=5


def test_eight_eligible_with_four_legacy_confirmations_keep_five(tmp_path):
    directory = _directory(tmp_path)
    managed = [_copy(directory, index, f"aaaaaa{index}") for index in (0, 2, 4, 6)]
    legacy = [
        _copy(directory, index, f"bbbbbb{index}", marker=False)
        for index in (1, 3, 5, 7)
    ]
    before = _state(directory)

    preview = reconcile.preview_snapshot_reconciliation(
        _home(tmp_path), keep=5, confirmed_legacy=legacy,
    )

    assert preview.ok, preview.reason
    assert len(preview.survivors) == 5
    assert len(preview.proposed_removals) == 3
    # Newest five by proven creation time: indices 7, 6, 5, 4, 3.
    assert [item.name for item in preview.survivors] == [
        legacy[3].name, managed[3].name, legacy[2].name, managed[2].name, legacy[1].name,
    ]
    # Confirmation is not adoption: no marker appears for a legacy copy.
    assert not any(snapshot._marker(path).exists() for path in legacy)
    assert _state(directory) == before


def test_current_rollback_counts_once_toward_keep(tmp_path):
    directory = _directory(tmp_path)
    copies = [_copy(directory, index, f"cccccc{index}") for index in range(6)]

    preview = reconcile.preview_snapshot_reconciliation(
        _home(tmp_path), keep=5, current=copies[0],
    )

    assert preview.ok, preview.reason
    assert len(preview.survivors) == 5  # not 6: current is inside the window
    assert sum(item.current for item in preview.survivors) == 1
    assert copies[0].name in {item.name for item in preview.survivors}
    # The protected oldest copy displaces the fifth-newest other copy.
    assert [item.name for item in preview.proposed_removals] == [copies[1].name]


def test_missing_current_rollback_invalidates_the_preview(tmp_path):
    directory = _directory(tmp_path)
    _copy(directory, 0, "dddddd0")

    preview = reconcile.preview_snapshot_reconciliation(
        _home(tmp_path), keep=5, current=directory / "20260101T000000Z_abcdef1.db",
    )

    assert not preview.ok
    assert "current rollback" in preview.reason
    assert preview.survivors == () and preview.proposed_removals == ()


# ---------------------------------------------------------------------------
# proven creation time, deterministic ties


def test_proven_creation_time_not_mtime_and_ties_are_deterministic(tmp_path):
    directory = _directory(tmp_path)
    old = _copy(directory, 0, "eeeeee0", marker=False)
    new = _copy(directory, 5, "eeeeee5", marker=False)
    # mtimes lie: the older copy looks newer and vice versa. A marker would
    # record the mtime, so these are legacy copies confirmed by the caller.
    os.utime(old, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))
    os.utime(new, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))

    preview = reconcile.preview_snapshot_reconciliation(
        _home(tmp_path), keep=1, confirmed_legacy=[old, new],
    )
    assert [item.name for item in preview.survivors] == [new.name]

    # Same proven second: the publisher's -N suffix grows in creation order,
    # so the numeric suffix - not the name text - decides (-10 beats -2).
    base = _copy(directory, 9, "fffffff", marker=False)
    suffix_one = _copy(directory, 9, "fffffff-1", marker=False)
    suffix_two = _copy(directory, 9, "fffffff-2", marker=False)
    suffix_ten = _copy(directory, 9, "fffffff-10", marker=False)

    confirmed = [old, new, base, suffix_one, suffix_two, suffix_ten]
    first = reconcile.preview_snapshot_reconciliation(
        _home(tmp_path), keep=1, confirmed_legacy=confirmed,
    )
    second = reconcile.preview_snapshot_reconciliation(
        _home(tmp_path), keep=1, confirmed_legacy=confirmed,
    )
    assert [item.name for item in first.survivors] == [suffix_ten.name]
    assert base.name not in {item.name for item in first.survivors}
    assert first.as_dict() == second.as_dict()
    survivor = first.as_dict()["survivors"][0]
    assert (survivor["device"], survivor["inode"]) == (
        suffix_ten.stat().st_dev, suffix_ten.stat().st_ino,
    )


# ---------------------------------------------------------------------------
# preserved files and invalidating evidence


def test_changed_identity_invalidates_and_is_preserved(tmp_path):
    directory = _directory(tmp_path)
    copy = _copy(directory, 0, "abcdef0")
    copy.write_bytes(b"replaced after the marker was written")

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=5)

    assert not preview.ok
    assert "changed snapshot identity" in preview.reason
    assert preview.survivors == () and preview.proposed_removals == ()
    changed = [item for item in preview.preserved if item.reason == "changed"]
    assert [item.name for item in changed] == [copy.name]
    assert copy.read_bytes() == b"replaced after the marker was written"


def test_changed_identity_behind_sidecar_still_invalidates(tmp_path):
    directory = _directory(tmp_path)
    copy = _copy(directory, 0, "abcdef0")
    Path(str(copy) + "-wal").write_bytes(b"wal")
    copy.write_bytes(b"replaced after the marker was written")

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=5)

    assert not preview.ok
    assert "changed snapshot identity" in preview.reason
    assert preview.survivors == () and preview.proposed_removals == ()
    assert [item.reason for item in preview.preserved if item.name == copy.name] == ["changed"]


def test_changed_identity_behind_hard_link_still_invalidates(tmp_path):
    directory = _directory(tmp_path)
    copy = _copy(directory, 0, "abcdef0")
    os.link(copy, directory / "operator-hard-link.db")
    copy.write_bytes(b"replaced after the marker was written")

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=5)

    assert not preview.ok
    assert "changed snapshot identity" in preview.reason
    assert preview.survivors == () and preview.proposed_removals == ()
    assert [item.reason for item in preview.preserved if item.name == copy.name] == ["changed"]


@pytest.mark.parametrize("twin", ["0-manual.db", "20261214T120000Z_abcdef0.db"])
def test_changed_identity_behind_hard_link_invalidates_when_twin_sorts_first(
    tmp_path, twin,
):
    directory = _directory(tmp_path)
    copy = _copy(directory, 0, "abcdef0")
    os.link(copy, directory / twin)  # both twins sort before the snapshot name
    copy.write_bytes(b"replaced after the marker was written")

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=5)

    assert not preview.ok
    assert "changed snapshot identity" in preview.reason
    assert copy.name in preview.reason
    assert preview.survivors == () and preview.proposed_removals == ()
    # The snapshot name is judged against its own marker, not skipped
    # because its inode was already reported under the twin name.
    assert [item.reason for item in preview.preserved if item.name == copy.name] == ["changed"]


def test_manual_linked_unknown_and_sidecar_files_are_preserved(tmp_path):
    directory = _directory(tmp_path)
    manual = directory / "manual-backup.db"
    manual.write_bytes(b"operator backup")
    unknown = directory / "not-a-snapshot.txt"
    unknown.write_bytes(b"unrelated")
    sidecar = directory / "old.db.gz-wal"
    sidecar.write_bytes(b"sidecar")
    with_sidecar = _copy(directory, 2, "aaaaaa2")
    Path(str(with_sidecar) + "-wal").write_bytes(b"live wal")
    linked = _copy(directory, 3, "aaaaaa3")
    linked_twin = directory / f"{_stamp(3)}_aaaaaa3-1.db"
    os.link(linked, linked_twin)
    target = _copy(directory, 4, "aaaaaa4")
    symlink = directory / f"{_stamp(4)}_aaaaaa4-link.db"
    symlink.symlink_to(target)
    orphan_marker = directory / "gone.db.leo-owner"
    orphan_marker.write_text("orphan", encoding="ascii")

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=5)

    assert preview.ok, preview.reason
    reasons = {item.name: item.reason for item in preview.preserved}
    assert reasons[manual.name] == "unknown"
    assert reasons[unknown.name] == "unknown"
    assert reasons[sidecar.name] == "sidecar"
    assert reasons[with_sidecar.name] == "sidecar"
    assert reasons[symlink.name] == "linked"
    assert reasons[orphan_marker.name] == "marker"
    # The hard-linked names share bytes but are reported per name; neither
    # is ever proposed for removal.
    linked_names = {item.name for item in preview.preserved if item.reason == "linked"}
    assert {linked.name, linked_twin.name} <= linked_names
    assert not ({linked.name, linked_twin.name} & _proposed(preview))
    assert _proposed(preview) == {target.name}


def test_failed_inventory_scan_invalidates_the_preview(tmp_path, monkeypatch):
    _directory(tmp_path)

    def failing_walk(directory, onerror=None, followlinks=False):
        if onerror is not None:
            onerror(OSError("permission denied while scanning"))
        return iter(())

    monkeypatch.setattr(reconcile.os, "walk", failing_walk)
    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path))

    assert not preview.ok
    assert "permission denied while scanning" in preview.reason
    assert preview.survivors == () and preview.proposed_removals == ()


def test_unknown_bytes_are_accounted_and_never_eligible(tmp_path):
    directory = _directory(tmp_path)
    manual = directory / "manual-backup.db"
    manual.write_bytes(b"operator backup")
    _copy(directory, 0, "abcdef0")

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=1)

    assert preview.ok
    assert preview.inventory.unknown_files == 1
    assert preview.inventory.unknown_bytes == len(b"operator backup")
    assert _proposed(preview) == {"20261215T120000Z_abcdef0.db"}


# ---------------------------------------------------------------------------
# raw and gzip, legacy by default, keep floor


def test_raw_and_gzip_snapshots_are_both_previewed(tmp_path):
    directory = _directory(tmp_path)
    raw = _copy(directory, 0, "abcdef0")
    gz = _copy(directory, 1, "abcdef1", gz=True)

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=1)

    assert preview.ok
    assert [item.name for item in preview.survivors] == [gz.name]
    assert [item.name for item in preview.proposed_removals] == [raw.name]


def test_unconfirmed_legacy_is_preserved_and_does_not_consume_keep(tmp_path):
    directory = _directory(tmp_path)
    managed = [_copy(directory, index, f"aaaaaa{index}") for index in (2, 4, 6)]
    legacy = [
        _copy(directory, index, f"bbbbbb{index}", marker=False) for index in (5, 7)
    ]

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=2)

    assert preview.ok
    assert [item.name for item in preview.survivors] == [managed[2].name, managed[1].name]
    assert [item.name for item in preview.proposed_removals] == [managed[0].name]
    reasons = {item.name: item.reason for item in preview.preserved}
    assert reasons[legacy[0].name] == reasons[legacy[1].name] == "legacy"


def test_keep_is_at_least_one_and_bad_stamps_are_preserved(tmp_path):
    directory = _directory(tmp_path)
    first = _copy(directory, 0, "aaaaaa0")
    second = _copy(directory, 1, "aaaaaa1")
    bogus = directory / "20261340T250000Z_abcdef1.db"  # matches the name, no such date
    bogus.write_bytes(b"unproven creation time")

    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path), keep=0)

    assert preview.keep == 1
    assert [item.name for item in preview.survivors] == [second.name]
    assert [item.name for item in preview.proposed_removals] == [first.name]
    assert {item.name: item.reason for item in preview.preserved}[bogus.name] == "unknown"


def test_missing_snapshot_directory_reports_one_scan_error(tmp_path):
    preview = reconcile.preview_snapshot_reconciliation(_home(tmp_path))

    assert not preview.ok
    assert preview.reason.count(os.strerror(errno.ENOENT)) == 1
    assert preview.survivors == () and preview.proposed_removals == ()


def test_unmatched_confirmation_is_reported_without_invalidating(tmp_path):
    directory = _directory(tmp_path)
    _copy(directory, 0, "abcdef0")

    preview = reconcile.preview_snapshot_reconciliation(
        _home(tmp_path), keep=5, confirmed_legacy=["missing.db"],
    )

    assert preview.ok
    assert preview.unmatched_confirmations == ("missing.db",)

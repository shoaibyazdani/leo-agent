"""Update-space budgeting regressions.

Every case is isolated under ``tmp_path`` with synthetic SQLite databases:
refusal before any copy, the exact boundary, unavailable statistics, separate
volumes, a filesystem that fills after the check, ten normal cycles with
keep=5, and the guarantee that a failed snapshot never prunes the latest good
rollback or touches files the updater does not own.
"""

from __future__ import annotations

import errno
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from leo.update import snapshot, space
from leo.update import manager as manager_module
from leo.update.manager import UpdateDeps, UpdateManager
from leo.update.receipt import ReceiptStore

MOMENT = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# helpers


def _make_db(path: Path, rows: int = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.executemany(
            "INSERT INTO sample VALUES (?)", [(f"row-{i}",) for i in range(rows)],
        )
        connection.commit()
    return path


def _fake_usage(free: int, total: int = 10**12):
    return lambda _path: SimpleNamespace(total=total, free=free)


def _git_map(overrides=None, calls=None):
    mapping = {
        ("rev-parse", "--abbrev-ref", "HEAD"): (0, "main"),
        ("status", "--porcelain"): (0, ""),
        ("fetch", "--quiet", "origin", "main"): (0, ""),
        ("rev-parse", "origin/main"): (0, "b" * 40),
        ("rev-parse", "HEAD"): (0, "a" * 40),
        ("rev-list", "--count", "HEAD..origin/main"): (0, "0"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/main"): (0, ""),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, ""),
        ("diff", "--name-only", "HEAD..origin/main"): (0, ""),
        ("merge", "--ff-only", "origin/main"): (0, "Fast-forward"),
    }
    mapping.update(overrides or {})

    def fake_git(*args, cwd):
        if calls is not None:
            calls.append(args)
        return mapping.get(args, (0, ""))

    return fake_git


def _manager(root: Path, home: Path, git, **overrides) -> UpdateManager:
    values = {
        "install_root": root,
        "home": home,
        "git": git,
        "restart_targets": lambda: ([], "none"),
        "spawn_restart": lambda units, delay: False,
        "db_path": lambda: None,
        "which": lambda name: None,
    }
    values.update(overrides)
    return UpdateManager(UpdateDeps(**values))


def _root(tmp_path: Path) -> Path:
    path = tmp_path / "install"
    (path / ".git").mkdir(parents=True)
    return path


# ---------------------------------------------------------------------------
# refusal before the copy, exact boundary, unavailable stats


def test_snapshot_refuses_before_staging_when_space_is_short(tmp_path, monkeypatch):
    source = _make_db(tmp_path / "leo.db")
    home = tmp_path / "home"
    monkeypatch.setattr(space.shutil, "disk_usage", _fake_usage(1024))

    result = snapshot.snapshot_database(source, home, "abcdef1", now=MOMENT)

    assert not result.ok
    assert "Insufficient snapshot space" in result.reason
    assert "shortfall" in result.reason
    assert result.space is not None and result.space["ok"] is False
    # Nothing was staged: no partial copy, no leftover staging directory.
    assert list(snapshot.snapshot_dir(home).iterdir()) == []


def test_exact_boundary_is_accepted_and_one_byte_less_is_refused(tmp_path, monkeypatch):
    source = _make_db(tmp_path / "leo.db")
    home = tmp_path / "home"
    plan = space.plan_snapshot_space(db_path=source, home=home, compress=False)
    assert len(plan.volumes) == 1  # both live under tmp_path
    needed = plan.volumes[0].needed

    monkeypatch.setattr(space.shutil, "disk_usage", _fake_usage(needed))
    accepted = snapshot.snapshot_database(source, home, "abcdef1", now=MOMENT)
    assert accepted.ok, accepted.reason

    monkeypatch.setattr(space.shutil, "disk_usage", _fake_usage(needed - 1))
    refused = snapshot.snapshot_database(
        source, home, "abcdef2", now=MOMENT + timedelta(seconds=1),
    )
    assert not refused.ok
    assert "shortfall 1 bytes" in refused.reason
    # The first, good snapshot is untouched by the refusal.
    assert accepted.path.exists() and snapshot._managed(accepted.path)


def test_unavailable_disk_stats_fail_closed(tmp_path, monkeypatch):
    source = _make_db(tmp_path / "leo.db")
    home = tmp_path / "home"

    def broken(_path):
        raise OSError("statfs failed")

    monkeypatch.setattr(space.shutil, "disk_usage", broken)
    result = snapshot.snapshot_database(source, home, "abcdef1", now=MOMENT)

    assert not result.ok
    assert "cannot determine free space" in result.reason
    assert list(snapshot.snapshot_dir(home).iterdir()) == []


def test_same_volume_sums_purposes_but_reserves_once(tmp_path):
    source = _make_db(tmp_path / "leo.db")

    plan = space.plan_snapshot_space(
        db_path=source, home=tmp_path / "home", compress=False,
    )

    assert len(plan.volumes) == 1  # both paths are on tmp_path's filesystem
    volume = plan.volumes[0]
    assert {"database copy", "SQLite WAL growth", "owner marker", "reserve"} <= set(
        volume.needs
    )
    assert volume.needs["reserve"] == space.RESERVE_BYTES  # once, not per purpose


# ---------------------------------------------------------------------------
# separate volumes


def test_separate_volumes_charge_copy_to_home_and_wal_to_database(tmp_path, monkeypatch):
    database = _make_db(tmp_path / "data" / "leo.db")
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "install"

    def device(path) -> int:
        text = str(path)
        if text.startswith(str(home)):
            return 1
        if text.startswith(str(database.parent)):
            return 2
        return 3

    monkeypatch.setattr(space, "filesystem_id", device)
    frees = {1: 50 * space.MIB, 2: 10**12, 3: 10**12}
    monkeypatch.setattr(
        space.shutil, "disk_usage",
        lambda path: SimpleNamespace(total=10**12, free=frees[device(path)]),
    )

    plan = space.plan_snapshot_space(db_path=database, home=home, compress=True)

    by_device = {volume.device: volume for volume in plan.volumes}
    assert set(by_device) == {1, 2}
    assert {"database copy", "temporary gzip space", "owner marker", "reserve"} <= set(
        by_device[1].needs
    )
    assert "SQLite WAL growth" in by_device[2].needs
    assert "reserve" in by_device[2].needs
    # Small home volume fails; the roomy database volume is judged separately.
    assert not by_device[1].ok and by_device[1].shortfall
    assert by_device[2].ok
    assert not plan.ok


# ---------------------------------------------------------------------------
# interrupted write: the filesystem fills after the check


def test_disk_exhaustion_after_check_preserves_latest_good_rollback(tmp_path, monkeypatch):
    source = _make_db(tmp_path / "leo.db")
    home = tmp_path / "home"
    good = snapshot.snapshot_database(source, home, "aaaaaaa", keep=1, now=MOMENT)
    assert good.ok, good.reason

    def full(_path):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(snapshot, "_verify", full)
    failed = snapshot.snapshot_database(
        source, home, "bbbbbbb", keep=1, now=MOMENT + timedelta(minutes=1),
    )

    assert not failed.ok
    assert "pre-copy check passed" in failed.reason
    assert "No pruning" in failed.reason
    # The latest good rollback survives, and the half-written staging copy is gone.
    assert good.path.exists() and snapshot._managed(good.path)
    durable = sorted(
        p.name for p in snapshot.snapshot_dir(home).glob("*.db*")
        if not p.name.endswith(".leo-owner")
    )
    assert durable == [good.path.name]
    assert not list(snapshot.snapshot_dir(home).glob(f"{space.STAGING_PREFIX}*"))


def test_disk_full_classifier_accepts_quota_and_sqlite_full():
    assert snapshot._disk_full(OSError(errno.ENOSPC, "full"))
    assert snapshot._disk_full(OSError(getattr(errno, "EDQUOT", errno.ENOSPC), "quota"))
    full = type("Full", (sqlite3.OperationalError,), {
        "sqlite_errorcode": sqlite3.SQLITE_FULL,
    })("database or disk is full")
    assert snapshot._disk_full(full)
    assert not snapshot._disk_full(OSError(errno.EIO, "io"))
    assert not snapshot._disk_full(ValueError("not a disk"))


# ---------------------------------------------------------------------------
# ten normal cycles, keep=5, unknown files untouched


def test_ten_update_cycles_keep_five_and_protect_unknown_files(tmp_path):
    source = _make_db(tmp_path / "leo.db")
    home = tmp_path / "home"
    directory = snapshot.snapshot_dir(home)
    directory.mkdir(parents=True)
    manual = directory / "manual-backup.db"
    manual.write_bytes(b"operator backup")
    legacy = directory / "20261101T000000Z_abcdef1.db"
    legacy.write_bytes(b"legacy copy without owner marker")
    sidecar = directory / "old.db.gz-wal"
    sidecar.write_bytes(b"sidecar")

    results = []
    for index in range(10):
        result = snapshot.snapshot_database(
            source, home, f"{index:012x}", keep=5, now=MOMENT + timedelta(minutes=index),
        )
        assert result.ok, result.reason
        results.append(result)
        managed = [path for path in directory.glob("*.db") if snapshot._managed(path)]
        assert result.path in managed
        assert len(managed) <= 5

    managed = sorted(path for path in directory.glob("*.db") if snapshot._managed(path))
    assert len(managed) == 5
    assert results[-1].path in managed
    assert results[0].path not in managed  # old ones rotated, the latest kept
    for path in managed:  # every retained rollback is a readable database
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("SELECT count(*) FROM sample").fetchone() == (3,)

    inventory = snapshot.inventory_snapshot_dir(home)
    assert inventory.managed_files == 5
    assert inventory.legacy_files == 1
    assert inventory.unknown_files == 1
    assert inventory.sidecar_files == 1
    assert inventory.staging_files == 0
    assert inventory.managed_bytes >= results[-1].size
    # Unknown files are reported, never adopted, pruned or rewritten.
    assert manual.read_bytes() == b"operator backup"
    assert legacy.read_bytes() == b"legacy copy without owner marker"
    assert sidecar.read_bytes() == b"sidecar"


def test_ten_normal_update_cycles_keep_the_latest_rollback(tmp_path):
    root, home = _root(tmp_path), tmp_path / "home"
    database = _make_db(tmp_path / "leo.db")
    moments = iter(MOMENT + timedelta(minutes=index) for index in range(10))
    manager = _manager(root, home, _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/x.py"),
    }), db_path=lambda: database, now=lambda: next(moments))

    reports = []
    for _ in range(10):
        report = manager.apply()
        assert report.data["updated"] is True, report.message
        reports.append(report)

    managed = sorted(
        path for path in snapshot.snapshot_dir(home).glob("*.db") if snapshot._managed(path)
    )
    assert managed == [Path(report.data["snapshot"]) for report in reports[-2:]]
    assert ReceiptStore(home).latest().data["snapshots_pruned"] == 1
    assert ReceiptStore(home).latest().outcome == "success"


def test_inventory_counts_hard_links_once(tmp_path):
    source = _make_db(tmp_path / "leo.db")
    home = tmp_path / "home"
    result = snapshot.snapshot_database(source, home, "abcdef1", now=MOMENT)
    assert result.ok

    staging = snapshot.snapshot_dir(home) / f"{space.STAGING_PREFIX}leftover"
    staging.mkdir()
    os.link(result.path, staging / "snapshot.db")
    os.link(snapshot._marker(result.path), staging / "owner")

    inventory = snapshot.inventory_snapshot_dir(home)
    marker = snapshot._marker(result.path)
    assert inventory.managed_bytes == result.path.stat().st_size + marker.stat().st_size
    assert inventory.managed_files == 1
    assert inventory.staging_bytes == 0


def test_leftover_staging_is_reported_but_never_cleaned_up(tmp_path):
    source = _make_db(tmp_path / "leo.db")
    home = tmp_path / "home"
    leftover = snapshot.snapshot_dir(home) / f"{space.STAGING_PREFIX}crashed"
    leftover.mkdir(parents=True)
    partial = leftover / "snapshot.db"
    partial.write_bytes(b"partial copy from a killed updater")

    result = snapshot.snapshot_database(source, home, "abcdef1", now=MOMENT)

    assert result.ok, result.reason
    assert partial.exists()  # no live cleanup of another run's leftovers
    inventory = snapshot.inventory_snapshot_dir(home)
    assert inventory.staging_files == 1
    assert inventory.staging_bytes == len(b"partial copy from a killed updater")
    assert inventory.managed_files == 1


def test_snapshot_status_reports_bytes_and_volume(tmp_path):
    source = _make_db(tmp_path / "leo.db")
    home = tmp_path / "home"
    assert snapshot.snapshot_database(source, home, "abcdef1", now=MOMENT).ok

    status = snapshot.snapshot_status(
        home, SimpleNamespace(snapshot_keep=5, snapshot_compress=False),
    )

    assert status["managed"] == 1
    assert status["bytes"]["managed_files"] == 1
    assert status["bytes"]["managed_bytes"] > 0
    assert status["volume"]["free_bytes"] > 0


# ---------------------------------------------------------------------------
# manager wiring


def test_manager_refuses_space_shortage_before_receipt_or_merge(tmp_path, monkeypatch):
    root, home = _root(tmp_path), tmp_path / "home"
    database = _make_db(tmp_path / "leo.db")
    calls: list[tuple[str, ...]] = []
    manager = _manager(root, home, _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/x.py"),
    }, calls), db_path=lambda: database)
    monkeypatch.setattr(space.shutil, "disk_usage", _fake_usage(1024))

    report = manager.apply()

    assert report.ok is False and report.data["updated"] is False
    assert "not enough disk headroom" in report.message
    assert "shortfall" in report.message
    assert report.data["space"]["ok"] is False
    assert "snapshots" in report.data["space"]
    assert not any(args[0] == "merge" for args in calls)
    assert ReceiptStore(home).latest() is None  # refused before any receipt


def test_manager_records_space_plan_in_report_and_receipt(tmp_path):
    root, home = _root(tmp_path), tmp_path / "home"
    database = _make_db(tmp_path / "leo.db")
    manager = _manager(root, home, _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/x.py"),
    }), db_path=lambda: database)

    report = manager.apply()

    assert report.data["updated"] is True
    assert report.data["space"]["ok"] is True
    # The plan's inventory is the state at check time, before this snapshot.
    assert report.data["space"]["snapshots"]["managed_files"] == 0
    assert snapshot.inventory_snapshot_dir(home).managed_files == 1
    receipt = ReceiptStore(home).latest()
    assert receipt.outcome == "success"
    assert receipt.data["space"]["ok"] is True


def test_manager_merge_exhaustion_names_the_snapshot_and_no_restart(tmp_path):
    root, home = _root(tmp_path), tmp_path / "home"
    database = _make_db(tmp_path / "leo.db")
    manager = _manager(root, home, _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/x.py"),
        ("merge", "--ff-only", "origin/main"):
            (1, "error: No space left on device"),
    }), db_path=lambda: database)

    report = manager.apply()

    assert report.ok is False
    assert "disk filled" in report.message
    assert "NOT restarted" in report.message
    assert "intact" in report.message
    assert ReceiptStore(home).latest().outcome == "failed"


def test_missing_database_still_budgets_stash_before_the_snapshot_refusal(tmp_path):
    root, home = _root(tmp_path), tmp_path / "home"
    missing = tmp_path / "not-there.db"
    (root / "leo").mkdir()
    (root / "leo" / "edited.py").write_bytes(b"z" * 777)
    state = {"status": " M leo/edited.py", "stash": None}
    base = _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
    })

    def git(*args, cwd):
        if args == ("status", "--porcelain"):
            return (0, state["status"])
        if args[:2] == ("stash", "push"):
            state["status"] = ""
            state["stash"] = args[3]
            return (0, "Saved working directory and index state")
        return base(*args, cwd=cwd)

    report = _manager(root, home, git, db_path=lambda: missing).apply(stash=True)

    # The precise snapshot refusal is kept...
    assert "database not found" in report.message
    # ...but the stash write before it was budgeted, not left invisible.
    needs = report.data["space"]["volumes"][0]["needs"]
    assert needs["stash of local changes"] == 777
    assert report.data["parked"]["stash"].startswith("leo-update-autostash-")


def test_desktop_rebuild_is_budgeted_and_its_disk_full_failure_is_named(
    tmp_path, monkeypatch,
):
    root, home = _root(tmp_path), tmp_path / "home"
    renderer = root / "leo/interfaces/desktop"
    (renderer / "assets/app").mkdir(parents=True)
    (renderer / "assets/app/main.js").touch()
    monkeypatch.setattr(manager_module.shutil, "which", lambda name: "/bin/npm")

    def build(argv, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(manager_module.subprocess, "run", build)
    manager = _manager(root, home, _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
        ("diff", "--name-only", "HEAD..origin/main"):
            (0, "leo/interfaces/desktop/src/main.tsx"),
    }))

    report = manager.apply(no_snapshot=True)

    needs = report.data["space"]["volumes"][0]["needs"]
    assert needs["desktop rebuild (allowance)"] == space.DESKTOP_CI_ALLOWANCE_BYTES
    assert report.data["updated"] is True and report.ok is False
    assert "ran out of disk space" in report.message


def test_cache_allowance_is_charged_only_on_a_different_volume(tmp_path, monkeypatch):
    root = tmp_path / "install"
    cache = tmp_path / "cache"
    monkeypatch.setattr(
        space, "filesystem_id",
        lambda path: 1 if str(path).startswith(str(root)) else 2,
    )
    assert manager_module._cache_writes(cache, root, "uv cache", 10) == [
        (cache, "uv cache", 10),
    ]
    monkeypatch.setattr(space, "filesystem_id", lambda path: 1)
    assert manager_module._cache_writes(cache, root, "uv cache", 10) == []
    assert manager_module._cache_writes(None, root, "uv cache", 10) == []


def test_missing_database_keeps_the_snapshot_refusal_with_a_receipt(tmp_path):
    root, home = _root(tmp_path), tmp_path / "home"
    missing = tmp_path / "not-there.db"
    manager = _manager(root, home, _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
    }), db_path=lambda: missing)

    report = manager.apply()

    assert report.data["updated"] is False
    assert "database not found" in report.message
    assert "headroom" not in report.message
    receipt = ReceiptStore(home).latest()
    assert receipt is not None and receipt.outcome == "failed"


# ---------------------------------------------------------------------------
# estimates: missing is not zero


def test_incoming_checkout_estimate_counts_only_changed_blobs(tmp_path):
    root = tmp_path / "install"
    root.mkdir()
    trees = {
        "HEAD": (
            "100644 blob aaa 100\tkept.py\n"
            "100644 blob bbb 200\tchanged.py\n"
            "100644 blob ccc 300\tgone.py"
        ),
        "origin/main": (
            "100644 blob aaa 100\tkept.py\n"
            "100644 blob ddd 250\tchanged.py\n"
            "100644 blob eee 400\tadded.py"
        ),
    }

    def git(*args, cwd):
        assert args[:3] == ("ls-tree", "-r", "-l")
        return (0, trees[args[3]])

    assert space.incoming_checkout_bytes(git, root, "origin/main") == 250 + 400
    assert space.incoming_checkout_bytes(lambda *a, cwd: (1, "boom"), root, "origin/main") is None


def test_missing_estimate_fails_the_plan_instead_of_counting_zero(tmp_path):
    database = _make_db(tmp_path / "leo.db")
    plan = space.plan_update_space(
        root=tmp_path / "install", home=tmp_path / "home", db_path=database,
        snapshot=False, git=None, target_ref=None,
    )

    assert plan.ok is False
    assert plan.complete is False
    assert "cannot estimate incoming checkout" in plan.reason()


def test_no_snapshot_skips_copy_but_still_budgets_wal(tmp_path):
    database = _make_db(tmp_path / "leo.db")

    def git(*args, cwd):
        return (0, "")

    plan = space.plan_update_space(
        root=tmp_path / "install", home=tmp_path / "home", db_path=database,
        snapshot=False, compress=True, git=git, target_ref="origin/main",
    )

    purposes = {name for volume in plan.volumes for name in volume.needs}
    assert "database copy" not in purposes
    assert "temporary gzip space" not in purposes
    assert "SQLite WAL growth" in purposes


def test_no_snapshot_without_a_database_has_no_wal_need_or_unknown(tmp_path):
    def git(*args, cwd):
        return (0, "")

    plan = space.plan_update_space(
        root=tmp_path / "install", home=tmp_path / "home", db_path=None,
        snapshot=False, git=git, target_ref="origin/main",
    )

    purposes = {name for volume in plan.volumes for name in volume.needs}
    assert "SQLite WAL growth" not in purposes
    assert plan.ok and plan.complete


def test_plan_charges_stash_parked_and_dependency_allowance(tmp_path):
    database = _make_db(tmp_path / "leo.db")
    root = tmp_path / "install"
    (root / "leo").mkdir(parents=True)
    (root / "leo" / "edited.py").write_bytes(b"x" * 1234)
    (root / "leo" / "incoming.py").write_bytes(b"y" * 4321)

    plan = space.plan_update_space(
        root=root, home=tmp_path / "home", db_path=database, snapshot=False,
        git=lambda *args, cwd: (0, ""), target_ref="origin/main",
        tracked_changes=(("M", "leo/edited.py"),),
        untracked_collisions=("leo/incoming.py",),
        deps_moved=True,
    )

    purposes: dict[str, int] = {}
    for volume in plan.volumes:
        for name, size in volume.needs.items():
            purposes[name] = purposes.get(name, 0) + size
    assert purposes["stash of local changes"] == 1234
    assert purposes["parked untracked files"] == 4321
    assert purposes["dependency reinstall (allowance)"] == space.DEPS_ALLOWANCE_BYTES


def test_archive_is_budgeted_at_least_at_raw_size():
    assert space.archive_worst_case(0) >= 0
    assert space.archive_worst_case(10**9) >= 10**9

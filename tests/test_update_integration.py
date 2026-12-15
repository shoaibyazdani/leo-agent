"""Resolved-channel integration for the guard and the apply pipeline.

The channel layer decides *what* to update to; the guard decides whether that
move is safe. These tests pin the seam between them: a resolved ref is what the
guard judges (fetch only when it is remote-tracking, never when offline), and
the apply pipeline carries the channel name into the durable receipt.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leo.update.guard import UpdateRefused, plan_update
from leo.update.manager import UpdateDeps, UpdateManager
from leo.update.receipt import ReceiptStore

HEAD = "a" * 40
TARGET = "b" * 40


def _git(overrides=None, calls=None):
    """Exact-argv fake: unmapped commands fail loudly instead of guessing."""
    mapping = {
        ("rev-parse", "--abbrev-ref", "HEAD"): (0, "main"),
        ("status", "--porcelain"): (0, ""),
        ("rev-parse", "HEAD"): (0, HEAD),
        ("rev-list", "--count", "HEAD..origin/release"): (0, "2"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/release"): (0, ""),
        ("log", "--oneline", "-n", "8", "HEAD..origin/release"): (0, "one\ntwo"),
        ("diff", "--name-only", "HEAD..origin/release"): (0, "leo/core/app.py"),
        # Space budgeting reads both trees to bound the checkout write.
        ("ls-tree", "-r", "-l", "HEAD"): (0, ""),
        ("ls-tree", "-r", "-l", TARGET): (0, ""),
    }
    mapping.update(overrides or {})

    def fake_git(*args, cwd):
        if calls is not None:
            calls.append(args)
        return mapping.get(args, (1, f"unexpected git call: {' '.join(args)}"))

    return fake_git


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "install"
    (root / ".git").mkdir(parents=True)
    return root


def test_guard_judges_the_resolved_ref_and_fetches_only_that_branch(tmp_path):
    calls: list[tuple[str, ...]] = []
    root = _root(tmp_path)
    git = _git({
        ("fetch", "--quiet", "origin", "release"): (0, ""),
        ("rev-parse", "origin/release"): (0, TARGET),
    }, calls)

    target = plan_update(root, git, target_ref="origin/release", channel="stable")

    assert target.channel == "stable"
    assert target.remote_ref == "origin/release"
    assert target.target == TARGET
    assert target.behind == 2
    assert target.deps_moved is False
    assert ("fetch", "--quiet", "origin", "release") in calls
    # It never fetches the checked-out branch when a channel pinned the move.
    assert ("fetch", "--quiet", "origin", "main") not in calls


def test_guard_offline_never_fetches_but_still_compares(tmp_path):
    calls: list[tuple[str, ...]] = []
    root = _root(tmp_path)
    git = _git({("rev-parse", "origin/release"): (0, TARGET)}, calls)

    target = plan_update(
        root, git, target_ref="origin/release", channel="stable", offline=True,
    )

    assert target.behind == 2
    assert not any(args[0] == "fetch" for args in calls)


def test_guard_does_not_fetch_a_local_tag(tmp_path):
    calls: list[tuple[str, ...]] = []
    root = _root(tmp_path)
    git = _git({
        ("rev-parse", "v1.2.3"): (0, TARGET),
        ("rev-list", "--count", "HEAD..v1.2.3"): (0, "1"),
        ("merge-base", "--is-ancestor", "HEAD", "v1.2.3"): (0, ""),
        ("log", "--oneline", "-n", "8", "HEAD..v1.2.3"): (0, "one"),
        ("diff", "--name-only", "HEAD..v1.2.3"): (0, ""),
    }, calls)

    target = plan_update(root, git, target_ref="v1.2.3", channel="extended")

    assert target.channel == "extended"
    assert target.target == TARGET
    assert not any(args[0] == "fetch" for args in calls)


def test_guard_refuses_a_resolved_ref_that_would_downgrade(tmp_path):
    root = _root(tmp_path)
    git = _git({
        ("fetch", "--quiet", "origin", "release"): (0, ""),
        ("rev-parse", "origin/release"): (0, TARGET),
        ("rev-list", "--count", "HEAD..origin/release"): (0, "0"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/release"): (1, ""),
    })

    with pytest.raises(UpdateRefused) as refused:
        plan_update(root, git, target_ref="origin/release", channel="stable")

    assert "downgrade" in str(refused.value)


def test_apply_records_the_channel_in_the_receipt(tmp_path):
    root = _root(tmp_path)
    home = tmp_path / "home"
    calls: list[tuple[str, ...]] = []
    git = _git({
        ("rev-parse", "origin/release"): (0, TARGET),
        ("fetch", "--quiet", "origin", "release"): (0, ""),
        ("merge", "--ff-only", "origin/release"): (0, "Fast-forward"),
    }, calls)
    manager = UpdateManager(UpdateDeps(
        install_root=root,
        home=home,
        git=git,
        restart_targets=lambda: ([], "none"),
        spawn_restart=lambda units, delay: False,
        db_path=lambda: None,
        which=lambda name: None,
    ))

    report = manager.apply(
        no_snapshot=True, target_ref="origin/release", channel="stable",
    )

    assert report.data["updated"] is True
    assert ("merge", "--ff-only", "origin/release") in calls
    receipt = ReceiptStore(home).latest()
    assert receipt is not None
    assert receipt.data["channel"] == "stable"
    assert receipt.data["target_ref"] == "origin/release"

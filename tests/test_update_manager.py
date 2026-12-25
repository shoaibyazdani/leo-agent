"""Unit tests for the update pipeline internals.

Each safety property gets its own test with everything external faked: lock
exclusivity and stale reclaim, receipt lifecycle (including a dead ``running``
receipt reported as interrupted), snapshot integrity and retention, the
downgrade/divergence guard, dependency failure stopping the restart, the verify
decision, and the standalone supervisor script. No real repository, service or
operator home is touched.
"""

from __future__ import annotations

import ast
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from leo.update import verify
from leo.update.guard import UpdateRefused, plan_update
from leo.update.lock import LockHeld, UpdateLock, lock_path
from leo.update.manager import UpdateDeps, UpdateManager
from leo.update.receipt import ReceiptStore
from leo.update.snapshot import snapshot_database


# ---------------------------------------------------------------------------
# helpers


def _git_map(overrides=None, calls=None):
    mapping = {
        ("rev-parse", "--abbrev-ref", "HEAD"): (0, "main"),
        ("status", "--porcelain"): (0, ""),
        ("fetch", "--quiet", "origin", "main"): (0, ""),
        ("rev-parse", "origin/main"): (0, "b" * 40),
        ("rev-parse", "HEAD"): (0, "a" * 40),
        ("rev-list", "--count", "HEAD..origin/main"): (0, "0"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/main"): (0, ""),
        ("rev-parse", "--short", "HEAD"): (0, "abc1234"),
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


@pytest.fixture
def root(tmp_path) -> Path:
    path = tmp_path / "install"
    (path / ".git").mkdir(parents=True)
    return path


@pytest.fixture
def home(tmp_path) -> Path:
    return tmp_path / "home"


def _make_db(path: Path) -> Path:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('kept')")
        connection.commit()
    finally:
        connection.close()
    return path


def _deps(root: Path, home: Path, git, **overrides) -> UpdateDeps:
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
    return UpdateDeps(**values)


class _Process:
    def __init__(self, pid: int) -> None:
        self.pid = pid


# ---------------------------------------------------------------------------
# lock


def test_lock_is_exclusive_and_stale_holder_is_reclaimed(tmp_path):
    path = tmp_path / "leo-update.lock"
    first = UpdateLock(path)
    first.acquire()
    try:
        assert first.holder["pid"] == os.getpid()
        with pytest.raises(LockHeld) as refused:
            UpdateLock(path).acquire()
        assert str(os.getpid()) in str(refused.value)
    finally:
        first.release()

    # A crashed holder leaves only a payload: the kernel lock died with it and
    # the next updater must reclaim the file instead of refusing forever.
    path.write_text('{"pid": 99999999, "started_at": "2020-01-01T00:00:00+00:00"}')
    reclaimed = UpdateLock(path)
    reclaimed.acquire()
    try:
        assert reclaimed.holder["pid"] == os.getpid()
    finally:
        reclaimed.release()


def test_lock_path_prefers_git_dir_and_falls_back(tmp_path):
    root = tmp_path / "install"
    home = tmp_path / "home"
    assert lock_path(root, home) == home / "leo-update.lock"  # no .git at all
    (root / ".git").mkdir(parents=True)
    assert lock_path(root, home) == root / ".git" / "leo-update.lock"
    # A worktree's .git is a file, not a directory: keep the lock in LEO_HOME.
    (root / ".git").rmdir()
    (root / ".git").write_text("gitdir: /elsewhere\n")
    assert lock_path(root, home) == home / "leo-update.lock"


# ---------------------------------------------------------------------------
# receipts


def test_receipt_lifecycle_and_interrupted_detection(home):
    store = ReceiptStore(home)
    receipt = store.create(branch="main", from_commit="a" * 40, to_commit="b" * 40)
    assert receipt.path.exists()
    assert store.latest().id == receipt.id
    assert receipt.data["outcome"] == "running"
    assert receipt.data["deps_ok"] is None
    assert receipt.data["verified"] is False

    assert receipt.step("guard", "ok", "checked")
    assert receipt.update(deps_ok=True)
    assert receipt.followup("verify", "not needed in this test")
    assert receipt.finish("success", verified=True)

    reloaded = store.latest()
    assert reloaded.outcome == "success"
    assert reloaded.data["verified"] is True
    assert reloaded.data["deps_ok"] is True
    assert reloaded.data["steps"][0]["name"] == "guard"
    assert reloaded.data["followups"][0]["step"] == "verify"
    assert reloaded.data["finished_at"]
    assert not list(receipt.path.parent.glob("*.tmp"))

    # A running receipt whose owner is gone is not "still running": it is
    # interrupted, and every reader must say so.
    dead = store.create(
        branch="main", from_commit="b" * 40, to_commit="c" * 40, pid=99999999,
    )
    assert dead.data["outcome"] == "running"
    assert dead.display()["outcome"] == "interrupted"
    assert dead.display()["interrupted"] is True
    assert "interrupted" in dead.detail_text()


def test_receipt_write_failure_never_raises(home):
    home.mkdir(parents=True)
    (home / "update-receipts").write_text("not a directory")
    store = ReceiptStore(home)
    receipt = store.create(branch="main", from_commit="a" * 40, to_commit="b" * 40)
    assert receipt.step("guard", "ok", "still returns") is False
    assert store.latest() is None


# ---------------------------------------------------------------------------
# snapshot


def test_snapshot_copies_integrity_checks_and_retains_two(tmp_path, home):
    source = _make_db(tmp_path / "leo.db")
    kept: list[Path] = []
    for index in range(7):
        moment = datetime(2026, 1, 1, 0, 0, index, tzinfo=timezone.utc)
        result = snapshot_database(source, home, f"{index:012x}", now=moment)
        assert result.ok, result.reason
        assert result.size > 0
        kept.append(result.path)

    connection = sqlite3.connect(kept[-1])
    try:
        assert connection.execute("SELECT value FROM sample").fetchone() == ("kept",)
    finally:
        connection.close()

    remaining = sorted((home / "update-snapshots").glob("*.db"))
    assert remaining == kept[-2:]
    # The two newest copies survive rotation.
    assert kept[0] not in remaining
    assert kept[1] not in remaining
    assert kept[-1] in remaining


def test_snapshot_refuses_missing_or_unreadable_database(tmp_path, home):
    missing = snapshot_database(None, home, "abc")
    assert not missing.ok
    assert "no database path" in missing.reason

    absent = snapshot_database(tmp_path / "nope.db", home, "abc")
    assert not absent.ok
    assert "not found" in absent.reason

    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a sqlite database")
    broken = snapshot_database(junk, home, "abc")
    assert not broken.ok
    assert "snapshot failed" in broken.reason
    assert not list((home / "update-snapshots").glob("*.db"))


# ---------------------------------------------------------------------------
# guard


def test_guard_refuses_downgrade_and_divergence(root):
    downgrade = _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "0"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/main"): (1, ""),
    })
    with pytest.raises(UpdateRefused) as refused:
        plan_update(root, downgrade)
    assert "downgrade" in str(refused.value)

    divergence = _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "3"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/main"): (1, ""),
    })
    with pytest.raises(UpdateRefused) as refused:
        plan_update(root, divergence)
    assert "diverged" in str(refused.value)


def test_guard_keeps_other_refusals_and_accepts_fast_forward(root):
    with pytest.raises(UpdateRefused) as detached:
        plan_update(root, _git_map({
            ("rev-parse", "--abbrev-ref", "HEAD"): (0, "HEAD"),
        }))
    assert "detached HEAD" in str(detached.value)

    with pytest.raises(UpdateRefused) as dirty:
        plan_update(root, _git_map({("status", "--porcelain"): (0, " M x.py")}))
    assert "tracked file" in str(dirty.value)
    assert "x.py" in str(dirty.value)

    with pytest.raises(UpdateRefused) as remote:
        plan_update(root, _git_map({("fetch", "--quiet", "origin", "main"): (1, "no remote")}))
    assert "Cannot reach the remote" in str(remote.value)

    target = plan_update(root, _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "2"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one\ntwo"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "pyproject.toml\nleo/x.py"),
    }))
    assert target.behind == 2
    assert target.deps_moved is True
    assert target.head_short == "aaaaaaa"
    assert target.target_short == "bbbbbbb"


# ---------------------------------------------------------------------------
# manager.apply


def test_apply_dependency_failure_does_not_restart(root, home, tmp_path):
    database = _make_db(tmp_path / "leo.db")
    previous = [snapshot_database(database, home, f"{i:012x}").path for i in range(2)]
    spawns: list[tuple[list[str], int]] = []
    manager = UpdateManager(_deps(
        root, home, _git_map({
            ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
            ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
            ("diff", "--name-only", "HEAD..origin/main"): (0, "pyproject.toml"),
        }),
        db_path=lambda: database,
        install_deps=lambda install_root: (False, "resolver exploded"),
        spawn_restart=lambda units, delay: spawns.append((units, delay)) or True,
        restart_targets=lambda: (["leo-brain.service"], "test"),
        which=lambda name: "/usr/bin/systemctl",
    ))

    report = manager.apply()

    assert report.data["updated"] is True
    assert report.data["deps_ok"] is False
    assert report.data["restarted"] is False
    assert spawns == []
    assert "NOT restarted" in report.message
    assert all(path.exists() for path in previous)
    receipt = ReceiptStore(home).latest()
    assert receipt.outcome == "failed"
    assert receipt.data["deps_ok"] is False
    assert any(step["name"] == "deps" and step["status"] == "failed"
               for step in receipt.data["steps"])


def test_manual_deps_hint_follows_the_supervisor(tmp_path, monkeypatch):
    from leo import service_control
    from leo.update import manager as update_manager

    def hint(manager_name, units):
        monkeypatch.setattr(
            service_control, "resolve_target",
            lambda _platform=None: service_control.ServiceTarget(manager_name, "unit"),
        )
        return update_manager._manual_deps_command(tmp_path / "root", units)

    assert "systemctl restart leo-brain.service" in hint("systemd", ["leo-brain.service"])
    launchd = hint("launchd", ["com.leo.agent"])
    assert "launchctl kickstart -k" in launchd and "com.leo.agent" in launchd
    desktop = hint("desktop", ["LEO desktop backend"])
    assert "systemctl" not in desktop and "launchctl" not in desktop
    assert "/restart" in desktop and "Reload backend" in desktop
    none = hint("none", ["leo-brain.service"])
    assert "systemctl" not in none


def test_apply_dependency_failure_on_windows_desktop_points_at_restart(
    root, home, tmp_path, monkeypatch
):
    from leo import service_control

    monkeypatch.setattr(
        service_control, "resolve_target",
        lambda _platform=None: service_control.ServiceTarget("desktop", "LEO desktop backend"),
    )
    database = _make_db(tmp_path / "leo.db")
    manager = UpdateManager(_deps(
        root, home, _git_map({
            ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
            ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
            ("diff", "--name-only", "HEAD..origin/main"): (0, "pyproject.toml"),
        }),
        db_path=lambda: database,
        install_deps=lambda install_root: (False, "resolver exploded"),
        restart_targets=lambda: (["LEO desktop backend"], "desktop shell"),
        which=lambda name: None,
    ))

    report = manager.apply()

    assert report.data["restarted"] is False
    assert "Reload backend" in report.message
    assert "systemctl" not in report.message


def test_apply_snapshot_failure_refuses_unless_explicitly_skipped(root, home):
    git_calls: list[tuple[str, ...]] = []
    manager = UpdateManager(_deps(
        root, home, _git_map({
            ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
            ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
        }, git_calls),
        db_path=lambda: None,
    ))

    refused = manager.apply()

    assert refused.data["updated"] is False
    assert "--no-snapshot" in refused.message
    assert not any(args[0] == "merge" for args in git_calls)
    assert ReceiptStore(home).latest().outcome == "failed"

    skipped = manager.apply(no_snapshot=True)

    assert skipped.data["updated"] is True
    assert any(args[0] == "merge" for args in git_calls)
    receipt = ReceiptStore(home).latest()
    assert receipt.outcome == "success"
    assert receipt.data["followups"][0]["step"] == "snapshot"


def test_apply_spawns_standalone_supervisor_then_restart(root, home, tmp_path, monkeypatch):
    monkeypatch.delenv("LEO_UPDATE_HEALTH_URL", raising=False)
    monkeypatch.delenv("LEO_UPDATE_VERIFY_TIMEOUT", raising=False)
    database = _make_db(tmp_path / "leo.db")
    spawned: list[list[str]] = []
    spawns: list[tuple[list[str], int]] = []

    def popen(argv, **kwargs):
        spawned.append(list(argv))
        return _Process(4242)

    manager = UpdateManager(_deps(
        root, home, _git_map({
            ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
            ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
            ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/core/app.py"),
        }),
        db_path=lambda: database,
        restart_targets=lambda: (["leo-brain.service"], "test"),
        spawn_restart=lambda units, delay: spawns.append((units, delay)) or True,
        which=lambda name: "/usr/bin/systemctl",
        popen=popen,
        restart_delay=lambda: 3,
    ))

    report = manager.apply()

    assert report.data["updated"] is True
    assert report.data["restarted"] is True
    assert report.data["supervisor_pid"] == 4242
    assert "verified" not in report.message.lower()  # it is only being verified
    assert "verifying" in report.message.lower()
    assert spawns == [(["leo-brain.service"], 3)]
    assert len(spawned) == 1
    argv = spawned[0]
    assert "--unit" in argv and "leo-brain.service" in argv
    assert argv[argv.index("--health-url") + 1] == verify.DEFAULT_HEALTH_URL

    receipt = ReceiptStore(home).latest()
    assert receipt.outcome == "running"
    assert receipt.data["supervisor_pid"] == 4242
    script = home / "update-receipts" / f"update-verify-{receipt.id}.py"
    assert script.exists()
    text = script.read_text()
    assert "import leo" not in text
    assert "from leo" not in text
    ast.parse(text)
    assert "git" in text and "reset" in text and "--hard" in text
    assert "systemctl" in text and "restart" in text


def test_apply_restarts_through_the_desktop_shell_on_windows(root, home, tmp_path, monkeypatch):
    """The desktop-managed backend is a restart target too, not just systemd."""
    from leo import service_control

    database = _make_db(tmp_path / "leo.db")
    spawns: list[tuple[list[str], int]] = []
    monkeypatch.setenv("LEO_HOME", str(tmp_path))
    monkeypatch.delenv("LEO_SERVICE_MANAGER", raising=False)
    (tmp_path / "desktop-backend.json").write_text(
        '{"pid": %d, "port": 8765}' % os.getpid(), encoding="utf-8"
    )
    manager = UpdateManager(_deps(
        root, home, _git_map({
            ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
            ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
            ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/core/app.py"),
        }),
        db_path=lambda: database,
        restart_targets=lambda: (["LEO desktop backend"], "desktop shell"),
        spawn_restart=lambda units, delay: spawns.append((units, delay)) or True,
        which=lambda name: None,
        popen=lambda argv, **kwargs: _Process(4242),
        restart_delay=lambda: 3,
    ))

    monkeypatch.setattr(service_control.sys, "platform", "win32")
    report = manager.apply()

    assert report.data["restarted"] is True
    assert spawns == [(["LEO desktop backend"], 3)]


def test_apply_refuses_when_another_updater_holds_the_lock(root, home):
    lock = UpdateLock(lock_path(root, home))
    lock.acquire()
    try:
        calls: list[tuple[str, ...]] = []
        manager = UpdateManager(_deps(root, home, _git_map({}, calls)))
        report = manager.apply()
    finally:
        lock.release()
    assert report.data["locked"] is True
    assert "already running" in report.message
    assert calls == []


def test_apply_refuses_while_previous_update_is_verifying(root, home):
    store = ReceiptStore(home)
    previous = store.create(branch="main", from_commit="a" * 40, to_commit="b" * 40)
    calls: list[tuple[str, ...]] = []
    manager = UpdateManager(_deps(root, home, _git_map({}, calls)))

    refused = manager.apply()

    assert refused.data["running"] is True
    assert previous.id in refused.message
    assert calls == []

    # A dead owner is interrupted, not running: the next updater may proceed.
    dead = store.create(branch="main", from_commit="b" * 40, to_commit="c" * 40,
                        pid=99999999)
    assert dead.display()["outcome"] == "interrupted"
    allowed = manager.apply()
    assert allowed.ok is True


# ---------------------------------------------------------------------------
# verify


def test_verify_decision_healthy_then_timeout():
    assert verify.decide(healthy=True) == "success"
    assert verify.decide(healthy=False) == "wait"
    assert verify.decide(healthy=False, deadline_reached=True) == "rollback"
    # Success wins over a deadline that is reached at the same instant.
    assert verify.decide(healthy=True, deadline_reached=True) == "success"


def test_supervisor_script_runs_standalone(tmp_path):
    script = verify.write_supervisor_script(tmp_path / "receipts", "abc12345")
    done = subprocess.run(
        [sys.executable, str(script), "--help"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "--pre-commit" in done.stdout
    assert "--unit" in done.stdout


def test_supervisor_rolls_back_at_deadline(tmp_path):
    """Execute the generated script: health never proves a new process -> reset."""
    import json
    import shutil
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = tmp_path / "install"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "test")
    (repo / "code.py").write_text("good\n")
    git("add", ".")
    git("commit", "-qm", "good")
    pre = git("rev-parse", "HEAD")
    (repo / "code.py").write_text("broken\n")
    git("add", ".")
    git("commit", "-qm", "broken")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib naming
            body = b'{"ok": true, "pid": 1234}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        receipts = tmp_path / "home" / "update-receipts"
        receipts.mkdir(parents=True)
        rid = "feedface"
        receipt_path = receipts / f"20261207T000000Z-{rid}.json"
        latest_path = receipts / "latest.json"
        data = {
            "id": rid, "started_at": "2026-12-07T00:00:00+00:00",
            "finished_at": None, "from_commit": pre, "to_commit": git("rev-parse", "HEAD"),
            "branch": "main", "outcome": "running", "steps": [], "followups": [],
            "deps_ok": None, "restarted": True, "verified": False,
            "rolled_back": False, "pid": 99999999, "supervisor_pid": None,
        }
        source = _make_db(tmp_path / "source.db")
        copies = [snapshot_database(source, receipts.parent, f"{i:012x}", keep=None).path
                  for i in range(3)]
        data.update(rollback_name=copies[-1].name, snapshot_keep=1)
        receipt_path.write_text(json.dumps(data))
        latest_path.write_text(json.dumps(data))
        script = verify.write_supervisor_script(receipts, rid)
        done = subprocess.run(
            [sys.executable, str(script),
             "--install-root", str(repo), "--pre-commit", pre,
             "--receipt", str(receipt_path), "--latest", str(latest_path),
             "--receipt-id", rid,
             "--health-url", f"http://127.0.0.1:{server.server_port}/health",
             "--timeout", "2", "--restart-delay", "0"],
            capture_output=True, text=True, timeout=60, check=False,
        )
        final = json.loads(receipt_path.read_text())
    finally:
        server.shutdown()

    assert done.returncode == 0, done.stderr
    assert git("rev-parse", "HEAD") == pre  # broken commit discarded
    assert all(path.exists() for path in copies)
    assert final["outcome"] == "failed"
    assert final["rolled_back"] is True
    assert final["verified"] is False
    assert final["snapshots_pruned"] == 0
    assert final["pruned_snapshot_names"] == []
    assert any(step["name"] == "rollback" for step in final["steps"])
    assert "STILL DOWN" not in final["steps"][-1]["detail"]


def test_supervisor_rollback_restarts_through_launchd(tmp_path):
    """A rolled-back macOS install must be restarted, not left down."""
    import json
    import shutil
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = tmp_path / "install"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "test")
    (repo / "code.py").write_text("good\n")
    git("add", ".")
    git("commit", "-qm", "good")
    pre = git("rev-parse", "HEAD")

    # A fake launchctl on PATH records what the supervisor asks it to do and
    # answers `list` with the plist-style output the real one prints.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "launchctl-calls.txt"
    launchctl = bin_dir / "launchctl"
    launchctl.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{calls}"\n'
        'if [ "$1" = "list" ]; then\n'
        "  printf '{\\n\\t\"Label\" = \"com.leo.agent\";\\n\\t\"PID\" = 4242;\\n}\\n'\n"
        "fi\n"
        "exit 0\n"
    )
    launchctl.chmod(0o755)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib naming
            body = b'{"ok": true, "pid": 1234}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        receipts = tmp_path / "home" / "update-receipts"
        receipts.mkdir(parents=True)
        rid = "deadbeef"
        receipt_path = receipts / f"20261207T000000Z-{rid}.json"
        latest_path = receipts / "latest.json"
        data = {
            "id": rid, "started_at": "2026-12-07T00:00:00+00:00",
            "finished_at": None, "from_commit": pre, "to_commit": pre,
            "branch": "main", "outcome": "running", "steps": [], "followups": [],
            "deps_ok": None, "restarted": True, "verified": False,
            "rolled_back": False, "pid": 99999999, "supervisor_pid": None,
        }
        receipt_path.write_text(json.dumps(data))
        latest_path.write_text(json.dumps(data))
        script = verify.write_supervisor_script(receipts, rid)
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "LEO_SERVICE_MANAGER": "launchd",
        }
        done = subprocess.run(
            [sys.executable, str(script),
             "--install-root", str(repo), "--pre-commit", pre,
             "--receipt", str(receipt_path), "--latest", str(latest_path),
             "--receipt-id", rid,
             "--health-url", f"http://127.0.0.1:{server.server_port}/health",
             "--timeout", "2", "--restart-delay", "0",
             "--unit", "com.leo.agent"],
            capture_output=True, text=True, timeout=60, check=False,
            env=env,
        )
        final = json.loads(receipt_path.read_text())
        recorded = calls.read_text() if calls.exists() else ""
    finally:
        server.shutdown()

    assert done.returncode == 0, done.stderr
    assert final["rolled_back"] is True
    assert "kickstart -k gui/" in recorded and "com.leo.agent" in recorded
    assert "list com.leo.agent" in recorded  # the pid baseline was queried
    rollback = [step for step in final["steps"] if step["name"] == "rollback"][-1]
    assert "service restarted" in rollback["detail"]


def _load_supervisor(tmp_path, rid):
    import importlib.util

    script = verify.write_supervisor_script(tmp_path / "receipts", rid)
    spec = importlib.util.spec_from_file_location(f"leo_verify_{rid}", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_supervisor_parses_launchctl_pid_output(tmp_path, monkeypatch):
    """`launchctl list <label>` prints `"PID" = 4321;` — parse the real shape."""
    module = _load_supervisor(tmp_path, "launchpid")
    monkeypatch.setenv("LEO_SERVICE_MANAGER", "launchd")

    class Done:
        stdout = '{\n\t"Label" = "com.leo.agent";\n\t"PID" = 4321;\n}\n'

    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: Done())
    assert module._main_pid("com.leo.agent") == 4321


def test_supervisor_alive_uses_windows_process_probe(tmp_path, monkeypatch):
    """os.kill(pid, 0) kills on Windows: the probe must use OpenProcess instead."""
    import ctypes
    import types

    module = _load_supervisor(tmp_path, "winprobe")
    monkeypatch.setattr(module.sys, "platform", "win32")
    kills: list[tuple] = []
    monkeypatch.setattr(module.os, "kill", lambda *a, **k: kills.append(a))

    class Kernel:
        def OpenProcess(self, access, inherit, pid):
            assert access == 0x1000 and pid == 4321
            return 1234

        def GetExitCodeProcess(self, handle, code_ref):
            code_ref._obj.value = 259  # STILL_ACTIVE
            return 1

        def CloseHandle(self, handle):
            return 1

    fake_ctypes = types.SimpleNamespace(
        windll=types.SimpleNamespace(kernel32=Kernel()),
        c_ulong=ctypes.c_ulong,
        byref=ctypes.byref,
    )
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)

    assert module._alive(4321) is True
    assert kills == []


def test_desktop_build_failure_stops_restart(root, home, monkeypatch):
    renderer = root / "leo/interfaces/desktop"
    (renderer / "assets/app").mkdir(parents=True)
    (renderer / "assets/app/main.js").touch()
    calls = []

    def build(argv, **kwargs):
        calls.append(argv)
        assert kwargs["cwd"] == renderer
        if "build" in argv:
            raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr("leo.update.manager.shutil.which", lambda name: "/bin/npm")
    monkeypatch.setattr(subprocess, "run", build)
    manager = UpdateManager(_deps(root, home, _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/interfaces/desktop/src/main.tsx"),
    })))
    report = manager.apply(no_snapshot=True)
    assert [args[1] for args in calls] == ["ci", "run"]
    assert report.updated and not report.ok and not report.data["restarted"]
    assert ReceiptStore(home).latest().outcome == "failed"


# ---------------------------------------------------------------------------
# guard: tracked work vs untracked junk


def test_guard_lets_untracked_junk_through(root):
    target = plan_update(root, _git_map({
        ("status", "--porcelain"): (0, "?? notes.md\n?? tmp/\n?? .pytest_feed.txt\n"),
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/x.py"),
    }))

    assert target.behind == 1
    assert target.untracked == ("notes.md", "tmp/", ".pytest_feed.txt")
    assert target.untracked_collisions == ()


def test_guard_refuses_only_untracked_paths_the_update_would_overwrite(root):
    with pytest.raises(UpdateRefused) as refused:
        plan_update(root, _git_map({
            ("status", "--porcelain"): (0, "?? leo/new.py\n?? notes.md\n"),
            ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
            ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/new.py"),
        }))

    assert "untracked path" in str(refused.value)
    assert "leo/new.py" in str(refused.value)
    assert "notes.md" not in str(refused.value)


def test_guard_records_local_changes_when_the_caller_will_park_them(root):
    target = plan_update(root, _git_map({
        ("status", "--porcelain"): (0, " M leo/x.py\n?? leo/incoming.py\n"),
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/incoming.py"),
    }), allow_local_changes=True)

    assert target.tracked_changes == (("M", "leo/x.py"),)
    assert target.untracked_collisions == ("leo/incoming.py",)


def test_guard_refuses_to_fast_forward_a_feature_branch_to_main(root):
    with pytest.raises(UpdateRefused) as refused:
        plan_update(root, _git_map({
            ("rev-parse", "--abbrev-ref", "HEAD"): (0, "feat/my-work"),
        }), target_ref="origin/main")

    assert "--switch-main" in str(refused.value)
    assert refused.value.data["needs_switch_main"] is True


# ---------------------------------------------------------------------------
# manager.apply: parking and branch switching


def test_apply_stash_parks_local_work_and_restores_it(root, home):
    calls: list[tuple[str, ...]] = []
    state = {"status": " M leo/x.py", "stash": False}
    base = _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/y.py"),
    })

    def git(*args, cwd):
        calls.append(args)
        if args == ("status", "--porcelain"):
            return (0, state["status"])
        if args[:2] == ("stash", "push"):
            state["status"] = ""
            state["stash"] = True
            return (0, "Saved working directory and index state")
        if args[:2] == ("stash", "apply"):
            return (0, "")
        if args[:2] == ("stash", "drop"):
            state["stash"] = False
            return (0, "")
        return base(*args, cwd=cwd)

    manager = UpdateManager(_deps(
        root, home, git,
        spawn_restart=lambda units, delay: True,
        restart_targets=lambda: (["leo-brain.service"], "test"),
        which=lambda name: "/usr/bin/systemctl",
        popen=lambda argv, **kwargs: _Process(4242),
    ))

    report = manager.apply(no_snapshot=True, stash=True)

    assert report.data["updated"] is True
    assert report.data["parked"]["stash"].startswith("leo-update-autostash-")
    assert ("stash", "push", "-m", report.data["parked"]["stash"]) in calls
    assert ("stash", "apply") in calls and ("stash", "drop") in calls
    assert state["stash"] is False
    receipt = ReceiptStore(home).latest()
    assert receipt.data["parked"]["stash"] == report.data["parked"]["stash"]


def test_apply_switch_main_moves_a_feature_checkout(root, home):
    calls: list[tuple[str, ...]] = []
    state = {"branch": "feat/update-check-and-apply-default"}
    base = _git_map({("rev-list", "--count", "HEAD..origin/main"): (0, "0")})

    def git(*args, cwd):
        calls.append(args)
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return (0, state["branch"])
        if args == ("switch", "main"):
            state["branch"] = "main"
            return (0, "Switched to branch 'main'")
        return base(*args, cwd=cwd)

    report = UpdateManager(_deps(root, home, git)).apply(switch_main=True)

    assert report.ok is True
    assert ("switch", "main") in calls
    assert report.data["switched_from"] == "feat/update-check-and-apply-default"


def test_apply_switches_to_main_when_the_guard_requires_it(root, home):
    calls: list[tuple[str, ...]] = []
    state = {"branch": "fix/ci-after-269"}
    base = _git_map({("rev-list", "--count", "HEAD..origin/main"): (0, "0")})

    def git(*args, cwd):
        calls.append(args)
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return (0, state["branch"])
        if args == ("switch", "main"):
            state["branch"] = "main"
            return (0, "Switched to branch 'main'")
        return base(*args, cwd=cwd)

    report = UpdateManager(_deps(root, home, git)).apply(target_ref="origin/main")

    assert report.ok is True
    assert ("switch", "main") in calls
    assert report.data["switched_from"] == "fix/ci-after-269"


def test_apply_stash_parks_before_switching_branch(root, home):
    """A conflicting dirty tree must not defeat --stash during the switch."""
    calls: list[tuple[str, ...]] = []
    state = {"branch": "fix/ci-after-269", "status": " M leo/x.py", "stash": None}
    base = _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/y.py"),
    })

    def git(*args, cwd):
        calls.append(args)
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return (0, state["branch"])
        if args == ("switch", "main"):
            if state["status"]:
                return (1, "error: Your local changes would be overwritten by checkout")
            state["branch"] = "main"
            return (0, "Switched to branch 'main'")
        if args == ("status", "--porcelain"):
            return (0, state["status"])
        if args[:2] == ("stash", "push"):
            state["status"] = ""
            state["stash"] = args[3]
            return (0, "Saved working directory and index state")
        if args[:2] == ("stash", "apply"):
            return (0, "")
        if args[:2] == ("stash", "drop"):
            state["stash"] = None
            return (0, "")
        return base(*args, cwd=cwd)

    manager = UpdateManager(_deps(
        root, home, git,
        spawn_restart=lambda units, delay: True,
        restart_targets=lambda: (["leo-brain.service"], "test"),
        which=lambda name: "/usr/bin/systemctl",
        popen=lambda argv, **kwargs: _Process(4242),
    ))

    report = manager.apply(target_ref="origin/main", stash=True, no_snapshot=True)

    assert report.data["updated"] is True
    stash_label = report.data["parked"]["stash"]
    stash_at = calls.index(("stash", "push", "-m", stash_label))
    last_switch = max(i for i, call in enumerate(calls) if call == ("switch", "main"))
    assert stash_at < last_switch
    assert ("stash", "apply") in calls and ("stash", "drop") in calls


def test_apply_recovers_a_detached_head(root, home):
    calls: list[tuple[str, ...]] = []
    state = {"head": "HEAD"}
    base = _git_map({("rev-list", "--count", "HEAD..origin/main"): (0, "0")})

    def git(*args, cwd):
        calls.append(args)
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return (0, state["head"])
        if args == ("switch", "main"):
            state["head"] = "main"
            return (0, "Switched to branch 'main'")
        return base(*args, cwd=cwd)

    report = UpdateManager(_deps(root, home, git)).apply()

    assert report.ok is True
    assert ("switch", "main") in calls


def test_verifier_rotates_only_its_current_rollback(tmp_path, home):
    import runpy

    source = _make_db(tmp_path / "db")
    paths = [snapshot_database(source, home, f"{i:012x}", keep=None,
                               now=datetime(2026, 1, 1, 0, 0, i, tzinfo=timezone.utc)).path
             for i in range(4)]
    store = ReceiptStore(home)
    receipt = store.create(branch="main", from_commit="a" * 40, to_commit="b" * 40)
    receipt.update(rollback_name=paths[-1].name, snapshot_keep=2)
    script = verify.write_supervisor_script(store.directory, receipt.id)
    rotate = runpy.run_path(str(script))["_rotate_verified"]
    assert rotate(receipt.path, store.latest_path, "wrong") == []
    assert all(p.exists() for p in paths)
    assert rotate(receipt.path, store.latest_path, receipt.id) == [paths[1].name, paths[0].name]
    assert [p for p in paths if p.exists()] == paths[-2:]


@pytest.mark.parametrize("keep", [0, 101, -1, 1.5])
def test_invalid_snapshot_keep_refused_before_apply(root, home, keep):
    from leo.config import StorageConfig

    with pytest.raises(ValueError):
        StorageConfig(snapshot_keep=keep)
    manager = UpdateManager(_deps(root, home, _git_map({})))
    assert not manager.apply(snapshot_keep=keep).ok


@pytest.mark.parametrize("mode", ["verified", "spawn_failed", "restart_failed", "no_units"])
def test_rotation_receipt_and_unverified_paths(root, home, tmp_path, monkeypatch, mode):
    import runpy
    from types import SimpleNamespace

    source = _make_db(tmp_path / "source.db")
    home.mkdir(exist_ok=True)
    directory = home / "update-snapshots"
    if os.name != "nt":
        external = tmp_path / "external"
        external.mkdir()
        directory.symlink_to(external, target_is_directory=True)
    copies = [snapshot_database(source, home, f"{i:012x}", keep=None,
                                now=datetime(2025, 1, 1, 0, 0, i, tzinfo=timezone.utc)).path
              for i in range(4)]
    def spawn(*args, **kwargs):
        if mode == "spawn_failed":
            raise OSError("simulated")
        return _Process(4242)

    monkeypatch.setattr("leo.update.manager._terminate", lambda pid: None)
    manager = UpdateManager(_deps(
        root, home, _git_map({
            ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
            ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "one"),
            ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/x.py"),
        }),
        db_path=lambda: source, popen=spawn, which=lambda name: "/usr/bin/systemctl",
        restart_targets=lambda: ([] if mode == "no_units" else ["leo.service"], "test"),
        spawn_restart=lambda units, delay: mode != "restart_failed",
    ))
    assert manager.apply(snapshot_keep=3).updated
    store = ReceiptStore(home)
    receipt = store.latest()
    assert receipt.data["snapshot_keep"] == 3
    if mode == "verified":
        script = verify.write_supervisor_script(store.directory, receipt.id)
        main = runpy.run_path(str(script))["main"]
        pids = iter([1, 2])
        clock = iter([0, 0, 0, 3, 3])
        main.__globals__.update(_health=lambda url: {"pid": next(pids)},
                                time=SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda n: None))
        assert main(["--install-root", str(root), "--pre-commit", "abc1234",
                     "--receipt", str(receipt.path), "--latest", str(store.latest_path),
                     "--receipt-id", receipt.id, "--health-url", "test",
                     "--timeout", "10", "--restart-delay", "0"]) == 0
    data = store.latest().data
    expected = copies[:2] if mode in ("verified", "no_units") else []
    assert data["snapshots_pruned"] == len(expected)
    assert sorted(data["pruned_snapshot_names"]) == [p.name for p in expected]
    assert [p for p in copies if not p.exists()] == expected

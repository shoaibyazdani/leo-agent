#!/usr/bin/env python3
"""Upgrade / reinstall / rollback QA for LEO Agent desktop installers.

Installs an older artifact, seeds a conversation marker, then exercises the
supported data-preservation paths with the newer artifact:

  1. upgrade: install the new artifact over the old one
  2. reinstall: install the new artifact over itself
  3. rollback: install the old artifact again

After every step the app must launch with its bundled backend healthy and the
seeded conversation must still be present in the same LEO_HOME database.
Clean-machine state (any previous LEO Agent data) is moved aside and restored
afterwards, exactly like qa_installed.py.

Usage::

    python scripts/desktop-release/qa_upgrade.py \
      --old-artifact LEO-Agent-0.1.1-mac-x64.dmg \
      --new-artifact LEO-Agent-0.1.1-mac-x64.dmg
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qa_common import (  # noqa: E402
    Checks,
    process_alive,
    wait_until,
    write_reports,
)
from qa_installed import (  # noqa: E402
    InstalledApp,
    expect,
    pid_file,
    read_pid_file,
)

MARKER_ID = "conv-upgrade-marker"


def install_over(app: InstalledApp, artifact: Path) -> str:
    """Install ``artifact`` over whatever is currently installed.

    On Windows the NSIS setup runs silently over the existing install. On
    macOS the DMG carries no installer, so the app bundle is replaced with the
    new one - the same effect as dragging the new app over the old one.
    """
    artifact = artifact.resolve()
    app.artifact = artifact
    if app.platform == "mac":
        if app._attached and app._mount is not None:
            subprocess.run(["hdiutil", "detach", str(app._mount)], capture_output=True)
            app._attached = False
        mount = app.work / f"mnt-{int(time.time() * 1000)}"
        mount.mkdir()
        subprocess.run(
            ["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", str(mount), str(artifact)],
            check=True,
            capture_output=True,
        )
        app._mount = mount
        app._attached = True
        try:
            bundles = sorted(mount.glob("*.app"))
            expect(bool(bundles), f"no .app in {artifact}")
            target = app.work / "Applications" / bundles[0].name
            if target.exists():
                shutil.rmtree(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["ditto", str(bundles[0]), str(target)], check=True, capture_output=True)
            app.app_dir = target
            exe_name = app._plist("CFBundleExecutable")
            app.exe = target / "Contents" / "MacOS" / exe_name
            expect(app.exe.is_file(), f"missing app executable: {app.exe}")
            subprocess.run(
                ["xattr", "-dr", "com.apple.quarantine", str(target)],
                check=False,
                capture_output=True,
            )
        finally:
            subprocess.run(["hdiutil", "detach", str(mount)], capture_output=True)
            app._attached = False
            shutil.rmtree(mount, ignore_errors=True)
        return f"{artifact.name} -> {app.app_dir}"

    result = subprocess.run([str(artifact), "/S"], capture_output=True, text=True, timeout=600)
    expect(
        result.returncode == 0,
        f"NSIS silent install failed: {result.returncode} {result.stdout} {result.stderr}",
    )
    local = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "LEO Agent"
    candidates = sorted(local.glob("*.exe")) if local.is_dir() else []
    expect(bool(candidates), f"no installed executable under {local}")
    app.exe = candidates[0]
    app.app_dir = app.exe.parent
    return f"{artifact.name} -> {app.exe}"


def launch_ready(app: InstalledApp, checks: Checks, label: str) -> dict:
    state: dict = {}

    def run():
        started = app.launch()
        health = app.wait_ready(started)
        record = read_pid_file(pid_file(app.user_data))
        state.update(
            db=Path(health["db"]),
            port=record["port"],
            pid=record["pid"],
            startup=app.startup_seconds,
        )
        return f"healthy in {app.startup_seconds}s on 127.0.0.1:{record['port']}"

    checks.run(f"{label}: launch bundled backend healthy", run)
    return state


def require(state: dict, key: str, label: str):
    """A launch-dependent value, or a recorded failure instead of a KeyError."""
    value = state.get(key)
    expect(value is not None, f"{label}: unavailable because the launch failed")
    return value


def quit_clean(app: InstalledApp, checks: Checks, label: str, state: dict) -> None:
    def run():
        backend_pid = require(state, "pid", label)
        try:
            app.quit()
            wait_until(
                lambda: not process_alive(backend_pid),
                timeout=60,
                interval=0.5,
                description="backend exit",
            )
            expect(not pid_file(app.user_data).exists(), "pid file survived the quit")
            return "clean quit, pid file removed, no orphan backend"
        finally:
            # Never let a hung app leak into the next install phase; a clean
            # quit has already exited, so this is a no-op in the passing case.
            app.force_kill()

    checks.run(f"{label}: clean quit", run)


def seed_marker(db: Path) -> str:
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
            "VALUES(?, 'api', 'upgrade', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (MARKER_ID,),
        )
        connection.commit()
    finally:
        connection.close()
    return f"seeded {MARKER_ID}"


def marker_present(db: Path) -> bool:
    connection = sqlite3.connect(db)
    try:
        row = connection.execute(
            "SELECT count(*) FROM conversations WHERE id=?", (MARKER_ID,)
        ).fetchone()
        return row[0] == 1
    finally:
        connection.close()


def assert_marker(db: Path, label: str) -> str:
    """Assert the seeded conversation survived; ``Checks`` only fails on raises."""
    expect(marker_present(db), f"{label}: seeded conversation {MARKER_ID} is missing from {db}")
    return f"{MARKER_ID} present in {db}"


def run(old_artifact: Path, new_artifact: Path, platform: str, arch: str, work_root: Path, checks: Checks) -> None:
    work = Path(tempfile.mkdtemp(prefix="leo-qa-upgrade-", dir=work_root))
    app = InstalledApp(old_artifact, platform, work)
    moved_aside: Path | None = None

    def fresh_data():
        nonlocal moved_aside
        path = app.default_user_data
        if path.exists():
            moved_aside = path.with_name(f"{path.name}.qa-upgrade-backup-{time.strftime('%Y%m%d%H%M%S')}")
            path.rename(moved_aside)
            return f"moved aside {path} -> {moved_aside}"
        return f"no previous data at {path}"

    checks.run("clean machine: no previous LEO Agent data", fresh_data)
    try:
        checks.run("install old artifact", lambda: install_over(app, old_artifact))
        old = launch_ready(app, checks, "old")
        checks.run("old: seed conversation marker", lambda: seed_marker(require(old, "db", "old")))
        quit_clean(app, checks, "old", old)

        checks.run("upgrade: install new artifact over the old build", lambda: install_over(app, new_artifact))
        upgraded = launch_ready(app, checks, "upgraded")
        checks.run("upgrade: user data preserved", lambda: assert_marker(require(upgraded, "db", "upgraded"), "upgrade"))
        quit_clean(app, checks, "upgraded", upgraded)

        checks.run("reinstall: install new artifact over itself", lambda: install_over(app, new_artifact))
        reinstalled = launch_ready(app, checks, "reinstalled")
        checks.run("reinstall: user data preserved", lambda: assert_marker(require(reinstalled, "db", "reinstalled"), "reinstall"))
        quit_clean(app, checks, "reinstalled", reinstalled)

        checks.run("rollback: install old artifact again", lambda: install_over(app, old_artifact))
        rolled_back = launch_ready(app, checks, "rollback")
        checks.run("rollback: user data preserved", lambda: assert_marker(require(rolled_back, "db", "rollback"), "rollback"))
        quit_clean(app, checks, "rollback", rolled_back)
    finally:
        app.force_kill()
        checks.run("uninstall", lambda: (app.uninstall(), "artifact uninstalled")[1])
        if app.user_data and app.user_data.exists():
            shutil.rmtree(app.user_data, ignore_errors=True)
        if moved_aside and moved_aside.exists():
            if app.default_user_data.exists():
                shutil.rmtree(app.default_user_data, ignore_errors=True)
            moved_aside.rename(app.default_user_data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--old-artifact", type=Path, required=True, help="artifact to install first and roll back to")
    parser.add_argument("--new-artifact", type=Path, required=True, help="artifact installed over the old build")
    parser.add_argument("--platform", choices=["mac", "win"], required=True)
    parser.add_argument("--arch", required=True)
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    args = parser.parse_args()

    for artifact in (args.old_artifact, args.new_artifact):
        if not artifact.resolve().is_file():
            raise SystemExit(f"artifact not found: {artifact}")

    work_root = args.work_dir or Path(tempfile.gettempdir())
    work_root.mkdir(parents=True, exist_ok=True)
    checks = Checks()
    try:
        run(args.old_artifact, args.new_artifact, args.platform, args.arch, work_root, checks)
    except Exception as exc:  # noqa: BLE001 - report setup failures as a failed check
        checks.run("upgrade QA setup", lambda: (_ for _ in ()).throw(exc))
    payload = write_reports(
        checks,
        kind="upgrade",
        platform=args.platform,
        arch=args.arch,
        json_out=args.json_out,
        md_out=args.md_out,
        extra={
            "old_artifact": str(args.old_artifact.resolve()),
            "new_artifact": str(args.new_artifact.resolve()),
        },
    )
    print(f"[qa] upgrade/reinstall/rollback QA {'PASS' if payload['ok'] else 'FAIL'} ({checks.summary()})")
    return 0 if checks.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

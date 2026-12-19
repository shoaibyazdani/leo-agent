#!/usr/bin/env python3
"""Installed-app launch QA for LEO Agent (macOS DMG / Windows NSIS).

Installs the real package artifact on a clean machine, launches the app binary
with a sanitized environment (no LEO_* variables, minimal PATH), and verifies
the shell's own managed-backend contract from the outside:

  * the bundled backend child becomes healthy on loopback
  * /desktop requires auth (401 without the bearer token)
  * <LEO_HOME>/desktop-backend.json records the child (pid + port)
  * a clean quit stops the backend, removes the pid file and leaves no orphan
  * a second launch reuses the same data directory

It also records baselines from the real run: artifact size, install size,
startup time, LEO_HOME disk use, backend RSS and Electron process-tree RSS.

Usage::

    python scripts/desktop-release/qa_installed.py --artifact LEO-Agent-0.1.0-mac-x64.dmg
    python scripts/desktop-release/qa_installed.py --artifact LEO-Agent-0.1.0-win-x64-setup.exe
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qa_common import (  # noqa: E402
    Checks,
    directory_size,
    human_bytes,
    http,
    json_body,
    platform_tag,
    process_alive,
    process_tree_rss_bytes,
    sanitized_env,
    tail,
    wait_until,
    write_reports,
)

APP_NAME = "LEO Agent"
BUNDLE_ID = "com.leo.desktop"
# Electron's app.getPath('userData') uses the app name from desktop/package.json,
# not the display productName: the packaged app writes to "leo-desktop".
APP_DIR_NAME = "leo-desktop"


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def parse_user_data_dir(command: str) -> Path | None:
    """Extract ``--user-data-dir`` from one Electron process command line.

    The value may contain spaces ("Application Support") and Windows quotes
    it, so stop at the next switch and strip the quotes.
    """
    match = re.search(r"--user-data-dir=(.+?)(?=\s--|$)", command or "")
    if not match:
        return None
    return Path(match.group(1).strip().strip('"').strip("'"))


def process_commands(root_pid: int) -> dict[int, str]:
    """pid -> command line for ``root_pid`` and all its descendants."""
    if os.name == "nt":
        script = (
            "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine "
            "| ConvertTo-Json -Compress"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=120,
        ).stdout
        rows = json.loads(out) if out.strip() else []
        if isinstance(rows, dict):
            rows = [rows]
        table = {int(row["ProcessId"]): (int(row["ParentProcessId"]), row.get("CommandLine") or "") for row in rows}
    else:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "command="],
            capture_output=True, text=True, timeout=60,
        ).stdout
        table = {}
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3:
                table[int(parts[0])] = (int(parts[1]), parts[2])
    tree = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, (ppid, _command) in table.items():
            if ppid in tree and pid not in tree:
                tree.add(pid)
                changed = True
    return {pid: table[pid][1] for pid in tree if pid in table}


def run_checked(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"{' '.join(map(str, cmd))} failed ({result.returncode}): {detail}")
    return result


def user_data_dir(platform: str) -> Path:
    if platform == "win":
        appdata = os.environ.get("APPDATA")
        return (Path(appdata) if appdata else Path.home() / "AppData" / "Roaming") / APP_DIR_NAME
    return Path.home() / "Library" / "Application Support" / APP_DIR_NAME


def pid_file(user_data: Path) -> Path:
    return user_data / "leo-home" / "desktop-backend.json"


def read_pid_file(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    expect(isinstance(data.get("pid"), int) and data["pid"] > 0, f"bad pid file: {data}")
    expect(isinstance(data.get("port"), int) and data["port"] > 0, f"pid file has no port: {data}")
    return data


def wait_health(port: int, timeout: float = 180.0) -> dict:
    base = f"http://127.0.0.1:{port}"

    def probe():
        try:
            status, _headers, payload = http(base, "/health", timeout=5)
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
            return None
        if status != 200:
            return None
        body = json_body(payload)
        return body if body.get("status") == "ok" else None

    return wait_until(probe, timeout=timeout, interval=0.5, description="installed backend /health")


class InstalledApp:
    """Install, launch, probe and quit one LEO Agent artifact."""

    def __init__(self, artifact: Path, platform: str, work: Path) -> None:
        self.artifact = artifact
        self.platform = platform
        self.work = work
        self.user_data: Path | None = None
        self.default_user_data = user_data_dir(platform)
        self.app_dir: Path | None = None
        self.exe: Path | None = None
        self.proc: subprocess.Popen | None = None
        self.log = work / "app.log"
        self._log_handle = None
        self._mount: Path | None = None
        self._attached = False

    # -- install ----------------------------------------------------------- #
    def install(self) -> str:
        if self.platform == "mac":
            return self._install_mac()
        return self._install_win()

    def _install_mac(self) -> str:
        mount = self.work / "mnt"
        mount.mkdir()
        run_checked(
            ["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", str(mount), str(self.artifact)]
        )
        self._mount = mount
        self._attached = True
        bundles = sorted(mount.glob("*.app"))
        expect(bool(bundles), f"no .app in {self.artifact}")
        self.app_dir = self.work / "Applications" / bundles[0].name
        self.app_dir.parent.mkdir()
        run_checked(["ditto", str(bundles[0]), str(self.app_dir)])
        subprocess.run(
            ["hdiutil", "detach", str(mount)], check=False, capture_output=True, text=True
        )
        self._attached = False
        exe_name = self._plist("CFBundleExecutable")
        self.exe = self.app_dir / "Contents" / "MacOS" / exe_name
        expect(self.exe.is_file(), f"missing app executable: {self.exe}")
        subprocess.run(
            ["xattr", "-dr", "com.apple.quarantine", str(self.app_dir)],
            check=False, capture_output=True,
        )
        return f"{self.artifact.name} -> {self.app_dir.relative_to(self.work)}"

    def _install_win(self) -> str:
        result = subprocess.run(
            [str(self.artifact), "/S"], capture_output=True, text=True, timeout=600
        )
        expect(result.returncode == 0, f"NSIS silent install failed: {result.returncode} {result.stdout} {result.stderr}")
        local = Path(os.environ["LOCALAPPDATA"]) / "Programs" / APP_NAME
        candidates = sorted(local.glob("*.exe")) if local.is_dir() else []
        expect(bool(candidates), f"no installed executable under {local}")
        self.exe = candidates[0]
        self.app_dir = self.exe.parent
        return f"{self.artifact.name} -> {self.exe}"

    def backend_executable(self) -> Path:
        expect(self.app_dir is not None, "app is not installed")
        if self.platform == "win":
            return self.app_dir / "resources" / "backend" / "leo-backend" / "leo-backend.exe"
        return self.app_dir / "Contents" / "Resources" / "backend" / "leo-backend" / "leo-backend"

    def _plist(self, key: str) -> str:
        out = subprocess.run(
            ["/usr/libexec/PlistBuddy", "-c", f"Print :{key}", str(self.app_dir / "Contents" / "Info.plist")],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        expect(bool(out), f"Info.plist has no {key}")
        return out

    # -- launch / quit ----------------------------------------------------- #
    def launch(self) -> float:
        expect(self.exe is not None and self.exe.is_file(), "app is not installed")
        self._log_handle = self.log.open("ab")
        env = sanitized_env(minimal_path=True)
        started = time.monotonic()
        self.proc = subprocess.Popen(  # noqa: S603 - the installed LEO Agent app
            [str(self.exe)],
            cwd=self.work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name != "nt"),
        )
        return started

    def _discover_user_data(self) -> Path | None:
        """Read the real userData path from the running Electron command lines.

        ``app.getPath('userData')`` is derived from the packaged app name
        (``leo-desktop``); hard-coding it would silently follow the wrong
        directory if packaging ever renames the app.
        """
        for command in process_commands(self.proc.pid).values():
            path = parse_user_data_dir(command)
            if path is not None:
                return path
        return None

    def wait_ready(self, started: float, timeout: float = 240.0) -> dict:
        self.user_data = wait_until(
            self._discover_user_data, timeout=timeout, interval=0.5,
            description="Electron userData directory",
        )
        record = wait_until(
            lambda: read_pid_file(pid_file(self.user_data)) if pid_file(self.user_data).is_file() else None,
            timeout=timeout, interval=0.5, description="desktop-backend.json",
        )
        health = wait_health(record["port"], timeout=timeout)
        self.startup_seconds = round(time.monotonic() - started, 2)
        return health

    def _request_windows_close(self) -> bool:
        if self.proc.poll() is not None:
            return True
        script = (
            f"$app = Get-Process -Id {self.proc.pid} -ErrorAction SilentlyContinue; "
            "if ($null -eq $app) { 'True' } else { $app.CloseMainWindow() }"
        )
        result = run_checked(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=5,
        )
        return result.stdout.strip() == "True"

    def quit(self, timeout: float = 60.0) -> None:
        expect(self.proc is not None, "app was not launched")
        deadline = time.monotonic() + timeout
        try:
            if self.platform == "mac":
                for script in (
                    f'tell application id "{BUNDLE_ID}" to quit',
                    f'tell application "{APP_NAME}" to quit',
                ):
                    result = subprocess.run(
                        ["osascript", "-e", script],
                        capture_output=True, text=True, timeout=60,
                    )
                    if result.returncode == 0:
                        break
                self.proc.wait(timeout=timeout)
            else:
                # Backend health can precede the first native window paint.
                # Wait until Windows accepts a normal close of the main window.
                wait_until(
                    self._request_windows_close, timeout=timeout,
                    description="LEO's main window to accept a close request",
                )
                self.proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except TimeoutError:
            self.force_kill()
            raise
        except subprocess.TimeoutExpired:
            self.force_kill()
            raise TimeoutError(
                f"app did not quit within {timeout:.0f}s after the close request\n{tail(self.log, 40)}"
            ) from None
        finally:
            if self._log_handle is not None:
                self._log_handle.close()
                self._log_handle = None

    def force_kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                    capture_output=True, timeout=60,
                )
            else:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None

    # -- cleanup ----------------------------------------------------------- #
    def uninstall(self) -> None:
        if self.platform == "win" and self.app_dir is not None:
            uninstaller = next(iter(sorted(self.app_dir.glob("Uninstall *.exe"))), None)
            if uninstaller is not None:
                subprocess.run([str(uninstaller), "/S"], capture_output=True, timeout=600)
        if self._attached and self._mount is not None:
            subprocess.run(["hdiutil", "detach", str(self._mount)], capture_output=True)
            self._attached = False


def run(
    artifact: Path, platform: str, arch: str, work_root: Path, checks: Checks,
    *, functional: bool = False, functional_reports: Path | None = None,
) -> dict:
    work = Path(tempfile.mkdtemp(prefix="leo-qa-installed-", dir=work_root))
    app = InstalledApp(artifact, platform, work)
    baselines: dict = {"artifact_bytes": artifact.stat().st_size}
    backend_pid: dict = {}
    backend_db: dict = {}
    moved_aside: Path | None = None

    def fresh_data():
        nonlocal moved_aside
        path = app.default_user_data
        if path.exists():
            moved_aside = path.with_name(f"{path.name}.qa-backup-{time.strftime('%Y%m%d%H%M%S')}")
            path.rename(moved_aside)
            return f"moved aside {path} -> {moved_aside}"
        return f"no previous data at {path}"

    checks.run("clean machine: no previous LEO Agent data", fresh_data)

    checks.run("install artifact", app.install, skip_reason=None)

    def functional_qa():
        exe = app.backend_executable()
        expect(exe.is_file(), f"bundled backend missing: {exe}")
        report_dir = functional_reports or (work / "functional")
        report_dir.mkdir(parents=True, exist_ok=True)
        json_out = report_dir / f"qa-backend-{platform}-{arch}.json"
        md_out = report_dir / f"qa-backend-{platform}-{arch}.md"
        result = subprocess.run(
            [
                sys.executable, str(Path(__file__).with_name("qa_backend.py")),
                "--exe", str(exe), "--work-dir", str(work / "functional-work"),
                "--json-out", str(json_out), "--md-out", str(md_out),
            ],
            capture_output=True, text=True, timeout=1800,
        )
        expect(json_out.is_file(), f"functional QA wrote no report: {result.stdout[-1000:]} {result.stderr[-1000:]}")
        payload = json.loads(json_out.read_text(encoding="utf-8"))
        baselines["functional"] = payload["summary"]
        expect(result.returncode == 0, f"functional QA failed ({payload['summary']}): {result.stdout[-2000:]}")
        return f"functional QA passed against the bundled backend ({payload['summary']})"

    checks.run(
        "functional QA: installed backend executable",
        functional_qa,
        skip_reason=None if functional else "pass --with-functional-qa to run",
    )

    def first_launch():
        started = app.launch()
        health = app.wait_ready(started)
        record = read_pid_file(pid_file(app.user_data))
        backend_pid.update(record)
        backend_db["path"] = Path(health["db"])
        expect(health.get("tools", 0) > 0, f"backend health has no tools: {health}")
        return f"healthy in {app.startup_seconds}s on 127.0.0.1:{record['port']} (backend pid {record['pid']})"

    checks.run("launch: bundled backend healthy on loopback", first_launch)

    def pid_file_contract():
        record = read_pid_file(pid_file(app.user_data))
        expect(record["pid"] == backend_pid["pid"], f"pid changed: {record} vs {backend_pid}")
        expect(record.get("executable"), f"pid file records no executable: {record}")
        expect(Path(record["executable"]).is_file(), f"recorded executable missing: {record['executable']}")
        expect(process_alive(record["pid"]), "recorded backend pid is not alive")
        return f"pid {record['pid']} port {record['port']} exe {record['executable']}"

    checks.run("pid file: records the live backend", pid_file_contract)

    def auth_required():
        base = f"http://127.0.0.1:{backend_pid['port']}"
        status, _headers, payload = http(base, "/desktop")
        expect(status == 401, f"GET /desktop without token -> {status}: {payload[:200]!r}")
        status, _headers, payload = http(base, "/status")
        expect(status == 401, f"GET /status without token -> {status}: {payload[:200]!r}")
        return "GET /desktop and /status without token -> 401"

    checks.run("auth: /desktop requires the bearer token", auth_required)

    def baselines_idle():
        time.sleep(2.0)
        db = backend_db["path"]
        expect(db.is_file(), f"no database at {db}")
        backend_rss = process_tree_rss_bytes(backend_pid["pid"])
        electron_rss = process_tree_rss_bytes(app.proc.pid)
        baselines.update(
            {
                "install_bytes": directory_size(app.app_dir),
                "leo_home_bytes": directory_size(app.user_data),
                "db_bytes": db.stat().st_size,
                "startup_seconds": app.startup_seconds,
                "backend_rss_bytes": backend_rss,
                "electron_tree_rss_bytes": electron_rss,
            }
        )
        return (
            f"install {human_bytes(baselines['install_bytes'])} | leo-home {human_bytes(baselines['leo_home_bytes'])} | "
            f"startup {app.startup_seconds}s | backend RSS {human_bytes(backend_rss)} | "
            f"Electron tree RSS {human_bytes(electron_rss)}"
        )

    checks.run("baselines: size, startup, disk, idle memory", baselines_idle)

    def minimum_os():
        if platform != "mac":
            return "not applicable outside macOS"
        value = app._plist("LSMinimumSystemVersion")
        baselines["minimum_os"] = value
        return f"LSMinimumSystemVersion={value} (read from the packaged Info.plist)"

    checks.run("minimum OS: read from the packaged Info.plist", minimum_os)

    def first_quit():
        db = backend_db["path"]
        app.quit()
        wait_until(lambda: not process_alive(backend_pid["pid"]), timeout=60, description="backend exit")
        connection = sqlite3.connect(db)
        try:
            connection.execute(
                "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
                "VALUES('conv-qa-second-launch', 'api', 'qa', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
            )
            connection.commit()
        finally:
            connection.close()
        return "clean quit, marker row written while stopped"

    checks.run("quit: clean exit stops the backend", first_quit)

    def no_orphans():
        expect(not process_alive(backend_pid["pid"]), f"backend {backend_pid['pid']} survived the quit")
        expect(not pid_file(app.user_data).exists(), f"pid file survived the quit: {pid_file(app.user_data)}")
        expect(app.proc.poll() is not None, "Electron main process is still running")
        return "backend gone, pid file removed, Electron exited"

    checks.run("quit: no orphan process, pid file removed", no_orphans)

    def second_launch():
        started = app.launch()
        app.wait_ready(started)
        record = read_pid_file(pid_file(app.user_data))
        expect(record["port"] != backend_pid["port"] or record["pid"] != backend_pid["pid"],
               "second launch reused a live backend instead of starting its own")
        connection = sqlite3.connect(backend_db["path"])
        try:
            row = connection.execute(
                "SELECT id FROM conversations WHERE id='conv-qa-second-launch'"
            ).fetchone()
        finally:
            connection.close()
        expect(row is not None, "second launch did not reuse the existing database")
        return f"relaunched on port {record['port']}, marker row still present"

    checks.run("second launch: reuses the existing data", second_launch)

    def final_quit():
        pid = read_pid_file(pid_file(app.user_data))["pid"]
        app.quit()
        wait_until(lambda: not process_alive(pid), timeout=60, description="backend exit after second quit")
        expect(not pid_file(app.user_data).exists(), "pid file survived the second quit")
        return "second quit clean"

    checks.run("second launch: clean quit", final_quit)

    def cleanup():
        app.force_kill()
        app.uninstall()
        if app.user_data and app.user_data.exists():
            shutil.rmtree(app.user_data, ignore_errors=True)
        if moved_aside and moved_aside.exists():
            if app.default_user_data.exists():
                shutil.rmtree(app.default_user_data, ignore_errors=True)
            moved_aside.rename(app.default_user_data)
        return "artifact uninstalled, QA data removed, previous data restored"

    checks.run("uninstall", cleanup)
    if not checks.ok:
        baselines["app_log"] = tail(app.log, 60)
    return baselines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--artifact", type=Path, required=True, help="DMG or NSIS setup executable")
    parser.add_argument("--platform", choices=["mac", "win"], default=None)
    parser.add_argument("--arch", default=None)
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    parser.add_argument("--with-functional-qa", action="store_true", help="also run qa_backend.py against the bundled backend")
    args = parser.parse_args()

    artifact = args.artifact.resolve()
    if not artifact.is_file():
        raise SystemExit(f"artifact not found: {artifact}")
    guessed_platform, guessed_arch = platform_tag()
    platform = args.platform or ("win" if artifact.suffix.lower() in {".exe", ".msi"} else "mac")
    arch = args.arch or guessed_arch
    work_root = args.work_dir or Path(tempfile.gettempdir())
    work_root.mkdir(parents=True, exist_ok=True)

    checks = Checks()
    baselines: dict = {}
    try:
        baselines = run(
            artifact, platform, arch, work_root, checks,
            functional=args.with_functional_qa,
            functional_reports=args.json_out.parent if args.json_out else None,
        )
    except Exception as exc:  # noqa: BLE001 - report setup failures as a failed check
        checks.run("installed-app QA setup", lambda: (_ for _ in ()).throw(exc))
    payload = write_reports(
        checks,
        kind="installed",
        platform=platform,
        arch=arch,
        json_out=args.json_out,
        md_out=args.md_out,
        extra={"baselines": baselines, "artifact": str(artifact)},
    )
    print(f"[qa] installed-app QA {'PASS' if payload['ok'] else 'FAIL'} ({checks.summary()})")
    return 0 if checks.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

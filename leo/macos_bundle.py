"""Minimal macOS ``.app`` launcher bundle for the LEO LaunchAgent.

When ``launchd`` runs ``/bin/sh ~/.config/leo/serve.sh`` directly, the Python
process has no enclosing ``.app`` bundle, so macOS TCC permission prompts
(Desktop, Documents, Downloads, etc.) blame ``"python3.12"`` instead of LEO.

Wrapping the LaunchAgent in ``~/Applications/LEO Agent.app`` with a small
compiled Mach-O launcher that spawns the target command as a **child** process
(never replacing itself via ``execve``) keeps ``LEO Agent.app`` as the TCC
responsible process, so prompts display **"LEO Agent"** and the usage
descriptions from ``Info.plist``.

The helper is skipped gracefully if ``clang`` or ``codesign`` is unavailable,
and it keeps a build stamp so re-running onboarding does not re-sign an
unchanged bundle and reset existing macOS permission grants.
"""

from __future__ import annotations

import hashlib
import os
import plistlib
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

APP_NAME = "LEO Agent"
BUNDLE_DIR_NAME = f"{APP_NAME}.app"
BUNDLE_IDENTIFIER = "com.leo.agent"
EXECUTABLE_NAME = "leo-agent"
BUNDLE_VERSION = "0.1.2"
STAMP_FILENAME = ".leo-launcher-stamp"

USAGE_DESCRIPTIONS: dict[str, str] = {
    "NSDesktopFolderUsageDescription": (
        "LEO Agent needs access to your Desktop folder when you ask it to "
        "read, search, or edit files there."
    ),
    "NSDocumentsFolderUsageDescription": (
        "LEO Agent needs access to your Documents folder when you ask it to "
        "read, search, or edit files there."
    ),
    "NSDownloadsFolderUsageDescription": (
        "LEO Agent needs access to your Downloads folder when you ask it to "
        "read, search, or edit files there."
    ),
    "NSNetworkVolumesUsageDescription": (
        "LEO Agent needs access to network volumes when you ask it to work "
        "with files stored there."
    ),
    "NSRemovableVolumesUsageDescription": (
        "LEO Agent needs access to removable volumes when you ask it to work "
        "with files stored there."
    ),
}

# Spawns argv[1..] as a child process and stays alive waiting for it so macOS
# TCC keeps this .app bundle as the responsible process for the Python backend.
_LAUNCHER_SOURCE = r"""#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/wait.h>
#include <unistd.h>

static volatile sig_atomic_t g_child_pid = -1;

static void forward_signal(int sig) {
    pid_t pid = (pid_t)g_child_pid;
    if (pid > 0) {
        kill(pid, sig);
    }
}

int main(int argc, char *argv[]) {
    if (argc < 2 || argv[1][0] == '\0') {
        fprintf(stderr, "leo-agent: usage: %s <command> [args...]\n", argc > 0 ? argv[0] : "leo-agent");
        return 2;
    }

    sigset_t block_set, old_set;
    sigemptyset(&block_set);
    sigaddset(&block_set, SIGTERM);
    sigaddset(&block_set, SIGINT);
    sigaddset(&block_set, SIGHUP);
    if (sigprocmask(SIG_BLOCK, &block_set, &old_set) != 0) {
        perror("leo-agent: sigprocmask");
        return 1;
    }

    pid_t pid = fork();
    if (pid < 0) {
        perror("leo-agent: fork");
        return 1;
    }
    if (pid == 0) {
        sigprocmask(SIG_SETMASK, &old_set, NULL);
        execv(argv[1], &argv[1]);
        perror("leo-agent: execv");
        _exit(127);
    }

    g_child_pid = (sig_atomic_t)pid;

    struct sigaction sa;
    sa.sa_handler = forward_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = SA_RESTART;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    sigprocmask(SIG_SETMASK, &old_set, NULL);

    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            perror("leo-agent: waitpid");
            return 1;
        }
    }

    if (WIFEXITED(status)) {
        return WEXITSTATUS(status);
    }
    if (WIFSIGNALED(status)) {
        return 128 + WTERMSIG(status);
    }
    return 1;
}
"""


@dataclass(frozen=True)
class BundleResult:
    """Outcome of building or reusing the macOS launcher bundle."""

    ok: bool
    bundle_path: Path | None = None
    executable_path: Path | None = None
    rebuilt: bool = False
    detail: str = ""


def default_bundle_path(home: Path | None = None) -> Path:
    """Return ``~/Applications/LEO Agent.app`` (no admin privileges needed)."""
    base = Path.home() if home is None else Path(home)
    return base / "Applications" / BUNDLE_DIR_NAME


def build_info_plist(
    *,
    app_name: str = APP_NAME,
    bundle_identifier: str = BUNDLE_IDENTIFIER,
    executable_name: str = EXECUTABLE_NAME,
    version: str = BUNDLE_VERSION,
) -> bytes:
    """Serialize ``Contents/Info.plist`` for the background launcher bundle."""
    payload: dict[str, Any] = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": app_name,
        "CFBundleExecutable": executable_name,
        "CFBundleIdentifier": bundle_identifier,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": app_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "LSUIElement": True,
        **USAGE_DESCRIPTIONS,
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def _compute_stamp(info_plist: bytes) -> str:
    digest = hashlib.sha256()
    digest.update(info_plist)
    digest.update(b"\0")
    digest.update(_LAUNCHER_SOURCE.encode("utf-8"))
    return digest.hexdigest()


def ensure_macos_launcher_bundle(
    *,
    home: Path | None = None,
    bundle_path: Path | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> BundleResult:
    """Create (or reuse) the ad-hoc-signed ``LEO Agent.app`` launcher bundle.

    Rebuilding is skipped when the stamp and executable match so existing
    macOS TCC grants tied to the bundle signature are preserved.
    """
    target = default_bundle_path(home) if bundle_path is None else Path(bundle_path)
    contents = target / "Contents"
    macos_dir = contents / "MacOS"
    resources_dir = contents / "Resources"
    executable = macos_dir / EXECUTABLE_NAME
    plist_file = contents / "Info.plist"
    stamp_file = resources_dir / STAMP_FILENAME

    info_plist = build_info_plist()
    stamp = _compute_stamp(info_plist)

    if (
        executable.is_file()
        and os.access(executable, os.X_OK)
        and plist_file.is_file()
        and stamp_file.is_file()
    ):
        try:
            if stamp_file.read_text(encoding="utf-8").strip() == stamp:
                return BundleResult(
                    ok=True,
                    bundle_path=target,
                    executable_path=executable,
                    rebuilt=False,
                    detail=f"reused {target}",
                )
        except OSError:
            pass

    find_tool = which or shutil.which
    clang = find_tool("clang")
    if not clang:
        return BundleResult(
            ok=False,
            detail="clang not found; install Xcode Command Line Tools to wrap LEO as LEO Agent.app",
        )
    codesign = find_tool("codesign")
    if not codesign:
        return BundleResult(
            ok=False,
            detail="codesign not found; cannot sign LEO Agent.app launcher bundle",
        )

    runner = run or subprocess.run
    target.parent.mkdir(parents=True, exist_ok=True)
    staging_root = Path(tempfile.mkdtemp(prefix=".leo-agent-bundle-", dir=str(target.parent)))
    staged_bundle = staging_root / target.name
    try:
        staged_contents = staged_bundle / "Contents"
        staged_macos = staged_contents / "MacOS"
        staged_resources = staged_contents / "Resources"
        staged_macos.mkdir(parents=True, exist_ok=True)
        staged_resources.mkdir(parents=True, exist_ok=True)

        source_file = staging_root / "leo-agent.c"
        source_file.write_text(_LAUNCHER_SOURCE, encoding="utf-8")
        staged_exe = staged_macos / EXECUTABLE_NAME

        compile_proc = runner(
            [
                clang,
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                str(source_file),
                "-o",
                str(staged_exe),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if compile_proc.returncode != 0:
            err = str(getattr(compile_proc, "stderr", "") or "").strip()
            return BundleResult(
                ok=False,
                detail=f"failed to compile LEO Agent launcher ({compile_proc.returncode}): {err}".strip(),
            )
        staged_exe.chmod(0o755)
        (staged_contents / "Info.plist").write_bytes(info_plist)
        (staged_resources / STAMP_FILENAME).write_text(stamp + "\n", encoding="utf-8")

        sign_proc = runner(
            [codesign, "--force", "--sign", "-", str(staged_bundle)],
            capture_output=True,
            text=True,
            check=False,
        )
        if sign_proc.returncode != 0:
            err = str(getattr(sign_proc, "stderr", "") or "").strip()
            return BundleResult(
                ok=False,
                detail=f"failed to sign LEO Agent.app ({sign_proc.returncode}): {err}".strip(),
            )

        backup = target.parent / f".{target.name}.old"
        if backup.exists():
            shutil.rmtree(backup)
        if target.exists():
            target.rename(backup)
        try:
            staged_bundle.rename(target)
        except OSError:
            if backup.exists() and not target.exists():
                backup.rename(target)
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)

        return BundleResult(
            ok=True,
            bundle_path=target,
            executable_path=executable,
            rebuilt=True,
            detail=f"installed {target}",
        )
    except OSError as exc:
        return BundleResult(ok=False, detail=f"failed to create LEO Agent.app: {exc}")
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

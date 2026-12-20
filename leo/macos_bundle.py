"""Minimal macOS ``.app`` launcher bundle for the LEO LaunchAgent.

When ``launchd`` runs ``/bin/sh ~/.config/leo/serve.sh`` directly, the Python
process has no enclosing ``.app`` bundle, so macOS TCC permission prompts
(Desktop, Documents, Downloads, etc.) blame ``"python3.12"`` instead of LEO.

Wrapping the LaunchAgent in ``~/Applications/LEO Agent.app`` with a small
compiled Mach-O launcher that spawns the target command as a **child** process
(never replacing itself via ``execve``) keeps ``LEO Agent.app`` as the TCC
responsible process, so prompts display **"LEO Agent"** and the usage
descriptions from ``Info.plist``.

The helper is skipped gracefully if ``clang`` or ``codesign`` is unavailable
(or if the bundle parent cannot be created), and it keeps a build stamp plus
a ``codesign --verify --strict`` check so re-running onboarding reuses an
intact, unchanged bundle without resetting existing macOS permission grants.
Version fields are excluded from the stamp: a LEO release bump alone never
re-signs the bundle, so it never resets TCC grants tied to its cdhash.

Note: this LaunchAgent bundle (``com.leo.agent``) and the packaged Electron
app (``com.leo.desktop``) deliberately both display as **"LEO Agent"** in
macOS Privacy & Security settings with separate grants so users recognize LEO
in prompts regardless of how it is running.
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

from . import __version__ as BUNDLE_VERSION

APP_NAME = "LEO Agent"
BUNDLE_DIR_NAME = f"{APP_NAME}.app"
BUNDLE_IDENTIFIER = "com.leo.agent"
EXECUTABLE_NAME = "leo-agent"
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
    "NSAppleEventsUsageDescription": (
        "LEO Agent uses Apple Events to show notifications and dialogs when "
        "you ask it to interact with macOS."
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
    version: str | None = None,
) -> bytes:
    """Serialize ``Contents/Info.plist`` for the background launcher bundle."""
    if version is None:
        version = BUNDLE_VERSION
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


# Version fields live in the plist but not in the stamp: the bundle's cdhash
# decides its TCC identity, so a version-only change must not trigger a
# rebuild/re-sign that would reset existing grants.
_UNSTAMPED_PLIST_KEYS = ("CFBundleVersion", "CFBundleShortVersionString")


def _compute_stamp(info_plist: bytes) -> str:
    payload = plistlib.loads(info_plist)
    for key in _UNSTAMPED_PLIST_KEYS:
        payload.pop(key, None)
    digest = hashlib.sha256()
    digest.update(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True))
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
    find_tool = which or shutil.which
    runner = run or subprocess.run

    if (
        executable.is_file()
        and os.access(executable, os.X_OK)
        and plist_file.is_file()
        and stamp_file.is_file()
    ):
        try:
            stamp_ok = stamp_file.read_text(encoding="utf-8").strip() == stamp
        except OSError:
            stamp_ok = False
        if stamp_ok:
            sig_ok = True
            verify_codesign = find_tool("codesign")
            if verify_codesign:
                try:
                    verify_proc = runner(
                        [verify_codesign, "--verify", "--strict", str(target)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                except OSError:
                    # Treat an unexecutable codesign as a failed verification so
                    # we fall through to the rebuild path (which degrades to
                    # BundleResult(ok=False)) instead of breaking onboarding.
                    sig_ok = False
                else:
                    sig_ok = verify_proc.returncode == 0
            if sig_ok:
                return BundleResult(
                    ok=True,
                    bundle_path=target,
                    executable_path=executable,
                    rebuilt=False,
                    detail=f"reused {target}",
                )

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

    staging_root: Path | None = None
    backup_root: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        staging_root = Path(tempfile.mkdtemp(prefix=".leo-agent-bundle-", dir=str(target.parent)))
        staged_bundle = staging_root / target.name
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

        backup: Path | None = None
        if target.exists():
            backup_root = Path(tempfile.mkdtemp(prefix=f".{target.name}.old-", dir=str(target.parent)))
            backup = backup_root / target.name
            target.rename(backup)
        try:
            staged_bundle.rename(target)
        except OSError:
            if backup is not None and backup.exists() and not target.exists():
                backup.rename(target)
            raise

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
        if staging_root is not None:
            shutil.rmtree(staging_root, ignore_errors=True)
        if backup_root is not None:
            shutil.rmtree(backup_root, ignore_errors=True)

"""Tests for the macOS LEO Agent launcher bundle and TCC identity metadata."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from leo import __version__, macos_bundle, onboarding_wizard


def test_info_plist_declares_leo_agent_identity_and_usage_descriptions() -> None:
    data = plistlib.loads(macos_bundle.build_info_plist())
    assert data["CFBundleDisplayName"] == "LEO Agent"
    assert data["CFBundleName"] == "LEO Agent"
    assert data["CFBundleIdentifier"] == "com.leo.agent"
    assert data["CFBundleExecutable"] == "leo-agent"
    assert data["CFBundlePackageType"] == "APPL"
    assert data["CFBundleShortVersionString"] == __version__
    assert data["CFBundleVersion"] == __version__
    assert data["LSUIElement"] is True
    for key in (
        "NSDesktopFolderUsageDescription",
        "NSDocumentsFolderUsageDescription",
        "NSDownloadsFolderUsageDescription",
        "NSNetworkVolumesUsageDescription",
        "NSRemovableVolumesUsageDescription",
        "NSAppleEventsUsageDescription",
    ):
        assert key in data
        assert "LEO Agent" in data[key]


def test_electron_builder_declares_macos_folder_usage_descriptions() -> None:
    config_path = Path(__file__).resolve().parents[1] / "desktop" / "electron-builder.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    extend = config["mac"]["extendInfo"]
    for key in macos_bundle.USAGE_DESCRIPTIONS:
        assert key in extend
        assert "LEO Agent" in extend[key]


def test_ensure_bundle_builds_once_and_reuses_unchanged_bundle(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[0] == "/usr/bin/clang":
            out_idx = cmd.index("-o") + 1
            out = Path(cmd[out_idx])
            out.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_which(name: str) -> str | None:
        return {"clang": "/usr/bin/clang", "codesign": "/usr/bin/codesign"}.get(name)

    first = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, run=fake_run, which=fake_which
    )
    assert first.ok and first.rebuilt
    assert first.bundle_path == tmp_path / "Applications" / "LEO Agent.app"
    assert first.executable_path == first.bundle_path / "Contents" / "MacOS" / "leo-agent"
    assert len(calls) == 2
    assert calls[0][0] == "/usr/bin/clang"
    assert calls[1][:4] == ["/usr/bin/codesign", "--force", "--sign", "-"]

    plist = plistlib.loads((first.bundle_path / "Contents" / "Info.plist").read_bytes())
    assert plist["CFBundleDisplayName"] == "LEO Agent"

    calls.clear()
    second = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, run=fake_run, which=fake_which
    )
    assert second.ok and not second.rebuilt
    assert second.executable_path == first.executable_path
    assert calls == [
        ["/usr/bin/codesign", "--verify", "--strict", str(first.bundle_path)]
    ]


def test_ensure_bundle_reuses_when_only_version_changes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[0] == "/usr/bin/clang":
            out = Path(cmd[cmd.index("-o") + 1])
            out.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_which(name: str) -> str | None:
        return {"clang": "/usr/bin/clang", "codesign": "/usr/bin/codesign"}.get(name)

    first = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, run=fake_run, which=fake_which
    )
    assert first.ok and first.rebuilt

    # A LEO release bump changes Info.plist but must not re-sign the bundle,
    # otherwise its cdhash changes and macOS TCC grants are reset.
    monkeypatch.setattr(macos_bundle, "BUNDLE_VERSION", "999.0.0")
    calls.clear()
    second = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, run=fake_run, which=fake_which
    )
    assert second.ok and not second.rebuilt
    assert calls == [
        ["/usr/bin/codesign", "--verify", "--strict", str(first.bundle_path)]
    ]


def test_ensure_bundle_treats_codesign_exec_failure_as_failed_verification(
    tmp_path: Path,
) -> None:
    def fake_which(name: str) -> str | None:
        return {"clang": "/usr/bin/clang", "codesign": "/usr/bin/codesign"}.get(name)

    def working_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "/usr/bin/clang":
            out = Path(cmd[cmd.index("-o") + 1])
            out.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    first = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, run=working_run, which=fake_which
    )
    assert first.ok and first.rebuilt

    def failing_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "/usr/bin/clang":
            out = Path(cmd[cmd.index("-o") + 1])
            out.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise OSError("cannot execute codesign")

    result = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, run=failing_run, which=fake_which
    )
    assert not result.ok
    assert "failed to create LEO Agent.app" in result.detail


def test_ensure_bundle_rebuilds_when_signature_check_fails_and_keeps_unrelated_old_dir(
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []
    verify_ok = False

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[0] == "/usr/bin/clang":
            out = Path(cmd[cmd.index("-o") + 1])
            out.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["/usr/bin/codesign", "--verify"]:
            return subprocess.CompletedProcess(cmd, 0 if verify_ok else 1, "", "bad sig")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_which(name: str) -> str | None:
        return {"clang": "/usr/bin/clang", "codesign": "/usr/bin/codesign"}.get(name)

    first = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, run=fake_run, which=fake_which
    )
    assert first.ok and first.rebuilt

    unrelated_old = tmp_path / "Applications" / ".LEO Agent.app.old"
    unrelated_old.mkdir()
    sentinel = unrelated_old / "keep.txt"
    sentinel.write_text("unrelated", encoding="utf-8")

    calls.clear()
    rebuilt = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, run=fake_run, which=fake_which
    )
    assert rebuilt.ok and rebuilt.rebuilt
    assert calls[0][:3] == ["/usr/bin/codesign", "--verify", "--strict"]
    assert any(cmd[0] == "/usr/bin/clang" for cmd in calls)
    assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "unrelated"


def test_ensure_bundle_returns_failure_when_parent_cannot_be_created(
    tmp_path: Path,
) -> None:
    # A regular file where ~/Applications would be causes mkdir to raise FileExistsError/OSError.
    blocker = tmp_path / "Applications"
    blocker.write_text("not a directory", encoding="utf-8")

    result = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path,
        which=lambda name: {"clang": "/usr/bin/clang", "codesign": "/usr/bin/codesign"}.get(name),
    )
    assert not result.ok
    assert "failed to create LEO Agent.app" in result.detail


def test_ensure_bundle_reports_missing_tools(tmp_path: Path) -> None:
    no_clang = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path, which=lambda name: None
    )
    assert not no_clang.ok
    assert "clang" in no_clang.detail

    no_codesign = macos_bundle.ensure_macos_launcher_bundle(
        home=tmp_path,
        which=lambda name: "/usr/bin/clang" if name == "clang" else None,
    )
    assert not no_codesign.ok
    assert "codesign" in no_codesign.detail


def test_install_service_darwin_uses_app_bundle_and_falls_back(
    tmp_path: Path, monkeypatch: Any
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    env_file = tmp_path / "env"
    env_file.write_text("", encoding="utf-8")
    cfg_file = tmp_path / "leo.yaml"
    cfg_file.write_text("", encoding="utf-8")

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    launched: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        launched.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    exe = fake_home / "Applications" / "LEO Agent.app" / "Contents" / "MacOS" / "leo-agent"
    monkeypatch.setattr(
        macos_bundle,
        "ensure_macos_launcher_bundle",
        lambda **kwargs: macos_bundle.BundleResult(
            ok=True,
            bundle_path=exe.parents[2],
            executable_path=exe,
            rebuilt=True,
            detail="installed",
        ),
    )

    result = onboarding_wizard.install_service(
        repo_dir=repo, env_file=env_file, config_path=cfg_file, run=fake_run
    )
    assert result["ok"]
    assert "LEO Agent.app" in result["detail"]

    plist_path = fake_home / "Library" / "LaunchAgents" / "com.leo.agent.plist"
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["ProgramArguments"] == [
        str(exe),
        "/bin/sh",
        str(fake_home / ".config" / "leo" / "serve.sh"),
    ]
    assert any(cmd[0] == "launchctl" and cmd[1] == "bootstrap" for cmd in launched)

    monkeypatch.setattr(
        macos_bundle,
        "ensure_macos_launcher_bundle",
        lambda **kwargs: macos_bundle.BundleResult(ok=False, detail="clang not found"),
    )
    fallback = onboarding_wizard.install_service(
        repo_dir=repo, env_file=env_file, config_path=cfg_file, run=fake_run
    )
    assert fallback["ok"]
    assert "clang not found" in fallback["detail"]
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["ProgramArguments"] == [
        "/bin/sh",
        str(fake_home / ".config" / "leo" / "serve.sh"),
    ]


@pytest.mark.skipif(
    sys.platform != "darwin"
    or shutil.which("clang") is None
    or shutil.which("codesign") is None,
    reason="requires macOS with clang and codesign",
)
def test_real_macos_bundle_compiles_signs_and_forwards_signals(tmp_path: Path) -> None:
    result = macos_bundle.ensure_macos_launcher_bundle(
        bundle_path=tmp_path / "LEO Agent.app"
    )
    assert result.ok, result.detail
    assert result.bundle_path is not None and result.executable_path is not None

    verify = subprocess.run(
        ["codesign", "--verify", "--strict", str(result.bundle_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify.returncode == 0, verify.stderr

    # Propagates child exit code without replacing the launcher process.
    exit_code = subprocess.run(
        [str(result.executable_path), "/bin/sh", "-c", "exit 7"],
        check=False,
    ).returncode
    assert exit_code == 7

    # Forwards SIGTERM cleanly to the child process.
    marker = tmp_path / "child.pid"
    script = tmp_path / "wait.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"echo $$ > '{marker}'\n"
        "trap 'exit 0' TERM\n"
        "while :; do sleep 0.1; done\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    proc = subprocess.Popen([str(result.executable_path), "/bin/sh", str(script)])
    deadline = time.monotonic() + 5.0
    while not marker.is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.is_file(), "child script did not start"
    child_pid = int(marker.read_text(encoding="utf-8").strip())
    assert child_pid != proc.pid  # Launcher stayed alive as parent (TCC responsibility).

    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=5.0) == 0
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

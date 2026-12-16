"""Contracts for the shared Updates dialog (dashboard + Electron).

``updates.js`` is plain browser JavaScript rendered into a shadow DOM, so
these tests read the shipped source and assert the behavioural contracts the
backend suite cannot see: a packaged desktop install must show its installed
version and point at the official release download, never offer the git
install action, and a git checkout must keep the existing update flow.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UPDATES_JS = ROOT / "leo" / "interfaces" / "static" / "ui" / "updates.js"
SOURCE = UPDATES_JS.read_text(encoding="utf-8")
RELEASE_URL = "https://github.com/shoaibyazdani/leo-agent/releases/latest"


def block(start: str, end: str) -> str:
    """Return the source slice between two markers, failing if either is absent."""
    assert start in SOURCE, f"missing marker {start!r}"
    tail = SOURCE.split(start, 1)[1]
    assert end in tail, f"missing closing marker {end!r}"
    return tail.split(end, 1)[0]


def test_packaged_desktop_needs_the_shell_and_a_non_git_install_kind() -> None:
    packaged = block("isPackagedDesktop(data) {", "openRelease() {")
    assert "const bridge = window.leo;" in packaged
    assert "typeof bridge.invoke === 'function'" in packaged
    assert "data.install_kind === 'standalone'" in packaged
    assert "data.install_kind === 'unknown'" in packaged
    assert "install_kind === 'git'" not in packaged


def test_installed_version_prefers_shell_status_and_falls_back_to_health() -> None:
    version = block("async installedVersion() {", "// A packaged desktop")
    assert "bridge.invoke('leo:api-status')" in version
    assert "shell.shellVersion" in version
    assert "fetch('/health')" in version
    assert "health.version" in version


def test_packaged_desktop_offers_release_download_and_no_git_install() -> None:
    assert f"const RELEASE_URL = '{RELEASE_URL}';" in SOURCE
    packaged = block("async showPackagedInstall() {", "check(manual) {")
    assert "LEO Desktop is updated by installing a new official release" in packaged
    assert "['Download latest release', () => this.openRelease()]" in packaged
    assert "Install update" not in packaged
    assert "apply(" not in packaged
    assert "Automatic updates and staged rollout are not available yet" in packaged
    opener = block("openRelease() {", "async showPackagedInstall() {")
    assert "window.open(RELEASE_URL, '_blank', 'noopener')" in opener


def test_packaged_branch_returns_before_any_checkout_action() -> None:
    check = block("check(manual) {", "apply(target, approvalId) {")
    packaged_at = check.index("if (this.isPackagedDesktop(data))")
    actions_at = check.index("const actions =")
    assert packaged_at < actions_at
    assert "await this.showPackagedInstall();" in check[packaged_at:actions_at]
    assert "return;" in check[packaged_at:actions_at]


def test_git_checkout_keeps_the_existing_update_flow() -> None:
    check = block("check(manual) {", "apply(target, approvalId) {")
    assert "['Last update', () => this.status()]" in check
    assert "['Check again', () => this.check(true)]" in check
    assert "if (data.available) actions.push(['Install update', () => this.apply(data.target)]);" in check
    apply = block("apply(target, approvalId) {", "deny(id) {")
    assert "'/updates/apply'" in apply
    assert "'/approvals/'" in apply
    assert "window.leo.invoke('leo:reload')" in apply


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_updates_javascript_passes_node_check() -> None:
    subprocess.run(["node", "--check", str(UPDATES_JS)], check=True)

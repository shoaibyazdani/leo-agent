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
    assert "Download the latest official release and run its installer" in packaged
    assert "['Download latest release', () => this.openRelease()]" in packaged
    assert "Install update" not in packaged
    assert "apply(" not in packaged
    assert "Automatic updates are not available for this installation" in packaged
    opener = block("openRelease() {", "async showPackagedInstall() {")
    assert "window.open(RELEASE_URL, '_blank', 'noopener')" in opener


def test_packaged_branch_returns_before_any_checkout_action() -> None:
    check = block("check(manual) {", "apply(target, approvalId, highlights) {")
    packaged_at = check.index("if (this.nativeUpdateEnabled) {")
    actions_at = check.index("const [title, summary] =")
    assert packaged_at < actions_at
    assert "await this.showPackagedInstall();" in check[packaged_at:actions_at]
    assert "return;" in check[packaged_at:actions_at]


def test_native_restart_only_uses_the_desktop_bridge_when_update_is_ready() -> None:
    native = block('async refreshNativeUpdate() {', 'async showPackagedInstall() {')
    assert "if (!this.nativeUpdateEnabled || !shell?.packagedUpdate || this.awaitingDecision) return false" in native
    assert "phase === 'ready'" in native
    assert "window.leo.invoke('leo:restart-to-update')" in native
    assert "'/updates/apply'" not in native


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_git_checkout_keeps_the_existing_update_flow() -> None:
    subprocess.run(
        ["node", "-e", r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
let Updates;
const hostWindow = {};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
  customElements: { define: (_name, Type) => { Updates = Type; } },
  HTMLElement: class {},
  window: hostWindow,
});

(async () => {
  const target = 'a'.repeat(40);
  for (const inShell of [true, false]) {
    const wire = [];
    const ipc = [];
    hostWindow.leo = inShell ? {
      packagedUpdate: true,
      async invoke(channel) {
        ipc.push(channel);
        assert.ok(['leo:api-status', 'leo:reload'].includes(channel), channel);
        return { external: false };
      },
    } : undefined;
    const ui = Object.create(Updates.prototype);
    ui.trigger = { classList: { toggle() {} } };
    ui.dialog = { open: true };
    ui.show = (_message, { actions = [], primary } = {}) => { ui.actions = new Map(primary ? [...actions, primary] : actions); };
    ui.request = async (path, body) => {
      wire.push([path, body]);
      switch (path) {
        case '/updates/check?manual=true':
          return { available: true, install_kind: 'git', target };
        case '/updates/apply':
          assert.equal(body.target, target);
          if (!body.approval_id) return { approval_id: 'approve-1' };
          assert.equal(body.approval_id, 'approve-1');
          assert.deepEqual(wire.map(([route]) => route), [
            '/updates/check?manual=true', '/updates/apply',
            '/approvals/approve-1/resolve', '/updates/apply',
          ]);
          return { updated: true, restarted: false, deps_ok: true };
        case '/approvals/approve-1/resolve':
          assert.equal(body.confirm_action, 'slash.update');
          assert.equal(body.approved, true);
          return {};
        default:
          assert.fail('unexpected request: ' + path);
      }
    };
    await ui.check(true);
    assert.deepEqual(ipc, []);
    assert.deepEqual(wire.map(([path]) => path), ['/updates/check?manual=true']);
    assert.ok(ui.actions.has('Last update'));
    assert.ok(ui.actions.has('Check again'));
    const correctAction = inShell ? 'Install update' : 'Restart to update';
    const wrongAction = inShell ? 'Restart to update' : 'Install update';
    assert.equal(ui.actions.has(wrongAction), false);
    assert.equal(ui.actions.has('Download latest release'), false);
    await ui.actions.get(correctAction)();
    assert.equal(wire.length, 2); // Only requested approval, not resolved it.
    await ui.actions.get('Approve and install')();
    if (inShell) {
      assert.deepEqual(ipc, ['leo:api-status']);
      await ui.actions.get('Restart LEO')();
      assert.deepEqual(ipc, ['leo:api-status', 'leo:reload']);
    } else {
      assert.equal(ui.actions.has('Restart LEO'), false);
      assert.deepEqual(ipc, []);
    }
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
""", str(UPDATES_JS)],
        check=True,
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_updates_javascript_passes_node_check() -> None:
    subprocess.run(["node", "--check", str(UPDATES_JS)], check=True)

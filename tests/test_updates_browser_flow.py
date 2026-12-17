"""Behavior checks for the browser-only updater interaction."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UPDATES_JS = ROOT / "leo" / "interfaces" / "static" / "ui" / "updates.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_browser_checks_without_approval_then_applies_and_waits_for_verified_reload() -> None:
    # Exercise the shipped component methods with a small DOM boundary stub.
    # Fake only requests, dialog state, rendering, timer and reload.
    subprocess.run(
        ["node", "-e", r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
let Updates;
let reloads = 0;
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
  customElements: { define: (_name, Type) => { Updates = Type; } },
  HTMLElement: class {},
  window: {},
  location: { reload: () => { reloads++; } },
  setTimeout: (callback) => callback(),
});
const target = 'a'.repeat(40);

function fixture({ result, receipt, kind = 'git' } = {}) {
  const component = Object.create(Updates.prototype);
  const calls = [];
  component.dialog = { open: false };
  component.trigger = { classList: { toggle() {} } };
  component.footer = { replaceChildren() { component.actions = []; } };
  component.show = (message, actions = []) => { component.message = message; component.actions = actions; };
  component.request = async (path, body) => {
    calls.push([path, body]);
    if (path.startsWith('/updates/check')) {
      return { available: kind === 'git', install_kind: kind, target, message: 'Checked origin' };
    }
    if (path === '/updates/apply' && !body.approval_id) return { approval_id: 'approval-1' };
    if (path === '/updates/apply') return result;
    if (path === '/updates/status') return receipt;
    return {};
  };
  return { component, calls };
}
const select = (component, label) => {
  const action = component.actions.find(([title]) => title === label);
  assert.ok(action, 'missing action: ' + label);
  return action[1]();
};

(async () => {
  const { component, calls } = fixture({
    result: { updated: true, restarted: true, receipt_id: 'receipt-1' },
    receipt: { id: 'receipt-1', outcome: 'success', verified: true, rolled_back: false, message: 'Verified' },
  });
  await component.check(false);
  assert.equal(component.trigger.textContent, 'Update ready');
  assert.deepEqual(calls, [['/updates/check', undefined]]);
  assert.equal(component.actions.length, 0);
  component.dialog.open = true;
  await component.check(true);
  await select(component, 'Restart to update');
  assert.equal(calls.at(-1)[0], '/updates/apply');
  assert.equal(calls.at(-1)[1].target, target);
  assert.equal(calls.at(-1)[1].approval_id, undefined);
  assert.ok(!calls.some(([path]) => path.includes('/resolve')));
  await select(component, 'Approve and install');
  assert.equal(calls.at(-3)[0], '/approvals/approval-1/resolve');
  assert.equal(calls.at(-3)[1].confirm_action, 'slash.update');
  assert.equal(calls.at(-2)[1].target, target);
  assert.equal(calls.at(-2)[1].approval_id, 'approval-1');
  assert.equal(calls.at(-1)[0], '/updates/status');
  assert.equal(reloads, 0);
  await select(component, 'Reload updated page');
  assert.equal(reloads, 1);

  const rolledBack = fixture({ receipt: { id: 'x', outcome: 'failed', verified: false, rolled_back: true } });
  await rolledBack.component.watchRestart('x', { browser: true });
  assert.equal(rolledBack.component.trigger.textContent, 'Review update');
  assert.ok(!rolledBack.component.actions.some(([name]) => name.startsWith('Reload')));

  const noService = fixture({ result: { updated: true, restarted: false, deps_ok: true } });
  noService.component.dialog.open = true;
  await noService.component.check(true);
  await select(noService.component, 'Restart to update');
  await select(noService.component, 'Approve and install');
  assert.match(noService.component.message, /Restart the LEO service/);
  assert.ok(!noService.calls.some(([path]) => path === '/updates/status'));

  const standalone = fixture({ kind: 'standalone' });
  standalone.component.dialog.open = true;
  await standalone.component.check(true);
  assert.ok(!standalone.component.actions.some(([name]) => /install|restart|download/i.test(name)));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""", str(UPDATES_JS)],
        check=True,
    )

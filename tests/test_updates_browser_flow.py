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
let elapsed = 0;
const hostWindow = {};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {
  customElements: { define: (_name, Type) => { Updates = Type; } },
  HTMLElement: class {},
  window: hostWindow,
  location: { reload: () => { reloads++; } },
  setTimeout: (callback, delay) => { elapsed += delay; callback(); },
});
const target = 'a'.repeat(40);

function fixture({ result, receipt, kind = 'git', available = kind === 'git' } = {}) {
  const component = Object.create(Updates.prototype);
  const calls = [];
  component.dialog = { open: false };
  component.trigger = { classList: { toggle() {} } };
  component.footer = { replaceChildren() { component.actions = []; } };
  component.show = (message, { summary, details, highlights, actions = [], primary } = {}) => {
    component.message = [message, summary, details].filter(Boolean).join(' ');
    component.actions = primary ? [...actions, primary] : actions;
    component.highlights = highlights;
  };
  component.request = async (path, body) => {
    calls.push([path, body]);
    if (path.startsWith('/updates/check')) {
      return {
        available, install_kind: kind, target, message: 'Checked origin',
        changes: ['9a2b8f2 Merge pull request #362'],
      };
    }
    if (path === '/updates/apply' && !body.approval_id) return { approval_id: 'approval-1' };
    if (path === '/updates/apply') return typeof result === 'function' ? result() : result;
    if (path === '/updates/status') return typeof receipt === 'function' ? receipt() : receipt;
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
  assert.equal(component.highlights[0][0], 'Refreshed web controls');
  await select(component, 'Restart to update');
  assert.ok(component.message.includes(target.slice(0, 12)));
  assert.equal(component.highlights[0][0], 'Refreshed web controls');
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

  const repeated = fixture({ result: { approval_id: 'approval-2' } });
  repeated.component.dialog.open = true;
  await repeated.component.check(true);
  await select(repeated.component, 'Restart to update');
  await select(repeated.component, 'Approve and install');
  assert.ok(repeated.component.message.includes(target.slice(0, 12)));
  assert.equal(repeated.component.highlights[0][0], 'Refreshed web controls');

  const canReload = (component) => component.actions.some(([name]) => name.startsWith('Reload'));
  const good = { id: 'x', outcome: 'success', verified: true, rolled_back: false, message: 'Verified' };
  for (const failed of [{ outcome: 'failed' }, { outcome: 'interrupted' }, { verified: false }, { rolled_back: true }]) {
    const { component } = fixture({ receipt: { ...good, ...failed } });
    await component.watchRestart('x', { browser: true });
    assert.equal(component.trigger.textContent, 'Review update');
    assert.equal(canReload(component), false);
    await select(component, 'Last update');
    assert.equal(canReload(component), false);
  }
  const missing = fixture({ receipt: good });
  await missing.component.watchRestart(undefined, { browser: true });
  assert.equal(missing.calls.length, 0);
  await select(missing.component, 'Last update');
  assert.equal(canReload(missing.component), false);

  elapsed = 0;
  const slow = fixture({ receipt: () => elapsed < 100000 ? { ...good, outcome: 'running' } : good });
  await slow.component.watchRestart('x', { browser: true });
  assert.equal(elapsed, 100000);
  assert.equal(canReload(slow.component), true);

  elapsed = 0;
  let latest = { ...good, id: 'old' };
  const later = fixture({ receipt: () => latest });
  await later.component.watchRestart('x', { browser: true });
  assert.equal(elapsed, 140000);
  assert.equal(canReload(later.component), false);
  await select(later.component, 'Last update');
  assert.equal(canReload(later.component), false);
  latest = { ...good, outcome: 'running' };
  await select(later.component, 'Check restart');
  assert.equal(canReload(later.component), false);
  latest = good;
  await select(later.component, 'Check restart');
  assert.equal(canReload(later.component), true);
  await later.component.apply(target); // starting another update invalidates the old receipt
  await select(later.component, 'Decline update');
  assert.ok(later.calls.some(([path, body]) => path.includes('/resolve') && body.approved === false));
  await later.component.status();
  assert.equal(canReload(later.component), false);

  const noService = fixture({
    result: { updated: true, restarted: false, deps_ok: true, message: 'systemctl is not available.' },
  });
  noService.component.dialog.open = true;
  await noService.component.check(true);
  await select(noService.component, 'Restart to update');
  await select(noService.component, 'Approve and install');
  assert.match(noService.component.message, /systemctl is not available/);
  assert.match(noService.component.message, /Restart the LEO service/);
  assert.ok(!noService.calls.some(([path]) => path === '/updates/status'));

  const standalone = fixture({ kind: 'standalone', available: true });
  standalone.component.dialog.open = true;
  await standalone.component.check(true);
  assert.ok(!standalone.component.actions.some(([name]) => /install|restart|download/i.test(name)));
  assert.equal(standalone.component.trigger.textContent, 'Updates');

  hostWindow.leo = { invoke() {} };
  const electron = fixture({ receipt: good });
  electron.component.dialog.open = true;
  await electron.component.check(true);
  assert.ok(electron.component.actions.some(([name]) => name === 'Install update'));
  assert.ok(!electron.component.actions.some(([name]) => name === 'Restart to update'));
  await electron.component.watchRestart('x');
  assert.ok(electron.component.actions.some(([name]) => name === 'Reload app'));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""", str(UPDATES_JS)],
        check=True,
    )

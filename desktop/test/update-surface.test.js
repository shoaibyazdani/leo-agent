'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const desktop = path.resolve(__dirname, '..');

test('restart IPC rejects foreign webContents, subframes and foreign origins', async () => {
  const source = fs.readFileSync(path.join(desktop, 'main.js'), 'utf8');
  const handlerSource = source.match(/ipcMain\.handle\(CHANNELS\.RESTART_TO_UPDATE, async \(event\) => \{[\s\S]*?\n\}\);/)[0];
  let handler;
  let restartCount = 0;
  const frame = { url: 'http://127.0.0.1:8765/desktop' };
  const sender = { mainFrame: frame };
  vm.runInNewContext(handlerSource, {
    CHANNELS: { RESTART_TO_UPDATE: 'leo:restart-to-update' },
    mainWindow: { webContents: sender },
    ipcMain: { handle: (_name, fn) => { handler = fn; } },
    isSameOrigin: (url) => new URL(url).origin === 'http://127.0.0.1:8765',
    packagedUpdates: { restart: async () => { restartCount++; return true; } },
  });
  assert.equal((await handler({ sender: {}, senderFrame: frame })).started, false);
  assert.equal((await handler({ sender, senderFrame: { url: frame.url } })).started, false);
  frame.url = 'https://other.invalid/';
  assert.equal((await handler({ sender, senderFrame: frame })).started, false);
  assert.equal(restartCount, 0);
  frame.url = 'http://127.0.0.1:8765/desktop';
  assert.equal((await handler({ sender, senderFrame: frame })).started, true);
  assert.equal(restartCount, 1);
});

test('the shared dashboard uses checkout flow for Git and preserves controls on repeated native polls', async () => {
  const source = fs.readFileSync(path.join(desktop, '../leo/interfaces/static/ui/updates.js'), 'utf8');
  let component;
  let installKind = 'git';
  let phase = 'ready';
  let action = 'restart-to-update';
  let bridgeReads = 0;
  vm.runInNewContext(source, {
    HTMLElement: class {},
    window: { leo: { invoke: async () => {
      bridgeReads++;
      return { shellVersion: '0.1.0', packagedUpdate: { phase, version: '0.2.0', action } };
    } } },
    customElements: { define: (_tag, klass) => { component = klass; } },
  });
  const ui = Object.create(component.prototype);
  const rendered = [];
  ui.dialog = { open: true };
  ui.footer = { childElementCount: 0 };
  ui.trigger = {};
  ui.badge = () => {};
  ui.request = async () => ({ install_kind: installKind, available: true });
  ui.show = (title, { summary, actions = [], primary } = {}) => {
    const labels = (primary ? [...actions, primary] : actions).map(([label]) => label);
    ui.nativeDialogKey = null;
    ui.footer.childElementCount = labels.length;
    rendered.push([[title, summary].filter(Boolean).join(' '), labels]);
  };
  await ui.check(true);
  assert.equal(bridgeReads, 0);
  assert.ok(rendered.at(-1)[1].includes('Install update'));
  installKind = 'standalone';
  await ui.check(true);
  assert.ok(rendered.at(-1)[1].includes('Restart to update'));
  assert.match(rendered.at(-1)[0], /ready to install/);
  assert.doesNotMatch(rendered.at(-1)[0], /downloaded and verified/);
  const count = rendered.length;
  await ui.refreshNativeUpdate();
  assert.equal(rendered.length, count);
  action = 'open-installer';
  await ui.refreshNativeUpdate();
  assert.ok(rendered.at(-1)[1].includes('Open installer'));
  phase = 'installing';
  await ui.refreshNativeUpdate();
  assert.equal(rendered.length, count + 2);
  assert.ok(!rendered.at(-1)[1].includes('Restart to update'));
  phase = 'retry-wait';
  await ui.refreshNativeUpdate();
  assert.match(rendered.at(-1)[0], /LEO will try again/);
  assert.deepEqual(Array.from(rendered.at(-1)[1]), ['Download latest release']);
});

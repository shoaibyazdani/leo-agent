'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const main = fs.readFileSync(path.join(__dirname, '../main.js'), 'utf8');
const lifecycle = main.slice(main.indexOf('const hasSingleInstanceLock ='));

function setup() {
  const events = new Map();
  const calls = [];
  let startResolve;
  const ctx = {
    app: {
      requestSingleInstanceLock: () => true,
      on: (name, fn) => events.set(name, fn),
      whenReady: () => Promise.resolve(),
      quit: () => calls.push('quit'),
    },
    managedBackend: { stop: async () => { calls.push('stop'); return { stopped: true }; } },
    startManagedBackend: () => new Promise((resolve) => { startResolve = resolve; }),
    installContentSecurityPolicy() {},
    buildApplicationMenu() {},
    usesExternalBackend: () => false,
    dialog: { showErrorBox: () => calls.push('dialog') },
    process: { env: {} },
    quitting: false,
  };
  vm.runInNewContext(lifecycle, ctx);
  return { calls, events, completeStartup: () => startResolve(true) };
}

test('clean renderer exits are not modal; unexpected crashes still surface while running', () => {
  const { events, calls } = setup();
  const rendererGone = events.get('render-process-gone');
  rendererGone(null, null, { reason: 'clean-exit' });
  assert.deepEqual(calls, []);
  rendererGone(null, null, { reason: 'crashed' });
  assert.deepEqual(calls, ['dialog']);
});

test('ordinary quit during startup stops backend and ignores renderer exit', async () => {
  const { events, calls, completeStartup } = setup();
  await Promise.resolve();
  events.get('before-quit')({ preventDefault: () => calls.push('prevented') });
  events.get('render-process-gone')(null, null, { reason: 'killed' });
  completeStartup();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(calls, ['prevented', 'stop', 'quit']);
});

test('a backend startup cancelled by ordinary quit does not create a new failure window', async () => {
  const source = main.slice(main.indexOf('async function startManagedBackend()'), main.indexOf('async function startExternalBackend()'));
  const calls = [];
  let finishStart;
  const ctx = {
    quitting: false,
    mainWindow: { loadURL: async () => {} },
    resolveLeoHome: () => '/leo',
    ensureDirectory: () => ({ ok: true }),
    resolveBackendCommand: () => ({ ok: true, factory: () => {} }),
    resolveApiToken: () => ({ value: 'dummy', source: 'launch' }),
    createManagedBackend: () => ({ start: () => new Promise((resolve) => { finishStart = resolve; }) }),
    presentStartupFailure: () => calls.push('failure window'),
    loadShellPage: async () => calls.push('renderer navigation'),
    installAuthHeaders() {},
    createWindow() {},
    setStartupState() {},
    pidFilePath: () => '/leo/desktop-backend.json',
    portFromUrl: () => null,
    healthResult: () => ({}),
    showSplash: async () => {},
    handleUnexpectedExit() {},
    spawn() {},
    process: { env: {} },
  };
  vm.runInNewContext(source, ctx);
  const startup = ctx.startManagedBackend();
  await new Promise((resolve) => setImmediate(resolve));
  ctx.quitting = true;
  finishStart({ ok: false, aborted: true, reason: 'startup cancelled' });
  assert.equal(await startup, false);
  assert.deepEqual(calls, []);
});

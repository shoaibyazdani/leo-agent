'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  backendExecutablePath,
  checkExecutable,
  leoHomePath,
  ensureDirectory,
  sourceBackendCommand,
} = require('../lib/backend-paths');

test('backendExecutablePath uses the platform executable name', () => {
  assert.equal(
    backendExecutablePath({ resourcesPath: '/App/Resources', platform: 'darwin' }),
    path.join('/App/Resources', 'backend', 'leo-backend', 'leo-backend'),
  );
  assert.equal(
    backendExecutablePath({ resourcesPath: 'C:\\App\\Resources', platform: 'win32' }),
    path.join('C:\\App\\Resources', 'backend', 'leo-backend', 'leo-backend.exe'),
  );
});

test('backendExecutablePath returns null without resourcesPath', () => {
  assert.equal(backendExecutablePath({ resourcesPath: '', platform: 'darwin' }), null);
});

test('checkExecutable reports missing, non-executable and valid files', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-paths-'));
  const missing = path.join(dir, 'missing');
  assert.equal(checkExecutable(missing).ok, false);
  assert.match(checkExecutable(missing).reason, /missing/);

  const plain = path.join(dir, 'plain');
  fs.writeFileSync(plain, '#!/bin/sh\n');
  fs.chmodSync(plain, 0o644);
  if (process.platform !== 'win32') {
    assert.equal(checkExecutable(plain).ok, false);
    assert.match(checkExecutable(plain).reason, /not executable/);
  }

  const exe = path.join(dir, 'leo-backend');
  fs.writeFileSync(exe, '#!/bin/sh\n');
  fs.chmodSync(exe, 0o755);
  assert.deepEqual(checkExecutable(exe), { ok: true, path: exe, reason: null });

  assert.equal(checkExecutable(path.join(dir, 'dir')).ok, false);
  assert.equal(checkExecutable(null).ok, false);
});

test('leoHomePath is userData/leo-home', () => {
  assert.equal(leoHomePath('/Users/x/Library/Application Support/leo-desktop'), path.join('/Users/x/Library/Application Support/leo-desktop', 'leo-home'));
});

test('ensureDirectory creates missing directories once', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-home-'));
  const target = path.join(dir, 'nested', 'leo-home');
  const first = ensureDirectory(target);
  assert.equal(first.ok, true);
  assert.equal(first.created, true);
  assert.equal(fs.existsSync(target), true);
  const second = ensureDirectory(target);
  assert.equal(second.ok, true);
  assert.equal(second.created, false);
});

test('sourceBackendCommand keeps the checkout-relative .venv runtime', () => {
  const posix = sourceBackendCommand({ rootDir: '/repo', env: {}, platform: 'darwin' });
  assert.equal(posix.command, path.join('/repo', '.venv', 'bin', 'python'));
  assert.deepEqual(posix.args, ['-m', 'leo.interfaces.cli', 'serve']);
  assert.equal(posix.cwd, '/repo');

  const win = sourceBackendCommand({ rootDir: 'C:\\repo', env: {}, platform: 'win32' });
  assert.equal(win.command, path.join('C:\\repo', '.venv', 'Scripts', 'python.exe'));

  const override = sourceBackendCommand({ rootDir: '/repo', env: { LEO_PYTHON: '/opt/python3' }, platform: 'darwin' });
  assert.equal(override.command, '/opt/python3');
});

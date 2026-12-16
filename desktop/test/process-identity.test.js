'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const { readProcessCommandLine, verifyProcessIdentity } = require('../lib/process-identity');

test('verifyProcessIdentity is unknown without a recorded executable', () => {
  assert.equal(verifyProcessIdentity(null), 'unknown');
  assert.equal(verifyProcessIdentity({ pid: 42, executable: null }), 'unknown');
});

test('verifyProcessIdentity is unknown when the live command line cannot be read', () => {
  assert.equal(
    verifyProcessIdentity({ pid: 42, executable: '/app/leo-backend' }, { readCommandLine: () => null }),
    'unknown',
  );
});

test('verifyProcessIdentity matches the recorded executable on POSIX', () => {
  const record = { pid: 42, executable: '/app/backend/leo-backend' };
  assert.equal(
    verifyProcessIdentity(record, { platform: 'darwin', readCommandLine: () => '/app/backend/leo-backend serve --port 8765' }),
    'match',
  );
  assert.equal(
    verifyProcessIdentity(record, { platform: 'darwin', readCommandLine: () => '/usr/bin/something-else --flag' }),
    'mismatch',
  );
});

test('verifyProcessIdentity compares image names on Windows', () => {
  const record = { pid: 42, executable: 'C:\\App\\Resources\\backend\\leo-backend\\leo-backend.exe' };
  assert.equal(
    verifyProcessIdentity(record, { platform: 'win32', readCommandLine: () => 'leo-backend.exe' }),
    'match',
  );
  assert.equal(
    verifyProcessIdentity(record, { platform: 'win32', readCommandLine: () => 'explorer.exe' }),
    'mismatch',
  );
});

test('readProcessCommandLine parses ps output on POSIX', () => {
  const calls = [];
  const line = readProcessCommandLine(42, {
    platform: 'darwin',
    spawnSync: (command, args, options) => {
      calls.push([command, args, options]);
      return { status: 0, stdout: '/app/backend/leo-backend serve\n' };
    },
  });
  assert.equal(line, '/app/backend/leo-backend serve');
  assert.deepEqual(calls[0][0], 'ps');
  assert.deepEqual(calls[0][1], ['-ww', '-p', '42', '-o', 'command=']);
});

test('readProcessCommandLine parses tasklist CSV on Windows', () => {
  const line = readProcessCommandLine(42, {
    platform: 'win32',
    spawnSync: (command, args) => {
      assert.equal(command, 'tasklist');
      assert.deepEqual(args, ['/FI', 'PID eq 42', '/FO', 'CSV', '/NH']);
      return { status: 0, stdout: '"leo-backend.exe","42","Console","1","10,000 K"\r\n' };
    },
  });
  assert.equal(line, 'leo-backend.exe');
});

test('readProcessCommandLine returns null on failure or no match', () => {
  assert.equal(readProcessCommandLine(0), null);
  assert.equal(
    readProcessCommandLine(42, { platform: 'darwin', spawnSync: () => ({ status: 1, stdout: '' }) }),
    null,
  );
  assert.equal(
    readProcessCommandLine(42, { platform: 'win32', spawnSync: () => ({ status: 0, stdout: 'INFO: No tasks are running which match the specified criteria.' }) }),
    null,
  );
});

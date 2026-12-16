'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const { treeKillCommand, signalTree, isTreeAlive, terminateTree } = require('../lib/process-tree');

test('treeKillCommand is taskkill on Windows and a no-op elsewhere', () => {
  assert.deepEqual(treeKillCommand(123, 'win32'), { command: 'taskkill', args: ['/PID', '123', '/T', '/F'] });
  assert.deepEqual(treeKillCommand(123, 'win32', { force: false }), { command: 'taskkill', args: ['/PID', '123', '/T'] });
  assert.deepEqual(treeKillCommand(123, 'darwin'), { command: null, args: [] });
});

test('signalTree on Windows invokes taskkill for the forced fallback', () => {
  const calls = [];
  signalTree(123, 'SIGKILL', {
    platform: 'win32',
    spawnSync: (command, args) => { calls.push([command, args]); return { status: 0 }; },
  });
  assert.deepEqual(calls, [['taskkill', ['/PID', '123', '/T', '/F']]]);
});

test('signalTree on Windows keeps the polite phase polite (no hard kill)', () => {
  const spawns = [];
  const kills = [];
  const delivered = signalTree(123, 'SIGTERM', {
    platform: 'win32',
    spawnSync: (command, args) => { spawns.push([command, args]); return { status: 1 }; },
    kill: (pid, signal) => { kills.push([pid, signal]); },
  });
  assert.equal(delivered, false);
  assert.deepEqual(spawns, [['taskkill', ['/PID', '123', '/T']]]);
  assert.deepEqual(kills, [], 'process.kill is TerminateProcess on Windows: never in the polite phase');
});

test('signalTree on Windows uses process.kill only as the forced last resort', () => {
  const kills = [];
  const delivered = signalTree(123, 'SIGKILL', {
    platform: 'win32',
    spawnSync: () => { throw new Error('taskkill unavailable'); },
    kill: (pid, signal) => { kills.push([pid, signal]); },
  });
  assert.equal(delivered, true);
  assert.deepEqual(kills, [[123, 'SIGKILL']]);
});

test('signalTree on POSIX signals the process group first', () => {
  const calls = [];
  const kill = (pid, signal) => { calls.push([pid, signal]); };
  assert.equal(signalTree(123, 'SIGTERM', { platform: 'darwin', kill }), true);
  assert.deepEqual(calls, [[-123, 'SIGTERM']]);
});

test('signalTree falls back to the pid when the group is gone', () => {
  const calls = [];
  const kill = (pid, signal) => {
    calls.push([pid, signal]);
    if (pid < 0) throw Object.assign(new Error('no group'), { code: 'ESRCH' });
  };
  assert.equal(signalTree(123, 'SIGTERM', { platform: 'darwin', kill }), true);
  assert.deepEqual(calls, [[-123, 'SIGTERM'], [123, 'SIGTERM']]);
});

test('signalTree refuses pid 0/1', () => {
  assert.equal(signalTree(1, 'SIGTERM', { kill: () => { throw new Error('must not be called'); } }), false);
});

test('isTreeAlive checks group and pid on POSIX', () => {
  assert.equal(isTreeAlive(123, { platform: 'darwin', kill: (pid) => { if (pid === -123) throw Object.assign(new Error('x'), { code: 'ESRCH' }); } }), true);
  assert.equal(isTreeAlive(123, { platform: 'darwin', kill: () => { throw Object.assign(new Error('x'), { code: 'ESRCH' }); } }), false);
  assert.equal(isTreeAlive(123, { platform: 'darwin', kill: () => { throw Object.assign(new Error('x'), { code: 'EPERM' }); } }), true);
});

test('terminateTree returns immediately for a dead pid', async () => {
  let signalled = false;
  const result = await terminateTree(123, {
    isAlive: () => false,
    signal: () => { signalled = true; },
  });
  assert.deepEqual(result, { stopped: true, forced: false, orphan: false });
  assert.equal(signalled, false);
});

test('terminateTree stops gracefully after SIGTERM', async () => {
  let alive = true;
  const signals = [];
  const result = await terminateTree(123, {
    platform: 'darwin',
    timeoutMs: 100,
    intervalMs: 10,
    delayFn: async () => { alive = false; },
    signal: (pid, sig) => { signals.push(sig); },
    isAlive: () => alive,
  });
  assert.deepEqual(result, { stopped: true, forced: false, orphan: false });
  assert.deepEqual(signals, ['SIGTERM']);
});

test('terminateTree escalates to a forced kill', async () => {
  let alive = true;
  const signals = [];
  const result = await terminateTree(123, {
    platform: 'darwin',
    timeoutMs: 30,
    intervalMs: 10,
    delayFn: async () => {},
    signal: (pid, sig) => {
      signals.push(sig);
      if (sig === 'SIGKILL') alive = false;
    },
    isAlive: () => alive,
    log: () => {},
  });
  assert.deepEqual(signals, ['SIGTERM', 'SIGKILL']);
  assert.deepEqual(result, { stopped: true, forced: true, orphan: false });
});

test('terminateTree reports a real orphan when nothing dies', async () => {
  const result = await terminateTree(123, {
    timeoutMs: 20,
    intervalMs: 10,
    delayFn: async () => {},
    signal: () => true,
    isAlive: () => true,
    log: () => {},
  });
  assert.deepEqual(result, { stopped: false, forced: true, orphan: true });
});

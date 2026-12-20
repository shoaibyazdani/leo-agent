'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  PID_FILE_NAME,
  RELOAD_FILE_NAME,
  reloadFilePath,
  requestReload,
  takeReloadRequest,
  pidFilePath,
  serializePidFile,
  parsePidFile,
  isProcessAlive,
  readPidFile,
  writePidFile,
  removePidFile,
  staleChildPlan,
  reclaimStaleChild,
} = require('../lib/pidfile');

function tempHome() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'leo-pid-'));
}

test('pidFilePath lives under LEO_HOME', () => {
  assert.equal(pidFilePath('/data/leo-home'), path.join('/data/leo-home', PID_FILE_NAME));
});

test('serialize/parse roundtrip keeps only safe fields (never a token)', () => {
  const text = serializePidFile({
    pid: 1234, port: 8765, origin: 'http://127.0.0.1:8765',
    executable: '/App/backend/leo-backend', startedAt: '2026-01-01T00:00:00.000Z',
    token: 'super-secret',
  });
  assert.equal(text.includes('super-secret'), false);
  const parsed = parsePidFile(text);
  assert.deepEqual(parsed, {
    pid: 1234,
    port: 8765,
    origin: 'http://127.0.0.1:8765',
    executable: '/App/backend/leo-backend',
    startedAt: '2026-01-01T00:00:00.000Z',
  });
});

test('parsePidFile tolerates garbage and invalid pids', () => {
  assert.equal(parsePidFile('not json'), null);
  assert.equal(parsePidFile('{}'), null);
  assert.equal(parsePidFile('{"pid": -1}'), null);
  assert.equal(parsePidFile('{"pid": "abc"}'), null);
  assert.equal(parsePidFile('[1,2]'), null);
  assert.equal(parsePidFile('{"pid": 42}').pid, 42);
});

test('isProcessAlive distinguishes missing, alive and EPERM', () => {
  assert.equal(isProcessAlive(process.pid), true);
  assert.equal(isProcessAlive(0), false);
  assert.equal(isProcessAlive(-1), false);
  assert.equal(isProcessAlive(42, () => { throw Object.assign(new Error('gone'), { code: 'ESRCH' }); }), false);
  assert.equal(isProcessAlive(42, () => { throw Object.assign(new Error('denied'), { code: 'EPERM' }); }), true);
  assert.equal(isProcessAlive(42, () => {}), true);
});

test('staleChildPlan: none, remove, kill, never self, never a reused pid', () => {
  assert.equal(staleChildPlan(null).action, 'none');
  assert.equal(staleChildPlan({ pid: 42 }, { isAlive: () => false }).action, 'remove');
  assert.equal(staleChildPlan({ pid: 42 }, { isAlive: () => true, identity: 'match' }).action, 'kill');
  assert.equal(staleChildPlan({ pid: 42 }, { isAlive: () => true, selfPid: 42 }).action, 'remove');
  assert.equal(staleChildPlan({ pid: 42 }, { isAlive: () => true, identity: 'mismatch' }).action, 'remove');
  assert.equal(staleChildPlan({ pid: 42 }, { isAlive: () => true, identity: 'unknown' }).action, 'remove');
});

test('write/read/remove pid file', () => {
  const home = tempHome();
  const file = pidFilePath(home);
  assert.equal(readPidFile(file), null);
  writePidFile(file, { pid: process.pid, port: 1234, origin: 'http://127.0.0.1:1234' });
  assert.equal(readPidFile(file).pid, process.pid);
  assert.equal(removePidFile(file), true);
  assert.equal(removePidFile(file), false);
  assert.equal(readPidFile(file), null);
});

test('reclaimStaleChild removes a dead record without signalling', async () => {
  const home = tempHome();
  const file = pidFilePath(home);
  writePidFile(file, { pid: 999999, port: 1 });
  let terminated = false;
  const result = await reclaimStaleChild({ file, isAlive: () => false, terminate: async () => { terminated = true; return {}; } });
  assert.equal(result.action, 'removed');
  assert.equal(terminated, false);
  assert.equal(fs.existsSync(file), false);
});

test('reclaimStaleChild terminates a live record and removes the file', async () => {
  const home = tempHome();
  const file = pidFilePath(home);
  writePidFile(file, { pid: 4321, port: 1, executable: '/old/leo-backend' });
  const killed = [];
  const result = await reclaimStaleChild({
    file,
    isAlive: () => true,
    verifyIdentity: () => 'match',
    terminate: async (pid) => { killed.push(pid); return { stopped: true, forced: false, orphan: false }; },
  });
  assert.deepEqual(killed, [4321]);
  assert.equal(result.action, 'killed');
  assert.equal(result.stopped, true);
  assert.equal(fs.existsSync(file), false);
});

test('reclaimStaleChild never signals a pid that is not the recorded process', async () => {
  const home = tempHome();
  const file = pidFilePath(home);
  writePidFile(file, { pid: 4321, port: 1, executable: '/old/leo-backend' });
  let terminated = false;
  const result = await reclaimStaleChild({
    file,
    isAlive: () => true,
    verifyIdentity: () => 'mismatch',
    terminate: async () => { terminated = true; return { stopped: true, forced: false, orphan: false }; },
  });
  assert.equal(terminated, false, 'unrelated process must not be killed');
  assert.equal(result.action, 'removed');
  assert.equal(fs.existsSync(file), false);
});

test('reclaimStaleChild never signals a pid it cannot identify', async () => {
  const home = tempHome();
  const file = pidFilePath(home);
  writePidFile(file, { pid: 4321, port: 1 });
  let terminated = false;
  const result = await reclaimStaleChild({
    file,
    isAlive: () => true,
    verifyIdentity: () => 'unknown',
    terminate: async () => { terminated = true; return {}; },
  });
  assert.equal(terminated, false);
  assert.equal(result.action, 'removed');
});

test('reclaimStaleChild reports an unkillable orphan', async () => {
  const home = tempHome();
  const file = pidFilePath(home);
  writePidFile(file, { pid: 4321, executable: '/old/leo-backend' });
  const result = await reclaimStaleChild({
    file,
    isAlive: () => true,
    verifyIdentity: () => 'match',
    terminate: async () => ({ stopped: false, forced: true, orphan: true }),
  });
  assert.equal(result.action, 'killed');
  assert.equal(result.orphan, true);
});

test('reload request roundtrip is consumed once', () => {
  const home = tempHome();
  const file = reloadFilePath(home);
  assert.equal(file, path.join(home, RELOAD_FILE_NAME));
  requestReload(file, { pid: 4321, requestedAt: new Date(0).toISOString() });
  const taken = takeReloadRequest(file, { isAlive: () => true, now: () => 1000 });
  assert.deepEqual(taken, { pid: 4321, requestedAt: '1970-01-01T00:00:00.000Z' });
  // Consumed: a second look must not bounce the backend again.
  assert.equal(takeReloadRequest(file, { isAlive: () => true, now: () => 1000 }), null);
});

test('a stale or dead-requester reload request is discarded', () => {
  const home = tempHome();
  const file = reloadFilePath(home);
  requestReload(file, { pid: 4321, requestedAt: new Date(0).toISOString() });
  assert.equal(takeReloadRequest(file, { isAlive: () => true, now: () => 120_000 }), null);

  requestReload(file, { pid: 4321, requestedAt: new Date(0).toISOString() });
  assert.equal(takeReloadRequest(file, { isAlive: () => false, now: () => 1000 }), null);
});

test('a future-dated reload request is discarded too', () => {
  const home = tempHome();
  const file = reloadFilePath(home);
  // Clock skew must not keep a request fresh forever: bound both directions.
  requestReload(file, { pid: 4321, requestedAt: new Date(10 * 60_000).toISOString() });
  assert.equal(takeReloadRequest(file, { isAlive: () => true, now: () => 0 }), null);
});

test('requestReload writes atomically with owner-only permissions', () => {
  const home = tempHome();
  const file = reloadFilePath(home);
  requestReload(file, { pid: 4321 });
  // No leftover temp file: the write is temp + rename, not in place.
  assert.deepEqual(
    fs.readdirSync(home).filter((name) => name !== path.basename(file)),
    [],
  );
  // Windows has no POSIX mode bits, so the permission claim is POSIX-only.
  if (process.platform !== 'win32') {
    assert.equal(fs.statSync(file).mode & 0o777, 0o600);
  }
});

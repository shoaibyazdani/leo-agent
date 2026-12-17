'use strict';

// Integration tests: the supervisor launches the fake backend
// (test/fixtures/fake-backend.js) as a real child process and probes it over
// real HTTP on loopback. No Electron is required.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');

const { createManagedBackend, managedDataEnv, DEFAULT_READINESS_TIMEOUT_MS } = require('../lib/managed-backend');
const { probeReadiness } = require('../lib/probe');
const { choosePort } = require('../lib/ports');
const { pidFilePath, readPidFile, isProcessAlive } = require('../lib/pidfile');

const FIXTURE = path.join(__dirname, 'fixtures', 'fake-backend.fixture');
const TOKEN = 'managed-launch-test-token-0123456789';

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function tempHome() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'leo-managed-'));
}

function makeBackend(overrides = {}) {
  const home = overrides.home || tempHome();
  const logs = [];
  const states = [];
  const backend = createManagedBackend({
    commandFactory: ({ port }) => ({
      command: process.execPath,
      args: [
        FIXTURE,
        '--port', String(port),
        ...(overrides.mode ? ['--mode', overrides.mode] : []),
        ...(overrides.expectedToken ? ['--expected-token', overrides.expectedToken] : []),
        ...(overrides.readyDelayMs ? ['--ready-delay', String(overrides.readyDelayMs)] : []),
      ],
      cwd: overrides.cwd || __dirname,
    }),
    probeReadiness: ({ origin, token, timeoutMs }) => probeReadiness({ origin, token, timeoutMs }),
    choosePort: overrides.choosePort || (({ preferredPort }) => choosePort({ preferred: preferredPort })),
    spawn: overrides.spawn || spawn,
    leoHome: home,
    token: TOKEN,
    pidFile: pidFilePath(home),
    env: overrides.env ? { ...process.env, ...overrides.env } : process.env,
    preferredPort: overrides.preferredPort ?? null,
    readinessTimeoutMs: overrides.readinessTimeoutMs ?? 5000,
    pollIntervalMs: overrides.pollIntervalMs ?? 50,
    maxPollIntervalMs: overrides.maxPollIntervalMs ?? 2000,
    probeTimeoutMs: 1000,
    maxAttempts: overrides.maxAttempts ?? 2,
    stopTimeoutMs: overrides.stopTimeoutMs ?? 3000,
    log: (line) => logs.push(line),
    onUnexpectedExit: overrides.onUnexpectedExit || (() => {}),
    onStateChange: (event) => states.push(event),
  });
  return { backend, home, logs, states };
}

// Row count of the fake backend's real SQLite database (falls back to marker
// lines when node:sqlite is unavailable on older Node).
function launchCount(dbPath) {
  try {
    const { DatabaseSync } = require('node:sqlite');
    const db = new DatabaseSync(dbPath);
    try {
      return db.prepare('SELECT count(*) AS c FROM launches').get().c;
    } finally {
      db.close();
    }
  } catch {
    return fs.readFileSync(dbPath, 'utf8').split('\n').filter((line) => line.startsWith('launch ')).length;
  }
}

test('managedDataEnv pins every persistent backend path under LEO_HOME', () => {
  const home = path.resolve('/tmp/leo-home');
  assert.deepEqual(managedDataEnv(home), {
    LEO_PATHS_DATA: path.join(home, 'data'),
    LEO_PATHS_LOGS: path.join(home, 'logs'),
    LEO_PATHS_WORKSPACES: path.join(home, 'workspaces'),
    LEO_PATHS_EXPORTS: path.join(home, 'exports'),
    LEO_PATHS_OUTBOUND_MEDIA: path.join(home, 'media', 'outbound'),
  });
});

test('the default readiness bound covers a cold first launch', () => {
  assert.ok(
    DEFAULT_READINESS_TIMEOUT_MS >= 120000,
    `expected at least 120s, got ${DEFAULT_READINESS_TIMEOUT_MS}`,
  );
});

test('waits for a slow first launch instead of declaring offline at 15s', { timeout: 60000 }, async (t) => {
  const { backend, logs } = makeBackend({
    readyDelayMs: 16000,
    readinessTimeoutMs: DEFAULT_READINESS_TIMEOUT_MS,
    pollIntervalMs: 250,
    maxPollIntervalMs: 1000,
  });
  t.after(async () => { await backend.stop(); });

  const startedAt = Date.now();
  const result = await backend.start();
  const elapsed = Date.now() - startedAt;
  assert.equal(result.ok, true, result.reason);
  assert.ok(elapsed > 15000, `waited past the old 15s bound (${elapsed}ms)`);
  assert.match(logs.join('\n'), /backend still starting after \d+s/, 'progress logged while waiting');
});

test('a slow child that exits fails promptly, not at the readiness deadline', { timeout: 20000 }, async (t) => {
  const { backend } = makeBackend({
    mode: 'exit-after-delay',
    readyDelayMs: 500,
    readinessTimeoutMs: DEFAULT_READINESS_TIMEOUT_MS,
    maxAttempts: 1,
  });
  t.after(async () => { await backend.stop(); });

  const startedAt = Date.now();
  const result = await backend.start();
  assert.equal(result.ok, false);
  assert.match(String(result.reason), /exited before it was ready/);
  assert.ok(Date.now() - startedAt < 10000, 'did not wait for the 120s deadline');
});

test('starts the backend, passes LEO_HOME and a redacted token, and shuts down cleanly', async (t) => {
  const { backend, home, logs } = makeBackend();
  t.after(async () => { await backend.stop(); });

  const result = await backend.start();
  assert.equal(result.ok, true);
  assert.equal(result.mode, 'online');
  assert.match(result.origin, /^http:\/\/127\.0\.0\.1:\d+$/);

  const record = readPidFile(pidFilePath(home));
  assert.ok(record, 'pid file written');
  assert.ok(record.pid > 0);
  assert.equal(record.port, result.port);
  assert.equal(record.origin, result.origin);
  assert.equal(isProcessAlive(record.pid), true);

  const joined = logs.join('\n');
  assert.ok(joined.includes(`home=${home}`), 'LEO_HOME passed to the child');
  assert.ok(joined.includes('token=[redacted]'), 'token redacted in logs');
  assert.equal(joined.includes(TOKEN), false, 'raw token never logged');

  const stopped = await backend.stop();
  // Windows has no graceful signal for console children: the polite taskkill
  // is refused and the verified outcome is a forced tree kill. POSIX gets a
  // real SIGTERM, which the fake backend handles gracefully.
  assert.equal(stopped.stopped, true);
  assert.equal(stopped.forced, process.platform === 'win32');
  assert.equal(stopped.orphan, false);
  assert.equal(fs.existsSync(pidFilePath(home)), false, 'pid file removed');
  assert.equal(isProcessAlive(record.pid), false, 'no orphan process');
  assert.equal(backend.getState().state, 'stopped');
});

test('managed launch keeps the database under LEO_HOME across an app replacement', async (t) => {
  const home = tempHome();
  const installA = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-install-a-'));
  const installB = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-install-b-'));
  const dbPath = path.join(home, 'data', 'leo.db');

  const first = makeBackend({ home, cwd: installA });
  const started = await first.backend.start();
  assert.equal(started.ok, true);
  assert.equal(fs.existsSync(dbPath), true, 'database written under LEO_HOME');
  assert.equal(fs.existsSync(path.join(installA, '.leo')), false, 'nothing written into the install tree');
  assert.equal(launchCount(dbPath), 1);
  await first.backend.stop();

  // "App replacement" (upgrade): a new install directory and a fresh
  // supervisor, but the same LEO_HOME. The existing database is reused.
  const second = makeBackend({ home, cwd: installB });
  t.after(async () => { await second.backend.stop(); });
  const restarted = await second.backend.start();
  assert.equal(restarted.ok, true);
  assert.equal(launchCount(dbPath), 2, 'existing database preserved and reused');
  assert.equal(fs.existsSync(path.join(installB, '.leo')), false, 'new install tree stays clean');
  await second.backend.stop();
});

test('managed launch overrides inherited backend path variables', async (t) => {
  const home = tempHome();
  const poison = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-poison-'));
  const { backend } = makeBackend({
    home,
    env: {
      LEO_PATHS_DATA: poison,
      LEO_PATHS_LOGS: poison,
      LEO_PATHS_WORKSPACES: poison,
      LEO_PATHS_EXPORTS: poison,
      LEO_PATHS_OUTBOUND_MEDIA: poison,
    },
  });
  t.after(async () => { await backend.stop(); });

  const result = await backend.start();
  assert.equal(result.ok, true);
  assert.equal(fs.existsSync(path.join(poison, 'leo.db')), false, 'inherited paths do not win');
  assert.equal(fs.existsSync(path.join(home, 'data', 'leo.db')), true);
  await backend.stop();
});

test('falls back to a free port when the preferred port is busy', async (t) => {
  const server = net.createServer();
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const busy = server.address().port;
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const { backend } = makeBackend({ preferredPort: busy });
  t.after(async () => { await backend.stop(); });

  const result = await backend.start();
  assert.equal(result.ok, true);
  assert.notEqual(result.port, busy);
});

test('retries on a new port when an unrelated service answers', async (t) => {
  const foreign = http.createServer((req, res) => {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('{"status":"ok"}');
  });
  await new Promise((resolve) => foreign.listen(0, '127.0.0.1', resolve));
  const squatted = foreign.address().port;
  t.after(() => new Promise((resolve) => foreign.close(resolve)));

  let calls = 0;
  const { backend, logs } = makeBackend({
    maxAttempts: 2,
    choosePort: async ({ preferredPort }) => {
      calls += 1;
      if (calls === 1) return squatted;
      return choosePort({ preferred: preferredPort });
    },
  });
  t.after(async () => { await backend.stop(); });

  const result = await backend.start();
  assert.equal(result.ok, true);
  assert.notEqual(result.port, squatted);
  assert.equal(calls, 2);
  assert.match(logs.join('\n'), /not the LEO backend|exited before it was ready/);
});

test('a crashing backend fails after bounded attempts (no crash loop)', async (t) => {
  let spawns = 0;
  const { backend, home } = makeBackend({
    mode: 'crash',
    maxAttempts: 2,
    readinessTimeoutMs: 1000,
    spawn: (...args) => { spawns += 1; return spawn(...args); },
  });
  t.after(async () => { await backend.stop(); });

  const result = await backend.start();
  assert.equal(result.ok, false);
  assert.equal(spawns, 2);
  assert.equal(backend.getState().state, 'failed');
  assert.equal(fs.existsSync(pidFilePath(home)), false);
});

test('an unexpected backend exit moves to failed without restarting', async (t) => {
  let exits = 0;
  let resolveExit;
  const exitSeen = new Promise((resolve) => { resolveExit = resolve; });
  const { backend, home } = makeBackend({
    mode: 'exit-after-ready',
    onUnexpectedExit: (info) => { exits += 1; resolveExit(info); },
  });
  t.after(async () => { await backend.stop(); });

  const result = await backend.start();
  assert.equal(result.ok, true);
  const info = await Promise.race([exitSeen, delay(5000).then(() => null)]);
  assert.ok(info, 'unexpected-exit callback fired');
  assert.match(info.reason, /Backend exited/);
  assert.equal(backend.getState().state, 'failed');
  assert.equal(fs.existsSync(pidFilePath(home)), false);
  await delay(200);
  assert.equal(exits, 1, 'no automatic restart');
});

test('reclaims a backend left behind by a previous crash', async (t) => {
  const home = tempHome();
  const sleeper = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
  const sleeperExited = new Promise((resolve) => sleeper.once('exit', resolve));
  t.after(() => { try { sleeper.kill('SIGKILL'); } catch { /* gone */ } });
  await delay(100);
  assert.equal(isProcessAlive(sleeper.pid), true);
  fs.mkdirSync(home, { recursive: true });
  fs.writeFileSync(pidFilePath(home), JSON.stringify({ pid: sleeper.pid, port: 1, executable: process.execPath }), { mode: 0o600 });

  const { backend } = makeBackend({ home });
  t.after(async () => { await backend.stop(); });
  const result = await backend.start();
  assert.equal(result.ok, true);
  await Promise.race([sleeperExited, delay(2000)]);
  assert.equal(isProcessAlive(sleeper.pid), false, 'stale child terminated');
});

test('leaves a live pid alone when it is not the recorded backend', async (t) => {
  const home = tempHome();
  const sleeper = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
  const sleeperExited = new Promise((resolve) => sleeper.once('exit', resolve));
  t.after(() => { try { sleeper.kill('SIGKILL'); } catch { /* gone */ } });
  await delay(100);
  assert.equal(isProcessAlive(sleeper.pid), true);

  fs.mkdirSync(home, { recursive: true });
  fs.writeFileSync(
    pidFilePath(home),
    JSON.stringify({ pid: sleeper.pid, port: 1, executable: '/nonexistent/leo-backend' }),
    { mode: 0o600 },
  );

  const { backend } = makeBackend({ home });
  t.after(async () => { await backend.stop(); });
  const result = await backend.start();
  assert.equal(result.ok, true);
  await delay(200);
  assert.equal(isProcessAlive(sleeper.pid), true, 'unrelated process must survive');
  assert.notEqual(readPidFile(pidFilePath(home)).pid, sleeper.pid, 'pid file now describes the new child');

  sleeper.kill('SIGKILL');
  await Promise.race([sleeperExited, delay(2000)]);
});

test('escalates to a forced tree kill when the backend ignores SIGTERM', async (t) => {
  const { backend, home } = makeBackend({ mode: 'ignore-sigterm', stopTimeoutMs: 400 });
  t.after(async () => { await backend.stop(); });
  const result = await backend.start();
  assert.equal(result.ok, true);
  const record = readPidFile(pidFilePath(home));

  const stopped = await backend.stop();
  assert.equal(stopped.stopped, true);
  assert.equal(stopped.forced, true);
  assert.equal(stopped.orphan, false);
  assert.equal(isProcessAlive(record.pid), false);
});

test('a backend that never becomes ready times out and is cleaned up', async (t) => {
  const { backend, home } = makeBackend({
    mode: 'hang',
    readinessTimeoutMs: 300,
    maxAttempts: 1,
    stopTimeoutMs: 1000,
  });
  t.after(async () => { await backend.stop(); });

  const result = await backend.start();
  assert.equal(result.ok, false);
  assert.match(String(result.reason), /did not become ready/);
  assert.equal(backend.getState().state, 'failed');
  assert.equal(fs.existsSync(pidFilePath(home)), false);
});

test('a backend that rejects the launch token is not treated as ready', async (t) => {
  const { backend } = makeBackend({
    expectedToken: 'some-other-token',
    maxAttempts: 1,
    readinessTimeoutMs: 1000,
  });
  t.after(async () => { await backend.stop(); });

  const result = await backend.start();
  assert.equal(result.ok, false);
  assert.match(String(result.reason), /token/i);
});

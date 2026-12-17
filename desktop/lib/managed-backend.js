// Managed backend supervisor: spawn, readiness, pid file, shutdown.
//
// All Node/Electron specifics are injected so this module is testable with a
// fake backend (desktop/test/fixtures/fake-backend.js) and fake timers, while
// main.js only wires Electron paths, dialogs and the real HTTP probe.
//
// Lifecycle rules:
// - One child at a time, bounded startup attempts (no crash loop: a backend
//   that keeps dying ends in the "failed" state with the last reason).
// - A pid file from a previous run is reclaimed before spawning.
// - Unexpected exit after readiness moves to "failed"; the shell shows an
//   error page and only the explicit "Reload Backend" action retries.
// - stop() signals the tree, waits, escalates, then verifies no orphan.
//   POSIX: SIGTERM to the process group is a real graceful request.
//   Windows: console children have no graceful signal (process.kill is
//   TerminateProcess), so one polite `taskkill /T` attempt is followed by
//   `taskkill /T /F` after stopTimeoutMs; `forced: true` is the honest result
//   there. The only file the shell writes under LEO_HOME is the pid file,
//   which is removed on stop; interrupted jobs are recovered by the backend
//   from its WAL-mode database on the next launch.
// - Persistent data: the child is given LEO_HOME plus absolute LEO_PATHS_*
//   overrides for data, logs, workspaces, exports and outbound media, all
//   under LEO_HOME. The backend applies those after loading any LEO_CONFIG,
//   so managed data never resolves against the install tree and survives
//   upgrades. The shell writes no config file and never clobbers a user one.
'use strict';

const path = require('node:path');

const { redactSecrets } = require('./token');
const { isTreeAlive, terminateTree } = require('./process-tree');
const { pidFilePath, writePidFile, removePidFile, reclaimStaleChild } = require('./pidfile');
const { verifyProcessIdentity } = require('./process-identity');

// Backend settings that decide where persistent data lives (PathConfig in
// leo/config.py). Values are the subdirectory of LEO_HOME for each variable.
const MANAGED_PATH_ENV = Object.freeze({
  LEO_PATHS_DATA: 'data',
  LEO_PATHS_LOGS: 'logs',
  LEO_PATHS_WORKSPACES: 'workspaces',
  LEO_PATHS_EXPORTS: 'exports',
  LEO_PATHS_OUTBOUND_MEDIA: path.join('media', 'outbound'),
});

/**
 * Absolute data-directory overrides for the managed backend.
 * @param {string} leoHome
 * @returns {Record<string, string>}
 */
function managedDataEnv(leoHome) {
  const home = path.resolve(String(leoHome));
  return Object.fromEntries(
    Object.entries(MANAGED_PATH_ENV).map(([name, subdir]) => [name, path.join(home, subdir)]),
  );
}

const STATES = Object.freeze({
  idle: 'idle',
  starting: 'starting',
  online: 'online',
  failed: 'failed',
  stopped: 'stopped',
});

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Readiness wait: the managed child may legitimately take minutes on a cold
// first launch (unsigned payload scan, dyld, antivirus). Keep waiting while it
// is alive, with exponential backoff, up to a bounded total.
const DEFAULT_READINESS_TIMEOUT_MS = 120000;
const DEFAULT_POLL_INTERVAL_MS = 250;
const DEFAULT_MAX_POLL_INTERVAL_MS = 2000;
const READINESS_BACKOFF_FACTOR = 2;

/**
 * @param {{
 *   commandFactory: (ctx: {port: number, token: string, leoHome: string}) => {command: string, args: string[], cwd?: string, env?: Record<string,string>},
 *   probeReadiness: (ctx: {origin: string, token: string, timeoutMs: number}) => Promise<{ready: boolean, mode: string, reason: string|null, version?: string|null}>,
 *   spawn: typeof import('node:child_process').spawn,
 *   leoHome: string,
 *   token?: string,
 *   pidFile?: string,
 *   choosePort?: (ctx: {preferredPort: number|null}) => Promise<number>,
 *   env?: NodeJS.ProcessEnv,
 *   platform?: NodeJS.Platform,
 *   log?: (line: string) => void,
 *   delayFn?: (ms: number) => Promise<void>,
 *   now?: () => Date,
 *   readinessTimeoutMs?: number,
 *   pollIntervalMs?: number,
 *   maxPollIntervalMs?: number,
 *   backoffFactor?: number,
 *   probeTimeoutMs?: number,
 *   maxAttempts?: number,
 *   stopTimeoutMs?: number,
 *   preferredPort?: number|null,
 *   terminate?: (pid: number) => Promise<{stopped: boolean, forced: boolean, orphan: boolean}>,
 *   onStateChange?: (state: {state: string, origin: string|null, port: number|null}) => void,
 *   onUnexpectedExit?: (info: {reason: string, code: number|null, signal: string|null}) => void,
 * }} options
 */
function createManagedBackend(options) {
  const {
    commandFactory,
    probeReadiness,
    spawn,
    leoHome,
    token = '',
    pidFile = pidFilePath(leoHome),
    choosePort = async () => 0,
    env = process.env,
    platform = process.platform,
    log = () => {},
    delayFn = delay,
    now = () => new Date(),
    readinessTimeoutMs = DEFAULT_READINESS_TIMEOUT_MS,
    pollIntervalMs = DEFAULT_POLL_INTERVAL_MS,
    maxPollIntervalMs = DEFAULT_MAX_POLL_INTERVAL_MS,
    backoffFactor = READINESS_BACKOFF_FACTOR,
    probeTimeoutMs = 1500,
    maxAttempts = 3,
    stopTimeoutMs = 5000,
    preferredPort = null,
    terminate = (pid) => terminateTree(pid, { platform, timeoutMs: stopTimeoutMs, delayFn, log }),
    verifyPidIdentity = verifyProcessIdentity,
    onStateChange = () => {},
    onUnexpectedExit = () => {},
  } = options;
  if (typeof commandFactory !== 'function') throw new TypeError('commandFactory is required');
  if (typeof probeReadiness !== 'function') throw new TypeError('probeReadiness is required');
  if (typeof spawn !== 'function') throw new TypeError('spawn is required');
  if (!leoHome) throw new TypeError('leoHome is required');

  let child = null;
  let state = STATES.idle;
  let origin = null;
  let port = null;
  let startPromise = null;
  let generation = 0;
  let stopping = false;

  function setState(next, detail = {}) {
    state = next;
    try {
      onStateChange({ state, origin, port, ...detail });
    } catch { /* UI callback must never break the supervisor */ }
  }

  function attachOutput(stream, name) {
    if (!stream) return;
    if (typeof stream.setEncoding === 'function') stream.setEncoding('utf8');
    stream.on('data', (chunk) => {
      const text = redactSecrets(String(chunk), [token]);
      for (const line of text.split(/\r?\n/)) {
        if (line.trim()) log(`${name} ${line.trim()}`);
      }
    });
  }

  // Waits while the child is alive; returns early on readiness, child exit or
  // a foreign service on the port. Backoff keeps a cold start cheap to poll.
  async function waitForReadiness(originValue, exitState) {
    let last = { ready: false, mode: 'offline', reason: 'backend has not been probed' };
    let elapsed = 0;
    let interval = Math.max(1, pollIntervalMs);
    let nextLogAt = 10000;
    while (elapsed < readinessTimeoutMs) {
      if (stopping) return { ...last, aborted: true, reason: 'startup cancelled' };
      if (exitState.value) {
        return {
          ...last,
          childExited: true,
          reason: `backend exited before it was ready (code ${exitState.value.code ?? 'none'}, signal ${exitState.value.signal || 'none'})`,
        };
      }
      try {
        last = await probeReadiness({ origin: originValue, token, timeoutMs: probeTimeoutMs });
      } catch (err) {
        last = { ready: false, mode: 'offline', reason: err && err.message ? err.message : 'readiness probe failed' };
      }
      if (last.ready) return last;
      if (last.identity === 'foreign') {
        // Another service owns this port; our child cannot be the one that
        // will answer. Retry on a new port instead of waiting for the deadline.
        return { ...last, foreign: true, reason: last.reason || 'another service is answering on the selected port' };
      }
      if (elapsed >= nextLogAt) {
        log(`backend still starting after ${Math.round(elapsed / 1000)}s (child alive)`);
        nextLogAt += 10000;
      }
      await delayFn(interval);
      elapsed += interval;
      interval = Math.min(maxPollIntervalMs, Math.round(interval * backoffFactor));
    }
    return {
      ...last,
      childExited: Boolean(exitState.value),
      timedOut: true,
      reason: `backend did not become ready within ${Math.round(readinessTimeoutMs / 1000)}s: ${last.reason || 'timed out'}`,
    };
  }

  async function spawnAttempt(attempt) {
    const chosen = await choosePort({ preferredPort: attempt === 1 ? preferredPort : null });
    if (stopping) return { ok: false, aborted: true, reason: 'startup cancelled' };
    const originValue = `http://127.0.0.1:${chosen}`;
    const spec = commandFactory({ port: chosen, token, leoHome });
    let thisChild;
    try {
      thisChild = spawn(spec.command, spec.args, {
        cwd: spec.cwd,
        // The child reads LEO_API_TOKEN, LEO_HOME and the data-path overrides
        // from its environment, exactly like `python -m leo.interfaces.cli serve`.
        // Managed paths come last: an inherited shell value cannot move them.
        env: {
          ...env,
          ...(spec.env || {}),
          ...managedDataEnv(leoHome),
          LEO_API_TOKEN: token,
          LEO_HOME: leoHome,
        },
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        // POSIX: own process group so shutdown can signal the whole tree.
        detached: platform !== 'win32',
      });
    } catch (err) {
      return { ok: false, mode: 'offline', reason: `backend failed to spawn: ${err.message}` };
    }
    child = thisChild;
    origin = originValue;
    port = chosen;
    const exitState = { value: null };
    thisChild.once('exit', (code, signal) => { exitState.value = { code, signal }; });
    thisChild.once('error', (err) => {
      log(`backend process error: ${err && err.message ? err.message : err}`);
      if (!exitState.value) exitState.value = { code: null, signal: null };
    });
    attachOutput(thisChild.stdout, 'stdout');
    attachOutput(thisChild.stderr, 'stderr');
    if (Number.isInteger(thisChild.pid)) {
      try {
        writePidFile(pidFile, {
          pid: thisChild.pid,
          port: chosen,
          origin: originValue,
          executable: spec.command,
          startedAt: now().toISOString(),
        });
      } catch (err) {
        log(`could not write pid file: ${err && err.message ? err.message : err}`);
      }
    }

    const readiness = await waitForReadiness(originValue, exitState);
    if (readiness.ready) {
      // Lifetime exit handler: error UI, no automatic restart loop.
      thisChild.once('exit', (code, signal) => {
        if (stopping) return;
        child = null;
        origin = null;
        port = null;
        try { removePidFile(pidFile); } catch { /* best effort */ }
        const reason = `Backend exited (code ${code === null ? 'none' : code}, signal ${signal || 'none'})`;
        setState(STATES.failed, { reason });
        try { onUnexpectedExit({ reason, code, signal }); } catch { /* ignore */ }
      });
      return { ok: true, origin: originValue, port: chosen, mode: 'online', version: readiness.version || null };
    }

    // Failed attempt: never leave the child behind.
    const failedPid = thisChild.pid;
    child = null;
    origin = null;
    port = null;
    if (Number.isInteger(failedPid)) await terminate(failedPid);
    try { removePidFile(pidFile); } catch { /* best effort */ }
    return { ok: false, ...readiness, exited: Boolean(exitState.value) };
  }

  async function start() {
    if (startPromise) return startPromise;
    generation += 1;
    const myGeneration = generation;
    stopping = false;
    setState(STATES.starting);
    startPromise = (async () => {
      try {
        const reclaimed = await reclaimStaleChild({
          file: pidFile,
          terminate: (pid) => terminate(pid),
          verifyIdentity: (record) => verifyPidIdentity(record),
          log,
        });
        if (reclaimed.orphan) {
          const failed = {
            ok: false,
            mode: 'offline',
            reason: 'a backend from a previous run could not be terminated',
            orphan: true,
          };
          setState(STATES.failed, { reason: failed.reason });
          return failed;
        }
      } catch (err) {
        log(`stale backend cleanup failed: ${err && err.message ? err.message : err}`);
      }

      let last = { ok: false, mode: 'offline', reason: 'backend did not start' };
      const attempts = Math.max(1, maxAttempts);
      for (let attempt = 1; attempt <= attempts; attempt += 1) {
        if (stopping || myGeneration !== generation) return { ok: false, aborted: true, reason: 'startup cancelled' };
        last = await spawnAttempt(attempt);
        if (last.ok) {
          setState(STATES.online, { version: last.version });
          return last;
        }
        if (last.aborted) return last;
        // Retry only when the child actually died (typically a port that was
        // taken between the free-port check and bind). A live-but-unready or
        // token-rejecting backend will not fix itself by respawning, so stay
        // bounded instead of burning another full readiness timeout.
        if (attempt < attempts && (last.exited || last.foreign)) {
          log(`backend attempt ${attempt} failed (${last.reason || last.mode}); retrying on a new port`);
          continue;
        }
        break;
      }
      setState(STATES.failed, { reason: last.reason || last.mode });
      return last;
    })();
    try {
      return await startPromise;
    } finally {
      startPromise = null;
    }
  }

  async function stop() {
    generation += 1;
    stopping = true;
    const current = child;
    const pending = startPromise;
    child = null;
    origin = null;
    port = null;
    let result = { stopped: true, forced: false, orphan: false };
    if (current && Number.isInteger(current.pid)) {
      result = await terminate(current.pid);
    }
    if (pending) {
      try { await pending; } catch { /* the aborted start resolves with ok:false */ }
    }
    try { removePidFile(pidFile); } catch { /* best effort */ }
    setState(STATES.stopped, result);
    return result;
  }

  async function restart() {
    await stop();
    return start();
  }

  function getState() {
    return { state, origin, port, pid: child && Number.isInteger(child.pid) ? child.pid : null };
  }

  return { start, stop, restart, getState, STATES };
}

module.exports = {
  STATES,
  MANAGED_PATH_ENV,
  managedDataEnv,
  DEFAULT_READINESS_TIMEOUT_MS,
  DEFAULT_POLL_INTERVAL_MS,
  DEFAULT_MAX_POLL_INTERVAL_MS,
  createManagedBackend,
};

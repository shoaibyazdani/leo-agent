// Process-tree termination for the managed backend.
//
// POSIX: the backend is spawned as its own process-group leader (detached), so
// the whole tree is signalled with kill(-pid, SIGTERM), escalating to SIGKILL
// after a timeout.
// Windows: Node has no process groups, so the fallback is
// `taskkill /PID <pid> /T /F` after the graceful attempt times out.
//
// In-progress jobs: the desktop shell does not await running agent jobs. On
// quit the backend receives SIGTERM, FastAPI finishes in-flight requests and
// persists task/approval state in the LEO database; jobs interrupted by the
// forced-kill fallback are recovered or re-queued by the backend on next start,
// not by the shell.
'use strict';

const childProcess = require('node:child_process');

const DEFAULT_TIMEOUT_MS = 5000;
const DEFAULT_INTERVAL_MS = 100;
// Minimum time to wait for the OS to finish tearing down a process after the
// forced kill, independent of the (possibly short) graceful timeout.
const FORCED_SETTLE_MS = 2000;

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Command used on Windows to end a process tree.
 * @param {number} pid
 * @param {NodeJS.Platform} [platform]
 * @param {{force?: boolean}} [options]
 * @returns {{command: string|null, args: string[]}}
 */
function treeKillCommand(pid, platform = process.platform, { force = true } = {}) {
  if (platform !== 'win32') return { command: null, args: [] };
  const args = ['/PID', String(pid), '/T'];
  if (force) args.push('/F');
  return { command: 'taskkill', args };
}

/**
 * Send a signal to a process tree.
 * @param {number} pid
 * @param {NodeJS.Signals} signal
 * @param {{platform?: NodeJS.Platform, kill?: typeof process.kill, spawnSync?: typeof childProcess.spawnSync}} [options]
 * @returns {boolean} whether a signal/command was delivered
 */
function signalTree(pid, signal, {
  platform = process.platform, kill = process.kill, spawnSync = childProcess.spawnSync,
} = {}) {
  if (!Number.isInteger(pid) || pid <= 1) return false; // never pid 0/-1 or init
  if (platform === 'win32') {
    // SIGTERM is the polite attempt; SIGKILL is the documented forced fallback.
    const { command, args } = treeKillCommand(pid, platform, { force: signal === 'SIGKILL' });
    let delivered = false;
    try {
      const result = spawnSync(command, args, { windowsHide: true, stdio: 'ignore' });
      delivered = Boolean(result && result.status === 0);
    } catch {
      delivered = false;
    }
    if (delivered) return true;
    // Never use process.kill for the polite phase on Windows: it maps to
    // TerminateProcess (a hard kill), which would make the process look
    // gracefully stopped and hide the forced tree-kill fallback.
    if (signal === 'SIGKILL') {
      try { kill(pid, signal); return true; } catch { return false; }
    }
    return false;
  }
  try { kill(-pid, signal); return true; } catch {
    try { kill(pid, signal); return true; } catch { return false; }
  }
}

/**
 * Alive check for the whole tree (process group on POSIX).
 * @param {number} pid
 * @param {{platform?: NodeJS.Platform, kill?: typeof process.kill}} [options]
 * @returns {boolean}
 */
function isTreeAlive(pid, { platform = process.platform, kill = process.kill } = {}) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  const targets = platform === 'win32' ? [pid] : [-pid, pid];
  for (const target of targets) {
    try { kill(target, 0); return true; } catch (err) { if (err && err.code === 'EPERM') return true; }
  }
  return false;
}

/**
 * Graceful signal, bounded wait, then forced tree kill. Resolves only after a
 * final liveness check, so `orphan: true` is real evidence, not a guess.
 * @param {number} pid
 * @param {{
 *   platform?: NodeJS.Platform,
 *   timeoutMs?: number,
 *   intervalMs?: number,
 *   delayFn?: (ms: number) => Promise<void>,
 *   signal?: typeof signalTree,
 *   isAlive?: (pid: number) => boolean,
 *   log?: (message: string) => void,
 * }} [options]
 * @returns {Promise<{stopped: boolean, forced: boolean, orphan: boolean}>}
 */
async function terminateTree(pid, {
  platform = process.platform,
  timeoutMs = DEFAULT_TIMEOUT_MS,
  intervalMs = DEFAULT_INTERVAL_MS,
  delayFn = delay,
  signal = signalTree,
  isAlive = (target) => isTreeAlive(target, { platform }),
  log = () => {},
} = {}) {
  if (!Number.isInteger(pid) || pid <= 0) return { stopped: true, forced: false, orphan: false };
  if (!isAlive(pid)) return { stopped: true, forced: false, orphan: false };
  const attempts = Math.max(1, Math.ceil(timeoutMs / intervalMs));
  signal(pid, 'SIGTERM', { platform });
  for (let i = 0; i < attempts; i += 1) {
    if (!isAlive(pid)) return { stopped: true, forced: false, orphan: false };
    await delayFn(intervalMs);
  }
  log('backend did not exit after SIGTERM; forcing tree kill');
  signal(pid, 'SIGKILL', { platform });
  // The forced phase gets its own settle budget: `taskkill /F` returns before
  // Windows finishes tearing the process down, so a short timeout would
  // misreport a successfully killed child as an orphan.
  const forceAttempts = Math.max(attempts, Math.ceil(FORCED_SETTLE_MS / intervalMs));
  for (let i = 0; i < forceAttempts; i += 1) {
    if (!isAlive(pid)) return { stopped: true, forced: true, orphan: false };
    await delayFn(intervalMs);
  }
  return { stopped: false, forced: true, orphan: true };
}

module.exports = { DEFAULT_TIMEOUT_MS, treeKillCommand, signalTree, isTreeAlive, terminateTree };

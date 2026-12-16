// Pid-file bookkeeping for the managed backend.
//
// The file lives at <LEO_HOME>/desktop-backend.json and records only the pid,
// port, origin, executable and start time. It never contains the bearer token.
// A crash (or a forced kill of the Electron shell) leaves it behind; the next
// launch reclaims the recorded child before starting a new one.
'use strict';

const fs = require('node:fs');
const path = require('node:path');

const PID_FILE_NAME = 'desktop-backend.json';

/** @param {string} leoHome */
function pidFilePath(leoHome) {
  return path.join(leoHome, PID_FILE_NAME);
}

/**
 * @param {{pid: number, port?: number|null, origin?: string|null, executable?: string|null, startedAt?: string}} record
 * @returns {string}
 */
function serializePidFile(record) {
  const safe = {
    pid: Number(record.pid),
    port: Number.isInteger(Number(record.port)) && Number(record.port) > 0 ? Number(record.port) : null,
    origin: typeof record.origin === 'string' ? record.origin : null,
    executable: typeof record.executable === 'string' ? record.executable : null,
    startedAt: typeof record.startedAt === 'string' ? record.startedAt : new Date().toISOString(),
  };
  return `${JSON.stringify(safe, null, 2)}\n`;
}

/**
 * Tolerant parser: a truncated or foreign file is treated as absent.
 * @param {string} text
 * @returns {{pid: number, port: number|null, origin: string|null, executable: string|null, startedAt: string|null}|null}
 */
function parsePidFile(text) {
  let data;
  try { data = JSON.parse(String(text)); } catch { return null; }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
  const pid = Number(data.pid);
  if (!Number.isInteger(pid) || pid <= 0) return null;
  return {
    pid,
    port: Number.isInteger(Number(data.port)) && Number(data.port) > 0 ? Number(data.port) : null,
    origin: typeof data.origin === 'string' ? data.origin : null,
    executable: typeof data.executable === 'string' ? data.executable : null,
    startedAt: typeof data.startedAt === 'string' ? data.startedAt : null,
  };
}

/**
 * Signal 0 probe. EPERM means the process exists but belongs to someone else.
 * @param {number} pid
 * @param {(pid: number, signal?: number|string) => void} [kill]
 * @returns {boolean}
 */
function isProcessAlive(pid, kill = process.kill) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    kill(pid, 0);
    return true;
  } catch (err) {
    return Boolean(err && err.code === 'EPERM');
  }
}

/**
 * @param {string} file
 * @param {{fsModule?: typeof fs}} [options]
 * @returns {ReturnType<typeof parsePidFile>}
 */
function readPidFile(file, { fsModule = fs } = {}) {
  try { return parsePidFile(fsModule.readFileSync(file, 'utf8')); } catch { return null; }
}

/**
 * Atomic write (temp file + rename) with owner-only permissions.
 * @param {string} file
 * @param {Parameters<typeof serializePidFile>[0]} record
 * @param {{fsModule?: typeof fs}} [options]
 */
function writePidFile(file, record, { fsModule = fs } = {}) {
  fsModule.mkdirSync(path.dirname(file), { recursive: true });
  const temp = `${file}.${process.pid}.tmp`;
  fsModule.writeFileSync(temp, serializePidFile(record), { mode: 0o600 });
  fsModule.renameSync(temp, file);
}

/**
 * @param {string} file
 * @param {{fsModule?: typeof fs}} [options]
 * @returns {boolean} true when a file was removed
 */
function removePidFile(file, { fsModule = fs } = {}) {
  try {
    fsModule.unlinkSync(file);
    return true;
  } catch (err) {
    if (err && err.code === 'ENOENT') return false;
    throw err;
  }
}

/**
 * Decide what to do with a recorded child. A live pid is only killed when its
 * identity was verified as the process we spawned; a reused pid is removed
 * from the pid file and left alone.
 * @param {ReturnType<typeof parsePidFile>} record
 * @param {{isAlive?: (pid: number) => boolean, selfPid?: number, identity?: 'match'|'mismatch'|'unknown'}} [options]
 * @returns {{action: 'none'|'remove'|'kill', pid?: number, reason: string}}
 */
function staleChildPlan(record, { isAlive = isProcessAlive, selfPid = process.pid, identity = 'unknown' } = {}) {
  if (!record) return { action: 'none', reason: 'no pid file' };
  if (record.pid === selfPid) return { action: 'remove', pid: record.pid, reason: 'pid file points at this process' };
  if (!isAlive(record.pid)) return { action: 'remove', pid: record.pid, reason: 'recorded backend is not running' };
  if (identity !== 'match') {
    return {
      action: 'remove',
      pid: record.pid,
      reason: identity === 'mismatch'
        ? 'recorded pid now belongs to a different process'
        : 'could not verify the recorded process identity',
    };
  }
  return { action: 'kill', pid: record.pid, reason: 'recorded backend from a previous run is still running' };
}

/**
 * Remove or terminate a stale child left by an earlier crash. Termination is
 * gated on verifyIdentity: a pid that cannot be proven to be the recorded
 * backend is never signalled.
 * @param {{
 *   file: string,
 *   isAlive?: (pid: number) => boolean,
 *   verifyIdentity?: (record: {pid: number, executable: string|null}) => 'match'|'mismatch'|'unknown',
 *   terminate?: (pid: number) => Promise<{stopped: boolean, forced: boolean, orphan: boolean}>,
 *   fsModule?: typeof fs,
 *   log?: (message: string) => void,
 * }} options
 * @returns {Promise<{action: string, pid?: number, stopped?: boolean, forced?: boolean, orphan?: boolean}>}
 */
async function reclaimStaleChild({
  file, isAlive = isProcessAlive, verifyIdentity = () => 'unknown', terminate = null, fsModule = fs, log = () => {},
}) {
  const record = readPidFile(file, { fsModule });
  const alive = Boolean(record && isAlive(record.pid));
  const identity = alive ? verifyIdentity(record) : 'unknown';
  const plan = staleChildPlan(record, { isAlive, identity });
  if (plan.action === 'remove') {
    removePidFile(file, { fsModule });
    if (alive) log(`left pid ${plan.pid} alone: ${plan.reason}`);
    else log(`removed stale pid file (${plan.reason})`);
    return { action: 'removed', pid: plan.pid };
  }
  if (plan.action === 'kill') {
    log(`reclaiming backend from a previous run (pid ${plan.pid})`);
    const result = terminate
      ? await terminate(plan.pid)
      : { stopped: false, forced: false, orphan: true };
    removePidFile(file, { fsModule });
    return { action: 'killed', pid: plan.pid, ...result };
  }
  return { action: 'none' };
}

module.exports = {
  PID_FILE_NAME,
  pidFilePath,
  serializePidFile,
  parsePidFile,
  isProcessAlive,
  readPidFile,
  writePidFile,
  removePidFile,
  staleChildPlan,
  reclaimStaleChild,
};

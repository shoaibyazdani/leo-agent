// Best-effort identity check for a pid recorded in the backend pid file.
//
// A pid alone is not an identity: after a crash and reboot the OS can reuse it
// for an unrelated process, and on POSIX termination signals the whole process
// group. Before reclaiming a stale child we therefore compare the live process
// command line with the executable recorded at spawn time:
//   - POSIX: `ps -ww -p <pid> -o command=` must contain the recorded path.
//   - Windows: `tasklist` image name must match the recorded executable name.
// Anything we cannot prove ('unknown') is treated as "do not kill".
'use strict';

const path = require('node:path');
const childProcess = require('node:child_process');

/**
 * @param {number} pid
 * @param {{platform?: NodeJS.Platform, spawnSync?: typeof childProcess.spawnSync}} [options]
 * @returns {string|null} command line (POSIX) or image name (Windows)
 */
function readProcessCommandLine(pid, { platform = process.platform, spawnSync = childProcess.spawnSync } = {}) {
  if (!Number.isInteger(pid) || pid <= 0) return null;
  if (platform === 'win32') {
    const result = spawnSync('tasklist', ['/FI', `PID eq ${pid}`, '/FO', 'CSV', '/NH'], {
      encoding: 'utf8',
      windowsHide: true,
    });
    if (!result || result.status !== 0 || !result.stdout) return null;
    const firstLine = String(result.stdout).trim().split(/\r?\n/)[0] || '';
    const match = firstLine.match(/^"([^"]+)"/);
    return match ? match[1] : null;
  }
  const result = spawnSync('ps', ['-ww', '-p', String(pid), '-o', 'command='], { encoding: 'utf8' });
  if (!result || result.status !== 0) return null;
  const text = String(result.stdout || '').trim();
  return text || null;
}

/**
 * @param {{pid: number, executable?: string|null}|null} record
 * @param {{platform?: NodeJS.Platform, readCommandLine?: (pid: number) => string|null}} [options]
 * @returns {'match'|'mismatch'|'unknown'}
 */
function verifyProcessIdentity(record, {
  platform = process.platform,
  readCommandLine = (pid) => readProcessCommandLine(pid, { platform }),
} = {}) {
  if (!record || !record.executable) return 'unknown';
  const live = readCommandLine(record.pid);
  if (!live) return 'unknown';
  if (platform === 'win32') {
    const expected = path.win32.basename(record.executable).toLowerCase();
    const actual = path.win32.basename(live.trim()).toLowerCase();
    return expected && expected === actual ? 'match' : 'mismatch';
  }
  return live.includes(record.executable) ? 'match' : 'mismatch';
}

module.exports = { readProcessCommandLine, verifyProcessIdentity };

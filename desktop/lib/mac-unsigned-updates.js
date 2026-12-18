'use strict';

const { execFile } = require('node:child_process');
const { promisify } = require('node:util');

const ATTR = 'com.apple.quarantine';

async function markMacInstaller(file, run = promisify(execFile)) {
  const opts = { timeout: 10_000 };
  let existing;
  try { existing = (await run('/usr/bin/xattr', ['-p', ATTR, file], opts)).stdout.trim(); }
  catch { /* Newly downloaded files may not have a quarantine attribute yet. */ }
  if (existing) {
    // Never clear or loosen an existing quarantine record.
    const flags = existing.split(';', 1)[0];
    if (/^[0-9a-f]{4}$/i.test(flags) && (parseInt(flags, 16) & 1) !== 0) return;
    throw new Error('Unexpected macOS quarantine metadata.');
  }
  const now = Math.floor(Date.now() / 1_000).toString(16);
  const quarantine = '0081;' + now + ';LEO Agent;';
  await run('/usr/bin/xattr', ['-w', ATTR, quarantine, file], opts);
  const verified = (await run('/usr/bin/xattr', ['-p', ATTR, file], opts)).stdout.trim();
  if (verified !== quarantine) throw new Error('Could not preserve macOS download provenance.');
}

module.exports = { markMacInstaller };

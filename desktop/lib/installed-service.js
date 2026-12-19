'use strict';

const path = require('node:path');
const fs = require('node:fs');
const { request } = require('./probe');
const { classifyHealth } = require('./health');

const installedOrigin = 'http://127.0.0.1:8765';

function canChooseProfile(env) {
  return !['LEO_HOME', 'LEO_API_URL', 'LEO_API_TOKEN', 'LEO_EXTERNAL_API', 'LEO_PATHS_DB_PATH']
    .some(key => env[key] !== undefined);
}

// Both CLI installers use this per-user checkout. Do not select a dev server,
// another desktop profile or a different user's service just because it is up.
async function installedServiceReady(home, fetchLocal = request) {
  const db = path.join(home, '.local', 'share', 'leo-agent', '.leo', 'data', 'leo.db');
  if (!fs.existsSync(db)) return false;
  const health = await fetchLocal(installedOrigin + '/health');
  if (!health.ok || !classifyHealth(health.statusCode, health.body).healthy) return false;
  const data = JSON.parse(health.body);
  if (typeof data.db !== 'string' || !path.isAbsolute(data.db)) return false;
  try {
    if (fs.realpathSync.native(db) !== fs.realpathSync.native(data.db)) return false;
  } catch {
    return false;
  }
  const shell = await fetchLocal(installedOrigin + '/desktop');
  return shell.ok && shell.statusCode === 200 && shell.body.includes('/desktop/assets/app/main.js');
}

module.exports = { installedOrigin, installedServiceReady, canChooseProfile };

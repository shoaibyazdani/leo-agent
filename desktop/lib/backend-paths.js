// Backend location and per-user data directories.
//
// Installed layout (shared contract with the backend bundle lane):
//   <process.resourcesPath>/backend/leo-backend/leo-backend[.exe]
//   (a one-folder PyInstaller tree; see desktop/README.md for data paths)
//
// Source/development mode keeps the checkout-relative virtualenv runtime:
//   <repo>/.venv/bin/python -m leo.interfaces.cli serve   (POSIX)
//   <repo>\.venv\Scripts\python.exe -m ...                (Windows)
'use strict';

const fs = require('node:fs');
const path = require('node:path');

const BACKEND_SUBDIR = path.join('backend', 'leo-backend');

/**
 * Platform-correct path of the bundled backend executable.
 * @param {{resourcesPath?: string, platform?: NodeJS.Platform}} options
 * @returns {string|null}
 */
function backendExecutablePath({ resourcesPath, platform = process.platform }) {
  if (!resourcesPath) return null;
  const name = platform === 'win32' ? 'leo-backend.exe' : 'leo-backend';
  return path.join(resourcesPath, BACKEND_SUBDIR, name);
}

/**
 * Verify that a backend executable exists, is a file and is executable.
 * @param {string|null} file
 * @param {{fsModule?: typeof fs, platform?: NodeJS.Platform}} [options]
 * @returns {{ok: boolean, path: string|null, reason: string|null}}
 */
function checkExecutable(file, { fsModule = fs, platform = process.platform } = {}) {
  if (!file) return { ok: false, path: null, reason: 'backend path could not be resolved' };
  let stat;
  try {
    stat = fsModule.statSync(file);
  } catch (err) {
    const code = err && err.code ? err.code : 'error';
    return {
      ok: false,
      path: file,
      reason: code === 'ENOENT' ? `backend executable is missing: ${file}` : `backend executable is unreadable (${code}): ${file}`,
    };
  }
  if (!stat.isFile()) {
    return { ok: false, path: file, reason: `backend executable is not a regular file: ${file}` };
  }
  try {
    // X_OK is a no-op on Windows but existence is already proven above.
    fsModule.accessSync(file, fsModule.constants.X_OK);
  } catch {
    return { ok: false, path: file, reason: `backend executable is not executable: ${file}` };
  }
  return { ok: true, path: file, reason: null };
}

/**
 * LEO_HOME for the managed backend: a stable directory under Electron's
 * userData, so it survives app upgrades and restarts.
 * @param {string} userDataPath
 * @returns {string}
 */
function leoHomePath(userDataPath) {
  return path.join(userDataPath, 'leo-home');
}

/**
 * Create a directory tree if missing.
 * @param {string} dir
 * @param {{fsModule?: typeof fs}} [options]
 * @returns {{ok: boolean, path: string, created: boolean, reason: string|null}}
 */
function ensureDirectory(dir, { fsModule = fs } = {}) {
  let existed = false;
  try { existed = fsModule.existsSync(dir); } catch { existed = false; }
  try {
    fsModule.mkdirSync(dir, { recursive: true });
    return { ok: true, path: dir, created: !existed, reason: null };
  } catch (err) {
    return {
      ok: false,
      path: dir,
      created: false,
      reason: `could not create ${dir}: ${err && err.code ? err.code : 'error'}`,
    };
  }
}

/**
 * Runtime + arguments for the development backend.
 * @param {{rootDir: string, env?: NodeJS.ProcessEnv, platform?: NodeJS.Platform}} options
 * @returns {{command: string, args: string[], cwd: string}}
 */
function sourceBackendCommand({ rootDir, env = process.env, platform = process.platform }) {
  const python = env.LEO_PYTHON || path.join(
    rootDir,
    '.venv',
    platform === 'win32' ? 'Scripts' : 'bin',
    platform === 'win32' ? 'python.exe' : 'python',
  );
  return { command: python, args: ['-m', 'leo.interfaces.cli', 'serve'], cwd: rootDir };
}

module.exports = {
  BACKEND_SUBDIR,
  backendExecutablePath,
  checkExecutable,
  leoHomePath,
  ensureDirectory,
  sourceBackendCommand,
};

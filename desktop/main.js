// LEO Electron shell. The backend is always localhost-only; the renderer gets
// no Node integration and no direct filesystem/credential access. The main
// process owns the API token (if any) and never sends it to the renderer.
//
// Installed app data paths (app.getPath('userData'), stable across upgrades).
// userData is derived from the package name (leo-desktop), not productName:
//   macOS:   ~/Library/Application Support/leo-desktop/leo-home
//   Windows: %APPDATA%\leo-desktop\leo-home
// The backend receives that directory as LEO_HOME and keeps its database,
// configuration and receipts there. The shell's backend pid file lives in the
// same directory (desktop-backend.json). LEO_HOME may be overridden by an
// environment variable for development.
'use strict';

const { app, BrowserWindow, dialog, Menu, ipcMain, Notification, shell, session } = require('electron');
const { spawn } = require('node:child_process');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const fs = require('node:fs');
const APP_ICON = path.join(__dirname, 'build', 'icon.png');
const STARTUP_PAGE = path.join(__dirname, 'startup', 'index.html');
const STARTUP_URL = pathToFileURL(STARTUP_PAGE).href;
const { createUnsignedUpdates, MARKER, targetFor } = require('./lib/unsigned-updates');
const { isUnsignedWindowsExecutable, markWindowsInstaller } = require('./lib/windows-unsigned-updates');
const { markMacInstaller } = require('./lib/mac-unsigned-updates');
const { verifyWindowsUpdate } = require('./lib/windows-update-signature');

const { generateToken, redactSecrets } = require('./lib/token');
const { choosePort, portFromUrl } = require('./lib/ports');
const {
  backendExecutablePath,
  checkExecutable,
  leoHomePath,
  ensureDirectory,
  sourceBackendCommand,
} = require('./lib/backend-paths');
const { healthResult } = require('./lib/health');
const { probeHealth, probeReadiness, probeRoute } = require('./lib/probe');
const { pidFilePath, reloadFilePath, takeReloadRequest } = require('./lib/pidfile');
const { isTreeAlive } = require('./lib/process-tree');
const { createManagedBackend } = require('./lib/managed-backend');
const { detectSourceDatabase, migrateDatabase } = require('./lib/home-import');

const { installedOrigin: DEFAULT_API_URL, installedServiceReady, canChooseProfile } = require('./lib/installed-service');
const allowProfileChoice = canChooseProfile(process.env);

function profileFile() {
  return path.join(app.getPath('userData'), 'use-installed-service');
}

// Keep the saved menu preference separate from this launch's connection.
// Discovery must never set LEO_EXTERNAL_API: explicit external configurations
// opt out of packaged updates, whereas an installed CLI connection does not.
let installedServiceSelected = false;
let installedServiceChecked = false;

function usesExternalBackend() {
  return installedServiceSelected || process.env.LEO_EXTERNAL_API === '1';
}

async function selectInstalledService() {
  if (!allowProfileChoice) return;
  let preference;
  try {
    preference = fs.readFileSync(profileFile(), 'utf8').trim();
    if (preference !== '1') return; // saved opt-out or malformed preference
    installedServiceChecked = true;
  } catch (error) {
    if (error.code !== 'ENOENT') return;
  }
  try {
    installedServiceSelected = await installedServiceReady(app.getPath('home'));
    if (preference === undefined) installedServiceChecked = installedServiceSelected;
  } catch {
    // A failed probe must not prevent the bundled backend from starting.
    installedServiceSelected = false;
  }
}

async function chooseInstalledService(item) {
  const previous = !item.checked;
  try {
    if (item.checked && !await installedServiceReady(app.getPath('home'))) {
      throw new Error('Start the installed LEO service on port 8765 first.');
    }
    fs.writeFileSync(profileFile(), item.checked ? '1' : '0', { mode: 0o600 });
  } catch (error) {
    item.checked = previous;
    dialog.showErrorBox('Could not switch LEO profiles', error.message);
    return;
  }
  await dialog.showMessageBox({ message: 'Quit and reopen LEO to switch profiles.',
    detail: 'Your conversations and credentials stay in their original profiles.' });
}

// Mutable: the managed backend may land on a different loopback port when the
// preferred one is busy. Everything reads these at request time.
let API_URL = process.env.LEO_API_URL || DEFAULT_API_URL;
let API_ORIGIN = originOf(API_URL) || DEFAULT_API_URL;
let API_TOKEN = process.env.LEO_API_TOKEN || ''; // main process only; never bridged
let API_TOKEN_SOURCE = API_TOKEN ? 'environment' : 'none';
const ROOT = path.resolve(__dirname, '..');

const EVENT_CHANNEL = 'leo:shell-event';
const CHANNELS = Object.freeze({
  HEALTH: 'leo:health',
  OPEN_SETTINGS: 'leo:open-settings',
  RELOAD: 'leo:reload',
  API_STATUS: 'leo:api-status',
  RESTART_TO_UPDATE: 'leo:restart-to-update',
  // Notification-only: shows schedule copy, never approves or denies. This is
  // not a second event transport; it is a one-way display request.
  NOTIFY: 'leo:notify',
});

const VIEWS = new Set([
  'chat', 'tasks', 'agents', 'skills', 'memory', 'models', 'tools',
  'approvals', 'integrations', 'events', 'settings',
]);

// The dashboard uses inline style attributes but no inline/eval scripts.
// Scripts, frames, objects, plugins and cross-origin connections are denied.
const CSP = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self' data:",
  "connect-src 'self'",
  "media-src 'self' blob:",
  "worker-src 'self' blob:",
  "object-src 'none'",
  "frame-src 'none'",
  "base-uri 'none'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join('; ') + ';';

let mainWindow = null;
let packagedUpdates = null;
let managedBackend = null;
let quitting = false;
/** @type {import('./lib/health').HealthResult} */
let startupState = healthResult('offline', null, 'startup not completed');
const backendLog = [];

function originOf(value) {
  try {
    const parsed = new URL(String(value));
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

function isSameOrigin(value) {
  return originOf(value) === API_ORIGIN;
}

function safeText(value, limit = 300) {
  const text = String(value == null ? '' : value)
    .replace(/[\u0000-\u001f\u007f]/g, ' ')
    .trim();
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}

function apiPort() {
  try { return Number(new URL(API_URL).port) || 80; } catch { return 8765; }
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Backend output is untrusted, memory-only and capped. The launch token is
// redacted before anything is stored; it is never written to disk.
function appendBackendLog(stream, chunk) {
  const text = safeText(redactSecrets(String(chunk), [API_TOKEN]), 1000);
  if (!text) return;
  backendLog.push(`${stream} ${new Date().toISOString()} ${text}`);
  if (backendLog.length > 100) backendLog.shift();
}

async function waitForHealth(attempts = 60, intervalMs = 250) {
  let last = healthResult('offline', null, 'health check did not run');
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    last = await probeHealth({ origin: API_ORIGIN, token: API_TOKEN });
    if (quitting || last.mode === 'online' || last.mode === 'degraded') return last;
    await delay(intervalMs);
  }
  return last.mode === 'starting' ? healthResult('offline', null, 'LEO did not become ready in time.') : last;
}

async function refreshHealth() {
  const health = await probeHealth({ origin: API_ORIGIN, token: API_TOKEN });
  setStartupState(health);
  return { ...health, reason: rendererHealthReason(health.reason) };
}

function notifyRenderer(type, payload = {}) {
  if (!mainWindow || mainWindow.isDestroyed() || mainWindow.webContents.isDestroyed()) return;
  // Allowlist of fields only: no raw backend output, headers or credentials.
  mainWindow.webContents.send(EVENT_CHANNEL, {
    type: safeText(type, 60),
    at: new Date().toISOString(),
    message: payload.message ? safeText(payload.message) : null,
    mode: payload.mode ? safeText(payload.mode, 20) : null,
    healthy: typeof payload.healthy === 'boolean' ? payload.healthy : null,
    version: payload.version ? safeText(payload.version, 60) : null,
  });
}

function rendererHealthReason(reason) {
  return safeText(redactSecrets(reason, [API_TOKEN])) || null;
}

function setStartupState(next) {
  startupState = next;
  const onSplash = mainWindow && !mainWindow.isDestroyed() && mainWindow.webContents.getURL() === STARTUP_URL;
  notifyRenderer('startup-state', {
    mode: next.mode,
    healthy: next.healthy,
    version: next.version,
    message: onSplash ? rendererHealthReason(next.reason) : null,
  });
}

async function showSplash(state) {
  const win = mainWindow;
  if (quitting || !win || win.isDestroyed()) return;
  setStartupState(state);
  if (win.webContents.getURL() !== STARTUP_URL) {
    await win.loadFile(STARTUP_PAGE).catch(() => {});
    if (!quitting && startupState === state) setStartupState(state);
  }
}

// The LEO Agent desktop renderer lives beside the legacy dashboard. If this
// backend does not serve /desktop (older install), fall back to the dashboard
// root rather than showing FastAPI's 404 body.
const DESKTOP_PATH = '/desktop';

function shellUrl(base) {
  try { return new URL(DESKTOP_PATH, base).href; } catch { return base; }
}

async function loadShellPage(health) {
  if (quitting || !mainWindow || mainWindow.isDestroyed()) return;
  if (health.mode !== 'online') {
    await showSplash(health);
    return;
  }
  const desktop = shellUrl(API_URL);
  const target = (await probeRoute(desktop, { token: API_TOKEN })) ? desktop : API_URL;
  if (!quitting && mainWindow && !mainWindow.isDestroyed()) await mainWindow.loadURL(target).catch(() => {});
}

// ---- Managed backend -------------------------------------------------------

/**
 * Per-launch credential. A managed child always gets a random bearer token
 * (or the operator's explicit LEO_API_TOKEN); an external backend can only be
 * authenticated when the operator supplied one. The value never leaves main.
 */
function resolveApiToken() {
  const fromEnv = String(process.env.LEO_API_TOKEN || '');
  if (fromEnv) return { value: fromEnv, source: 'environment' };
  if (usesExternalBackend()) return { value: '', source: 'none' };
  return { value: generateToken(), source: 'launch' };
}

function resolveLeoHome() {
  const override = String(process.env.LEO_HOME || '').trim();
  if (override) return override;
  return leoHomePath(app.getPath('userData'));
}

/**
 * Resolve how to launch the backend. Packaged installs run the bundled
 * executable; development runs the checkout's .venv exactly as before.
 * @returns {{ok: true, factory: Function}|{ok: false, reason: string}}
 */
function resolveBackendCommand() {
  if (app.isPackaged) {
    const executable = backendExecutablePath({ resourcesPath: process.resourcesPath, platform: process.platform });
    const check = checkExecutable(executable);
    if (!check.ok) return { ok: false, reason: check.reason };
    return {
      ok: true,
      factory: ({ port }) => ({
        command: executable,
        args: ['serve', '--host', '127.0.0.1', '--port', String(port)],
        cwd: path.dirname(executable),
      }),
    };
  }
  const spec = sourceBackendCommand({ rootDir: ROOT, env: process.env, platform: process.platform });
  if (path.isAbsolute(spec.command)) {
    const check = checkExecutable(spec.command);
    if (!check.ok) return { ok: false, reason: `development backend runtime unavailable: ${check.reason}` };
  }
  return {
    ok: true,
    factory: ({ port }) => ({ ...spec, args: [...spec.args, '--host', '127.0.0.1', '--port', String(port)] }),
  };
}

function handleUnexpectedExit({ reason }) {
  if (quitting) return;
  const health = healthResult('offline', null, reason);
  void showSplash(health);
}

// A backend-initiated reload: /restart in the desktop app cannot respawn the
// process it runs in, so the backend drops a marker and the shell -- the
// actual supervisor -- restarts it. Only the child we are running may ask.
let reloadPoll = null;
let reloading = false;

function startReloadWatcher() {
  if (reloadPoll || quitting) return;
  const file = reloadFilePath(resolveLeoHome());
  reloadPoll = setInterval(() => {
    if (quitting || reloading || !managedBackend) return;
    const live = managedBackend.getState();
    const request = takeReloadRequest(file, {
      isAlive: (pid) => live.pid === pid,
    });
    if (!request) return;
    reloading = true;
    appendBackendLog('backend', `reload requested by backend pid ${request.pid}`);
    void reloadShell().catch(() => {}).finally(() => { reloading = false; });
  }, 1000);
  reloadPoll.unref?.();
}

function presentStartupFailure(reason) {
  const health = healthResult('offline', null, reason);
  createWindow();
  void showSplash(health);
}

async function startManagedBackend() {
  if (quitting) return false;
  const home = resolveLeoHome();
  const homeResult = ensureDirectory(home);
  if (!homeResult.ok) {
    presentStartupFailure(homeResult.reason);
    return false;
  }
  const resolved = resolveBackendCommand();
  if (!resolved.ok) {
    presentStartupFailure(resolved.reason);
    return false;
  }
  const token = resolveApiToken();
  API_TOKEN = token.value;
  API_TOKEN_SOURCE = token.source;

  managedBackend = createManagedBackend({
    commandFactory: resolved.factory,
    probeReadiness: ({ origin, token: launchToken, timeoutMs }) => probeReadiness({ origin, token: launchToken, timeoutMs }),
    choosePort: ({ preferredPort }) => choosePort({ preferred: preferredPort }),
    spawn,
    leoHome: home,
    token: API_TOKEN,
    pidFile: pidFilePath(home),
    preferredPort: portFromUrl(process.env.LEO_API_URL) || 8765,
    log: (line) => appendBackendLog('backend', line),
    onUnexpectedExit: handleUnexpectedExit,
  });
  installAuthHeaders();
  createWindow();
  await showSplash(healthResult('starting'));
  if (quitting) return false;

  const result = await managedBackend.start();
  if (quitting) return false;
  if (!result.ok) {
    presentStartupFailure(result.reason || 'The local backend did not start.');
    return false;
  }
  API_URL = result.origin;
  API_ORIGIN = originOf(result.origin) || result.origin;
  const health = healthResult('online', 200, null, { status: 'ok', version: result.version });
  startupState = health;
  await loadShellPage(health);
  if (quitting) return false;
  startReloadWatcher();
  setStartupState(health);
  return true;
}

async function startExternalBackend() {
  API_URL = process.env.LEO_API_URL || DEFAULT_API_URL;
  API_ORIGIN = originOf(API_URL) || DEFAULT_API_URL;
  const token = resolveApiToken();
  API_TOKEN = token.value;
  API_TOKEN_SOURCE = token.source;
  installAuthHeaders();
  createWindow();
  await showSplash(healthResult('starting'));
  const health = await waitForHealth();
  if (quitting) return;
  startupState = health;
  await loadShellPage(health);
  setStartupState(health);
}

function healthSummary(health) {
  return {
    ok: health.mode === 'online',
    mode: health.mode,
    healthy: health.healthy,
    reason: rendererHealthReason(health.reason),
    checkedAt: health.checkedAt,
  };
}

async function reloadShell() {
  if (!managedBackend) {
    if (usesExternalBackend()) {
      await showSplash(healthResult('starting'));
      const health = await waitForHealth();
      startupState = health;
      await loadShellPage(health);
      setStartupState(health);
      return healthSummary(health);
    }
    // A failure before the supervisor existed (missing bundle, unwritable
    // LEO_HOME) can still be retried after the user fixes the cause.
    await startManagedBackend();
    return healthSummary(startupState);
  }
  await showSplash(healthResult('starting'));
  if (quitting) return healthSummary(startupState);
  const result = await managedBackend.restart();
  if (!result.ok) {
    const health = healthResult('offline', null, result.reason || 'The local backend did not restart.');
    await showSplash(health);
    notifyRenderer('backend-error', { message: 'Backend restart failed' });
    return healthSummary(health);
  }
  API_URL = result.origin;
  API_ORIGIN = originOf(result.origin) || result.origin;
  const health = healthResult('online', 200, null, { status: 'ok', version: result.version });
  startupState = health;
  await loadShellPage(health);
  setStartupState(health);
  return healthSummary(health);
}

// ---- Import an existing LEO home -------------------------------------------

let importingHome = false;

function dialogOwner() {
  return mainWindow && !mainWindow.isDestroyed() ? mainWindow : null;
}

function showMessageBox(options) {
  const owner = dialogOwner();
  return owner ? dialog.showMessageBox(owner, options) : dialog.showMessageBox(options);
}

// Explicit, menu-driven import of an old LEO install. Never runs silently:
// the source and destination are shown and confirmed, the managed backend is
// stopped before the database is touched, and it is restarted afterwards -
// unless it could not be stopped cleanly, in which case nothing is restarted
// (a second backend against the same LEO_HOME is exactly what we refuse).
async function importExistingHome() {
  if (importingHome) return;
  importingHome = true; // held for the whole flow, including the restart
  try {
    if (usesExternalBackend() || !managedBackend) {
      dialog.showErrorBox(
        'Import unavailable',
        installedServiceSelected
          ? 'LEO is already using the installed CLI service. To import into a separate desktop profile, uncheck Use Installed LEO Service and reopen the app.'
          : 'Importing existing LEO data requires the bundled managed backend. Start LEO from the installed app (not an external API) and try again.',
      );
      return;
    }
    const owner = dialogOwner();
    const pickOptions = {
      title: 'Import existing LEO data',
      message: 'Choose the old LEO home or checkout folder',
      buttonLabel: 'Choose Folder',
      properties: ['openDirectory'],
    };
    const picked = owner ? await dialog.showOpenDialog(owner, pickOptions) : await dialog.showOpenDialog(pickOptions);
    if (picked.canceled || !picked.filePaths.length) return;

    const source = detectSourceDatabase(picked.filePaths[0]);
    if (!source.ok) {
      dialog.showErrorBox('No LEO database found', source.reason);
      return;
    }
    const leoHome = resolveLeoHome();
    const targetDb = path.join(leoHome, 'data', 'leo.db');
    const confirmation = await showMessageBox({
      type: 'question',
      title: 'Import existing LEO data',
      message: 'Replace the current LEO database with data from an existing installation?',
      detail: [
        `Source (${source.layout}): ${source.dbPath}`,
        `Destination: ${targetDb}`,
        '',
        `A verified backup of the current database is written under ${path.join(leoHome, 'backups')} before anything is replaced.`,
        'The LEO backend is stopped during the import and restarted afterwards.',
        'Provider sign-in and credentials are not imported.',
      ].join('\n'),
      buttons: ['Cancel', 'Import and Restart LEO'],
      defaultId: 0,
      cancelId: 0,
      noLink: true,
    });
    if (confirmation.response !== 1) return;

    if (mainWindow && !mainWindow.isDestroyed()) {
      await showSplash(healthResult('starting', null, 'Importing your data…'));
    }
    const stopped = await managedBackend.stop();
    if (!stopped.stopped || stopped.orphan) {
      const health = healthResult('offline', null, 'Import refused: the backend could not be stopped safely.');
      await showSplash(health);
      dialog.showErrorBox(
        'Import refused',
        'The LEO backend could not be stopped safely, so the database was not touched and no new backend was started. Quit LEO fully and try again.',
      );
      return;
    }

    let result;
    try {
      result = await migrateDatabase({ sourceDb: source.dbPath, leoHome, appVersion: app.getVersion() });
    } catch (err) {
      result = { ok: false, reason: err && err.message ? err.message : String(err) };
    }
    await reloadShell();
    if (!result || !result.ok) {
      dialog.showErrorBox('Import failed', `${(result && result.reason) || 'Unknown error.'}`);
      return;
    }
    const tableCount = Object.values(result.tables || {}).reduce((sum, value) => sum + Number(value || 0), 0);
    await showMessageBox({
      type: 'info',
      title: 'Import complete',
      message: 'Existing LEO data was imported.',
      detail: [
        `Imported ${tableCount} row(s) into ${result.target}`,
        result.backupDir ? `Previous database backup: ${result.backupDir}` : 'There was no previous database to back up.',
        'Provider sign-in is not imported; sign in again from Settings if needed.',
      ].join('\n'),
      buttons: ['OK'],
    });
  } finally {
    importingHome = false;
  }
}

// ---- Renderer bridge and window ---------------------------------------------

// The view allowlist is validated before interpolation into the renderer script.
async function showView(view) {
  if (!VIEWS.has(view)) return { ok: false, reason: 'unknown-view' };
  if (!mainWindow || mainWindow.isDestroyed() || startupState.mode !== 'online') {
    return { ok: false, reason: 'dashboard-unavailable' };
  }
  const script = `(() => {
    const button = document.querySelector('[data-view="${JSON.stringify(view)}"]');
    if (!button) return false;
    button.click();
    return true;
  })()`;
  try {
    const clicked = await mainWindow.webContents.executeJavaScript(script);
    return { ok: Boolean(clicked), view };
  } catch {
    return { ok: false, reason: 'view-activation-failed' };
  }
}

function openSettings() {
  return showView('settings');
}

// Only presence/source is reported; the token value never leaves this process.
function apiStatus() {
  return {
    ok: true,
    apiPort: apiPort(),
    apiOrigin: API_ORIGIN,
    external: usesExternalBackend(),
    tokenConfigured: Boolean(API_TOKEN),
    tokenSource: API_TOKEN_SOURCE,
    backendState: managedBackend ? managedBackend.getState().state : 'external',
    shellVersion: app.getVersion(),
    packagedUpdate: packagedUpdates?.getState() || null,
  };
}

function openExternal(value) {
  const parsed = originOf(value) ? new URL(value) : null;
  if (!parsed) return; // http(s) only: no file:, javascript: or data: URLs
  try { void shell.openExternal(parsed.href); } catch { /* ignored */ }
}

function installNavigationGuards(win) {
  const guard = (event, url) => {
    if (isSameOrigin(url)) return;
    event.preventDefault();
    openExternal(url);
  };
  win.webContents.on('will-navigate', guard);
  win.webContents.on('will-redirect', guard);
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (!isSameOrigin(url)) openExternal(url);
    return { action: 'deny' }; // no privileged popup windows
  });
}

function installContentSecurityPolicy() {
  session.defaultSession.webRequest.onHeadersReceived((details, callback) => {
    const responseHeaders = { ...(details.responseHeaders || {}) };
    if (originOf(details.url) === API_ORIGIN) {
      for (const key of Object.keys(responseHeaders)) {
        const lower = key.toLowerCase();
        if (lower === 'content-security-policy' || lower === 'content-security-policy-report-only') {
          delete responseHeaders[key];
        }
      }
      responseHeaders['Content-Security-Policy'] = [CSP];
    }
    callback({ responseHeaders });
  });
}

function installAuthHeaders() {
  if (!API_TOKEN) return;
  session.defaultSession.webRequest.onBeforeSendHeaders((details, callback) => {
    const requestHeaders = { ...details.requestHeaders };
    if (originOf(details.url) === API_ORIGIN) {
      requestHeaders.Authorization = `Bearer ${API_TOKEN}`;
    }
    callback({ requestHeaders });
  });
}

function createWindow() {
  if (mainWindow && !mainWindow.isDestroyed()) return mainWindow;
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 860,
    minWidth: 900,
    minHeight: 600,
    icon: APP_ICON,
    // Liquid-glass titlebar: the renderer draws its own 40px drag region with
    // room for the macOS traffic lights (inset from the left in app.css).
    // Windows/Linux keep the native frame so window controls stay familiar.
    ...(process.platform === 'darwin'
      ? { titleBarStyle: 'hiddenInset', trafficLightPosition: { x: 16, y: 13 } }
      : {}),
    backgroundColor: '#100d15',
    show: false,
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      devTools: false,
      webSecurity: true,
      allowRunningInsecureContent: false,
      preload: path.join(__dirname, 'preload.js'),
    },
  });
  // Show only once the first paint is ready, so the window never flashes empty.
  const win = mainWindow;
  win.once('ready-to-show', () => {
    if (!quitting && !win.isDestroyed()) win.show();
  });
  installNavigationGuards(win);
  mainWindow.on('closed', () => { mainWindow = null; });
  return mainWindow;
}

function menuNavigate(view) {
  void showView(view).then((result) => {
    if (!result.ok) notifyRenderer('action-failed', { message: `Could not open ${view}` });
  });
}

function menuSettings() {
  void openSettings().then((result) => {
    if (!result.ok) notifyRenderer('action-failed', { message: 'Could not open settings' });
  });
}

function buildApplicationMenu() {
  const template = [];
  if (process.platform === 'darwin') {
    template.push({
      label: app.name || 'LEO Agent',
      submenu: [
        { role: 'about' },
        { type: 'separator' },
        { role: 'hide' },
        { role: 'hideOthers' },
        { role: 'unhide' },
        { type: 'separator' },
        { label: 'Quit LEO Agent', accelerator: 'CmdOrCtrl+Q', click: () => app.quit() },
      ],
    });
  }
  template.push({
    label: 'LEO Agent',
    submenu: [
      { label: 'Open Chat', accelerator: 'CmdOrCtrl+1', click: () => menuNavigate('chat') },
      { label: 'Open Tasks', accelerator: 'CmdOrCtrl+2', click: () => menuNavigate('tasks') },
      { label: 'Open Agents', accelerator: 'CmdOrCtrl+3', click: () => menuNavigate('agents') },
      { label: 'Open Integrations', accelerator: 'CmdOrCtrl+4', click: () => menuNavigate('integrations') },
      { type: 'separator' },
      { label: 'Settings…', accelerator: 'CmdOrCtrl+,', click: () => menuSettings() },
      { label: 'Check Health', accelerator: 'CmdOrCtrl+Shift+H', click: () => { void refreshHealth(); } },
      { label: 'Reload Backend', accelerator: 'CmdOrCtrl+R', click: () => { void reloadShell(); } },
      { label: 'Use Installed LEO Service (localhost:8765)', type: 'checkbox', visible: app.isPackaged,
        checked: installedServiceChecked, enabled: allowProfileChoice,
        click: chooseInstalledService },
      { label: 'Import Existing LEO Data…', click: () => { void importExistingHome(); } },
      { type: 'separator' },
      { role: 'quit', accelerator: 'CmdOrCtrl+Q' },
    ],
  });
  template.push({ role: 'editMenu' });
  template.push({ label: 'Window', submenu: [{ role: 'minimize' }, { role: 'close' }] });
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function startPackagedUpdates() {
  if (!app.isPackaged || !targetFor(process.platform, process.arch)
      || process.env.LEO_EXTERNAL_API === '1' || quitting) return;
  // Only the owner-reviewed unsigned lane opts in at packaging. Ordinary PR,
  // source, and signed builds must not inherit this policy.
  const marker = path.join(process.resourcesPath, MARKER);
  if (!fs.existsSync(marker)) return;
  const policyConfig = JSON.parse(fs.readFileSync(marker, 'utf8'));
  if (policyConfig.schema !== 1) return;
  const windows = process.platform === 'win32';
  const policy = policyConfig.policy;
  const publishers = policyConfig.publishers;
  if (policy !== 'unsigned' && (policy !== 'pinned-windows-publisher' || !windows
      || !Array.isArray(publishers) || !publishers.length
      || publishers.some((value) => typeof value !== 'string' || !value.trim() || value !== value.trim()))) return;
  if (fs.existsSync(path.join(process.resourcesPath, 'app-update.yml'))) return;
  const verifyPinned = (file) => verifyWindowsUpdate(publishers, file);
  packagedUpdates = createUnsignedUpdates({
    installed: app.getVersion(),
    platform: process.platform,
    arch: process.arch,
    directory: path.join(app.getPath('userData'), 'verified-desktop-update-cache-v1'),
    policy,
    eligible: !windows ? async () => true : policy === 'unsigned'
      ? () => isUnsignedWindowsExecutable(process.execPath)
      : async () => await verifyPinned(process.execPath) === null,
    verifyInstallerTrust: async (file) => {
      if (policy === 'pinned-windows-publisher' && await verifyPinned(file) !== null) {
        throw new Error('Installer publisher does not match the trusted Windows build.');
      }
    },
    preserveProvenance: windows ? markWindowsInstaller : (file) => markMacInstaller(file),
    confirm: async (version) => {
      if (quitting || !mainWindow || mainWindow.isDestroyed()) return false;
      const { response } = await dialog.showMessageBox(mainWindow, {
        type: 'question',
        title: 'Open the LEO installer?',
        message: 'Open the downloaded installer for LEO ' + version + '?',
        detail: windows
          ? 'Save your work. LEO will open the Windows installer and close. Finish the installer to update. If you cancel it, reopen your current copy of LEO.'
          : 'macOS requires you to finish this update yourself. LEO will open the disk image; quit LEO before replacing the app, then reopen it. macOS security checks still apply.',
        buttons: ['Later', 'Open installer'],
        defaultId: 0,
        cancelId: 0,
      });
      return response === 1 && !quitting;
    },
    handoff: async (file, verifyBeforeOpen) => {
      const oldPid = windows && managedBackend?.getState().pid;
      let stopped = false;
      let stopStarted = false;
      try {
        if (quitting) throw new Error('LEO is already closing.');
        if (windows && managedBackend) {
          stopStarted = true;
          const result = await managedBackend.stop();
          if (result?.orphan || result?.stopped === false) throw new Error('The backend did not stop cleanly.');
          stopped = true;
        }
        await verifyBeforeOpen();
        if (quitting || await shell.openPath(file)) throw new Error('Could not open the verified installer.');
        if (windows) app.quit();
      } catch (err) {
        // Never restart a backend while its prior process may still be alive.
        if (windows && stopStarted && !quitting && (stopped || (oldPid && !isTreeAlive(oldPid)))) {
          await reloadShell().catch(() => {});
        }
        throw err;
      }
    },
  });
  void packagedUpdates.check();
  const timer = setInterval(() => { if (!quitting) void packagedUpdates.check(); }, 5 * 60_000);
  timer.unref();
}

// Typed invoke bridge. Handlers take no renderer-controlled arguments and
// return only whitelisted, serialisable fields.
ipcMain.handle(CHANNELS.HEALTH, async () => refreshHealth());
ipcMain.handle(CHANNELS.OPEN_SETTINGS, async () => openSettings());
ipcMain.handle(CHANNELS.RELOAD, async () => reloadShell());
ipcMain.handle(CHANNELS.API_STATUS, async () => apiStatus());
ipcMain.handle(CHANNELS.RESTART_TO_UPDATE, async (event) => {
  if (!mainWindow || event.sender !== mainWindow.webContents
      || event.senderFrame !== mainWindow.webContents.mainFrame
      || !isSameOrigin(event.senderFrame?.url)) return { started: false };
  return { started: Boolean(await packagedUpdates?.restart()) };
});
// Notification-only bridge: bounded text, no buttons, no approval channel.
ipcMain.handle(CHANNELS.NOTIFY, async (_event, payload = {}) => {
  const title = safeText(payload && payload.title ? payload.title : 'LEO', 120);
  const body = safeText(payload && payload.body ? payload.body : '', 1200);
  if (!Notification.isSupported()) return { shown: false, reason: 'unsupported' };
  const notification = new Notification({ title: title || 'LEO', body });
  // Clicking only focuses the in-app approvals view. There is no button, no
  // decision payload and no approval authority in this IPC channel.
  notification.on('click', () => { void showView('approvals'); if (mainWindow && !mainWindow.isDestroyed()) mainWindow.show(); });
  notification.show();
  return { shown: true };
});

// One shell per userData directory. LEO_HOME lives under userData in packaged
// mode, so this is also the per-data-dir lock for the managed backend.
const hasSingleInstanceLock = app.requestSingleInstanceLock();

if (!hasSingleInstanceLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  });

  app.whenReady().then(async () => {
    if (quitting) return;
    if (!app.isPackaged) app.dock?.setIcon(APP_ICON);
    if (app.isPackaged) await selectInstalledService();
    if (quitting) return;
    installContentSecurityPolicy();
    buildApplicationMenu();
    if (usesExternalBackend()) await startExternalBackend();
    else await startManagedBackend();
    if (quitting) return;
    try { startPackagedUpdates(); } catch { /* optional updater cannot block startup */ }
  }).catch((err) => {
    if (quitting) return;
    dialog.showErrorBox('LEO failed to start', safeText(err && err.message ? err.message : err));
    app.quit();
  });

  app.on('render-process-gone', (_event, _contents, details) => {
    if (quitting || details?.reason === 'clean-exit') return;
    dialog.showErrorBox('LEO Agent renderer stopped', 'Reload LEO Agent from the menu to continue.');
  });

  app.on('window-all-closed', () => {
    app.quit();
  });

  // Quit waits for the backend to be stopped and verified. A process that
  // survives the forced kill is reported in the backend log (orphan: true),
  // never silently assumed dead.
  app.on('before-quit', (event) => {
    if (quitting || !managedBackend) return;
    event.preventDefault();
    quitting = true;
    managedBackend.stop().then((result) => {
      if (result && result.orphan) appendBackendLog('lifecycle', 'backend process survived forced termination');
    }).catch(() => {}).finally(() => app.quit());
  });
}

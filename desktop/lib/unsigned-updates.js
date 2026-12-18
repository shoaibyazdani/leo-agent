'use strict';

// Unsigned artifacts get provenance + hash checks, never a publisher identity.
// This lane is opt-in at packaging, not selectable by the remote manifest.
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const REPO = 'shoaibyazdani/leo-agent';
const LATEST = 'https://api.github.com/repos/' + REPO + '/releases/latest';
const RELEASE_ASSET_CDNS = new Set(['release-assets.githubusercontent.com', 'objects.githubusercontent.com', 'github-releases.githubusercontent.com']);
const MAX_METADATA = 1024 * 1024;
const MAX_ARTIFACT = 2 * 1024 * 1024 * 1024;
const STABLE = /^(0|[1-9]\d{0,17})\.(0|[1-9]\d{0,17})\.(0|[1-9]\d{0,17})$/;
const MARKER = 'leo-unsigned-updates-v1.json';
const CACHED_DIR = /^leo-desktop-update-[a-z0-9]{6}$/i;

function versionParts(version) {
  if (typeof version !== 'string' || !STABLE.test(version)) throw new Error('Invalid stable version.');
  return version.split('.').map(BigInt);
}

function isNewer(candidate, installed) {
  const a = versionParts(candidate);
  const b = versionParts(installed);
  for (let i = 0; i < 3; i += 1) {
    if (a[i] !== b[i]) return a[i] > b[i];
  }
  return false;
}

function targetFor(platform, arch) {
  if (platform === 'win32' && arch === 'x64') return { platform: 'win', arch, suffix: 'win-x64-setup.exe' };
  if (platform === 'darwin' && (arch === 'x64' || arch === 'arm64')) return { platform: 'mac', arch, suffix: 'mac-' + arch + '.dmg' };
  return null;
}

function assetURL(tag, name) {
  return 'https://github.com/' + REPO + '/releases/download/' + tag + '/' + name;
}

function assertPublished(release, installed) {
  if (!release || release.draft !== false || release.prerelease !== false || !release.published_at || typeof release.tag_name !== 'string' || !release.tag_name.startsWith('v')) throw new Error('Not a published stable release.');
  const version = release.tag_name.slice(1);
  if (!isNewer(version, installed)) return null;
  if (!Array.isArray(release.assets)) throw new Error('No assets in release metadata.');
  return version;
}

function boundAsset(release, name, max) {
  const found = release.assets.filter((asset) => asset?.name === name);
  const asset = found[0];
  if (found.length !== 1 || asset.state !== 'uploaded' || asset.browser_download_url !== assetURL(release.tag_name, name)
      || !Number.isSafeInteger(asset.size) || asset.size < 1 || asset.size > max) throw new Error('Official release asset does not match.');
  return { url: asset.browser_download_url, bytes: asset.size };
}

function parseInventory(inv, release, version, target, policy = 'unsigned') {
  if (inv?.product !== 'leo-desktop' || ![false, true, 'mixed'].includes(inv.signed) || inv.tag !== release.tag_name || inv.version !== version || !Array.isArray(inv.artifacts)) throw new Error('Unsigned release inventory does not match.');
  const matches = inv.artifacts.filter((a) => a?.platform === target.platform && a.arch === target.arch);
  const a = matches[0];
  const file = 'LEO-Agent-' + version + '-' + target.suffix;
  const requiresSigned = policy === 'pinned-windows-publisher';
  if (policy !== 'unsigned' && (!requiresSigned || target.platform !== 'win')) throw new Error('Unsupported installer trust policy.');
  if (matches.length !== 1 || a.signed !== requiresSigned || (inv.signed !== 'mixed' && inv.signed !== a.signed)
      || a.verificationPass !== true || a.file !== file
      || typeof a.sha512 !== 'string' || !/^[0-9a-f]{128}$/.test(a.sha512)) throw new Error('Missing verified unsigned updater digest.');
  const asset = boundAsset(release, file, MAX_ARTIFACT);
  if (a.bytes !== asset.bytes) throw new Error('Asset size does not match inventory.');
  return { ...asset, file, sha512: a.sha512, version };
}

async function fetchReleaseAsset(fetchImpl, expectedURL, signal) {
  let current = new URL(expectedURL);
  for (let i = 0; i <= 4; i += 1) {
    const response = await fetchImpl(current.href, { redirect: 'manual', signal, headers: { 'Accept-Encoding': 'identity' } });
    if (![301, 302, 303, 307, 308].includes(response.status)) {
      if (response.status !== 200 || !response.body) throw new Error('Official update asset is unavailable.');
      return response;
    }
    const destination = response.headers.get('location');
    await response.body?.cancel().catch(() => {});
    if (!destination) throw new Error('Release asset redirect missing.');
    current = new URL(destination, current);
    if (current.protocol !== 'https:' || current.username || current.password || current.port || !RELEASE_ASSET_CDNS.has(current.hostname)) throw new Error('Release asset redirect is not trusted.');
  }
  throw new Error('Too many update redirects.');
}

async function consume(response, limit, consumeChunk) {
  if (response.status !== 200 || !response.body) throw new Error('Update response unavailable.');
  let bytes = 0;
  for await (const chunk of response.body) {
    bytes += chunk.length;
    if (bytes > limit) throw new Error('Update response exceeded its size limit.');
    await consumeChunk(chunk);
  }
  return bytes;
}

async function readJSON(response, limit, expectedSize) {
  const chunks = [];
  const actual = await consume(response, limit, (chunk) => chunks.push(Buffer.from(chunk)));
  if (expectedSize !== undefined && actual !== expectedSize) throw new Error('Update metadata size differs.');
  return JSON.parse(Buffer.concat(chunks, actual).toString('utf8'));
}

async function lookup(fetchImpl, installed, target, policy = 'unsigned') {
  const signal = AbortSignal.timeout(30_000);
  const release = await readJSON(await fetchImpl(LATEST, {
    redirect: 'error', signal, headers: { Accept: 'application/vnd.github+json', 'User-Agent': 'LEO-Agent-Desktop' },
  }), MAX_METADATA);
  const version = assertPublished(release, installed);
  if (!version) return null;
  const asset = boundAsset(release, 'inventory.json', MAX_METADATA);
  const inventory = await readJSON(await fetchReleaseAsset(fetchImpl, asset.url, signal), MAX_METADATA, asset.bytes);
  return parseInventory(inventory, release, version, target, policy);
}

async function verifyInstaller(file, update) {
  const hash = createHash('sha512');
  let bytes = 0;
  const stat = await fs.promises.lstat(file);
  if (!stat.isFile() || stat.size !== update.bytes) throw new Error('Staged update does not match.');
  for await (const chunk of fs.createReadStream(file)) {
    bytes += chunk.length;
    if (bytes > update.bytes) throw new Error('Staged update size changed.');
    hash.update(chunk);
  }
  if (bytes !== update.bytes || hash.digest('hex') !== update.sha512) throw new Error('Staged update failed SHA-512 verification.');
}

async function download(fetchImpl, update, file) {
  const response = await fetchReleaseAsset(fetchImpl, update.url, AbortSignal.timeout(20 * 60_000));
  const handle = await fs.promises.open(file, 'wx', 0o600);
  try {
    const bytes = await consume(response, update.bytes, async (chunk) => {
      const written = await handle.writeFile(chunk);
      return written;
    });
    if (bytes !== update.bytes) throw new Error('Update download is incomplete.');
  } finally {
    await handle.close();
  }
  await verifyInstaller(file, update);
}

async function prepareCache(directory) {
  await fs.promises.mkdir(directory, { mode: 0o700, recursive: true });
  const stat = await fs.promises.lstat(directory);
  if (!stat.isDirectory() || stat.isSymbolicLink()) throw new Error('Unsafe updater cache location.');
  return fs.promises.readdir(directory, { withFileTypes: true });
}

const RETRY_INITIAL_MS = 15 * 60_000;
const RETRY_MAX_MS = 6 * 60 * 60_000;
const RETRY_RECORDS = 8;
const retryKey = ({ version, file, sha512 }) => [version, file, sha512].join('/');

function createRetryState(now) {
  // Avoid redownloading a repeatedly rejected asset every poll. A new
  // version or digest starts fresh; storage is bounded per app session.
  const records = new Map();
  return {
    blocked(update) {
      return now() < (records.get(retryKey(update))?.nextAt ?? 0);
    },
    fail(update) {
      const key = retryKey(update);
      const attempts = Math.min(6, (records.get(key)?.attempts ?? 0) + 1);
      records.delete(key);
      records.set(key, { attempts, nextAt: now() + Math.min(RETRY_MAX_MS, RETRY_INITIAL_MS * 2 ** (attempts - 1)) });
      if (records.size > RETRY_RECORDS) records.delete(records.keys().next().value);
    },
    clear(update) {
      records.delete(retryKey(update));
    },
  };
}

function createUnsignedUpdates({ installed, platform, arch, directory, eligible, confirm, preserveProvenance, handoff, policy = 'unsigned', verifyInstallerTrust = null, fetchImpl = globalThis.fetch, now = () => performance.now() }) {
  const target = targetFor(platform, arch);
  if (!target) throw new Error('Unsupported unsigned update target.');
  versionParts(installed);
  if (policy !== 'unsigned' && (policy !== 'pinned-windows-publisher' || platform !== 'win32' || typeof verifyInstallerTrust !== 'function')) throw new Error('Missing required signed installer trust policy.');
  let state = { phase: 'idle', version: null, action: platform === 'win32' ? 'restart-to-update' : 'open-installer' };
  let staged = null;
  let pending = false;
  const retry = createRetryState(now);
  const set = (phase, version = null) => { state = { ...state, phase, version }; };
  const getState = () => ({ ...state });
  async function check() {
    if (pending || staged || state.phase === 'installing') return;
    pending = true;
    let work;
    let update;
    try {
      if (!await eligible()) { set('unavailable'); return; }
      set('checking');
      update = await lookup(fetchImpl, installed, target, policy);
      if (!update) { set('idle'); return; }
      if (retry.blocked(update)) { set('retry-wait', update.version); return; }
      set('downloading', update.version);
      const entries = await prepareCache(directory);
      for (const entry of entries) {
        if (!entry.isDirectory() || !CACHED_DIR.test(entry.name)) continue;
        const candidate = path.join(directory, entry.name);
        if (!work) {
          try {
            await verifyInstaller(path.join(candidate, update.file), update);
            work = candidate;
            continue;
          } catch { /* Not a verified cache hit. */ }
        }
        await fs.promises.rm(candidate, { recursive: true, force: true }).catch(() => {});
      }
      const cached = Boolean(work);
      if (!work) work = await fs.promises.mkdtemp(path.join(directory, 'leo-desktop-update-'));
      const file = path.join(work, update.file);
      if (!cached) await download(fetchImpl, update, file);
      await verifyInstallerTrust?.(file);
      await preserveProvenance(file, update.url);
      staged = { update, file, work };
      set('ready', update.version);
    } catch {
      if (work) await fs.promises.rm(work, { recursive: true, force: true }).catch(() => {});
      if (update) retry.fail(update);
      set('error');
    } finally { pending = false; }
  }
  async function restart() {
    if (pending || !staged || state.phase !== 'ready') return false;
    pending = true;
    const { update, file, work } = staged;
    try {
      if (!await confirm(update.version)) return false;
      if (!await eligible()) throw new Error('Unsigned update lane no longer eligible.');
      await verifyInstaller(file, update);
      await verifyInstallerTrust?.(file);
      await preserveProvenance(file, update.url);
      set('installing', update.version);
      await handoff(file, async () => {
        await verifyInstaller(file, update);
        await verifyInstallerTrust?.(file);
        await preserveProvenance(file, update.url);
      });
      retry.clear(update);
      // Opening the DMG cannot tell us whether the user replaced the app.
      // Keep the verified file available for another explicit attempt.
      if (platform === 'darwin') set('ready', update.version);
      return true;
    } catch {
      // Failed/changed files must never be re-used. Remove only our cache path.
      staged = null;
      await fs.promises.rm(work, { recursive: true, force: true }).catch(() => {});
      retry.fail(update);
      set('install-error', update.version);
      return false;
    } finally { pending = false; }
  }
  return { check, getState, restart };
}

module.exports = { MARKER, targetFor, isNewer, lookup, parseInventory, fetchReleaseAsset, verifyInstaller, createUnsignedUpdates };

'use strict';

const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { createUnsignedUpdates, isNewer, lookup, targetFor } = require('../lib/unsigned-updates');
const { isUnsignedWindowsExecutable } = require('../lib/windows-unsigned-updates');
const { markMacInstaller } = require('../lib/mac-unsigned-updates');

const releasePrefix = 'https://github.com/shoaibyazdani/leo-agent/releases/download/v1.2.3/';
const cdn = 'https://release-assets.githubusercontent.com/owner/example?signature=example';
const target = targetFor('win32', 'x64');
const artifact = Buffer.from('test installer bytes');
const digest = createHash('sha512').update(artifact).digest('hex');

function fixtures({ destination = cdn, inventoryMutate = () => {}, releaseMutate = () => {}, bytes = artifact, artifactTarget = target } = {}) {
  const file = 'LEO-Agent-1.2.3-' + artifactTarget.suffix;
  const name = 'inventory.json';
  const inventory = {
    product: 'leo-desktop', version: '1.2.3', tag: 'v1.2.3', signed: false,
    artifacts: [{ platform: artifactTarget.platform, arch: artifactTarget.arch, file, bytes: artifact.length, sha512: digest, signed: false, verificationPass: true }],
  };
  inventoryMutate(inventory);
  const body = JSON.stringify(inventory);
  const release = {
    tag_name: 'v1.2.3', draft: false, prerelease: false, published_at: '2026-12-01T12:00:00Z',
    assets: [
      { name, state: 'uploaded', browser_download_url: releasePrefix + name, size: Buffer.byteLength(body) },
      { name: file, state: 'uploaded', browser_download_url: releasePrefix + file, size: artifact.length },
    ],
  };
  releaseMutate(release);
  return {
    file,
    async fetch(url) {
      if (url === 'https://api.github.com/repos/shoaibyazdani/leo-agent/releases/latest') return new Response(JSON.stringify(release));
      if (url === releasePrefix + name) return new Response(body);
      if (url === releasePrefix + file) return new Response(null, { status: 302, headers: { location: destination } });
      if (url === cdn) return new Response(bytes);
      throw new Error('Unexpected request: ' + url);
    },
  };
}

test('supports exact native architecture and refuses pre-release / same / older version', () => {
  assert.equal(targetFor('darwin', 'arm64').suffix, 'mac-arm64.dmg');
  assert.equal(targetFor('darwin', 'x64').suffix, 'mac-x64.dmg');
  assert.equal(targetFor('win32', 'arm64'), null);
  assert.equal(isNewer('1.10.0', '1.9.99'), true);
  assert.equal(isNewer('1.2.3', '1.2.3'), false);
  assert.equal(isNewer('1.2.3', '1.2.4'), false);
  assert.throws(() => isNewer('1.2.4-beta.1', '1.2.3'));
});
test('accepts only the exact official asset with published tag, size and canonical SHA-512', async () => {
  const result = await lookup(fixtures().fetch, '1.2.2', target);
  assert.equal(result.sha512, digest);
  assert.equal(result.url, releasePrefix + fixtures().file);
  assert.equal(await lookup(fixtures().fetch, '1.2.3', target), null);
  for (const releaseMutate of [
    (r) => { r.draft = true; },
    (r) => { r.prerelease = true; },
    (r) => { r.tag_name = 'v1.2.4-rc'; },
    (r) => { r.assets[1].browser_download_url = 'https://github.com/other/repo/releases/download/v1.2.3/' + fixtures().file; },
    (r) => { r.assets.push(r.assets[1]); },
    (r) => { r.assets[1].size += 1; },
  ]) {
    await assert.rejects(lookup(fixtures({ releaseMutate }).fetch, '1.2.2', target));
  }
  for (const inventoryMutate of [
    (r) => { r.signed = true; },
    (r) => { delete r.artifacts[0].sha512; },
    (r) => { r.artifacts[0].sha512 = 'g'.repeat(128); },
    (r) => { r.artifacts[0].file = '../malicious.exe'; },
    (r) => { r.artifacts[0].verificationPass = false; },
  ]) {
    await assert.rejects(lookup(fixtures({ inventoryMutate }).fetch, '1.2.2', target));
  }
});

test('mixed releases preserve the pinned-Windows policy and do not downgrade trust', async () => {
  const changed = fixtures({ inventoryMutate: (inventory) => {
    inventory.signed = 'mixed';
    inventory.artifacts[0].signed = true;
  } });
  await assert.rejects(lookup(changed.fetch, '1.2.2', target));
  const release = await lookup(changed.fetch, '1.2.2', target, 'pinned-windows-publisher');
  assert.equal(release.sha512, digest);
  await assert.rejects(lookup(fixtures().fetch, '1.2.2', target, 'pinned-windows-publisher'));
});

async function withService(t, opts = {}) {
  const dir = opts.dir || await fs.promises.mkdtemp(path.join(os.tmpdir(), 'leo-test-unsigned-updates-'));
  if (!opts.dir) t.after(() => fs.promises.rm(dir, { recursive: true, force: true }));
  const platform = opts.platform ?? 'win32';
  const arch = opts.arch ?? 'x64';
  const artifactTarget = targetFor(platform, arch);
  let source = fixtures({ ...opts, artifactTarget });
  const calls = [];
  let downloads = 0;
  let allow = false;
  const service = createUnsignedUpdates({
    installed: '1.2.2', platform, arch, directory: dir, now: opts.now, fetchImpl: async (url, req) => {
      if (url.endsWith(source.file)) downloads++;
      return source.fetch(url, req);
    },
    policy: opts.policy,
    verifyInstallerTrust: opts.verifyInstallerTrust || (async () => {}),
    eligible: async () => opts.eligible !== false,
    confirm: async () => { calls.push('confirm'); return allow; },
    preserveProvenance: async (...args) => {
      calls.push(['provenance', ...args]);
      if (opts.provenanceFailure) throw new Error('Cannot preserve OS trust metadata');
    },
    handoff: async (file, beforeOpen) => {
      await beforeOpen();
      calls.push(['handoff', file]);
    },
  });
  return { service, calls, dir, downloadCount: () => downloads, allow: (value = true) => { allow = value; }, release: (next) => { source = fixtures({ ...opts, ...next, artifactTarget }); } };
}

test('stages a SHA-512 verified installer and opens only after positive confirmation', async (t) => {
  const { service, calls, allow } = await withService(t);
  await service.check();
  assert.equal(service.getState().phase, 'ready');
  assert.equal(service.getState().action, 'restart-to-update');
  assert.equal(calls.filter(([name]) => name === 'handoff').length, 0);
  assert.equal(await service.restart(), false);
  assert.equal(service.getState().phase, 'ready');
  allow();
  assert.equal(await service.restart(), true);
  assert.equal(service.getState().phase, 'installing');
  assert.equal(calls.filter((v) => Array.isArray(v) && v[0] === 'handoff').length, 1);
  assert.equal(await service.restart(), false);
});

test('fails closed on wrong bytes, untrusted CDN, provenance errors, or nonunsigned executable', async (t) => {
  for (const [opts, phase] of [
    [{ bytes: Buffer.alloc(artifact.length) }, 'error'],
    [{ destination: 'https://evil.example/installer' }, 'error'],
    [{ provenanceFailure: true }, 'error'],
    [{ eligible: false }, 'unavailable'],
  ]) {
    const { service, calls, allow } = await withService(t, opts);
    await service.check();
    assert.equal(service.getState().phase, phase);
    allow();
    assert.equal(await service.restart(), false);
    assert.equal(calls.some((v) => Array.isArray(v) && v[0] === 'handoff'), false);
  }
});

test('rejects an installer changed after staging', async (t) => {
  const { service, calls, allow } = await withService(t);
  await service.check();
  const file = calls[0][1];
  await fs.promises.writeFile(file, Buffer.alloc(artifact.length));
  allow();
  assert.equal(await service.restart(), false);
  assert.equal(service.getState().phase, 'install-error');
  assert.equal(calls.some((v) => Array.isArray(v) && v[0] === 'handoff'), false);
});

test('Windows requires an explicit NotSigned executable result, never errors or unknown provenance', async (t) => {
  const prior = process.env.SystemRoot;
  process.env.SystemRoot = 'C:\\Windows';
  t.after(() => { if (prior) process.env.SystemRoot = prior; else delete process.env.SystemRoot; });
  assert.equal(await isUnsignedWindowsExecutable('C:\\LEO Agent.exe', async (_cmd, _args, opts) => {
    assert.equal(opts.env.LEO_UPDATE_FILE, 'C:\\LEO Agent.exe');
    return { stdout: 'LEO_NOT_SIGNED\r\n', stderr: '' };
  }), true);
  assert.equal(await isUnsignedWindowsExecutable('C:\\LEO Agent.exe', async () => ({ stdout: '', stderr: '' })), false);
  assert.equal(await isUnsignedWindowsExecutable('C:\\LEO Agent.exe', async () => ({ stdout: 'LEO_NOT_SIGNED', stderr: 'check failed' })), false);
  assert.equal(await isUnsignedWindowsExecutable('C:\\LEO Agent.exe', async () => { throw new Error(); }), false);
});

test('macOS verifies quarantine before handoff and never overwrites a valid existing mark', async () => {
  let value = '';
  let writes = 0;
  const run = async (cmd, args) => {
    assert.equal(cmd, '/usr/bin/xattr');
    assert.equal(args[1], 'com.apple.quarantine');
    if (args[0] === '-w') { value = args[2]; writes++; return { stdout: '' }; }
    if (!value) throw new Error('attribute missing');
    return { stdout: value };
  };
  await markMacInstaller('/tmp/LEO.dmg', run);
  assert.match(value, /^0081;[0-9a-f]+;LEO Agent;$/);
  await markMacInstaller('/tmp/LEO.dmg', run);
  assert.equal(writes, 1);
  value = '0000;123;other;';
  await assert.rejects(markMacInstaller('/tmp/LEO.dmg', run));
  assert.equal(writes, 1);
});

test('revalidates and reuses the one exact cached artifact on ordinary relaunch', async (t) => {
  const a = await withService(t);
  await a.service.check();
  assert.equal(a.downloadCount(), 1);
  assert.equal(a.service.getState().phase, 'ready');
  const b = await withService(t, { dir: a.dir });
  await b.service.check();
  assert.equal(b.downloadCount(), 0);
  assert.equal(b.service.getState().phase, 'ready');
  assert.equal(a.calls[0][1], b.calls[0][1]);
  assert.equal((await fs.promises.readdir(a.dir)).length, 1);
});

test('blocks a signed target with a failing local publisher policy before showing ready', async (t) => {
  const testService = await withService(t, {
    policy: 'pinned-windows-publisher',
    inventoryMutate: (inv) => { inv.signed = 'mixed'; inv.artifacts[0].signed = true; },
    verifyInstallerTrust: async () => { throw new Error('publisher mismatch'); },
  });
  await testService.service.check();
  assert.equal(testService.service.getState().phase, 'error');
  assert.equal(testService.calls.length, 0);
});

test('both Macs keep the verified DMG ready after handoff and require consent on each reopen', async (t) => {
  for (const arch of ['x64', 'arm64']) {
    const { service, calls, allow, downloadCount } = await withService(t, { platform: 'darwin', arch });
    await service.check();
    assert.equal(service.getState().phase, 'ready');
    assert.equal(service.getState().action, 'open-installer');
    assert.equal(calls.filter((call) => call[0] === 'handoff').length, 0);
    allow();
    assert.equal(await service.restart(), true);
    assert.equal(service.getState().phase, 'ready');
    allow(false);
    assert.equal(await service.restart(), false);
    assert.equal(calls.filter((call) => call[0] === 'handoff').length, 1);
    allow();
    assert.equal(await service.restart(), true);
    assert.equal(service.getState().phase, 'ready');
    const paths = calls.filter((call) => call[0] === 'handoff').map((call) => call[1]);
    assert.equal(paths.length, 2);
    assert.equal(paths[0], paths[1]);
    assert.ok(paths[0].endsWith('-mac-' + arch + '.dmg'));
    assert.equal(downloadCount(), 1);
  }
});

test('backs off a repeatedly rejected installer with a capped retry interval', async (t) => {
  let now = 0;
  const minute = 60_000;
  const { service, downloadCount, calls, allow } = await withService(t, { now: () => now, provenanceFailure: true });
  for (const [index, delay] of [15, 30, 60, 120, 240, 360, 360].entries()) {
    await service.check();
    assert.equal(service.getState().phase, 'error');
    assert.equal(downloadCount(), index + 1);
    now += delay * minute - 1;
    await service.check();
    assert.equal(service.getState().phase, 'retry-wait');
    assert.equal(downloadCount(), index + 1);
    now += 1;
  }
  allow();
  assert.equal(await service.restart(), false);
  assert.equal(calls.filter((call) => call[0] === 'handoff').length, 0);
});

test('a corrected SHA-512 in the same release is not blocked by the prior digest', async (t) => {
  const repaired = Buffer.alloc(artifact.length, 1);
  const { service, release, downloadCount } = await withService(t, { now: () => 0, bytes: repaired });
  await service.check();
  assert.equal(service.getState().phase, 'error');
  await service.check();
  assert.equal(service.getState().phase, 'retry-wait');
  assert.equal(downloadCount(), 1);
  release({ bytes: repaired, inventoryMutate: (inventory) => {
    inventory.artifacts[0].sha512 = createHash('sha512').update(repaired).digest('hex');
  } });
  await service.check();
  assert.equal(downloadCount(), 2);
  assert.equal(service.getState().phase, 'ready');
});

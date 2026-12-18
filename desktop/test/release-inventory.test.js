'use strict';

const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const { MARKER, targetFor, parseInventory } = require('../lib/unsigned-updates');
const afterPack = require('../build/after-pack.cjs').default;

test('the draft assembler emits digests accepted by the shipped updater', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-unsigned-inventory-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const { assembleUnsigned, TARGETS } = await import('../../scripts/desktop-release/assemble-unsigned-release.mjs');
  const input = path.join(dir, 'in');
  const output = path.join(dir, 'out');
  const version = '1.2.3';
  const tag = 'v' + version;
  const commit = 'a'.repeat(40);
  fs.mkdirSync(input);
  for (const target of TARGETS) {
    const name = target.file(version);
    const payload = Buffer.from(name);
    fs.writeFileSync(path.join(input, name), payload);
    fs.writeFileSync(path.join(input, 'report-' + target.platform + '-' + target.arch + '.json'),
      JSON.stringify({ ok: true, version, commit, artifacts: [{
        name, bytes: payload.length, sha256: createHash('sha256').update(payload).digest('hex'),
      }] }));
  }
  const args = { input, output, version, tag, commit, repoRoot: path.join(__dirname, '..', '..') };
  assert.throws(() => assembleUnsigned({ ...args, tag: tag + '-rc' }), /stable tag/);
  const { inventory } = assembleUnsigned(args);
  const release = {
    tag_name: tag,
    assets: inventory.artifacts.map(({ file, bytes }) => ({
      name: file, size: bytes, state: 'uploaded',
      browser_download_url: 'https://github.com/shoaibyazdani/leo-agent/releases/download/' + tag + '/' + file,
    })),
  };
  for (const artifact of inventory.artifacts) {
    const platform = artifact.platform === 'win' ? 'win32' : 'darwin';
    const update = parseInventory(inventory, release, version, targetFor(platform, artifact.arch));
    assert.equal(update.sha512, createHash('sha512').update(fs.readFileSync(path.join(output, artifact.file))).digest('hex'));
  }
});

test('packaging marker opts in only the selected release policy', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-updater-marker-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const keys = ['LEO_UNSIGNED_UPDATE_FEED', 'LEO_SIGNED_UPDATE_FEED', 'LEO_UPDATE_WINDOWS_PUBLISHER'];
  const previous = Object.fromEntries(keys.map((key) => [key, process.env[key]]));
  const reset = () => {
    for (const key of keys) {
      if (previous[key] === undefined) delete process.env[key];
      else process.env[key] = previous[key];
    }
  };
  t.after(reset);
  for (const key of keys) delete process.env[key];
  function context(name) {
    const appOutDir = path.join(dir, name);
    fs.mkdirSync(path.join(appOutDir, 'resources'), { recursive: true });
    return { appOutDir, electronPlatformName: 'win32' };
  }
  const at = (ctx) => path.join(ctx.appOutDir, 'resources', MARKER);
  const ordinary = context('ordinary');
  await afterPack(ordinary);
  assert.equal(fs.existsSync(at(ordinary)), false);
  process.env.LEO_UNSIGNED_UPDATE_FEED = '1';
  const unsigned = context('unsigned');
  await afterPack(unsigned);
  assert.deepEqual(JSON.parse(fs.readFileSync(at(unsigned))), { schema: 1, policy: 'unsigned' });
  process.env.LEO_SIGNED_UPDATE_FEED = '1';
  await assert.rejects(afterPack(context('mixed')), /Conflicting/);
  const mac = {
    ...context('mixed-mac'), electronPlatformName: 'darwin',
    packager: { appInfo: { productFilename: 'LEO' } },
  };
  await assert.rejects(afterPack(mac), /Conflicting/);
  delete process.env.LEO_UNSIGNED_UPDATE_FEED;
  await assert.rejects(afterPack(context('unknown')), /exact publisher/);
  process.env.LEO_UPDATE_WINDOWS_PUBLISHER = 'CN=Expected Publisher, O=Expected Organization';
  const signed = context('signed');
  await afterPack(signed);
  assert.deepEqual(JSON.parse(fs.readFileSync(at(signed))),
    { schema: 1, policy: 'pinned-windows-publisher', publishers: ['CN=Expected Publisher, O=Expected Organization'] });
});

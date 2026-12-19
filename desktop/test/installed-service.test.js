'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { canChooseProfile, installedServiceReady } = require('../lib/installed-service');

test('explicit home, token and endpoint choices override discovery', () => {
  assert.equal(canChooseProfile({}), true);
  for (const key of ['LEO_HOME', 'LEO_EXTERNAL_API', 'LEO_API_URL', 'LEO_API_TOKEN', 'LEO_PATHS_DB_PATH']) {
    assert.equal(canChooseProfile({ [key]: '0' }), false);
  }
});

test('only attach to a ready service serving the installed user database and desktop', async t => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-profile-'));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  assert.equal(await installedServiceReady(home, () => assert.fail('no CLI installed')), false);
  const db = path.join(home, '.local', 'share', 'leo-agent', '.leo', 'data', 'leo.db');
  fs.mkdirSync(path.dirname(db), { recursive: true });
  fs.writeFileSync(db, '');
  const check = (data, code = 200, body = '/desktop/assets/app/main.js') =>
    installedServiceReady(home, async url => url.endsWith('/health')
      ? { ok: true, statusCode: 200, body: JSON.stringify(data) }
      : { ok: true, statusCode: code, body });
  const health = { status: 'ok', version: '0.1.2', db };
  assert.equal(await check(health), true);
  const alias = path.join(home, 'alias');
  fs.symlinkSync(path.dirname(db), alias, 'junction');
  assert.equal(await check({ ...health, db: path.join(alias, 'leo.db') }), true);
  fs.writeFileSync(db + '.other', '');
  assert.equal(await check({ ...health, db: db + '.other' }), false);
  assert.equal(await check({ status: 'ok', version: '1' }), false);
  assert.equal(await check(health, 401), false);
  assert.equal(await check(health, 200, 'unrelated'), false);
  assert.equal(await installedServiceReady(home, async () => ({ ok: false })), false);
});

const main = fs.readFileSync(path.join(__dirname, '../main.js'), 'utf8');
const selection = main.slice(main.indexOf('function profileFile()'), main.indexOf('// Mutable:'));
const menuAndUpdates = main.slice(main.indexOf('function buildApplicationMenu()'), main.indexOf('// Typed invoke bridge.'));

async function launch(preference, ready, env = {}) {
  let menu;
  const result = { probes: 0, checks: 0 };
  const context = {
    process: { env, platform: 'win32', arch: 'x64', resourcesPath: '/resources' },
    app: { isPackaged: true, getPath: () => '/example', getVersion: () => '0.1.2' },
    fs: {
      existsSync: file => file.endsWith('policy.json'),
      readFileSync(file) {
        if (file.endsWith('policy.json')) return '{"schema":1,"policy":"unsigned"}';
        if (preference instanceof Error) throw preference;
        if (preference === null) throw Object.assign(new Error('missing'), { code: 'ENOENT' });
        return preference;
      },
      writeFileSync: (_, value) => { result.saved = value; },
    },
    path, allowProfileChoice: canChooseProfile(env),
    installedServiceReady: async () => {
      result.probes++;
      if (ready instanceof Error) throw ready;
      return ready;
    },
    dialog: { showMessageBox: async () => {}, showErrorBox: assert.fail },
    Menu: { buildFromTemplate: value => value, setApplicationMenu: value => { menu = value; } },
    targetFor: () => true, MARKER: 'policy.json', quitting: false,
    createUnsignedUpdates: () => ({ check: () => { result.checks++; } }),
    setInterval: () => ({ unref() {} }),
    markWindowsInstaller() {},
  };
  const vm = require('node:vm');
  vm.createContext(context);
  vm.runInContext(selection + menuAndUpdates, context);
  await context.selectInstalledService();
  context.buildApplicationMenu();
  context.startPackagedUpdates();
  result.external = context.usesExternalBackend();
  result.item = menu.flatMap(m => m.submenu || []).find(i => i.type === 'checkbox');
  return result;
}

test('discovery preserves packaged updates while explicit external mode skips them', async () => {
  const env = {};
  const discovered = await launch(null, true, env);
  assert.equal(discovered.external, true);
  assert.equal(discovered.item.checked, true);
  assert.equal(discovered.checks, 1);
  assert.deepEqual(env, {});
  const explicit = await launch('1', true, { LEO_EXTERNAL_API: '1' });
  assert.equal(explicit.external, true);
  assert.equal(explicit.probes, 0);
  assert.equal(explicit.checks, 0);
  assert.equal(explicit.item.enabled, false);
});

test('saved opt-in can be unchecked even after a failed probe', async () => {
  for (const failure of [false, new Error('offline')]) {
    const result = await launch('1', failure);
    assert.equal(result.external, false);
    assert.equal(result.item.checked, true);
    result.item.checked = false;
    await result.item.click(result.item);
    assert.equal(result.saved, '0');
    assert.equal(result.probes, 1);
  }
});

test('invalid or unreadable preferences and opt-out start bundled without probing', async () => {
  for (const pref of ['0', '', 'invalid', new Error('permission denied')]) {
    const result = await launch(pref, true);
    assert.equal(result.item.checked, false);
    assert.equal(result.external, false);
    assert.equal(result.probes, 0);
    assert.equal(result.checks, 1);
  }
  assert.equal((await launch(null, false)).item.checked, false);
  assert.equal((await launch('1\n', true)).external, true);
});

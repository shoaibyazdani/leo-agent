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
  assert.equal(await check({ ...health, db: db + '.other' }), false);
  assert.equal(await check({ status: 'ok', version: '1' }), false);
  assert.equal(await check(health, 401), false);
  assert.equal(await check(health, 200, 'unrelated'), false);
  assert.equal(await installedServiceReady(home, async () => ({ ok: false })), false);
});

test('desktop startup honors the saved opt-out and reuses the running service by default', async () => {
  const main = fs.readFileSync(path.join(__dirname, '../main.js'), 'utf8');
  const selection = main.slice(main.indexOf('function profileFile()'), main.indexOf('async function chooseInstalledService'));
  for (const preference of [null, '0', '1']) {
    const context = {
      process: { env: {} },
      app: { getPath: () => '/example' },
      fs: { existsSync: () => preference !== null, readFileSync: () => preference },
      path,
      allowProfileChoice: true,
      installedServiceReady: async () => true,
    };
    await require('node:vm').runInNewContext(selection + '\nselectInstalledService()', context);
    assert.equal(context.process.env.LEO_EXTERNAL_API, preference === '0' ? undefined : '1');
  }
});

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const {
  healthResult,
  looksLikeLeoHealth,
  classifyHealth,
  classifyAuth,
  readinessVerdict,
} = require('../lib/health');

const LEO_HEALTH = JSON.stringify({ status: 'ok', version: '0.1.0', db: '/tmp/leo.db', providers: {} });

test('looksLikeLeoHealth requires status plus an identity field', () => {
  assert.equal(looksLikeLeoHealth({ status: 'ok', version: '0.1.0' }), true);
  assert.equal(looksLikeLeoHealth({ status: 'ok', db: '/tmp/leo.db' }), true);
  assert.equal(looksLikeLeoHealth({ status: 'ok', providers: {} }), true);
  assert.equal(looksLikeLeoHealth({ status: 'ok' }), false);
  assert.equal(looksLikeLeoHealth({ version: '0.1.0' }), false);
  assert.equal(looksLikeLeoHealth(null), false);
  assert.equal(looksLikeLeoHealth([]), false);
  assert.equal(looksLikeLeoHealth('ok'), false);
});

test('classifyHealth accepts a real LEO health payload', () => {
  const result = classifyHealth(200, LEO_HEALTH);
  assert.equal(result.mode, 'online');
  assert.equal(result.ok, true);
  assert.equal(result.identity, 'leo');
  assert.equal(result.version, '0.1.0');
});

test('classifyHealth reports initialization as starting', () => {
  const result = classifyHealth(200, JSON.stringify({ status: 'not-initialized', version: '0.1.0' }));
  assert.equal(result.mode, 'starting');
  assert.equal(result.identity, 'leo');
});

test('classifyHealth marks an unrelated service as foreign, never online', () => {
  const bare = classifyHealth(200, JSON.stringify({ status: 'ok' }));
  assert.equal(bare.mode, 'offline');
  assert.equal(bare.identity, 'foreign');
  const other = classifyHealth(200, JSON.stringify({ hello: 'world' }));
  assert.equal(other.mode, 'offline');
  assert.equal(other.identity, 'foreign');
  const html = classifyHealth(200, '<html>not leo</html>');
  assert.equal(html.mode, 'offline');
  assert.equal(html.identity, 'foreign');
});

test('classifyHealth degrades on HTTP errors and odd LEO status', () => {
  assert.equal(classifyHealth(500, '').mode, 'degraded');
  assert.equal(classifyHealth(404, 'nope').mode, 'degraded');
  const odd = classifyHealth(200, JSON.stringify({ status: 'maintenance', version: '0.1.0' }));
  assert.equal(odd.mode, 'degraded');
  assert.equal(odd.identity, 'leo');
});

test('classifyAuth treats 200 and 404 as accepted, 401/403 as rejected', () => {
  assert.equal(classifyAuth(200).ok, true);
  assert.equal(classifyAuth(204).ok, true);
  assert.equal(classifyAuth(404).ok, true, 'auth middleware runs before routing');
  assert.equal(classifyAuth(401).ok, false);
  assert.equal(classifyAuth(403).ok, false);
  assert.equal(classifyAuth(500).ok, false);
  assert.equal(classifyAuth(null).ok, false);
});

test('readinessVerdict requires LEO identity and token acceptance', () => {
  const online = classifyHealth(200, LEO_HEALTH);
  assert.equal(readinessVerdict({ health: online, auth: { ok: true } }).ready, true);
  const rejected = readinessVerdict({ health: online, auth: { ok: false, reason: 'backend rejected the launch token' } });
  assert.equal(rejected.ready, false);
  assert.equal(rejected.mode, 'degraded');
  assert.match(rejected.reason, /token/);
  const starting = readinessVerdict({ health: classifyHealth(200, JSON.stringify({ status: 'not-initialized', version: '1' })) });
  assert.equal(starting.ready, false);
  assert.equal(starting.mode, 'starting');
  assert.equal(readinessVerdict().ready, false);
});

test('healthResult never marks non-online modes healthy', () => {
  for (const mode of ['starting', 'offline', 'degraded']) {
    const result = healthResult(mode);
    assert.equal(result.ok, false);
    assert.equal(result.healthy, false);
  }
});

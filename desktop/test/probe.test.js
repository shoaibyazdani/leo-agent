'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');

const { probeHealth, probeAuth, probeReadiness, probeRoute } = require('../lib/probe');

const TOKEN = 'test-token-1234567890';

async function startServer() {
  let mode = 'leo';
  const server = http.createServer((req, res) => {
    if (req.url === '/health') {
      if (mode === 'foreign') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ status: 'ok' }));
        return;
      }
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({
        status: mode === 'not-init' ? 'not-initialized' : 'ok',
        version: '0.1.0',
        db: '/tmp/leo.db',
        providers: {},
      }));
      return;
    }
    if (req.url === '/desktop') {
      if ((req.headers.authorization || '') !== `Bearer ${TOKEN}`) {
        res.writeHead(401, { 'content-type': 'application/json' });
        res.end('{"detail":"unauthorized"}');
        return;
      }
      res.writeHead(200, { 'content-type': 'text/html' });
      res.end('<!doctype html>');
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  return {
    origin: `http://127.0.0.1:${server.address().port}`,
    setMode(next) { mode = next; },
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

test('probeHealth classifies LEO, starting and foreign answers', async () => {
  const srv = await startServer();
  try {
    const online = await probeHealth({ origin: srv.origin, token: TOKEN });
    assert.equal(online.mode, 'online');
    assert.equal(online.identity, 'leo');

    srv.setMode('not-init');
    assert.equal((await probeHealth({ origin: srv.origin })).mode, 'starting');

    srv.setMode('foreign');
    const foreign = await probeHealth({ origin: srv.origin });
    assert.equal(foreign.mode, 'offline');
    assert.equal(foreign.identity, 'foreign');
  } finally {
    await srv.close();
  }
});

test('probeHealth reports offline when nothing listens', async () => {
  const srv = await startServer();
  const origin = srv.origin;
  await srv.close();
  const result = await probeHealth({ origin, timeoutMs: 300 });
  assert.equal(result.mode, 'offline');
});

test('probeAuth requires the launch token', async () => {
  const srv = await startServer();
  try {
    assert.equal((await probeAuth({ origin: srv.origin, token: TOKEN })).ok, true);
    const rejected = await probeAuth({ origin: srv.origin, token: 'wrong-token' });
    assert.equal(rejected.ok, false);
    assert.match(rejected.reason, /token/);
  } finally {
    await srv.close();
  }
});

test('probeReadiness needs both identity and token', async () => {
  const srv = await startServer();
  try {
    const ready = await probeReadiness({ origin: srv.origin, token: TOKEN });
    assert.equal(ready.ready, true);
    const wrong = await probeReadiness({ origin: srv.origin, token: 'wrong-token' });
    assert.equal(wrong.ready, false);
    assert.equal(wrong.mode, 'degraded');
    srv.setMode('foreign');
    const foreign = await probeReadiness({ origin: srv.origin, token: TOKEN });
    assert.equal(foreign.ready, false);
    assert.match(foreign.reason, /not the LEO backend/);
  } finally {
    await srv.close();
  }
});

test('probeRoute distinguishes an existing route from a 404', async () => {
  const srv = await startServer();
  try {
    assert.equal(await probeRoute(`${srv.origin}/desktop`, { token: TOKEN }), true);
    assert.equal(await probeRoute(`${srv.origin}/missing`, { token: TOKEN }), false);
  } finally {
    await srv.close();
  }
});

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const net = require('node:net');

const { isPortFree, freePort, choosePort, portFromUrl } = require('../lib/ports');

function occupy() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once('error', reject);
    server.listen({ port: 0, host: '127.0.0.1' }, () => resolve(server));
  });
}

test('isPortFree is true for a free port and false while occupied', async () => {
  const server = await occupy();
  const port = server.address().port;
  try {
    assert.equal(await isPortFree(port), false);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
  assert.equal(await isPortFree(port), true);
});

test('isPortFree rejects invalid ports without listening', async () => {
  assert.equal(await isPortFree(0), false);
  assert.equal(await isPortFree(-1), false);
  assert.equal(await isPortFree(70000), false);
});

test('freePort returns a usable loopback port', async () => {
  const port = await freePort();
  assert.ok(Number.isInteger(port) && port > 0);
  assert.equal(await isPortFree(port), true);
});

test('choosePort keeps a free preferred port', async () => {
  const preferred = await freePort();
  assert.equal(await choosePort({ preferred }), preferred);
});

test('choosePort falls back when the preferred port is busy', async () => {
  const server = await occupy();
  const busy = server.address().port;
  try {
    const chosen = await choosePort({ preferred: busy });
    assert.notEqual(chosen, busy);
    assert.ok(chosen > 0);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test('portFromUrl parses explicit ports only', () => {
  assert.equal(portFromUrl('http://127.0.0.1:8765'), 8765);
  assert.equal(portFromUrl('http://127.0.0.1:9999/desktop'), 9999);
  assert.equal(portFromUrl('http://127.0.0.1'), null);
  assert.equal(portFromUrl('not a url'), null);
});

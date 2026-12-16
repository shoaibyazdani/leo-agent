// Loopback port selection for the managed backend.
//
// The shell prefers a known port (8765 by default) so the local URL is stable
// between launches, but a busy or squatted port is never fatal: it falls back
// to an ephemeral free loopback port and the supervisor retries if the child
// still cannot bind.
'use strict';

const net = require('node:net');

const LOOPBACK_HOST = '127.0.0.1';

/**
 * True when `port` can be bound on `host` right now.
 * Any listen error (in use, permission denied, unsupported address) means the
 * port is not usable, so it is reported as not free.
 * @param {number} port
 * @param {{host?: string, netModule?: typeof net}} [options]
 * @returns {Promise<boolean>}
 */
function isPortFree(port, { host = LOOPBACK_HOST, netModule = net } = {}) {
  if (!Number.isInteger(port) || port <= 0 || port > 65535) return Promise.resolve(false);
  return new Promise((resolve) => {
    const server = netModule.createServer();
    server.unref();
    server.once('error', () => resolve(false));
    server.listen({ port, host, exclusive: true }, () => {
      server.close(() => resolve(true));
    });
  });
}

/**
 * Ask the OS for an unused loopback port.
 * @param {{host?: string, netModule?: typeof net}} [options]
 * @returns {Promise<number>}
 */
function freePort({ host = LOOPBACK_HOST, netModule = net } = {}) {
  return new Promise((resolve, reject) => {
    const server = netModule.createServer();
    server.unref();
    server.once('error', reject);
    server.listen({ port: 0, host, exclusive: true }, () => {
      const address = server.address();
      const port = address && typeof address === 'object' ? address.port : null;
      server.close(() => {
        if (Number.isInteger(port) && port > 0) resolve(port);
        else reject(new Error('could not determine the assigned port'));
      });
    });
  });
}

/**
 * Prefer `preferred` when it is free, otherwise take an ephemeral port.
 * @param {{preferred?: number|null, host?: string, netModule?: typeof net}} [options]
 * @returns {Promise<number>}
 */
async function choosePort({ preferred = null, host = LOOPBACK_HOST, netModule = net } = {}) {
  if (Number.isInteger(preferred) && preferred > 0 && preferred <= 65535) {
    if (await isPortFree(preferred, { host, netModule })) return preferred;
  }
  return freePort({ host, netModule });
}

/**
 * Extract the explicit port from a URL, if any.
 * @param {string} value
 * @returns {number|null}
 */
function portFromUrl(value) {
  try {
    const parsed = new URL(String(value));
    const port = Number(parsed.port);
    return Number.isInteger(port) && port > 0 ? port : null;
  } catch {
    return null;
  }
}

module.exports = { LOOPBACK_HOST, isPortFree, freePort, choosePort, portFromUrl };

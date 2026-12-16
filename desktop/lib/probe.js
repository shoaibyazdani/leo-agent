// HTTP probes against the local LEO backend.
//
// Everything here is main-process only. Responses are read with a hard size
// cap and reduced to the classification fields from ./health before anything
// is forwarded; raw bodies and error strings never leave the shell.
'use strict';

const http = require('node:http');
const https = require('node:https');

const { classifyAuth, classifyHealth, healthResult, readinessVerdict } = require('./health');

const DEFAULT_TIMEOUT_MS = 1500;
const MAX_BODY_BYTES = 64 * 1024;

/**
 * Minimal request helper with a timeout and a capped body.
 * @param {string} url
 * @param {{method?: string, headers?: Record<string,string>, timeoutMs?: number, maxBody?: number}} [options]
 * @returns {Promise<{ok: boolean, statusCode: number|null, body: string, error: string|null}>}
 */
function request(url, { method = 'GET', headers = {}, timeoutMs = DEFAULT_TIMEOUT_MS, maxBody = MAX_BODY_BYTES } = {}) {
  return new Promise((resolve) => {
    let target;
    try { target = new URL(url); } catch {
      resolve({ ok: false, statusCode: null, body: '', error: 'invalid URL' });
      return;
    }
    const transport = target.protocol === 'https:' ? https : http;
    const req = transport.request(target, { method, headers }, (response) => {
      let body = '';
      response.setEncoding('utf8');
      response.on('data', (chunk) => { if (body.length < maxBody) body += chunk; });
      response.on('error', (err) => {
        resolve({ ok: false, statusCode: response.statusCode || null, body, error: err && err.message ? err.message : 'response failed' });
      });
      response.on('end', () => {
        resolve({ ok: true, statusCode: response.statusCode || null, body, error: null });
      });
    });
    req.setTimeout(timeoutMs, () => req.destroy(new Error('request timed out')));
    req.on('error', (err) => {
      resolve({ ok: false, statusCode: null, body: '', error: err && err.message ? err.message : 'request failed' });
    });
    req.end();
  });
}

/** @param {string} token */
function bearer(token) {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/**
 * Identity probe: GET /health (unauthenticated in the backend by design, so
 * the payload itself must prove this is LEO).
 * @param {{origin: string, token?: string, timeoutMs?: number, requestFn?: typeof request}} options
 * @returns {Promise<import('./health').HealthResult>}
 */
async function probeHealth({ origin, token = '', timeoutMs = DEFAULT_TIMEOUT_MS, requestFn = request }) {
  let base;
  try { base = new URL('/health', origin); } catch {
    return healthResult('offline', null, 'invalid backend URL');
  }
  const res = await requestFn(base.href, { headers: bearer(token), timeoutMs });
  if (res.statusCode == null) return healthResult('offline', null, res.error || 'health check failed');
  return classifyHealth(res.statusCode, res.body);
}

/**
 * Auth probe: HEAD /desktop with the launch token. 401/403 means the backend
 * on this port does not accept our token (wrong child, stale process or an
 * unrelated service).
 * @param {{origin: string, token?: string, timeoutMs?: number, requestFn?: typeof request}} options
 * @returns {Promise<{ok: boolean, statusCode: number|null, reason: string|null}>}
 */
async function probeAuth({ origin, token = '', timeoutMs = DEFAULT_TIMEOUT_MS, requestFn = request }) {
  let base;
  try { base = new URL('/desktop', origin); } catch {
    return { ok: false, statusCode: null, reason: 'invalid backend URL' };
  }
  const res = await requestFn(base.href, { method: 'HEAD', headers: bearer(token), timeoutMs });
  if (res.statusCode == null) return { ok: false, statusCode: null, reason: res.error || 'auth probe failed' };
  return classifyAuth(res.statusCode);
}

/**
 * Readiness = LEO identity on /health + token accepted on an authenticated route.
 * @param {{origin: string, token?: string, timeoutMs?: number, requestFn?: typeof request}} options
 * @returns {Promise<{ready: boolean, mode: string, reason: string|null, version: string|null, status: string|null}>}
 */
async function probeReadiness(options) {
  const health = await probeHealth(options);
  if (health.mode !== 'online') return readinessVerdict({ health });
  const auth = await probeAuth(options);
  return readinessVerdict({ health, auth });
}

/**
 * True when `url` answers with a non-error status (HEAD, short timeout).
 * Used to decide between the React shell (/desktop) and the legacy dashboard.
 * @param {string} url
 * @param {{token?: string, timeoutMs?: number, requestFn?: typeof request}} [options]
 * @returns {Promise<boolean>}
 */
async function probeRoute(url, { token = '', timeoutMs = DEFAULT_TIMEOUT_MS, requestFn = request } = {}) {
  const res = await requestFn(url, { method: 'HEAD', headers: bearer(token), timeoutMs });
  return res.statusCode != null && res.statusCode >= 200 && res.statusCode < 400;
}

module.exports = { DEFAULT_TIMEOUT_MS, request, probeHealth, probeAuth, probeReadiness, probeRoute };

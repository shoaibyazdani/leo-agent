// Health and readiness classification.
//
// Two separate questions are answered here:
//   1. Is the process answering on the port actually the LEO backend?
//      (an unrelated local service must never be mistaken for ours)
//   2. Did it accept the per-launch bearer token?
// Readiness requires both. Raw response bodies stay in the main process.
'use strict';

/** @typedef {'starting'|'online'|'offline'|'degraded'} ShellMode */
/**
 * @typedef {Object} HealthResult
 * @property {boolean} ok
 * @property {ShellMode} mode
 * @property {boolean} healthy
 * @property {number|null} httpStatus
 * @property {string|null} version
 * @property {string|null} status
 * @property {string|null} reason
 * @property {string|null} checkedAt
 * @property {'leo'|'foreign'|'unknown'} identity
 */

/**
 * @param {ShellMode} mode
 * @param {number|null} [httpStatus]
 * @param {string|null} [reason]
 * @param {{version?: string|null, status?: string|null, identity?: 'leo'|'foreign'|'unknown', checkedAt?: string}} [extra]
 * @returns {HealthResult}
 */
function healthResult(mode, httpStatus = null, reason = null, extra = {}) {
  return {
    ok: mode === 'online',
    mode,
    healthy: mode === 'online',
    httpStatus,
    version: typeof extra.version === 'string' ? extra.version : null,
    status: typeof extra.status === 'string' ? extra.status : null,
    reason: reason ? String(reason) : null,
    checkedAt: extra.checkedAt || new Date().toISOString(),
    identity: extra.identity || 'unknown',
  };
}

/**
 * The real /health payload carries `status` plus LEO identity fields
 * (`version`, `db`, `providers`, ...). A bare `{status: "ok"}` from some other
 * local service is not enough.
 * @param {unknown} payload
 * @returns {boolean}
 */
function looksLikeLeoHealth(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return false;
  const hasStatus = typeof payload.status === 'string' && payload.status.length > 0;
  const hasIdentity = typeof payload.version === 'string'
    || typeof payload.db === 'string'
    || (payload.providers != null && typeof payload.providers === 'object');
  return hasStatus && hasIdentity;
}

/**
 * Classify a GET /health response.
 * @param {number|null} statusCode
 * @param {string} body
 * @returns {HealthResult}
 */
function classifyHealth(statusCode, body) {
  if (statusCode !== 200) {
    return healthResult('degraded', statusCode, `health endpoint returned HTTP ${statusCode}`);
  }
  let payload;
  try {
    payload = JSON.parse(String(body || ''));
  } catch {
    return healthResult('offline', statusCode, 'not the LEO backend: /health returned invalid JSON', { identity: 'foreign' });
  }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return healthResult('offline', statusCode, 'not the LEO backend: /health returned an empty response', { identity: 'foreign' });
  }
  const status = typeof payload.status === 'string' ? payload.status : '';
  const version = typeof payload.version === 'string' ? payload.version : null;
  if (!looksLikeLeoHealth(payload)) {
    return healthResult(
      'offline',
      statusCode,
      'not the LEO backend: /health payload did not match LEO',
      { status, version, identity: 'foreign' },
    );
  }
  if (status === 'ok') {
    return healthResult('online', statusCode, null, { status, version, identity: 'leo' });
  }
  if (status === 'not-initialized') {
    return healthResult('starting', statusCode, 'backend is still initializing', { status, version, identity: 'leo' });
  }
  return healthResult('degraded', statusCode, `backend reported status ${status || 'unknown'}`, { status, version, identity: 'leo' });
}

/**
 * Classify an authenticated HEAD /desktop probe.
 * 200 is the normal answer; 404 is acceptable (older install without the
 * renderer route) because the auth middleware runs first either way.
 * 401/403 mean the launch token was rejected.
 * @param {number|null} statusCode
 * @returns {{ok: boolean, statusCode: number|null, reason: string|null}}
 */
function classifyAuth(statusCode) {
  if (statusCode === 200 || statusCode === 204) return { ok: true, statusCode, reason: null };
  if (statusCode === 404) return { ok: true, statusCode, reason: null };
  if (statusCode === 401 || statusCode === 403) {
    return { ok: false, statusCode, reason: 'backend rejected the launch token' };
  }
  return { ok: false, statusCode, reason: `auth probe returned HTTP ${statusCode == null ? 'none' : statusCode}` };
}

/**
 * Combine the identity probe and the auth probe.
 * @param {{health?: HealthResult|null, auth?: {ok: boolean, reason: string|null}|null}} probes
 * @returns {{ready: boolean, mode: ShellMode, reason: string|null, version: string|null, status: string|null}}
 */
function readinessVerdict({ health = null, auth = null } = {}) {
  if (!health || health.mode !== 'online') {
    return {
      ready: false,
      mode: health ? health.mode : 'offline',
      reason: health ? health.reason : 'backend has not been probed',
      version: health ? health.version : null,
      status: health ? health.status : null,
    };
  }
  if (!auth || !auth.ok) {
    return {
      ready: false,
      mode: 'degraded',
      reason: auth ? auth.reason : 'backend token was not verified',
      version: health.version,
      status: health.status,
    };
  }
  return { ready: true, mode: 'online', reason: null, version: health.version, status: health.status };
}

module.exports = { healthResult, looksLikeLeoHealth, classifyHealth, classifyAuth, readinessVerdict };

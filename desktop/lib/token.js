// Per-launch API credential helpers.
//
// The desktop shell generates its own bearer token for every managed backend
// launch and hands it to the child through LEO_API_TOKEN. The token lives in
// the main process only: it is never written to disk, never bridged to the
// renderer and never included in logs (log lines pass through redactSecrets).
'use strict';

const crypto = require('node:crypto');

const TOKEN_BYTES = 32; // 64 hex characters, well above the backend's 16 char minimum
const REDACTED = '[redacted]';

/**
 * Generate a URL-safe bearer token.
 * @param {(size: number) => Buffer} [randomBytes]
 * @param {number} [bytes]
 * @returns {string}
 */
function generateToken(randomBytes = crypto.randomBytes, bytes = TOKEN_BYTES) {
  const raw = randomBytes(bytes);
  if (!Buffer.isBuffer(raw) || raw.length !== bytes) {
    throw new TypeError('randomBytes returned an unexpected value');
  }
  return raw.toString('hex');
}

/**
 * Replace every occurrence of each secret with a fixed marker.
 * Empty secrets are ignored so they cannot match everywhere.
 * @param {unknown} text
 * @param {Array<string|null|undefined>} [secrets]
 * @returns {string}
 */
function redactSecrets(text, secrets = []) {
  let out = String(text == null ? '' : text);
  for (const secret of secrets) {
    const value = String(secret == null ? '' : secret);
    if (!value) continue;
    out = out.split(value).join(REDACTED);
  }
  return out;
}

module.exports = { TOKEN_BYTES, REDACTED, generateToken, redactSecrets };

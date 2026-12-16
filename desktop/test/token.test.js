'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const { TOKEN_BYTES, REDACTED, generateToken, redactSecrets } = require('../lib/token');

test('generateToken returns hex of the requested length', () => {
  const token = generateToken((size) => Buffer.alloc(size, 0xab));
  assert.equal(token.length, TOKEN_BYTES * 2);
  assert.match(token, /^[0-9a-f]+$/);
  assert.equal(token, 'ab'.repeat(TOKEN_BYTES));
});

test('generateToken rejects a broken random source', () => {
  assert.throws(() => generateToken(() => 'not-a-buffer'), TypeError);
  assert.throws(() => generateToken(() => Buffer.alloc(1)), TypeError);
});

test('two generated tokens differ', () => {
  assert.notEqual(generateToken(), generateToken());
});

test('redactSecrets replaces every occurrence of every secret', () => {
  const text = 'token=abc123 and again abc123, other=def456';
  assert.equal(
    redactSecrets(text, ['abc123', 'def456']),
    `token=${REDACTED} and again ${REDACTED}, other=${REDACTED}`,
  );
});

test('redactSecrets ignores empty secrets and handles null', () => {
  assert.equal(redactSecrets('hello', ['', null, undefined]), 'hello');
  assert.equal(redactSecrets(null, ['x']), '');
  assert.equal(redactSecrets('a secret b', ['secret']), `a ${REDACTED} b`);
});

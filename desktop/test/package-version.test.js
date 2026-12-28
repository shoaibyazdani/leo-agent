'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const pkg = require('../package.json');
const lock = require('../package-lock.json');

test('package-lock.json root version matches package.json', () => {
  assert.equal(lock.version, pkg.version);
});

test('package-lock.json root package version matches package.json', () => {
  assert.equal(lock.packages[''].version, pkg.version);
});

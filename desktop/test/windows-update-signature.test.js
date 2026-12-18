'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { verifyWindowsUpdate } = require('../lib/windows-update-signature');

test('Windows update signature checks fail closed and require the exact publisher', async () => {
  const old = process.env.SystemRoot;
  process.env.SystemRoot = 'C:\\Windows';
  try {
    const file = "C:\\LEO User's Data\\update.exe";
    const run = ({ status, subject = 'CN=Publisher, O=Org', name = 'Publisher' }) =>
      async (_command, args, options) => {
        assert.ok(args.includes('-EncodedCommand'));
        assert.equal(options.env.LEO_UPDATE_FILE, file);
        assert.ok(!args.includes(file));
        return { stdout: JSON.stringify({ status, subject, name }), stderr: '' };
      };
    assert.ok(await verifyWindowsUpdate(['Publisher'], file, run({ status: 0 })));
    assert.ok(await verifyWindowsUpdate(['CN=Publisher, O=Org'], file, run({ status: 0, subject: 'CN=Publisher, O=Other Org' })));
    assert.equal(await verifyWindowsUpdate(['CN=Publisher, O=Org'], file, run({ status: 0 })), null);
    assert.ok(await verifyWindowsUpdate(['Publish'], file, run({ status: 0 })));
    assert.ok(await verifyWindowsUpdate(['CN=Publisher, O=Org'], file, run({ status: 2 })));
    assert.ok(await verifyWindowsUpdate([], file, run({ status: 0 })));
    assert.ok(await verifyWindowsUpdate(['Publisher'], file, async () => { throw new Error('unavailable'); }));
  } finally {
    if (old === undefined) delete process.env.SystemRoot;
    else process.env.SystemRoot = old;
  }
});

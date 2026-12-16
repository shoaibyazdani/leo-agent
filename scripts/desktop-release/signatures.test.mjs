import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';

import {
  parseCodesignDV,
  checkMacSigning,
  parseAuthenticode,
  checkWindowsSignatures,
  windowsVerifyTargets,
  writeReport,
} from './verify-signatures.mjs';
import { assemble, sha256File, TARGETS } from './assemble-release.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '..', '..');

const VALID_DV = `Executable=/Applications/LEO.app/Contents/MacOS/LEO Agent
Identifier=com.leo.desktop
Format=app bundle with Mach-O thin (arm64)
CodeDirectory v=20400 size=1024 flags=0x10000(runtime) hashes=2+7 location=embedded
Authority=Developer ID Application: LEO Contributors (ABCDE12345)
Authority=Developer ID Certification Authority
Authority=Apple Root CA
Timestamp=Dec 16, 2026 at 10:00:00
TeamIdentifier=ABCDE12345
Runtime Version=15.0.0
`;

function macSnapshot(overrides = {}) {
  return {
    app: {
      verifyStatus: 0,
      verifyOutput: 'valid on disk',
      dvOutput: VALID_DV,
      spctlStatus: 0,
      spctlOutput: 'accepted',
      staplerStatus: 0,
      staplerOutput: 'The validate action worked!',
      ...(overrides.app || {}),
    },
    nested: {
      verifyStatus: 0,
      verifyOutput: 'valid on disk',
      dvOutput: VALID_DV,
      ...(overrides.nested || {}),
    },
    dmg: {
      staplerStatus: 0,
      staplerOutput: 'The validate action worked!',
      spctlStatus: 0,
      spctlOutput: 'accepted',
      hdiutilStatus: 0,
      hdiutilOutput: 'verified',
      ...(overrides.dmg || {}),
    },
  };
}

const macOpts = { publisher: 'Developer ID Application: LEO Contributors (ABCDE12345)', teamId: 'ABCDE12345' };

test('parseCodesignDV reads authority, team, runtime and ad-hoc state', () => {
  const parsed = parseCodesignDV(VALID_DV);
  assert.deepEqual(parsed.authorities, [
    'Developer ID Application: LEO Contributors (ABCDE12345)',
    'Developer ID Certification Authority',
    'Apple Root CA',
  ]);
  assert.equal(parsed.teamIdentifier, 'ABCDE12345');
  assert.equal(parsed.hardenedRuntime, true);
  assert.equal(parsed.adhoc, false);
});

test('valid macOS notarized snapshot passes all checks', () => {
  const checks = checkMacSigning(macSnapshot(), macOpts);
  assert.ok(checks.length >= 10);
  assert.deepEqual(checks.filter((c) => !c.ok), []);
});

test('macOS failure paths are rejected', () => {
  const cases = [
    ['ad-hoc signature', macSnapshot({ app: { dvOutput: VALID_DV.replace('Authority=Developer ID Application: LEO Contributors (ABCDE12345)', 'Signature=adhoc') } })],
    ['no hardened runtime', macSnapshot({ app: { dvOutput: VALID_DV.replace('flags=0x10000(runtime)', 'flags=0x10000') } })],
    ['wrong team', macSnapshot({ app: { dvOutput: VALID_DV.replace('TeamIdentifier=ABCDE12345', 'TeamIdentifier=ZZZZZ99999') } })],
    ['wrong publisher', macSnapshot({ app: { dvOutput: VALID_DV.replace('LEO Contributors', 'Someone Else') } })],
    ['nested backend unsigned', macSnapshot({ nested: { dvOutput: 'Signature=adhoc\n' } })],
    ['app not stapled', macSnapshot({ app: { staplerStatus: 65, staplerOutput: 'not stapled' } })],
    ['gatekeeper rejects app', macSnapshot({ app: { spctlStatus: 3, spctlOutput: 'rejected' } })],
    ['dmg not notarized', macSnapshot({ dmg: { staplerStatus: 65, staplerOutput: 'no ticket' } })],
    ['codesign verify fails', macSnapshot({ app: { verifyStatus: 1, verifyOutput: 'invalid' } })],
  ];
  for (const [name, snapshot] of cases) {
    const failed = checkMacSigning(snapshot, macOpts).filter((c) => !c.ok);
    assert.ok(failed.length > 0, `expected failure for: ${name}`);
  }
});

test('parseAuthenticode and Windows checks', () => {
  const valid = parseAuthenticode(JSON.stringify({
    Status: 'Valid', SignatureType: 'Authenticode', Subject: 'CN=LEO Contributors, O=LEO', HasTimeStamper: true,
  }));
  assert.equal(valid.status, 'Valid');
  assert.equal(valid.hasTimestamp, true);

  const goodEntry = { label: 'installer', json: JSON.stringify({
    Status: 'Valid', SignatureType: 'Authenticode', Subject: 'CN=LEO Contributors, O=LEO', HasTimeStamper: true,
  }) };
  assert.deepEqual(checkWindowsSignatures([goodEntry], { publisher: 'LEO Contributors' }).filter((c) => !c.ok), []);

  const badEntries = [
    [{ ...goodEntry, json: JSON.stringify({ Status: 'NotSigned', SignatureType: 'Authenticode', Subject: 'CN=LEO Contributors', HasTimeStamper: true }) }],
    [{ ...goodEntry, json: JSON.stringify({ Status: 'Valid', SignatureType: 'Authenticode', Subject: 'CN=LEO Contributors', HasTimeStamper: false }) }],
    [{ ...goodEntry, json: JSON.stringify({ Status: 'Valid', SignatureType: 'Authenticode', Subject: 'CN=Other', HasTimeStamper: true }) }],
  ];
  for (const entries of badEntries) {
    assert.ok(checkWindowsSignatures(entries, { publisher: 'LEO Contributors' }).some((c) => !c.ok));
  }
  assert.ok(checkWindowsSignatures([], { publisher: 'LEO Contributors' }).some((c) => !c.ok));
});

test('Windows verify targets only require the uninstaller under the installed directory', () => {
  const unpacked = windowsVerifyTargets({ unpackedDir: '/tmp/win-unpacked' });
  assert.ok(unpacked.some((t) => t.label === 'win-unpacked/LEO Agent.exe'));
  assert.ok(unpacked.some((t) => t.label === 'win-unpacked/resources/backend/leo-backend/leo-backend.exe'));
  assert.ok(!unpacked.some((t) => /uninstall/i.test(t.label)), 'win-unpacked has no NSIS uninstaller');

  const full = windowsVerifyTargets({
    artifact: '/tmp/setup.exe',
    unpackedDir: '/tmp/win-unpacked',
    installedDir: '/tmp/installed',
    uninstallerName: 'Uninstall LEO Agent.exe',
  });
  assert.ok(full.some((t) => t.label === 'setup.exe'));
  assert.ok(full.some((t) => t.label === 'installed/Uninstall LEO Agent.exe'));
  assert.equal(full.filter((t) => /uninstall/i.test(t.label)).length, 1);
});

function makeReleaseFixture(root, version = '9.9.9') {
  const input = path.join(root, 'release-in');
  const output = path.join(root, 'release-out');
  for (const target of TARGETS) {
    const dir = path.join(input, `signed-${target.name}`);
    fs.mkdirSync(dir, { recursive: true });
    const fileName = target.file(version);
    const artifact = path.join(dir, fileName);
    fs.writeFileSync(artifact, Buffer.from(`fake-${target.name}-installer-bytes`));
    const bytes = fs.statSync(artifact).size;
    const sha256 = sha256File(artifact);
    const name = target.platform === 'win' ? `${target.name}` : target.name;
    fs.writeFileSync(path.join(dir, `report-${target.platform}-${target.arch}.json`), JSON.stringify({
      ok: true,
      runner: 'test-runner',
      payload: { backendFiles: 1, backendBytes: 1 },
      artifacts: [{ name: fileName, bytes, sha256 }],
    }));
    fs.writeFileSync(path.join(dir, `signatures-${name}.json`), JSON.stringify({
      ok: true,
      artifact: { path: fileName, bytes, sha256 },
    }));
  }
  return { input, output };
}

test('assemble-release verifies reports and emits sums, inventory and notes', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-assemble-'));
  try {
    const { input, output } = makeReleaseFixture(root);
    const version = '9.9.9';
    const result = assemble({ input, output, version, tag: `v${version}`, commit: 'abc123', repoRoot });
    assert.equal(result.artifacts.length, 3);
    const sums = fs.readFileSync(path.join(output, 'SHA256SUMS'), 'utf8');
    for (const target of TARGETS) {
      const fileName = target.file(version);
      assert.match(sums, new RegExp(`${sha256File(path.join(output, fileName))}  ${fileName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`));
      assert.ok(fs.existsSync(path.join(output, fileName)));
    }
    const inventory = JSON.parse(fs.readFileSync(path.join(output, 'inventory.json'), 'utf8'));
    assert.equal(inventory.version, version);
    assert.equal(inventory.commit, 'abc123');
    assert.equal(inventory.artifacts.length, 3);
    assert.ok(inventory.artifacts.every((a) => a.verificationPass && a.signatureVerificationPass));
    const notes = fs.readFileSync(path.join(output, 'release-notes.md'), 'utf8');
    assert.match(notes, /abc123/);
    assert.match(notes, /LEO-Agent-9\.9\.9-win-x64-setup\.exe/);
    assert.ok(fs.existsSync(path.join(output, 'LICENSE')));
    assert.ok(fs.existsSync(path.join(output, 'THIRD_PARTY_NOTICES.md')));
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test('assemble-release fails on failed signature report, mismatched hash or missing artifact', () => {
  const cases = [
    ['failed signature verification', (input) => {
      const file = path.join(input, 'signed-mac-x64', 'signatures-mac-x64.json');
      const data = JSON.parse(fs.readFileSync(file, 'utf8'));
      data.ok = false;
      fs.writeFileSync(file, JSON.stringify(data));
    }],
    ['tampered artifact hash', (input) => {
      const file = path.join(input, 'signed-win-x64', 'report-win-x64.json');
      const data = JSON.parse(fs.readFileSync(file, 'utf8'));
      data.artifacts[0].sha256 = '0'.repeat(64);
      fs.writeFileSync(file, JSON.stringify(data));
    }],
    ['missing signature report', (input) => {
      fs.rmSync(path.join(input, 'signed-mac-arm64', 'signatures-mac-arm64.json'));
    }],
    ['missing artifact', (input) => {
      fs.rmSync(path.join(input, 'signed-win-x64', 'LEO-Agent-9.9.9-win-x64-setup.exe'));
    }],
  ];
  for (const [name, mutate] of cases) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-assemble-bad-'));
    try {
      const { input, output } = makeReleaseFixture(root);
      mutate(input);
      assert.throws(() => assemble({ input, output, version: '9.9.9', tag: 'v9.9.9', commit: 'abc123', repoRoot }), `expected failure: ${name}`);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  }
});

test('writeReport records failure checks and exits via report ok=false', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-sigreport-'));
  try {
    const artifact = path.join(dir, 'fake.dmg');
    fs.writeFileSync(artifact, 'x');
    const report = writeReport(dir, 'demo', 'mac', artifact, [{ name: 'check', ok: false, detail: 'nope' }]);
    assert.equal(report.ok, false);
    assert.ok(fs.existsSync(path.join(dir, 'signatures-demo.json')));
    assert.ok(fs.existsSync(path.join(dir, 'signatures-demo.md')));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

#!/usr/bin/env node
// Assemble the owner-reviewed draft release inputs from the three signed build
// artifacts: verify the exact files against their verification and signature
// reports, copy them into one directory, and emit SHA256SUMS, inventory.json
// and release-notes.md. Works on any OS (plain Node, no shell-specific tools).
//
//   node scripts/desktop-release/assemble-release.mjs \
//     --input release-in --output release-out \
//     --version 0.1.0 --tag v0.1.0 --commit <sha>
'use strict';

import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i].startsWith('--')) { out[argv[i].slice(2)] = argv[i + 1]; i += 1; }
  }
  return out;
}

export function sha256File(file) {
  const hash = createHash('sha256');
  hash.update(fs.readFileSync(file));
  return hash.digest('hex');
}

function walk(dir, out = [], budget = { n: 100000 }) {
  if (!fs.existsSync(dir) || budget.n <= 0) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (budget.n-- <= 0) break;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, out, budget);
    else if (entry.isFile()) out.push(full);
  }
  return out;
}

function readJson(file) {
  return JSON.parse(fs.readFileSync(file, 'utf8'));
}

export const TARGETS = [
  { platform: 'win', arch: 'x64', name: 'win-x64', file: (v) => `LEO-Agent-${v}-win-x64-setup.exe`, label: 'Windows x64 NSIS installer' },
  { platform: 'mac', arch: 'arm64', name: 'mac-arm64', file: (v) => `LEO-Agent-${v}-mac-arm64.dmg`, label: 'macOS Apple Silicon disk image' },
  { platform: 'mac', arch: 'x64', name: 'mac-x64', file: (v) => `LEO-Agent-${v}-mac-x64.dmg`, label: 'macOS Intel disk image' },
];

export function assemble({ input, output, version, tag, commit, repoRoot }) {
  if (!input || !output || !version || !tag || !commit) throw new Error('input, output, version, tag and commit are required');
  if (!fs.existsSync(input)) throw new Error(`input directory not found: ${input}`);
  fs.mkdirSync(output, { recursive: true });
  const allFiles = walk(input);
  const problems = [];
  const artifacts = [];

  for (const target of TARGETS) {
    const fileName = target.file(version);
    const matches = allFiles.filter((f) => path.basename(f) === fileName);
    if (matches.length === 0) { problems.push(`missing artifact ${fileName}`); continue; }
    if (matches.length > 1) { problems.push(`duplicate artifact ${fileName} in downloaded artifacts`); continue; }
    const source = matches[0];
    const bytes = fs.statSync(source).size;
    const sha256 = sha256File(source);

    const verifyFile = allFiles.find((f) => path.basename(f) === `report-${target.platform}-${target.arch}.json`);
    if (!verifyFile) problems.push(`missing verification report for ${fileName}`);
    let verify = null;
    if (verifyFile) {
      verify = readJson(verifyFile);
      if (!verify.ok) problems.push(`verification report for ${fileName} is not PASS`);
      const reported = (verify.artifacts || []).find((a) => a.name === fileName);
      if (!reported) problems.push(`verification report for ${fileName} does not list the artifact`);
      else if (reported.sha256 !== sha256 || reported.bytes !== bytes) problems.push(`artifact hash/size differs from verification report for ${fileName}`);
    }

    const signatureFile = allFiles.find((f) => path.basename(f) === `signatures-${target.name}.json`);
    if (!signatureFile) problems.push(`missing signature verification report for ${fileName}`);
    let signature = null;
    if (signatureFile) {
      signature = readJson(signatureFile);
      if (!signature.ok) problems.push(`signature verification for ${fileName} is not PASS`);
      if (!signature.artifact || signature.artifact.path !== fileName) problems.push(`signature report for ${fileName} names the wrong artifact`);
      else if (signature.artifact.sha256 !== sha256 || signature.artifact.bytes !== bytes) problems.push(`artifact hash/size differs from signature report for ${fileName}`);
    }

    artifacts.push({ ...target, fileName, source, bytes, sha256, verification: verify, signatureVerification: signature });
  }

  if (problems.length > 0) throw new Error(`release assembly failed:\n- ${problems.join('\n- ')}`);

  for (const artifact of artifacts) {
    fs.copyFileSync(artifact.source, path.join(output, artifact.fileName));
  }
  for (const extra of ['LICENSE', 'NOTICE', 'THIRD_PARTY_NOTICES.md']) {
    const file = path.join(repoRoot, extra);
    if (!fs.existsSync(file)) throw new Error(`license/notice file missing from repo: ${extra}`);
    fs.copyFileSync(file, path.join(output, extra));
  }

  const sums = artifacts
    .slice()
    .sort((a, b) => a.fileName.localeCompare(b.fileName))
    .map((a) => `${a.sha256}  ${a.fileName}`)
    .join('\n') + '\n';
  fs.writeFileSync(path.join(output, 'SHA256SUMS'), sums);

  const inventory = {
    product: 'leo-desktop',
    version,
    tag,
    commit,
    generatedAt: new Date().toISOString(),
    artifacts: artifacts.map((a) => ({
      platform: a.platform,
      arch: a.arch,
      label: a.label,
      file: a.fileName,
      bytes: a.bytes,
      sha256: a.sha256,
      verificationPass: Boolean(a.verification && a.verification.ok),
      signatureVerificationPass: Boolean(a.signatureVerification && a.signatureVerification.ok),
      payload: a.verification ? a.verification.payload : null,
      runner: a.verification ? a.verification.runner : null,
    })),
    licenses: ['LICENSE', 'NOTICE', 'THIRD_PARTY_NOTICES.md'],
    supported: [
      { platform: 'Windows', arch: 'x64', artifact: `LEO-Agent-${version}-win-x64-setup.exe`, support: 'First release; signed NSIS per-user installer' },
      { platform: 'macOS', arch: 'arm64', artifact: `LEO-Agent-${version}-mac-arm64.dmg`, support: 'First release; Developer ID signed and notarized DMG' },
      { platform: 'macOS', arch: 'x64', artifact: `LEO-Agent-${version}-mac-x64.dmg`, support: 'First release; Developer ID signed and notarized DMG' },
    ],
    dataPaths: [
      'macOS: ~/Library/Application Support/leo-desktop/leo-home',
      'Windows: %APPDATA%\\leo-desktop\\leo-home',
    ],
  };
  fs.writeFileSync(path.join(output, 'inventory.json'), JSON.stringify(inventory, null, 2));

  const rows = artifacts.map((a) => `| ${a.label} | \`${a.fileName}\` | ${(a.bytes / 1e6).toFixed(2)} MB | \`${a.sha256}\` |`).join('\n');
  const notes = `# LEO Agent ${version}

Built from commit \`${commit}\` (tag \`${tag}\`).

This is the first desktop release matrix: three installers built natively from one commit.

## Downloads

| Target | File | Size | SHA-256 |
|---|---|---|---|
${rows}

All installers are self-contained. No Python, Node.js, Git, or source checkout is required on the target machine.

## Verification

- Native build and artifact verification reports passed for all three targets (Windows x64, macOS arm64, macOS x64).
- Signature and notarization verification passed for the exact files above: Apple Developer ID Application, hardened runtime, notarization ticket stapled to the app and DMG, Gatekeeper accepted; Windows Authenticode with timestamp on installer, app executable, LEO backend executable and uninstaller.
- \`SHA256SUMS\` lists the released files. \`inventory.json\` carries build commit, platform matrix, payload inventory summary and data paths.

## User data and recovery

Data lives outside the install tree and survives upgrades, reinstalls and normal uninstall:

- macOS: \`~/Library/Application Support/leo-desktop/leo-home\`
- Windows: \`%APPDATA%\\leo-desktop\\leo-home\`

Uninstall removes the app by default and preserves data. To recover a database backup, restore a file from \`leo-home/backups/\` over \`leo-home/data/leo.db\` with the app closed. See \`docs/desktop-release/README.md\` for the verified upgrade/rollback path.

Draft release: review checksums, clean-machine evidence and platform notes before publishing.
`;
  fs.writeFileSync(path.join(output, 'release-notes.md'), notes);
  return { artifacts, inventory, notesPath: path.join(output, 'release-notes.md'), sumsPath: path.join(output, 'SHA256SUMS') };
}

const invokedDirectly = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (invokedDirectly) {
  try {
    const args = parseArgs(process.argv.slice(2));
    const result = assemble({
      input: args.input,
      output: args.output,
      version: args.version,
      tag: args.tag,
      commit: args.commit,
      repoRoot: args['repo-root'] || process.cwd(),
    });
    for (const a of result.artifacts) console.log(`${a.fileName} ${a.bytes} bytes sha256 ${a.sha256}`);
    console.log(`assembled ${result.artifacts.length} artifacts in ${args.output}`);
  } catch (err) {
    console.error(String(err && err.message ? err.message : err));
    process.exit(1);
  }
}

#!/usr/bin/env node
// Verify the signatures and notarization of a signed LEO desktop artifact and
// write a machine-readable signature report next to the verification report.
//
//   node scripts/desktop-release/verify-signatures.mjs \
//     --platform mac --artifact dist/LEO-Agent-0.1.0-mac-arm64.dmg \
//     --name mac-arm64 --publisher "Developer ID Application: Name (TEAMID)" \
//     --team-id TEAMID --report-dir dist
//
//   node scripts/desktop-release/verify-signatures.mjs \
//     --platform win --artifact dist/LEO-Agent-0.1.0-win-x64-setup.exe \
//     --name win-x64 --publisher "Publisher Name" \
//     --unpacked-dir dist/win-unpacked --installed-dir C:\temp\leo-install \
//     --report-dir dist
//
// macOS uses codesign, spctl, stapler and hdiutil. Windows uses PowerShell
// Get-AuthenticodeSignature. The check logic is exported as pure functions so
// failure paths can be unit-tested with fixtures without a signing identity.
// Exits non-zero if any required check fails.
'use strict';

import { createHash } from 'node:crypto';
import { execFileSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const key = argv[i];
    if (key.startsWith('--')) {
      const next = argv[i + 1];
      if (next === undefined || next.startsWith('--')) out[key.slice(2)] = true;
      else { out[key.slice(2)] = next; i += 1; }
    }
  }
  return out;
}

export function parseCodesignDV(output) {
  const text = String(output || '');
  const authorities = [];
  for (const line of text.split(/\r?\n/)) {
    const match = /^\s*Authority=(.*)$/.exec(line);
    if (match) authorities.push(match[1].trim());
  }
  const team = /^\s*TeamIdentifier=(.*)$/m.exec(text);
  const signature = /^\s*Signature=(.*)$/m.exec(text);
  // codesign -dv prints flags on the CodeDirectory line as flags=0x10000(runtime).
  const flagsMatch = /\bflags=(0x[0-9a-fA-F]+(?:\([^)]*\))?)/i.exec(text);
  const flagText = flagsMatch ? flagsMatch[0] : '';
  return {
    authorities,
    teamIdentifier: team ? team[1].trim() : '',
    signature: signature ? signature[1].trim() : '',
    flags: flagText,
    hardenedRuntime: /\(runtime\)/i.test(flagText),
    adhoc: /adhoc/i.test(text) || /Signature=adhoc/i.test(text),
  };
}

export function checkMacSigning(snapshot, { publisher = '', teamId = '' } = {}) {
  const checks = [];
  const check = (name, ok, detail = '') => checks.push({ name, ok: Boolean(ok), detail });
  const app = snapshot.app || {};
  const nested = snapshot.nested || {};
  const dmg = snapshot.dmg || {};

  check('app codesign verify --deep --strict', app.verifyStatus === 0,
    app.verifyOutput || `exit ${app.verifyStatus}`);
  const appDv = parseCodesignDV(app.dvOutput);
  check('app signed with Developer ID Application',
    appDv.authorities.some((a) => a.startsWith('Developer ID Application:')) && !appDv.adhoc,
    appDv.adhoc ? 'ad-hoc signature' : appDv.authorities.join(' > ') || 'no Authority lines');
  check('app hardened runtime enabled', appDv.hardenedRuntime, appDv.flags || 'runtime flag missing');
  if (publisher) {
    check('app publisher matches expected identity',
      appDv.authorities.some((a) => a.includes(publisher)),
      `expected "${publisher}", got "${appDv.authorities[0] || 'none'}"`);
  }
  if (teamId) {
    check('app TeamIdentifier matches expected team', appDv.teamIdentifier === teamId,
      `expected ${teamId}, got ${appDv.teamIdentifier || 'none'}`);
  }
  check('Gatekeeper accepts app (spctl assess execute)', app.spctlStatus === 0, app.spctlOutput || '');
  check('notarization ticket stapled to app', app.staplerStatus === 0, app.staplerOutput || '');

  check('nested backend executable verifies', nested.verifyStatus === 0,
    nested.verifyOutput || `exit ${nested.verifyStatus}`);
  const nestedDv = parseCodesignDV(nested.dvOutput);
  check('nested backend signed with Developer ID Application',
    nestedDv.authorities.some((a) => a.startsWith('Developer ID Application:')) && !nestedDv.adhoc,
    nestedDv.authorities.join(' > ') || 'ad-hoc or unsigned');
  if (teamId) {
    check('nested backend TeamIdentifier matches expected team',
      nestedDv.teamIdentifier === teamId, nestedDv.teamIdentifier || 'none');
  }

  check('notarization ticket stapled to DMG', dmg.staplerStatus === 0, dmg.staplerOutput || '');
  check('Gatekeeper assesses DMG (spctl open)', dmg.spctlStatus === 0, dmg.spctlOutput || '');
  check('hdiutil verifies DMG', dmg.hdiutilStatus === 0, dmg.hdiutilOutput || '');
  return checks;
}

export function parseAuthenticode(json) {
  const data = typeof json === 'string' ? JSON.parse(json) : (json || {});
  return {
    status: String(data.Status == null ? '' : data.Status),
    signatureType: String(data.SignatureType == null ? '' : data.SignatureType),
    subject: String(data.Subject == null ? '' : data.Subject),
    hasTimestamp: Boolean(data.HasTimeStamper),
  };
}

export function checkWindowsSignatures(entries, { publisher = '' } = {}) {
  const checks = [];
  const check = (name, ok, detail = '') => checks.push({ name, ok: Boolean(ok), detail });
  for (const entry of entries) {
    const sig = parseAuthenticode(entry.json);
    check(`${entry.label} Authenticode status Valid`, sig.status === 'Valid',
      `${sig.status || 'empty'} ${entry.error || ''}`.trim());
    check(`${entry.label} signature type Authenticode`, sig.signatureType === 'Authenticode',
      sig.signatureType || 'none');
    check(`${entry.label} timestamp present`, sig.hasTimestamp, 'TimeStamperCertificate missing');
    if (publisher) {
      check(`${entry.label} publisher matches`, sig.subject.includes(publisher),
        `expected "${publisher}", got "${sig.subject || 'none'}"`);
    }
  }
  if (entries.length === 0) check('at least one signed file checked', false, 'no files provided');
  return checks;
}

/**
 * Files required for Windows signature verification. The NSIS uninstaller is
 * generated at install time, so it only exists under installedDir (never in
 * electron-builder's win-unpacked output).
 */
export function windowsVerifyTargets({
  artifact,
  unpackedDir,
  installedDir,
  uninstallerName = 'Uninstall LEO Agent.exe',
} = {}) {
  const targets = [];
  if (artifact) targets.push({ path: path.resolve(artifact), label: path.basename(artifact) });
  if (unpackedDir) {
    const base = path.resolve(unpackedDir);
    targets.push({ path: path.join(base, 'LEO Agent.exe'), label: 'win-unpacked/LEO Agent.exe' });
    targets.push({
      path: path.join(base, 'resources', 'backend', 'leo-backend', 'leo-backend.exe'),
      label: 'win-unpacked/resources/backend/leo-backend/leo-backend.exe',
    });
  }
  if (installedDir) {
    const base = path.resolve(installedDir);
    targets.push({ path: path.join(base, 'LEO Agent.exe'), label: 'installed/LEO Agent.exe' });
    targets.push({
      path: path.join(base, 'resources', 'backend', 'leo-backend', 'leo-backend.exe'),
      label: 'installed/resources/backend/leo-backend/leo-backend.exe',
    });
    targets.push({ path: path.join(base, uninstallerName), label: `installed/${uninstallerName}` });
  }
  return targets;
}

function run(command, args, options = {}) {
  const result = spawnSync(command, args, { encoding: 'utf8', ...options });
  return {
    status: result.status == null ? 1 : result.status,
    output: `${result.stdout || ''}${result.stderr || ''}`.trim(),
  };
}

function sha256(file) {
  return createHash('sha256').update(fs.readFileSync(file)).digest('hex');
}

export function writeReport(reportDir, name, platform, artifact, checks, extra = {}) {
  const ok = checks.every((c) => c.ok);
  const report = {
    product: 'leo-desktop',
    platform,
    name,
    artifact: artifact ? { path: path.basename(artifact), bytes: fs.statSync(artifact).size, sha256: sha256(artifact) } : null,
    ok,
    checks,
    ...extra,
  };
  fs.mkdirSync(reportDir, { recursive: true });
  const stem = `signatures-${name}`;
  fs.writeFileSync(path.join(reportDir, `${stem}.json`), JSON.stringify(report, null, 2));
  const md = [
    `# LEO desktop signature verification: ${name}`,
    '',
    `- Platform: ${platform}`,
    `- Artifact: ${report.artifact ? `${report.artifact.path} (${(report.artifact.bytes / 1e6).toFixed(2)} MB, sha256 ${report.artifact.sha256})` : '(none)'}`,
    `- Result: ${ok ? 'PASS' : 'FAIL'}`,
    '',
    '| Check | Result | Detail |',
    '|---|---|---|',
    ...checks.map((c) => `| ${c.name} | ${c.ok ? 'pass' : 'FAIL'} | ${String(c.detail).replace(/\|/g, '\\|')} |`),
    '',
  ].join('\n');
  fs.writeFileSync(path.join(reportDir, `${stem}.md`), md);
  return report;
}

function verifyMac(args) {
  const dmgPath = args.artifact;
  if (!dmgPath || !fs.existsSync(dmgPath)) throw new Error(`artifact not found: ${dmgPath}`);
  const reportDir = args['report-dir'] || path.dirname(path.resolve(dmgPath));
  const mount = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-sig-'));
  try {
    execFileSync('hdiutil', ['attach', path.resolve(dmgPath), '-nobrowse', '-readonly', '-mountpoint', mount], { stdio: 'pipe' });
    const appDir = fs.readdirSync(mount).find((n) => n.endsWith('.app'));
    if (!appDir) throw new Error(`no .app in DMG mount: ${fs.readdirSync(mount).join(', ')}`);
    const appPath = path.join(mount, appDir);
    const nestedPath = path.join(appPath, 'Contents', 'Resources', 'backend', 'leo-backend', 'leo-backend');
    const verifyApp = run('codesign', ['--verify', '--deep', '--strict', '--verbose=2', appPath]);
    const dvApp = run('codesign', ['-dv', '--verbose=4', appPath]);
    const spctlApp = run('spctl', ['--assess', '--type', 'execute', '--verbose=4', appPath]);
    const staplerApp = run('xcrun', ['stapler', 'validate', appPath]);
    const verifyNested = run('codesign', ['--verify', '--strict', '--verbose=2', nestedPath]);
    const dvNested = run('codesign', ['-dv', '--verbose=4', nestedPath]);
    const staplerDmg = run('xcrun', ['stapler', 'validate', path.resolve(dmgPath)]);
    const spctlDmg = run('spctl', ['--assess', '--type', 'open', '--context', 'context:primary-signature', '--verbose=4', path.resolve(dmgPath)]);
    const hdiutil = run('hdiutil', ['verify', path.resolve(dmgPath)]);
    const snapshot = {
      app: { verifyStatus: verifyApp.status, verifyOutput: verifyApp.output, dvOutput: dvApp.output, spctlStatus: spctlApp.status, spctlOutput: spctlApp.output, staplerStatus: staplerApp.status, staplerOutput: staplerApp.output },
      nested: { verifyStatus: verifyNested.status, verifyOutput: verifyNested.output, dvOutput: dvNested.output },
      dmg: { staplerStatus: staplerDmg.status, staplerOutput: staplerDmg.output, spctlStatus: spctlDmg.status, spctlOutput: spctlDmg.output, hdiutilStatus: hdiutil.status, hdiutilOutput: hdiutil.output },
    };
    const checks = checkMacSigning(snapshot, { publisher: args.publisher || '', teamId: args['team-id'] || args.teamId || '' });
    return writeReport(reportDir, args.name || 'mac', 'mac', dmgPath, checks, { teamId: args['team-id'] || args.teamId || '', publisher: args.publisher || '' });
  } finally {
    try { execFileSync('hdiutil', ['detach', mount, '-force'], { stdio: 'pipe' }); } catch { /* best effort */ }
    fs.rmSync(mount, { recursive: true, force: true });
  }
}

function authenticateWindowsFile(file, label, runPs) {
  if (!fs.existsSync(file)) return { label, error: `missing file: ${file}`, json: null };
  const script = "$s = Get-AuthenticodeSignature -LiteralPath $env:LEO_VERIFY_FILE; if ($null -eq $s) { 'null' } else { [pscustomobject]@{ Status = [string]$s.Status; SignatureType = [string]$s.SignatureType; Subject = if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { '' }; HasTimeStamper = ($null -ne $s.TimeStamperCertificate) } | ConvertTo-Json -Compress }";
  const result = runPs(script, file);
  if (result.status !== 0) return { label, error: result.output, json: null };
  try {
    return { label, json: result.output.split(/\r?\n/).map((l) => l.trim()).filter(Boolean).pop() };
  } catch (err) {
    return { label, error: String(err), json: null };
  }
}

function verifyWindows(args) {
  const artifact = args.artifact;
  if (!artifact || !fs.existsSync(artifact)) throw new Error(`artifact not found: ${artifact}`);
  const reportDir = args['report-dir'] || path.dirname(path.resolve(artifact));
  const runPs = (script, file) => run('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script], {
    env: { ...process.env, LEO_VERIFY_FILE: path.resolve(file) },
  });
  const targets = [];
  if (args.artifact) targets.push({ path: path.resolve(args.artifact), label: path.basename(args.artifact) });
  const unpackedBase = args['unpacked-dir'] ? path.resolve(args['unpacked-dir']) : null;
  const installedBase = args['installed-dir'] ? path.resolve(args['installed-dir']) : null;
  if (unpackedBase) {
    for (const target of windowsVerifyTargets({ unpackedDir: unpackedBase })) targets.push(target);
  }
  if (installedBase) {
    const uninstaller = fs.existsSync(installedBase)
      ? fs.readdirSync(installedBase).find((n) => /^Uninstall.*\.exe$/i.test(n))
      : null;
    for (const target of windowsVerifyTargets({
      installedDir: installedBase,
      uninstallerName: uninstaller || 'Uninstall LEO Agent.exe',
    })) targets.push(target);
  }
  const entries = targets.map((t) => authenticateWindowsFile(t.path, t.label, runPs));
  const checks = checkWindowsSignatures(entries, { publisher: args.publisher || '' });
  return writeReport(reportDir, args.name || 'win', 'win', path.resolve(artifact), checks, { publisher: args.publisher || '' });
}

export function main(argv = process.argv.slice(2)) {
  const args = parseArgs(argv);
  if (!args.platform) throw new Error('--platform mac|win is required');
  const platform = String(args.platform);
  if (!args.artifact) throw new Error('--artifact <path> is required');
  if (!args.publisher) throw new Error('--publisher <expected signer> is required');
  if (platform === 'mac' && process.platform !== 'darwin') throw new Error('mac verification requires macOS');
  if (platform === 'win' && process.platform !== 'win32') throw new Error('Windows signature verification requires Windows');
  const report = platform === 'mac' ? verifyMac(args) : verifyWindows(args);
  for (const c of report.checks) console.log(`${c.ok ? 'PASS' : 'FAIL'} ${c.name}${c.detail ? ` :: ${c.detail}` : ''}`);
  console.log(`signature verification ${report.ok ? 'PASS' : 'FAIL'} (${report.name})`);
  return report.ok ? 0 : 1;
}

const invokedDirectly = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (invokedDirectly) {
  try {
    process.exit(main());
  } catch (err) {
    console.error(`signature verification error: ${err && err.message ? err.message : err}`);
    process.exit(2);
  }
}

#!/usr/bin/env node
// Verify a built LEO desktop installer: artifact hashes/sizes, payload
// inventory, and (on macOS) the contents of the mounted DMG.
//
//   node scripts/desktop-release/verify.mjs --platform mac --arch arm64
//
// Writes dist/report-<platform>-<arch>.{md,json} and exits non-zero on any
// failed check. Read-only with respect to the repository.
'use strict';

import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { createRequire } from 'node:module';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..', '..');
const desktop = path.join(root, 'desktop');
const dist = path.join(desktop, 'dist');
const resources = path.join(desktop, 'resources');
const pkg = JSON.parse(fs.readFileSync(path.join(desktop, 'package.json'), 'utf8'));

const argv = process.argv.slice(2);
const arg = (flag, fallback) => {
  const i = argv.indexOf(flag);
  return i >= 0 ? argv[i + 1] : fallback;
};
const platform = arg('--platform', process.platform === 'darwin' ? 'mac' : 'win');
const arch = arg('--arch', process.arch === 'arm64' ? 'arm64' : 'x64');
const backendExe = platform === 'win' ? 'leo-backend.exe' : 'leo-backend';

const checks = [];
function check(name, ok, detail = '') {
  checks.push({ name, ok: Boolean(ok), detail });
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}${detail ? ` :: ${detail}` : ''}`);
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
function sha256(file) {
  const hash = createHash('sha256');
  hash.update(fs.readFileSync(file));
  return hash.digest('hex');
}
function dirSize(files) {
  return files.reduce((sum, file) => sum + fs.statSync(file).size, 0);
}

// 1. The staged backend payload that Electron will ship.
const backendRoot = path.join(resources, 'backend', 'leo-backend');
const backendFiles = walk(backendRoot);
check('backend executable staged', fs.existsSync(path.join(backendRoot, backendExe)),
  path.join(backendRoot, backendExe));
check('backend payload non-trivial', backendFiles.length > 50,
  `${backendFiles.length} files, ${(dirSize(backendFiles) / 1e6).toFixed(1)} MB`);
const rendererMain = backendFiles.find((f) => f.endsWith(path.join('desktop', 'assets', 'app', 'main.js')));
const rendererCss = backendFiles.find((f) => f.endsWith(path.join('desktop', 'assets', 'app', 'styles.css')));
check('renderer JS inside backend payload', Boolean(rendererMain), rendererMain || 'not found');
check('renderer CSS inside backend payload', Boolean(rendererCss), rendererCss || 'not found');

// 2. Installer artifacts.
const artifacts = fs.existsSync(dist)
  ? fs.readdirSync(dist).filter((f) => (f.endsWith('.dmg') || f.endsWith('.exe')) && !f.endsWith('.blockmap'))
  : [];
check('installer artifact present', artifacts.length > 0, artifacts.join(', ') || 'none in desktop/dist');
const artifactRows = artifacts.map((name) => {
  const file = path.join(dist, name);
  return { name, bytes: fs.statSync(file).size, sha256: sha256(file) };
});

// 3. app.asar shell contents.
const unpackedAsar = fs.existsSync(dist) ? walk(dist).find((f) => path.basename(f) === 'app.asar') : null;
if (unpackedAsar) {
  try {
    const require = createRequire(path.join(desktop, 'package.json'));
    const asar = require('@electron/asar');
    const list = asar.listPackage(unpackedAsar);
    check('shell main.js in app.asar', list.some((f) => f.endsWith(path.sep + 'main.js') || f === '/main.js'));
    check('shell preload.js in app.asar', list.some((f) => f.endsWith(path.sep + 'preload.js') || f === '/preload.js'));
  } catch (err) {
    check('app.asar readable', false, String(err && err.message ? err.message : err));
  }
} else {
  check('app.asar present', false, 'not found under desktop/dist');
}

// 4. Inspect the actual DMG on macOS hosts.
if (platform === 'mac' && process.platform === 'darwin') {
  const dmg = artifactRows.find((a) => a.name.endsWith('.dmg'));
  if (!dmg) {
    check('DMG mountable', false, 'no dmg artifact');
  } else {
    const mount = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-dmg-'));
    try {
      execFileSync('hdiutil', ['attach', path.join(dist, dmg.name), '-nobrowse', '-readonly', '-mountpoint', mount], { stdio: 'pipe' });
      const appDir = fs.readdirSync(mount).find((n) => n.endsWith('.app'));
      check('DMG contains LEO Agent.app', Boolean(appDir), appDir || fs.readdirSync(mount).join(', '));
      if (appDir) {
        const contents = path.join(mount, appDir, 'Contents');
        const bin = path.join(contents, 'MacOS', 'LEO Agent');
        check('DMG app executable present', fs.existsSync(bin), bin);
        const inner = path.join(contents, 'Resources', 'backend', 'leo-backend', backendExe);
        check('DMG ships backend executable', fs.existsSync(inner), inner);
        const innerFiles = walk(path.join(contents, 'Resources', 'backend'));
        check('DMG backend ships renderer JS', innerFiles.some((f) => f.endsWith(path.join('app', 'main.js'))),
          `${innerFiles.length} backend files`);
        const notices = ['LICENSE', 'NOTICE', 'THIRD_PARTY_NOTICES.md'];
        const missing = notices.filter((n) => !fs.existsSync(path.join(contents, 'Resources', n)));
        check('DMG ships licenses and notices', missing.length === 0, missing.length ? `missing ${missing.join(', ')}` : notices.join(', '));
        const plist = path.join(contents, 'Info.plist');
        if (fs.existsSync(plist)) {
          const version = execFileSync('/usr/libexec/PlistBuddy', ['-c', 'Print :CFBundleShortVersionString', plist], { encoding: 'utf8' }).trim();
          check('DMG app version matches package.json', version === pkg.version, `${version} vs ${pkg.version}`);
        }
      }
    } catch (err) {
      check('DMG mountable', false, String(err && err.message ? err.message : err));
    } finally {
      try { execFileSync('hdiutil', ['detach', mount, '-force'], { stdio: 'pipe' }); } catch { /* best effort */ }
      fs.rmSync(mount, { recursive: true, force: true });
    }
  }
}

// 5. Inspect what the Windows installer actually packs. The staged tree and
// the NSIS archive are both checked so a packaging regression cannot pass.
if (platform === 'win') {
  const unpacked = path.join(dist, 'win-unpacked');
  const winBackend = path.join(unpacked, 'resources', 'backend', 'leo-backend', 'leo-backend.exe');
  check('win-unpacked ships backend executable', fs.existsSync(winBackend), winBackend);
  const notices = ['LICENSE', 'NOTICE', 'THIRD_PARTY_NOTICES.md'];
  const missing = notices.filter((n) => !fs.existsSync(path.join(unpacked, 'resources', n)));
  check('win-unpacked ships licenses and notices', missing.length === 0, missing.length ? `missing ${missing.join(', ')}` : notices.join(', '));
  const setup = artifactRows.find((a) => a.name.endsWith('.exe'));
  const sevenZip = [
    path.join(desktop, 'node_modules', '7zip-bin', 'win', 'x64', '7za.exe'),
    'C:\\Program Files\\7-Zip\\7z.exe',
    '7z',
  ].find((candidate) => candidate === '7z' || fs.existsSync(candidate));
  if (!setup) {
    check('NSIS installer present for inspection', false, 'no .exe artifact');
  } else if (!sevenZip) {
    check('NSIS installer inspectable', false, '7za/7z not found');
  } else {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'leo-nsis-'));
    try {
      execFileSync(sevenZip, ['x', path.join(dist, setup.name), `-o${tmp}`, '-y'], { stdio: 'pipe' });
      const archives = walk(tmp).filter((f) => f.endsWith('.7z'));
      check('NSIS embeds app archive', archives.length > 0, archives.map((f) => path.basename(f)).join(', '));
      if (archives[0]) {
        const listing = execFileSync(sevenZip, ['l', archives[0]], { encoding: 'utf8' });
        check('NSIS payload ships backend exe', /backend[\\/]leo-backend[\\/]leo-backend\.exe/.test(listing), 'resources/backend/leo-backend/leo-backend.exe');
        check('NSIS payload ships app.asar', /app\.asar/.test(listing), 'resources/app.asar');
        check('NSIS payload ships notices', notices.every((n) => listing.includes(n)), notices.join(', '));
      }
    } catch (err) {
      check('NSIS contents inspectable', false, String(err && err.message ? err.message : err));
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  }
}

// 6. Credential-shaped files in the payload are reported, never shipped
// silently. PyInstaller legitimately bundles CA certs, so this is advisory.
const suspicious = backendFiles.filter((f) => /(^|[\\/])(\.env(\..*)?|[^\\/]*\.(pem|key|p12|pfx)|id_rsa)$/i.test(f));
const warnings = suspicious.map((f) => path.relative(backendRoot, f));

const ok = checks.every((c) => c.ok);
const report = {
  product: pkg.name,
  version: pkg.version,
  platform,
  arch,
  commit: arg('--commit', process.env.GITHUB_SHA || ''),
  runner: process.env.RUNNER_NAME || os.hostname(),
  ok,
  checks,
  artifacts: artifactRows,
  payload: {
    backendFiles: backendFiles.length,
    backendBytes: dirSize(backendFiles),
    topLevel: fs.existsSync(backendRoot) ? fs.readdirSync(backendRoot).sort() : [],
    warnings,
  },
};
fs.mkdirSync(dist, { recursive: true });
const stem = `report-${platform}-${arch}`;
fs.writeFileSync(path.join(dist, `${stem}.json`), JSON.stringify(report, null, 2));
const md = [
  `# LEO desktop verification: ${platform}-${arch}`,
  '',
  `- Version: ${report.version}`,
  `- Commit: ${report.commit || '(local)'}`,
  `- Runner: ${report.runner}`,
  `- Result: ${ok ? 'PASS' : 'FAIL'}`,
  '',
  '| Check | Result | Detail |',
  '|---|---|---|',
  ...checks.map((c) => `| ${c.name} | ${c.ok ? 'pass' : 'FAIL'} | ${String(c.detail).replace(/\|/g, '\\|')} |`),
  '',
  '## Artifacts',
  '',
  '| File | Size | SHA-256 |',
  '|---|---|---|',
  ...artifactRows.map((a) => `| ${a.name} | ${(a.bytes / 1e6).toFixed(2)} MB | ${a.sha256} |`),
  '',
  `Backend payload: ${report.payload.backendFiles} files, ${(report.payload.backendBytes / 1e6).toFixed(1)} MB.`,
  warnings.length ? `Advisory credential-shaped files: ${warnings.join(', ')}` : '',
  '',
].join('\n');
fs.writeFileSync(path.join(dist, `${stem}.md`), md);
console.log(md);
process.exit(ok ? 0 : 1);

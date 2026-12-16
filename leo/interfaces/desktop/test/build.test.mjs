/* Build tests for the desktop renderer. Run with `npm test`. */

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { isMainModule, requiredOutputs, tailwindCliPath, verifyOutputs } from '../build.mjs';

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const outdir = path.join(root, 'assets', 'app');
const buildFile = path.join(root, 'build.mjs');

/** Run a production build and return sha256 per artifact. */
function buildOnce() {
  execFileSync(process.execPath, ['build.mjs'], { cwd: root, stdio: 'pipe' });
  return Object.fromEntries(
    requiredOutputs.map((name) => [name, createHash('sha256').update(readFileSync(path.join(outdir, name))).digest('hex')]),
  );
}

test('Tailwind CLI resolves to a real JS entry, not the .bin shim', () => {
  const cli = tailwindCliPath();
  assert.ok(path.isAbsolute(cli), `not absolute: ${cli}`);
  assert.ok(existsSync(cli), `missing ${cli}`);
  assert.ok(!cli.includes(`${path.sep}.bin${path.sep}`), `resolved through .bin: ${cli}`);
  assert.match(cli, /\.(mjs|cjs|js)$/);
});

test('verifyOutputs rejects missing, empty or non-file artifacts', () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'leo-renderer-'));
  try {
    for (const name of requiredOutputs) writeFileSync(path.join(dir, name), 'x');
    assert.equal(verifyOutputs(dir).length, requiredOutputs.length);

    writeFileSync(path.join(dir, 'styles.css'), '');
    assert.throws(() => verifyOutputs(dir), /missing or empty.*styles\.css/);

    rmSync(path.join(dir, 'main.js'));
    assert.throws(() => verifyOutputs(dir), /main\.js/);

    mkdirSync(path.join(dir, 'main.js'));
    assert.throws(() => verifyOutputs(dir), /main\.js/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('isMainModule recognizes the entry point through a symlink', (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), 'leo-renderer-link-'));
  const link = path.join(dir, 'build-link.mjs');
  try {
    try {
      symlinkSync(buildFile, link);
    } catch (err) {
      t.skip(`symlink unavailable here: ${err.code}`);
      return;
    }
    assert.equal(isMainModule(link), true, 'symlinked entry point not recognized');
    assert.equal(isMainModule(path.join(dir, 'missing.mjs')), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('build through a symlinked entry point still produces artifacts', (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), 'leo-renderer-link-'));
  const link = path.join(dir, 'build-link.mjs');
  try {
    try {
      symlinkSync(buildFile, link);
    } catch (err) {
      t.skip(`symlink unavailable here: ${err.code}`);
      return;
    }
    rmSync(outdir, { recursive: true, force: true });
    execFileSync(process.execPath, [link], { cwd: root, stdio: 'pipe' });
    assert.equal(verifyOutputs().length, requiredOutputs.length);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('build produces non-empty artifacts referenced by index.html', () => {
  buildOnce();

  for (const name of requiredOutputs) {
    const file = path.join(outdir, name);
    assert.ok(existsSync(file), `missing ${file}`);
    assert.ok(readFileSync(file).length > 0, `empty ${file}`);
  }

  const html = readFileSync(path.join(root, 'index.html'), 'utf8');
  assert.match(html, /\/desktop\/assets\/app\/main\.js/);
  assert.match(html, /\/desktop\/assets\/app\/styles\.css/);
});

test('consecutive production builds are byte-identical', () => {
  assert.deepEqual(buildOnce(), buildOnce());
});

/* Build tests for the desktop renderer. Run with `npm test`. */

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { requiredOutputs, tailwindCliPath, verifyOutputs } from '../build.mjs';

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const outdir = path.join(root, 'assets', 'app');

test('Tailwind CLI resolves to a real JS entry, not the .bin shim', () => {
  const cli = tailwindCliPath();
  assert.ok(path.isAbsolute(cli), `not absolute: ${cli}`);
  assert.ok(existsSync(cli), `missing ${cli}`);
  assert.ok(!cli.includes(`${path.sep}.bin${path.sep}`), `resolved through .bin: ${cli}`);
  assert.match(cli, /\.(mjs|cjs|js)$/);
});

test('verifyOutputs rejects missing or empty artifacts', () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'leo-renderer-'));
  try {
    for (const name of requiredOutputs) writeFileSync(path.join(dir, name), 'x');
    assert.equal(verifyOutputs(dir).length, requiredOutputs.length);

    writeFileSync(path.join(dir, 'styles.css'), '');
    assert.throws(() => verifyOutputs(dir), /missing or empty.*styles\.css/);

    rmSync(path.join(dir, 'main.js'));
    assert.throws(() => verifyOutputs(dir), /main\.js/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('build produces non-empty artifacts referenced by index.html', () => {
  execFileSync(process.execPath, ['build.mjs'], { cwd: root, stdio: 'pipe' });

  for (const name of requiredOutputs) {
    const file = path.join(outdir, name);
    assert.ok(existsSync(file), `missing ${file}`);
    assert.ok(readFileSync(file).length > 0, `empty ${file}`);
  }

  const html = readFileSync(path.join(root, 'index.html'), 'utf8');
  assert.match(html, /\/desktop\/assets\/app\/main\.js/);
  assert.match(html, /\/desktop\/assets\/app\/styles\.css/);
});

/* LEO Agent desktop renderer - build.
 *
 * The renderer is React 19 + Tailwind 4, bundled by esbuild into one static
 * file the FastAPI router serves. The Liquid Glass components are vendored
 * verbatim under src/components/liquid-glass (MIT, see its LICENSE) and import
 * through the "@/..." alias, matching the library's own convention.
 *
 *   node build.mjs           one production build (JS + CSS)
 *   node build.mjs --watch   rebuild JS and CSS on change
 *
 * Artifacts (all under this directory; assets/app/ is gitignored):
 *   index.html                     static shell, references the two entries below
 *   assets/app/main.js             renderer bundle
 *   assets/app/main.js.map         bundle sourcemap
 *   assets/app/styles.css          compiled Tailwind CSS
 *
 * Anything packaging the renderer must include index.html plus every file in
 * assets/app/ (currently main.js, main.js.map, styles.css). The build fails if
 * any of those three is missing or empty.
 */

import { build, context } from 'esbuild';
import { execFileSync } from 'node:child_process';
import { existsSync, statSync } from 'node:fs';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const root = path.dirname(fileURLToPath(import.meta.url));
const src = path.join(root, 'src');
const outdir = path.join(root, 'assets', 'app');
const watch = process.argv.includes('--watch');
const isDirectory = (p) => existsSync(p) && statSync(p).isDirectory();

/** Files a production build must produce, relative to assets/app/. */
const requiredOutputs = ['main.js', 'main.js.map', 'styles.css'];

/** Resolve "@/x" to "src/x", trying the usual extensions and index files. */
const aliasPlugin = {
  name: 'leo-alias',
  setup(b) {
    b.onResolve({ filter: /^@\// }, (args) => {
      const base = path.join(src, args.path.slice(2));
      const candidates = [base, `${base}.ts`, `${base}.tsx`, path.join(base, 'index.ts'), path.join(base, 'index.tsx')];
      for (const candidate of candidates) {
        if (existsSync(candidate) && !isDirectory(candidate)) return { path: candidate };
      }
      return { path: base };
    });
  },
};

const options = {
  entryPoints: [path.join(src, 'main.tsx')],
  bundle: true,
  format: 'esm',
  target: ['chrome120'],
  jsx: 'automatic',
  sourcemap: true,
  minify: !watch,
  outdir,
  entryNames: 'main',
  assetNames: '[name]-[hash]',
  loader: { '.png': 'dataurl', '.jpg': 'dataurl', '.svg': 'text' },
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
  plugins: [aliasPlugin],
  logLevel: 'info',
};

/**
 * Absolute path to the Tailwind CLI's JavaScript entry.
 *
 * node_modules/.bin/tailwindcss is a shell script on POSIX but a .cmd shim on
 * Windows, and Node cannot spawn .cmd files without a shell (see child_process
 * "Spawning .bat and .cmd files on Windows"). Resolving the package's declared
 * bin through Node and running it with the current Node binary avoids the shim
 * on every platform.
 */
function tailwindCliPath() {
  const require = createRequire(import.meta.url);
  const pkgPath = require.resolve('@tailwindcss/cli/package.json');
  const pkg = require('@tailwindcss/cli/package.json');
  const bin = typeof pkg.bin === 'string' ? pkg.bin : pkg.bin.tailwindcss;
  return path.resolve(path.dirname(pkgPath), bin);
}

/** Tailwind 4 compiles the CSS (esbuild cannot resolve its @import). */
function buildCss() {
  execFileSync(
    process.execPath,
    [tailwindCliPath(), '-i', path.join(src, 'styles.css'), '-o', path.join(outdir, 'styles.css'), ...(watch ? ['--watch'] : [])],
    { stdio: 'inherit', cwd: root },
  );
}

/**
 * Fail loudly unless every required output exists and is non-empty, then
 * print a small manifest. Returns the manifest rows.
 */
function verifyOutputs(dir = outdir) {
  const manifest = [];
  const missing = [];
  for (const name of requiredOutputs) {
    const file = path.join(dir, name);
    const bytes = existsSync(file) ? statSync(file).size : 0;
    if (bytes === 0) missing.push(name);
    else manifest.push({ name, bytes });
  }
  if (missing.length > 0) {
    throw new Error(`renderer build incomplete - missing or empty in ${dir}: ${missing.join(', ')}`);
  }
  console.log('renderer manifest:');
  for (const { name, bytes } of manifest) console.log(`  assets/app/${name}  ${bytes} bytes`);
  return manifest;
}

const isMain = process.argv[1] !== undefined && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isMain) {
  if (watch) {
    buildCss();
    const ctx = await context(options);
    await ctx.watch();
  } else {
    buildCss();
    await build(options);
    verifyOutputs();
  }
}

export { requiredOutputs, tailwindCliPath, verifyOutputs };

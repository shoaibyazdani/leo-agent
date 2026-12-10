/* LEO Agent desktop renderer - build.
 *
 * The renderer is React 19 + Tailwind 4, bundled by esbuild into one static
 * file the FastAPI router serves. The Liquid Glass components are vendored
 * verbatim under src/components/liquid-glass (MIT, see its LICENSE) and import
 * through the "@/..." alias, matching the library's own convention.
 *
 *   node build.mjs           one production build (JS + CSS)
 *   node build.mjs --watch   rebuild JS and CSS on change
 */

import { build, context } from 'esbuild';
import { execFileSync } from 'node:child_process';
import { existsSync, statSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

const root = path.dirname(fileURLToPath(import.meta.url));
const src = path.join(root, 'src');
const watch = process.argv.includes('--watch');
const isDirectory = (p) => existsSync(p) && statSync(p).isDirectory();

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
  outdir: path.join(root, 'assets', 'app'),
  entryNames: 'main',
  assetNames: '[name]-[hash]',
  loader: { '.png': 'dataurl', '.jpg': 'dataurl', '.svg': 'text' },
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
  plugins: [aliasPlugin],
  logLevel: 'info',
};

/** Tailwind 4 compiles the CSS (esbuild cannot resolve its @import). */
function buildCss() {
  execFileSync(
    path.join(root, 'node_modules', '.bin', 'tailwindcss'),
    ['-i', path.join(src, 'styles.css'), '-o', path.join(root, 'assets', 'app', 'styles.css'), ...(watch ? ['--watch'] : [])],
    { stdio: 'inherit', cwd: root },
  );
}

if (watch) {
  buildCss();
  const ctx = await context(options);
  await ctx.watch();
} else {
  buildCss();
  await build(options);
}

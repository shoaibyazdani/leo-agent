import { build, context } from "esbuild";

const watch = process.argv.includes("--watch");
const options = {
  entryPoints: ["src/index.tsx"],
  bundle: true,
  platform: "node",
  format: "esm",
  target: "node20",
  outfile: "dist/index.mjs",
  jsx: "automatic",
  sourcemap: true,
  // Ink and React stay runtime dependencies: Ink's layout engine ships its
  // own assets, and bundling them into one file is a packaging decision for
  // a later release step, not something this first slice should guess.
  external: ["ink", "react", "react/jsx-runtime"],
  logLevel: "info",
};

if (watch) {
  const ctx = await context(options);
  await ctx.watch();
} else {
  await build(options);
}

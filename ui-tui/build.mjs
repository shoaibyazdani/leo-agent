import { build, context } from "esbuild";

const watch = process.argv.includes("--watch");
const base = {
  bundle: true,
  platform: "node",
  format: "esm",
  target: "node20",
  jsx: "automatic",
  sourcemap: true,
  logLevel: "info",
};
const configs = [
  {
    ...base,
    entryPoints: ["src/index.tsx"],
    outfile: "dist/index.mjs",
    // Ink and React stay runtime dependencies: Ink's layout engine ships its
    // own assets, and bundling them into one file is a packaging decision for
    // a later release step, not something this first slice should guess.
    external: ["ink", "react", "react/jsx-runtime"],
  },
  {
    // The pure theme bridge is built separately so `node --test` can import it
    // without booting Ink or a terminal.
    ...base,
    entryPoints: ["src/theme.ts"],
    outfile: "dist/theme.mjs",
  },
  {
    // Pure decision helpers, tested with `node --test` like the theme bridge.
    ...base,
    entryPoints: ["src/approval.ts"],
    outfile: "dist/approval.mjs",
  },
  {
    ...base,
    entryPoints: ["src/submission.ts"],
    outfile: "dist/submission.mjs",
  },
  {
    // Trail grouping is pure layout state, tested without Ink.
    ...base,
    entryPoints: ["src/transcript.ts"],
    outfile: "dist/transcript.mjs",
  },
  {
    // Catalog lookup is pure formatting, tested without Ink.
    ...base,
    entryPoints: ["src/i18n.ts"],
    outfile: "dist/i18n.mjs",
  },
  {
    // 1-based checkpoint picking, tested without Ink.
    ...base,
    entryPoints: ["src/checkpoints.ts"],
    outfile: "dist/checkpoints.mjs",
  },
  {
    // Overlay selection/windowing, tested without Ink.
    ...base,
    entryPoints: ["src/picker.ts"],
    outfile: "dist/picker.mjs",
  },
  {
    // 3-stage model picker rows/defaults, tested without Ink.
    ...base,
    entryPoints: ["src/modelPicker.ts"],
    outfile: "dist/modelPicker.mjs",
  },
  {
    // Markdown block parsing, tested without Ink.
    ...base,
    entryPoints: ["src/markdown.ts"],
    outfile: "dist/markdown.mjs",
  },
  {
    // Clarify overlay height, tested without Ink.
    ...base,
    entryPoints: ["src/clarify.ts"],
    outfile: "dist/clarify.mjs",
  },
  {
    // Skills hub filtering, tested without Ink.
    ...base,
    entryPoints: ["src/skills.ts"],
    outfile: "dist/skills.mjs",
  },
  {
    // Plugins hub filtering, tested without Ink.
    ...base,
    entryPoints: ["src/plugins.ts"],
    outfile: "dist/plugins.mjs",
  },
  {
    // Viewport/scrollbar math, tested without Ink.
    ...base,
    entryPoints: ["src/scroll.ts"],
    outfile: "dist/scroll.mjs",
  },
  {
    // Subagent tree rollups, tested without Ink.
    ...base,
    entryPoints: ["src/agents.ts"],
    outfile: "dist/agents.mjs",
  },
  {
    // Backspace text editing, tested without Ink.
    ...base,
    entryPoints: ["src/editing.ts"],
    outfile: "dist/editing.mjs",
  },
  {
    // Todo panel step window, tested without Ink.
    ...base,
    entryPoints: ["src/todo.ts"],
    outfile: "dist/todo.mjs",
  },
  {
    // Empty-state welcome block, tested without Ink.
    ...base,
    entryPoints: ["src/welcome.ts"],
    outfile: "dist/welcome.mjs",
  },
];

if (watch) {
  for (const config of configs) {
    const ctx = await context(config);
    await ctx.watch();
  }
} else {
  await Promise.all(configs.map((config) => build(config)));
}

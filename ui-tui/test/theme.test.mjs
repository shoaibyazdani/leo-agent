import test from "node:test";
import assert from "node:assert/strict";

import { paletteFrom, parseStyle } from "../dist/theme.mjs";

test("parseStyle reads foreground, background and attributes", () => {
  assert.deepEqual(parseStyle("#cffafe on #083344"), {
    color: "#cffafe",
    backgroundColor: "#083344",
  });
  assert.deepEqual(parseStyle("on #083344"), { backgroundColor: "#083344" });
  assert.deepEqual(parseStyle("#f87171 bold"), { color: "#f87171", bold: true });
  assert.deepEqual(parseStyle("reverse"), { inverse: true });
  assert.deepEqual(parseStyle(undefined), {});
});

test("paletteFrom falls back to named Ink colours", () => {
  const palette = paletteFrom(undefined);
  assert.equal(palette.primary, "cyan");
  assert.equal(palette.muted, "gray");
  assert.equal(palette.dark, true);
});

test("paletteFrom consumes the Python token map", () => {
  const palette = paletteFrom(
    {
      primary: "#22d3ee",
      muted: "#6b7280 dim",
      statusBg: "#083344",
      statusFg: "#cffafe",
    },
    false,
  );
  assert.equal(palette.primary, "#22d3ee");
  assert.equal(palette.muted, "#6b7280");
  assert.equal(palette.statusBg, "#083344");
  assert.equal(palette.dark, false);
});

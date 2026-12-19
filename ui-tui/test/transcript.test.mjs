import test from "node:test";
import assert from "node:assert/strict";

import {
  DEFAULT_TRAILS,
  buildTrails,
  toggleTrails,
  trailSummary,
} from "../dist/transcript.mjs";

const row = (id, kind, text = id) => ({ id, kind, text });

test("adjacent same-kind rows become one counted trail", () => {
  const rows = [
    row("u1", "user"),
    row("t1", "thinking"),
    row("t2", "thinking"),
    row("t3", "thinking"),
    row("a1", "assistant"),
  ];
  const display = buildTrails(rows, { thinking: true, tool: false });
  assert.equal(display.length, 3);
  assert.equal(display[0].type, "row");
  const trail = display[1];
  assert.equal(trail.type, "trail");
  assert.equal(trail.kind, "thinking");
  assert.equal(trail.count, 3);
  assert.equal(trail.collapsed, true);
  assert.deepEqual(trail.rows.map((item) => item.id), ["t1", "t2", "t3"]);
});

test("a singleton is not a trail and the state controls expansion", () => {
  const rows = [row("x1", "tool"), row("u1", "user"), row("x2", "tool"), row("x3", "tool")];
  const collapsed = buildTrails(rows, { ...DEFAULT_TRAILS, tool: true });
  assert.equal(collapsed[0].type, "row");
  const trail = collapsed[2];
  assert.equal(trail.type, "trail");
  assert.equal(trail.collapsed, true);
  const expanded = buildTrails(rows, { ...DEFAULT_TRAILS, tool: false });
  assert.equal(expanded[2].collapsed, false);
});

test("non-adjacent runs stay separate trails", () => {
  const rows = [
    row("t1", "thinking"),
    row("t2", "thinking"),
    row("a1", "assistant"),
    row("t3", "thinking"),
    row("t4", "thinking"),
  ];
  const display = buildTrails(rows, DEFAULT_TRAILS);
  assert.deepEqual(
    display.map((entry) => (entry.type === "trail" ? entry.id : entry.row.id)),
    ["t1", "a1", "t3"],
  );
});

test("toggleTrails flips one kind only", () => {
  const once = toggleTrails(DEFAULT_TRAILS, "thinking");
  assert.equal(once.thinking, false);
  assert.equal(once.tool, DEFAULT_TRAILS.tool);
  const twice = toggleTrails(once, "thinking");
  assert.equal(twice.thinking, true);
});

test("trail summary shows marker, label and count", () => {
  assert.equal(
    trailSummary({ kind: "thinking", count: 3, collapsed: true }),
    "▸ thinking · 3",
  );
  assert.equal(
    trailSummary({ kind: "tool", count: 2, collapsed: false }),
    "▾ tool calls · 2",
  );
});

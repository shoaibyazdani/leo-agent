import test from "node:test";
import assert from "node:assert/strict";

import {
  DEFAULT_TRAILS,
  buildTrails,
  displayHeight,
  flattenDisplay,
  lastUserPrompt,
  tailDisplay,
  toggleTrails,
  trailSummary,
  withTurnSeparators,
} from "../dist/transcript.mjs";
import { sliceLines } from "../dist/scroll.mjs";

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

test("a finished single thinking row folds, a live one stays plain", () => {
  const live = buildTrails([{ ...row("t1", "thinking"), done: false }], DEFAULT_TRAILS);
  assert.equal(live[0].type, "row");
  const done = buildTrails([{ ...row("t1", "thinking"), done: true }], DEFAULT_TRAILS);
  assert.equal(done[0].type, "trail");
  assert.equal(done[0].count, 1);
  assert.equal(done[0].collapsed, true);
});

test("a realistic thinking/tool/thinking turn yields two trails", () => {
  const rows = [
    { ...row("think-1", "thinking"), done: true },
    { ...row("call-1", "tool"), done: true },
    { ...row("call-2", "tool"), done: true },
    { ...row("think-2", "thinking"), done: true },
  ];
  const display = buildTrails(rows, DEFAULT_TRAILS);
  assert.deepEqual(
    display.map((entry) =>
      entry.type === "trail" ? `${entry.kind}:${entry.count}` : entry.row.id,
    ),
    ["thinking:1", "tool:2", "thinking:1"],
  );
});

test("tailDisplay budgets rendered lines, not entries", () => {
  const rows = [
    row("a", "user"),
    row("b", "assistant"),
    row("c", "assistant"),
  ].map((item) => ({ type: "row", row: item }));
  assert.deepEqual(
    tailDisplay(rows, 2).map((entry) => entry.row.id),
    ["b", "c"],
  );
  assert.deepEqual(tailDisplay(rows, 0), []);
  assert.deepEqual(tailDisplay(rows, 10), rows);
});

test("an expanded trail is trimmed to its newest rows when the tail is tight", () => {
  const trail = {
    type: "trail",
    id: "t1",
    kind: "tool",
    rows: [row("1", "tool"), row("2", "tool"), row("3", "tool"), row("4", "tool"), row("5", "tool")],
    count: 5,
    collapsed: false,
  };
  const latest = { type: "row", row: row("z", "assistant") };
  const tail = tailDisplay([trail, latest], 4);
  assert.equal(tail.length, 2);
  assert.equal(tail[1].row.id, "z");
  assert.equal(tail[0].type, "trail");
  assert.deepEqual(tail[0].rows.map((item) => item.id), ["4", "5"]);
});

test("toggleTrails flips one kind only", () => {
  const once = toggleTrails(DEFAULT_TRAILS, "thinking");
  assert.equal(once.thinking, false);
  assert.equal(once.tool, DEFAULT_TRAILS.tool);
  const twice = toggleTrails(once, "thinking");
  assert.equal(twice.thinking, true);
});

test("lastUserPrompt anchors the sticky line to the newest user turn", () => {
  assert.equal(lastUserPrompt([]), "");
  assert.equal(
    lastUserPrompt([
      row("a", "assistant"),
      row("u1", "user", "first"),
      row("t", "tool"),
      row("u2", "user", "second"),
    ]),
    "second",
  );
});

test("turn separators are display entries counted by the tail budget", () => {
  const entries = [
    { type: "row", row: row("u1", "user") },
    { type: "row", row: row("a1", "assistant") },
    { type: "row", row: row("u2", "user") },
  ];
  const withSeparators = withTurnSeparators(entries);
  assert.deepEqual(
    withSeparators.map((entry) => entry.type),
    ["row", "row", "separator", "row"],
  );
  assert.equal(withTurnSeparators([entries[0]]).length, 1);

  const tail = tailDisplay(withSeparators, 2);
  const height = tail.reduce((total, entry) => total + displayHeight(entry), 0);
  assert.equal(height, 2);
  assert.equal(tail[tail.length - 1].row.id, "u2");
});

test("flattenDisplay expands trails into exactly the painted lines", () => {
  const entries = withTurnSeparators([
    { type: "row", row: row("u1", "user") },
    { type: "row", row: row("a1", "assistant") },
    { type: "row", row: row("u2", "user") },
  ]);
  const flat = flattenDisplay(entries);
  assert.equal(
    flat.length,
    entries.reduce((total, entry) => total + displayHeight(entry), 0),
  );

  const open = {
    type: "trail",
    id: "t1",
    kind: "tool",
    rows: [row("x1", "tool"), row("x2", "tool")],
    count: 2,
    collapsed: false,
  };
  const folded = {
    type: "trail",
    id: "t2",
    kind: "thinking",
    rows: [row("y1", "thinking")],
    count: 1,
    collapsed: true,
  };
  assert.deepEqual(
    flattenDisplay([open, folded]).map((line) => line.type),
    ["trailHeader", "text", "text", "trailHeader"],
  );
  assert.deepEqual(
    flattenDisplay([{ ...open, collapsed: true }]).map((line) => line.type),
    ["trailHeader"],
  );
});

test("a multiline row becomes many height-aware lines", () => {
  const lines = flattenDisplay(
    [
      {
        type: "row",
        row: { id: "long", kind: "assistant", text: "one\ntwo\nthree\nfour", done: true },
      },
    ],
    20,
  );
  assert.equal(lines.length, 4);
  assert.equal(
    lines.reduce((total, line) => total + line.height, 0),
    4,
  );
  const wrapped = flattenDisplay(
    [{ type: "row", row: { id: "wide", kind: "user", text: "x".repeat(45) } }],
    10,
  );
  assert.ok(wrapped.length >= 5, wrapped.length);
});

test("a paragraph taller than the viewport is fully reachable", () => {
  const lines = flattenDisplay(
    [
      {
        type: "row",
        row: {
          id: "p",
          kind: "assistant",
          text: "word ".repeat(60),
          done: true,
        },
      },
    ],
    12,
  );
  assert.ok(lines.length > 20, lines.length);
  assert.ok(lines.every((line) => line.height === 1));
  const height = 10;
  const maxOffset = Math.max(0, lines.length - height);
  const window = sliceLines(lines, maxOffset, height);
  assert.equal(window[window.length - 1].id, lines[lines.length - 1].id);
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

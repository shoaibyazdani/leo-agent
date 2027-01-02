import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { Box, Text, renderToString } from "ink";

import {
  DEFAULT_ROLE_LABELS,
  DEFAULT_TRAILS,
  buildTrails,
  displayHeight,
  flattenDisplay,
  lastUserPrompt,
  markdownLineText,
  rowPrefix,
  tailDisplay,
  toggleTrails,
  trailSummary,
  withTurnSeparators,
  wrapSegments,
} from "../dist/transcript.mjs";
import { sliceLines } from "../dist/scroll.mjs";
import { displayWidth } from "../dist/welcome.mjs";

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

test("every row kind has a distinct non-empty accessible speaker label", () => {
  const kinds = ["user", "assistant", "thinking", "tool", "system", "error"];
  const labels = kinds.map((kind) => rowPrefix(kind));
  assert.ok(labels.every((label) => label.trim().length > 0), labels);
  assert.equal(new Set(labels).size, kinds.length, labels);
  assert.equal(rowPrefix("user"), DEFAULT_ROLE_LABELS.user);
  assert.equal(rowPrefix("error", { error: "FAIL: " }), "FAIL: ");
});

test("flattenDisplay applies localized speaker labels on the first line of each row", () => {
  const entries = [
    { type: "row", row: row("u1", "user", "Review my project") },
    { type: "row", row: row("t1", "thinking", "Reading files") },
    { type: "row", row: row("x1", "tool", "✓ Read main.py") },
    { type: "row", row: { ...row("a1", "assistant", "Found two issues"), done: true } },
    { type: "row", row: row("s1", "system", "Checkpoint saved") },
    { type: "row", row: row("e1", "error", "Unable to read config.json") },
  ];
  const lines = flattenDisplay(entries, 80);
  assert.deepEqual(
    lines.map((line) => line.text),
    [
      "You: Review my project",
      "Thinking: Reading files",
      "Tool: ✓ Read main.py",
      "LEO: Found two issues",
      "System: Checkpoint saved",
      "Error: Unable to read config.json",
    ],
  );
});

test("assistant speaker label is preserved when Markdown starts with a horizontal rule", () => {
  const leading = flattenDisplay(
    [{ type: "row", row: { ...row("a1", "assistant", "---\n\nHello"), done: true } }],
    20,
  );
  const leadingRule = leading.find((line) => line.type === "markdown" && line.block.kind === "rule");
  assert.ok(leadingRule);
  const renderedLeading = markdownLineText(leadingRule, 20);
  assert.ok(renderedLeading.startsWith("LEO: "), renderedLeading);
  assert.equal([...renderedLeading].length, 20);

  const middle = flattenDisplay(
    [{ type: "row", row: { ...row("a2", "assistant", "Hello\n\n---\n\nWorld"), done: true } }],
    20,
  );
  const middleRule = middle.find((line) => line.type === "markdown" && line.block.kind === "rule");
  assert.ok(middleRule);
  assert.equal(markdownLineText(middleRule, 20), "─".repeat(20));
});

test("wrapped lines keep the role label on the first segment and trails carry text labels", () => {
  const wrapped = flattenDisplay(
    [{ type: "row", row: { id: "a3", kind: "assistant", text: "word ".repeat(15), done: true } }],
    16,
  );
  assert.ok(wrapped.length >= 4);
  assert.ok(wrapped[0].text.startsWith("LEO: "), wrapped[0].text);
  assert.equal(trailSummary({ kind: "thinking", count: 2, collapsed: true }), "▸ thinking · 2");
  assert.equal(trailSummary({ kind: "tool", count: 1, collapsed: true }), "▸ tool call · 1");
});

function renderFlatLines(lines, width) {
  const tree = React.createElement(
    Box,
    { flexDirection: "column", width },
    lines.map((line) => {
      if (line.type === "separator") {
        return React.createElement(Text, { key: line.id }, "─".repeat(width));
      }
      if (line.type === "blank") {
        return React.createElement(Text, { key: line.id }, " ");
      }
      if (line.type === "trailHeader") {
        return React.createElement(Text, { key: line.id }, trailSummary(line.trail));
      }
      const body = line.type === "markdown" ? markdownLineText(line, width) : line.text;
      return React.createElement(Text, { key: line.id, wrap: "wrap" }, body);
    }),
  );
  const output = renderToString(tree, { columns: width });
  return output === "" ? [] : output.split("\n");
}

test("wrapSegments fits CJK and emoji within terminal cell widths", () => {
  const cjk = "一二三四五六七八九十";
  const cjkSegments = wrapSegments(cjk, 10);
  assert.deepEqual(cjkSegments, ["一二三四五", "六七八九十"]);
  assert.ok(cjkSegments.every((seg) => displayWidth(seg) <= 10));

  for (const width of [9, 10, 12, 20]) {
    const samples = [
      "你好世界，这是一个很长的中文句子用于测试终端换行。",
      "🚀🔥🎉✨🌟💫🎯🎨",
      "Hello 世界 🚀 test 日本語テスト",
    ];
    for (const sample of samples) {
      const segments = wrapSegments(sample, width);
      assert.ok(
        segments.every((seg) => displayWidth(seg) <= width),
        `segment exceeded width ${width}: ${JSON.stringify(segments)}`,
      );
    }
  }
});

test("wrapSegments never splits combining-mark, ZWJ, flag, or skin-tone grapheme clusters", () => {
  const graphemeSegmenter = new Intl.Segmenter(undefined, { granularity: "grapheme" });
  const cases = [
    { text: "e\u0301".repeat(12), width: 5, cluster: "e\u0301" },
    { text: "👨‍👩‍👧‍👦".repeat(6), width: 5, cluster: "👨‍👩‍👧‍👦" },
    { text: "🇫🇷".repeat(6), width: 5, cluster: "🇫🇷" },
    { text: "👍🏽".repeat(6), width: 5, cluster: "👍🏽" },
  ];
  for (const { text, width, cluster } of cases) {
    const segments = wrapSegments(text, width);
    assert.equal(segments.join(""), text);
    for (const segment of segments) {
      assert.ok(displayWidth(segment) <= width, `exceeded ${width}: ${JSON.stringify(segment)}`);
      assert.equal(segment.isWellFormed(), true);
      const clusters = Array.from(graphemeSegmenter.segment(segment), (entry) => entry.segment);
      assert.ok(
        clusters.every((entry) => entry === cluster),
        `split grapheme in ${JSON.stringify(segment)}`,
      );
    }
  }
});

test("flattenDisplay budgeted rows match Ink painted rows for CJK and emoji at widths 12, 20, and 40", () => {
  const entries = [
    {
      type: "row",
      row: row("u1", "user", "一二三四五六七八九十一二三四五六七八九十 🚀✨"),
    },
    {
      type: "row",
      row: {
        ...row(
          "a1",
          "assistant",
          "---\n\n日本語の長いテキストと絵文字 👨‍👩‍👧‍👦 🇫🇷 👍🏽 および e\u0301 の折り返しを確認します。",
        ),
        done: true,
      },
    },
  ];
  const wideLabels = { user: "你: ", assistant: "助手: " };
  for (const width of [12, 20, 40]) {
    const flat = flattenDisplay(entries, width, wideLabels);
    const painted = renderFlatLines(flat, width);
    assert.equal(
      painted.length,
      flat.length,
      `painted ${painted.length} rows != budgeted ${flat.length} at width ${width}`,
    );
    const viewport = 4;
    const maxOffset = Math.max(0, flat.length - viewport);
    const tailWindow = sliceLines(flat, maxOffset, viewport);
    const paintedWindow = renderFlatLines(tailWindow, width);
    assert.equal(paintedWindow.length, tailWindow.length);
    assert.equal(tailWindow[tailWindow.length - 1].id, flat[flat.length - 1].id);
  }
});

test("wrapSegments preserves ASCII wrapping byte-identically", () => {
  assert.deepEqual(wrapSegments("hello world foo bar", 11), ["hello world", "foo bar"]);
  assert.deepEqual(wrapSegments("abcdefghijklm", 5), ["abcde", "fghij", "klm"]);
  assert.deepEqual(wrapSegments("You: hello   world", 10), ["You: hello", "world"]);
  assert.deepEqual(wrapSegments("a\n\nb", 10), ["a", "", "b"]);
});

// Painted width of ASCII text: a tab advances to the next stop of 8 cells, as the terminal does.
const paintedWidth = (text) => {
  let column = 0;
  for (const ch of text) {
    column += ch === "\t" ? 8 - (column % 8) : displayWidth(ch);
  }
  return column;
};

test("wrapSegments prices a tab at the tab stop from its column", () => {
  // A tab has no width of its own: it advances to the next stop of 8 cells from where it starts.
  const indented = wrapSegments("\t" + "x".repeat(19), 20);
  assert.deepEqual(indented, [" ".repeat(8) + "x".repeat(12), "x".repeat(7)]);
  assert.ok(indented.every((seg) => !seg.includes("\t")), JSON.stringify(indented));
  assert.ok(indented.every((seg) => paintedWidth(seg) <= 20), JSON.stringify(indented));

  // A tab near the wrap edge is priced by the column it starts at, not as zero.
  const nearEdge = wrapSegments("abcdef\txxxx", 10);
  assert.deepEqual(nearEdge, ["abcdef  ", "xxxx"]);
  assert.ok(nearEdge.every((seg) => !seg.includes("\t")), JSON.stringify(nearEdge));
  assert.equal(nearEdge.reduce((sum, seg) => sum + paintedWidth(seg), 0), 12);
});

test("flattenDisplay paints headings and bullets without their markdown markers", () => {
  const text = "## Heading\n\n- first item\n  - nested item\n\n1. one\n2. two";
  const lines = flattenDisplay(
    [{ type: "row", row: { ...row("m1", "assistant", text), done: true } }],
    40,
  );
  const texts = lines.filter((line) => line.type === "markdown").map((line) => line.text);
  assert.equal(texts[0], "LEO: Heading");
  assert.ok(!texts.some((t) => t.includes("#")), JSON.stringify(texts));
  assert.ok(texts.includes("• first item"), JSON.stringify(texts));
  assert.ok(texts.includes("  • nested item"), JSON.stringify(texts));
  assert.ok(texts.includes("1. one"), JSON.stringify(texts));
  assert.ok(texts.includes("2. two"), JSON.stringify(texts));
  assert.ok(!texts.some((t) => /^\s*[-*+]\s/.test(t)), JSON.stringify(texts));
});

test("flattenDisplay turns inline emphasis into spans without its markers", () => {
  const text = "This is **bold**, *italic*, and `code` here.";
  const lines = flattenDisplay(
    [{ type: "row", row: { ...row("i1", "assistant", text), done: true } }],
    80,
  );
  const md = lines.filter((line) => line.type === "markdown");
  const plain = md.map((line) => line.text).join("");
  assert.equal(plain, "LEO: This is bold, italic, and code here.");
  const spans = md.flatMap((line) => line.spans ?? []);
  assert.ok(spans.some((span) => span.bold && span.text === "bold"), JSON.stringify(spans));
  assert.ok(spans.some((span) => span.italic && span.text === "italic"), JSON.stringify(spans));
  assert.ok(spans.some((span) => span.code && span.text === "code"), JSON.stringify(spans));
});

test("flattenDisplay keeps inline emphasis inside a narrow width", () => {
  const text = "**a bold run that has to wrap across lines** and `some code` at the end";
  for (const width of [20, 28]) {
    const lines = flattenDisplay(
      [{ type: "row", row: { ...row("i2", "assistant", text), done: true } }],
      width,
    );
    const md = lines.filter((line) => line.type === "markdown");
    assert.ok(md.every((line) => displayWidth(line.text) <= width), JSON.stringify(md.map((l) => l.text)));
    const plain = md.map((line) => line.text).join("");
    assert.ok(!plain.includes("*") && !plain.includes("`"), plain);
    for (const line of md) {
      if (!line.spans) continue;
      assert.equal(line.spans.map((span) => span.text).join(""), line.text);
    }
    assert.ok(md.some((line) => (line.spans ?? []).some((span) => span.bold)), JSON.stringify(md.map((l) => l.spans)));
  }
});

test("flattenDisplay keeps underscores in identifiers, paths and URLs", () => {
  const samples = [
    "see leo_agent_test_file and foo_bar_baz end",
    "https://example.com/a_b_c_d",
    "C:\\Users\\me\\my_dir\\a_b.txt",
  ];
  for (const sample of samples) {
    const lines = flattenDisplay(
      [{ type: "row", row: { ...row("u1", "assistant", sample), done: true } }],
      120,
    );
    const md = lines.filter((line) => line.type === "markdown");
    assert.equal(md.map((line) => line.text).join(""), `LEO: ${sample}`, sample);
    assert.ok(!md.some((line) => line.spans), JSON.stringify(md.map((l) => l.spans)));
  }

  // An underscore at a word boundary is still emphasis.
  const emphasised = flattenDisplay(
    [{ type: "row", row: { ...row("u2", "assistant", "an _italic_ word"), done: true } }],
    120,
  );
  const spans = emphasised.filter((line) => line.type === "markdown").flatMap((line) => line.spans ?? []);
  assert.ok(spans.some((span) => span.italic && span.text === "italic"), JSON.stringify(spans));
});

test("flattenDisplay paints a link's text and keeps the address visible", () => {
  const lines = flattenDisplay(
    [
      {
        type: "row",
        row: {
          ...row("l1", "assistant", "see [the docs](https://example.com/docs) for more"),
          done: true,
        },
      },
    ],
    80,
  );
  const md = lines.filter((line) => line.type === "markdown");
  assert.equal(
    md.map((line) => line.text).join(""),
    "LEO: see the docs (https://example.com/docs) for more",
  );
  const spans = md.flatMap((line) => line.spans ?? []);
  const linkRun = spans.find((span) => span.link);
  assert.ok(linkRun, JSON.stringify(spans));
  assert.ok(linkRun.text.includes("the docs"), JSON.stringify(spans));
  assert.ok(linkRun.text.includes("(https://example.com/docs)"), JSON.stringify(spans));
});

test("flattenDisplay paints a link whose address holds parentheses", () => {
  const lines = flattenDisplay(
    [
      {
        type: "row",
        row: {
          ...row("l5", "assistant", "read [article](https://en.wikipedia.org/wiki/Foo_(bar)) now"),
          done: true,
        },
      },
    ],
    120,
  );
  const text = lines.filter((line) => line.type === "markdown").map((line) => line.text).join("");
  assert.equal(text, "LEO: read article (https://en.wikipedia.org/wiki/Foo_(bar)) now");
  assert.ok(!text.endsWith(")) "), text);
});

test("flattenDisplay drops a link title and paints an email autolink", () => {
  const titled = flattenDisplay(
    [{ type: "row", row: { ...row("l6", "assistant", "see [docs](https://example.com \"Docs\") too"), done: true } }],
    120,
  );
  assert.equal(
    titled.filter((line) => line.type === "markdown").map((line) => line.text).join(""),
    "LEO: see docs (https://example.com) too",
  );

  const email = flattenDisplay(
    [{ type: "row", row: { ...row("l7", "assistant", "mail <name@example.com> today"), done: true } }],
    120,
  );
  const md = email.filter((line) => line.type === "markdown");
  assert.equal(md.map((line) => line.text).join(""), "LEO: mail name@example.com today");
  assert.ok(md.flatMap((line) => line.spans ?? []).some((span) => span.link && span.text === "name@example.com"));
});

test("flattenDisplay paints an autolink once and does not repeat an address label", () => {
  const auto = flattenDisplay(
    [{ type: "row", row: { ...row("l2", "assistant", "open <https://example.com/x> now"), done: true } }],
    80,
  );
  assert.equal(
    auto.filter((line) => line.type === "markdown").map((line) => line.text).join(""),
    "LEO: open https://example.com/x now",
  );

  const same = flattenDisplay(
    [
      {
        type: "row",
        row: { ...row("l3", "assistant", "[https://example.com](https://example.com)"), done: true },
      },
    ],
    80,
  );
  assert.equal(
    same.filter((line) => line.type === "markdown").map((line) => line.text).join(""),
    "LEO: https://example.com",
  );
});

test("flattenDisplay keeps a long link inside a narrow width", () => {
  const text = "read [a long document title here](https://example.com/a/very/long/path) next";
  for (const width of [20, 30]) {
    const lines = flattenDisplay(
      [{ type: "row", row: { ...row("l4", "assistant", text), done: true } }],
      width,
    );
    const md = lines.filter((line) => line.type === "markdown");
    assert.ok(md.every((line) => displayWidth(line.text) <= width), JSON.stringify(md.map((l) => l.text)));
    assert.ok(!md.some((line) => line.text.includes("](")), JSON.stringify(md.map((l) => l.text)));
    for (const line of md) {
      if (!line.spans) continue;
      assert.equal(line.spans.map((span) => span.text).join(""), line.text);
    }
  }
});

test("flattenDisplay paints strikethrough without its markers", () => {
  const lines = flattenDisplay(
    [{ type: "row", row: { ...row("s1", "assistant", "the ~~old~~ value"), done: true } }],
    80,
  );
  const md = lines.filter((line) => line.type === "markdown");
  assert.equal(md.map((line) => line.text).join(""), "LEO: the old value");
  const spans = md.flatMap((line) => line.spans ?? []);
  assert.ok(spans.some((span) => span.strike && span.text === "old"), JSON.stringify(spans));
});

test("flattenDisplay keeps link and strike markers literal inside code", () => {
  const lines = flattenDisplay(
    [{ type: "row", row: { ...row("s2", "assistant", "`[a](b)` and `~~c~~`"), done: true } }],
    80,
  );
  const md = lines.filter((line) => line.type === "markdown");
  assert.equal(md.map((line) => line.text).join(""), "LEO: [a](b) and ~~c~~");
  const spans = md.flatMap((line) => line.spans ?? []);
  const codeRuns = spans.filter((span) => span.code);
  assert.deepEqual(codeRuns.map((span) => span.text), ["[a](b)", "~~c~~"]);
  assert.ok(codeRuns.every((span) => !span.link && !span.strike), JSON.stringify(spans));
});

test("flattenDisplay keeps nested emphasis styled", () => {
  const lines = flattenDisplay(
    [{ type: "row", row: { ...row("n1", "assistant", "**bold *italic* end** and ***both***"), done: true } }],
    120,
  );
  const md = lines.filter((line) => line.type === "markdown");
  const text = md.map((line) => line.text).join("");
  assert.equal(text, "LEO: bold italic end and both");
  const spans = md.flatMap((line) => line.spans ?? []);
  assert.ok(spans.some((span) => span.bold && span.italic && span.text === "italic"), JSON.stringify(spans));
  assert.ok(spans.some((span) => span.bold && span.italic && span.text === "both"), JSON.stringify(spans));
  assert.ok(spans.some((span) => span.bold && !span.italic && span.text === "bold "), JSON.stringify(spans));
});

test("flattenDisplay leaves an unclosed marker and a code block literal", () => {
  const unclosed = flattenDisplay(
    [{ type: "row", row: { ...row("i3", "assistant", "a **bold with no end"), done: true } }],
    80,
  );
  const unclosedText = unclosed.filter((line) => line.type === "markdown").map((line) => line.text).join("");
  assert.equal(unclosedText, "LEO: a **bold with no end");

  const block = flattenDisplay(
    [{ type: "row", row: { ...row("i4", "assistant", "```\nconst x = **a**;\n```"), done: true } }],
    60,
  );
  const blockLines = block.filter((line) => line.type === "markdown");
  assert.ok(blockLines.some((line) => line.text.includes("**a**")), JSON.stringify(blockLines.map((l) => l.text)));
  assert.ok(!blockLines.some((line) => line.spans), JSON.stringify(blockLines.map((l) => l.spans)));
});

test("flattenDisplay keeps a heading and a bullet inside a narrow width", () => {
  const text = "## A heading that is longer than the width\n\n- a bullet item that is longer than the width";
  for (const width of [16, 24]) {
    const lines = flattenDisplay(
      [{ type: "row", row: { ...row("m2", "assistant", text), done: true } }],
      width,
    );
    const texts = lines.filter((line) => line.type === "markdown").map((line) => line.text);
    assert.ok(texts.every((t) => paintedWidth(t) <= width), JSON.stringify(texts));
    assert.ok(!texts.some((t) => t.includes("#")), JSON.stringify(texts));
    assert.ok(texts.some((t) => t.includes("•")), JSON.stringify(texts));
  }
});

test("flattenDisplay paints a plain paragraph unchanged", () => {
  const lines = flattenDisplay(
    [{ type: "row", row: { ...row("m3", "assistant", "Just a sentence, no markdown."), done: true } }],
    40,
  );
  const texts = lines.filter((line) => line.type === "markdown").map((line) => line.text);
  assert.deepEqual(texts, ["LEO: Just a sentence, no markdown."]);
});

test("flattenDisplay keeps a tab-indented line inside the width", () => {
  const lines = flattenDisplay(
    [{ type: "row", row: { ...row("t1", "user", "\tindented line that wraps"), done: true } }],
    20,
  );
  const texts = lines.filter((line) => line.type === "text").map((line) => line.text);
  assert.ok(texts.every((text) => !text.includes("\t")), JSON.stringify(texts));
  assert.ok(texts.every((text) => paintedWidth(text) <= 20), JSON.stringify(texts));
  assert.ok(texts.every((text) => text.trim().length > 0), JSON.stringify(texts));
  assert.ok(texts.some((text) => text.includes("indented")), JSON.stringify(texts));
});

test("wrapSegments and flattenDisplay keep indent attached to overlong tokens", () => {
  assert.deepEqual(wrapSegments("\t" + "x".repeat(25), 20), [
    "        " + "x".repeat(12),
    "x".repeat(13),
  ]);
  const lines = flattenDisplay(
    [{ type: "row", row: { ...row("c1", "assistant", "```\n    " + "a".repeat(25) + "\n```"), done: true } }],
    20,
  );
  const code = lines.filter((line) => line.type === "code" || line.type === "markdown").map((line) => line.text);
  assert.ok(code.length >= 2, JSON.stringify(lines));
  assert.ok(code.every((text) => text.trim().length > 0), JSON.stringify(code));
});

test("markdownLineText measures wide role prefixes by terminal cell width", () => {
  const leading = flattenDisplay(
    [{ type: "row", row: { ...row("a1", "assistant", "---\n\nHello"), done: true } }],
    20,
    { assistant: "助手: " },
  );
  const leadingRule = leading.find((line) => line.type === "markdown" && line.block.kind === "rule");
  assert.ok(leadingRule);
  const rendered = markdownLineText(leadingRule, 20);
  assert.equal(displayWidth(rendered), 20);
});

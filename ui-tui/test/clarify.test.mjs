import test from "node:test";
import assert from "node:assert/strict";

import { createElement } from "react";
import { Box, Text, renderToString } from "ink";

import { clarifyPanel, clarifyReserve, maskSecret } from "../dist/clarify.mjs";

const strings = {
  "ink.clarify.title": "operator input",
  "ink.clarify.secret_title": "protected input",
  "ink.clarify.hint": "enter answers · esc declines",
  "ink.clarify.secret_hint": "hidden as you type · enter submits · esc declines",
  "ink.clarify.options_hint": "↑/↓ choose · enter answers · esc declines",
};
const tr = (key) => strings[key];
const panel = (state, translate = tr) =>
  clarifyPanel({ selected: 0, options: [], text: "", ...state }, translate);
const reserve = (state, width) => clarifyReserve(panel(state), width);

test("no clarify reserves nothing", () => {
  assert.equal(clarifyReserve(null, 80), 0);
});

test("a secret answer masks to one bullet per code point", () => {
  assert.equal(maskSecret(""), "");
  assert.equal(maskSecret("hunter2"), "•••••••");
  assert.equal(maskSecret("pässwörd"), "••••••••");
  assert.ok(!maskSecret("hunter2").includes("h"));
});

test("the reserve grows with wrapped question and answer", () => {
  const short = reserve(
    { question: "which?", options: [], text: "a" },
    80,
  );
  assert.equal(short, 6); // 4 chrome + question + answer
  const long = reserve(
    { question: "q ".repeat(80), options: [], text: "word ".repeat(80) },
    40,
  );
  assert.ok(long > 10, long);
});

test("options are counted as the windowed rows they are", () => {
  const base = reserve({ question: "pick", options: [], text: "" }, 80);
  const two = reserve(
    { question: "pick", options: ["one", "two"], text: "" },
    80,
  );
  assert.equal(two, base + 1); // two option rows replace the one answer row
});

test("a note adds its wrapped rows", () => {
  const without = reserve({ question: "q", options: [], text: "" }, 80);
  const withNote = reserve(
    { question: "q", options: [], text: "", note: "n ".repeat(60) },
    30,
  );
  assert.ok(withNote > without);
});

test("height matches Ink at formatting and wrap boundaries", () => {
  const option = "x".repeat(36);
  const secret = "界".repeat(36);
  const longOption = "x".repeat(200);
  const numbered = "x".repeat(33);
  const many = [...Array(9).fill("offscreen"), numbered, ...Array(7).fill("short")];
  const narrowHints = (key) => key === "ink.clarify.options_hint" ? "choose" : tr(key);
  const cases = [
    [40, { question: "Which?", options: [option] }, tr,
      ["operator input", "Which?", `1. ${option}`, strings["ink.clarify.options_hint"]]],
    [40, { question: "Which?", secret: true, text: secret }, tr,
      ["protected input", "Which?", "•".repeat(36) + "▌", strings["ink.clarify.secret_hint"]]],
    [80, { question: "Which?", options: [longOption] }, tr,
      ["operator input", "Which?", `1. ${"x".repeat(80)}…`, strings["ink.clarify.options_hint"]]],
    [40, { question: "👨‍👩‍👧‍👦".repeat(19) }, tr,
      ["operator input", "👨‍👩‍👧‍👦".repeat(19), "▌", strings["ink.clarify.hint"]]],
    [40, { question: "हिंदी".repeat(50) }, tr,
      ["operator input", "हिंदी".repeat(50), "▌", strings["ink.clarify.hint"]]],
    [80, { question: "a\nb\nc" }, tr,
      ["operator input", "a b c", "▌", strings["ink.clarify.hint"]]],
    [40, { question: "Which?", options: many, selected: 16 }, narrowHints,
      ["operator input", "Which?", `10. ${numbered}`,
        ...Array.from({ length: 7 }, (_, i) => `${i + 11}. short`), "choose"]],
    [32, { question: "", note: "retry later" }, () => "请输入操作".repeat(4),
      ["请输入操作".repeat(4), "", "▌", "retry later", "请输入操作".repeat(4)]],
  ];
  for (const [width, state, translate, expectedLines] of cases) {
    const view = panel(state, translate);
    const expected = renderToString(createElement(Box,
      { width, paddingX: 1, borderStyle: "round", flexDirection: "column" },
      expectedLines.map((line, key) => createElement(Text, { key }, line)),
    ), { columns: width });
    assert.equal(clarifyReserve(view, width), expected.split("\n").length, expected);
  }
});

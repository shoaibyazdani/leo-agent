import test from "node:test";
import assert from "node:assert/strict";

import { clarifyReserve, maskSecret } from "../dist/clarify.mjs";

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
  const short = clarifyReserve(
    { question: "which?", options: [], text: "a" },
    80,
  );
  assert.equal(short, 6); // 4 chrome + question + answer
  const long = clarifyReserve(
    { question: "q ".repeat(80), options: [], text: "word ".repeat(80) },
    40,
  );
  assert.ok(long > 10, long);
});

test("options are counted as the windowed rows they are", () => {
  const base = clarifyReserve({ question: "pick", options: [], text: "" }, 80);
  const two = clarifyReserve(
    { question: "pick", options: ["one", "two"], text: "" },
    80,
  );
  assert.equal(two, base + 1); // two option rows replace the one answer row
});

test("a note adds its wrapped rows", () => {
  const without = clarifyReserve({ question: "q", options: [], text: "" }, 80);
  const withNote = clarifyReserve(
    { question: "q", options: [], text: "", note: "n ".repeat(60) },
    30,
  );
  assert.ok(withNote > without);
});

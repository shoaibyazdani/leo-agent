import test from "node:test";
import assert from "node:assert/strict";

import { removeLastCodePoint } from "../dist/editing.mjs";

test("backspacing an emoji removes the whole character", () => {
  assert.equal(removeLastCodePoint("hi 👋"), "hi ");
  assert.equal(removeLastCodePoint("👋"), "");
  assert.equal(removeLastCodePoint("a𝄞b"), "a𝄞");
});

test("plain ASCII and empty strings behave as before", () => {
  assert.equal(removeLastCodePoint("hello"), "hell");
  assert.equal(removeLastCodePoint("x"), "");
  assert.equal(removeLastCodePoint(""), "");
});

test("accented and Arabic text loses one code point", () => {
  assert.equal(removeLastCodePoint("café"), "caf");
  assert.equal(removeLastCodePoint("مرحبا"), "مرحب");
});

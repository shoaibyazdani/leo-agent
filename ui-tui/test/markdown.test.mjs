import test from "node:test";
import assert from "node:assert/strict";

import { parseMarkdown, parseMarkdownMemo } from "../dist/markdown.mjs";

test("paragraphs split on blank lines and the last block is live", () => {
  const blocks = parseMarkdown("hello\n\nworld");
  assert.deepEqual(
    blocks.map((block) => [block.kind, block.text, block.id, block.live]),
    [
      ["paragraph", "hello", "b0", false],
      ["paragraph", "world", "b1", true],
    ],
  );
});

test("ids stay stable as the stream grows", () => {
  const first = parseMarkdown("hello");
  const later = parseMarkdown("hello\n\nworld");
  assert.equal(first[0].id, later[0].id);
  assert.equal(first[0].text, later[0].text);
  assert.equal(later[1].id, "b1");
});

test("headings, rules, quotes and lists are grouped", () => {
  const blocks = parseMarkdown(
    "# Title\n> one\n> two\n- a\n- b\n---\nplain",
  );
  assert.deepEqual(
    blocks.map((block) => [block.kind, block.text, block.level]),
    [
      ["heading", "Title", 1],
      ["quote", "one\ntwo", undefined],
      ["list", "- a\n- b", undefined],
      ["rule", "", undefined],
      ["paragraph", "plain", undefined],
    ],
  );
});

test("a fenced code block keeps its body and language", () => {
  const closed = parseMarkdown("```python\nprint(1)\n```\nafter");
  assert.equal(closed[0].kind, "code");
  assert.equal(closed[0].language, "python");
  assert.equal(closed[0].text, "print(1)");
  assert.equal(closed[0].live, false);
  assert.equal(closed[1].kind, "paragraph");
});

test("an unclosed fence stays live and is not mistaken for a paragraph", () => {
  const blocks = parseMarkdown("```sh\necho hi");
  assert.equal(blocks.length, 1);
  assert.equal(blocks[0].kind, "code");
  assert.equal(blocks[0].live, true);
  assert.equal(blocks[0].text, "echo hi");
});

test("a completed message has no live block, even an unclosed fence", () => {
  const blocks = parseMarkdown("```sh\necho hi", { live: false });
  assert.equal(blocks.length, 1);
  assert.equal(blocks[0].live, false);
  assert.equal(parseMarkdown("done", { live: false })[0].live, false);
});

test("only the final block is live while streaming", () => {
  const blocks = parseMarkdown("hello\n\nworld");
  assert.deepEqual(blocks.map((block) => block.live), [false, true]);
});

test("fence info strings with attributes still open a code block", () => {
  const blocks = parseMarkdown("```python title=x\nprint(1)\n```\nafter");
  assert.equal(blocks[0].kind, "code");
  assert.equal(blocks[0].language, "python");
  assert.equal(blocks[1].kind, "paragraph");
});

test("a loose list stays one block", () => {
  const blocks = parseMarkdown("- a\n\n- b");
  assert.equal(blocks.length, 1);
  assert.equal(blocks[0].kind, "list");
  assert.equal(blocks[0].text, "- a\n\n- b");
});

test("an empty buffer has no blocks", () => {
  assert.deepEqual(parseMarkdown("   \n\n"), []);
});

test("the memo reuses a parse for the same text and liveness", () => {
  assert.equal(parseMarkdownMemo("hello"), parseMarkdownMemo("hello"));
  assert.notEqual(
    parseMarkdownMemo("hello"),
    parseMarkdownMemo("hello", { live: false }),
  );
});

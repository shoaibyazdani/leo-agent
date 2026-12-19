import test from "node:test";
import assert from "node:assert/strict";

import { formatTemplate, makeTranslator } from "../dist/i18n.mjs";

test("formatTemplate fills known placeholders and keeps unknown ones", () => {
  assert.equal(
    formatTemplate("resumed {id} in {where}", { id: "conv_1" }),
    "resumed conv_1 in {where}",
  );
  assert.equal(formatTemplate("plain"), "plain");
  assert.equal(formatTemplate("{n}", { n: 0 }), "0");
});

test("makeTranslator uses the catalog and falls back to the key", () => {
  const tr = makeTranslator({
    language: "en",
    fallback: "en",
    languages: ["en"],
    strings: { "ink.status.ready": "ready", "ink.count": "{count} items" },
  });
  assert.equal(tr("ink.status.ready"), "ready");
  assert.equal(tr("ink.count", { count: 3 }), "3 items");
  assert.equal(tr("ink.missing"), "ink.missing");
});

test("a missing catalog still returns keys, never undefined", () => {
  const tr = makeTranslator(undefined);
  assert.equal(tr("ink.status.ready"), "ink.status.ready");
});

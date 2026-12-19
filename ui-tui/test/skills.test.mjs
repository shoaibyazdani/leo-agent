import test from "node:test";
import assert from "node:assert/strict";

import { filterSkills, skillInsertText, skillLine } from "../dist/skills.mjs";

const rows = [
  { name: "deploy", category: "ops", description: "Ship it", enabled: true },
  { name: "memory-search", category: "memory", description: "Find notes", enabled: false },
  { name: "review", category: "code", description: "Review a diff" },
];

test("filterSkills matches name, category and description", () => {
  assert.deepEqual(filterSkills(rows, "").map((row) => row.name), [
    "deploy",
    "memory-search",
    "review",
  ]);
  assert.deepEqual(filterSkills(rows, "MEM").map((row) => row.name), ["memory-search"]);
  assert.deepEqual(filterSkills(rows, "diff").map((row) => row.name), ["review"]);
  assert.deepEqual(filterSkills(rows, "zzz"), []);
});

test("a chosen skill only fills the composer", () => {
  assert.equal(skillInsertText(rows[0]), "/deploy ");
});

test("a row line names category and disabled state", () => {
  assert.equal(skillLine(rows[0]), "deploy · ops");
  assert.equal(skillLine(rows[1]), "memory-search · memory · disabled");
});

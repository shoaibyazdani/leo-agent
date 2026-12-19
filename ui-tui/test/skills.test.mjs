import test from "node:test";
import assert from "node:assert/strict";

import {
  filterSkills,
  isSelectableSkill,
  skillInsertText,
  skillLine,
  skillState,
} from "../dist/skills.mjs";

const rows = [
  { name: "deploy", category: "ops", description: "Ship it", enabled: true },
  { name: "memory-search", category: "memory", description: "Find notes", enabled: false },
  { name: "review", category: "code", description: "Review a diff" },
  { name: "old", category: "code", enabled: true, status: "archived" },
];

test("filterSkills matches name, category and description", () => {
  assert.deepEqual(filterSkills(rows, "").map((row) => row.name), [
    "deploy",
    "memory-search",
    "review",
    "old",
  ]);
  assert.deepEqual(filterSkills(rows, "MEM").map((row) => row.name), ["memory-search"]);
  assert.deepEqual(filterSkills(rows, "diff").map((row) => row.name), ["review"]);
  assert.deepEqual(filterSkills(rows, "zzz"), []);
});

test("only enabled, non-archived skills are insertable", () => {
  assert.equal(isSelectableSkill(rows[0]), true);
  assert.equal(isSelectableSkill(rows[1]), false);
  assert.equal(isSelectableSkill(rows[2]), true);
  assert.equal(isSelectableSkill(rows[3]), false);
  assert.equal(skillState(rows[1]), "disabled");
  assert.equal(skillState(rows[3]), "archived");
  assert.equal(skillState(rows[0]), "");
});

test("a chosen skill only fills the composer", () => {
  assert.equal(skillInsertText(rows[0]), "/deploy ");
});

test("the line carries no untranslated state word", () => {
  assert.equal(skillLine(rows[0]), "deploy · ops");
  assert.equal(skillLine({ name: "bare" }), "bare");
  assert.equal(skillLine(rows[1]), "memory-search · memory");
});

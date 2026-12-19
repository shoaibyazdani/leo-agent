import test from "node:test";
import assert from "node:assert/strict";

import {
  allIncluded,
  canConfirmSelection,
  isAllowChoice,
  jobNumbers,
  needsJobSelection,
  toggleIncluded,
} from "../dist/approval.mjs";

test("job numbers prefer the server index and fall back to position", () => {
  assert.deepEqual(jobNumbers([{ index: 3 }, { name: "b" }, { index: 7 }]), [3, 2, 7]);
  assert.deepEqual(jobNumbers([]), []);
  assert.deepEqual(jobNumbers([{ index: 0 }, { index: "2" }]), [1, 2]);
});

test("only allow choices need a job selection", () => {
  assert.equal(isAllowChoice("once"), true);
  assert.equal(isAllowChoice("session"), true);
  assert.equal(isAllowChoice("deny"), false);
  assert.equal(isAllowChoice("reject_all"), false);
  assert.equal(isAllowChoice("no"), false);
  assert.equal(needsJobSelection([{}, {}], "once"), true);
  assert.equal(needsJobSelection([{}], "once"), false);
  assert.equal(needsJobSelection([{}, {}], "deny"), false);
});

test("include toggling stays sorted and unique", () => {
  let included = [];
  included = toggleIncluded(included, 3);
  included = toggleIncluded(included, 1);
  included = toggleIncluded(included, 3);
  assert.deepEqual(included, [1]);
  assert.deepEqual(toggleIncluded(included, 2), [1, 2]);
});

test("select all/none and confirmation guard", () => {
  assert.deepEqual(allIncluded([3, 1, 2], true), [1, 2, 3]);
  assert.deepEqual(allIncluded([3, 1, 2], false), []);
  assert.equal(canConfirmSelection([]), false);
  assert.equal(canConfirmSelection([2]), true);
});

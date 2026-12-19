import test from "node:test";
import assert from "node:assert/strict";

import {
  allIncluded,
  canConfirmSelection,
  isAllowChoice,
  isPendingJob,
  jobNumbers,
  needsJobSelection,
  pendingJobNumbers,
  toggleIncluded,
} from "../dist/approval.mjs";

test("job numbers trust the server list only when every row has an index", () => {
  assert.deepEqual(jobNumbers([{ index: 3 }, { index: 1 }]), [3, 1]);
  assert.deepEqual(jobNumbers([{ index: 2 }, { index: 2 }]), [2, 2]);
  // One missing index falls back for the whole list: never mix schemes.
  assert.deepEqual(jobNumbers([{ index: 3 }, { name: "b" }, { index: 7 }]), [1, 2, 3]);
  assert.deepEqual(jobNumbers([]), []);
  assert.deepEqual(jobNumbers([{ index: 0 }, { index: "2" }]), [1, 2]);
});

test("resolved jobs are not pending and never enter the default include", () => {
  assert.equal(isPendingJob({}), true);
  assert.equal(isPendingJob({ status: "pending" }), true);
  assert.equal(isPendingJob({ status: "approved" }), false);
  assert.equal(isPendingJob({ status: "denied" }), false);
  const jobs = [
    { index: 1, status: "pending" },
    { index: 2, status: "approved" },
    { index: 3, status: "pending" },
  ];
  assert.deepEqual(pendingJobNumbers(jobs), [1, 3]);
  assert.deepEqual(pendingJobNumbers([{}, { status: "expired" }]), [1]);
});

test("only allow choices need a job selection", () => {
  assert.equal(isAllowChoice("once"), true);
  assert.equal(isAllowChoice("session"), true);
  assert.equal(isAllowChoice("deny"), false);
  assert.equal(isAllowChoice("reject_all"), false);
  assert.equal(isAllowChoice("no"), false);
  // Even one job must name its include: the server validates any non-empty list.
  assert.equal(needsJobSelection([{}], "once"), true);
  assert.equal(needsJobSelection([{}, {}], "once"), true);
  assert.equal(needsJobSelection([], "once"), false);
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

import test from "node:test";
import assert from "node:assert/strict";

import {
  clampIndex,
  moveSelection,
  pickAt,
  windowAround,
} from "../dist/picker.mjs";

test("clampIndex bounds and floors", () => {
  assert.equal(clampIndex(-4, 3), 0);
  assert.equal(clampIndex(9, 3), 2);
  assert.equal(clampIndex(1.9, 3), 1);
  assert.equal(clampIndex(2, 0), 0);
});

test("moveSelection wraps in both directions", () => {
  assert.equal(moveSelection(0, -1, 3), 2);
  assert.equal(moveSelection(2, 1, 3), 0);
  assert.equal(moveSelection(1, 1, 3), 2);
  assert.equal(moveSelection(5, 1, 0), 0);
});

test("windowAround keeps the selection visible and clamps at the edges", () => {
  const items = Array.from({ length: 10 }, (_, index) => index);
  assert.deepEqual(windowAround(items, 0, 4).rows, [0, 1, 2, 3]);
  assert.deepEqual(windowAround(items, 5, 4).rows, [3, 4, 5, 6]);
  const last = windowAround(items, 9, 4);
  assert.deepEqual(last.rows, [6, 7, 8, 9]);
  assert.equal(last.offset, 6);
  assert.deepEqual(windowAround(items, 3, 50).rows, items);
  assert.deepEqual(windowAround([], 0, 4), { rows: [], offset: 0 });
});

test("pickAt never invents an item", () => {
  assert.equal(pickAt(["a", "b"], 1), "b");
  assert.equal(pickAt(["a", "b"], 20), "b");
  assert.equal(pickAt([], 0), undefined);
});

test("completion selection past the first eight rows stays visible and accepted", () => {
  const completions = Array.from({ length: 12 }, (_, index) => ({
    name: `command-${index}`,
  }));
  const selected = 9;
  const view = windowAround(completions, selected, 8);

  assert.deepEqual(view.rows, completions.slice(4, 12));
  assert.equal(view.rows[selected - view.offset], completions[selected]);
  assert.equal(pickAt(completions, selected), completions[selected]);
});

test("approval lists keep their selected row visible on a short terminal", () => {
  const choices = Array.from({ length: 12 }, (_, index) => `choice-${index}`);
  const jobs = Array.from({ length: 12 }, (_, index) => index + 1);
  const choiceView = windowAround(choices, 10, 3);
  const jobView = windowAround(jobs, 8, 3);

  assert.deepEqual(choiceView.rows, ["choice-9", "choice-10", "choice-11"]);
  assert.deepEqual(jobView.rows, [8, 9, 10]);
  assert.equal(choiceView.rows[10 - choiceView.offset], choices[10]);
  assert.equal(jobView.rows[8 - jobView.offset], jobs[8]);
});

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

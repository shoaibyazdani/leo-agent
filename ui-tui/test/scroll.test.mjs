import test from "node:test";
import assert from "node:assert/strict";

import {
  bottomOffset,
  isPinned,
  scrollBy,
  scrollbar,
  viewport,
} from "../dist/scroll.mjs";

test("viewport clamps to the real range", () => {
  assert.deepEqual(viewport(100, 10, 500), {
    total: 100,
    height: 10,
    maxOffset: 90,
    offset: 90,
  });
  assert.equal(viewport(5, 10, 3).maxOffset, 0);
  assert.equal(viewport(0, 0, 0).height, 1);
  assert.equal(viewport(10, 5, -4).offset, 0);
});

test("page scrolling stops at both ends", () => {
  assert.equal(scrollBy(100, 10, 0, -5), 0);
  assert.equal(scrollBy(100, 10, 0, 10), 10);
  assert.equal(scrollBy(100, 10, 85, 10), 90);
  assert.equal(bottomOffset(100, 10), 90);
  assert.equal(isPinned(100, 10, 90), true);
  assert.equal(isPinned(100, 10, 89), false);
});

test("the scrollbar is absent when everything fits", () => {
  assert.equal(scrollbar(8, 10, 0), null);
});

test("the thumb grows with the view and travels to the bottom", () => {
  const top = scrollbar(100, 10, 0);
  assert.deepEqual(top, { track: 10, thumbStart: 0, thumbSize: 1 });
  const middle = scrollbar(100, 10, 45);
  assert.equal(middle.thumbSize, 1);
  assert.equal(middle.thumbStart, 5);
  const bottom = scrollbar(100, 10, 90);
  assert.equal(bottom.thumbStart, 9);

  const half = scrollbar(20, 10, 0);
  assert.equal(half.thumbSize, 5);
  assert.equal(scrollbar(20, 10, 10).thumbStart, 5);
});

import test from "node:test";
import assert from "node:assert/strict";

import { todoLines, todoSummary } from "../dist/todo.mjs";

const task = (over = {}) => ({
  id: "t1",
  status: "running",
  plan: ["one", "two", "three", "four", "five", "six"],
  current_step: 3,
  ...over,
});

test("the window follows the active step", () => {
  const lines = todoLines(task(), 3);
  assert.deepEqual(lines.map((line) => line.text), ["three", "four", "five"]);
  assert.deepEqual(lines.map((line) => line.mark), ["✓", "▸", "○"]);
});

test("window clamps at both ends", () => {
  assert.deepEqual(
    todoLines(task({ current_step: 0 }), 3).map((line) => line.index),
    [0, 1, 2],
  );
  assert.deepEqual(
    todoLines(task({ current_step: 5 }), 3).map((line) => line.index),
    [3, 4, 5],
  );
});

test("a short plan is shown whole and a completed task is all done", () => {
  assert.equal(todoLines(task({ plan: ["a", "b"], current_step: 0 })).length, 2);
  assert.deepEqual(
    todoLines(task({ status: "completed", current_step: 0 })).map((line) => line.mark),
    ["✓", "✓", "✓", "✓", "✓"],
  );
});

test("a failed step is never shown active", () => {
  const lines = todoLines(
    task({ status: "failed", plan: ["a", "b", "c"], current_step: 1 }),
    3,
  );
  assert.deepEqual(lines.map((line) => line.mark), ["✓", "✗", "○"]);
});

test("empty plans and summaries degrade safely", () => {
  assert.deepEqual(todoLines(null), []);
  assert.deepEqual(todoLines(task({ plan: [] })), []);
  assert.equal(todoSummary(null), "");
  assert.equal(todoSummary(task()), "running · 3/6");
  assert.equal(todoSummary(task({ objective: "Ship it" })), "Ship it · running · 3/6");
});

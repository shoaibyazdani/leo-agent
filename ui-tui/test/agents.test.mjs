import test from "node:test";
import assert from "node:assert/strict";

import {
  agentLine,
  buildAgentTree,
  filterAgents,
} from "../dist/agents.mjs";

const nodes = [
  { id: "r1", task_id: "t1", agent_id: "planner", status: "completed", started_at: "3" },
  { id: "r2", task_id: "t2", parent_task_id: "t1", agent_id: "reviewer", status: "running", started_at: "2" },
  { id: "r3", task_id: "t3", parent_task_id: "t2", agent_id: "coder", status: "running", started_at: "1" },
  { id: "r4", task_id: "t4", parent_task_id: "missing", agent_id: "orphan", status: "failed", started_at: "4" },
];

test("the tree rolls up descendants and running counts", () => {
  const rows = buildAgentTree(nodes);
  const byId = new Map(rows.map((row) => [row.id, row]));
  assert.equal(rows.length, 4);
  assert.equal(byId.get("r1").depth, 0);
  assert.equal(byId.get("r1").descendants, 2);
  assert.equal(byId.get("r1").running, 2);
  assert.equal(byId.get("r2").depth, 1);
  assert.equal(byId.get("r2").descendants, 1);
  assert.equal(byId.get("r3").depth, 2);
  assert.equal(byId.get("r4").depth, 0);
});

test("multiple runs of one task fold into the newest row", () => {
  const rows = buildAgentTree([
    { id: "new", task_id: "t1", agent_id: "planner", status: "running", started_at: "2" },
    { id: "old", task_id: "t1", agent_id: "planner", status: "completed", started_at: "1" },
    { id: "child", task_id: "t2", parent_task_id: "t1", agent_id: "coder", status: "running", started_at: "0" },
  ]);
  assert.deepEqual(rows.map((row) => row.id), ["new", "child"]);
  assert.equal(rows[0].run_count, 2);
  assert.equal(rows[0].descendants, 1);
});

test("a cycle is shown once instead of looping or vanishing", () => {
  const rows = buildAgentTree([
    { id: "a", task_id: "ta", parent_task_id: "tb", agent_id: "a", status: "running" },
    { id: "b", task_id: "tb", parent_task_id: "ta", agent_id: "b", status: "running" },
  ]);
  assert.deepEqual(rows.map((row) => row.id).sort(), ["a", "b"]);
  assert.ok(rows.every((row) => row.descendants <= rows.length - 1));
});

test("filter matches agent, label and status", () => {
  const rows = buildAgentTree(nodes);
  assert.deepEqual(filterAgents(rows, "review").map((row) => row.id), ["r2"]);
  assert.deepEqual(
    filterAgents(rows, "running").map((row) => row.id).sort(),
    ["r2", "r3"],
  );
  assert.deepEqual(filterAgents(rows, "failed").map((row) => row.id), ["r4"]);
  assert.equal(filterAgents(rows, "").length, rows.length);
});

test("agentLine indents and names the rollup", () => {
  const rows = buildAgentTree(nodes);
  const root = rows.find((row) => row.id === "r1");
  assert.match(agentLine(root), /^planner \[completed\] · ⧉2 · 2 running$/);
  const child = rows.find((row) => row.id === "r2");
  assert.match(agentLine(child), /^  reviewer \[running\] · ⧉1 · 2 running$/);
  assert.match(
    agentLine({ ...root, label: "job t1", run_count: 2 }),
    /^planner \[completed\] · job t1 · ×2 · ⧉2 · 2 running$/,
  );
});

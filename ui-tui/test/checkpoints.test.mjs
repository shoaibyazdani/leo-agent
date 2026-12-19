import test from "node:test";
import assert from "node:assert/strict";

import { checkpointLine, pickCheckpoint } from "../dist/checkpoints.mjs";

test("pickCheckpoint is 1-based and bounded", () => {
  const rows = [{ id: 7 }, { id: 9 }];
  assert.deepEqual(pickCheckpoint(rows, 1), { id: 7 });
  assert.deepEqual(pickCheckpoint(rows, "2"), { id: 9 });
  assert.equal(pickCheckpoint(rows, 0), undefined);
  assert.equal(pickCheckpoint(rows, 3), undefined);
  assert.equal(pickCheckpoint(rows, "x"), undefined);
});

test("checkpointLine numbers rows and falls back to the created time", () => {
  assert.equal(
    checkpointLine({ label: "before edit", upto_message_id: 42 }, 0),
    "1. before edit (#42)",
  );
  assert.equal(
    checkpointLine({ created_at: "2026-12-19T10:00:00Z", upto_message_id: 7 }, 2),
    "3. 2026-12-19T10:00:00Z (#7)",
  );
  assert.equal(checkpointLine({ upto_message_id: 1 }, 0), "1. checkpoint (#1)");
});

import test from "node:test";
import assert from "node:assert/strict";
import { classifySubmit, isSubmitBlocked } from "../dist/submission.mjs";

test("only prompts are blocked during a turn", () => {
  for (const text of ["hello", "/help", "/unknown", "/resume nope",
    "/rollback x", "/quit now", "/checkpoint a\nb", "/skills argument"]) {
    const command = classifySubmit(text);
    assert.equal(command.kind, "prompt", text);
    assert.equal(isSubmitBlocked(command, true), true, text);
    assert.equal(isSubmitBlocked(command, false), false, text);
  }
});

test("locally handled commands stay available while busy", () => {
  for (const [text, kind, arg] of [
    ["  ", "empty"], ["/quit", "quit"], ["/exit", "quit"],
    ["/clear", "clear"], ["/new", "new"], ["/checkpoints", "checkpoints"],
    ["/skills", "skills"], ["/plugins", "plugins"], ["/agents", "agents"],
    ["/resume", "resume"], [" /resume 3 ", "resume", "3"],
    ["/checkpoint", "checkpoint"], ["/checkpoint Fix it", "checkpoint", "Fix it"],
    ["/rewind", "rewind"], ["/rewind 12", "rewind", "12"],
    ["/rollback", "rewind"], ["/rollback 4", "rewind", "4"],
  ]) {
    const command = classifySubmit(text);
    assert.equal(command.kind, kind, text);
    assert.equal(command.argument, arg, text);
    assert.equal(isSubmitBlocked(command, true), false, text);
    assert.equal(isSubmitBlocked(command, false), false, text);
  }
});

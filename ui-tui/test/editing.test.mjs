import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";
import React from "react";
import { render, useInput, useStdin } from "ink";

import {
  createTerminalBackspaceTracker,
  editComposer,
  hasInkInputEmitter,
  removeLastCodePoint,
  stepHistory,
} from "../dist/editing.mjs";

test("backspacing an emoji removes the whole character", () => {
  assert.equal(removeLastCodePoint("hi 👋"), "hi ");
  assert.equal(removeLastCodePoint("👋"), "");
  assert.equal(removeLastCodePoint("a𝄞b"), "a𝄞");
});

test("plain ASCII and empty strings behave as before", () => {
  assert.equal(removeLastCodePoint("hello"), "hell");
  assert.equal(removeLastCodePoint("x"), "");
  assert.equal(removeLastCodePoint(""), "");
});

test("accented and Arabic text loses one code point", () => {
  assert.equal(removeLastCodePoint("café"), "caf");
  assert.equal(removeLastCodePoint("مرحبا"), "مرحب");
});

test("typing at the cursor inserts without overwriting the suffix", () => {
  const start = { text: "helo", cursor: 4 };
  const left = editComposer(start, "left");
  assert.deepEqual(left, { text: "helo", cursor: 3 });
  const fixed = editComposer(left, { insert: "l" });
  assert.deepEqual(fixed, { text: "hello", cursor: 4 });
  assert.deepEqual(editComposer(fixed, "right"), { text: "hello", cursor: 5 });
  assert.deepEqual(editComposer(left, { insert: "\n" }), { text: "hel\no", cursor: 4 });
});

test("movement and deletion stop at their respective ends", () => {
  const start = { text: "ab", cursor: 0 };
  const end = { text: "ab", cursor: 2 };
  assert.deepEqual(editComposer(start, "left"), start);
  assert.deepEqual(editComposer(start, "backspace"), start);
  assert.deepEqual(editComposer(end, "right"), end);
  assert.deepEqual(editComposer(end, "delete"), end);
  assert.deepEqual(editComposer(start, "delete"), { text: "b", cursor: 0 });
  assert.deepEqual(editComposer(end, "backspace"), { text: "a", cursor: 1 });
  assert.deepEqual(editComposer(start, { insert: "hi" }), { text: "hiab", cursor: 2 });
  assert.deepEqual(editComposer(end, { insert: "!" }), { text: "ab!", cursor: 3 });
});

test("movement, backspace and forward delete preserve Unicode code points", () => {
  const before = { text: "a👋b", cursor: 1 };
  const after = { text: "a👋b", cursor: 3 };
  assert.deepEqual(editComposer(before, "right"), after);
  assert.deepEqual(editComposer(after, "left"), before);
  assert.deepEqual(editComposer(before, "delete"), { text: "ab", cursor: 1 });
  assert.deepEqual(editComposer(after, "backspace"), { text: "ab", cursor: 1 });
});

test("word deletion keeps the suffix and replacements reset the cursor", () => {
  const mid = { text: "one two!", cursor: 7 };
  assert.deepEqual(editComposer(mid, "deleteWord"), { text: "one!", cursor: 3 });
  assert.deepEqual(editComposer(mid, { replace: "/help " }), { text: "/help ", cursor: 6 });
  assert.deepEqual(editComposer(mid, { replace: "" }), { text: "", cursor: 0 });
});

test("terminal backspace tracker distinguishes DEL from forward delete and disposes cleanly", () => {
  const emitter = new EventEmitter();
  const observed = [];
  emitter.on("input", (raw) => {
    observed.push({ raw, action: tracker.resolveDeleteAction({ delete: true }) });
  });

  const tracker = createTerminalBackspaceTracker(emitter);
  assert.equal(tracker.supported, true);
  assert.equal(hasInkInputEmitter(emitter), true);

  emitter.emit("input", "\x7f");
  emitter.emit("input", "\x1b[3~");
  assert.deepEqual(observed, [
    { raw: "\x7f", action: "backspace" },
    { raw: "\x1b[3~", action: "delete" },
  ]);
  assert.equal(tracker.resolveDeleteAction({ backspace: true, delete: false }), "backspace");

  tracker.dispose();
  assert.equal(emitter.listenerCount("input"), 1);
});

test("terminal backspace tracker degrades gracefully when internal_eventEmitter is absent or changed", () => {
  for (const invalid of [undefined, null, {}, { prependListener: () => {} }, { off: () => {} }]) {
    assert.equal(hasInkInputEmitter(invalid), false);
    const tracker = createTerminalBackspaceTracker(invalid);
    assert.equal(tracker.supported, false);
    assert.equal(tracker.resolveDeleteAction({ delete: true }), "backspace");
    assert.equal(tracker.resolveDeleteAction({ backspace: true }), "backspace");
    assert.doesNotThrow(() => tracker.dispose());
  }

  // Supports emitters exposing only removeListener (without off).
  let removed = false;
  let listener = null;
  const legacyEmitter = {
    prependListener(_event, fn) {
      listener = fn;
    },
    removeListener(_event, fn) {
      if (fn === listener) removed = true;
    },
  };
  const tracker = createTerminalBackspaceTracker(legacyEmitter);
  assert.equal(tracker.supported, true);
  listener("\x1b[3~");
  assert.equal(tracker.resolveDeleteAction({ delete: true }), "delete");
  tracker.dispose();
  assert.equal(removed, true);
});

test("Ink contract: useStdin exposes internal_eventEmitter for Backspace vs Delete disambiguation", async () => {
  const stdin = new PassThrough();
  stdin.isTTY = true;
  stdin.setRawMode = () => stdin;
  stdin.ref = () => stdin;
  stdin.unref = () => stdin;
  const stdout = new PassThrough();
  stdout.columns = 80;
  stdout.rows = 24;

  let trackerSupported = null;
  const actions = [];

  function Probe() {
    const stdinContext = useStdin();
    const trackerRef = React.useRef(null);
    React.useEffect(() => {
      const tracker = createTerminalBackspaceTracker(stdinContext?.internal_eventEmitter);
      trackerSupported = tracker.supported;
      trackerRef.current = tracker;
      return () => {
        tracker.dispose();
        trackerRef.current = null;
      };
    }, [stdinContext?.internal_eventEmitter]);

    useInput((_chunk, key) => {
      if (key.backspace || key.delete) {
        actions.push(trackerRef.current?.resolveDeleteAction(key) ?? "backspace");
      }
    });

    return null;
  }

  const instance = render(React.createElement(Probe), { stdin, stdout, debug: true });
  try {
    await new Promise((resolve) => setTimeout(resolve, 25));
    assert.equal(
      trackerSupported,
      true,
      "Ink's useStdin().internal_eventEmitter API disappeared or changed shape; update composer Backspace/Delete handling",
    );

    stdin.write("\x7f");
    stdin.write("\x1b[3~");
    await new Promise((resolve) => setTimeout(resolve, 25));

    assert.deepEqual(
      actions,
      ["backspace", "delete"],
      "Ink's internal_eventEmitter no longer emits raw '\\x7f' / '\\x1b[3~' before useInput",
    );
  } finally {
    instance.unmount();
  }
});



test("stepHistory preserves single-line and multi-line drafts across up/down", () => {
  const history = ["first prompt", "second prompt"];

  for (const draft of ["draft not sent", "line one\nline two"]) {
    const start = { historyIndex: -1, draft: "", text: draft };
    const up1 = stepHistory(start, history, "up");
    assert.deepEqual(up1, { historyIndex: 1, draft, text: "second prompt" });

    const up2 = stepHistory(up1, history, "up");
    assert.deepEqual(up2, { historyIndex: 0, draft, text: "first prompt" });

    // Pressing Up at the oldest entry does not overwrite the saved draft.
    const up3 = stepHistory(up2, history, "up");
    assert.deepEqual(up3, { historyIndex: 0, draft, text: "first prompt" });

    const down1 = stepHistory(up3, history, "down");
    assert.deepEqual(down1, { historyIndex: 1, draft, text: "second prompt" });

    const down2 = stepHistory(down1, history, "down");
    assert.deepEqual(down2, { historyIndex: -1, draft: "", text: draft });
    assert.equal(editComposer({ text: down2.text, cursor: 0 }, { replace: down2.text }).cursor, draft.length);
  }
});

test("stepHistory returns empty when draft was empty and ignores down when not browsing", () => {
  const history = ["only prompt"];
  const start = { historyIndex: -1, draft: "", text: "" };
  assert.deepEqual(stepHistory(start, history, "down"), start);

  const up = stepHistory(start, history, "up");
  assert.deepEqual(up, { historyIndex: 0, draft: "", text: "only prompt" });
  assert.deepEqual(stepHistory(up, history, "down"), start);
  assert.deepEqual(stepHistory(start, [], "up"), start);
});

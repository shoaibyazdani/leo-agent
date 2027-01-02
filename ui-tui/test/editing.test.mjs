import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";
import React from "react";
import { render, useInput, useStdin } from "ink";

import {
  createTerminalBackspaceTracker,
  editComposer,
  editComposerHistory,
  hasInkInputEmitter,
  moveVertical,
  removeLastGrapheme,
  stepHistory,
} from "../dist/editing.mjs";

test("moveVertical steps across multiline drafts by grapheme column and signals history at edges", () => {
  // Single line falls straight through to history.
  assert.equal(moveVertical({ text: "one", cursor: 2 }, "up"), null);
  assert.equal(moveVertical({ text: "one", cursor: 2 }, "down"), null);

  // 3-line draft with CRLF and shorter middle line clamps cleanly.
  const text = "first line\r\nhi\r\nthird line";
  assert.equal(moveVertical({ text, cursor: 6 }, "up"), null);
  const toMiddle = moveVertical({ text, cursor: 6 }, "down");
  assert.equal(toMiddle, 14); // end of "hi"
  const toThird = moveVertical({ text, cursor: toMiddle }, "down");
  assert.equal(toThird, 18); // "th" of "third line"
  assert.equal(moveVertical({ text, cursor: toThird }, "down"), null);
  assert.equal(moveVertical({ text, cursor: toThird }, "up"), 14);

  // Grapheme clusters (emoji + combining accent) are counted as one column and never split.
  const emoji = "a\u{1F600}b\ne\u0301xy";
  const downFromB = moveVertical({ text: emoji, cursor: 3 }, "down"); // after emoji (col 2)
  assert.equal(emoji.slice(downFromB), "y");
  const upFromY = moveVertical({ text: emoji, cursor: downFromB }, "up");
  assert.equal(emoji.slice(upFromY), "b\ne\u0301xy");

  // editComposerHistory navigates within a recalled multiline entry without dropping history state.
  const history = ["line1\nline2"];
  const recalled = editComposerHistory(
    { text: "", cursor: 0, historyIndex: -1, draft: "" },
    { history, direction: "up" },
  );
  assert.equal(recalled.historyIndex, 0);
  const movedUp = editComposerHistory(recalled, { history, direction: "up" });
  assert.equal(movedUp.text, "line1\nline2");
  assert.equal(movedUp.historyIndex, 0);
  assert.equal(movedUp.cursor, 5);
});

test("editing recalled history starts a new draft without losing it", () => {
  const history = ["first", "second"];
  const start = { text: "original", cursor: 8, historyIndex: -1, draft: "" };
  const navigate = (state, direction) => editComposerHistory(state, { history, direction });
  const recalled = navigate(start, "up");
  const edited = editComposerHistory(recalled, { insert: " edited" });
  assert.equal(navigate(edited, "down").text, "second edited");
  const up = navigate(edited, "up");
  assert.equal(up.text, "second");
  assert.equal(navigate(up, "down").text, "second edited");

  const cleared = editComposerHistory(recalled, { replace: "" });
  const retyped = editComposerHistory(cleared, { insert: "new draft" });
  const newest = navigate(retyped, "up");
  assert.equal(newest.text, "second");
  assert.equal(navigate(newest, "down").text, "new draft");
});

test("cursor movement keeps history browsing; every editing action ends it", () => {
  const state = { text: "second", cursor: 3, historyIndex: 1, draft: "draft" };
  for (const action of ["left", "right", "home", "end"]) {
    assert.equal(editComposerHistory(state, action).historyIndex, 1);
  }
  for (const action of [
    "backspace",
    "delete",
    "deleteWord",
    "killToStart",
    "killToEnd",
    { insert: "\n" },
    { replace: "/skill" },
  ]) {
    const edited = editComposerHistory(state, action);
    assert.equal(edited.historyIndex, -1);
    assert.equal(edited.draft, "");
  }
});

test("an edit that changes no text keeps the saved history draft", () => {
  const history = ["first", "second"];
  const start = { text: "draft", cursor: 5, historyIndex: -1, draft: "" };
  const recalled = editComposerHistory(start, { history, direction: "up" });
  const unchanged = editComposerHistory(recalled, "delete");
  assert.equal(editComposerHistory(unchanged, { history, direction: "down" }).text, "draft");
});

test("backspacing an emoji removes the whole character", () => {
  assert.equal(removeLastGrapheme("hi 👋"), "hi ");
  assert.equal(removeLastGrapheme("👋"), "");
  assert.equal(removeLastGrapheme("a𝄞b"), "a𝄞");
});

test("plain ASCII and empty strings behave as before", () => {
  assert.equal(removeLastGrapheme("hello"), "hell");
  assert.equal(removeLastGrapheme("x"), "");
  assert.equal(removeLastGrapheme(""), "");
});

test("backspace removes one letter from precomposed accented and Arabic text", () => {
  assert.equal(removeLastGrapheme("café"), "caf");
  assert.equal(removeLastGrapheme("مرحبا"), "مرحب");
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

for (const [name, cluster] of [
  ["ZWJ family emoji", "👨‍👩‍👧"],
  ["flag", "🇵🇰"],
  ["skin-tone emoji", "👋🏽"],
  ["letter with a combining accent", "e\u0301"],
]) {
  const text = `a${cluster}b`;
  const before = { text, cursor: 1 };
  const after = { text, cursor: 1 + cluster.length };
  const removed = { text: "ab", cursor: 1 };

  test(`shared input backspace removes the entire ${name}`, () => {
    assert.equal(removeLastGrapheme(`a${cluster}`), "a");
  });

  test(`composer backspace removes the entire ${name} before the cursor`, () => {
    assert.deepEqual(editComposer(after, "backspace"), removed);
  });

  test(`composer delete removes the entire ${name} after the cursor`, () => {
    assert.deepEqual(editComposer(before, "delete"), removed);
  });

  test(`composer arrows step across the entire ${name}`, () => {
    assert.deepEqual(editComposer(before, "right"), after);
    assert.deepEqual(editComposer(after, "left"), before);
  });
}

test("inserting a joiner leaves the cursor after the newly joined emoji", () => {
  const joined = "👩‍👧";
  assert.deepEqual(editComposer({ text: "👩👧!", cursor: "👩".length }, { insert: "\u200d" }), {
    text: joined + "!",
    cursor: joined.length,
  });
});

test("deleting between regional indicators leaves the cursor after the newly formed flag", () => {
  const text = "🇵x🇰!";
  const joined = { text: "🇵🇰!", cursor: "🇵🇰".length };
  assert.deepEqual(editComposer({ text, cursor: "🇵".length }, "delete"), joined);
  assert.deepEqual(editComposer({ text, cursor: "🇵x".length }, "backspace"), joined);
});

test("word deletion removes the whole cluster when a combining mark follows a space", () => {
  const text = "a \u0301b!";
  assert.deepEqual(editComposer({ text, cursor: text.length - 1 }, "deleteWord"), {
    text: "a!",
    cursor: 1,
  });
});

test("word deletion keeps the suffix and replacements reset the cursor", () => {
  const mid = { text: "one two!", cursor: 7 };
  assert.deepEqual(editComposer(mid, "deleteWord"), { text: "one!", cursor: 3 });
  assert.deepEqual(editComposer(mid, { replace: "/help " }), { text: "/help ", cursor: 6 });
  assert.deepEqual(editComposer(mid, { replace: "" }), { text: "", cursor: 0 });
});

test("word deletion clears a draft that is only spaces", () => {
  assert.deepEqual(editComposer({ text: "   ", cursor: 3 }, "deleteWord"), { text: "", cursor: 0 });
  assert.deepEqual(editComposer({ text: "  tail", cursor: 2 }, "deleteWord"), {
    text: "tail",
    cursor: 0,
  });
  assert.deepEqual(editComposer({ text: "tail", cursor: 0 }, "deleteWord"), {
    text: "tail",
    cursor: 0,
  });
});

test("line keys move and kill around a mid-line cursor", () => {
  const mid = { text: "hello world", cursor: 5 };
  assert.deepEqual(editComposer(mid, "home"), { text: "hello world", cursor: 0 });
  assert.deepEqual(editComposer(mid, "end"), { text: "hello world", cursor: 11 });
  assert.deepEqual(editComposer(mid, "killToStart"), { text: " world", cursor: 0 });
  assert.deepEqual(editComposer(mid, "killToEnd"), { text: "hello", cursor: 5 });
});

test("line keys stay inside the current line of a multiline draft", () => {
  const text = "one\ntwo three\nfour";
  const mid = { text, cursor: "one\ntwo".length };
  assert.deepEqual(editComposer(mid, "home"), { text, cursor: 4 });
  assert.deepEqual(editComposer(mid, "end"), { text, cursor: 13 });
  assert.deepEqual(editComposer(mid, "killToStart"), { text: "one\n three\nfour", cursor: 4 });
  assert.deepEqual(editComposer(mid, "killToEnd"), { text: "one\ntwo\nfour", cursor: 7 });
});

test("line keys do nothing at the matching end of a line", () => {
  const text = "\none\n\ntwo";
  for (const cursor of [0, 1, 5, 6]) {
    const start = { text, cursor };
    assert.deepEqual(editComposer(start, "home"), start);
    assert.deepEqual(editComposer(start, "killToStart"), start);
  }
  for (const cursor of [0, 4, 5, text.length]) {
    const end = { text, cursor };
    assert.deepEqual(editComposer(end, "end"), end);
    assert.deepEqual(editComposer(end, "killToEnd"), end);
  }
});

test("line keys treat a pasted carriage return as a line break and never split CRLF", () => {
  for (const newline of ["\r\n", "\r"]) {
    const text = `ab${newline}cd`;
    const second = 2 + newline.length;
    assert.deepEqual(editComposer({ text, cursor: 1 }, "end"), { text, cursor: 2 });
    assert.deepEqual(editComposer({ text, cursor: 1 }, "killToEnd"), {
      text: `a${newline}cd`,
      cursor: 1,
    });
    assert.deepEqual(editComposer({ text, cursor: text.length }, "home"), { text, cursor: second });
    assert.deepEqual(editComposer({ text, cursor: text.length }, "killToStart"), {
      text: `ab${newline}`,
      cursor: second,
    });
  }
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

import test, { after, before } from "node:test";
import assert from "node:assert/strict";
import { PassThrough } from "node:stream";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { rm } from "node:fs/promises";
import { build } from "esbuild";
import React from "react";
import { render } from "ink";

// Bundle the actual App for this test without starting the real gateway
// client or shipping another production entry point.
const appBundle = new URL("../dist/app-test.mjs", import.meta.url);
let App;
before(async () => {
  await build({
    entryPoints: [fileURLToPath(new URL("../src/app.tsx", import.meta.url))],
    outfile: fileURLToPath(appBundle),
    bundle: true,
    platform: "node",
    format: "esm",
    target: "node20",
    jsx: "automatic",
    external: ["ink", "react", "react/jsx-runtime"],
  });
  ({ App } = await import(appBundle.href));
});
after(() => rm(appBundle, { force: true }));

const bootstrap = {
  protocol: "1",
  connection_id: "mock",
  model: "mock-model",
  provider: "mock",
  cwd: "/synthetic",
  principal: "mock",
  conversation_id: null,
  commands: [],
  sessions: [],
  approvals: { approvals: [], cards: [] },
  i18n: {
    language: "en", fallback: "en", languages: ["en"],
    strings: {
      "ink.status.ready": "ready",
      "ink.status.disconnected": "disconnected",
      "ink.error.stream": "stream disconnected: {error}",
      "ink.error.stream_eof": "stream disconnected: event stream ended; restart LEO TUI to continue",
      "ink.error.stream_submit": "event stream disconnected; restart LEO TUI to submit",
      "ink.approval.title": "{title}",
      "ink.clarify.question": "{question}",
    },
  },
};

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function mockClient(status = "mock stream active") {
  const end = deferred();
  const reply = deferred();
  const calls = [];
  let signal;
  const client = {
    async *stream(currentSignal) {
      signal = currentSignal;
      yield { protocol: "1", seq: 1, op: "status", data: { message: status } };
      const outcome = await Promise.race([
        end.promise,
        new Promise((resolve) => {
          if (currentSignal.aborted) resolve("abort");
          else currentSignal.addEventListener("abort", () => resolve("abort"), { once: true });
        }),
      ]);
      if (outcome === "abort" || outcome === "error") {
        throw new Error(outcome === "abort" ? "mock abort" : "mock stream failure");
      }
    },
    async rpc(op, params) {
      calls.push({ op, params });
      if (op === "prompt.submit") return reply.promise;
      return {};
    },
  };
  return { client, calls, end, reply, signal: () => signal };
}

async function until(check, message) {
  const deadline = Date.now() + 2000;
  while (!check() && Date.now() < deadline) await delay(10);
  assert.ok(check(), message);
}

// Ink can emit a rendered composer frame before its input hook is ready
// for the next key. Allow the synthetic text input to settle before Enter
// (including on slower Linux/Node 24 runs) without retrying submissions.
async function enter(view) {
  await delay(300);
  view.stdin.write("\r");
}

function mount(client) {
  const stdin = new PassThrough();
  stdin.isTTY = true;
  stdin.setRawMode = () => stdin;
  stdin.ref = () => stdin;
  stdin.unref = () => stdin;
  const stdout = new PassThrough();
  stdout.columns = 120;
  stdout.rows = 30;
  const frames = [];
  stdout.on("data", (chunk) => frames.push(String(chunk)));
  const instance = render(React.createElement(App, { client, bootstrap }), {
    stdin, stdout, debug: true, exitOnCtrlC: false,
  });
  return {
    instance, stdin,
    latest: () => frames.at(-1) || "",
    output: () => frames.join(""),
  };
}

test("Ink App reports clean EOF, releases busy, and preserves a blocked draft even if an old submit replies late", async () => {
  const mock = mockClient();
  const view = mount(mock.client);
  try {
    await until(() => view.latest().includes("mock stream active"), "event stream did not start");
    view.stdin.write("first prompt");
    await until(() => view.latest().includes("first prompt"), "prompt did not enter composer");
    await enter(view);
    await until(() => mock.calls.some((call) => call.op === "prompt.submit"), "prompt not submitted");
    await until(() => view.latest().includes("↳ first prompt"), "composer did not become busy");

    mock.end.resolve("eof");
    await until(() => view.latest().includes("stream disconnected: event stream ended"), "EOF was not reported");
    await until(() => !view.latest().includes("↳ first prompt") && view.latest().includes("› "), "EOF did not release busy");
    mock.reply.resolve({ run_id: "late-mock-run" });
    await delay(25);

    view.stdin.write("second draft");
    await until(() => view.latest().includes("second draft"), "draft not entered");
    await enter(view);
    await until(() => view.latest().includes("restart LEO TUI to submit"), "blocked submit did not explain disconnect");
    assert.equal(mock.calls.filter((call) => call.op === "prompt.submit").length, 1);
    assert.ok(view.latest().includes("second draft"), "blocked draft was discarded");
    assert.ok(view.latest().includes("disconnected"), "late submit reply hid disconnect");
  } finally {
    view.instance.unmount();
  }
});

for (const [outcome, message] of [
  ["eof", "stream disconnected: event stream ended"],
  ["error", "stream disconnected: Error: mock stream failure"],
]) {
  test(`Ink App blocks an idle prompt after stream ${outcome}`, async () => {
    const mock = mockClient();
    const view = mount(mock.client);
    try {
      await until(() => view.latest().includes("mock stream active"), "event stream did not start");
      mock.end.resolve(outcome);
      await until(() => view.latest().includes(message), "disconnect was not visible");
      view.stdin.write("idle draft");
      await until(() => view.latest().includes("idle draft"), "draft not entered");
      await enter(view);
      await until(() => view.latest().includes("restart LEO TUI to submit"), "blocked submit did not explain disconnect");
      assert.equal(mock.calls.filter((call) => call.op === "prompt.submit").length, 0);
      assert.ok(view.latest().includes("idle draft"));
    } finally {
      view.instance.unmount();
    }
  });
}

test("Ink App does not report a deliberate abort when the stream effect is replaced or unmounted", async () => {
  const first = mockClient("first stream active");
  const second = mockClient("second stream active");
  const view = mount(first.client);
  try {
    await until(() => view.latest().includes("first stream active"), "first stream did not start");
    view.instance.rerender(React.createElement(App, { client: second.client, bootstrap }));
    await until(() => first.signal()?.aborted && view.latest().includes("second stream active"), "stream effect did not replace");
    assert.ok(!view.output().includes("stream disconnected:"), "deliberate abort was reported");
  } finally {
    view.instance.unmount();
  }
  assert.equal(second.signal()?.aborted, true);
  assert.ok(!view.output().includes("stream disconnected:"), "unmount was reported as disconnect");
});

test("Ink App guards approval double-submit and preserves newer approval/clarify overlays", async () => {
  const queue = [];
  let wake = null;
  const push = (event) => {
    queue.push(event);
    if (wake) {
      const done = wake;
      wake = null;
      done();
    }
  };
  const end = deferred();
  const resolveA = deferred();
  const clarifyA = deferred();
  const calls = [];
  const client = {
    async *stream(currentSignal) {
      let seq = 1;
      yield { protocol: "1", seq: seq++, op: "status", data: { message: "overlay ready" } };
      while (!currentSignal.aborted) {
        if (queue.length) {
          yield { protocol: "1", seq: seq++, ...queue.shift() };
          continue;
        }
        const stop = await Promise.race([
          end.promise,
          new Promise((done) => {
            wake = () => done("event");
            currentSignal.addEventListener("abort", () => done("abort"), { once: true });
          }),
        ]);
        if (stop !== "event") return;
      }
    },
    async rpc(op, params) {
      calls.push({ op, params });
      if (op === "approval.list") {
        return {
          cards: [
            { approval_id: "a1", action: "run A", risk: "low", title: "Approval A", proposal_digest: "d1", choices: [{ value: "approve", label: "Approve" }] },
            { approval_id: "a2", action: "run B", risk: "low", title: "Approval B", proposal_digest: "d2", choices: [{ value: "approve", label: "Approve" }] },
          ],
          approvals: [
            { id: "a1", action: "run A" },
            { id: "a2", action: "run B" },
          ],
        };
      }
      if (op === "approval.resolve" && params.approval_id === "a1") return resolveA.promise;
      if (op === "clarify.respond" && params.request_id === "c1") return clarifyA.promise;
      return {};
    },
  };

  const view = mount(client);
  try {
    await until(() => view.latest().includes("overlay ready"), "stream did not start");

    // 1. Approval A opened, Enter pressed twice -> exactly 1 approval.resolve RPC.
    push({ op: "approval.request", data: { approval_id: "a1" } });
    await until(() => view.latest().includes("Approval A"), "Approval A not shown");
    await enter(view);
    await delay(20);
    view.stdin.write("\r");
    await delay(100);
    assert.equal(
      calls.filter((c) => c.op === "approval.resolve").length,
      1,
      `calls=${JSON.stringify(calls)} frame=${JSON.stringify(view.latest().slice(-200))}`,
    );

    // 2. Approval B arrives before A resolves; resolving A leaves B visible.
    push({ op: "approval.request", data: { approval_id: "a2" } });
    await until(() => view.latest().includes("Approval B"), "Approval B not shown");
    resolveA.resolve({});
    await delay(50);
    assert.ok(view.latest().includes("Approval B"), "late approval A cleared approval B");

    // Clear approval B by pressing Esc so clarify can take input.
    view.stdin.write("\x1b");
    await until(() => !view.latest().includes("Approval B"), "Approval B did not close");

    // 3. Clarify A submitted, Clarify B arrives before A resolves; resolving A leaves B visible.
    push({ op: "clarify.request", data: { request_id: "c1", question: "Question A?", options: ["Yes"] } });
    await until(() => view.latest().includes("Question A?"), "Clarify A not shown");
    await enter(view);
    await until(() => calls.some((c) => c.op === "clarify.respond" && c.params.request_id === "c1"), "Clarify A RPC not sent");
    push({ op: "clarify.request", data: { request_id: "c2", question: "Question B?", options: ["No"] } });
    await until(() => view.latest().includes("Question B?"), "Clarify B not shown");
    clarifyA.resolve({});
    await delay(50);
    assert.ok(view.latest().includes("Question B?"), "late clarify A cleared clarify B");
  } finally {
    end.resolve("done");
    view.instance.unmount();
  }
});

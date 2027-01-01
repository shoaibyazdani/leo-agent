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

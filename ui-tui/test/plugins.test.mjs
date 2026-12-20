import test from "node:test";
import assert from "node:assert/strict";

import { filterPlugins, pluginDetail, pluginLine } from "../dist/plugins.mjs";

const rows = [
  {
    name: "weather",
    version: "1.2.0",
    description: "Forecasts",
    risk: "low",
    tools: ["weather_lookup"],
    channels: ["telegram"],
  },
  { name: "ledger", version: "0.1.0", description: "Books", risk: "high", mcp_servers: ["ledger"] },
];

test("filterPlugins matches name, description, tools and channels", () => {
  assert.deepEqual(filterPlugins(rows, "").map((row) => row.name), ["weather", "ledger"]);
  assert.deepEqual(filterPlugins(rows, "FORECAST").map((row) => row.name), ["weather"]);
  assert.deepEqual(filterPlugins(rows, "weather_lookup").map((row) => row.name), ["weather"]);
  assert.deepEqual(filterPlugins(rows, "telegram").map((row) => row.name), ["weather"]);
  assert.deepEqual(filterPlugins(rows, "zzz"), []);
});

test("the line names version and risk", () => {
  assert.equal(pluginLine(rows[0]), "weather v1.2.0 · low");
  assert.equal(pluginLine({ name: "bare" }), "bare");
});

test("the detail names grants", () => {
  assert.equal(pluginDetail(rows[0]), "Forecasts · tools: weather_lookup · channels: telegram");
  assert.equal(pluginDetail(rows[1]), "Books · mcp: ledger");
});

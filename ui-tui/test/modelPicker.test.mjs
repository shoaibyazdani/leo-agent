import test from "node:test";
import assert from "node:assert/strict";

import {
  backFrom,
  defaultEffortIndex,
  effortOptions,
  endpointRows,
  enterProvider,
  isProviderConfigured,
  isRowConfigured,
  providerRows,
} from "../dist/modelPicker.mjs";

const catalog = {
  current: "openai",
  reasoning_effort: "medium",
  efforts: ["none", "minimal", "low", "medium", "high"],
  rows: [
    { key: "opencode", label: "OpenCode", description: "", members: ["opencode-go", "opencode-zen"] },
    { key: "openai", label: "OpenAI", description: "", members: ["openai"] },
  ],
  providers: {
    "opencode-go": { name: "opencode-go", label: "Go", model: "m1", kind: "openai", enabled: true, reasoning_efforts: ["low", "high"] },
    "opencode-zen": { name: "opencode-zen", label: "Zen", model: "m2", kind: "openai", enabled: true, reasoning_efforts: [] },
    openai: { name: "openai", label: "OpenAI", model: "gpt", kind: "openai", enabled: true, reasoning_efforts: [], reasoning_effort: "high" },
  },
};

test("provider and endpoint rows come from the catalog", () => {
  assert.deepEqual(providerRows(catalog).map((row) => row.key), ["opencode", "openai"]);
  assert.deepEqual(endpointRows(catalog, "opencode").map((row) => row.key), ["opencode-go", "opencode-zen"]);
  assert.deepEqual(endpointRows(catalog, "missing"), []);
});

test("efforts prefer the provider's declared wire vocabulary", () => {
  assert.deepEqual(effortOptions(catalog, "opencode-go"), ["default", "low", "high"]);
  assert.deepEqual(effortOptions(catalog, "openai"), ["default", "none", "minimal", "low", "medium", "high"]);
});

test("entering a grouped row drills in; a lone row goes straight to effort", () => {
  assert.deepEqual(enterProvider(catalog, providerRows(catalog)[0]), {
    stage: "endpoint",
    index: 0,
    group: "opencode",
  });
  const lone = enterProvider(catalog, providerRows(catalog)[1]);
  assert.equal(lone.stage, "effort");
  assert.equal(lone.provider, "openai");
  assert.equal(lone.index, 5); // "high", the provider's live effort
});

test("default effort follows provider, then global, then default", () => {
  assert.equal(defaultEffortIndex(catalog, "openai"), 5);
  const noOverride = { ...catalog, reasoning_effort: "low", providers: { ...catalog.providers, openai: { ...catalog.providers.openai, reasoning_effort: null } } };
  assert.equal(defaultEffortIndex(noOverride, "openai"), 3);
});

test("the effective effort wins over the provider config", () => {
  const withEffective = {
    ...catalog,
    providers: {
      ...catalog.providers,
      openai: {
        ...catalog.providers.openai,
        reasoning_effort: "low",
        effective_effort: "high",
      },
    },
  };
  assert.equal(defaultEffortIndex(withEffective, "openai"), 5);
});

test("an effective effort outside the declared wire set is still shown", () => {
  const odd = {
    ...catalog,
    providers: {
      ...catalog.providers,
      openai: {
        ...catalog.providers.openai,
        reasoning_efforts: ["low"],
        effective_effort: "max",
      },
    },
  };
  assert.equal(effortOptions(odd, "openai").includes("max"), true);
  assert.equal(defaultEffortIndex(odd, "openai"), effortOptions(odd, "openai").indexOf("max"));
});

test("back walks the stages and closes at provider", () => {
  assert.equal(backFrom({ stage: "provider", index: 0 }, catalog), null);
  assert.deepEqual(backFrom({ stage: "endpoint", index: 2, group: "opencode" }, catalog), {
    stage: "provider",
    index: 0,
  });
  const effort = backFrom({ stage: "effort", index: 1, provider: "opencode-zen" }, catalog);
  assert.deepEqual(effort, { stage: "endpoint", index: 1, group: "opencode" });
  const lone = backFrom({ stage: "effort", index: 1, provider: "openai" }, catalog);
  assert.deepEqual(lone, { stage: "provider", index: 1 });
  // Unknown provider/group falls back to 0.
  assert.deepEqual(backFrom({ stage: "effort", index: 1, provider: "missing" }, catalog), {
    stage: "provider",
    index: 0,
  });
  assert.deepEqual(backFrom({ stage: "endpoint", index: 1, group: "missing" }, catalog), {
    stage: "provider",
    index: 0,
  });
});

test("entering a grouped row preselects the active member when present", () => {
  const onSecond = { ...catalog, current: "opencode-zen" };
  assert.deepEqual(enterProvider(onSecond, providerRows(onSecond)[0]), {
    stage: "endpoint",
    index: 1,
    group: "opencode",
  });
  const onOther = { ...catalog, current: "openai" };
  assert.deepEqual(enterProvider(onOther, providerRows(onOther)[0]), {
    stage: "endpoint",
    index: 0,
    group: "opencode",
  });
});

test("configured flag marks unconfigured providers, endpoints, and all-unconfigured groups", () => {
  const mixed = {
    ...catalog,
    rows: [
      { key: "opencode", label: "OpenCode", description: "", members: ["opencode-go", "opencode-zen"] },
      { key: "openai", label: "OpenAI", description: "", members: ["openai"] },
      { key: "anthropic", label: "Anthropic", description: "", members: ["anthropic"] },
    ],
    providers: {
      "opencode-go": { ...catalog.providers["opencode-go"], configured: false },
      "opencode-zen": { ...catalog.providers["opencode-zen"], configured: true },
      openai: { ...catalog.providers.openai, configured: false },
      anthropic: { name: "anthropic", label: "Anthropic", model: "claude", kind: "anthropic", enabled: true, configured: true, reasoning_efforts: [] },
    },
  };

  assert.equal(isProviderConfigured(mixed, "openai"), false);
  assert.equal(isProviderConfigured(mixed, "anthropic"), true);
  assert.equal(isProviderConfigured(catalog, "openai"), true);

  const providers = providerRows(mixed);
  // Group with one configured and one unconfigured endpoint stays selectable.
  assert.equal(providers[0].configured, true);
  assert.equal(isRowConfigured(mixed, providers[0]), true);
  assert.equal(providers[1].configured, false);
  assert.equal(isRowConfigured(mixed, providers[1]), false);
  assert.equal(providers[2].configured, true);

  const endpoints = endpointRows(mixed, "opencode");
  assert.equal(endpoints[0].configured, false);
  assert.equal(endpoints[1].configured, true);

  const allUnconfiguredGroup = {
    ...mixed,
    providers: {
      ...mixed.providers,
      "opencode-zen": { ...mixed.providers["opencode-zen"], configured: false },
    },
  };
  assert.equal(providerRows(allUnconfiguredGroup)[0].configured, false);
  assert.equal(isRowConfigured(allUnconfiguredGroup, providerRows(allUnconfiguredGroup)[0]), false);
});

/**
 * Pure stage model for the 3-stage model picker (provider → endpoint → effort).
 *
 * The Ink screen owns keys and layout; this module owns the rows each stage
 * shows and the defaults, so the drill-in rules can be tested without a tty.
 */

export interface ModelRow {
  key: string;
  label: string;
  description: string;
  members: string[];
  configured?: boolean;
}

export interface ModelProvider {
  name: string;
  label: string;
  model: string;
  kind: string;
  enabled: boolean;
  configured?: boolean;
  reasoning_efforts: string[];
  reasoning_effort?: string | null;
  effective_effort?: string | null;
  effective_source?: string;
}

export interface ModelCatalog {
  current: string;
  reasoning_effort?: string | null;
  efforts: string[];
  rows: ModelRow[];
  providers: Record<string, ModelProvider>;
}

export type ModelStage = "provider" | "endpoint" | "effort";

export interface ModelPickerState {
  stage: ModelStage;
  index: number;
  group?: string;
  provider?: string;
}

/** True unless the server explicitly reported this provider as missing its API key. */
export function isProviderConfigured(
  catalog: ModelCatalog,
  name: string,
): boolean {
  return catalog.providers?.[name]?.configured !== false;
}

/** True when a provider row has at least one configured member (or no members to check). */
export function isRowConfigured(
  catalog: ModelCatalog,
  row: ModelRow,
): boolean {
  const members = row.members?.length ? row.members : [row.key];
  return members.some((name) => isProviderConfigured(catalog, name));
}

/** Provider rows; a vendor with siblings is one drill-in row. */
export function providerRows(catalog: ModelCatalog): ModelRow[] {
  return (catalog.rows || []).map((row) => ({
    ...row,
    configured: isRowConfigured(catalog, row),
  }));
}

/** The endpoints of one grouped vendor row. */
export function endpointRows(
  catalog: ModelCatalog,
  groupKey: string,
): ModelRow[] {
  const row = (catalog.rows || []).find((item) => item.key === groupKey);
  return (row?.members || []).map((name) => ({
    key: name,
    label: catalog.providers?.[name]?.label || name,
    description: catalog.providers?.[name]?.model || "",
    members: [name],
    configured: isProviderConfigured(catalog, name),
  }));
}

/**
 * Effort choices for one provider: an explicit "default" (clear the override)
 * followed by the provider's declared wire efforts, or the global ladder when
 * it declares none.
 */
export function effortOptions(
  catalog: ModelCatalog,
  provider: string,
): string[] {
  const declared = catalog.providers?.[provider]?.reasoning_efforts || [];
  const source = declared.length ? declared : catalog.efforts || [];
  const options = [
    "default",
    ...source.filter((item, index) => source.indexOf(item) === index),
  ];
  const effective = catalog.providers?.[provider]?.effective_effort;
  if (effective && !options.includes(String(effective))) {
    options.push(String(effective));
  }
  return options;
}

/** Where a provider row leads: a grouped vendor drills in, a lone one doesn't. */
export function enterProvider(
  catalog: ModelCatalog,
  row: ModelRow,
): ModelPickerState {
  if (row.members.length > 1) {
    const index = row.members.indexOf(catalog.current);
    return { stage: "endpoint", index: index < 0 ? 0 : index, group: row.key };
  }
  return {
    stage: "effort",
    index: defaultEffortIndex(catalog, row.members[0] || row.key),
    provider: row.members[0] || row.key,
  };
}

export function defaultEffortIndex(
  catalog: ModelCatalog,
  provider: string,
): number {
  const entry = catalog.providers?.[provider];
  const current =
    entry?.effective_effort ??
    entry?.reasoning_effort ??
    catalog.reasoning_effort ??
    "default";
  const index = effortOptions(catalog, provider).indexOf(String(current));
  return index < 0 ? 0 : index;
}

/** Esc goes one stage back; provider closes the overlay. */
export function backFrom(
  state: ModelPickerState,
  catalog: ModelCatalog,
): ModelPickerState | null {
  const rows = catalog.rows || [];
  if (state.stage === "effort") {
    const provider = state.provider || "";
    const group = rows.find((row) => row.members.length > 1 && row.members.includes(provider));
    if (group) {
      const index = group.members.indexOf(provider);
      return { stage: "endpoint", index: index < 0 ? 0 : index, group: group.key };
    }
    const index = rows.findIndex((row) => row.members.includes(provider));
    return { stage: "provider", index: index < 0 ? 0 : index };
  }
  if (state.stage === "endpoint") {
    const index = rows.findIndex((row) => row.key === state.group);
    return { stage: "provider", index: index < 0 ? 0 : index };
  }
  return null;
}

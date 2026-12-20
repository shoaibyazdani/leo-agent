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
}

export interface ModelProvider {
  name: string;
  label: string;
  model: string;
  kind: string;
  enabled: boolean;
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

/** Provider rows; a vendor with siblings is one drill-in row. */
export function providerRows(catalog: ModelCatalog): ModelRow[] {
  return catalog.rows || [];
}

/** The endpoints of one grouped vendor row. */
export function endpointRows(
  catalog: ModelCatalog,
  groupKey: string,
): ModelRow[] {
  const row = providerRows(catalog).find((item) => item.key === groupKey);
  return (row?.members || []).map((name) => ({
    key: name,
    label: catalog.providers?.[name]?.label || name,
    description: catalog.providers?.[name]?.model || "",
    members: [name],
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
    return { stage: "endpoint", index: 0, group: row.key };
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
  if (state.stage === "effort") {
    const grouped = (catalog.rows || []).some(
      (row) => row.members.length > 1 && row.members.includes(state.provider || ""),
    );
    if (grouped) {
      const group = (catalog.rows || []).find((row) =>
        row.members.includes(state.provider || ""),
      );
      return { stage: "endpoint", index: 0, group: group?.key };
    }
    return { stage: "provider", index: 0 };
  }
  if (state.stage === "endpoint") {
    return { stage: "provider", index: 0 };
  }
  return null;
}

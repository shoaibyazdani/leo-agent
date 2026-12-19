/**
 * Pure filtering for the skills hub.
 *
 * The hub is a composer aid, not an executor: choosing a row inserts its slash
 * command and the operator still decides to send it.
 */

export interface SkillRow {
  name: string;
  description?: string;
  category?: string;
  enabled?: boolean;
  status?: string;
}

export function filterSkills(rows: SkillRow[], query: string): SkillRow[] {
  const needle = String(query || "").trim().toLowerCase();
  if (!needle) return rows;
  return rows.filter((row) =>
    `${row.name} ${row.category || ""} ${row.description || ""}`
      .toLowerCase()
      .includes(needle),
  );
}

export function skillInsertText(row: SkillRow): string {
  return `/${row.name} `;
}

export function skillLine(row: SkillRow): string {
  const state = row.enabled === false ? " · disabled" : "";
  const category = row.category ? ` · ${row.category}` : "";
  return `${row.name}${category}${state}`;
}

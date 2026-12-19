/**
 * Pure filtering for the skills hub.
 *
 * The hub is a composer aid, not an executor: choosing a runnable row inserts
 * its slash command and the operator still decides to send it. Rows that are
 * disabled or archived stay visible for information but are never inserted --
 * the command registry would not route them anyway.
 */

export interface SkillRow {
  name: string;
  description?: string;
  category?: string;
  enabled?: boolean;
  status?: string;
}

function statusOf(row: SkillRow): string {
  return String(row.status || "").trim().toLowerCase();
}

export function isSelectableSkill(row: SkillRow): boolean {
  return row.enabled !== false && statusOf(row) !== "archived";
}

export type SkillState = "archived" | "disabled" | "";

export function skillState(row: SkillRow): SkillState {
  if (statusOf(row) === "archived") return "archived";
  return row.enabled === false ? "disabled" : "";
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

/** Language-neutral line; the screen adds the translated state suffix. */
export function skillLine(row: SkillRow): string {
  return row.category ? `${row.name} · ${row.category}` : row.name;
}

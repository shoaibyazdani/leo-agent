/**
 * Pure filtering/formatting for the plugins hub.
 *
 * Plugins are declarative manifests, never executed code. The hub is
 * read-only: it shows what a plugin grants and where it came from.
 */

export interface PluginRow {
  name: string;
  version?: string;
  description?: string;
  risk?: string;
  tools?: string[];
  channels?: string[];
  mcp_servers?: string[];
  path?: string;
}

export function filterPlugins(rows: PluginRow[], query: string): PluginRow[] {
  const needle = String(query || "").trim().toLowerCase();
  if (!needle) return rows;
  return rows.filter((row) =>
    [
      row.name,
      row.description || "",
      ...(row.tools || []),
      ...(row.channels || []),
    ]
      .join(" ")
      .toLowerCase()
      .includes(needle),
  );
}

export function pluginLine(row: PluginRow): string {
  const version = row.version ? ` v${row.version}` : "";
  const risk = row.risk ? ` · ${row.risk}` : "";
  return `${row.name}${version}${risk}`;
}

export function pluginDetail(row: PluginRow): string {
  const parts: string[] = [];
  if (row.description) parts.push(row.description);
  if (row.tools?.length) parts.push(`tools: ${row.tools.join(", ")}`);
  if (row.channels?.length) parts.push(`channels: ${row.channels.join(", ")}`);
  if (row.mcp_servers?.length) parts.push(`mcp: ${row.mcp_servers.join(", ")}`);
  if (row.path) parts.push(`at: ${row.path}`);
  return parts.join(" · ");
}

/* Plain-English descriptions for tool calls and approval requests.
 *
 * The chat thread used to show only a tool's registry name ("shell") and an
 * approval row's raw fields ("high · high-risk action requires explicit
 * approval · /path"). A reader could not tell what LEO was about to do.
 *
 * These pure helpers turn the same data into the sentence a person needs
 * before approving: the action, its target, and the exact command when there
 * is one. No DOM, so they are unit-testable with node.
 */

export type ToolActivity = {
  /** Short verb phrase: "Run", "Read", "Search". */
  label: string;
  /** The salient argument (command, path, query, URL), single-line and bounded. */
  detail?: string;
  /** True when the detail is shell/code text and belongs in a code chip. */
  code?: boolean;
};

export type ApprovalInfo = {
  /** One plain-English sentence: what LEO wants to do. */
  sentence: string;
  /** The exact command behind a shell approval, when one was stored. */
  command?: string;
  /** The human risk explanation, when the row carries one. */
  why?: string;
  /** Normalised risk level ("high", "medium", "low"), when present. */
  risk?: string;
  /** Short label for the kind of action: "Shell command", "File change". */
  toolLabel: string;
};

type ToolRule = {
  label: string;
  keys?: string[];
  code?: boolean;
  separator?: string;
};

const TOOL_RULES: Record<string, ToolRule> = {
  shell: { label: 'Run', keys: ['command'], code: true },
  terminal: { label: 'Run', keys: ['command'], code: true },
  read_file: { label: 'Read', keys: ['path'] },
  write_file: { label: 'Write', keys: ['path'] },
  patch: { label: 'Edit', keys: ['path'] },
  file_copy: { label: 'Copy', keys: ['source', 'destination'], separator: ' → ' },
  file_move: { label: 'Move', keys: ['source', 'destination'], separator: ' → ' },
  file_diff: { label: 'Compare', keys: ['left', 'right'], separator: ' ↔ ' },
  file_hash: { label: 'Hash', keys: ['path'] },
  list_files: { label: 'List files', keys: ['path'] },
  dir_tree: { label: 'Show folder tree', keys: ['path'] },
  search_files: { label: 'Search files for', keys: ['pattern'] },
  search_all: { label: 'Search for', keys: ['query'] },
  web_search: { label: 'Search the web for', keys: ['query'] },
  http_get: { label: 'Fetch', keys: ['url'] },
  http_json: { label: 'Fetch JSON from', keys: ['url'] },
  http_json_paths: { label: 'Fetch JSON from', keys: ['url'] },
  git_status: { label: 'Check git status' },
  git_diff: { label: 'Show git diff' },
  git_log: { label: 'Show git history' },
  git_show: { label: 'Show commit', keys: ['ref'] },
  memory_add: { label: 'Save a memory', keys: ['content'] },
  memory_search: { label: 'Search memory for', keys: ['query'] },
  memory_list: { label: 'List memories' },
  memory_forget: { label: 'Delete a memory', keys: ['id'] },
  browser_navigate: { label: 'Open page', keys: ['url'] },
  browser_click: { label: 'Click', keys: ['selector'] },
  browser_fill: { label: 'Fill in', keys: ['selector'] },
  browser_extract_text: { label: 'Read page text', keys: ['selector'] },
  browser_screenshot: { label: 'Screenshot page', keys: ['path'] },
  computer_screenshot: { label: 'Take a screenshot', keys: ['path'] },
  computer_notify: { label: 'Show a notification', keys: ['message'] },
  computer_clipboard_read: { label: 'Read the clipboard' },
  computer_clipboard_write: { label: 'Write to the clipboard', keys: ['text'] },
  process_start: { label: 'Start process', keys: ['command'], code: true },
  process_stop: { label: 'Stop process', keys: ['id'] },
  process_status: { label: 'Check process', keys: ['id'] },
  process_log: { label: 'Read process log', keys: ['id'] },
  ask_operator: { label: 'Ask you', keys: ['question'] },
  agent_delegate: { label: 'Delegate a task', keys: ['objective'] },
  agent_status: { label: 'Check a sub-agent', keys: ['agent_id'] },
  agent_result: { label: 'Read sub-agent result', keys: ['agent_id'] },
  agent_list: { label: 'List sub-agents' },
  channel_send: { label: 'Send a message to', keys: ['channel'] },
  send_message: { label: 'Send a message to', keys: ['channel'] },
  schedule_create: { label: 'Schedule a job', keys: ['name'] },
  schedule_update: { label: 'Change a schedule', keys: ['name'] },
  schedule_list: { label: 'List schedules' },
  task_create: { label: 'Create a task', keys: ['objective'] },
  task_list: { label: 'List tasks' },
  task_status: { label: 'Check a task', keys: ['task_id', 'id'] },
  task_result: { label: 'Read a task result', keys: ['task_id', 'id'] },
  task_cancel: { label: 'Cancel a task', keys: ['task_id', 'id'] },
  service_status: { label: 'Check service status' },
  service_restart: { label: 'Restart the service' },
  service_logs: { label: 'Read service logs' },
  skill_invoke: { label: 'Use skill', keys: ['name'] },
  skill_list: { label: 'List skills' },
  skill_search: { label: 'Search skills for', keys: ['query'] },
  vision_analyze: { label: 'Look at image', keys: ['path', 'attachment_id'] },
  artifact_save: { label: 'Save artifact', keys: ['path', 'filename'] },
  create_goal: { label: 'Set a goal', keys: ['text'] },
  update_goal: { label: 'Update a goal', keys: ['text'] },
  idea_add: { label: 'Save an idea', keys: ['title'] },
  idea_list: { label: 'List ideas' },
  webhook_verify: { label: 'Verify webhooks' },
  webhook_routes: { label: 'List webhook routes' },
  webhook_deliveries: { label: 'Read webhook deliveries' },
};

/** Parse a tool's arguments whether they arrived as JSON text or an object. */
export function parseToolArgs(args: unknown): Record<string, unknown> {
  if (args && typeof args === 'object' && !Array.isArray(args)) {
    return args as Record<string, unknown>;
  }
  if (typeof args !== 'string') return {};
  const text = args.trim();
  if (!text || text === '(no arguments)') return {};
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function argText(value: unknown): string {
  if (typeof value === 'string') return value.trim();
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return '';
}

function collapse(text: string, max = 300): string {
  const flat = text.replace(/\s+/g, ' ').trim();
  if (flat.length <= max) return flat;
  return `${flat.slice(0, max - 1).trimEnd()}…`;
}

function humanizeTool(name: string): string {
  const words = name.replace(/[._:]+/g, ' ').trim();
  return words || 'tool';
}

/** Turn a tool name + arguments into a one-line description for the thread. */
export function describeToolCall(name: unknown, args: unknown): ToolActivity {
  const toolName = String(name || '').trim();
  const rule = TOOL_RULES[toolName];
  const parsed = parseToolArgs(args);
  if (rule) {
    let detail = '';
    if (rule.keys?.length) {
      const values = rule.keys.map((key) => argText(parsed[key])).filter(Boolean);
      if (values.length) detail = collapse(values.join(rule.separator || ' '));
    }
    return { label: rule.label, ...(detail ? { detail, code: Boolean(rule.code) } : {}) };
  }
  // Unknown tool: say its humanised name, and surface the first argument that
  // looks like a target so the row still says something specific.
  const fallbackKeys = ['command', 'path', 'url', 'query', 'pattern', 'objective', 'question', 'text', 'message', 'name', 'selector'];
  let detail = '';
  for (const key of fallbackKeys) {
    const value = argText(parsed[key]);
    if (value) {
      detail = collapse(value);
      break;
    }
  }
  const label = humanizeTool(toolName);
  return {
    label: label.charAt(0).toUpperCase() + label.slice(1),
    ...(detail ? { detail } : {}),
  };
}

/* ----------------------------------------------------------- approvals */

type ActionRule = {
  phrase: string;
  label: string;
  /** What the resource names: a file path, the workspace, a channel, or nothing. */
  target?: 'file' | 'workspace' | 'channel';
  /** Verb used when a file target is named ("change leo/config.py"). */
  verb?: string;
};

const ACTION_RULES: Record<string, ActionRule> = {
  'tool:shell': { phrase: 'run a shell command', label: 'Shell command', target: 'workspace' },
  'tool:terminal': { phrase: 'run a shell command', label: 'Shell command', target: 'workspace' },
  'shell.run': { phrase: 'run a shell command', label: 'Shell command', target: 'workspace' },
  'shell.execute': { phrase: 'run a shell command', label: 'Shell command', target: 'workspace' },
  'tool:read_file': { phrase: 'read a file', label: 'Read file', target: 'file', verb: 'read' },
  'tool:write_file': { phrase: 'change a file', label: 'File change', target: 'file', verb: 'change' },
  'tool:patch': { phrase: 'change a file', label: 'File change', target: 'file', verb: 'change' },
  'tool:file_move': { phrase: 'move a file', label: 'Move file', target: 'file', verb: 'move' },
  'tool:file_copy': { phrase: 'copy a file', label: 'Copy file', target: 'file', verb: 'copy' },
  'tool:file_diff': { phrase: 'compare files', label: 'Compare files', target: 'file', verb: 'compare' },
  'tool:memory_forget': { phrase: 'delete a stored memory', label: 'Memory' },
  'tool:skill_manage': { phrase: 'change a skill', label: 'Skill' },
  'tool:channel_send': { phrase: 'send a message', label: 'Message', target: 'channel' },
  'tool:gateway.send': { phrase: 'send a message', label: 'Message', target: 'channel' },
  'tool:send_message': { phrase: 'send a message', label: 'Message', target: 'channel' },
  'gateway.send': { phrase: 'send a message', label: 'Message', target: 'channel' },
  'learning.note': { phrase: 'save a durable memory note', label: 'Memory' },
  'tool:computer.exec': { phrase: 'control your computer', label: 'Computer' },
  'computer.exec': { phrase: 'control your computer', label: 'Computer' },
};

const GENERIC_REASONS = new Set([
  'high-risk action requires explicit approval',
  'approval required',
]);

function actionRule(action: string): ActionRule {
  if (ACTION_RULES[action]) return ACTION_RULES[action];
  const bare = action.startsWith('tool:') ? action.slice(5) : action;
  if (ACTION_RULES[`tool:${bare}`]) return ACTION_RULES[`tool:${bare}`];
  if (bare.startsWith('computer_')) return { phrase: 'control your computer', label: 'Computer' };
  if (bare.startsWith('browser_')) return { phrase: 'use the browser', label: 'Browser' };
  if (bare.startsWith('schedule_')) return { phrase: 'change a schedule', label: 'Schedule' };
  const human = humanizeTool(bare);
  return {
    phrase: `use ${human}`,
    label: human.charAt(0).toUpperCase() + human.slice(1),
  };
}

function baseName(path: string): string {
  const parts = path.replace(/\\/g, '/').split('/').filter(Boolean);
  return parts[parts.length - 1] || path;
}

/** Parse an approval row's metadata whether it arrived as JSON text or an object. */
export function parseMetadata(metadata: unknown): Record<string, unknown> {
  if (metadata && typeof metadata === 'object' && !Array.isArray(metadata)) {
    return metadata as Record<string, unknown>;
  }
  if (typeof metadata !== 'string' || !metadata.trim()) return {};
  try {
    const parsed = JSON.parse(metadata);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

/**
 * Describe an approval request in plain English.
 *
 * Accepts either an approvals row (`action: "tool:shell"`) or a live stream
 * event (`name: "shell"`). Metadata carries the exact command and the
 * classifier's risk reason, which are what a person needs to judge the ask.
 */
export function describeApproval(input: {
  action?: unknown;
  name?: unknown;
  risk?: unknown;
  reason?: unknown;
  resource?: unknown;
  metadata?: unknown;
}): ApprovalInfo {
  const rawAction = String(input.action || '').trim();
  const rawName = String(input.name || '').trim();
  const action = rawAction || (rawName ? (rawName.includes(':') ? rawName : `tool:${rawName}`) : '');
  const rule = actionRule(action);
  const resource = String(input.resource || '').trim();
  const meta = parseMetadata(input.metadata);

  let sentence = `LEO wants to ${rule.phrase}.`;
  if (resource && rule.target === 'file' && rule.verb) {
    sentence = `LEO wants to ${rule.verb} ${resource}.`;
  } else if (resource && rule.target === 'workspace') {
    sentence = `LEO wants to ${rule.phrase} in ${baseName(resource)}.`;
  } else if (resource && rule.target === 'channel') {
    const channel = resource.split(':', 1)[0].trim();
    if (channel) sentence = `LEO wants to ${rule.phrase} to ${channel}.`;
  }

  const rawCommand = argText(meta.command) || argText(meta.command_preview);
  const command = rawCommand.length > 500 ? `${rawCommand.slice(0, 499).trimEnd()}…` : rawCommand;

  let why = '';
  for (const candidate of [meta.risk_reason, input.reason]) {
    const text = collapse(argText(candidate), 300);
    if (text && !GENERIC_REASONS.has(text.toLowerCase())) {
      why = text;
      break;
    }
  }

  const risk = String(input.risk || '').trim().toLowerCase();
  return {
    sentence,
    toolLabel: rule.label,
    ...(command ? { command } : {}),
    ...(why ? { why } : {}),
    ...(risk ? { risk } : {}),
  };
}

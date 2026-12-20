// Plain-English descriptions for tool calls and approval requests.
//
// Shared by the web dashboard (app.js, conversation/chat.js) so a tool row
// says what LEO is doing ("Run pytest -q") and an approval says what it wants
// to do ("LEO wants to run a shell command in leo-agent.") plus the exact
// command, instead of echoing a registry name or a generic reason.
//
// Pure functions, no DOM, no network: loaded before app.js and chat.js.
(function () {
  'use strict';

  const GENERIC_REASONS = {
    'high-risk action requires explicit approval': true,
    'approval required': true,
  };

  const TOOL_RULES = {
    shell: { label: 'Run', keys: ['command'], code: true },
    terminal: { label: 'Run', keys: ['command'], code: true },
    read_file: { label: 'Read', keys: ['path'] },
    write_file: { label: 'Write', keys: ['path'] },
    patch: { label: 'Edit', keys: ['path'] },
    file_copy: { label: 'Copy', keys: ['source', 'destination'], separator: ' → ', pair: true },
    file_move: { label: 'Move', keys: ['source', 'destination'], separator: ' → ', pair: true },
    file_diff: { label: 'Compare', keys: ['left', 'right'], separator: ' ↔ ', pair: true },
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

  const FALLBACK_KEYS = [
    'command', 'path', 'url', 'query', 'pattern', 'objective',
    'question', 'text', 'message', 'name', 'selector',
  ];

  const ACTION_RULES = {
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

  function parseObject(value) {
    if (value && typeof value === 'object' && !Array.isArray(value)) return value;
    if (typeof value !== 'string') return {};
    const text = value.trim();
    if (!text || text === '(no arguments)') return {};
    try {
      const parsed = JSON.parse(text);
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    } catch (_error) {
      return {};
    }
  }

  function argText(value) {
    if (typeof value === 'string') return value.trim();
    if (typeof value === 'number' || typeof value === 'boolean') return String(value);
    return '';
  }

  function collapse(text, max) {
    const limit = max || 300;
    // C0/C1 control characters never ride a label into a renderer.
    const flat = String(text || '')
      .replace(/[\u0000-\u001f\u007f-\u009f]/g, ' ')
      .replace(/\s+/g, ' ').trim();
    if (flat.length <= limit) return flat;
    return flat.slice(0, limit - 1).trimEnd() + '…';
  }

  function humanize(name) {
    const words = String(name || '').replace(/[._:]+/g, ' ').trim();
    return words || 'tool';
  }

  function title(text) {
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
  }

  function describeToolCall(name, args) {
    const toolName = String(name || '').trim();
    const rule = TOOL_RULES[toolName];
    const parsed = parseObject(args);
    if (rule) {
      const values = (rule.keys || [])
        .map((key) => [key, argText(parsed[key])])
        .filter(([, value]) => value);
      let detail = '';
      if (rule.pair && values.length === 2) {
        detail = collapse(values[0][1] + (rule.separator || ' ') + values[1][1]);
      } else if (rule.pair && values.length === 1 && rule.keys && values[0][0] === rule.keys[1]) {
        detail = collapse(((rule.separator || '').trim() === '→' ? 'to ' : '') + values[0][1]);
      } else if (values.length) {
        detail = collapse(values[0][1]);
      }
      if (detail) return Object.assign({ label: rule.label }, { detail }, rule.code ? { code: true } : {});
      if (rule.keys && rule.keys.length) return { label: title(humanize(toolName)) };
      return { label: rule.label };
    }
    let detail = '';
    for (const key of FALLBACK_KEYS) {
      const value = argText(parsed[key]);
      if (value) { detail = collapse(value); break; }
    }
    return Object.assign(
      { label: title(humanize(toolName)) },
      detail ? { detail } : {},
    );
  }

  function actionRule(action) {
    if (ACTION_RULES[action]) return ACTION_RULES[action];
    const bare = action.indexOf('tool:') === 0 ? action.slice(5) : action;
    if (ACTION_RULES['tool:' + bare]) return ACTION_RULES['tool:' + bare];
    if (bare.indexOf('computer_') === 0) return { phrase: 'control your computer', label: 'Computer' };
    if (bare.indexOf('browser_') === 0) return { phrase: 'use the browser', label: 'Browser' };
    if (bare.indexOf('schedule_') === 0) return { phrase: 'change a schedule', label: 'Schedule' };
    const human = humanize(bare);
    return { phrase: 'use ' + human, label: human.charAt(0).toUpperCase() + human.slice(1) };
  }

  function baseName(path) {
    const parts = String(path || '').replace(/\\/g, '/').split('/').filter(Boolean);
    return parts.length ? parts[parts.length - 1] : String(path || '');
  }

  function describeApproval(input) {
    const source = input && typeof input === 'object' ? input : {};
    const rawAction = String(source.action || '').trim();
    const rawName = String(source.name || '').trim();
    let action = '';
    if (rawAction) action = rawAction;
    else if (rawName) action = /[:.]/.test(rawName) ? rawName : 'tool:' + rawName;
    const rule = actionRule(action);
    const resource = collapse(String(source.resource || '').trim());
    const meta = parseObject(source.metadata);

    // The target is kept whole: a basename or a channel prefix cannot be
    // judged the way the real workspace or recipient can.
    let usedTarget = false;
    let sentence = 'LEO wants to ' + rule.phrase + '.';
    if (resource && rule.target === 'file' && rule.verb) {
      sentence = 'LEO wants to ' + rule.verb + ' ' + resource + '.';
      usedTarget = true;
    } else if (resource && rule.target === 'workspace') {
      sentence = 'LEO wants to ' + rule.phrase + ' in ' + resource + '.';
      usedTarget = true;
    } else if (resource && rule.target === 'channel') {
      sentence = 'LEO wants to ' + rule.phrase + ' to ' + resource + '.';
      usedTarget = true;
    }

    const metaCommand = argText(meta.command);
    const metaPreview = argText(meta.command_preview);
    const passedCommand = argText(source.command);
    const command = metaCommand || metaPreview || passedCommand;
    const commandPreview = Boolean(command) && !metaCommand;

    const facts = [];
    if (resource && !usedTarget) facts.push('Target: ' + resource);
    [['action_class', 'Action'], ['title', 'Request'], ['content_preview', 'Content']]
      .forEach(([key, label]) => {
        const value = argText(meta[key]);
        if (value) facts.push(label + ': ' + collapse(value, 200));
      });

    let why = '';
    for (const candidate of [meta.risk_reason, source.reason]) {
      const text = collapse(argText(candidate), 300);
      if (text && !GENERIC_REASONS[text.toLowerCase()]) { why = text; break; }
    }

    const risk = String(source.risk || '').trim().toLowerCase();
    const info = { sentence, toolLabel: rule.label };
    if (command) info.command = command;
    if (commandPreview) info.commandPreview = true;
    if (facts.length) info.facts = facts;
    if (why) info.why = why;
    if (risk) info.risk = risk;
    return info;
  }

  window.LEO_ACTIVITY = Object.freeze({
    parseToolArgs: parseObject,
    parseMetadata: parseObject,
    describeToolCall,
    describeApproval,
  });
})();

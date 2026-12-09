/* LEO Agent desktop bootstrap: router, sidebar, theme, shortcuts, health.
 * Sandboxed renderer: no node APIs, no inline scripts (CSP forbids them).
 * Every server-derived string is inserted with textContent. */

import { icon } from './icons.js';
import { get } from './lib/api.js';
import { createStore, createRouter, createToasts } from './lib/store.js';

const VIEWS = [
  { id: 'chat', label: 'Chat', icon: 'chat' },
  { id: 'tasks', label: 'Tasks', icon: 'tasks' },
  { id: 'agents', label: 'Agents', icon: 'agents' },
  { id: 'skills', label: 'Skills', icon: 'skills' },
  { id: 'memory', label: 'Memory', icon: 'memory' },
  { id: 'models', label: 'Models', icon: 'models' },
  { id: 'tools', label: 'Tools', icon: 'tools' },
  { id: 'approvals', label: 'Approvals', icon: 'approvals' },
  { id: 'integrations', label: 'Integrations', icon: 'integrations' },
  { id: 'events', label: 'Events', icon: 'events' },
  { id: 'settings', label: 'Settings', icon: 'settings' },
];
const VIEW_BY_ID = new Map(VIEWS.map((v) => [v.id, v]));

const THEME_KEY = 'leo_desktop_theme';
const SIDEBAR_KEY = 'leo_desktop_sidebar';
const THEMES = ['system', 'light', 'dark'];
const THEME_ICON = { system: 'monitor', light: 'sun', dark: 'moon' };

const $ = (id) => document.getElementById(id);
const viewEl = $('view');
const titleEl = $('view-title');
const actionsEl = $('view-actions');
const sidebarToggle = $('sidebar-toggle');
const themeToggle = $('theme-toggle');
const healthEl = $('health-indicator');

// Capability check: icons.js is the design owner's file; a missing icon must
// degrade to an empty span rather than break the shell.
function safeIcon(name) {
  const holder = document.createElement('span');
  try {
    const node = icon(name);
    if (node) holder.appendChild(node);
  } catch {
    /* unknown icon: leave the span empty */
  }
  return holder;
}

function fillIconHosts(root = document) {
  for (const host of root.querySelectorAll('[data-icon]')) {
    if (host.childElementCount) continue;
    host.appendChild(safeIcon(host.dataset.icon));
  }
}

const toasts = createToasts($('toast-region'));
const store = createStore({
  view: 'chat',
  theme: readTheme(),
  sidebarCollapsed: readSidebar(),
});

/* ---------------- theme ---------------- */

function readTheme() {
  try {
    const value = localStorage.getItem(THEME_KEY);
    return THEMES.includes(value) ? value : 'system';
  } catch {
    return 'system';
  }
}

function applyTheme(theme) {
  const html = document.documentElement;
  // "system" removes the attribute so tokens.css can follow prefers-color-scheme.
  if (theme === 'system') html.removeAttribute('data-theme');
  else html.setAttribute('data-theme', theme);
  if (themeToggle) {
    themeToggle.replaceChildren(safeIcon(THEME_ICON[theme] || 'monitor'));
    themeToggle.setAttribute('aria-label', `Theme: ${theme}. Switch theme`);
  }
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch {
    /* storage blocked: theme still applies for this session */
  }
}

function cycleTheme() {
  const next = THEMES[(THEMES.indexOf(store.get().theme) + 1) % THEMES.length];
  store.set({ theme: next });
  applyTheme(next);
}

/* ---------------- sidebar ---------------- */

function readSidebar() {
  try {
    return localStorage.getItem(SIDEBAR_KEY) === 'collapsed';
  } catch {
    return false;
  }
}

function applySidebar(collapsed) {
  document.body.classList.toggle('sidebar-collapsed', collapsed);
  sidebarToggle?.setAttribute('aria-expanded', String(!collapsed));
  try {
    localStorage.setItem(SIDEBAR_KEY, collapsed ? 'collapsed' : 'expanded');
  } catch {
    /* storage blocked */
  }
}

function toggleSidebar() {
  const collapsed = !store.get().sidebarCollapsed;
  store.set({ sidebarCollapsed: collapsed });
  applySidebar(collapsed);
}

/* ---------------- platform ---------------- */

function detectPlatform() {
  const normalize = (raw) => {
    const value = String(raw || '').toLowerCase();
    if (/mac|darwin/.test(value)) return 'darwin';
    if (/win/.test(value)) return 'win32';
    if (/linux|bsd/.test(value)) return 'linux';
    return value || 'unknown';
  };
  const bridged = globalThis.leo?.platform;
  if (typeof bridged === 'string' && bridged) return normalize(bridged);
  const ua = navigator.userAgentData?.platform;
  if (typeof ua === 'string' && ua) return normalize(ua);
  return normalize(navigator.platform);
}

/* ---------------- views ---------------- */

const VIEW_MODULES = {
  chat: () => import('./views/chat.js'),
  tasks: () => import('./views/tasks.js'),
  agents: () => import('./views/agents.js'),
  skills: () => import('./views/skills.js'),
  memory: () => import('./views/memory.js'),
  models: () => import('./views/models.js'),
  tools: () => import('./views/tools.js'),
  approvals: () => import('./views/approvals.js'),
  integrations: () => import('./views/integrations.js'),
  events: () => import('./views/events.js'),
  settings: () => import('./views/settings.js'),
};

function placeholder(container, view) {
  container.replaceChildren();
  const empty = document.createElement('div');
  empty.className = 'empty';

  const iconHost = document.createElement('div');
  iconHost.className = 'empty__icon';
  iconHost.appendChild(safeIcon(view.icon));
  empty.appendChild(iconHost);

  const title = document.createElement('span');
  title.className = 'empty__title';
  title.textContent = view.label;
  empty.appendChild(title);

  const text = document.createElement('span');
  text.className = 'empty__hint';
  text.textContent = 'Coming soon';
  empty.appendChild(text);

  container.appendChild(empty);
}

let mountToken = 0;
let activeTeardown = null;

async function mountView(id) {
  const view = VIEW_BY_ID.get(id) || VIEW_BY_ID.get('chat');
  const token = ++mountToken;

  // Tear down the previous view first: a chat view owns SSE streams and
  // timers that must not keep running (or answering into a detached DOM)
  // after the user navigates away.
  if (typeof activeTeardown === 'function') {
    try { await activeTeardown(); } catch (err) { console.error('view teardown failed', err); }
  }
  activeTeardown = null;

  store.set({ view: view.id });
  if (titleEl) titleEl.textContent = view.label;
  document.title = `${view.label} · LEO Agent`;
  actionsEl?.replaceChildren();

  for (const item of document.querySelectorAll('.nav-item[data-view]')) {
    const active = item.dataset.view === view.id;
    if (active) item.setAttribute('aria-current', 'page');
    else item.removeAttribute('aria-current');
  }

  viewEl?.classList.remove('is-entering');
  // Force a reflow so the enter animation restarts on every navigation.
  void viewEl?.offsetWidth;
  viewEl?.classList.add('is-entering');

  const container = document.createElement('div');
  container.className = 'view__body';
  viewEl?.replaceChildren(container);

  // Only the import is allowed to mean "module not built yet". An error
  // thrown inside mount() is a real bug and must show the error state, not a
  // "Coming soon" placeholder that hides it.
  let mod;
  try {
    mod = await VIEW_MODULES[view.id]();
  } catch (err) {
    if (token !== mountToken) return;
    console.debug(`view ${view.id} not available yet`, err);
    placeholder(container, view);
    return;
  }
  if (token !== mountToken) return; // a newer navigation superseded this one

  try {
    if (typeof mod.mount === 'function') {
      const teardown = await mod.mount(container);
      if (token === mountToken && typeof teardown === 'function') activeTeardown = teardown;
      else if (token === mountToken && typeof mod.unmount === 'function') activeTeardown = () => mod.unmount();
    } else {
      placeholder(container, view);
    }
  } catch (err) {
    if (token !== mountToken) return;
    console.error(`view ${view.id} failed to mount`, err);
    showError(container, view);
  }
}

function showError(container, view) {
  container.replaceChildren();
  const box = document.createElement('div');
  box.className = 'empty';
  const title = document.createElement('span');
  title.className = 'empty__title';
  title.textContent = `${view.label} could not load`;
  const text = document.createElement('span');
  text.className = 'empty__hint';
  text.textContent = 'Something went wrong while opening this view. Try again.';
  const retry = document.createElement('button');
  retry.type = 'button';
  retry.className = 'btn btn--secondary';
  retry.textContent = 'Retry';
  retry.addEventListener('click', () => void mountView(view.id));
  box.append(title, text, retry);
  container.appendChild(box);
}

const router = createRouter(
  Object.fromEntries(VIEWS.map((v) => [v.id, () => mountView(v.id)])),
  { fallback: 'chat', onChange: (id) => store.set({ view: id }) },
);

/* ---------------- health ---------------- */

let healthTimer = null;

async function refreshHealth() {
  if (!healthEl) return;
  const text = healthEl.querySelector('.health__text');
  try {
    const payload = await get('/health');
    const status = String(payload?.status || (payload?.ok ? 'ok' : 'unknown')).toLowerCase();
    const ok = payload?.ok === true || status === 'ok' || status === 'healthy';
    healthEl.dataset.state = ok ? 'ok' : 'degraded';
    if (text) text.textContent = ok ? `LEO online · v${payload?.version ?? '?'}` : `LEO ${status}`;
  } catch {
    // Offline is an expected state while the backend starts: never a modal.
    healthEl.dataset.state = 'offline';
    if (text) text.textContent = 'LEO offline · retrying';
  }
}

function startHealth() {
  void refreshHealth();
  healthTimer = setInterval(refreshHealth, 15000);
}

/* ---------------- shortcuts ---------------- */

function isEditable(target) {
  if (!target || !(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
}

function onKeydown(event) {
  const mod = event.metaKey || event.ctrlKey;
  if (!mod) return;

  if (event.key === 'b' || event.key === 'B') {
    event.preventDefault();
    toggleSidebar();
    return;
  }
  if (event.key === 'k' || event.key === 'K') {
    // Reserved for the command palette (a later wave); do not hijack editing.
    return;
  }
  // Cmd/Ctrl+1..9 -> first nine views (chat … integrations).
  if (!isEditable(event.target) && /^[1-9]$/.test(event.key)) {
    const view = VIEWS[Number(event.key) - 1];
    if (view) {
      event.preventDefault();
      router.go(view.id);
    }
  }
}

/* ---------------- boot ---------------- */

function boot() {
  document.documentElement.setAttribute('data-platform', detectPlatform());

  fillIconHosts();
  applyTheme(store.get().theme);
  applySidebar(store.get().sidebarCollapsed);

  sidebarToggle?.addEventListener('click', toggleSidebar);
  themeToggle?.addEventListener('click', cycleTheme);
  healthEl?.addEventListener('click', () => void refreshHealth());
  document.addEventListener('keydown', onKeydown);

  router.start();
  startHealth();

  // Stop polling when the window is hidden; refresh when it returns.
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (healthTimer) clearInterval(healthTimer);
      healthTimer = null;
    } else if (!healthTimer) {
      startHealth();
    }
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot, { once: true });
} else {
  boot();
}

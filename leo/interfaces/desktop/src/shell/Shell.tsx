/* The LEO Agent shell: titlebar, glass sidebar, view header and the routed
 * view. One glass layer per region (sidebar); content sits on the field.
 *
 * Sandboxed renderer rules: no node APIs, every server-derived string is a
 * React text child (never HTML), and no network beyond the local backend. */

import '../../../static/ui/updates.js';
import { createElement, Suspense, lazy, useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { get } from '@/lib/api';
import { Icon, type IconName } from '@/lib/icons';
import { useHashRoute } from '@/lib/useHashRoute';
import { ShellProvider } from './ViewContext';
import { ErrorState, SkeletonRows } from './primitives';

type ViewEntry = { id: string; label: string; icon: IconName; load: () => Promise<{ default: React.ComponentType }> };

const VIEWS: ViewEntry[] = [
  { id: 'chat', label: 'Chat', icon: 'chat', load: () => import('@/views/chat') },
  { id: 'tasks', label: 'Tasks', icon: 'tasks', load: () => import('@/views/tasks') },
  { id: 'agents', label: 'Agents', icon: 'agents', load: () => import('@/views/agents') },
  { id: 'skills', label: 'Skills', icon: 'skills', load: () => import('@/views/skills') },
  { id: 'memory', label: 'Memory', icon: 'memory', load: () => import('@/views/memory') },
  { id: 'models', label: 'Models', icon: 'models', load: () => import('@/views/models') },
  { id: 'tools', label: 'Tools', icon: 'tools', load: () => import('@/views/tools') },
  { id: 'computer', label: 'Computer', icon: 'monitor', load: () => import('@/views/computer') },
  { id: 'approvals', label: 'Approvals', icon: 'approvals', load: () => import('@/views/approvals') },
  { id: 'integrations', label: 'Integrations', icon: 'integrations', load: () => import('@/views/integrations') },
  { id: 'events', label: 'Events', icon: 'events', load: () => import('@/views/events') },
  { id: 'settings', label: 'Settings', icon: 'settings', load: () => import('@/views/settings') },
];

const VIEW_IDS = VIEWS.map((v) => v.id);
const VIEW_BY_ID = new Map(VIEWS.map((v) => [v.id, v]));

// Each view is its own chunk, loaded the first time it is opened.
const LAZY = new Map(VIEWS.map((v) => [v.id, lazy(v.load)]));

const THEME_KEY = 'leo_desktop_theme';
const SIDEBAR_KEY = 'leo_desktop_sidebar';
const THEMES = ['system', 'light', 'dark'] as const;
type Theme = (typeof THEMES)[number];
const THEME_ICON: Record<Theme, IconName> = { system: 'monitor', light: 'sun', dark: 'moon' };

function readStored(key: string, fallback: string): string {
  try {
    return localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}

function writeStored(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* storage blocked: the setting still applies for this session */
  }
}

const DARK_QUERY = '(prefers-color-scheme: dark)';

/** Resolve the stored preference to the concrete theme. */
function resolveTheme(theme: Theme): 'light' | 'dark' {
  if (theme === 'light' || theme === 'dark') return theme;
  return globalThis.matchMedia?.(DARK_QUERY).matches ? 'dark' : 'light';
}

/** Always publish an explicit data-theme: both the design tokens and
 *  Tailwind's dark: utilities follow this attribute. "system" is resolved
 *  against the OS preference and kept in sync when it changes. */
function applyTheme(theme: Theme) {
  document.documentElement.setAttribute('data-theme', resolveTheme(theme));
}

function detectPlatform(): string {
  const normalize = (raw: unknown) => {
    const value = String(raw || '').toLowerCase();
    if (/mac|darwin/.test(value)) return 'darwin';
    if (/win/.test(value)) return 'win32';
    if (/linux|bsd/.test(value)) return 'linux';
    return value || 'unknown';
  };
  const bridged = (globalThis as { leo?: { platform?: unknown } }).leo?.platform;
  if (typeof bridged === 'string' && bridged) return normalize(bridged);
  const ua = (navigator as Navigator & { userAgentData?: { platform?: string; platforms?: { platform: string }[] } }).userAgentData;
  const hint = ua?.platforms?.[0]?.platform ?? ua?.platform;
  if (typeof hint === 'string' && hint) return normalize(hint);
  return normalize(navigator.platform);
}

function isEditable(target: EventTarget | null): boolean {
  if (!target || !(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
}

type HealthState = { state: 'ok' | 'degraded' | 'offline' | 'loading'; label: string };

function useHealth(): [HealthState, () => void] {
  const [health, setHealth] = useState<HealthState>({ state: 'loading', label: 'Checking LEO…' });

  const refresh = useCallback(async () => {
    try {
      const payload = await get<{ ok?: boolean; status?: string; version?: string }>('/health');
      const status = String(payload?.status || (payload?.ok ? 'ok' : 'unknown')).toLowerCase();
      const ok = payload?.ok === true || status === 'ok' || status === 'healthy';
      setHealth(ok ? { state: 'ok', label: `LEO online · v${payload?.version ?? '?'}` } : { state: 'degraded', label: `LEO ${status}` });
    } catch {
      // Offline is an expected state while the backend starts: never a modal.
      setHealth({ state: 'offline', label: 'LEO offline · retrying' });
    }
  }, []);

  useEffect(() => {
    let timer: ReturnType<typeof setInterval> | null = null;
    const start = () => {
      void refresh();
      timer = setInterval(() => void refresh(), 15000);
    };
    start();
    // Stop polling while the window is hidden; refresh when it returns.
    const onVisibility = () => {
      if (document.hidden) {
        if (timer) clearInterval(timer);
        timer = null;
      } else if (!timer) start();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      if (timer) clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [refresh]);

  return [health, refresh];
}

export function Shell() {
  const [view, go] = useHashRoute(VIEW_IDS, 'chat');
  const [theme, setTheme] = useState<Theme>(() => {
    const stored = readStored(THEME_KEY, 'system');
    return (THEMES as readonly string[]).includes(stored) ? (stored as Theme) : 'system';
  });
  const [collapsed, setCollapsed] = useState(() => readStored(SIDEBAR_KEY, 'expanded') === 'collapsed');
  const [headerActions, setHeaderActions] = useState<ReactNode>(null);
  const [health, refreshHealth] = useHealth();

  const entry = VIEW_BY_ID.get(view) ?? VIEWS[0];

  useEffect(() => {
    document.documentElement.setAttribute('data-platform', detectPlatform());
  }, []);

  useEffect(() => {
    applyTheme(theme);
    writeStored(THEME_KEY, theme);
    if (theme !== 'system') return undefined;
    const media = globalThis.matchMedia?.(DARK_QUERY);
    if (!media) return undefined;
    const onChange = () => applyTheme('system');
    media.addEventListener('change', onChange);
    return () => media.removeEventListener('change', onChange);
  }, [theme]);

  useEffect(() => {
    writeStored(SIDEBAR_KEY, collapsed ? 'collapsed' : 'expanded');
  }, [collapsed]);

  useEffect(() => {
    document.title = `${entry.label} · LEO Agent`;
    // A view's header actions belong to that view only.
    setHeaderActions(null);
  }, [entry.label]);

  // Shortcuts: ⌘B toggles the sidebar, ⌘1..9 jump to the first nine views.
  useEffect(() => {
    const onKeydown = (event: KeyboardEvent) => {
      if (!(event.metaKey || event.ctrlKey)) return;
      if (event.key === 'b' || event.key === 'B') {
        event.preventDefault();
        setCollapsed((c) => !c);
        return;
      }
      if (!isEditable(event.target) && /^[1-9]$/.test(event.key)) {
        const target = VIEWS[Number(event.key) - 1];
        if (target) {
          event.preventDefault();
          go(target.id);
        }
      }
    };
    document.addEventListener('keydown', onKeydown);
    return () => document.removeEventListener('keydown', onKeydown);
  }, [go]);

  const cycleTheme = useCallback(() => {
    setTheme((current) => THEMES[(THEMES.indexOf(current) + 1) % THEMES.length]);
  }, []);

  const Chat = LAZY.get("chat")!;
  const Actions = LAZY.get(entry.id)!;
  const nav = useMemo(
    () =>
      VIEWS.map((v) => (
        <button
          key={v.id}
          type="button"
          className="nav-item"
          data-active={v.id === entry.id || undefined}
          aria-current={v.id === entry.id ? 'page' : undefined}
          aria-label={v.label}
          title={collapsed ? v.label : undefined}
          onClick={() => go(v.id)}
        >
          <Icon name={v.icon} className="nav-item__icon" />
          <span className="nav-item__label">{v.label}</span>
        </button>
      )),
    [entry.id, go, collapsed],
  );

  return (
    <ShellProvider go={go} setHeaderActions={setHeaderActions}>
      <div className="app-field" aria-hidden />
      <div className="app" data-sidebar={collapsed ? 'collapsed' : 'expanded'}>
        <header className="titlebar">
          <button type="button" className="titlebar__button" aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'} aria-expanded={!collapsed} onClick={() => setCollapsed((c) => !c)}>
            <Icon name="sidebar" />
          </button>
          <span className="titlebar__title">
            <img src="/assets/brand/leo.svg" alt="" />
            LEO Agent
          </span>
          {createElement('leo-updates')}
          <button type="button" className="titlebar__button" aria-label={`Theme: ${theme}. Switch theme`} onClick={cycleTheme}>
            <Icon name={THEME_ICON[theme]} />
          </button>
        </header>

        <div className="app__body">
          <nav className="sidebar" aria-label="Main">
            <div className="sidebar__nav">{nav}</div>
            <button type="button" className={`health health--${health.state}`} onClick={() => void refreshHealth()} title="Check LEO again">
              <span className="health__dot" aria-hidden />
              <span className="health__text">{health.label}</span>
            </button>
          </nav>

          <main className="content" id="main">
            <header className="view-header">
              <h1 className="view-header__title">{entry.label}</h1>
              <div className="view-header__actions">{headerActions}</div>
            </header>
            <div className="view-body" inert={entry.id !== "chat"} style={{ gridArea: "2 / 1", visibility: entry.id === "chat" ? "visible" : "hidden" }}>
              <Suspense fallback={<SkeletonRows rows={4} />}><Chat /></Suspense>
            </div>
            {entry.id !== "chat" && <div className="view-body" style={{ gridArea: "2 / 1" }} key={entry.id}>
              <Suspense fallback={<SkeletonRows rows={4} className="view-loading" />}>
                <Actions />
              </Suspense>
            </div>}
          </main>
        </div>
      </div>
    </ShellProvider>
  );
}

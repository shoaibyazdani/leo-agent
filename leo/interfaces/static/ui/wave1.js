/* LEO Wave 1 dashboard panels.
 *
 * Agent, Ideas, Goals and Library are injected at runtime because index.html
 * is outside this feature's ownership (ui/onboarding.js follows the same
 * pattern). Every panel degrades to an honest, quiet empty state when its
 * backend route is not installed in the running build: a 404/501 disables the
 * panel instead of raising, and a manual Retry is always offered.
 *
 * Rendering is DOM-only: server data enters through text nodes or validated
 * attributes, never through innerHTML.
 */

(() => {
  'use strict';

  if (window.LEO_WAVE1) return;

  // ---- routes and view metadata ------------------------------------------

  const ROUTES = {
    profile: '/agent/profile',
    activity: '/agent/activity',
    ideas: '/ideas',
    goals: '/goals',
    artifacts: '/artifacts',
    browser: '/browser/session',
    browserShot: '/browser/session/screenshot',
  };

  const VIEWS = {
    agent: {
      title: 'Agent',
      eyebrow: 'OPERATOR AGENT',
      lede: 'One profile, one timeline: what LEO is doing, what is paused, and what needs you.',
      icon: 'agents',
    },
    ideas: {
      title: 'Ideas',
      eyebrow: 'PROACTIVE INBOX',
      lede: 'Suggestions drawn from memory, goals and schedules. Accept one to turn it into work; dismiss to teach the generator.',
      icon: 'bolt',
    },
    goals: {
      title: 'Goals',
      eyebrow: 'STANDING OBJECTIVES',
      lede: 'Long-running objectives with a judge loop. Pause keeps the plan; complete closes it.',
      icon: 'tasks',
    },
    library: {
      title: 'Library',
      eyebrow: 'ARTIFACT ARCHIVE',
      lede: 'Everything LEO produced, kept on disk with preview, sharing and retention.',
      icon: 'file',
    },
  };

  const IDEA_FILTERS = [
    { key: 'all', label: 'All' },
    { key: 'open', label: 'Open' },
    { key: 'accepted', label: 'Accepted' },
    { key: 'dismissed', label: 'Dismissed' },
    { key: 'snoozed', label: 'Snoozed' },
  ];

  const CLOSED_GOAL_STATUSES = new Set(['completed', 'complete', 'done', 'cancelled', 'canceled', 'failed', 'archived']);

  let currentView = 'chat';

  // ---- tiny DOM helpers ---------------------------------------------------

  function h(tag, attrs, ...children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [key, value] of Object.entries(attrs)) {
        if (value === null || value === undefined || value === false) continue;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = String(value);
        else if (key.startsWith('on') && typeof value === 'function') node.addEventListener(key.slice(2), value);
        else node.setAttribute(key, String(value));
      }
    }
    appendChildren(node, children);
    return node;
  }

  function appendChildren(node, children) {
    for (const child of children) {
      if (child === null || child === undefined || child === false || child === true) continue;
      if (Array.isArray(child)) { appendChildren(node, child); continue; }
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
  }

  const SVG_NS = 'http://www.w3.org/2000/svg';

  function icon(name, cls = 'icon') {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(SVG_NS, 'use');
    use.setAttribute('href', `#i-${name}`);
    svg.append(use);
    return svg;
  }

  const $ = (id) => document.getElementById(id);

  // ---- tolerant data helpers ---------------------------------------------
  // Backend branches land separately, so field names are read defensively:
  // accept the documented envelope or a bare object/list.

  function textOf(value, fallback = '') {
    if (value === null || value === undefined) return fallback;
    const text = String(value).trim();
    return text || fallback;
  }

  function firstString(source, keys) {
    if (!source || typeof source !== 'object') return '';
    for (const key of keys) {
      const value = source[key];
      if (typeof value === 'string' && value.trim()) return value.trim();
      if (typeof value === 'number' && Number.isFinite(value)) return String(value);
    }
    return '';
  }

  function objectFrom(data, keys, depth = 0) {
    if (!data || typeof data !== 'object' || Array.isArray(data) || depth > 2) return null;
    for (const key of keys) {
      const value = data[key];
      if (value && typeof value === 'object' && !Array.isArray(value)) return value;
    }
    if (data.data && typeof data.data === 'object') return objectFrom(data.data, keys, depth + 1);
    return data;
  }

  function listFrom(data, keys, depth = 0) {
    if (Array.isArray(data)) return data;
    if (!data || typeof data !== 'object' || depth > 2) return [];
    for (const key of keys) {
      const value = data[key];
      if (Array.isArray(value)) return value;
      if (value && typeof value === 'object') {
        const nested = listFrom(value, keys, depth + 1);
        if (nested.length) return nested;
      }
    }
    for (const key of ['items', 'results', 'entries']) if (Array.isArray(data[key])) return data[key];
    if (data.data) return listFrom(data.data, keys, depth + 1);
    return [];
  }

  function formatWhen(value) {
    if (value === null || value === undefined || value === '') return '';
    if (typeof value === 'number' || /^\d{10,13}$/.test(String(value))) {
      const n = Number(value);
      const date = new Date(n > 1e12 ? n : n * 1000);
      return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
    }
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
  }

  function formatBytes(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n < 0) return '';
    if (n < 1024) return `${n} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let size = n;
    let index = -1;
    do { size /= 1024; index += 1; } while (size >= 1024 && index < units.length - 1);
    return `${size.toFixed(size >= 10 ? 0 : 1)} ${units[index]}`;
  }

  function initials(name) {
    const words = String(name || 'LEO').trim().split(/\s+/).slice(0, 2);
    return words.map((word) => word.charAt(0).toUpperCase()).join('') || 'L';
  }

  // Only http(s), safe image data URIs and relative paths may become src/href.
  function safeImageUrl(value) {
    const url = textOf(value);
    if (!url) return '';
    if (/^data:image\/(png|jpe?g|gif|webp|avif);base64,/i.test(url)) return url;
    if (/^https?:\/\//i.test(url)) return url;
    if (!/^[a-z][a-z0-9+.-]*:/i.test(url) && !url.startsWith('//')) return url;
    return '';
  }

  function safeLinkUrl(value) {
    const url = textOf(value);
    if (!url) return '';
    if (/^https?:\/\//i.test(url)) return url;
    if (url.startsWith('/') && !url.startsWith('//')) return url;
    return '';
  }

  // ---- feedback helpers ---------------------------------------------------

  function errorMessage(error) {
    if (!error) return 'Unknown error';
    if (typeof error === 'string') return error;
    return textOf(error.message, 'Request failed');
  }

  function isUnavailable(error) {
    const status = error && (error.status ?? error.statusCode);
    return status === 404 || status === 501;
  }

  function actionError(error) {
    const status = error && (error.status ?? error.statusCode);
    if (status === 404 || status === 501) {
      window.LEO.toast('This action is not available in this build.', 'warn');
    } else if (status === 403) {
      window.LEO.toast(`Needs approval: ${errorMessage(error)}`, 'warn');
    } else {
      window.LEO.toast(errorMessage(error), 'danger');
    }
  }

  const toast = (message, kind) => window.LEO.toast(message, kind);
  const call = (path, options) => window.LEO.api(path, options);

  async function probe(path) {
    try {
      return { ok: true, data: await call(path) };
    } catch (error) {
      return { ok: false, error, unavailable: isUnavailable(error) };
    }
  }

  async function copyText(value) {
    try { await navigator.clipboard.writeText(value); return true; }
    catch { return false; }
  }

  // ---- shared render pieces ----------------------------------------------

  function badge(value, tone) {
    const label = textOf(value, 'unknown');
    const kind = tone || badgeTone(label);
    return h('span', { class: `badge${kind ? ` badge--${kind}` : ''}` }, label);
  }

  function badgeTone(value) {
    const v = String(value).toLowerCase();
    if (['active', 'accepted', 'completed', 'complete', 'done', 'ok', 'ready', 'success', 'available', 'healthy', 'configured', 'enabled'].includes(v)) return 'success';
    if (['paused', 'pending', 'snoozed', 'waiting', 'blocked', 'warn', 'degraded', 'running', 'verifying'].includes(v)) return 'warn';
    if (['failed', 'error', 'dismissed', 'cancelled', 'canceled', 'denied', 'danger'].includes(v)) return 'danger';
    if (['new', 'idea', 'info', 'open'].includes(v)) return 'accent';
    return '';
  }

  function skeleton(rows = 3) {
    const host = h('div', { class: 'w1-skeleton', 'aria-hidden': 'true' });
    for (let i = 0; i < rows; i += 1) {
      host.append(h('div', { class: 'skeleton skeleton--wide' }), h('div', { class: 'skeleton skeleton--short' }));
    }
    return host;
  }

  function emptyBlock(title, message, iconName = 'memory') {
    return h('div', { class: 'empty' },
      icon(iconName, 'icon icon--lg'),
      h('span', { class: 'empty__title' }, title),
      h('span', { class: 'empty__text' }, message),
    );
  }

  function unavailableBlock(title, detail, retry) {
    const children = [
      icon('alert', 'icon icon--lg'),
      h('span', { class: 'empty__title' }, `${title} is not available in this build`),
      h('span', { class: 'empty__text' }, detail || 'The panel appears automatically when its backend route is installed.'),
    ];
    if (retry) {
      children.push(h('button', { class: 'btn btn--ghost btn--sm', type: 'button', onclick: retry }, icon('refresh', 'icon icon--sm'), 'Check again'));
    }
    return h('div', { class: 'empty w1-unavailable' }, children);
  }

  function errorBlock(message, retry) {
    const children = [
      icon('alert'),
      h('span', { class: 'error-state__title' }, 'Could not load this panel'),
      h('span', { class: 'error-state__text' }, message || 'Unknown error'),
    ];
    if (retry) children.push(h('button', { class: 'btn btn--secondary btn--sm', type: 'button', onclick: retry }, 'Retry'));
    return h('div', { class: 'error-state' }, children);
  }

  function panelHead(title, ...actions) {
    return h('div', { class: 'panel__head' },
      h('span', { class: 'panel__title' }, title),
      actions.length ? h('span', { class: 'w1-toolbar__group' }, actions) : null,
    );
  }

  function refreshButton(target, label) {
    return h('button', {
      class: 'icon-btn', type: 'button', 'data-w1-refresh': target,
      'aria-label': label, 'data-tip': label,
    }, icon('refresh', 'icon icon--sm'));
  }

  // ---- Agent panel --------------------------------------------------------

  const agentPanel = {
    profileHost: null,
    activityHost: null,
    browserHost: null,
    browserBadgeHost: null,
    browserMetaHost: null,
    browserControlsHost: null,
    browserShotHost: null,

    profile: null,
    profileState: 'idle',
    profileError: '',
    activity: [],
    activityState: 'idle',
    activityError: '',
    browser: null,
    browserState: 'idle',
    shotUrl: '',
    shotObjectUrl: false,
    shotTimer: null,
    busy: false,

    mount(body) {
      this.profileHost = h('div', { class: 'panel w1-profile-panel' });
      this.activityHost = h('div', { 'aria-live': 'polite' });
      this.browserShotHost = h('div', { class: 'w1-browser__shot-host' });
      this.browserBadgeHost = h('span', { class: 'w1-toolbar__group' });
      this.browserMetaHost = h('span', { class: 'row__meta' });
      this.browserControlsHost = h('div', { class: 'w1-toolbar__group' });
      this.browserHost = h('div', { class: 'panel panel--flush mt-4', hidden: true },
        h('div', { class: 'panel__head' },
          h('span', { class: 'panel__title' }, 'Browser'),
          h('span', { class: 'w1-toolbar__group' }, this.browserBadgeHost, refreshButton('browser', 'Refresh browser session')),
        ),
        h('div', { class: 'panel__body' },
          this.browserShotHost,
          h('div', { class: 'w1-toolbar mt-4' }, this.browserMetaHost, this.browserControlsHost),
        ),
      );
      body.append(
        h('div', { class: 'grid' },
          h('div', { class: 'span-4' }, this.profileHost),
          h('div', { class: 'span-8' },
            h('div', { class: 'panel panel--flush' },
              panelHead('Activity', refreshButton('activity', 'Refresh agent activity')),
              h('div', { class: 'panel__body' }, this.activityHost),
            ),
          ),
        ),
        this.browserHost,
      );
      this.renderProfile();
      this.renderActivity();
    },

    async load() {
      await Promise.all([this.loadProfile(), this.loadActivity(), this.loadBrowser()]);
    },

    async loadProfile() {
      if (this.profileState === 'idle') { this.profileState = 'loading'; this.renderProfile(); }
      const result = await probe(ROUTES.profile);
      if (result.ok) {
        this.profile = objectFrom(result.data, ['profile', 'agent', 'identity']) || {};
        this.profileState = 'ready';
      } else if (result.unavailable) {
        this.profileState = 'unavailable';
      } else {
        this.profileState = 'error';
        this.profileError = errorMessage(result.error);
      }
      this.renderProfile();
    },

    renderProfile() {
      const host = this.profileHost;
      if (!host) return;
      host.replaceChildren(panelHead('Profile', refreshButton('profile', 'Refresh agent profile')));
      if (this.profileState === 'loading' || this.profileState === 'idle') {
        host.append(skeleton(2));
        return;
      }
      if (this.profileState === 'unavailable') {
        host.append(unavailableBlock('Agent profile', 'GET /agent/profile is not installed in this build.', () => {
          this.profileState = 'idle'; this.loadProfile();
        }));
        return;
      }
      if (this.profileState === 'error') {
        host.append(errorBlock(this.profileError, () => this.loadProfile()));
        return;
      }
      const profile = this.profile || {};
      const name = firstString(profile, ['name', 'display_name', 'title']) || 'LEO';
      const paused = profile.paused === true || String(profile.status || '').toLowerCase() === 'paused';
      const avatarUrl = safeImageUrl(firstString(profile, ['avatar_url', 'avatar', 'image_url', 'picture']));
      const head = h('div', { class: 'w1-profile__head' },
        avatarUrl
          ? h('img', { class: 'w1-avatar', src: avatarUrl, alt: '' })
          : h('span', { class: 'w1-avatar w1-avatar--monogram', 'aria-hidden': 'true' }, initials(name)),
        h('div', { class: 'w1-profile__identity' },
          h('div', { class: 'w1-profile__name' }, name),
          h('div', { class: 'w1-profile__meta' }, firstString(profile, ['handle', 'id', 'role']) || 'operator agent'),
          badge(paused ? 'paused' : 'active', paused ? 'warn' : 'success'),
        ),
      );
      const facts = [
        ['Model', firstString(profile, ['model', 'default_model'])],
        ['Provider', firstString(profile, ['provider'])],
        ['Status', firstString(profile, ['status'])],
        ['Persona', firstString(profile, ['persona', 'soul_path', 'persona_file'])],
        ['Updated', formatWhen(profile.updated_at)],
      ].filter(([, value]) => value);
      const actions = h('div', { class: 'w1-profile__actions' },
        h('button', {
          class: `btn ${paused ? 'btn--primary' : 'btn--secondary'} btn--sm`,
          type: 'button',
          onclick: () => this.setPaused(!paused),
        }, icon(paused ? 'play' : 'stop', 'icon icon--sm'), paused ? 'Resume' : 'Pause'),
      );
      host.append(
        head,
        facts.length
          ? h('dl', { class: 'kv w1-profile__facts' }, facts.map(([label, value]) => [h('dt', null, label), h('dd', null, value)]))
          : h('p', { class: 'hint' }, 'The profile endpoint returned no extra details.'),
        actions,
      );
    },

    async setPaused(paused) {
      if (this.busy) return;
      this.busy = true;
      try {
        await call(`${ROUTES.profile}/${paused ? 'pause' : 'resume'}`, { method: 'POST' });
        toast(paused ? 'Agent paused' : 'Agent resumed', 'success');
        await this.loadProfile();
      } catch (error) {
        actionError(error);
      } finally {
        this.busy = false;
      }
    },

    async loadActivity() {
      if (this.activityState === 'idle') { this.activityState = 'loading'; this.renderActivity(); }
      const result = await probe(ROUTES.activity);
      if (result.ok) {
        this.activity = listFrom(result.data, ['activity', 'events', 'items', 'timeline', 'runs']);
        this.activityState = 'ready';
      } else if (result.unavailable) {
        this.activityState = 'unavailable';
      } else {
        this.activityState = 'error';
        this.activityError = errorMessage(result.error);
      }
      this.renderActivity();
    },

    renderActivity() {
      const host = this.activityHost;
      if (!host) return;
      if (this.activityState === 'loading' || this.activityState === 'idle') return host.replaceChildren(skeleton(3));
      if (this.activityState === 'unavailable') {
        return host.replaceChildren(unavailableBlock('Activity timeline', 'GET /agent/activity is not installed in this build.', () => {
          this.activityState = 'idle'; this.loadActivity();
        }));
      }
      if (this.activityState === 'error') return host.replaceChildren(errorBlock(this.activityError, () => this.loadActivity()));
      if (!this.activity.length) return host.replaceChildren(emptyBlock('No activity yet', 'Task transitions, approvals and agent runs appear here as they happen.', 'history'));
      const list = h('ol', { class: 'w1-timeline', 'aria-label': 'Agent activity timeline' });
      for (const raw of this.activity.slice(0, 60)) {
        const item = typeof raw === 'string' ? { summary: raw } : raw;
        if (!item || typeof item !== 'object') continue;
        const title = firstString(item, ['title', 'summary', 'message', 'description', 'detail', 'action', 'kind', 'type']) || 'Activity';
        const status = firstString(item, ['status', 'state', 'outcome']);
        const kind = firstString(item, ['kind', 'type', 'source', 'actor', 'agent', 'role']);
        const when = formatWhen(item.created_at ?? item.timestamp ?? item.ts ?? item.time ?? item.at);
        const id = firstString(item, ['id', 'event_id', 'task_id']);
        const meta = [kind, when, id].filter(Boolean).join(' · ');
        list.append(h('li', { class: 'w1-timeline__item' },
          h('span', { class: 'w1-timeline__dot', 'aria-hidden': 'true' }),
          h('div', { class: 'w1-timeline__body' },
            h('div', { class: 'w1-timeline__head' },
              h('span', { class: 'w1-timeline__title' }, title),
              status ? badge(status) : null,
            ),
            meta ? h('div', { class: 'w1-timeline__meta' }, meta) : null,
          ),
        ));
      }
      host.replaceChildren(list);
    },

    async loadBrowser() {
      const result = await probe(ROUTES.browser);
      if (!result.ok) {
        this.browserState = result.unavailable ? 'unavailable' : 'error';
        this.browser = null;
        this.renderBrowser();
        return;
      }
      const data = result.data || {};
      let session = data;
      if (data.session && typeof data.session === 'object') session = data.session;
      else if (data.browser && typeof data.browser === 'object') session = data.browser;
      const hasSession = session && typeof session === 'object' && Object.keys(session).length > 0
        && data.session !== null && data.browser !== null;
      const available = data.available !== false && hasSession && session.available !== false
        && !['closed', 'inactive', 'none'].includes(String(session.status || '').toLowerCase());
      this.browser = available ? session : null;
      this.browserState = available ? 'ready' : 'unavailable';
      this.renderBrowser();
      if (available) {
        this.loadShot({ quiet: true });
        if (currentView === 'agent') this.startBrowserPolling();
      } else {
        this.stopBrowserPolling();
      }
    },

    isTakenOver() {
      const s = this.browser || {};
      return s.taken_over === true || s.user_controlled === true
        || ['user', 'operator', 'human'].includes(String(s.controller || s.controlled_by || '').toLowerCase());
    },

    renderBrowser() {
      if (!this.browserHost) return;
      if (this.browserState !== 'ready' || !this.browser) {
        this.browserHost.hidden = true;
        this.stopBrowserPolling();
        return;
      }
      this.browserHost.hidden = false;
      const session = this.browser;
      const takenOver = this.isTakenOver();
      const status = firstString(session, ['status']) || (takenOver ? 'user control' : 'agent control');
      this.browserBadgeHost.replaceChildren(badge(takenOver ? 'you control' : status, takenOver ? 'accent' : undefined));
      this.browserMetaHost.textContent = [
        firstString(session, ['url', 'current_url']),
        firstString(session, ['step', 'current_step']),
        formatWhen(session.updated_at),
      ].filter(Boolean).join(' · ') || 'Live browser session';
      this.browserControlsHost.replaceChildren(
        h('button', {
          class: `btn ${takenOver ? 'btn--secondary' : 'btn--primary'} btn--sm`,
          type: 'button',
          onclick: () => this.setControl(!takenOver),
        }, icon(takenOver ? 'play' : 'panel', 'icon icon--sm'), takenOver ? 'Return control' : 'Take over'),
      );
    },

    async setControl(takeover) {
      try {
        await call(`${ROUTES.browser}/${takeover ? 'takeover' : 'release'}`, { method: 'POST' });
        toast(takeover ? 'Browser control handed to you' : 'Browser control returned to the agent', 'success');
        await this.loadBrowser();
      } catch (error) {
        actionError(error);
      }
    },

    async loadShot(options = {}) {
      if (!this.browser || this.shotLoading) return;
      this.shotLoading = true;
      try {
        const response = await call(ROUTES.browserShot, { raw: true });
        const type = String(response.headers.get('content-type') || '').toLowerCase();
        if (type.includes('application/json')) {
          const body = await response.json();
          const value = firstString(body, ['screenshot', 'image', 'data']);
          const mime = firstString(body, ['mime_type', 'content_type']) || 'image/png';
          if (!value) return;
          this.setShot(value.startsWith('data:') ? value : `data:${mime};base64,${value}`);
        } else {
          const blob = await response.blob();
          this.setShot(URL.createObjectURL(blob), true);
        }
      } catch (error) {
        if (!options.quiet && !isUnavailable(error)) actionError(error);
      } finally {
        // One request at a time: a slow screenshot must not pile up behind the
        // 6s interval or render out of order.
        this.shotLoading = false;
      }
    },

    setShot(url, objectUrl = false) {
      if (this.shotObjectUrl && this.shotUrl) URL.revokeObjectURL(this.shotUrl);
      this.shotUrl = url;
      this.shotObjectUrl = objectUrl;
      this.renderShot();
    },

    renderShot() {
      if (!this.browserShotHost) return;
      if (!this.shotUrl) {
        this.browserShotHost.replaceChildren(h('div', { class: 'w1-browser__shot w1-browser__shot--empty' }, 'No live screenshot yet'));
        return;
      }
      this.browserShotHost.replaceChildren(h('img', { class: 'w1-browser__shot', src: this.shotUrl, alt: 'Live browser screenshot' }));
    },

    startBrowserPolling() {
      this.stopBrowserPolling();
      if (this.browserState !== 'ready' || currentView !== 'agent') return;
      this.shotTimer = setInterval(() => {
        if (document.hidden || currentView !== 'agent') return;
        this.loadShot({ quiet: true });
      }, 6000);
    },

    stopBrowserPolling() {
      if (this.shotTimer) { clearInterval(this.shotTimer); this.shotTimer = null; }
    },
  };

  // ---- Ideas panel --------------------------------------------------------

  const ideasPanel = {
    host: null,
    toolbar: null,
    filterHost: null,
    generateBtn: null,
    state: 'idle',
    error: '',
    items: [],
    filter: 'all',
    busy: false,

    mount(body) {
      this.filterHost = h('div', { class: 'tabs', role: 'group', 'aria-label': 'Filter ideas by status' });
      this.generateBtn = h('button', {
        class: 'btn btn--primary btn--sm', type: 'button',
        onclick: () => this.generate(),
      }, icon('bolt', 'icon icon--sm'), 'Generate ideas');
      this.toolbar = h('div', { class: 'w1-toolbar' },
        this.filterHost,
        h('div', { class: 'w1-toolbar__group' },
          h('button', { class: 'btn btn--secondary btn--sm', type: 'button', 'data-w1-refresh': 'ideas' }, icon('refresh', 'icon icon--sm'), 'Refresh'),
          this.generateBtn,
        ),
      );
      this.host = h('div', { 'aria-live': 'polite' });
      body.append(this.toolbar, this.host);
      this.renderToolbar();
      this.render();
    },

    async load() {
      if (this.state === 'idle') { this.state = 'loading'; this.render(); }
      const result = await probe(ROUTES.ideas);
      if (result.ok) {
        this.items = listFrom(result.data, ['ideas', 'inbox', 'suggestions', 'proposals']);
        this.state = 'ready';
      } else if (result.unavailable) {
        this.state = 'unavailable';
      } else {
        this.state = 'error';
        this.error = errorMessage(result.error);
      }
      this.renderToolbar();
      this.render();
    },

    statusOf(item) {
      const raw = String((item && (item.status ?? item.state)) ?? 'open').toLowerCase();
      if (raw === 'pending' || raw === 'new') return 'open';
      if (raw === 'rejected' || raw === 'declined') return 'dismissed';
      if (raw === 'done' || raw === 'actioned') return 'accepted';
      return raw;
    },

    counts() {
      const counts = { all: this.items.length };
      for (const item of this.items) {
        const status = this.statusOf(item);
        counts[status] = (counts[status] || 0) + 1;
      }
      return counts;
    },

    renderToolbar() {
      if (!this.filterHost) return;
      this.toolbar.hidden = this.state === 'unavailable';
      const counts = this.counts();
      this.filterHost.replaceChildren(...IDEA_FILTERS.map(({ key, label }) => h('button', {
        class: `tab${this.filter === key ? ' is-active' : ''}`,
        type: 'button',
        'aria-pressed': this.filter === key ? 'true' : 'false',
        onclick: () => { this.filter = key; this.renderToolbar(); this.renderList(); },
      }, `${label}${counts[key] ? ` · ${counts[key]}` : ''}`)));
      this.generateBtn.disabled = this.state === 'unavailable' || this.busy;
      this.generateBtn.setAttribute('aria-busy', this.busy ? 'true' : 'false');
    },

    filtered() {
      if (this.filter === 'all') return this.items;
      return this.items.filter((item) => this.statusOf(item) === this.filter);
    },

    render() {
      if (!this.host) return;
      if (this.state === 'loading' || this.state === 'idle') return this.host.replaceChildren(skeleton(3));
      if (this.state === 'unavailable') {
        return this.host.replaceChildren(unavailableBlock('Ideas inbox', 'GET /ideas is not installed in this build.', () => {
          this.state = 'idle'; this.load();
        }));
      }
      if (this.state === 'error') return this.host.replaceChildren(errorBlock(this.error, () => this.load()));
      this.renderList();
    },

    renderList() {
      const items = this.filtered().filter((item) => item && typeof item === 'object');
      if (!items.length) {
        const filt = this.filter === 'all' ? '' : ` with status “${this.filter}”`;
        return this.host.replaceChildren(emptyBlock('No ideas', `The inbox has no suggestions${filt}. Generate a bounded batch to ask for some.`, 'bolt'));
      }
      this.host.replaceChildren(h('div', { class: 'w1-stack' }, items.map((item) => this.card(item))));
    },

    card(item) {
      const id = firstString(item, ['id', 'idea_id']);
      const title = firstString(item, ['title', 'pitch', 'summary', 'headline', 'text']) || 'Untitled idea';
      const detail = firstString(item, ['detail', 'description', 'body', 'rationale', 'why']);
      const prompt = firstString(item, ['prompt', 'suggested_prompt', 'suggestion', 'action_prompt']);
      const origin = firstString(item, ['origin', 'source', 'kind', 'category']);
      const created = formatWhen(item.created_at ?? item.timestamp);
      const status = this.statusOf(item);
      const meta = [origin, status, created].filter(Boolean).join(' · ');
      const actions = this.actions(id, status);
      return h('article', { class: 'w1-idea' },
        h('div', { class: 'w1-idea__head' },
          h('h3', { class: 'w1-idea__title' }, title),
          badge(status),
        ),
        detail ? h('p', { class: 'w1-idea__detail' }, detail) : null,
        prompt && prompt !== title ? h('blockquote', { class: 'w1-idea__prompt' }, prompt) : null,
        h('div', { class: 'w1-idea__foot' },
          h('span', { class: 'row__meta' }, meta || 'no metadata'),
          actions.length ? h('div', { class: 'w1-toolbar__group' }, actions) : null,
        ),
      );
    },

    actions(id, status) {
      if (!id || !['open', 'snoozed', 'pending'].includes(status)) return [];
      const make = (action, label, cls, iconName) => h('button', {
        class: `btn ${cls} btn--sm`, type: 'button',
        onclick: () => this.act(id, action),
      }, icon(iconName, 'icon icon--sm'), label);
      return [
        make('accept', 'Accept', 'btn--primary', 'check'),
        make('snooze', 'Snooze 1d', 'btn--secondary', 'clock'),
        make('dismiss', 'Dismiss', 'btn--secondary', 'x'),
      ];
    },

    async act(id, action) {
      if (this.busy) return;
      this.busy = true;
      try {
        const path = `${ROUTES.ideas}/${encodeURIComponent(id)}/${action}`;
        try {
          await call(path, action === 'snooze' ? { method: 'POST', body: JSON.stringify({ hours: 24 }) } : { method: 'POST' });
        } catch (error) {
          // A snooze route that takes no duration rejects the body with 422;
          // validation failed before any state changed, so retry bare.
          if (action === 'snooze' && error && error.status === 422) await call(path, { method: 'POST' });
          else throw error;
        }
        toast({ accept: 'Idea accepted', snooze: 'Idea snoozed for a day', dismiss: 'Idea dismissed' }[action] || 'Idea updated', 'success');
        await this.load();
      } catch (error) {
        actionError(error);
      } finally {
        this.busy = false;
        this.renderToolbar();
      }
    },

    async generate() {
      if (this.busy) return;
      this.busy = true;
      this.renderToolbar();
      try {
        await call(`${ROUTES.ideas}/generate`, { method: 'POST' });
        toast('Idea generation requested', 'success');
        await this.load();
      } catch (error) {
        actionError(error);
      } finally {
        this.busy = false;
        this.renderToolbar();
      }
    },
  };

  // ---- Goals panel --------------------------------------------------------

  const goalsPanel = {
    host: null,
    toolbar: null,
    form: null,
    input: null,
    state: 'idle',
    error: '',
    items: [],
    busy: false,

    mount(body) {
      this.input = h('input', { class: 'input', id: 'w1-goal-title', placeholder: 'A durable objective, e.g. “Ship the dashboard”…', 'aria-label': 'New goal title', maxlength: '200' });
      const submit = h('button', { class: 'btn btn--primary btn--sm', type: 'submit' }, icon('plus', 'icon icon--sm'), 'Create goal');
      this.form = h('form', { class: 'form-row w1-goal-form' },
        h('div', { class: 'field' }, h('label', { class: 'label', for: 'w1-goal-title' }, 'New goal'), this.input),
        submit,
      );
      this.form.addEventListener('submit', (event) => {
        event.preventDefault();
        const title = this.input.value.trim();
        if (title) this.create(title);
      });
      this.toolbar = h('div', { class: 'panel w1-goal-toolbar' }, this.form);
      this.host = h('div', { class: 'mt-4', 'aria-live': 'polite' });
      body.append(this.toolbar, this.host);
    },

    async load() {
      if (this.state === 'idle') { this.state = 'loading'; this.render(); }
      const result = await probe(ROUTES.goals);
      if (result.ok) {
        this.items = listFrom(result.data, ['goals', 'objectives', 'items']);
        this.state = 'ready';
      } else if (result.unavailable) {
        this.state = 'unavailable';
      } else {
        this.state = 'error';
        this.error = errorMessage(result.error);
      }
      this.toolbar.hidden = this.state === 'unavailable';
      this.render();
    },

    statusOf(goal) {
      return String((goal && (goal.status ?? goal.state)) ?? 'active').toLowerCase();
    },

    progressOf(goal) {
      let value = goal.progress ?? goal.percent ?? goal.completion;
      if (value && typeof value === 'object') value = value.percent ?? value.ratio;
      const n = Number(value);
      if (!Number.isFinite(n)) return null;
      return Math.max(0, Math.min(100, Math.round(n <= 1 ? n * 100 : n)));
    },

    render() {
      if (!this.host) return;
      if (this.state === 'loading' || this.state === 'idle') return this.host.replaceChildren(skeleton(3));
      if (this.state === 'unavailable') {
        return this.host.replaceChildren(unavailableBlock('Goals', 'GET /goals is not installed in this build.', () => {
          this.state = 'idle'; this.load();
        }));
      }
      if (this.state === 'error') return this.host.replaceChildren(errorBlock(this.error, () => this.load()));
      if (!this.items.length) return this.host.replaceChildren(emptyBlock('No goals yet', 'Create a standing objective above. LEO keeps it in view across turns and judges progress.', 'tasks'));
      this.host.replaceChildren(h('div', { class: 'w1-stack' }, this.items.map((goal) => this.card(goal))));
    },

    card(goal) {
      if (!goal || typeof goal !== 'object') return null;
      const id = firstString(goal, ['id', 'goal_id']);
      const title = firstString(goal, ['title', 'text', 'objective', 'name']) || 'Untitled goal';
      const status = this.statusOf(goal);
      const detail = firstString(goal, ['description', 'detail', 'last_reason', 'summary']);
      const category = firstString(goal, ['category', 'kind', 'type']);
      const updated = formatWhen(goal.updated_at ?? goal.created_at);
      const criteria = Array.isArray(goal.criteria) ? goal.criteria.length : 0;
      const progress = this.progressOf(goal);
      const meta = [category, criteria ? `${criteria} criteria` : '', updated].filter(Boolean).join(' · ');
      return h('article', { class: 'w1-goal' },
        h('div', { class: 'w1-goal__head' },
          h('h3', { class: 'w1-goal__title' }, title),
          badge(status),
        ),
        detail ? h('p', { class: 'w1-goal__detail' }, detail) : null,
        progress === null ? null : h('div', { class: 'w1-goal__progress' },
          h('div', {
            class: 'progress', role: 'progressbar', 'aria-label': `Progress for ${title}`,
            'aria-valuenow': String(progress), 'aria-valuemin': '0', 'aria-valuemax': '100',
            style: `--value:${progress}%`,
          }, h('div', { class: 'progress__fill' })),
          h('span', { class: 'row__meta' }, `${progress}%`),
        ),
        h('div', { class: 'w1-goal__foot' },
          h('span', { class: 'row__meta' }, meta || 'no metadata'),
          h('div', { class: 'w1-toolbar__group' }, this.actions(id, status)),
        ),
      );
    },

    actions(id, status) {
      if (!id || CLOSED_GOAL_STATUSES.has(status)) return [];
      const make = (action, label, cls, iconName) => h('button', {
        class: `btn ${cls} btn--sm`, type: 'button',
        onclick: () => this.act(id, action),
      }, icon(iconName, 'icon icon--sm'), label);
      return [
        status === 'paused'
          ? make('resume', 'Resume', 'btn--primary', 'play')
          : make('pause', 'Pause', 'btn--secondary', 'stop'),
        make('complete', 'Complete', 'btn--secondary', 'check'),
      ];
    },

    async act(id, action) {
      if (this.busy) return;
      this.busy = true;
      try {
        await call(`${ROUTES.goals}/${encodeURIComponent(id)}/${action}`, { method: 'POST' });
        toast({ pause: 'Goal paused', resume: 'Goal resumed', complete: 'Goal completed' }[action] || 'Goal updated', 'success');
        await this.load();
      } catch (error) {
        actionError(error);
      } finally {
        this.busy = false;
      }
    },

    async create(title) {
      if (this.busy) return;
      this.busy = true;
      try {
        // `text` is the existing GoalRecord field; `title` covers the newer
        // operator-scoped shape. Unknown fields are ignored by FastAPI models.
        await call(ROUTES.goals, { method: 'POST', body: JSON.stringify({ title, text: title }) });
        this.input.value = '';
        toast('Goal created', 'success');
        await this.load();
      } catch (error) {
        actionError(error);
      } finally {
        this.busy = false;
      }
    },
  };

  // ---- Library panel ------------------------------------------------------

  const libraryPanel = {
    host: null,
    toolbar: null,
    search: null,
    modeHost: null,
    previewHost: null,
    noticeHost: null,
    state: 'idle',
    error: '',
    items: [],
    query: '',
    mode: 'grid',
    previewArtifact: null,
    previewObjectUrl: '',
    armedDeletes: new Map(),

    mount(body) {
      this.search = h('input', { class: 'input w1-search', type: 'search', placeholder: 'Filter artifacts…', 'aria-label': 'Filter artifacts' });
      this.search.addEventListener('input', () => { this.query = this.search.value.trim().toLowerCase(); this.renderList(); });
      this.modeHost = h('div', { class: 'tabs', role: 'group', 'aria-label': 'Artifact layout' });
      this.toolbar = h('div', { class: 'w1-toolbar' },
        h('div', { class: 'field w1-toolbar__search' }, this.search),
        h('div', { class: 'w1-toolbar__group' },
          this.modeHost,
          h('button', { class: 'btn btn--secondary btn--sm', type: 'button', 'data-w1-refresh': 'library' }, icon('refresh', 'icon icon--sm'), 'Refresh'),
        ),
      );
      this.noticeHost = h('div', { class: 'w1-notice' });
      this.previewHost = h('div', { class: 'panel w1-preview', hidden: true });
      this.host = h('div', { 'aria-live': 'polite' });
      body.append(this.toolbar, this.noticeHost, this.previewHost, this.host);
      this.renderMode();
    },

    async load() {
      if (this.state === 'idle') { this.state = 'loading'; this.render(); }
      const result = await probe(ROUTES.artifacts);
      if (result.ok) {
        this.items = listFrom(result.data, ['artifacts', 'files', 'library', 'outputs', 'items']);
        this.state = 'ready';
      } else if (result.unavailable) {
        this.state = 'unavailable';
      } else {
        this.state = 'error';
        this.error = errorMessage(result.error);
      }
      this.toolbar.hidden = this.state === 'unavailable';
      this.render();
    },

    renderMode() {
      if (!this.modeHost) return;
      this.modeHost.replaceChildren(...[['grid', 'Grid', 'panel'], ['list', 'List', 'tasks']].map(([mode, label, iconName]) => h('button', {
        class: `tab${this.mode === mode ? ' is-active' : ''}`,
        type: 'button',
        'aria-pressed': this.mode === mode ? 'true' : 'false',
        onclick: () => { this.mode = mode; this.renderMode(); this.renderList(); },
      }, icon(iconName, 'icon icon--sm'), label)));
    },

    filtered() {
      const items = this.items.filter((item) => item && typeof item === 'object');
      if (!this.query) return items;
      return items.filter((item) => {
        const haystack = [artifactName(item), firstString(item, ['mime_type', 'content_type', 'kind', 'path'])].join(' ').toLowerCase();
        return haystack.includes(this.query);
      });
    },

    render() {
      if (!this.host) return;
      if (this.state === 'loading' || this.state === 'idle') return this.host.replaceChildren(skeleton(4));
      if (this.state === 'unavailable') {
        return this.host.replaceChildren(unavailableBlock('Artifact library', 'GET /artifacts is not installed in this build.', () => {
          this.state = 'idle'; this.load();
        }));
      }
      if (this.state === 'error') return this.host.replaceChildren(errorBlock(this.error, () => this.load()));
      this.renderList();
    },

    renderList() {
      if (!this.host) return;
      if (this.state !== 'ready') return;
      const items = this.filtered();
      if (!items.length) {
        return this.host.replaceChildren(emptyBlock(
          this.query ? 'No matching artifacts' : 'The library is empty',
          this.query ? 'Try a broader filter.' : 'Dashboards, reports and files LEO produces land here.',
          'file',
        ));
      }
      if (this.mode === 'grid') {
        this.host.replaceChildren(h('div', { class: 'w1-artifact-grid' }, items.map((item) => this.card(item))));
        return;
      }
      const rows = items.map((item) => h('tr', null,
        h('td', null, h('strong', null, artifactName(item))),
        h('td', { class: 'row__meta' }, firstString(item, ['mime_type', 'content_type', 'kind']) || '—'),
        h('td', { class: 'row__meta' }, formatBytes(item.size_bytes ?? item.size) || '—'),
        h('td', { class: 'row__meta' }, formatWhen(item.created_at ?? item.updated_at) || '—'),
        h('td', null, h('div', { class: 'w1-toolbar__group' }, this.actions(item))),
      ));
      this.host.replaceChildren(h('div', { class: 'panel panel--flush' },
        h('table', { class: 'table' },
          h('thead', null, h('tr', null,
            ['Artifact', 'Type', 'Size', 'Created', 'Actions'].map((label) => h('th', { scope: 'col' }, label)),
          )),
          h('tbody', null, rows),
        ),
      ));
    },

    card(item) {
      const name = artifactName(item);
      const mime = firstString(item, ['mime_type', 'content_type', 'kind']);
      const size = formatBytes(item.size_bytes ?? item.size);
      const created = formatWhen(item.created_at ?? item.updated_at);
      const meta = [mime, size, created].filter(Boolean).join(' · ');
      return h('article', { class: 'w1-artifact' },
        h('div', { class: 'w1-artifact__head' },
          h('span', { class: 'row__icon', 'aria-hidden': 'true' }, icon('file')),
          h('span', { class: 'w1-artifact__name' }, name),
        ),
        h('span', { class: 'w1-artifact__meta' }, meta || 'no metadata'),
        h('div', { class: 'w1-artifact__actions' }, this.actions(item)),
      );
    },

    actions(item) {
      const id = firstString(item, ['id', 'artifact_id']);
      const name = artifactName(item);
      if (!id) return [h('span', { class: 'badge' }, 'no id')];
      return [
        h('button', { class: 'btn btn--secondary btn--sm', type: 'button', 'aria-label': `Preview ${name}`, onclick: () => this.preview(item) }, icon('play', 'icon icon--sm'), 'Preview'),
        h('button', { class: 'btn btn--secondary btn--sm', type: 'button', 'aria-label': `Share ${name}`, onclick: () => this.share(item) }, icon('link', 'icon icon--sm'), 'Share'),
        this.deleteButton(item, id, name),
      ];
    },

    deleteButton(item, id, name) {
      const button = h('button', { class: 'btn btn--danger btn--sm', type: 'button', 'aria-label': `Delete ${name}` }, icon('trash', 'icon icon--sm'), 'Delete');
      button.addEventListener('click', () => {
        if (button.dataset.armed === '1') {
          clearTimeout(this.armedDeletes.get(id));
          this.armedDeletes.delete(id);
          this.remove(item);
          return;
        }
        button.dataset.armed = '1';
        button.replaceChildren(icon('trash', 'icon icon--sm'), 'Confirm?');
        button.setAttribute('aria-label', `Confirm delete ${name}`);
        this.armedDeletes.set(id, setTimeout(() => {
          button.dataset.armed = '0';
          button.replaceChildren(icon('trash', 'icon icon--sm'), 'Delete');
          button.setAttribute('aria-label', `Delete ${name}`);
          this.armedDeletes.delete(id);
        }, 4000));
      });
      return button;
    },

    async remove(item) {
      const id = firstString(item, ['id', 'artifact_id']);
      if (!id) return;
      try {
        await call(`${ROUTES.artifacts}/${encodeURIComponent(id)}`, { method: 'DELETE' });
        toast('Artifact deleted', 'success');
        if (this.previewArtifact === item) this.closePreview();
        await this.load();
      } catch (error) {
        actionError(error);
      }
    },

    async share(item) {
      const id = firstString(item, ['id', 'artifact_id']);
      if (!id) return;
      const name = artifactName(item);
      try {
        const result = await call(`${ROUTES.artifacts}/${encodeURIComponent(id)}/share`, { method: 'POST' });
        const url = firstString(result, ['url', 'share_url', 'link', 'href']);
        const token = firstString(result, ['token', 'share_id', 'id']);
        if (url) {
          const copied = await copyText(url);
          this.showShare(name, url, copied);
          toast(copied ? 'Share link copied' : 'Share link ready', 'success');
        } else if (token) {
          this.showShare(name, token, false);
          toast('Share requested', 'info');
        } else {
          toast('Share requested', 'info');
        }
      } catch (error) {
        actionError(error);
      }
    },

    showShare(name, value, copied) {
      if (!this.noticeHost) return;
      const href = safeLinkUrl(value);
      this.noticeHost.replaceChildren(h('div', { class: 'panel w1-share' },
        h('div', { class: 'w1-share__text' },
          h('strong', null, copied ? 'Share link copied' : 'Share result'),
          h('span', { class: 'row__meta' }, ` · ${name}`),
        ),
        href
          ? h('a', { class: 'w1-share__link', href, target: '_blank', rel: 'noopener noreferrer' }, value)
          : h('span', { class: 'w1-share__link' }, value),
        h('div', { class: 'w1-toolbar__group' },
          h('button', {
            class: 'btn btn--secondary btn--sm', type: 'button',
            onclick: async () => { const ok = await copyText(value); toast(ok ? 'Copied' : 'Copy failed', ok ? 'success' : 'warn'); },
          }, icon('copy', 'icon icon--sm'), 'Copy'),
          h('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Dismiss share result', onclick: () => this.noticeHost.replaceChildren() }, icon('x', 'icon icon--sm')),
        ),
      ));
    },

    releasePreviewUrl() {
      if (this.previewObjectUrl) { URL.revokeObjectURL(this.previewObjectUrl); this.previewObjectUrl = ''; }
    },

    closePreview() {
      this.releasePreviewUrl();
      this.previewArtifact = null;
      if (this.previewHost) {
        this.previewHost.hidden = true;
        this.previewHost.replaceChildren();
      }
    },

    async preview(item) {
      const id = firstString(item, ['id', 'artifact_id']);
      if (!id) return;
      this.previewArtifact = item;
      this.renderPreview({ state: 'loading', name: artifactName(item) });
      try {
        const content = await readArtifactContent(id);
        if (this.previewArtifact !== item) {
          if (content.objectUrl) URL.revokeObjectURL(content.src);
          return;
        }
        this.releasePreviewUrl();
        if (content.objectUrl) this.previewObjectUrl = content.src;
        this.renderPreview({ state: 'ready', name: artifactName(item), content });
      } catch (error) {
        if (this.previewArtifact === item) this.renderPreview({ state: 'error', name: artifactName(item), error: errorMessage(error) });
      }
    },

    renderPreview(view) {
      if (!this.previewHost) return;
      this.previewHost.hidden = false;
      const head = h('div', { class: 'panel__head w1-preview__head' },
        h('span', { class: 'panel__title' }, view.name || 'Artifact'),
        h('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Close preview', onclick: () => this.closePreview() }, icon('x', 'icon icon--sm')),
      );
      const body = h('div', { class: 'w1-preview__body' });
      if (view.state === 'loading') {
        body.append(h('p', { class: 'hint' }, 'Loading artifact…'));
      } else if (view.state === 'error') {
        body.append(errorBlock(view.error, () => this.preview(this.previewArtifact)));
      } else {
        const content = view.content || {};
        if (content.kind === 'image') {
          body.append(h('img', { class: 'w1-preview__media', src: content.src, alt: `Preview of ${view.name}` }));
        } else if (content.kind === 'text') {
          const value = String(content.text ?? '');
          body.append(
            h('p', { class: 'hint' }, `${content.mime || 'text'} · shown as plain text${/html/i.test(content.mime || '') ? ' (HTML is never executed here)' : ''}`),
            h('pre', { class: 'code w1-preview__text' }, value.length > 200000 ? `${value.slice(0, 200000)}\n… truncated` : value),
          );
        } else {
          const canOpen = !/^(text\/html|application\/javascript|text\/javascript|image\/svg)/i.test(content.mime || '');
          body.append(
            h('p', { class: 'hint' }, `${content.mime || 'binary'}${content.size ? ` · ${formatBytes(content.size)}` : ''} · no inline preview`),
            h('div', { class: 'w1-toolbar__group' },
              canOpen ? h('a', { class: 'btn btn--secondary btn--sm', href: content.src, target: '_blank', rel: 'noopener noreferrer' }, icon('link', 'icon icon--sm'), 'Open in new tab') : null,
              h('a', { class: 'btn btn--secondary btn--sm', href: content.src, download: view.name || 'artifact' }, icon('file', 'icon icon--sm'), 'Download'),
            ),
          );
        }
      }
      this.previewHost.replaceChildren(head, body);
    },
  };

  function artifactName(item) {
    const explicit = firstString(item, ['name', 'title', 'filename', 'file_name', 'label']);
    if (explicit) return explicit;
    const path = firstString(item, ['path', 'file_path', 'uri']);
    if (path) {
      const bits = path.split(/[\\/]/);
      return bits[bits.length - 1] || path;
    }
    return 'Artifact';
  }

  function decodeBase64Text(value) {
    const binary = atob(value);
    const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
    return new TextDecoder().decode(bytes);
  }

  async function readArtifactContent(id) {
    const response = await call(`${ROUTES.artifacts}/${encodeURIComponent(id)}/content`, { raw: true });
    const type = String(response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
    if (type === 'application/json') {
      const body = await response.json();
      if (body && typeof body === 'object' && !Array.isArray(body) && ('content' in body || 'data' in body)) {
        const mime = String(body.mime_type || body.content_type || '').toLowerCase();
        const encoding = String(body.encoding || '').toLowerCase();
        let content = body.content ?? body.data;
        if (typeof content !== 'string') content = JSON.stringify(content, null, 2);
        if (encoding === 'base64') {
          if (mime.startsWith('image/')) return { kind: 'image', src: `data:${mime};base64,${content}`, mime };
          try { content = decodeBase64Text(content); } catch { /* keep the raw text */ }
        }
        if (mime.startsWith('image/') && content.startsWith('data:')) return { kind: 'image', src: content, mime };
        return { kind: 'text', text: content, mime: mime || 'application/json' };
      }
      return { kind: 'text', text: JSON.stringify(body, null, 2), mime: 'application/json' };
    }
    if (type.startsWith('image/')) {
      const blob = await response.blob();
      return { kind: 'image', src: URL.createObjectURL(blob), objectUrl: true, mime: type };
    }
    if (type.startsWith('text/') || ['application/xml', 'application/x-yaml', 'application/javascript'].includes(type)) {
      return { kind: 'text', text: await response.text(), mime: type };
    }
    const blob = await response.blob();
    return { kind: 'file', src: URL.createObjectURL(blob), objectUrl: true, mime: type || blob.type || 'application/octet-stream', size: blob.size };
  }

  // ---- mount --------------------------------------------------------------

  function injectStyles() {
    if (document.querySelector('link[data-leo-wave1]')) return;
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = '/assets/ui/wave1.css';
    link.dataset.leoWave1 = '1';
    document.head.appendChild(link);
  }

  function navItem(key) {
    const meta = VIEWS[key];
    return h('button', { class: 'nav__item', type: 'button', 'data-view': key },
      icon(meta.icon),
      h('span', { class: 'nav__label' }, meta.title),
    );
  }

  function reloadCurrent() {
    if (currentView === 'agent') agentPanel.load();
    else if (currentView === 'ideas') ideasPanel.load();
    else if (currentView === 'goals') goalsPanel.load();
    else if (currentView === 'library') libraryPanel.load();
  }

  function mount() {
    const menu = $('nav-more-menu');
    const content = $('content');
    if (!menu || !content || !window.LEO || !window.LEO.registerView) return;

    injectStyles();
    for (const [key, meta] of Object.entries(VIEWS)) window.LEO.registerView(key, meta.title, meta.eyebrow);

    const navFragment = document.createDocumentFragment();
    for (const key of Object.keys(VIEWS)) navFragment.append(navItem(key));
    // The four Wave 1 surfaces lead the overflow menu; the existing sections
    // keep their order below them.
    menu.insertBefore(navFragment, menu.firstChild);

    const bodies = {};
    const sectionFragment = document.createDocumentFragment();
    for (const [key, meta] of Object.entries(VIEWS)) {
      bodies[key] = h('div', { class: 'w1-panel-body' });
      sectionFragment.append(h('section', { class: 'view', id: `view-${key}`, hidden: true, 'aria-label': meta.title },
        h('div', { class: 'view__head' },
          h('div', null,
            h('p', { class: 'eyebrow' }, meta.eyebrow),
            h('p', { class: 'lede' }, meta.lede),
          ),
        ),
        bodies[key],
      ));
    }
    content.append(sectionFragment);

    agentPanel.mount(bodies.agent);
    ideasPanel.mount(bodies.ideas);
    goalsPanel.mount(bodies.goals);
    libraryPanel.mount(bodies.library);

    window.addEventListener('leo:view', (event) => {
      const view = event.detail && event.detail.view;
      if (typeof view !== 'string') return;
      currentView = view;
      if (view === 'agent') { agentPanel.load(); agentPanel.startBrowserPolling(); }
      else agentPanel.stopBrowserPolling();
      if (view === 'ideas') ideasPanel.load();
      if (view === 'goals') goalsPanel.load();
      if (view === 'library') libraryPanel.load();
    });

    // Delegated refresh buttons inside the injected panels.
    content.addEventListener('click', (event) => {
      const button = event.target.closest('[data-w1-refresh]');
      if (!button) return;
      const target = button.dataset.w1Refresh;
      if (target === 'profile') agentPanel.loadProfile();
      else if (target === 'activity') agentPanel.loadActivity();
      else if (target === 'browser') agentPanel.loadBrowser();
      else if (target === 'ideas') ideasPanel.load();
      else if (target === 'goals') goalsPanel.load();
      else if (target === 'library') libraryPanel.load();
    });

    // The global refresh control also refreshes the active injected view.
    $('refresh-btn')?.addEventListener('click', reloadCurrent);

    window.LEO_WAVE1 = {
      views: Object.keys(VIEWS),
      panels: { agent: agentPanel, ideas: ideasPanel, goals: goalsPanel, library: libraryPanel },
    };
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount, { once: true });
  else mount();
})();

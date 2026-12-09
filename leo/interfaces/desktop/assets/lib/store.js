/* Tiny framework-free state primitives: an observable store, a hash router and
 * a text-only toast queue. Runs in a sandboxed renderer; no node APIs. */

/**
 * Observable store.
 *
 * @template T
 * @param {T} initial
 * @returns {{get: () => T, set: (patch: Partial<T> | ((s: T) => Partial<T>)) => T, subscribe: (fn: (s: T) => void) => () => void}}
 */
export function createStore(initial) {
  let state = { ...initial };
  const listeners = new Set();

  const notify = () => {
    for (const fn of listeners) {
      try {
        fn(state);
      } catch (err) {
        // A broken subscriber must not break the others.
        console.error('store subscriber failed', err);
      }
    }
  };

  return {
    get: () => state,
    set(patch) {
      const next = typeof patch === 'function' ? patch(state) : patch;
      if (!next) return state;
      // Shallow merge keeps nested objects stable unless explicitly replaced.
      let changed = false;
      for (const key of Object.keys(next)) {
        if (state[key] !== next[key]) {
          changed = true;
          break;
        }
      }
      if (!changed) return state;
      state = { ...state, ...next };
      notify();
      return state;
    },
    subscribe(fn) {
      if (typeof fn !== 'function') return () => {};
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
  };
}

/**
 * Hash router. Routes look like "#/chat" and map to a mount callback.
 *
 * @param {Record<string, (params: string[], context: {path: string}) => void | Promise<void>>} routes
 * @param {{fallback?: string, onChange?: (id: string) => void}} [options]
 * @returns {{start: () => void, stop: () => void, go: (path: string) => void, current: () => string}}
 */
export function createRouter(routes, { fallback = '', onChange } = {}) {
  let active = false;

  const parse = () => {
    const raw = (globalThis.location?.hash || '').replace(/^#\/?/, '');
    const [head, ...rest] = raw.split('/').filter(Boolean);
    const id = head || fallback;
    return { id, params: rest, path: raw };
  };

  const dispatch = () => {
    const { id, params, path } = parse();
    // A hash that is not a route (e.g. the skip link's "#main") belongs to the
    // document, not the router: leave it alone instead of re-mounting the
    // fallback view and stealing focus from the anchor target.
    if (path && !routes[id]) return;
    const mount = routes[id] || (fallback ? routes[fallback] : undefined);
    const resolved = routes[id] ? id : fallback;
    if (typeof onChange === 'function') onChange(resolved);
    if (typeof mount === 'function') {
      try {
        void mount(params, { path });
      } catch (err) {
        console.error(`route ${resolved} failed`, err);
      }
    }
  };

  return {
    start() {
      if (active) return;
      active = true;
      globalThis.addEventListener?.('hashchange', dispatch);
      dispatch();
    },
    stop() {
      if (!active) return;
      active = false;
      globalThis.removeEventListener?.('hashchange', dispatch);
    },
    go(path) {
      const target = `#/${String(path).replace(/^#?\/?/, '')}`;
      if (globalThis.location?.hash === target) dispatch();
      else if (globalThis.location) globalThis.location.hash = target;
    },
    current: () => parse().id,
  };
}

const TOAST_MAX = 3;
const TOAST_TIMEOUT = 3000;

/**
 * Toast queue bound to a container. Builds DOM with textContent only.
 *
 * @param {HTMLElement} container
 * @returns {{show: (message: string, options?: {kind?: 'info'|'success'|'warning'|'danger', action?: {label: string, onClick: () => void}, timeout?: number}) => {dismiss: () => void}}}
 */
export function createToasts(container) {
  if (!container) return { show: () => ({ dismiss() {} }) };

  return {
    show(message, { kind = 'info', action = null, timeout = TOAST_TIMEOUT } = {}) {
      const node = document.createElement('div');
      node.className = `toast toast--${kind}`;
      node.setAttribute('role', kind === 'danger' ? 'alert' : 'status');

      const text = document.createElement('span');
      text.className = 'toast__text';
      text.textContent = String(message ?? ''); // untrusted text stays text
      node.appendChild(text);

      if (action && typeof action.label === 'string') {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn--plain toast__action';
        button.textContent = action.label;
        button.addEventListener('click', () => {
          try {
            action.onClick?.();
          } finally {
            dismiss();
          }
        });
        node.appendChild(button);
      }

      const close = document.createElement('button');
      close.type = 'button';
      close.className = 'icon-btn toast__close';
      close.setAttribute('aria-label', 'Dismiss message');
      close.textContent = '×';
      close.addEventListener('click', () => dismiss());
      node.appendChild(close);

      // Cap the stack: drop the oldest first.
      while (container.children.length >= TOAST_MAX) container.firstElementChild?.remove();
      container.appendChild(node);

      let timer = null;
      const dismiss = () => {
        if (timer) clearTimeout(timer);
        timer = null;
        node.remove();
      };
      if (timeout > 0) timer = setTimeout(dismiss, timeout);
      // Pause the timer while hovered so an action stays reachable.
      node.addEventListener('mouseenter', () => {
        if (timer) clearTimeout(timer);
        timer = null;
      });
      node.addEventListener('mouseleave', () => {
        if (timeout > 0 && !timer) timer = setTimeout(dismiss, timeout);
      });

      return { dismiss };
    },
  };
}

/* Skills view: the skill catalog grouped by category, with local search,
 * a detail panel and a run sheet.
 *
 * Data flow:
 *   GET  /skills             -> { skills: [SkillManifest + registry fields] }
 *   POST /skills/{name}/run  -> { result }   (SkillRunRequest: { arguments })
 *
 * All filtering is local: the catalog is loaded once and searched in memory.
 * Server-derived text is always inserted with textContent, never as HTML; a
 * structured result renders as labelled fields, an opaque one as JSON in a
 * <pre> set via textContent.
 */

import { get, post, isAbortError } from '../lib/api.js';
import { statusTone } from '../lib/format.js';
import { icon } from '../icons.js';

const CSS_HREF = new URL('./skills.css', import.meta.url).href;

function ensureStyles() {
  if (document.querySelector('link[data-view-style="skills"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'skills';
  document.head.appendChild(link);
}

/** Element factory: text children become text nodes, never HTML. */
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (name === 'class') node.className = value;
    else if (name === 'text') node.textContent = String(value);
    else if (name.startsWith('on') && typeof value === 'function') {
      node.addEventListener(name.slice(2).toLowerCase(), value);
    } else node.setAttribute(name, value === true ? '' : String(value));
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    node.append(typeof child === 'string' ? document.createTextNode(child) : child);
  }
  return node;
}

function iconSpan(name) {
  const span = el('span', { class: 'sk-icon', 'aria-hidden': 'true' });
  try {
    span.appendChild(icon(name));
  } catch {
    /* unknown icon name: leave it empty */
  }
  return span;
}

function humanize(key) {
  const words = String(key).replace(/[_-]+/g, ' ').trim();
  return words ? words[0].toUpperCase() + words.slice(1) : '';
}

function detailText(detail) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const msgs = detail.map((d) => (d && typeof d.msg === 'string' ? d.msg : null)).filter(Boolean);
    if (msgs.length) return msgs.join('; ');
  }
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
  return '';
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

/** Pretty JSON for an opaque value; never throws on cycles. */
function prettyJson(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** One labelled value; nested objects recurse as key/value lists. */
function renderValue(value, depth = 0) {
  if (value === null || value === undefined || value === '') {
    return el('span', { class: 'sk-kv__empty', text: 'None' });
  }
  if (typeof value === 'boolean') {
    return el('span', { class: `sk-chip${value ? ' sk-chip--ok' : ''}`, text: value ? 'true' : 'false' });
  }
  if (typeof value === 'number') return el('span', { class: 'sk-kv__num', text: String(value) });
  if (typeof value === 'string') {
    return el('span', { class: 'sk-kv__text', text: value });
  }
  if (Array.isArray(value)) {
    if (!value.length) return el('span', { class: 'sk-kv__empty', text: 'None' });
    const allScalar = value.every(
      (item) => item === null || ['string', 'number', 'boolean'].includes(typeof item),
    );
    if (allScalar) {
      return el('span', { class: 'sk-kv__chips' },
        ...value.map((item) => el('span', { class: 'sk-chip', text: String(item) })));
    }
    return el('ol', { class: 'sk-kv__list' }, ...value.map((item) => el('li', {}, renderValue(item, depth + 1))));
  }
  if (isPlainObject(value)) {
    if (!Object.keys(value).length) return el('span', { class: 'sk-kv__empty', text: 'None' });
    // Beyond a couple of levels a field list stops being readable; show JSON.
    if (depth >= 2) return el('pre', { class: 'sk-pre', text: prettyJson(value) });
    const dl = el('dl', { class: 'sk-kv sk-kv--nested' });
    for (const [key, item] of Object.entries(value)) {
      dl.append(
        el('dt', { class: 'sk-kv__key', text: humanize(key) }),
        el('dd', { class: 'sk-kv__value' }, renderValue(item, depth + 1)),
      );
    }
    return dl;
  }
  return el('span', { class: 'sk-kv__text', text: String(value) });
}

/** Result body: an object becomes labelled fields, anything else a <pre>. */
function renderResult(result) {
  if (isPlainObject(result)) {
    const dl = el('dl', { class: 'sk-kv sk-kv--result' });
    for (const [key, value] of Object.entries(result)) {
      dl.append(
        el('dt', { class: 'sk-kv__key', text: humanize(key) }),
        el('dd', { class: 'sk-kv__value' }, renderValue(value)),
      );
    }
    return dl;
  }
  if (typeof result === 'string' && !/^\s*[[{]/.test(result)) {
    return el('p', { class: 'sk-result__text', text: result });
  }
  // A string that looks like JSON is shown as-is; objects/arrays are pretty.
  const text = typeof result === 'string' ? result : prettyJson(result);
  return el('pre', { class: 'sk-pre sk-pre--result', text });
}

function emptyBlock(iconName, title, hint) {
  return el('div', { class: 'empty' },
    el('div', { class: 'empty__icon' }, iconSpan(iconName)),
    el('span', { class: 'empty__title', text: title }),
    el('span', { class: 'empty__hint', text: hint }));
}

function errorBlock(title, err, retry) {
  const box = el('div', { class: 'empty sk-error', role: 'alert' },
    el('div', { class: 'empty__icon' }, iconSpan('alert')),
    el('span', { class: 'empty__title', text: title }),
    el('span', { class: 'empty__hint', text: err?.message || 'The LEO service did not answer.' }));
  const button = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Retry');
  button.addEventListener('click', retry);
  box.append(button);
  return box;
}

export function mount(container) {
  ensureStyles();

  let disposed = false;
  let controller = null;
  let sheetTeardown = null;
  let skills = [];
  let query = '';
  let selectedName = null;

  const root = el('div', { class: 'skills-view' });

  // ---- toolbar -------------------------------------------------------------
  const searchInput = el('input', {
    class: 'field sk-search__input',
    type: 'search',
    placeholder: 'Filter skills…',
    'aria-label': 'Filter skills',
    autocomplete: 'off',
    spellcheck: 'false',
  });
  const refreshButton = el(
    'button',
    { class: 'icon-btn', type: 'button', 'aria-label': 'Refresh skills' },
    iconSpan('refresh'),
  );
  const toolbar = el('div', { class: 'sk-toolbar' },
    el('h2', { class: 'sk-toolbar__title', text: 'Skills' }),
    el('div', { class: 'sk-search' }, iconSpan('search'), searchInput),
    refreshButton);

  const countEl = el('p', { class: 'sk-count', role: 'status', 'aria-live': 'polite' });
  const catalogEl = el('div', { class: 'sk-catalog', 'aria-busy': 'false' });
  const detailEl = el('aside', { class: 'sk-detail', 'aria-label': 'Skill details', hidden: true });

  root.append(toolbar, countEl, el('div', { class: 'sk-body' },
    el('section', { class: 'sk-list-host', 'aria-label': 'Skill catalog' }, catalogEl),
    detailEl));
  container.replaceChildren(root);

  // ---- filtering + grouping -----------------------------------------------
  function matches(skill) {
    if (!query) return true;
    const needle = query.toLowerCase();
    const haystack = [
      skill?.name,
      skill?.description,
      skill?.category,
      skill?.ecosystem,
      ...(Array.isArray(skill?.permissions) ? skill.permissions : []),
      ...(Array.isArray(skill?.dependencies) ? skill.dependencies : []),
    ]
      .filter((v) => typeof v === 'string')
      .join(' ')
      .toLowerCase();
    return haystack.includes(needle);
  }

  /** Group by category (then ecosystem label when a skill has one). */
  function grouped(items) {
    const groups = new Map();
    for (const skill of items) {
      const category = String(skill?.category || 'General');
      if (!groups.has(category)) groups.set(category, []);
      groups.get(category).push(skill);
    }
    return [...groups.entries()].sort(([a], [b]) => a.localeCompare(b));
  }

  function skillCard(skill) {
    const name = String(skill?.name || '');
    const card = el('button', {
      type: 'button',
      class: 'card sk-card',
      'aria-pressed': String(selectedName === name),
      'data-skill-name': name,
    },
      el('span', { class: 'sk-card__head' },
        el('span', { class: 'sk-card__name', text: name || 'Unnamed skill' }),
        el('span', { class: 'sk-card__version', text: skill?.version ? `v${skill.version}` : '' })),
      el('span', { class: 'sk-card__desc', text: skill?.description || 'No description.' }));

    const chips = el('span', { class: 'sk-card__chips' });
    const status = skill?.status || (skill?.enabled === false ? 'disabled' : '');
    const health = skill?.health;
    if (status) {
      const tone = statusTone(skill?.enabled === false ? 'disabled' : status);
      chips.append(el('span', {
        class: `badge${tone !== 'neutral' ? ` badge--${tone}` : ''}`,
        text: skill?.enabled === false ? 'disabled' : status,
      }));
    }
    if (health) {
      const tone = statusTone(health);
      chips.append(el('span', {
        class: `badge${tone !== 'neutral' ? ` badge--${tone}` : ''}`,
        text: health,
      }));
    }
    if (skill?.ecosystem) chips.append(el('span', { class: 'sk-chip', text: skill.ecosystem }));
    if (skill?.source) chips.append(el('span', { class: 'sk-chip', text: skill.source }));
    for (const permission of Array.isArray(skill?.permissions) ? skill.permissions : []) {
      chips.append(el('span', { class: 'sk-chip sk-chip--perm', text: permission }));
    }
    if (chips.childElementCount) card.append(chips);

    card.addEventListener('click', () => selectSkill(name));
    return card;
  }

  function renderCatalog() {
    const items = skills.filter(matches);
    countEl.textContent = query
      ? `${items.length} of ${skills.length} skills`
      : `${skills.length} skill${skills.length === 1 ? '' : 's'}`;

    if (!skills.length) {
      catalogEl.setAttribute('aria-busy', 'false');
      catalogEl.replaceChildren(
        emptyBlock('skills', 'No skills installed', 'Skills appear here once the registry has entries.'),
      );
      return;
    }
    if (!items.length) {
      catalogEl.setAttribute('aria-busy', 'false');
      catalogEl.replaceChildren(
        emptyBlock('search', 'No matching skills', `Nothing matches “${query}”. Try a broader term.`),
      );
      return;
    }

    catalogEl.setAttribute('aria-busy', 'false');
    const sections = grouped(items).map(([category, group]) =>
      el('section', { class: 'sk-group' },
        el('h3', { class: 'sk-group__title', text: category }),
        el('div', { class: 'sk-grid' }, ...group.map(skillCard))));
    catalogEl.replaceChildren(...sections);
  }

  // ---- detail --------------------------------------------------------------
  function schemaSummary(schema) {
    if (!isPlainObject(schema)) return null;
    const properties = isPlainObject(schema.properties) ? schema.properties : null;
    if (!properties) return null;
    const list = el('ul', { class: 'sk-schema' });
    for (const [name, spec] of Object.entries(properties)) {
      const type = isPlainObject(spec) ? spec.type : undefined;
      const description = isPlainObject(spec) && typeof spec.description === 'string' ? spec.description : '';
      list.append(el('li', { class: 'sk-schema__item' },
        el('span', { class: 'sk-schema__name', text: name }),
        type ? el('span', { class: 'sk-chip', text: String(type) }) : null,
        description ? el('span', { class: 'sk-schema__desc', text: description }) : null));
    }
    return list;
  }

  function renderDetail() {
    const skill = skills.find((item) => item?.name === selectedName);
    if (!skill) {
      detailEl.hidden = true;
      detailEl.replaceChildren();
      return;
    }
    detailEl.hidden = false;

    const close = el('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Close skill details' },
      iconSpan('close'));
    close.addEventListener('click', () => selectSkill(null));

    const run = el('button', { class: 'btn btn--primary', type: 'button' },
      iconSpan('play'), 'Run skill');
    run.addEventListener('click', () => openRunSheet(skill));

    // Skip the big schema objects in the generic field list; they get their
    // own readable sections below.
    const generic = {};
    for (const [key, value] of Object.entries(skill)) {
      if (key === 'input_schema' || key === 'output_schema') continue;
      generic[key] = value;
    }
    const dl = el('dl', { class: 'sk-kv' });
    for (const [key, value] of Object.entries(generic)) {
      dl.append(
        el('dt', { class: 'sk-kv__key', text: humanize(key) }),
        el('dd', { class: 'sk-kv__value' }, renderValue(value)),
      );
    }

    const inputSection = schemaSummary(skill.input_schema);
    const outputSection = schemaSummary(skill.output_schema);

    detailEl.replaceChildren(
      el('div', { class: 'sk-detail__head' },
        el('div', { class: 'sk-detail__titles' },
          el('h3', { class: 'sk-detail__title', text: skill.name }),
          skill.version ? el('p', { class: 'sk-detail__sub', text: `version ${skill.version}` }) : null),
        close),
      run,
      dl,
      inputSection
        ? el('section', { class: 'sk-detail__section' },
          el('h4', { class: 'sk-detail__section-title', text: 'Arguments' }), inputSection)
        : null,
      outputSection
        ? el('section', { class: 'sk-detail__section' },
          el('h4', { class: 'sk-detail__section-title', text: 'Output' }), outputSection)
        : null,
    );
  }

  function selectSkill(name) {
    selectedName = name || null;
    for (const card of catalogEl.querySelectorAll('.sk-card')) {
      card.setAttribute('aria-pressed', String(card.dataset.skillName === selectedName));
    }
    renderDetail();
  }

  // ---- loading -------------------------------------------------------------
  async function loadSkills() {
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;

    catalogEl.setAttribute('aria-busy', 'true');
    catalogEl.replaceChildren(...[0, 1, 2, 3].map(() =>
      el('div', { class: 'card sk-skeleton' },
        el('div', { class: 'skeleton skeleton--text sk-skeleton__title' }),
        el('div', { class: 'skeleton skeleton--text' }),
        el('div', { class: 'skeleton skeleton--text sk-skeleton__short' }))));

    try {
      const payload = await get('/skills', { signal });
      if (disposed || signal.aborted) return;
      skills = Array.isArray(payload?.skills) ? payload.skills : [];
      renderCatalog();
      renderDetail();
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      catalogEl.setAttribute('aria-busy', 'false');
      countEl.textContent = '';
      catalogEl.replaceChildren(errorBlock('Skills could not load', err, () => void loadSkills()));
    }
  }

  // ---- run sheet -----------------------------------------------------------
  function openRunSheet(skill) {
    if (sheetTeardown) return;
    const name = String(skill?.name || '');

    // Seed the arguments editor with the schema's declared properties.
    const properties = isPlainObject(skill?.input_schema) && isPlainObject(skill.input_schema.properties)
      ? skill.input_schema.properties
      : {};
    const seed = {};
    for (const [key, spec] of Object.entries(properties)) {
      if (!isPlainObject(spec)) continue;
      if (spec.type === 'string') seed[key] = '';
      else if (spec.type === 'number' || spec.type === 'integer') seed[key] = 0;
      else if (spec.type === 'boolean') seed[key] = false;
      else if (spec.type === 'array') seed[key] = [];
      else if (spec.type === 'object') seed[key] = {};
    }

    const argsInput = el('textarea', {
      class: 'field sk-mono',
      rows: '6',
      'aria-label': 'Arguments (JSON object)',
      spellcheck: 'false',
    });
    argsInput.value = prettyJson(seed);

    const errorEl = el('p', { class: 'sk-sheet__error', role: 'alert', hidden: true });
    const resultHost = el('div', { class: 'sk-result', role: 'region', 'aria-label': 'Skill result' });

    const runButton = el('button', { class: 'btn btn--primary', type: 'submit' }, 'Run');
    const close = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Close');

    const form = el('form', {
      class: 'sheet sheet--skills pop',
      role: 'dialog',
      'aria-modal': 'true',
      'aria-labelledby': 'skills-run-title',
      novalidate: true,
    },
      el('h2', { class: 'sheet__title', id: 'skills-run-title', text: `Run ${name}` }),
      skill?.description ? el('p', { class: 'sk-sheet__desc', text: skill.description }) : null,
      el('label', { class: 'sk-field' },
        el('span', { class: 'sk-field__label', text: 'Arguments (JSON object)' }),
        argsInput),
      errorEl,
      resultHost,
      el('div', { class: 'sheet__actions' }, close, runButton));

    const scrim = el('div', { class: 'sheet-scrim' });

    const previouslyFocused = document.activeElement;
    const dismiss = () => {
      document.removeEventListener('keydown', onKeydown);
      sheetTeardown = null;
      scrim.remove();
      form.remove();
      if (previouslyFocused instanceof HTMLElement) previouslyFocused.focus();
    };
    const onKeydown = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        dismiss();
        return;
      }
      if (event.key === 'Tab') {
        const focusables = [...form.querySelectorAll(
          'button:not(:disabled), textarea, input, [tabindex]:not([tabindex="-1"])',
        )].filter((node) => !node.hidden && node.offsetParent !== null);
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };

    close.addEventListener('click', dismiss);
    scrim.addEventListener('click', dismiss);
    document.addEventListener('keydown', onKeydown);

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      errorEl.hidden = true;

      let args;
      try {
        args = argsInput.value.trim() ? JSON.parse(argsInput.value) : {};
        if (!isPlainObject(args)) throw new Error('Arguments must be a JSON object.');
      } catch (err) {
        errorEl.textContent = err instanceof SyntaxError ? 'Arguments are not valid JSON.' : err.message;
        errorEl.hidden = false;
        argsInput.focus();
        return;
      }

      runButton.disabled = true;
      runButton.classList.add('is-loading');
      resultHost.replaceChildren(el('div', { class: 'sk-result__pending' },
        el('span', { class: 'skeleton skeleton--text sk-skeleton__title' }),
        el('span', { class: 'skeleton skeleton--text' })));
      try {
        // SkillRunRequest is exactly { arguments }.
        const response = await post(`/skills/${encodeURIComponent(name)}/run`, { arguments: args });
        const result = response && 'result' in response ? response.result : response;
        // A skill blocked on approval is not a failure: the run is waiting for
        // an operator decision, so point at the approval instead of red text.
        if (result && result.decision === 'pending' && result.approval_id) {
          resultHost.replaceChildren(
            el('h4', { class: 'sk-result__title', text: 'Approval required' }),
            el('p', { class: 'sk-result__waiting', text: `This skill needs your decision (approval ${result.approval_id}).` }),
            el('button', {
              class: 'btn btn--primary',
              type: 'button',
              onclick: () => {
                dismiss();
                globalThis.location.hash = '#/approvals';
              },
            }, 'Review in Approvals'),
          );
          return;
        }
        resultHost.replaceChildren(
          el('h4', { class: 'sk-result__title', text: 'Result' }),
          renderResult(result),
        );
      } catch (err) {
        resultHost.replaceChildren();
        const detail = detailText(err?.detail);
        errorEl.textContent = detail || err?.message || 'The skill did not complete.';
        errorEl.hidden = false;
      } finally {
        runButton.disabled = false;
        runButton.classList.remove('is-loading');
      }
    });

    sheetTeardown = dismiss;
    document.body.append(scrim, form);
    argsInput.focus();
  }

  // ---- wiring --------------------------------------------------------------
  searchInput.addEventListener('input', () => {
    query = searchInput.value.trim();
    renderCatalog();
  });
  searchInput.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && searchInput.value) {
      event.stopPropagation();
      searchInput.value = '';
      query = '';
      renderCatalog();
    }
  });
  refreshButton.addEventListener('click', () => void loadSkills());

  void loadSkills();

  // ---- teardown ------------------------------------------------------------
  return () => {
    disposed = true;
    controller?.abort();
    if (sheetTeardown) sheetTeardown();
  };
}

// LEO Agent Desktop - inline SVG icon set.
//
// icon(name, { size, className, label }) -> SVGElement
//
// Every icon is drawn on a 24x24 grid with a 1.75px round-cap stroke and
// inherits its color from the surrounding text (stroke: currentColor).
// Icons are decorative by default (aria-hidden); pass `label` to expose one
// to assistive technology as role="img" with an SVG <title>.
//
// The per-icon class hook is `.icon--<name>` (e.g. `.icon--spinner`), so CSS
// can animate or restyle individual glyphs without touching this file.

const SVG_NS = 'http://www.w3.org/2000/svg';

// Each entry is a list of parts:
//   'M...'                  -> a <path d="...">
//   { c: [cx, cy, r], fill } -> a <circle> (filled when `fill` is true)
const ICONS = {
  chat: [
    'M5 4.5h14a2.5 2.5 0 0 1 2.5 2.5v8a2.5 2.5 0 0 1-2.5 2.5h-9l-4 3.5v-3.5H5A2.5 2.5 0 0 1 2.5 15V7A2.5 2.5 0 0 1 5 4.5z',
  ],
  tasks: [
    'M8 4H6.5A2.5 2.5 0 0 0 4 6.5v11A2.5 2.5 0 0 0 6.5 20h11a2.5 2.5 0 0 0 2.5-2.5v-11A2.5 2.5 0 0 0 17.5 4H16',
    'M8.5 3.5h7a1 1 0 0 1 1 1v1a1 1 0 0 1-1 1h-7a1 1 0 0 1-1-1v-1a1 1 0 0 1 1-1z',
    'M8.5 12l2 2 4-4',
    'M8.5 17h7',
  ],
  agents: [
    { c: [9, 8.5, 3] },
    'M3.5 19c0-3 2.5-5 5.5-5s5.5 2 5.5 5',
    { c: [16.5, 9.5, 2.25] },
    'M16 14.7c2.4.2 4.3 1.9 4.3 4.3',
  ],
  skills: [
    { c: [12, 12, 8.5] },
    'M12 7.5l1.35 2.9 3.15.4-2.3 2.2.6 3.15L12 14.6l-2.8 1.55.6-3.15-2.3-2.2 3.15-.4z',
  ],
  memory: [
    'M4 6.5c0-1.4 3.6-2.5 8-2.5s8 1.1 8 2.5-3.6 2.5-8 2.5-8-1.1-8-2.5z',
    'M4 6.5v11c0 1.4 3.6 2.5 8 2.5s8-1.1 8-2.5v-11',
    'M4 12c0 1.4 3.6 2.5 8 2.5s8-1.1 8-2.5',
  ],
  models: [
    'M9.5 7h5A2.5 2.5 0 0 1 17 9.5v5a2.5 2.5 0 0 1-2.5 2.5h-5A2.5 2.5 0 0 1 7 14.5v-5A2.5 2.5 0 0 1 9.5 7z',
    'M10 10h4v4h-4z',
    'M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4',
  ],
  tools: [
    'M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.7-3.7a6 6 0 0 1-7.9 7.9l-6.9 6.9a2.1 2.1 0 0 1-3-3l6.9-6.9a6 6 0 0 1 7.9-7.9z',
  ],
  approvals: [
    'M12 3l7 2.8v5.4c0 4.4-2.9 7.4-7 9.3-4.1-1.9-7-4.9-7-9.3V5.8z',
    'M9 11.5l2.2 2.2 4.3-4.3',
  ],
  integrations: [
    'M9 3v5M15 3v5',
    'M6.5 8h11v3a5.5 5.5 0 0 1-11 0z',
    'M12 16.5V21',
  ],
  events: ['M3 12h4l3-7 4 14 3-7h4'],
  settings: [
    'M4 7h9M17 7h3',
    { c: [15, 7, 2] },
    'M4 12h3M11 12h9',
    { c: [9, 12, 2] },
    'M4 17h9M17 17h3',
    { c: [15, 17, 2] },
  ],
  plus: ['M12 5v14M5 12h14'],
  send: [
    'M20.5 3.5L3.8 10.4a.5.5 0 0 0 0 .9l6.6 2.6 2.6 6.6a.5.5 0 0 0 .9 0z',
    'M20.5 3.5L10.4 13.9',
  ],
  stop: [
    'M8.5 7h7A1.5 1.5 0 0 1 17 8.5v7a1.5 1.5 0 0 1-1.5 1.5h-7A1.5 1.5 0 0 1 7 15.5v-7A1.5 1.5 0 0 1 8.5 7z',
  ],
  search: [
    { c: [10.5, 10.5, 6.5] },
    'M15.5 15.5L20 20',
  ],
  filter: ['M4 5h16l-6.2 7.2v6.3l-3.6-1.8v-4.5z'],
  refresh: [
    'M20.5 12a8.5 8.5 0 1 1-2.5-6',
    'M20.5 3.5v5h-5',
  ],
  'chevron-down': ['M7 10l5 5 5-5'],
  'chevron-right': ['M10 7l5 5-5 5'],
  'chevron-left': ['M14 7l-5 5 5 5'],
  close: ['M6 6l12 12M18 6L6 18'],
  check: ['M5 12.5l4.5 4.5L19 7.5'],
  alert: [
    { c: [12, 12, 8.5] },
    'M12 7.5v5.5',
    'M12 16.4v.1',
  ],
  info: [
    { c: [12, 12, 8.5] },
    'M12 11v5.5',
    'M12 7.6v.1',
  ],
  warning: [
    'M12 4L2.8 19.2a.9.9 0 0 0 .8 1.3h16.8a.9.9 0 0 0 .8-1.3z',
    'M12 9.5v4.5',
    'M12 17.2v.1',
  ],
  copy: [
    'M8 8V6.5A2.5 2.5 0 0 1 10.5 4h7A2.5 2.5 0 0 1 20 6.5v7a2.5 2.5 0 0 1-2.5 2.5H16',
    'M6.5 8h7A2.5 2.5 0 0 1 16 10.5v7a2.5 2.5 0 0 1-2.5 2.5h-7A2.5 2.5 0 0 1 4 17.5v-7A2.5 2.5 0 0 1 6.5 8z',
  ],
  trash: [
    'M4 7h16',
    'M9 7V5a1.5 1.5 0 0 1 1.5-1.5h3A1.5 1.5 0 0 1 15 5v2',
    'M6.5 7l.8 12a2 2 0 0 0 2 1.9h5.4a2 2 0 0 0 2-1.9l.8-12',
    'M10 11v6M14 11v6',
  ],
  play: [
    'M8 5.5v13a.7.7 0 0 0 1.1.6l10-6.5a.7.7 0 0 0 0-1.2l-10-6.5a.7.7 0 0 0-1.1.6z',
  ],
  pause: ['M9 5.5v13M15 5.5v13'],
  download: ['M12 4v11M7.5 10.5L12 15l4.5-4.5M5 19.5h14'],
  upload: ['M12 15V4M7.5 8.5L12 4l4.5 4.5M5 19.5h14'],
  external: [
    'M14 4h6v6',
    'M20 4l-8.5 8.5',
    'M18 14v4.5a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 4 18.5v-11A1.5 1.5 0 0 1 5.5 6H10',
  ],
  lock: [
    'M6.5 11h11a1.5 1.5 0 0 1 1.5 1.5v6a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 5 18.5v-6A1.5 1.5 0 0 1 6.5 11z',
    'M8.5 11V8a3.5 3.5 0 0 1 7 0v3',
  ],
  key: [
    { c: [7.5, 16.5, 3.5] },
    'M10 14L20 4',
    'M16.5 7.5l2.5 2.5',
    'M14 10l2 2',
  ],
  shield: ['M12 3.5l7 2.8v5.2c0 4.3-2.9 7.5-7 9-4.1-1.5-7-4.7-7-9V6.3z'],
  sparkle: [
    'M12 3.5c.6 4 2.5 6 6.5 6.5-4 .6-5.9 2.5-6.5 6.5-.6-4-2.5-5.9-6.5-6.5 4-.5 5.9-2.5 6.5-6.5z',
    'M18 13.5c.25 1.6 1.4 2.75 3 3-1.6.25-2.75 1.4-3 3-.25-1.6-1.4-2.75-3-3 1.6-.25 2.75-1.4 3-3z',
  ],
  sidebar: [
    'M5.5 5h13A1.5 1.5 0 0 1 20 6.5v11a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 17.5v-11A1.5 1.5 0 0 1 5.5 5z',
    'M9.5 5v14',
  ],
  sun: [
    { c: [12, 12, 4] },
    'M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M18.7 5.3l-1.4 1.4M6.7 17.3l-1.4 1.4',
  ],
  moon: ['M20.5 13.6A8.5 8.5 0 0 1 10.4 3.5 8.5 8.5 0 1 0 20.5 13.6z'],
  monitor: [
    'M5.5 5h13A1.5 1.5 0 0 1 20 6.5v8a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 14.5v-8A1.5 1.5 0 0 1 5.5 5z',
    'M12 16v3',
    'M8.5 19.5h7',
  ],
  dot: [{ c: [12, 12, 2.5], fill: true }],
  spinner: ['M12 3.5a8.5 8.5 0 1 0 8.5 8.5'],
  paperclip: [
    'M21 11.5l-8.5 8.5a5.5 5.5 0 0 1-7.8-7.8l8.5-8.5a3.7 3.7 0 0 1 5.2 5.2l-8.5 8.5a1.8 1.8 0 0 1-2.6-2.6l7.8-7.8',
  ],
  mic: [
    'M10.5 3h3A1.5 1.5 0 0 1 15 4.5v6.5a3 3 0 0 1-6 0V4.5A1.5 1.5 0 0 1 10.5 3z',
    'M6 11.5a6 6 0 0 0 12 0',
    'M12 17.5V21',
    'M9 21h6',
  ],
  'arrow-up': ['M12 19V5M6.5 10.5L12 5l5.5 5.5'],
  more: [
    { c: [5.5, 12, 1.3], fill: true },
    { c: [12, 12, 1.3], fill: true },
    { c: [18.5, 12, 1.3], fill: true },
  ],
};

export const ICON_NAMES = Object.freeze(Object.keys(ICONS));

function svgElement(tag, attributes) {
  const element = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attributes)) {
    element.setAttribute(name, String(value));
  }
  return element;
}

/**
 * Build an icon as a live SVGElement.
 * @param {string} name - one of ICON_NAMES
 * @param {{size?: number, className?: string, label?: string}} [options]
 * @returns {SVGElement}
 */
export function icon(name, options = {}) {
  const parts = ICONS[name];
  if (!parts) {
    throw new Error(
      `icon(): unknown icon "${name}". Known icons: ${ICON_NAMES.join(', ')}`
    );
  }

  const { size = 18, className = '', label } = options;
  const classes = ['icon', `icon--${name}`, className].filter(Boolean).join(' ');

  const svg = svgElement('svg', {
    xmlns: SVG_NS,
    width: size,
    height: size,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    'stroke-width': 1.75,
    'stroke-linecap': 'round',
    'stroke-linejoin': 'round',
    class: classes,
    focusable: 'false',
  });

  if (label) {
    // Meaningful icon: expose the label instead of hiding it.
    svg.setAttribute('role', 'img');
    const title = svgElement('title', {});
    title.textContent = label;
    svg.appendChild(title);
  } else {
    // Decorative: the surrounding control carries the accessible name.
    svg.setAttribute('aria-hidden', 'true');
  }

  for (const part of parts) {
    if (typeof part === 'string') {
      svg.appendChild(svgElement('path', { d: part }));
    } else if (Array.isArray(part.c)) {
      const [cx, cy, r] = part.c;
      const circle = svgElement('circle', { cx, cy, r });
      if (part.fill) {
        circle.setAttribute('fill', 'currentColor');
        circle.setAttribute('stroke', 'none');
      }
      svg.appendChild(circle);
    }
  }

  return svg;
}

# LEO Agent Desktop — Design System

Implementation spec for the liquid-glass renderer. Tokens live in
`leo/interfaces/desktop/assets/tokens.css` (the only file with raw color
values); everything else consumes `var(--…)`.

## 1. Token architecture

Three layers: **primitive** → **semantic** → **component**.

### Primitives (raw values, defined once)

```
--l-ink-900 … --l-ink-50        neutral ramp (dark end → light end)
--l-lavender-500 --l-ice-400    accent primitives
--l-green-500 --l-amber-500 --l-red-500 --l-blue-500
--l-radius-xs: 6px  --l-radius-sm: 8px  --l-radius-md: 10px
--l-radius-lg: 14px --l-radius-xl: 20px --l-radius-pill: 999px
--l-space-1: 4px  --l-space-2: 8px  --l-space-3: 12px --l-space-4: 16px
--l-space-5: 20px --l-space-6: 24px --l-space-8: 32px --l-space-12: 48px
--l-font-ui: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Inter, system-ui, sans-serif;
--l-font-mono: ui-monospace, "SF Mono", "Cascadia Code", Menlo, Consolas, monospace;
--l-dur-fast: 120ms --l-dur-base: 240ms --l-dur-slow: 360ms;
--l-ease-spring: cubic-bezier(.2,.9,.25,1);
--l-ease-out: cubic-bezier(.16,1,.3,1);
```

### Semantic (what components use)

```
Color
--color-bg              window field base
--color-bg-elevated     content panel tint
--color-surface         floating glass fill (rgba tint)
--color-surface-strong  opaque-tinted overlay content
--color-hairline        separators / 1px edges
--color-text           primary label
--color-text-secondary secondary label
--color-text-tertiary  placeholder / disabled label
--color-accent         primary accent (gradient start)
--color-accent-2       gradient end
--color-accent-soft    accent at 12% for selected rows
--color-on-accent      text on accent
--color-success --color-warning --color-danger --color-info
--color-success-soft --color-warning-soft --color-danger-soft --color-info-soft
--color-focus          focus ring

Glass
--glass-blur: 22px
--glass-saturate: 160%
--glass-tint            background-color for regular glass
--glass-tint-thin       sidebar / titlebar
--glass-edge            1px top highlight (inset)
--glass-shadow          short soft shadow
--glass-shadow-lg       sheets / popovers

Typography
--font-display: 34px/1.15  -0.02em  600    (view titles)
--font-title: 22px/1.3   -0.01em  600
--font-headline: 17px/1.4  600
--font-body: 15px/1.55  400
--font-subhead: 13px/1.45 500
--font-footnote: 12px/1.45 400
--font-caption: 11px/1.35 500  (uppercase tracked: +0.06em for section labels)
--font-code: 13px/1.5 mono

Spacing / shape
--radius-control: var(--l-radius-sm)
--radius-card: var(--l-radius-lg)
--radius-sheet: var(--l-radius-xl)

Motion
--motion-enter, --motion-exit, --motion-spring
```

### Component tokens

Each component file may define its own `--cmp-…` locals scoped to its root
class, derived from semantic tokens. No new raw colors below `tokens.css`.

### Themes

`tokens.css` defines `:root` (dark, the default) and `[data-theme="light"]`
overrides; `@media (prefers-color-scheme: light)` maps to the same block when
`data-theme` is absent. `@media (prefers-contrast: more)` raises text and
hairline contrast; `@media (prefers-reduced-transparency: reduce)` swaps glass
tints for opaque equivalents; `@media (prefers-reduced-motion: reduce)` zeroes
durations.

## 2. Glass materials (`glass.css`)

```
.glass        backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate));
              background: var(--glass-tint);
              box-shadow: inset 0 1px 0 var(--glass-edge), var(--glass-shadow);
.glass--thin  sidebar/titlebar: lower blur (14px), lower tint alpha
.glass--sheet higher blur (30px), --glass-shadow-lg
```

- Provide a solid `background-color` fallback *before* `backdrop-filter` so
  unsupported engines (and reduced-transparency) still render correctly.
- The ambient field (`.field`) is a fixed, full-window layered-gradient
  element behind everything, with slow drifting blooms. Disable drift under
  Reduce Motion.
- Only these classes may set `backdrop-filter`. One glass layer per region.

## 3. Layout

```
┌───────────────────────────────────────────────────────────────┐
│ titlebar (draggable, 40px; room for traffic lights on macOS)   │
├──────────────┬────────────────────────────────────────────────┤
│ sidebar      │  view header (title + actions, 56px)           │
│ 232px glass  │                                                │
│  (view nav)  ├────────────────────────────────────────────────┤
│              │  view content (scroll)                         │
│              │                                                │
│  status chip │  composer / floating action area (chat only)    │
└──────────────┴────────────────────────────────────────────────┘
```

- Sidebar collapsible (⌘B): 232 px ↔ 64 px icon rail.
- Content max-width 860 px for chat and reading views; full-width tables for
  tasks, events, tools.
- Window minimum 900×600; layout reflows below 1024 px (sidebar becomes rail).
- `-webkit-app-region: drag` on the titlebar; `no-drag` on its buttons.

## 4. Components (`components.css`)

| Component | Spec |
| --- | --- |
| `.btn` | 30 px, radius control, 12/16 px padding, font-subhead. Variants: `--primary` (accent gradient, on-accent text), `--secondary` (glass tint + hairline), `--plain` (text only), `--danger`. States: hover (brightness), active (scale .98), disabled (40% opacity), `.is-loading` (spinner replaces label, keeps width). |
| `.icon-btn` | 28×28, radius control, labelled with `aria-label`, tooltip on hover. |
| `.field` | input/textarea: 32–36 px, glass-tinted, hairline, focus ring via `--color-focus` 2 px offset. |
| `.segmented` | 2–5 options, pill container, moving selection with spring transform. |
| `.switch` | 36×22 track, 18 px knob, immediate-effect settings only. |
| `.card` | radius card, `--color-bg-elevated`, hairline, 16 px padding, no shadow. |
| `.row` | list row 44 px, hover tint, selected accent-soft + 3 px accent leading bar. |
| `.badge` | 11 px caption, pill, soft semantic background + semantic text, icon+label. |
| `.status-dot` | 8 px dot + label; pulse only while running (motion-gated). |
| `.toast` | bottom-center glass, 3 s auto-dismiss, max 3 stacked, action optional. |
| `.sheet` | centered modal glass, scrim `rgba(0,0,0,.35)`, dismiss on Esc/outside, focus-trapped, `.pop` scale-in. |
| `.popover` | anchored glass bubble, dismiss on outside click. |
| `.menu` | contextual menu items 28 px, separators, destructive in danger. |
| `.empty` | centered icon + one-line explanation + one primary action. |
| `.skeleton` | shimmer respecting Reduce Motion (static tint fallback). |
| `.tooltip` | 300 ms delay, 11 px, glass, above target. |
| `.kbd` | 11 px monospace keycap. |
| `.scroll` | thin custom scrollbar (8 px), fades unless hovered. |

## 5. Icons (`icons.js`)

Custom inline SVG set, 24×24 viewBox, 1.75 px stroke, round caps/joins, drawn
to SF Symbols' optical weight. Export `icon(name, {size, className})` →
`SVGElement` (never a string of untrusted content). Required names:

```
chat, tasks, agents, skills, memory, models, tools, approvals, integrations,
events, settings, plus, send, stop, search, filter, refresh, chevron-down,
chevron-right, chevron-left, close, check, alert, info, warning, copy, trash,
play, pause, download, upload, external, lock, key, shield, sparkle, sidebar,
sun, moon, monitor, dot, spinner, paperclip, mic, arrow-up, more
```

## 6. States and feedback

Every view implements: **loading** (skeleton rows matching final layout),
**empty** (what belongs here + how to add it), **error** (what happened, why,
recovery button, inline near cause), **success** (light-touch: a check that
fades, not a modal).

## 7. Accessibility

- Landmarks: `nav` (sidebar), `main` (content), `header` (view header).
- Focus visible on every interactive element (`:focus-visible` ring, 2 px,
  `--color-focus`, 2 px offset). Logical tab order; Esc closes overlays.
- Icon-only buttons always have `aria-label`; live regions (`role="status"`,
  `aria-live="polite"`) for stream status and toasts; `aria-busy` while loading.
- Color never the only signal. All text ≥ 11 px; body ≥ 15 px.
- Motion respects `prefers-reduced-motion`; transparency respects
  `prefers-reduced-transparency`.

## 8. Web limitations to note in code

Backdrop blur varies across Linux compositors; the solid fallback must always
look intentional. Traffic-light placement is macOS-only (titlebar uses
`--titlebar-inset-left: 80px` on darwin, 16 px elsewhere, via the `leo.platform`
bridge or `navigator.userAgentData` fallback).

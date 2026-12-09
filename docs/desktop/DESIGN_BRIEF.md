# LEO Agent Desktop — Design Brief

Platform and idiom: a **desktop app** (macOS first, adapting to Windows and
Linux), so the idioms are macOS ones: titlebar with traffic-light room,
sidebar navigation, menu-bar commands with keyboard shortcuts, dense 28–32 px
controls, hover states, contextual menus, popovers that dismiss on outside
click. No mobile tab bars, no floating action buttons.

## The feeling

**Liquid glass.** A quiet, deep workspace where translucent surfaces float over
a soft ambient field, and light moves slowly through them. The interface should
feel like frosted glass on still water: calm, legible, precise, never busy.

Three principles, in priority order:

1. **Content is the interface.** Conversation, task rows, approval cards and
   tool output are the subject. Chrome recedes into material.
2. **Depth through light, not lines.** Hierarchy comes from translucency,
   subtle inner highlights and soft shadow, not from borders and boxes.
3. **Alive, but interruptible.** Springs for anything the user manipulates,
   cross-fades when Reduce Motion is on, and nothing animates without meaning.

## Ambient field

The window background is a deep midnight field with two or three very large,
very soft light blooms (lavender and ice-blue) that drift imperceptibly (a
60–90 s loop, disabled under Reduce Motion). This is what the glass refracts.
In light mode the field is parchment-white with pale blue and warm peach
blooms. It is pure CSS gradients: no images, no network.

## Materials

- **Sidebar / titlebar**: the thinnest glass, over the field, with a 1 px
  hairline highlight on its top edge.
- **Floating chrome** (composer, popovers, sheets, toasts, command palette):
  regular glass with a soft, short shadow.
- **Content surfaces** (message bubbles, list rows, cards): mostly solid,
  lightly tinted panels with the faintest translucency. Never stack a blur on
  a blur: a card inside a glass sheet is opaque-tinted, not glass.

## Type

System UI font (`-apple-system`, `Segoe UI`, `Inter`, `system-ui`), with a
local monospace for code and tool output. Scale from the Apple text styles,
adapted for the desktop: 34 display, 22 title, 17 headline/body, 15 subhead,
13 footnote, 11 caption. Sentence case labels. Tabular figures for counters.

## Color

One accent family: a **lavender → ice** gradient for the primary accent, with
semantic status colors (success green, warning amber, danger red, info blue)
each tuned for both light and dark. Meaning is never carried by color alone: a
status always has an icon or a label.

## Motion

- Enter: opacity + 8 px rise, 240 ms, `cubic-bezier(.2,.9,.25,1)`.
- Sheets/popovers: scale from 0.97 with a short spring-like curve.
- Streaming text: no per-character animation (performance); a soft caret.
- Respect `prefers-reduced-motion` everywhere.

## Anti-patterns

Card-on-card nesting, heavy shadows, thick borders, glass everywhere (muddy),
rainbow accents, linear animations on user-driven motion, icon-only buttons
without labels, raw JSON or stack traces shown to a person.

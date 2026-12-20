# Working in this repository

A short orientation for coding agents. `LEO_ARCHITECTURE.md` is the map; this
file is the house rules.

## Layout

- `leo/` - the Python engine and every server-side surface.
  - `leo/core/app.py` - composition root and the streaming turn loop
    (`tool.started` / `tool.finished` / `approval.required` events).
  - `leo/tools/` - tool registry, executor and policies.
  - `leo/security/` - permissions, approval cards, notifier. The durable
    `approvals` row is the sole authority; cards are projections.
  - `leo/interfaces/` - API, CLI, TUI, desktop/web assets, ACP adapter.
- `ui-tui/` - the Ink (React) terminal frontend (TypeScript).
- `desktop/` - Electron wrapper; `leo/interfaces/desktop/` holds its React renderer.
- `tests/` - pytest. UI contracts read the shipped JS/CSS and, where Chromium
  is installed, drive it with Playwright.

## Conventions

- Plain-English copy for anything a person reads. Shared helpers:
  `leo/activity.py`, `leo/interfaces/static/ui/activity.js`,
  `leo/interfaces/desktop/src/lib/activity.ts`, `ui-tui/src/activity.ts` -
  keep the four in step.
- Never commit or paste secrets (`.env`, `~/.config/leo/env`, credentials).
  Scan a diff before pushing; the repository is public.
- Do not use legacy brand names in user-visible text or code.
- Tests: `python -m pytest tests/... -q`; renderer:
  `cd leo/interfaces/desktop && npm test`; Ink TUI: `cd ui-tui && npm test`.

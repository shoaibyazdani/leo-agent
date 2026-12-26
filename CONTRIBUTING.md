# Contributing to LEO

Thanks for helping. LEO is a personal AI agent platform (Python 3.11+,
SQLite, Telegram/WhatsApp/web/desktop/TUI surfaces). Small, well-scoped
pull requests are the easiest to review and merge.

## Setup

```bash
git clone https://github.com/shoaibyazdani/leo-agent.git
cd leo-agent
uv venv --python 3.12 .venv
uv pip install -e '.[dev]'
```

See [docs/SETUP.md](docs/SETUP.md) for full installation and configuration.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Use the repository virtualenv directly; do not use `uv run pytest` for
release checks, because it can refresh the lockfile. The suite is offline
by default: a mock provider answers, no network calls are made, and every
test gets an isolated SQLite database. Quote the result of the command you
actually ran. See [docs/TESTING.md](docs/TESTING.md).

## Picking up an issue

- Issues labeled `help wanted` are open for contributors; `good first issue`
  marks smaller, self-contained work.
- Comment on the issue before starting larger work so effort is not duplicated.
- Reproduce the problem first. A failing test or a precise reproduction
  script is the fastest way to confirm a fix.

## Pull requests

- One logical change per PR. Keep unrelated refactors out.
- Add or update tests for behavior changes, especially around approvals,
  scheduling, memory, and storage/retention.
- Describe what changed, why, and how you verified it. Link the issue
  (`Fixes #123`) when the PR closes one.
- CI must be green before merge.

## Safety rules that must not regress

- Approvals: ask only for irreversible, outward-facing, or
  beyond-authorization actions. Never silently widen a remembered grant;
  grants stay scoped, expiring, revocable, and auditable.
- Conversations and personal memory are never deleted by retention or
  maintenance jobs. Retention targets large outputs, events, and deliveries.
- Secrets never appear in chat, logs, issues, or PRs. Do not print or commit
  tokens, API keys, or `.env` values.
- Agent reports must match the audit log: claims need evidence from tool
  calls, unverified items are labeled as such.
- Product messages are professional English on every surface.

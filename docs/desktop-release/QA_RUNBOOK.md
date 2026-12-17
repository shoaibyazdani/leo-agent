# Desktop QA runbook

How the release QA in `scripts/desktop-release/qa_*.py` runs, what it checks,
and what to do with the evidence. Results and baselines live in
[CAPABILITY_MATRIX.md](CAPABILITY_MATRIX.md).

## Quick start

```bash
# One-time: python 3.12 + node 24; no project dependencies needed by the QA scripts.
python scripts/desktop-release/qa_backend.py --exe <installed leo-backend[.exe]>
python scripts/desktop-release/qa_installed.py --artifact <DMG|NSIS setup.exe> --with-functional-qa
pytest tests/test_desktop_release_qa.py
```

Reports are written with `--json-out` / `--md-out`; both scripts exit non-zero
if any check fails.

## Functional QA checklist (`qa_backend.py`)

Runs against the frozen executable with a fresh `LEO_HOME`; two explicit
`kind: mock` providers; every live-provider environment variable stripped.

- [x] offline first launch: `/health` 200, no provider, DB under `LEO_HOME`
- [x] provider onboarding state: setup page reachable, `/status` honestly blocked
- [x] streaming chat: `/chat/stream` emits run.started/deltas/message.finished/run.finished
- [x] stop/cancel: `/conversations/{id}/stop` truthful, `/runs/{id}/cancel` truthful
- [x] settings persistence: `/models/default` rewrites `leo.yaml`, survives restart
- [x] memory write + search, and search after restart
- [x] approval flow: high-risk tool 409 -> `/approvals` pending -> resolve -> approved run
- [x] backup + restore via the bundled CLI: integrity ok, row counts identical

## Installed-app checklist (`qa_installed.py`)

Installs the artifact on a clean machine, launches with **no `LEO_*` variables**
and a minimal `PATH`.

- [x] clean machine: previous data moved aside (restored afterwards)
- [x] install: DMG copy or NSIS `/S`
- [x] functional QA against the bundled backend executable
- [x] bundled backend becomes healthy on loopback
- [x] `/desktop` and `/status` return 401 without the bearer token
- [x] `<LEO_HOME>/desktop-backend.json` records the live child (pid, port, executable)
- [x] baselines: artifact/install size, startup, LEO_HOME disk, backend RSS, Electron tree RSS
- [x] clean quit: backend stopped, pid file removed, Electron exited, no orphan
- [x] second launch reuses the same database
- [x] second clean quit, uninstall

The Electron userData directory is discovered from the running process
(`--user-data-dir=...`), not hard-coded: the packaged app name is
`leo-desktop`, while the product is displayed as "LEO Agent".

## CI

`.github/workflows/desktop-qa.yml` runs on `windows-latest`, `macos-15` and
`macos-15-intel`:

- If a successful **Desktop release** run exists for the same commit (or
  `workflow_dispatch` passes `release_run_id`), the private installer artifacts
  are downloaded and QA runs on separate VMs from the build jobs.
- Otherwise (typical on PRs, where the sibling run is still in flight) the
  installer is built natively on the fresh runner first. Same artifact layout,
  same QA.
- Evidence: `desktop/dist/qa-reports/*.{json,md}` is uploaded as the private
  `desktop-qa-<target>` artifact.

## When a check fails

1. Read the JSON report (`checks[]` has the failing assertion and message).
2. The backend log tail is included in the report notes; the work directory is
   kept on failure.
3. A real product defect goes to the lead as a follow-up issue - this QA lane
   does not patch the backend, renderer or shell.
4. Re-run the single script locally against the same artifact to iterate.

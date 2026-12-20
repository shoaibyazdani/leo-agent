# LEO desktop shell (Electron)

A thin, localhost-only wrapper around the LEO FastAPI dashboard. The Python
backend owns all credentials, tools and filesystem access; the renderer has
`nodeIntegration: false`, `contextIsolation: true` and `sandbox: true`.

```bash
# From the repository root, after creating .venv:
cd desktop && npm install && npm start
```

## Shared CLI service

On launch, a packaged desktop app checks for a running LEO service on
`127.0.0.1:8765`. It reuses the service when its health response points to
the current user's installed CLI database at `~/.local/share/leo-agent/.leo/data/leo.db`
and the desktop page is accessible. The service owns provider keys and
conversations and continues running when the window closes. The desktop
profile stays separate. No data is copied or merged. Desktop update checks
stay enabled on eligible builds. If the CLI is offline, the app starts its
bundled backend and keeps your saved preference for the next launch.
An unreadable or invalid preference also falls back to the bundled backend.

To keep using a separate profile, uncheck **LEO Agent → Use Installed LEO
Service** and reopen the app. For a custom service set `LEO_EXTERNAL_API=1`
and `LEO_API_URL`, with `LEO_API_TOKEN` if needed. Explicit home or API
settings take precedence over discovery.

## Managed backend and data paths

When discovery is disabled or no matching service is ready, the shell starts the bundled backend
(`<resources>/backend/leo-backend/leo-backend[.exe]`) on `127.0.0.1` with a
random per-launch bearer token and loads the UI only after `/health` identifies
the LEO backend and an authenticated route accepts that token. If the preferred
port is taken, another free loopback port is used. Readiness waits while the
backend process is alive (up to two minutes, with backoff) because the first
launch can be slow while the OS scans the app; it fails early only when the
child exits or another service answers on the port. A pid file lets the next
launch reclaim a backend left behind by a crash; quitting signals the process
tree and verifies it is gone.

Persistent backend data lives under Electron's `userData` directory as
`LEO_HOME`, outside the app bundle, so upgrades, reinstalls and the default
uninstall leave it intact:

- macOS: `~/Library/Application Support/leo-desktop/leo-home`
- Windows: `%APPDATA%\leo-desktop\leo-home`

The managed launch passes `LEO_HOME` plus absolute `LEO_PATHS_*` overrides
(the backend's `PathConfig` in `leo/config.py`) so every persistent directory
resolves under it and never relative to the install tree:

| Path | Contents |
| --- | --- |
| `leo-home/data/leo.db` | SQLite database (WAL mode) |
| `leo-home/data/` | other backend data files |
| `leo-home/logs/` | backend logs |
| `leo-home/workspaces/` | agent workspaces |
| `leo-home/exports/` | exported files |
| `leo-home/media/outbound/` | outbound attachments |
| `leo-home/desktop-backend.json` | shell pid file (removed on shutdown) |

The overrides are applied after any `LEO_CONFIG` is loaded: a user config is
still read, but it cannot move these managed directories back into the install
tree. The shell writes no config file and never overwrites a user one.
`LEO_HOME` can be overridden by an environment variable for development. The
bearer token is never written to disk or exposed to the renderer.

## Importing existing data

**LEO Agent → Import Existing LEO Data…** imports the database of an older
checkout, CLI install or desktop home (a folder containing `data/leo.db`,
`.leo/data/leo.db` or `leo.db`). It shows the source and destination, stops the
backend, writes a verified backup of the current database to
`leo-home/backups/<timestamp>/`, imports with `VACUUM INTO`, verifies integrity,
foreign keys and row counts, and atomically replaces the database. Provider
credentials and sign-in are not imported. See
[docs/desktop-release/MIGRATION.md](../docs/desktop-release/MIGRATION.md) for
the full flow and the exact recovery commands.

## Shutdown and in-progress jobs

Quitting stops the managed backend and waits for the result. On macOS/POSIX the
backend's process group receives `SIGTERM`, so it can shut down gracefully; if
it hangs, the shell escalates to `SIGKILL`. Windows has no graceful signal for
console children (`process.kill` is `TerminateProcess`), so the shell makes one
polite `taskkill /T` attempt and then forces `taskkill /T /F` after a timeout:
on Windows a forced kill (`forced: true`) is the expected, honest outcome. In
both cases the pid file is removed and the process tree is re-checked; a
survivor is reported as an orphan, never assumed dead.

In-progress work is not awaited by the shell. The LEO database runs SQLite in
WAL mode, so committed transactions are durable and an abrupt stop at worst
leaves a WAL that SQLite recovers on the next open. On the next launch the
backend recovers interrupted tasks (`task.recovered`): stranded running rows
are requeued as ready/blocked and ready work is dispatched, while tasks waiting
on an approval stay blocked until an operator decides. A turn that was running
when the app quit can therefore be retried or need an explicit decision - check
the tasks and approvals views after restart.

Run the shell's Node tests (fake backend, no Electron needed) with:

```bash
cd desktop && npm test
```

Status: source and configuration verified; GUI launch was not exercised in this
headless environment. The web dashboard itself is covered by `tests/test_api.py`.

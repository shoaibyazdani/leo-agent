# LEO desktop shell (Electron)

A thin, localhost-only wrapper around the LEO FastAPI dashboard. The Python
backend owns all credentials, tools and filesystem access; the renderer has
`nodeIntegration: false`, `contextIsolation: true` and `sandbox: true`.

```bash
# From the repository root, after creating .venv:
cd desktop && npm install && npm start
```

Set `LEO_API_URL` to connect to an already running backend, or
`LEO_EXTERNAL_API=1` to skip spawning the local backend. Port 8765 on
`127.0.0.1` is used by default.

## Managed backend and data paths

In an installed app the shell starts the bundled backend
(`<resources>/backend/leo-backend/leo-backend[.exe]`) on `127.0.0.1` with a
random per-launch bearer token and loads the UI only after `/health` identifies
the LEO backend and an authenticated route accepts that token. If the preferred
port is taken, another free loopback port is used. A pid file lets the next
launch reclaim a backend left behind by a crash; quitting signals the process
tree and verifies it is gone.

Persistent data lives under Electron's `userData` directory as `LEO_HOME`
(stable across upgrades and restarts):

- macOS: `~/Library/Application Support/LEO Agent/leo-home`
- Windows: `%APPDATA%\LEO Agent\leo-home`

`LEO_HOME` can be overridden by an environment variable for development. The
shell's backend pid file is `leo-home/desktop-backend.json`; the bearer token is
never written to disk or exposed to the renderer.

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

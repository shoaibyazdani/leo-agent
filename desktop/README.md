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

Run the shell's Node tests (fake backend, no Electron needed) with:

```bash
cd desktop && npm test
```

Status: source and configuration verified; GUI launch was not exercised in this
headless environment. The web dashboard itself is covered by `tests/test_api.py`.

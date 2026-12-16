# Frozen LEO backend for the desktop installer

PyInstaller packaging of the Python backend the Electron shell launches. The
bundle is built **natively per target** (no cross-compilation): Windows x64 on
`windows-latest`, macOS arm64 on `macos-15`, macOS x64 on an Intel Mac or
`macos-15-intel`.

## Output layout (shared contract with the Electron launch lane)

Build output, never committed (the build writes `desktop/resources/backend/.gitignore`):

```
desktop/resources/backend/leo-backend/
├── leo-backend(.exe)              # frozen executable, console subsystem
└── _internal/                    # one-folder support tree (PyInstaller 6)
    ├── leo/
    │   ├── interfaces/
    │   │   ├── desktop/
    │   │   │   ├── index.html
    │   │   │   └── assets/app/{main.js,styles.css}
    │   │   └── static/           # dashboard assets
    │   └── ...                   # package data (prompts, markdown, bridge JS)
    ├── codex_cli_bin/            # Codex CLI binary (ChatGPT device login)
    ├── libpython3.12.* / python312.dll
    └── ...
```

The executable accepts the existing CLI:

```
leo-backend serve --host 127.0.0.1 --port <port>
```

`LEO_API_TOKEN` and `LEO_HOME` are read by the same code as
`python -m leo.interfaces.cli serve`; the bundle adds no environment handling.

## Build

Prerequisites: Python 3.12, Node 24, and a built renderer.

```bash
# Renderer first: index.html references assets/app/main.js and styles.css.
cd leo/interfaces/desktop && npm ci && npm run build && cd -

# Backend build environment (any 3.12 venv works).
uv venv packaging/backend/.venv --python 3.12
uv pip install --python packaging/backend/.venv/bin/python -e . \
    -r packaging/backend/requirements-build.txt

python packaging/backend/build.py            # writes desktop/resources/backend/
python packaging/backend/smoke.py            # end-to-end proof of the bundle
```

`build.py --build-renderer` runs the npm build itself; `--clean` clears the
PyInstaller cache. On Windows the venv interpreter is
`packaging/backend/.venv/Scripts/python.exe`.

Pinned versions: `pyinstaller==6.22.3` (see `requirements-build.txt`), Python
3.12, Node 24. Runtime dependency versions come from the project's `uv.lock`.

## Payload inventory

- The complete `leo` package (all modules, including dynamically discovered
  toolsets, channel adapters and agent specs via `collect_submodules`).
- All non-Python data files inside `leo/`: dashboard static files, renderer
  `index.html` + built `assets/app/*`, prompt/markdown data, WhatsApp bridge JS.
  Renderer TS sources, `node_modules`, source maps and `__pycache__` are excluded.
- `codex_cli_bin` when the platform wheel is installed (binary shipped inside
  the wheel; collected with `collect_all`).
- CPython runtime, native shared libraries and third-party packages (FastAPI,
  uvicorn, pydantic, cryptography, ...) as resolved by PyInstaller.
- `uvicorn` protocol/lifespan modules that are imported dynamically, plus
  `leo.interfaces.api` for uvicorn's `leo.interfaces.api:api` import string.

## Smoke test

`smoke.py` (stdlib only, committed) launches the frozen executable and asserts:

1. start from an arbitrary cwd containing spaces and Unicode,
2. `LEO_HOME` (spaces + Unicode) and `LEO_API_TOKEN` are honoured,
3. `GET /health` returns 200,
4. `GET /desktop` returns 200 and `main.js`/`styles.css` referenced by the HTML
   are reachable,
5. SQLite (`leo.db`, valid header, tables) is created under `LEO_HOME`,
6. one chat turn through `POST /chat` answers with the offline mock provider
   (`LEO_ALLOW_MOCK_FALLBACK=true`, provider env vars stripped) - no live
   provider is contacted.

## CI

`.github/workflows/desktop-backend.yml` builds the renderer, builds the backend
and runs the smoke test on `windows-latest` (x64) and `macos-15` (arm64), and
uploads the backend/smoke logs as an artifact. macOS x64 is proven locally on the
owner's Intel Mac.

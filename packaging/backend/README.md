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

# Backend build environment: runtime versions from the lockfile, plus the
# pinned PyInstaller build tool.
uv sync --frozen --python 3.12
uv pip install --python .venv -r packaging/backend/requirements-build.txt

python packaging/backend/build.py            # writes desktop/resources/backend/
python packaging/backend/smoke.py            # end-to-end proof of the bundle
```

`build.py --build-renderer` runs the npm build itself (Windows-safe: it runs
npm's JS entry point with Node rather than the `.cmd` shim); `--clean` clears
the PyInstaller cache. On Windows the venv interpreter is
`.venv/Scripts/python.exe`.

Pinned versions: `pyinstaller==6.22.3` (see `requirements-build.txt`), Python
3.12, Node 24. Runtime dependency versions come from `uv.lock` (`uv sync
--frozen`), so CI and local builds bundle the same set.

## Payload inventory

- The complete `leo` package (all modules, including dynamically discovered
  toolsets, channel adapters and agent specs via `collect_submodules`).
- Package data inside `leo/`: dashboard static files, prompt/markdown data,
  WhatsApp bridge JS. Renderer data is limited to `index.html` and
  `assets/app/*` (`main.js`, `styles.css`); renderer `build.mjs`, `test/*.mjs`,
  TS sources, `package.json`, `node_modules`, source maps and `__pycache__` are
  excluded so the Electron shell's test discovery cannot pick them up.
- `codex_cli_bin` when the platform wheel is installed (binary shipped inside
  the wheel; collected with `collect_all`).
- CPython runtime, native shared libraries and third-party packages (FastAPI,
  uvicorn, pydantic, cryptography, ...) as resolved by PyInstaller.
- On macOS, the OpenSSL dylibs that `cryptography`'s `_rust` extension was
  linked against (see below), pinned over any same-named library from the
  Python runtime.
- `uvicorn` protocol/lifespan modules that are imported dynamically, plus
  `leo.interfaces.api` for uvicorn's `leo.interfaces.api:api` import string.
- Licence material at `_internal/`: `LICENSE`, `NOTICE`,
  `THIRD_PARTY_NOTICES.md` (repo notices) and `THIRD_PARTY_NOTICES.generated.txt`
  (name/version/license/URL for every bundled distribution, generated at build
  time from the build environment by `leo_backend_notices.py`).

### macOS x64 and OpenSSL

cryptography 51 publishes no macOS x86_64 wheel, so Intel Macs build it from
the sdist against the host OpenSSL. The frozen app then contains several
`libssl.3.dylib` candidates with the same basename (the one cryptography linked
to and the CPython runtime's own) and PyInstaller keeps only one. On
`macos-15-intel` the loser broke `_rust.abi3.so` with
`Symbol not found: _SSL_get0_group_name`. The spec now replaces those entries
with the exact dylibs named by the extension's `otool -L` load commands and
fails the build if they do not export all `_SSL_*`/`_OPENSSL_*` symbols the
extension needs.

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
and runs the smoke test on `windows-latest` (x64), `macos-15` (arm64) and
`macos-15-intel` (x64), and uploads the backend/smoke logs as an artifact. It is
path-filtered (packaging, renderer, `pyproject.toml`, `uv.lock`, the workflow)
and runs on PRs to main plus pushes to main, so a head is built once, not twice.

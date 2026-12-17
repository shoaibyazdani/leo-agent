# LEO desktop release engineering

First release ships three installers from one commit:

| Target | Artifact | Runner |
|---|---|---|
| Windows x64 | `LEO-Agent-<version>-win-x64-setup.exe` (NSIS) | `windows-latest` |
| macOS Apple Silicon | `LEO-Agent-<version>-mac-arm64.dmg` | `macos-15` (arm64) |
| macOS Intel | `LEO-Agent-<version>-mac-x64.dmg` | `macos-15-intel` (x64) |

Later targets (Windows ARM64, macOS Intel once native coverage lapses, ZIP,
portable EXE) stay out of the first release and are enabled only after the
same gates pass.

## Component contracts

- **Backend bundle** (`packaging/backend/`, issue #324): `build.py` writes the
  one-folder payload to `desktop/resources/backend/leo-backend/` with the
  renderer inside it; `smoke.py --exe <exe>` proves `/health`, `/desktop`,
  SQLite init, and a mock chat on a fresh `LEO_HOME`.
- **Managed launch** (`desktop/`, issue #325): packaged mode starts
  `<resources>/backend/leo-backend/leo-backend[.exe]` with a per-launch
  `LEO_API_TOKEN`; `LEO_HOME` lives under Electron `userData` and survives
  upgrades.
- **Renderer build** (`leo/interfaces/desktop/`, issue #326): produces
  `index.html` + `assets/app/{main.js,main.js.map,styles.css}`, which the backend
  bundle must include.
- **Installer pipeline** (this directory, issue #327): stages both, builds
  NSIS/DMG, verifies and reports.

## Local commands

```bash
# renderer
cd leo/interfaces/desktop && npm ci && npm run build

# backend (after #324)
uv venv --python 3.12
uv pip install -e . -r packaging/backend/requirements-build.txt
uv run python packaging/backend/build.py
uv run python packaging/backend/smoke.py --exe desktop/resources/backend/leo-backend/leo-backend

# installer
cd desktop && npm ci
npx electron-builder --mac dmg --x64 --publish never   # Intel Mac (this machine)
node ../scripts/desktop-release/verify.mjs --platform mac --arch x64
```

## User data locations

- Electron profile: `app.getPath('userData')` = `~/Library/Application Support/leo-desktop` (macOS),
  `%APPDATA%\leo-desktop` (Windows) - derived from the package name `leo-desktop`, not productName.
- LEO home (database, logs, update receipts): `LEO_HOME`, set by the shell to
  `<userData>/leo-home`. Default outside the desktop app is `~/.config/leo`.
- Installers never write into the install tree during normal use. Uninstall
  preserves user data (`deleteAppDataOnUninstall: false`); data removal is an
  explicit user action.

## Signing prerequisites (owner action)

- Apple: Developer ID Application certificate in the login keychain plus
  notarization credentials (`notarytool` keychain profile or App Store Connect
  API key). Hardened runtime entitlements: `desktop/build/entitlements.mac.plist`.
- Windows: an Authenticode code-signing certificate (OV/EV) and timestamping.
- The `signing` job is gated on the protected `release-signing` environment and
  is a placeholder until credentials exist. PR artifacts are unsigned and
  marked private.

## Clean-machine QA checklist (issue for the QA lane)

1. Install from the artifact on a machine with no Python, Node, Git, or checkout.
2. Offline first launch: window opens, backend ready, onboarding shown.
3. Mock/local chat turn streams and stops; settings persist across restart.
4. Second launch reuses data; port collision and forced backend exit behave.
5. Upgrade over the previous installer preserves data, settings, workspace.
6. Uninstall (Windows) / app removal (macOS) preserves data; reinstall recovers.
7. Rollback: keep the previous installer + database backup; verify recovery.
8. No orphan `leo-backend` process after quit.

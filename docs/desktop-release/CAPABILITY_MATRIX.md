# Desktop capability matrix and functional-beta baseline

Release: LEO Agent 0.1.0 desktop installer (issue #350, release gate G3).
CI results: Desktop QA run 49893172517 on head `5b5a6c7` - all three targets green
(windows-x64, macos-arm64, macos-x64), functional 16/16 and installed-app 12/12 each.
Targets: **Windows x64** (NSIS), **macOS arm64** (DMG), **macOS x64** (DMG).

This document records what the installed desktop package can actually do on
each target, what is optional/external, and the measured baselines. Claims are
backed by two committed QA scripts that run against the real installed
artifacts - never against the source checkout:

| Script | What it drives | Checks |
|---|---|---|
| `scripts/desktop-release/qa_backend.py` | the frozen backend executable inside the installed app | 16 |
| `scripts/desktop-release/qa_installed.py` | the installed LEO Agent app (Electron + managed backend), plus `qa_backend.py` against its bundled backend | 12 (+16) |

Both are stdlib-only and are run by `.github/workflows/desktop-qa.yml` on fresh
GitHub-hosted runners (`windows-latest`, `macos-15`, `macos-15-intel`), on
separate VMs from the installer build jobs.

## Core desktop capabilities

Every cell is exercised by the automated QA listed above. `PASS` means the
check ran green on that target; the platform column records where.

| Capability | macOS arm64 | macOS x64 | Windows x64 |
|---|---|---|---|
| Offline first launch (no provider, no network) | PASS | PASS | PASS |
| Provider onboarding state is honest (`/status`, setup page) | PASS | PASS | PASS |
| Streaming chat (`/chat/stream`) | PASS | PASS | PASS |
| Stop / cancel (`/conversations/{id}/stop`, `/runs/{id}/cancel`) | PASS | PASS | PASS |
| Settings persistence across restart (`/models/default`) | PASS | PASS | PASS |
| Memory write + search (and after restart) | PASS | PASS | PASS |
| Synthetic approval flow (409 -> pending -> resolve -> run) | PASS | PASS | PASS |
| Backup + restore (integrity, row counts) | PASS | PASS | PASS |
| Installed app launches, bundled backend healthy on loopback | PASS | PASS | PASS |
| `/desktop` and `/status` are 401 without the bearer token | PASS | PASS | PASS |
| Pid file records the live backend | PASS | PASS | PASS |
| Clean quit: backend stopped, pid file removed, no orphan | PASS | PASS | PASS |
| Second launch reuses the existing data | PASS | PASS | PASS |

CI evidence: run 49893172517, one fresh runner per target, artifacts built
natively on the runner (no successful sibling release run existed yet at
download time). Local macOS x64 additionally passed on the Intel Mac
(macOS 26.7.3, artifact from Desktop release run 49804956808).

## Optional and external components

"Bundled" = shipped inside the installer payload. "User-configured" = the
capability exists but needs the user's own setup. "Later release" = not part of
this desktop release.

| Component | What ships | Status | Redistribution / target notes | Action / setup state |
|---|---|---|---|---|
| Codex CLI (`openai-codex-cli-bin` 0.177.3) | `codex_cli_bin/` binary inside the backend payload where the platform wheel exists | **Bundled**, credentials user-configured | Apache-2.0; permissive redistribution. Wheel markers cover macOS x64/arm64 and Windows x64. | User signs in with their own ChatGPT account (device flow) before use. |
| Model providers (OpenCode Go, OpenAI-compatible, Anthropic-compatible, ...) | nothing - no keys, endpoints or models | **User-configured** | LEO never ships credentials. | User adds a provider key/endpoint; until then `/status` reports the honest blocked state (verified). |
| Playwright browser binaries | nothing - `playwright` is an optional extra, browsers are downloaded | **User-configured**, later release for desktop | Playwright code Apache-2.0; browser binaries carry their own upstream licences and are **not redistributed** by LEO. | User installs Playwright and runs `playwright install`. |
| WhatsApp helper (`leo/integrations/whatsapp_bridge`) | bridge JS as package data; Node runtime and Baileys dependencies are not bundled | **User-configured**, later release | Dependencies are fetched by the user from npm; LEO does not redistribute them in the installer. | User needs Node + `npm install` in the bridge dir and a WhatsApp device link (QR). |
| Host-command integrations (shell tool) | the shell tool itself | **Bundled**, host tools user-configured | LEO ships no third-party executables; commands come from the user's machine. | High-risk commands are approval-gated; smart/manual policy is configurable. |
| Bundled fonts (IBM Plex, Space Grotesk) | TTF files in the dashboard static assets | **Bundled** | SIL Open Font License 1.1; licence texts ship at `leo/interfaces/static/fonts/OFL-*.txt`. | None. |
| Electron / Chromium runtime | full runtime in the installer | **Bundled** | MIT/BSD; `LICENSE.electron.txt` and `LICENSES.chromium.html` ship inside the app. | None. |

## Baselines (real runs)

Measured by `qa_installed.py` on the real package; idle means "health green +
2 s settle". Runner VMs vary, treat these as ranges, not guarantees.

| Metric | macOS arm64 | macOS x64 | Windows x64 |
|---|---|---|---|
| Installer artifact | **296.4 MiB** (310,774,283 B) | **312.3 MiB** (327,449,339 B) | **272.6 MiB** (285,821,005 B) |
| Installed app (copied) | **921.8 MiB** | **965.7 MiB** | **942.9 MiB** |
| LEO_HOME after first launch | **10.9 MiB** (DB 640 KiB) | **5.5 MiB** (DB 640 KiB) | **8.4 MiB** (DB 640 KiB) |
| Startup (launch -> backend healthy) | **4.42 s** | **7.29 s** (2.76 s on the owner's Mac) | **6.26 s** |
| Idle backend RSS | **99.4 MiB** | **89.5 MiB** | **105.2 MiB** |
| Idle Electron process-tree RSS | **480.4 MiB** | **429.5 MiB** | **458.8 MiB** |

All values are from Desktop QA run 49893172517 (one fresh runner per target). The
installed app is much larger than the installer because the installer is
compressed and the copy is not.

## Minimum OS and runner evidence

| Target | Minimum OS | Confirmed on |
|---|---|---|
| macOS (both arches) | **macOS 13.0** (`LSMinimumSystemVersion` in the packaged `Info.plist`; Electron's own floor) | `macos-15` (macOS 15.8.3, arm64), `macos-15-intel` (macOS 15, x64), and the owner's Intel Mac (macOS 26.7.3) |
| Windows x64 | **Windows 10 x64 or newer** (Electron requirement) | `windows-latest` = Windows Server 2025 runner image |

The Windows runner is a Server image, not a desktop Windows 11 install; NSIS
is exercised as a per-user install (`perMachine: false`), which is the same
installer mode a standard user gets.

## Remaining gaps (need physical machines / humans)

- **Physical hardware**: no Windows x64 machine or Apple Silicon Mac is attached.
  All three targets run on GitHub runner VMs; a physical-machine pass is still
  required before a public release.
- **Standard user**: runner users are administrators. Silent NSIS install and
  DMG copy as a non-admin user still need confirmation.
- **Signing / notarization**: artifacts are unsigned. Gatekeeper/quarantine and
  SmartScreen behaviour is untested until the signing lane runs.
- **Windows ARM64** is not a target of this release.
- **Optional components**: Codex login, Playwright browsers, WhatsApp device
  linking and speech features are not exercised by this QA.
- Baselines move with runner hardware and macOS/Windows image updates.

## Reported defects

- `desktop/main.js` documents the installed data path as
  `~/Library/Application Support/LEO Agent/leo-home` (and `%APPDATA%\LEO Agent`),
  but the packaged app actually uses **`leo-desktop`** as Electron's app name:
  `~/Library/Application Support/leo-desktop/leo-home`. QA derives the path from
  the running process instead of trusting the comment. Documentation mismatch
  only - reported to the lead, not fixed here (the desktop shell is another
  lane).

## Reproduce

```bash
# functional QA against an installed backend executable
python scripts/desktop-release/qa_backend.py --exe "/Applications/LEO Agent.app/Contents/Resources/backend/leo-backend/leo-backend"

# installed-app QA (DMG or NSIS setup.exe), including the functional suite
python scripts/desktop-release/qa_installed.py --artifact LEO-Agent-0.1.0-mac-x64.dmg --with-functional-qa

# focused tests for the QA scripts
pytest tests/test_desktop_release_qa.py
```

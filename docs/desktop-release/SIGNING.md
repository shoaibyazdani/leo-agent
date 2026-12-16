# Signing, notarization and signed release operations

The signed release lane is `.github/workflows/desktop-signed-release.yml`. It
builds the first-release matrix natively from one commit, signs and notarizes
the three artifacts, verifies the exact files that will ship, and opens a
**draft** GitHub release. Public publication is always a manual owner action on
that draft.

Unsigned PR builds in `.github/workflows/desktop-release.yml` stay credential
free and clearly private.

## Owner-provided credentials

Create two protected GitHub environments (Settings → Environments):

| Environment | Used by | Suggested protection |
|---|---|---|
| `release-signing` | Credential gate and all three build jobs that access signing/notarization secrets | Required reviewers (repository owner), deployment branches/tags allowed: `main` **and** tags `v*` (so both the manual `workflow_dispatch` path from `main` and tag pushes work) |
| `release-draft` | Draft release assembly job (no signing secrets; needs `contents: write` only via workflow permissions) | Required reviewers (repository owner), deployment branches/tags allowed: `main` and tags `v*` |

Add these **environment secrets** under Settings → Environments →
`release-signing` (not repository secrets, so only the protected signing jobs
can read them; never commit them and never put them in PRs):

### Apple (macOS Developer ID + notarization)

- `MAC_CSC_LINK` — base64 of a `.p12` containing the **Developer ID
  Application** certificate and its private key (Keychain Access → export
  certificate + key as `.p12`):
  `base64 -i DeveloperIDApplication.p12 | pbcopy`
- `MAC_CSC_KEY_PASSWORD` — password for that `.p12`.
- `MAC_SIGNING_IDENTITY` — exact common name passed to electron-builder
  `CSC_NAME` and verified against the signature, e.g.
  `Developer ID Application: Your Name (TEAMID)`.
- `APPLE_ID` — Apple account email for notarization.
- `APPLE_APP_SPECIFIC_PASSWORD` — app-specific password for that Apple ID
  (appleid.apple.com → Sign-In and Security → App-Specific Passwords).
- `APPLE_TEAM_ID` — 10-character Apple Developer team ID.

The workflow writes the `.p12` to a runner-temporary file with mode 600,
electron-builder creates a temporary keychain for it, and the file is removed
with an `always()` step. Building the `.app` uses hardened runtime with
`desktop/build/entitlements.mac.plist`; electron-builder submits the app to
Apple notarization and staples it (`@electron/notarize`), then
`scripts/desktop-release/notarize-mac.sh` submits the `.dmg` itself with
`notarytool submit --wait`, checks `Accepted`, and staples/validates the DMG.

### Windows (Authenticode)

- `WINDOWS_CSC_LINK` — base64 of the `.pfx` Authenticode code-signing
  certificate and private key:
  `[Convert]::ToBase64String([IO.File]::ReadAllBytes('leo-codesign.pfx'))`
- `WINDOWS_CSC_KEY_PASSWORD` — password for that `.pfx`.
- `WINDOWS_PUBLISHER_NAME` — a substring of the certificate subject expected in
  every signature, e.g. the legal organization name or full CN.

The workflow decodes the `.pfx` to a runner-temporary file (removed with an
`always()` step). `scripts/desktop-release/sign-windows-payload.ps1` signs the
bundled `desktop/resources/backend/leo-backend/leo-backend.exe` with
`signtool` and an RFC 3161 timestamp (`http://timestamp.digicert.com` by
default, override with the repository variable `WINDOWS_TIMESTAMP_URL`).
Electron-builder signs the Electron app executable, the NSIS uninstaller and
the NSIS installer with the same `WIN_CSC_LINK` / `WIN_CSC_KEY_PASSWORD`.
`verify-signatures.mjs` then checks Authenticode status `Valid`, signature type
`Authenticode`, a timestamp certificate, and the expected publisher on the
installer, `win-unpacked/LEO Agent.exe`, the backend executable, and — after a
silent install into a temporary directory — the installed app, backend and
uninstaller.

## Running the lane

1. Bump the version consistently in `desktop/package.json` and
   `pyproject.toml` and merge to `main` (the preflight job fails on mismatch).
2. Either push a tag `v<version>` or run the **Signed desktop release**
   workflow manually with `version=<version>`. Protected environment approval
   gates each signing job.
3. The workflow:
   - builds the renderer, frozen backend and installers natively on
     `windows-latest`, `macos-15` (arm64), `macos-15-intel` (x64);
   - signs and notarizes, then runs `scripts/desktop-release/verify.mjs` and
     `scripts/desktop-release/verify-signatures.mjs` on each artifact;
   - uploads signed artifacts plus `report-*.{md,json}` and
     `signatures-*.{md,json}`;
   - downloads those exact files in `draft-release`, rejects any hash/size
     mismatch against the reports, and emits `SHA256SUMS`, `inventory.json`,
     `release-notes.md`, `LICENSE`, `NOTICE`, `THIRD_PARTY_NOTICES.md`;
   - creates a **draft** GitHub release `v<version>` at the build commit.
4. The owner reviews the draft (signed installer EXE + notarized DMGs, checksums,
   clean-machine evidence) and publishes manually. The workflow never
   publishes a release and refuses to overwrite an existing one.

If any signing secret is missing, the `signing-gate` job (in the protected
`release-signing` environment) logs a clear notice listing the missing secret
names and sets `configured=false`; all signed build jobs and the draft release
job are then skipped cleanly, no artifacts are produced, and nothing is
published. It never builds or publishes unsigned output in this workflow.

## Rollback and recovery

- **Bad or incomplete draft release:** the workflow only creates a GitHub
  *draft*, so nothing is public. Delete the draft on GitHub, fix the code or
  bump the version consistently in `desktop/package.json` and
  `pyproject.toml`, merge, and re-run the signed workflow. Delete the draft
  rather than editing assets by hand so `SHA256SUMS`, `inventory.json`, the
  verification reports and the artifacts stay from one commit.
- **Wrong, expired or compromised signing certificate:** immediately revoke it
  at the issuer (Apple Developer account / Windows certificate authority or
  HSM provider), replace the affected environment secret(s) in
  `release-signing` (`MAC_CSC_LINK`/`MAC_CSC_KEY_PASSWORD` or
  `WINDOWS_CSC_LINK`/`WINDOWS_CSC_KEY_PASSWORD`), delete any draft built with
  the bad identity, and rebuild from the same commit. Never reuse a compromised
  `.p12`/`.pfx`; notify the owner so previously published artifacts can be
  withdrawn. Verification fails on any signer mismatch before a draft is
  opened.
- **Defective published release:** edit the GitHub release to mark it
  pre-release or delete its assets, preserve the previous signed installers,
  and publish a fixed version; do not reuse or move an existing version tag.
  Users recover by installing the previous signed installer (upgrade keeps
  `leo-home` data untouched) and, for database problems, restoring the
  pre-import or pre-upgrade backup into `leo-home/data/leo.db` with the app
  closed as documented in `docs/desktop-release/MIGRATION.md` and
  `docs/desktop-release/README.md`.

## Verification behavior without credentials

- `verify-signatures.mjs` requires `--platform`, `--artifact`, `--publisher`
  and `--name`, writes `signatures-<name>.{json,md}` into `--report-dir`, and
  exits non-zero on any failed check. macOS checks
  `codesign --verify --deep --strict`, Developer ID Application authority,
  hardened runtime flag, TeamIdentifier, `spctl --assess` for the app and DMG,
  `xcrun stapler validate` for the app and DMG, and the nested backend
  executable signature. Windows checks `Get-AuthenticodeSignature` on the
  installer, unpacked/installed app, backend executable and uninstaller.
- Unit tests in `tests/test_desktop_signing.py` exercise the pure verification
  logic with fixtures (ad-hoc signature, missing runtime, wrong team, wrong
  publisher, invalid Authenticode status, missing timestamp, mismatched report
  hashes, Windows target list without an uninstaller in `win-unpacked`) and the
  release assembly failure paths, without needing certificates.
- The unsigned PR workflow remains the way to produce private test artifacts
  before credentials exist.

## Signing account owner decisions still open

None of the required signing credentials are present on the release machine
used for the private builds. Before a public release the owner must purchase or
provide the Apple Developer Program membership (Developer ID Application
certificate + notarization credentials) and the Windows Authenticode
code-signing certificate, then configure the environments and secrets above.
Real SmartScreen reputation prompts on early Windows downloads and Gatekeeper
behavior on a normally downloaded (quarantined) DMG on both Mac architectures
still need clean-machine confirmation from the owner.

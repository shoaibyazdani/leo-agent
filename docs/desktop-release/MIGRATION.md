# Migrating an existing LEO install into the desktop app

The desktop app keeps its data in `LEO_HOME` under Electron's `userData`
directory. An older LEO install (a checkout, the CLI, or an earlier desktop
build) may keep its database somewhere else. The import flow copies that
database into the desktop home **explicitly** - it never migrates silently.

## Where data lives

| Path | Contents |
|---|---|
| `~/Library/Application Support/leo-desktop/leo-home/data/leo.db` | macOS database |
| `%APPDATA%\leo-desktop\leo-home\data\leo.db` | Windows database |
| `<LEO_HOME>/data/`, `logs/`, `workspaces/`, `exports/`, `media/outbound/` | other managed data |
| `<LEO_HOME>/backups/<timestamp>/` | verified pre-import backups |
| `<LEO_HOME>/desktop-backend.json` | pid file of the running backend |

`LEO_HOME` can be overridden by an environment variable for development.

## Import from the app

1. Open the app and choose **LEO Agent → Import Existing LEO Data…**.
2. Pick the old folder. Any of these layouts is detected:
   - a LEO home: `<folder>/data/leo.db`
   - a checkout: `<folder>/.leo/data/leo.db`
   - a folder that directly contains `leo.db`
3. The confirmation dialog shows the exact source and destination.
   **Cancel is the default**; nothing happens until you choose
   *Import and Restart LEO*.
4. The backend is stopped, the database is imported, and the backend is
   restarted. The result dialog names the backup directory.

### What the import does

- Stops the managed backend first and refuses if it cannot be stopped safely.
- Rejects a source that fails `PRAGMA integrity_check` or
  `PRAGMA foreign_key_check`, or that is the database already in use.
- Backs up the current database with `VACUUM INTO` into
  `<LEO_HOME>/backups/<timestamp>/`, verifies the copy (integrity, foreign
  keys, sha256), and writes `manifest.json`. If that fails, current data is
  untouched.
- Copies the source with `VACUUM INTO` to a temp file inside `data/`, verifies
  integrity, foreign keys and identical per-table row counts, then atomically
  renames it over `leo.db` and removes stale `-wal`/`-shm` files.

### What it does not import

Provider credentials, API keys, sign-in state and config files are never
copied or logged. Sign in again from Settings after importing. Only the SQLite
database is imported; if you also need workspaces or exports, copy those
directories into `LEO_HOME` yourself.

## Recovery: restore a backup

The backup directory contains `leo.db` and `manifest.json` (sha256, size,
integrity result, per-table row counts). Restore is the reverse of the import:
quit the app, replace the database, relaunch.

### macOS

```bash
LEO_HOME="$HOME/Library/Application Support/leo-desktop/leo-home"
ls "$LEO_HOME/backups"                       # pick a timestamp
BACKUP="$LEO_HOME/backups/2026-01-02T03-04-05-678Z"
shasum -a 256 "$BACKUP/leo.db"               # must match manifest.json "sha256"
rm -f "$LEO_HOME/data/leo.db-wal" "$LEO_HOME/data/leo.db-shm"
cp "$BACKUP/leo.db" "$LEO_HOME/data/leo.db"
chmod 600 "$LEO_HOME/data/leo.db"
```

### Windows (PowerShell)

```powershell
$LeoHome = Join-Path $env:APPDATA 'leo-desktop\leo-home'
Get-ChildItem "$LeoHome\backups"             # pick a timestamp
$Backup = Join-Path $LeoHome 'backups\2026-01-02T03-04-05-678Z'
Get-FileHash "$Backup\leo.db" -Algorithm SHA256   # must match manifest.json
Remove-Item "$LeoHome\data\leo.db-wal", "$LeoHome\data\leo.db-shm" -ErrorAction SilentlyContinue
Copy-Item "$Backup\leo.db" "$LeoHome\data\leo.db" -Force
```

Relaunch the app. The shell/backend also exposes the same operation as
`restoreBackup()` in `desktop/lib/home-import.js`, which additionally refuses a
backup whose checksum no longer matches its manifest - prefer the app or that
function when possible.

## Safety notes

- Quit LEO before restoring by hand; a running backend may hold the database.
- Never restore a backup whose sha256 does not match `manifest.json`.
- The backup is a complete copy; it is safe to move it somewhere else (external
  disk) before an uninstall. Uninstalling the app does not remove `LEO_HOME`.

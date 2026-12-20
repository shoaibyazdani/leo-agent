# Updating LEO

This is the operator guide for updating a LEO installation and recovering from
one that went wrong. It describes what this checkout actually does today and
marks the update-platform pieces that are still future work. When in doubt,
prefer the update method that matches how LEO was installed.

## Know how LEO was installed

`leo/update/install_source.py` classifies the running install and returns the
exact update instruction. Its hints are:

| Install | Detected from | Update with | Can `/update` do it? |
| --- | --- | --- | --- |
| git checkout | `.git` at the install root | `/update apply` | yes |
| pip / venv | package under `site-packages` or `dist-packages` | `python -m pip install -U leo-agent-os` | no |
| uv tool | package under `~/.local/share/uv/tools/<name>` (or `UV_TOOL_DIR`) | `uv tool upgrade leo-agent-os` | no |
| Homebrew | package under a Homebrew prefix `Cellar`/`opt` | `brew upgrade leo` | no |
| standalone | frozen bundle, or an app dir with `pyproject.toml` / `.venv` | install a new official LEO release from the [releases page](https://github.com/shoaibyazdani/leo-agent/releases/latest) | no |
| unknown | none of the above | `install.sh` / `install.ps1` reinstall | no |

Only a git checkout is self-updating: the running process may rewrite that
tree. Package-manager installs belong to their manager, and detection never
claims otherwise (`can_self_update` is true for git alone).

The normal `install.sh` / `install.ps1` install is a checkout or source archive
under `~/.local/share/leo-agent` with a private `.venv`. If it was cloned, it is
a git install; if it came from the archive (no `.git`), it is standalone and you
update by re-running the installer.

## WebUI and desktop

Open **Updates** in the top bar to check the configured channel. Both interfaces
share a check while open, with a 24-hour default interval. Set
`LEO_UPDATES_AUTO_CHECK=false` to turn off background fetches or set
`LEO_UPDATES_CHECK_INTERVAL_HOURS` to a value from 1 through 168.
An **Update available** badge appears for a newer fast-forward target.

Review the incoming commits and save active work before selecting **Install update**.
If policy requests approval, choose **Approve and install** or **Deny**.
LEO rechecks the commit before installation. **Last update** shows the latest
receipt, including verification or rollback. The desktop app can restart its
own backend. Externally managed services may need a manual restart.
A checkout with an existing desktop build needs npm to rebuild changed renderer
sources.

### Browser dashboard on a Git install

The authenticated dashboard checks for updates when opened and periodically in an active tab, subject to the host's auto-check settings and cache. Checking a remote branch fetches Git objects on the LEO host; it does not replace the checkout or restart the service. An available Git update is marked **Update ready** in the browser.

Choose **Restart to update** and complete the existing update approval if prompted. The server's guarded updater still checks the exact commit and handles the lock, snapshot, dependency checks and rollback. If the host cannot restart itself, the dashboard tells you to restart the service manually. After a verified restart, **Reload updated page** switches the tab to the new web UI. If verification is still pending, use **Last update** in the same tab to check for that restart’s result. Packages, containers, and managed deployments still need their own update mechanism; the browser never downloads or runs a desktop installer automatically.

### Packaged desktop app

A packaged LEO Desktop install (frozen backend running inside the Electron
shell) does not update itself from git. Its Updates dialog shows the installed
version - the Electron shell version when the shell reports it, otherwise the
backend `/health` version - and explains that LEO Desktop is updated by
installing a new official release. A **Download latest release** action opens
https://github.com/shoaibyazdani/leo-agent/releases/latest in the system
browser. No git **Install update** action is offered.

To update, download the latest official installer for your platform, quit LEO
Desktop, and run the installer. Your data under `LEO_HOME` is kept in place.
Manual replacement remains available. Desktop releases that include the updater
can stage newer official installers; see [Packaged desktop updates](#packaged-desktop-updates).

A git checkout keeps the checkout flow above even when it runs inside the
desktop app.

In the TUI, Telegram and other connected slash-command channels, send
`/update` to check, `/update apply` to install and `/update status` to
inspect the last attempt. The interactive TUI asks first: `/update` and
`/update apply` open a confirmation card (Update Now / Cancel), while
`check`, `status`, `history` and `channel` stay read-only and run immediately
(`rollback` also runs immediately - it has its own `yes` confirmation).
Follow any approval prompt and retry with the provided approval ID.

## The update pipeline

LEO checks the configured channel, requires a conflict-free checkout and a
fast-forward, takes a database snapshot and records an update receipt. After
moving the code it refreshes dependencies as needed. On supported systemd
installations, a detached supervisor verifies the restart and can roll back a
failed update.

### Local changes and untracked files

Tracked modifications are real local work and are parked automatically: the
update stashes them in a named git stash (`leo-update-autostash-<timestamp>`)
and restores them after the fast-forward; `--no-stash` refuses instead.
Untracked files never block unless an incoming tracked file would take the same
path; those are named in the refusal, and the update moves them to
`<LEO_HOME>/update-parked/<timestamp>/` instead - nothing is deleted. If the
stash cannot be restored cleanly, the update stops before restarting LEO and
the receipt names the stash.

A checkout on a feature branch is switched to `main` before the update when the
target is `origin/main` - fast-forwarding the feature branch onto main's merge
commit would abandon its history. The switch happens inside the already
approved update and is recorded in the receipt (`switched_from`); the branch
itself is untouched. `--switch-main` performs the same switch explicitly
before the guard runs. If git refuses the switch because local work is in the
way, LEO parks that work first (tracked changes in the stash, colliding
untracked paths in the park directory) and retries the switch; `--no-stash`
keeps the strict refusal with git's reason. A detached HEAD is switched back to
`main` the same way.

The restart is a detached child: it sleeps (`LEO_RESTART_DELAY_SECONDS`,
default 3) so the reply is delivered first, then restarts whatever supervises
this checkout. On Linux that is `systemctl restart` on the selected units; on
macOS it is `launchctl kickstart -k` of the LaunchAgent; in the desktop app on
Windows it asks the desktop shell to restart its managed backend. Unit
selection is `LEO_SERVICE_UNITS` > `LEO_SERVICE_UNIT` > auto-detected active
`leo*` units > the platform's default. Without a supervisor the reply says
"Send /restart to load the new code" - and `/restart` says the same, so a
standalone console install must be stopped and started by hand.

### Channels

`stable` follows `origin/main`. `dev` follows the checked-out branch.
`extended` selects the newest locally available stable release tag. Use
`/update channel` to inspect the active channel.

## Is it safe while LEO is serving?

- `/update` (check only) is safe at any time: it fetches and reads git state.
- `/update apply` is delivery-safe but not zero-downtime. The reply is sent
  before the restart, and queued outbound work lives in SQLite, so it survives
  the process. A turn that is in flight when systemd sends `SIGTERM` is not
  guaranteed to finish: LEO cancels background loops and drains what it can,
  then `TimeoutStopSec=30` in `deploy/leo-agent@.service` allows 30 seconds
  before `SIGKILL`. Long model turns can be cut.
- Prefer applying while idle. Do not run `install.sh`, `uv pip install`, or a
  manual `git pull`/`merge` in the same checkout at the same time.
- Several processes may share one checkout (gateway, API, brain). The restart
  targets every detected unit for the checkout, but there is a short window
  where some processes run old code and some run new code.
- Code rollback does not undo database migrations. Back up the database before
  an update if you may roll back: `leo backup` is safe while LEO runs and writes
  `<db_dir>/backups/<utc>.db`.

## Receipts and snapshots

Use `/update history` to list attempts and `/update status` for details.
Receipts are stored under `LEO_HOME/update-receipts`. The snapshot path is
recorded in the receipt. Use `/update rollback yes` to explicitly roll back
a successful update. Check for dependency and database changes before restarting.

## Rolling back

From the checkout, with the pre-update commit recorded:

```sh
git rev-parse HEAD            # before updating - write this down
# ... update ...
git reset --hard <pre>        # roll the code back
uv pip install --python .venv/bin/python -e .   # only if dependencies changed
systemctl restart leo-agent@$USER.service       # or the units you run
```

If the tree is too broken to build, re-run the installer (`sh install.sh`,
or `LEO_SKIP_ONBOARD=1 sh install.sh` to skip the wizard) over the checkout;
it creates/updates `.venv` and reinstalls LEO. Restore the database separately
if the rollback crosses a migration: stop LEO, `leo restore <file>`, start it.

For non-git installs, roll back with the package manager (install the previous
version), or re-run the installer from the previous checkout.

## Windows / PowerShell

`install.ps1` installs into `$env:USERPROFILE\.local\share\leo-agent` with
`.venv\Scripts\python.exe` and a `leo.cmd` launcher.

- There is no systemd on Windows. In the desktop app, `/restart` and
  `/update apply` work: the backend asks the desktop shell (which supervises
  it) to restart the backend. A bare `leo serve` started from PowerShell has
  no supervisor, so stop it, update, then start it again.
- The dependency installer uses `.venv\Scripts\python.exe`. If you need to
  reinstall manually, use the following recovery steps.

  ```powershell
  cd $env:USERPROFILE\.local\share\leo-agent
  git rev-parse HEAD                      # record for rollback
  git merge --ff-only origin/<branch>     # or: git reset --hard <pre> to roll back
  powershell -ExecutionPolicy Bypass -File install.ps1 -SkipOnboard
  # start LEO again (leo serve, or however you launched it)
  ```

- `git`, the venv and the launcher are ordinary files: the same
  `git reset --hard` + reinstall recovery works in PowerShell.
- If you run LEO as a Windows service or scheduled task, use that mechanism to
  stop and start it; LEO does not ship a Windows supervisor.

## Crash-safety matrix

Check `/update status`, the checkout, and the running service together
when recovering from an interrupted install.

| Killed... | Checkout on disk | Dependencies | Next boot runs | Recovery |
| --- | --- | --- | --- | --- |
| mid-fetch | unchanged (HEAD and tree) | unchanged | old code | Retry `/update`. Partial fetched objects are harmless. |
| mid-merge (fast-forward) | may be partial; HEAD may still be old or already new | old | old or new, possibly broken | `git status` to inspect. `git reset --hard <pre>` if partial, then retry. Nothing local is lost: the tree was clean before apply. |
| after tree moved, before deps/restart | new HEAD, clean tree | old | new code with old deps | Install deps if needed (`uv pip install --python .venv/bin/python -e .`), then restart. Or reset to `<pre>`. |
| mid-dependency install | new HEAD | possibly partial | new code may fail to start | Re-run the install command. If it still fails, recreate `.venv` with `install.sh`, or reset and reinstall. A venv install is not atomic. |
| after restart was scheduled, before it fired | new HEAD | new | old code still serving | Restart manually: `systemctl restart <units>`. A detached child that never ran leaves the old process alive. |
| during `systemctl restart` | new HEAD | new | stopped or starting | `systemctl start <unit>`; check `systemctl status` and the journal. |
| supervisor died | new HEAD (merge already done by the running process) | new | old code, or nothing | Start systemd, then `systemctl start <unit>`; verify HEAD and deps first. |
| after restart | new HEAD | new | new code | Verify with `/update` and `leo doctor`. Roll back if broken. |

If LEO no longer starts, the safe sequence is: inspect `git log --oneline -3`
and `git status`, `git reset --hard <pre>`, reinstall dependencies, restart.
Then restore a database backup only if the rollback crosses a migration.

### Packaged desktop updates

Older desktop builds without the updater require one manual upgrade. Supported
packaged builds check for newer stable releases from the official LEO GitHub
repository and download the installer in the background. Drafts and prereleases
are not updates. The installer must match its release inventory, including its
size and SHA-512 checksum, before LEO can offer it. A checksum checks integrity
against the official release inventory; it is not a publisher signature.

Nothing installs on ordinary quit. Choose the update action and confirm it only
after saving your work. On Windows, **Restart to update** opens the verified installer with normal OS
prompts and closes LEO. On an unsigned Mac, LEO opens the verified disk image and you finish
installing through macOS; it does not replace the running app automatically.
OS security checks still apply. Manual replacement is available if an update
cannot be verified or offered, and does not change your `LEO_HOME`.

Windows builds configured for a trusted signing identity must also verify the
installer's signature against that identity; checksum-only mode must not accept
an unsigned update in their place. The first switch from an unsigned Windows
build to a signed Windows build requires one manual install. A later Windows
signing lane can opt in at packaging with `LEO_SIGNED_UPDATE_FEED=1` and
`LEO_UPDATE_WINDOWS_PUBLISHER` (the exact full Authenticode certificate
subject), and must supply a signed inventory entry with the SHA-512 digest
of the final signed installer. The current signed release workflow does not
opt in or supply that inventory contract; this does not configure SignPath.

Before announcing in-app updates, verify an upgrade between two
updater-enabled published stable versions on Windows x64 and both Mac
architectures. Include cancellation, ordinary quit, normal OS security
prompts, relaunch, and data preservation. Git checkouts and ordinary browser
sessions continue to use the Git update flow above, not desktop installers.

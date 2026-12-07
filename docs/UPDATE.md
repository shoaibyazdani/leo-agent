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
| standalone | frozen bundle, or an app dir with `pyproject.toml` / `.venv` | re-run the installer from the checkout | no |
| unknown | none of the above | `install.sh` / `install.ps1` reinstall | no |

Only a git checkout is self-updating: the running process may rewrite that
tree. Package-manager installs belong to their manager, and detection never
claims otherwise (`can_self_update` is true for git alone).

The normal `install.sh` / `install.ps1` install is a checkout or source archive
under `~/.local/share/leo-agent` with a private `.venv`. If it was cloned, it is
a git install; if it came from the archive (no `.git`), it is standalone and you
update by re-running the installer.

In this tree, `/update` does not yet consume the install-source hints: for a
non-git install it still says "update with your package manager". Use the table
above until that wiring lands. Detection is available to other tooling now.

## The update pipeline

The four stages are check, apply, verify and rollback. Today LEO implements the
first two and the restart; verification and rollback are manual.

1. **Check** - `/update` is read-only. It fetches `origin/<branch>` and reports
   how many commits are behind and their subjects. It changes no files.
2. **Apply** - `/update apply` refuses unless all preconditions hold: a git
   checkout, a named branch, a clean working tree, a reachable remote, and a
   fast-forward only history. It runs `git merge --ff-only origin/<branch>`,
   then reinstalls dependencies if `pyproject.toml`, `uv.lock`,
   `requirements.txt` or `install.sh` changed, then schedules a restart.
3. **Verify** - not automatic today. After the restart, run `/update` again
   (it should say up to date) and `leo doctor`. Check the journal for a boot
   failure if the process did not come back.
4. **Rollback** - not automatic today. See [Rolling back](#rolling-back).

The restart is a detached child: it sleeps (`LEO_RESTART_DELAY_SECONDS`,
default 3) so the reply is delivered first, then runs `systemctl restart` on
the units that supervise this checkout. Unit selection is
`LEO_SERVICE_UNITS` > `LEO_SERVICE_UNIT` > auto-detected active `leo*` units >
`leo-agent.service`. Without `systemctl` the reply says "Send /restart to load
the new code" - but `/restart` needs systemd too, so a standalone or Windows
install must be stopped and started by hand.

### Channels

`stable`, `dev` and `extended` are the planned update channels. **No channel
selection, channel-aware behavior or channel receipt exists in this tree.**
Until that lands, `/update` follows whichever branch is checked out (`main`
for an installer checkout). Do not rely on a channel changing what an update
does.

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

Today:

- **Receipts** are audit rows in LEO's SQLite database (`paths.data/leo.db`,
  by default `.leo/data/leo.db` under the working directory; the service runs
  in the checkout). A check that finds commits writes `slash.update.check`, a
  successful apply writes `slash.update.apply`, and the scheduled restart
  writes `slash.update.restart`, each with the root, commit count and
  head/reason. Inspect them with:

  ```sql
  SELECT ts, action, resource, reason FROM audit_log
  WHERE action LIKE 'slash.update%' ORDER BY id DESC LIMIT 20;
  ```

- **Code snapshot**: there is no updater snapshot. Git itself keeps the old
  commit reachable (reflog), so record the pre-update commit yourself:
  `git rev-parse HEAD`. Recovery uses that value.
- **Database snapshot**: `leo backup` / `leo backup --list`, restored with
  `leo restore <file>` while LEO is stopped.

Updater-managed receipts and snapshots on disk are future update-platform
work; they do not exist in this tree, so do not look for a snapshot directory.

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

- There is no systemd on Windows, so `/update apply` cannot restart LEO and
  `/restart` cannot either. Stop LEO, update, then start it again.
- The dependency reinstall inside `/update apply` uses the POSIX path
  `.venv/bin/python`. On Windows that path does not exist, so if
  `pyproject.toml`/`uv.lock` changed, reinstall manually:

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

There is no updater journal in this tree, so after a crash the stage is inferred
from `git rev-parse HEAD`, `git status --porcelain`, and whether the service is
running. If the LEO process itself was killed, `Restart=on-failure` boots it
again with whatever is on disk; the table describes the state you find before
intervening. The expected states follow from git/uv/systemd semantics plus this
implementation; they are not a substitute for checking those commands.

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

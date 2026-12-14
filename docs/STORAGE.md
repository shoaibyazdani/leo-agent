# Storage and recovery

## Update snapshots

Before applying an update, LEO copies SQLite through the backup API, checks
database integrity, then verifies that the compressed copy expands to the same
SHA-256 digest. Budget space for a complete database copy and its gzip archive
at the same time. A failed snapshot blocks the normal update. The snapshot
directory needs a filesystem supporting hard links for atomic publication.

The default is **two automatic snapshots**. To keep the previous five-copy
window, set `snapshot_keep: 5` before the first update with this version.
The updater rotates timestamped UTC files with a 7–12 digit hexadecimal commit
and a .db or .db.gz suffix together. It protects the current rollback and
skips symlinks, SQLite sidecars, deploy- and cleanup- files. Store manual
copies outside this naming pattern. Keep a separate backup off the host.

```yaml
storage:
  snapshot_keep: 2
  snapshot_compress: true
  disk_alerts: false
```

## Stage a restore

Choose a new path on a volume with room for the expanded file.

```sh
leo maintenance restore-snapshot 20261212T221125Z_a1b2c3d4.db.gz recovered.db
```

The command accepts standalone .db and .db.gz snapshots. It checks SQLite
integrity before publishing the new file. Existing destinations are refused.
The live database stays in place. For multi-file backups containing a WAL,
follow the archive's recovery instructions and preserve the matching filenames.
Verify the recovered data in isolation before planning a service cutover.

## Disk and CPU

The dashboard reports available space on the database volume. Hover over
the disk reading for CPU use across the watchdog's latest sampling interval.
Compare samples during idle and busy periods. The first sample can be noisy.

Enable `storage.disk_alerts` for checks every five minutes in the inbound
process. Warnings log at 85%, 90% and 95%. With an enabled Telegram
`security.notify` destination they also use the existing operator channel
and normal gateway permissions. LEO_NO_NOTIFY suppresses messages.
Alerts rearm two percentage points below each threshold or on process restart.

## Optional retention

The existing retention windows continue to apply by default.
Set `storage.scheduled_task_days` to override the age for compacting completed
tasks with a schedule payload. This clears old plans, evidence, checkpoints and
history and truncates results. Set `storage.tool_event_days` to override the
age for removing tool.called events after delivery references expire.
Shortening either window can permanently remove historical detail at the
next retention pass. Review a backup first. Neither option changes conversation
retention. SQLite can reuse released pages without reducing file size.

## Service ownership and tests

Use one worker and one inbound owner per database. Under systemd, a duplicate
role exits with status 78. The shipped unit templates suppress retries for
that status and limit other rapid failures. Existing installed units require
a separate review to adopt these directives. Keep redundant units stopped.

Pytest retains failed-test directories for one run in the dedicated test
area. This setting does not sweep shared /tmp or arbitrary workspaces.

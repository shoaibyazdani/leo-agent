# Storage and recovery

## Update snapshots

Before applying an update, LEO copies SQLite through the backup API, checks
database integrity and, when compression is enabled, verifies that the compressed copy expands to the same
SHA-256 digest. Budget space for a complete database copy and its gzip archive
at the same time. A failed snapshot blocks the normal update. The snapshot
directory needs a filesystem supporting hard links for atomic publication.

The default is **two uncompressed managed snapshots**. Set
`storage.snapshot_keep` to override it. The updater defers pruning until
a successful installation without a restart target or a verified healthy
restart. A failed update or an unverified restart can leave extra copies
until the next successful rotation. The current rollback stays protected.
Pruned filenames are logged and the receipt records the count.

Only timestamped updater files with a matching .leo-owner marker rotate.
Keep the marker beside its snapshot. Legacy copies and manually replaced
files are preserved even if their names match. Check `leo maintenance status`
for unmanaged copies and snapshots with SQLite sidecars. These consume space
outside the configured window. Review them individually. Keep a separate
backup off the host.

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
To rehearse the whole path offline on synthetic data, run the
[clean-host restore drill](RECOVERY_DRILL.md) (`scripts/rehearse_restore.py`).

## Disk and CPU

The dashboard reports available space on the database volume. Hover over
the disk reading for CPU use across the watchdog's latest sampling interval.
Compare samples during idle and busy periods. The first sample can be noisy.

Enable `storage.disk_alerts` for checks every five minutes in the inbound
process. Warnings log at 85%, 90% and 95%. With an enabled Telegram
`security.notify` destination they also use the existing operator channel
and normal gateway permissions. LEO_NO_NOTIFY suppresses messages.
Alerts rearm two percentage points below each threshold or on process restart.

## Service ownership and tests

Use one worker and one inbound owner per database. Under systemd, a duplicate
role exits with status 78. The shipped unit templates suppress retries for
that status and limit other rapid failures. Existing installed units require
a separate review to adopt these directives. Keep redundant units stopped.

Pytest retains failed-test directories for one run in the dedicated test
area. This setting does not sweep shared /tmp or arbitrary workspaces.

## Managing local storage

Run `leo maintenance status` to see the database, WAL, registered artifact sizes and largest tables. Managed bytes include the database, WAL and artifact sizes on record. This estimate excludes backups and unregistered files. Free SQLite pages are reusable space inside the database. They may still count toward file size.

Each successful retention pass records a daily observation. The forecast uses the oldest observation between one hour and seven days ago. With no history or no growth, there is no forecast. WAL checkpoints and large downloads can skew short-term estimates.

### Optional automatic actions

The default budget only reports pressure. To opt into shorter retention windows, set these fields in your configuration under `storage`. Back up first and preview with `leo maintenance retention --dry-run` before enabling scheduled actions. Preview counts are estimates when multiple steps affect the same rows.

```yaml
storage:
  budget_actions: true
  budget_mib: [500, 1024, 2048, 5120]
  inline_tool_bytes: 16384
```

Thresholds are cumulative, evaluated at maintenance time. They do not enforce a hard quota.

| MiB | Action |
| --- | --- |
| 500 | Show watch status |
| 1024 | Shorten terminal task and old tool output windows to at most 7 days. Compact oversized finished agent results after 30 days. |
| 2048 | Shorten unreferenced events to 7 days, successful deliveries to 3 and failed deliveries to 14. Attempt guarded space reclamation, which can briefly lock writers. |
| 5120 | Show a critical warning. After scheduled maintenance, emit a local alert and pause new per-turn context breakdown records until the next successful check below this threshold. |

Existing shorter windows still apply. These actions never enable conversation, task or agent row deletion. Explicit row deletion settings remain independent. Pending deliveries and recent tool turns retain their existing protections. Compacted previews cannot recover discarded data.

Large chat tool outputs use a compressed, shared SQLite copy and an inline preview. Conversation replay and compaction read full results until retention expires them. Search and raw transcript readers see previews. Existing rows are not migrated.

## Preview in the web dashboard

Open Settings → Storage and choose **Preview cleanup**. The preview shows estimated counts for the current policy and never applies changes. It uses the same API authentication as other dashboard actions. The table breakdown requires SQLite's dbstat extension.

## Busy task and event workloads

Run `leo maintenance payloads` on demand. It scans task and run fields and ranks event topics by payload bytes without printing results or evidence. This can read much of a large database. Check the leading topics before changing producers.

Example for a busy installation, with ordinary scheduled retention enabled. Back up and verify the database first. Stage the settings with scheduling disabled and check `leo maintenance retention --dry-run` before enabling the schedule.

```yaml
storage:
  retention_enabled: false
  large_output_hours: 24
  task_payload_chars: 4000
  event_days: 7
  delivery_days: 3
  failed_delivery_days: 14
  vacuum_enabled: true
```

Only after reviewing the preview, set `retention_enabled: true` to schedule the pass. Plan a quiet window for the first event schema initialization after upgrade. Building the delivery lookup index can hold a write lock on a large existing database.

The early pass is off by default (zero hours). At the next pass after the cutoff, it replaces oversized completed or failed task results and finished agent results with JSON previews. Oversized history for these tasks and evidence arrays are cleared individually. This is irreversible. Small fields, routing metadata, active tasks and tasks with live agent runs are preserved by this early pass. Regular task retention still applies separately. Delivery references protect events. Live event payloads remain intact for replay. New task notes are bounded before they fan out to history and events.

On a legacy database, the first guarded rebuild after pruning switches to incremental auto-vacuum. Plan a quiet window with space for the rewrite and WAL. Later passes drain incremental vacuum in batches. Free pages alone indicate reusable space, not the amount of old data eligible for cleanup.

### Large scheduled runs

New `tool.called` and `schedule.terminal` events can store a compressed JSON body when smaller. Trace keys remain searchable. Use the event history API or `event_query` to read full payloads. Older raw SQL readers and older binaries cannot expand this format. Upgrade all processes sharing a database together. No historical event rows are rewritten.

For large agent evidence, use the task's evidence column when the result contains `evidence_in_task`. This deduplication applies to completed delegations, where the evidence column is written. A failed delegation does not write that column, so its result keeps the evidence inline as the only copy on that row (a failed coordinator result can therefore repeat evidence already stored on its child tasks) until regular retention or the early pass compacts it. Large shared state in new task metadata stores child references for dict results, bounded previews for large non-dict results, messages and artifacts, and marks truncated entries. Full agent runs still follow their own retention policy.

With `large_output_hours` enabled, the pass also clears oversized historical orchestrator result caches while retaining child IDs and delivery metadata. Scheduled tasks without all sent receipts are excluded from task payload compaction whether or not this setting is enabled, including regular task compaction and budget-driven agent-result compaction. Existing explicit row deletion settings remain independent. Review the dry run before enabling automatic maintenance. Counts for cache and output changes can refer to the same task.

### Bounded maintenance transactions

Set `storage.retention_batch_size` to 1–500 rows (default 50). For the first pass on a server with multi-megabyte rows, start with 10. This limits rows per write transaction, not bytes or SQLite trigger work. Preview counts still cover the full pass.

Each batch commits independently and logs the table, rows changed, running step total and WAL file size. At 32 MiB the worker attempts a passive checkpoint. A busy reader can delay it, and SQLite may reuse the allocated WAL file. This is monitoring, not a disk quota.

If interrupted, rerun the same retention command. It checks eligibility again, skips already compacted or deleted rows and keeps committed work. The new report counts only the remaining changes. The daily sample and optional space reclamation happen after the pass. Rolling back completed batches requires your verified backup.

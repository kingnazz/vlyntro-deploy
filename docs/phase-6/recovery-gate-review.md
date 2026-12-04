# Independent review of the recovery release blockers

December 4, 2026. Reviewer: Claude (Claude Code), not the author of the fixes (Codex, PRs #6 and #9). Scope: the two
High blockers in [release readiness](../release-readiness.md#independent-review-and-release-blockers), at `main`
`1b9918f3`, unchanged on PR #11 and PR #12.

**Result: both verified.** No defect found. Residual risks are listed at the end; none blocks the release.

## 1. PostgreSQL uncertain commit in the restore swap

Reviewed `backup_agent.restore_action`, `reconcile`, `database_names` and `recovery.py`.

- `psql` runs with `ON_ERROR_STOP=1`, and both renames are in one `BEGIN … COMMIT`, so the swap is all or nothing.
- The outcome is never taken from the client's exit status. Before the swap, the original and restored databases'
  OIDs are recorded in the durable marker (`baseline`). After any error, `reconcile` lists `pg_database` and finds the
  original by OID:
  - under the live name: the swap did not commit; nothing to rename;
  - under the `_pre_` name with the restored OID under the live name: the swap committed; rename back, then observe
    again (the rename back is judged the same way, never assumed);
  - anywhere else, missing, or `pg_database` unreadable: `recovery.block`.
- Before anything starts, `recovery.gate` checks the original OID under the live name, every table's row count against
  the baseline taken after the stop, and every volume's digest. `recovery.start` accepts only the token `gate()` issues
  (a private sentinel), re-runs every check immediately before rendering, reads the configuration back, then starts.
- `recovery.block` always raises, stops the services, keeps outbound off on disk, keeps every copy and leaves the
  marker. `agent.execute` calls `recovery.guard` for every command except `provision` (which refuses an existing
  project), so a blocked project accepts only read-only actions, across agent restarts, until an operator clears it.

Evidence: unit tests `StagedRestoreTests`, `RecoveryFenceTests`; on real PostgreSQL, uncertain commits A, B and C in
`ops/verify-backups.py`, passed on the Mac Studio runner (`vlyntro-deploy-mac-studio`) in
[run 47230866164](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47230866164) and
[run 47066872914](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47066872914), and in a local disposable run.

## 2. Rollback restarted the application on unverified data

Reviewed the same path for restores, and `instances.upgrade` / `reconcile_upgrade` for updates.

- The marker is written (`recovery.persist`: write, fsync, rename, directory fsync) before the first stop. If it cannot
  be shown durable, nothing happens.
- Every exception after that, of any type, goes to the reconciler; the success path is reachable only through
  `recovery.start` with a `Verified` token. A process death leaves the marker, which blocks.
- For updates, `migration` is set and persisted before the database is touched. A failure after that point always
  blocks; before it, the previous configuration files are written back and checked byte for byte (SHA-256) through
  the gate before the previous version starts.
- A failure before the baseline was measured (for example while stopping) blocks rather than restarting: no unverified
  state is ever started.

Evidence: `UpgradeFailClosedTests`, `StagedRestoreTests`; the six "Fail-closed rollback" cases on real PostgreSQL
(aborted rename back, wrong database under the live name, failed volume copy, different bytes, partial restart, block
surviving an agent restart), passed in the same Mac Studio runs.

## Residual risks (accepted, documented)

- An update rolled back with the `rollback` flag starts the previous images without a migration, on the current
  schema. It relies on migrations staying backward compatible; otherwise restore the pre-update recovery point.
- Clearing a block is manual (inspect, then remove `recovery.json`), per the
  [disaster recovery runbook](../phase-3/runbook-disaster-recovery.md#blocked-recovery).
- A failure while stopping, before the baseline exists, leaves a healthy application stopped and blocked. Safe, at an
  availability cost.
- The superuser `pg_restore` risk stays as recorded in the Phase 4 security review.

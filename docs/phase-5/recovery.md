# Recovery safety architecture

A restore (`backup_agent.restore_action`) and an update (`instances.upgrade`) can each stop a customer's application,
change its data or configuration, and start it again. Both run on one module, `recovery.py`. It is the only code allowed to
start an application during recovery, and it is shipped to every agent in the bootstrap bundle.

## Invariants and where they are enforced

| Invariant | Enforced by |
| --- | --- |
| Every recovery restart passes one integrity gate | `recovery.start()` accepts only a `Verified` token, which only `recovery.gate()` can issue. It re-runs the gate's checks immediately before starting and reads the rendered configuration back. |
| Missing evidence blocks startup | `gate()` with no checks raises `Blocked`. A check that cannot be evaluated (`Unobservable`, or any error) counts as a failed check. With no baseline recorded, reconciliation blocks. |
| A missing response is never proof that nothing happened | Every error, including a lost response, goes to `reconcile()` / `reconcile_upgrade()`. These decide from observation only: containers (`observe_services`), databases by OID (`database_names`), volume digests, and the configuration read back. `finish()` checks the marker file itself when removal reports an error. |
| Intent is persisted before any disruptive operation | `recovery.persist()` writes atomically and durably (temporary file, fsync, rename, directory fsync) before each mutation. If it fails, the mutation is not attempted. |
| Uncertain operations are reconciled against observed state | `reconcile()` stops and observes, then locates the original database by OID, renames it back if needed and observes again, then compares every volume digest and copies back if needed. Finally the gate decides. |
| Outbound stays off during ambiguous recovery | The restored data starts only staged with outbound off, and only after `outbound_suppressed` is observed. `block()` writes the outbound-off configuration, and an operator can verify it on disk. |
| The marker is cleared only after the final state is verified and durably recorded | `finish()` appends the outcome to `recovery-history.jsonl` and fsyncs it before removing `recovery.json`. If either step fails, the project stays blocked. |
| Recovery data is kept when verification fails | Nothing is dropped on any blocked path: the original and restored databases, and the `-pre-` and `-restore-` volumes. Copies are discarded only after `finish()`. |
| Conflicting mutations are blocked across restarts | Agent: `recovery.guard()` runs before every command and refuses everything except logs, DNS and health checks and isolated restore tests while any marker exists, in any phase, across agent restarts. Controller: the job stays `needs review` in the controller database and holds the project's job slot across controller restarts. After acknowledgement, the agent's guard still refuses. |
| Status distinguishes confirmed stopped from undetermined | `block()` reports `Confirmed stopped: …`, `Still running: …`, or `The state of … could not be determined`. A verified outcome whose marker could not be removed reports `running on the verified data`. |

## Restore: state transitions

```mermaid
stateDiagram-v2
    [*] --> Staging: restore requested (pre-restore recovery point taken)
    Staging --> Refused: staging fails (nothing live changed; staged copies dropped)
    Staging --> Prepared: persist marker (phase prepared)
    Prepared --> Refused: marker write fails and is shown absent
    Prepared --> Stopping: persist phase stopping, compose stop
    Stopping --> Measured: stop observed, baseline (OIDs, counts, digests) persisted
    Measured --> Renaming: persist, rename live->pre and restored->live
    Renaming --> Copying: persist per volume, create pre, copy live->pre, restored->live
    Copying --> StartingRestored: persist, gate("the restored data")
    StartingRestored --> Restored: start() rendered staged + outbound off, read back, started, outbound observed off
    Restored --> [*]: finish("restored"): history fsynced, marker removed

    Stopping --> Reconciling: any error or lost response
    Measured --> Reconciling
    Renaming --> Reconciling
    Copying --> Reconciling
    StartingRestored --> Reconciling
    Reconciling --> Blocked: application not observed stopped
    Reconciling --> Blocked: no baseline recorded
    Reconciling --> Blocked: original database not found by OID, or rename back not observed
    Reconciling --> Blocked: volume cannot be checked, copied back, or does not match
    Reconciling --> StartingOriginal: gate("the original data") passes
    StartingOriginal --> Blocked: start() fails (stopped again and observed)
    StartingOriginal --> Reverted: original configuration read back, started
    Reverted --> [*]: finish("reverted"): history fsynced, marker removed; copies dropped
    Blocked --> [*]: marker stays (phase blocked); only an operator clears it
```

`Blocked` means:

- `recovery.block()` has run: it stops the application, writes the outbound-off configuration and observes the services;
- the marker records the reasons and what was observed;
- the job ends `needs review`.

A marker left in any other phase, for example after the agent itself died, blocks in exactly the same way.

## Update: state transitions

```mermaid
stateDiagram-v2
    [*] --> Prepared: persist marker with the previous configuration's digests
    Prepared --> Refused: marker write fails and is shown absent
    Prepared --> Stopping: persist, stop the original services and verify they stopped
    Stopping --> Rendering: persist, write the new version's configuration
    Rendering --> Migrating: persist "migration started", migrate (database packages)
    Rendering --> StartingNew: no database, or a rollback by digest
    Migrating --> StartingNew: persist
    StartingNew --> Updated: started
    Updated --> [*]: finish("updated")
    Stopping --> Reconciling: any error
    Rendering --> Reconciling
    Migrating --> Reconciling
    StartingNew --> Reconciling
    Reconciling --> Blocked: not observed stopped
    Reconciling --> Blocked: a migration was recorded as started (whatever its response said)
    Reconciling --> Blocked: previous files cannot be written back or do not match their digests
    Reconciling --> StartingPrevious: gate("version x") passes
    StartingPrevious --> Blocked: start() fails
    StartingPrevious --> Reverted: started
    Reverted --> [*]: finish("reverted")
```

Update reconciliation stops both versions' application services and any unfinished migration container by their Docker
project and service labels. It can do this after the Compose file has changed. The database container stays up.

## Clearing a block

See [Blocked recovery](../phase-3/runbook-disaster-recovery.md#blocked-recovery). The marker's `baseline` gives the original
database OID, row counts and volume digests. When there is no baseline (the application was stopped before it could
be measured), the phase shows the swap never began; the operator confirms the data by hand before clearing.

## Regression test matrix

See the results section of the PR for the latest run.

| Level | Where | What |
| --- | --- | --- |
| Model | `test_recovery_faults.py`, `RestoreFaultMatrix` | Every boundary x every applicable mode x every occurrence on the forward path, then again on the rollback path after a late trigger. Each case is checked against invariants I1 to I6 in the module docstring. |
| Model | `test_recovery_faults.py`, `UpgradeFaultMatrix` | The same for the update, with and without a trigger that forces the revert path. |
| Unit | `test_backups.py`, `StagedRestoreTests`, `UpgradeFailClosedTests` | Named regressions: the uncertain commit, rename back aborted, identity mismatch, volume copy back or checksum failure, partial restart, the block surviving a restart, an interrupted restore. |
| Real PostgreSQL | `ops/verify-backups.py` | Codex's lost stop response; lost responses on the restored-volume copy, the restored start and the staged render; uncertain commit cases A, B and C; fail-closed cases 1 to 6 with an agent restart. Docker and restic are real. |

Boundaries and modes in the model matrix:

| Boundary | before | lost | partial | blind (cannot inspect the result) |
| --- | --- | --- | --- | --- |
| Initial application stop | x | x | x (one service) | x |
| Container inspection | | | | x |
| Database listing (OIDs) and row counts | | | | x |
| Volume digest | | | | x |
| Configuration rendering | x | x | x (activation only) | x (read back fails) |
| Database rename (swap and back) | x | x (committed) | n/a (transactional) | x (listing fails after) |
| Volume creation | x | x | | |
| Volume copy (aside, in, back) | x | x | x (truncated) | x (digest fails after) |
| Application start (restored, original, previous) | x | x | x (web only) | x |
| Outbound activation check | x (not off) | | | x |
| Recovery marker write | x | x | x (temporary file only) | |
| Recovery marker removal | x | x | | |
| Migration (update) | x | x | x | |
| Configuration file write-back (update) | x | x | x (truncated) | |

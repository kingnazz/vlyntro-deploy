# Phase 4 security review: backup and disaster recovery

Scope: `backup_registrar.py`, `ops/synology/`, `backup_agent.py`, `backups.py`, `notify.py`, the agent's
recovery-point hook, the recovery branch of provisioning, and the backup console routes. The intended
properties and how each is enforced are in the [architecture](architecture.md#threats-and-controls-verified-by-opsverify-backupspy).

## Independent review

A second reviewer read the code against the six intended properties, with a compromised customer server
and a compromised controller as the main attackers. It found 12 problems. All are fixed; the fixes have
regression tests in `test_backups.py`, and the end-to-end acceptance passes with them.

| # | Severity | Finding | Resolution |
| --- | --- | --- | --- |
| 1 | Critical | The endpoint allowlist compared the text after `@`, but restic (Go `net/url`) drops a fragment or query first: `rest:https://attacker.example#:…@nas…` passed the check and sent the customer's data to the attacker. Reproduced. | The agent parses the URL as restic does, rejects `? # % \`, whitespace and anything but the account's own `/<user>/repo`, and compares scheme, host and port with the policy. |
| 2 | High | Recovery accepted `latest`, which restic resolves inside the repository, so a compromised server could plant a future-dated snapshot with crafted secrets and SQL. The old server's password was rotated only after recovery. | Restore and recovery take only a recovery point Deploy recorded; the agent refuses anything but a full ID. The recovery form defaults to the newest restore-tested point. The NAS password is rotated before the replacement is dispatched. |
| 3 | Medium | A pre-action recovery point was dropped when the action failed, for example a failed restore after the database was dropped. | The agent reports the point with any outcome; the controller records it whatever the status. |
| 4 | Medium | Prune and check never ran after the first maintenance (the weekly test used the daily timestamp). | Separate `last_prune` and `last_check` (schema version 5). |
| 5 | Medium | Server-reported table and row counts were stored raw and rendered unescaped (HTML injection into the operator's page; malformed values broke the page). | Every reported value is validated and coerced before storing; restore-test checks are validated; pages render numbers as integers. |
| 6 | Medium | A crash or timeout left credentials and the plaintext dump on disk; a killed client left the restic container running. | Stale workspaces are removed at agent start; credentials live on memory-backed storage; restic containers are named and force-removed whatever happens. |
| 7 | Medium | One idle connection stalled the TLS registrar (handshake in the accept loop); storage measurement held the global lock. | Handshake per connection, in its own thread, with a 30-second timeout (regression test fails on the old code); measurement runs outside the lock and at most once a minute. |
| 8 | Low | Pausing a policy also dropped recovery points before deployments, contrary to the page's text. | Any active repository protects changes; pausing stops only scheduled backups. |
| 9 | Low | Three backup routes raised an error after the action had already happened. | Fixed redirect; a second recovery onto the same server is refused up front. |
| 10 | Low | The post-recovery hand-over ran from memory and lost old recovery points. | A persisted `backup-adopt` job, queued in the same transaction, moves the repository, policy, recovery points and restore tests, and alerts if it fails. |
| 11 | Low | A failed webhook suppressed alerts for six hours; server-written text could carry Slack markup. | The throttle starts only after a successful delivery (failed ones retry after 10 minutes); text is escaped. |
| 12 | Low | The pinned controller key sat on a writable mount; no per-account quota; concurrent registrar calls could arrive out of order. | The key moves to a read-only `/trust` mount; repositories over 25% of the volume raise an alert; the controller serialises registrar calls. |

### Seattle readiness review

A later independent review found three more high-priority problems. All three are fixed, with regression tests
that fail on the earlier code.

| # | Finding | Resolution | Tests |
| --- | --- | --- | --- |
| 13 | During recovery the NAS password was rotated while the repository still mapped to the old server. The scheduler, protected actions or a restore test could seal the new password to the old server. | **Fence before rotation.** In one transaction before rotating: a `fences` row (schema version 6), the repository marked `recovering` so no credentials are built for it, the old server's uncollected commands withdrawn. A dispatch guard refuses every command for a fenced server and project, permanently. An interrupted recovery resumes onto the same target only. | `RecoveryFenceTests` (source online, rotation observed mid-call); the acceptance keeps the old agent polling and asserts no command reached it |
| 14 | The bootstrap removed its key only in its last step, and the controller erased its copy on any outcome, so a partial run could leave an authorized key nothing could remove. The `60-vlyntro.conf` drop-in lost to earlier provider files such as `50-cloud-init.conf`, and a failed `sshd -t` was skipped. | **Remove the key first, verify SSH.** The key is removed before any step and reported only once the file no longer holds it; the controller destroys its copy only on that report, otherwise onboarding waits in **cleanup required** with a cleanup-only job and a typed console-removal confirmation. Hardening is `00-vlyntro.conf`, `sshd -t` must pass, and `sshd -T -C` must show passwords, keyboard-interactive and root password logins off. | `BootstrapHardeningTests` (removal snippet run for real, interrupted, timed-out and unverified runs); the acceptance plants a password-enabling `50-cloud-init.conf` and checks `sshd -T` |
| 15 | An in-place restore stopped the CRM and dropped its database before loading the dump; a failure left it down with a partial restore. | **Staged restore with verified rollback.** Restore into a new database and new volumes while the CRM runs, checked by row counts and `restic --verify`; then an atomic database rename and digest-checked volume copies; start staged with outbound off confirmed on the running containers. Any later failure puts the data back and proves it against counts and digests taken just before the swap, or ends as needs review keeping the previous copies. A restore needs a pre-restore point. | `StagedRestoreTests` (every failure point, unprovable rollback); the acceptance restores for real, then forces a failure after the swap and checks the data is exactly as before |

Areas checked with no problem found: injection into SQL, htpasswd, Compose and argv; credentials in argv;
restores writing outside the target volume; viewers or customer servers starting restores or recovery.

## Residual risks

- **A server compromised before a backup.** Staged restores make a bad dump fail before it touches live data, but recovery points recorded by Deploy can still contain data a
  compromised server wrote during a legitimate job, including SQL that `pg_restore` executes as the
  database superuser (the official image's `POSTGRES_USER`). Restore tests run such dumps only in a database
  with no network. For recovery after a compromise, choose a point from before the compromise; the page lists
  every recorded point with its restore-test result. Restoring as a non-superuser role would close this, but
  breaks packages that create extensions; it is a follow-up.
- **The controller holds every repository password and the maintenance account.** A compromised controller
  can read all backups and remove recovery points through the maintenance listener. Immutable Btrfs
  snapshots on the NAS (14 days in the runbook) are the backstop it cannot reach.
- **The NAS itself.** Anyone with administrator access to DSM can change snapshot settings once
  immutability expires. Keep DSM off the internet, with 2-factor authentication and the default admin
  account disabled.
- **Tailscale is not exercised in tests.** CI uses a private Docker network; the tag grants and DSM firewall
  rules are verified by following the runbook's checks on the real NAS.
- **No per-account quota.** rest-server cannot cap one account; the shared-folder quota caps the total and
  Deploy alerts on unusually large repositories.

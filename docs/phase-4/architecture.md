# Phase 4 architecture: backup and disaster recovery

```
customer server (agent, tag:vlyntro-server)        Synology (tag:vlyntro-backup)                 vlyntro-core-01 (controller)
  pg_dump --format=custom ─┐                        ┌─────────────────────────────────────┐
  config and secrets ──────┼─ restic (pinned image) ─▶ :8000 rest-server --append-only    │◀── restore tests run on the owning server
  named volumes (ro) ──────┘   one repository per    │        --private-repos              │
                               CRM, its own account  │ :8001 rest-server (maintenance) ◀───┼─── forget explicit IDs, prune, check
                               and password          │ :8002 registrar ◀───────────────────┼─── signed: add, rotate, disable accounts; usage
                                                     │ shared folder: Btrfs, quota,        │
                                                     │ immutable snapshots                 │     controller self-backup (own account)
                                                     └─────────────────────────────────────┘          │
                                                                    └── restic copy ──▶ S3 bucket with object lock (optional)
```

## Components

| Module | Runs on | Responsibility |
| --- | --- | --- |
| `backup_registrar.py`, `ops/synology/` | NAS | Supervises both rest-server listeners. Manages server accounts on controller-signed requests (Ed25519, domain-separated, replay-protected) and reports usage. Never deletes data. |
| `backups.py` | Controller | Settings and sealed secrets; one repository per instance; policies, schedules and the tick; recovery points; retention and maintenance; secondary copies; restore tests; monitoring and notifications; controller self-backup and `restore-controller`; recovery onto a replacement server; views and operator actions. |
| `backup_agent.py` | Agent | `backup-offsite`, `restore-offsite` and `restore-test`; recovery points before protected actions; restoring secrets, database and volumes when provisioning a replacement. |
| `notify.py` | Controller | Signed, throttled webhook notifications, recorded in the journal. |

## Trust boundaries

1. **Customer server and NAS.**
   - Each server knows only its own repository account and password.
   - Those arrive sealed to the server for one job and exist on disk only in a 0700 workspace for that job.
   - rest-server's private repositories stop a server from reaching another account's path.
   - Append-only mode stops it from deleting or overwriting anything.
   - The agent's root-owned policy lists the only endpoint its data may go to.
2. **Controller and NAS.**
   - The controller holds every repository password, its own repository account and the maintenance account.
   - It can read all repositories and remove recovery points through the maintenance listener.
   - It cannot remove immutable NAS snapshots.
3. **Registrar.**
   - Accepts requests signed by the pinned controller key only, with a strictly increasing sequence and a
     three-minute time window.
   - It can add, rotate or disable an account and report usage. Nothing else.
4. **Owner.**
   - The offline recovery key opens the escrowed repository passwords.
   - The controller's own repository credentials, kept in the password manager, rebuild Deploy without any
     running service.

## Life of a recovery point

1. A schedule, an operator, or a protected action triggers a backup job. Protected actions are go-live,
   resource changes, routes, export, import, transfer-in, teardown and restores.
2. When the job is dispatched, the controller attaches the repository URL and password, sealed to that
   server.
3. The agent copies the instance's configuration and secrets and writes a custom-format `pg_dump`.
4. It counts every table's rows from the dump itself, by streaming it through `pg_restore --data-only`.
5. It runs `restic backup` with the named volumes mounted read-only. Caches and transfer volumes are left
   out.
6. The result goes back to the controller: snapshot ID, size, data added, duration, tables and rows. The
   controller records it with its own clock.
7. Retention later forgets only snapshot IDs from those records. A snapshot the controller did not create
   is reported as unexpected and never counted.
8. Restore tests load the recovery point into a database with no network and compare every table's count.

## Threats and controls (verified by `ops/verify-backups.py`)

| Threat | Control | Tested |
| --- | --- | --- |
| A compromised server reads another customer's backups | Private repositories per account | 401 |
| It deletes or overwrites its own history | Append-only listener | `forget` refused; HTTP DELETE and overwrite 403 |
| It uses maintenance or account management | Separate maintenance account; signed registrar | 401; forged request 403 |
| It writes fake snapshots to push real ones out of retention | Retention only counts controller-recorded IDs | Planted snapshot reported and kept |
| Credentials taken from a lost server are reused | Recovery rotates the account password | Old password rejected after recovery |
| The old server is handed the rotated password during a recovery | It is fenced before rotation: no credentials are issued for the old mapping and nothing is dispatched to it | Unit test with the source online; acceptance asserts no command reached it |
| A restore fails half-way and leaves the CRM down | Staged restore beside the live data, atomic database swap, verified rollback | Unit tests for every failure point; real rollback in the acceptance |
| A restored CRM sends email from old data | It restarts staged; outbound off is confirmed on the running containers | Acceptance checks the containers' environment and singletons |
| A manifest or controller redirects data elsewhere | Endpoint allowlist in the root-owned agent policy | Unit test |
| Backups silently stop | Overdue detection, failure and restore-test alerts, signed webhook | Failure webhook verified |
| Deploy itself is lost | Self-backup and `backups.py restore-controller` | Chain verified, identity restored |
| A server is lost | Recovery onto a replacement with original secrets, data and volumes | Rows and document restored |
| The NAS is lost or encrypted by ransomware | Immutable Btrfs snapshots; optional S3 copy with object lock | Copy verified; snapshots per runbook |

## Recovery onto a replacement server

1. **Recover onto a replacement server** asks for an onboarded target, a recovery point and a typed
   confirmation.
2. The replacement provisions the same package version:
   - it first restores `generated.json`, `supplied.json` and the access gate from the recovery point, so the
     secrets are the original ones;
   - it loads the database and volumes;
   - it runs migrations;
   - it starts with activation `staged`, so outbound email and background jobs stay off until go-live is
     approved.
3. Before the replacement is dispatched, the old server is fenced for this instance. In one committed
   transaction its repository stops being issued, its uncollected commands are withdrawn, and nothing is
   dispatched to it for this instance again. Only then is the account's NAS password rotated, so the old
   server is cut off whatever it does next and can never receive the new password. An interrupted recovery
   resumes onto the same target. Only a recovery point Deploy recorded can be chosen; the default is the newest
   one that passed a restore test. Afterwards, a persisted hand-over job moves the repository, policy,
   recovery points and restore tests to the new server.

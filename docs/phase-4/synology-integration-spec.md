# Synology integration specification

How Vlyntro Deploy reuses the existing Synology NAS as the central offsite backup destination for every
current and future VPS, starting with ArcSales. Sanitized: no credentials, addresses or host names.

**Inputs.**

- The ArcSales repository review (`kingnazz/ArcSales` `docs/BACKUP_ARCHITECTURE.md`, 2026-11-27).
- The owner's description of the NAS: **TITAN**, a Synology RS3617xs+ (x86-64) with about 64 GB of RAM and Btrfs
  storage, already running **Active Backup for Business** backups that must be preserved.

The November 26 Pacific audit matched the VPS export to the scheduled ABB pull. See [coexistence with the existing ArcSales backup](#coexistence-with-the-existing-arcsales-backup).

## Division of labour on TITAN

- **Active Backup for Business stays** as the machine-level layer, unchanged: its tasks, shared folder, retention
  and schedules are not touched.
- **Restic, through Deploy, is the application-aware layer** for every Deploy-managed CRM:
  - consistent `pg_dump` with row counts;
  - configuration and secrets, so a dump is restorable;
  - named volumes;
  - per-customer isolation;
  - automatic restore tests;
  - recovery onto a new VPS.
- **Where both protect the same server,** Deploy's recovery points are the ones used to restore or move a CRM.
  ABB remains the fallback for anything Deploy does not cover (for example files outside a CRM) and for
  whole-machine restores where the provider supports them.
- **Separation on the NAS.** The two never share a shared folder, quota, account or listener port. The
  [runbook](runbook-synology.md#coexistence-with-active-backup-for-business) lists the rules.

## Requirements carried in from ArcSales

Verified in the ArcSales repository:

1. **A database dump alone is not restorable.** `backend/.env` holds `ENCRYPTION_KEY` (falling back to
   `JWT_SECRET`), which decrypts settings stored in the database. Every ArcSales recovery point must contain
   the database and `backend/.env` and `.env.production`, taken in the same run.
2. **Logical dumps.** PostgreSQL 16 in a Compose service named `db`, database and user `arcsales`. Use
   `pg_dump --format=custom` through `docker exec`; never copy the `postgres_data` directory of a running
   server.
3. **The existing export includes a Redis persistence snapshot.** For an isolated application recovery, start with an empty Redis. Redis holds BullMQ queues; scheduled emails live in `scheduled_emails` and the
   worker re-creates their queue on startup. Restores start with an empty Redis.
4. **Restores must never send email.** Any restore test or recovery starts with
   `OUTREACH_EMAIL_SENDING_PAUSED=true` and no outbound network. Rows left in `processing` are marked failed
   on startup, never resent.
5. **Uploads live in the database** (`bytea`); the API writes no files to disk. No file volumes to copy.
6. **Pre-deploy dumps already exist** in `/opt/backups/arcsales` (same disk, 30 days, unencrypted). Deploy's
   pre-deployment recovery points replace them once restore tests pass; the script stays until then.

## Target architecture

```
 customer VPS (tag:vlyntro-server)          Synology NAS (tag:vlyntro-backup)            controller (tag:vlyntro-controller)
 agent ── restic (pinned image) ──────────▶ :8000 rest-server, append-only,      ◀──── restore tests, status (read)
          own user, own repo, own password       private repos per user
                                            :8001 rest-server, maintenance        ◀──── forget/prune/check only
                                                 (no append-only, own htpasswd)
                                            :8002 registrar: add/rotate/disable   ◀──── signed by the controller key
                                                 users, report usage; never deletes
                                            Btrfs shared folder vlyntro-backups,
                                            quota, immutable snapshots
                                                                   └── optional `restic copy` ──▶ S3-compatible bucket (object lock)
```

- **Transport.** Tailscale only. Tailnet rules (policy file):
  - `tag:vlyntro-server` reaches `tag:vlyntro-backup:8000` and nothing else on the NAS.
  - `tag:vlyntro-controller` reaches `tag:vlyntro-backup:8000,8001,8002`.
  - No rule lets servers reach each other, or the NAS reach any server.

  The DSM firewall allows these ports only on the Tailscale interface. TLS uses the NAS's tailnet
  certificate, on top of WireGuard.
- **Isolation per customer.** Each production CRM gets its own rest-server user, its own repository under
  that user's private path, and its own random restic password. `--private-repos` stops a user reaching
  another user's path; `--append-only` stops it deleting or overwriting existing data. A compromised VPS can
  read its own history and add snapshots. It cannot read other customers' backups or remove recovery points.
- **Privileged maintenance.** Retention (`forget`, `prune`, `check`) runs only from the controller, through
  the maintenance listener and its own credentials. The controller forgets **explicit snapshot IDs** it
  recorded from its own backup jobs, never `--keep-*` over whatever the repository contains: an attacker
  could write snapshots with false timestamps to push real ones out. Snapshots the controller did not
  create raise an alert and are never counted toward retention.
- **Immutability.** Btrfs snapshots of the backup shared folder with immutability (DSM 7.2+), so even the
  maintenance credentials or an NAS admin session cannot destroy the last days of history.
- **Key escrow.** Repository passwords are generated by the controller and stored sealed to the controller's
  key and to the offline recovery key (Phase 3 vault). The owner can restore any repository without Deploy.
- **Secondary copy.** Optional. The controller runs `restic copy` from the primary repository to an
  S3-compatible bucket with object lock, using credentials no VPS ever holds.

## Recovery points and what they contain

| Kind | When | Contents |
| --- | --- | --- |
| Scheduled | Policy frequency (default daily, production) | Database (custom-format dump), app config and secrets, named volumes declared by the package |
| Pre-deployment | Before go-live, resource changes, releases, routes that re-render, restores | Same |
| Pre-migration | Before export, transfer and import stages, and before a recovery cutover | Same |
| Controller | Daily and after configuration changes | `control.db` (online SQLite backup), controller identity, CRM webhook secret, escrowed repository passwords |

Retention is configured per policy, for example 14 daily, 8 weekly, 12 monthly. It is applied by the
controller as described above.

## Restore tests

Automated, per policy (default weekly), on the server that owns the data, so no new host ever holds the
customer's repository password:

1. Restore the latest recovery point into a disposable network with no outbound access (`--network none`).
2. Load the dump into a fresh PostgreSQL of the same major version. Run the package's `verify` job, or for
   ArcSales: table counts, migrations current, `/api/health` with sending paused.
3. Compare restored files with the checksum manifest recorded at backup time.
4. Record duration, sizes and result; alert on failure; destroy the environment.

## Adopting ArcSales before it is packaged

ArcSales is not a Deploy package yet. Its agent's root-owned local policy gets a `backup` section for the
existing Compose project. The fields:

- **database:** service `db`, engine PostgreSQL 16, database and user `arcsales`;
- **files:** `/opt/arcsales/backend/.env` and `/opt/arcsales/.env.production`;
- **exclusions:** `redis_data`;
- **restore-test environment:** `OUTREACH_EMAIL_SENDING_PAUSED=true`.

These are proposed adoption fields. The current agent loads a Deploy package before backing up an instance. ArcSales uses its existing export and ABB task until package adoption and recovery rehearsals are complete.

## Coexistence with the existing ArcSales backup

TITAN runs the multi-versioned ABB file-server task **Sales-VPS**. The NAS pulls the read-only
`vps-export` rsync module over SSH on TCP 2222. The VPS prepares its export at 23:00 Pacific
with up to five minutes of jitter. ABB pulls at 23:30. The setup record specifies 30 daily,
8 weekly and 12 monthly versions with a minimum of 10. DSM showed 27 versions and a successful
task at 23:30:06 Pacific on November 26. Its destination is `/ActiveBackupforBusiness/Sales-VPS`.

The matching export `20261127T070405Z` included four logical database dumps, Redis persistence,
host files, both ArcSales environment files and nine current container images. The state archive's
length and SHA-256 matched its manifest. The setup record documents a November 1 file recovery
from ABB and separate isolated PostgreSQL restores. A full application rebuild from the latest
offsite version is still outstanding.

DSM reported version 7.2.2-72806 Update 10. Container Manager appeared in the DSM menu.
Volume 1 reported healthy, 40 TB total and 3.6 TB free. Reserve capacity for existing workloads
before assigning the new shared folder a quota. Use a separate Btrfs share, NAS account and
tailnet listeners for Deploy. Preserve the existing NAS-to-VPS TCP 2222 path. Keep all existing
ABB tasks and retention. Deploy currently schedules by elapsed interval, so the intended backup
window requires explicit scheduling support or separate operational coordination.

## Interfaces Phase 4 implements

- **Agent local policy:** a `backup` section, root-owned and not widened remotely, with these fields:
  - the repository endpoint;
  - the restic image digest;
  - the network to use;
  - the allowed backup kinds;
  - packaged instances use their manifest for database and file definitions.
- **Agent actions:** `backup` (tagged scheduled, pre-deploy, pre-migration or manual), `restore` (always
  after a pre-restore recovery point), `restore-test` and `backup-status`. Repository credentials arrive
  sealed to the agent and are stored root-only.
- **Registrar (on the NAS):** controller-signed requests (Ed25519, replay-protected as in the agent
  protocol) for `ensure-user`, `rotate-user`, `disable-user` and `usage`. It never deletes repository data.
- **Controller:**
  - backup policies with frequency, retention and restore-test schedule;
  - recovery-point records with snapshot ID, size, duration and kind;
  - retention by explicit IDs;
  - storage and usage monitoring;
  - failure notifications;
  - controller self-backup;
  - recovery onto a newly onboarded VPS, reusing the staged-provision and approval stages from promotion.

## Remaining on-device checks

Confirm the Snapshot Replication version, model support for immutable snapshots, available allocation
after ABB growth, tailnet policy, listener restrictions and the new share quota. Measure the recovery
point and recovery time for a complete isolated ArcSales application restore from an ABB version.

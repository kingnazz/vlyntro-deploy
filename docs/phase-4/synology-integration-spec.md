# Synology integration specification

How Vlyntro Deploy reuses the existing Synology NAS as the central offsite backup destination for every
current and future VPS, starting with ArcSales. Sanitized: no credentials, addresses or host names.

**Inputs.**

- The ArcSales repository review (`kingnazz/ArcSales` `docs/BACKUP_ARCHITECTURE.md`, 2026-11-27).
- The owner's description of the NAS: **TITAN**, a Synology RS3617xs+ (x86-64) with about 64 GB of RAM and Btrfs
  storage, already running **Active Backup for Business** backups that must be preserved.

The live audit of the ArcSales VPS and the NAS has **not** run yet; decisions that depend on it are marked
**[audit]** and resolved by the [coexistence table](#coexistence-with-the-existing-arcsales-backup).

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
3. **Redis is not backed up.** It holds BullMQ queues; scheduled emails live in `scheduled_emails` and the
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

The agent backs it up like a packaged instance. Restores of an adopted project stay manual and approved
until ArcSales has a package.

## Coexistence with the existing ArcSales backup

Rule: **the existing offsite backup keeps running until Deploy's backups for the same data have passed at
least three restore tests**. Only then may its schedule be retired, and only with your approval. The audit
decides which row applies:

| Existing mechanism **[audit]** | What happens |
| --- | --- |
| restic to the NAS (SFTP or rest-server) | Keep the repository. Serve it through the new append-only rest-server path for ArcSales, add a key escrowed by the controller, and record existing snapshots as legacy recovery points. Replace the VPS credentials with append-only ones and remove any delete rights it had. |
| rsync or SFTP push of dumps or files | Runs in parallel with Deploy, then retired. If the VPS account can delete or overwrite on the NAS, tighten it to write-only during the overlap. |
| Active Backup for Business (present on TITAN; whether it covers the ArcSales VPS is **[audit]**) | Keep it unchanged as an independent layer. Deploy adds its restic recovery points alongside. Confirm which devices and paths ABB covers (the env files in particular) and how its agent reaches TITAN, so the tailnet and firewall changes keep that path open. |
| The NAS pulls from the VPS (Hyper Backup, an ABB file-server task, rsync pull) | Keep it as an independent second layer: the VPS holds no NAS credentials, so it is good ransomware protection. Deploy adds its push-based restic copy alongside. Confirm what the pull covers (the env files in particular). |
| SMB or NFS share mounted on the VPS | Replace first. A mounted share lets a compromised VPS delete every copy. Unmount only after Deploy's backups pass restore tests. |
| None found, or only the pre-deploy dumps | Deploy becomes the offsite backup; schedule and restore tests start immediately. |

In every case the audit must also confirm two things:

- the env files are already covered by the existing backup (if not, they are the first gap to close);
- whether the existing NAS account can delete old copies.

## Interfaces Phase 4 implements

- **Agent local policy:** a `backup` section, root-owned and not widened remotely, with these fields:
  - the repository endpoint;
  - the restic image digest;
  - the network to use;
  - the allowed backup kinds;
  - for adopted projects, the database and file definitions above.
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

## Open questions for the live audit

1. Which mechanism and schedule back up ArcSales today, and does it include `backend/.env`?
2. Does the VPS hold NAS credentials, and can they delete or overwrite old copies?
3. Is Tailscale already on the VPS and the NAS, with tags and access rules, or is the NAS reachable another
   way?
4. Model and volume type are known (RS3617xs+, Btrfs). Still to confirm on TITAN:
   - the DSM and Snapshot Replication versions;
   - that Container Manager is offered;
   - whether the RS3617xs+ supports immutable snapshots;
   - how much space is free after ABB's share.
5. When did the last offsite backup succeed, and has a restore from the NAS ever been tested?
6. Which devices does Active Backup for Business protect, with which task types, schedules and retention, and
   on which network path and ports do they reach TITAN?

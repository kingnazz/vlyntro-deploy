# Synology runbook: the Vlyntro backup server

Installs the offsite backup destination for every Vlyntro-managed server on the existing Synology NAS,
**TITAN**: a Synology RS3617xs+ (rackmount, 12 bays, Intel Xeon D, x86-64) with about 64 GB of RAM and a Btrfs
volume. TITAN already runs **Active Backup for Business**; this runbook adds Vlyntro's restic backups beside it
and changes nothing that Active Backup for Business uses ([coexistence](#coexistence-with-active-backup-for-business)).

The November 26 Pacific read-only audit confirmed DSM 7.2.2, Container Manager and the existing Sales-VPS backup. The installation steps are pending. Each section ends with a check; stop at any failed check.
Steps marked **[verify]** depend on the DSM version or the existing configuration and must be confirmed on
TITAN. Steps marked **approval** change the NAS or the tailnet and need the owner's go-ahead at the time.

Before starting, read [the integration specification](synology-integration-spec.md) for how this
coexists with the backups ArcSales already sends to this NAS. Leave that existing setup untouched.

## Coexistence with Active Backup for Business

The two systems do different jobs, and both stay:

| | Active Backup for Business (existing) | Vlyntro Deploy with restic (new) |
| --- | --- | --- |
| What it protects | Whole machines, volumes or file shares, as Active Backup for Business is configured today | Each CRM: a consistent `pg_dump`, its configuration and secrets, and its named volumes |
| Database consistency | Sales-VPS pulls prepared logical PostgreSQL exports, configuration and files | Application-consistent logical dump, row-counted at backup time |
| Restore | The ABB Portal (files, volumes or a whole device) | One CRM in place, or onto a new VPS with its original secrets |
| Verified by | The operator, when they restore | Automatic restore tests with exact row counts |
| Isolation | Managed by DSM; each device's versions are kept on the NAS | One account, repository and password per CRM; append-only |

Rules for every step below:

1. **Do not modify Active Backup for Business.** Leave its tasks, schedules, retention, its shared folder
   (normally `ActiveBackupforBusiness`) and that folder's snapshot settings exactly as they are. Nothing in
   this runbook needs ABB to stop, restart or reindex.
2. **Separate storage.** Vlyntro uses its own shared folder, `vlyntro-backups`, with its own quota (step 1). Size
   the quota from what is free *after* leaving room for ABB's growth: check ABB's folder size and trend in
   **Storage Manager** first.
3. **Keep ABB's network paths.** Merge the tailnet entries in step 3 into the existing policy without removing or
   narrowing any rule ABB uses, and add only the new firewall rules in step 6. **[verify]** Note which devices
   reach ABB and on which ports (ABB's agent normally connects to the NAS on TCP 5510) before changing anything,
   and check them again afterwards (step 6).
4. **Stagger the heavy work.** Put Deploy's nightly backup window and its weekly prune and check outside ABB's
   backup windows (**Active Backup for Business → Task List** shows them). TITAN has ample CPU and memory for
   both. The disks are shared, so overlapping windows only slow each other down.
5. **Restore PostgreSQL from Deploy's recovery points.** ABB's copy of a running data directory is
   crash-consistent and a last resort. **[verify]** A bare-metal ABB restore needs the VPS to boot recovery
   media, which most VPS providers do not offer; file-level restores through the ABB Portal still work. Moving a
   CRM to a new VPS uses Deploy's recovery, not ABB.
6. **Optional, owner's decision:** immutable snapshots for ABB's own shared folder add the same ransomware
   protection to the ABB layer. They are not part of this rollout.

## What gets installed

| Piece | Where | Reachable from |
| --- | --- | --- |
| Shared folder `vlyntro-backups` (Btrfs, quota, immutable snapshots) | DSM | Nothing over the network: no SMB, AFP, NFS or File Station sharing |
| Container `vlyntro-backup` (Container Manager project) | DSM | Tailscale only |
| :8000 append-only listener, private repository per server account | in the container | `tag:vlyntro-server`, `tag:vlyntro-controller` |
| :8001 maintenance listener, one `maintenance` account | in the container | `tag:vlyntro-controller` only |
| :8002 registrar (signed account management, usage) | in the container | `tag:vlyntro-controller` only |

## 0. Prerequisites

- **[verify]** DSM 7.2 or later (**Control Panel → Info Center**). The RS3617xs+ is an x86-64 model;
  confirm that **Package Center → All Packages** offers **Container Manager**. If it does not, see
  [No Container Manager](#no-container-manager).
- The volume holding the backups is **Btrfs** (**Storage Manager → Volume**), as TITAN's is. Immutable snapshots
  and shared folder quotas need Btrfs. Note the volume's free space and ABB's share of it.
- **[verify]** Immutable snapshots need **Snapshot Replication** 8.2 or later, and the RS3617xs+ must be on
  Synology's list of models that support them. If it is not, keep ordinary scheduled snapshots and rely on the
  optional object-locked secondary (step 9) for ransomware protection.
- Memory: the backup server container is capped at 512 MB, well within TITAN's 64 GB and DSM's own needs.
- An admin account with 2-factor authentication, and the default `admin` account disabled
  (**Control Panel → User & Group**).
- The digest-pinned backup server image published by CI (`ghcr.io/kingnazz/vlyntro-backup-server@sha256:…`),
  built from `ops/synology/Dockerfile`. A private GHCR package needs a read-only token on the NAS (step 4).

## 1. Shared folder (approval)

**Control Panel → Shared Folder → Create**:

1. Name `vlyntro-backups`, on the Btrfs volume, description "Vlyntro offsite backups (restic)".
2. Tick **Hide this shared folder in My Network Places** and **Hide sub-folders and files from users
   without permissions**. Leave **Enable Recycle Bin** off: restic manages its own files, and the
   recycle bin would keep deleted packs and defeat quotas.
3. **Encryption:** not needed for confidentiality, because every repository is already encrypted client-side
   by restic with its own password. Encrypting the folder as well protects the NAS's disks if they are
   stolen. If you do, store the key with **Key Manager** set to mount automatically at boot. An encrypted
   folder that is not mounted after a reboot stops every backup.
4. **Advanced:** tick **Enable data checksum for advanced data integrity**. Turn on **shared folder quota**
   and size it to what the NAS can spare for Vlyntro, for example 2 TB. Deploy warns at 80% use.
5. **Permissions:** no user or group gets read or write over the network. The container reaches the folder
   through Container Manager, not through file services.
6. In **File Station**, create four sub-folders: `repositories`, `config`, `trust` and `tls`.

Check: from a laptop on the LAN, the folder is not visible over SMB, and **Control Panel → Shared Folder**
shows the quota and data checksum.

## 2. Immutable snapshots (approval)

**Snapshot Replication → Snapshots → vlyntro-backups → Settings**:

1. **Schedule:** every 4 hours, plus one after the nightly backup window (for example 05:00).
2. **Retention:** keep hourly for 2 days, daily for 30 days and weekly for 12 weeks.
3. **[verify]** **Immutable snapshots:** on, with a protection period of 14 days. Immutable snapshots cannot
   be deleted or changed by anyone, including administrators and Deploy's maintenance account, until the
   period ends. This is the defence if both a server and Deploy were compromised.
4. Snapshot visibility: off (snapshots should not appear inside the shared folder).

Understand the cost before choosing 14 days. Space freed by restic's prune only returns once the immutable
snapshots holding the old data expire. Size the quota for about two weeks of change on top of the live data.

Check: a snapshot appears after the first scheduled run, and attempting to delete it is refused with a
message about immutability.

## 3. Tailscale (approval)

**[verify]** Install **Tailscale** from Package Center and sign in to the tailnet that Vlyntro's servers use.

1. Enable inbound connections on the Tailscale interface (TUN mode). On DSM 7 the package runs in a mode
   that cannot bind services to its tailnet address until it is set up. Over SSH as an administrator:

   ```sh
   sudo /var/packages/Tailscale/target/bin/tailscale configure-host
   sudo synosystemctl restart pkgctl-Tailscale.service
   ```

   Add the first command as a **Triggered Task → Boot-up** task for `root` in **Control Panel → Task
   Scheduler**, because it does not survive a reboot. Follow Tailscale's current Synology guide if it
   differs.
2. Advertise the NAS's tag:

   ```sh
   sudo /var/packages/Tailscale/target/bin/tailscale up --advertise-tags=tag:vlyntro-backup
   ```

3. Turn off key expiry for the NAS in the Tailscale admin console, so backups do not stop when its node key
   expires.
4. Note its Tailscale IPv4 address (100.x.y.z) and MagicDNS name (`<nas>.<tailnet>.ts.net`).

Tailnet policy (Tailscale admin console → **Access controls**). Merge these entries into the existing
policy. Keep whatever rules the existing ArcSales backups and Active Backup for Business need. **[verify]** If
ABB devices reach TITAN over the tailnet, add a `tests` entry for each of them (for example accepting
`<nas>:5510`), so a later policy edit cannot silently cut ABB off:

```json
{
  "tagOwners": {
    "tag:vlyntro-backup":     ["autogroup:admin"],
    "tag:vlyntro-server":     ["autogroup:admin"],
    "tag:vlyntro-controller": ["autogroup:admin"]
  },
  "grants": [
    {"src": ["tag:vlyntro-server"],     "dst": ["tag:vlyntro-backup"], "ip": ["tcp:8000"]},
    {"src": ["tag:vlyntro-controller"], "dst": ["tag:vlyntro-backup"], "ip": ["tcp:8000", "tcp:8001", "tcp:8002"]}
  ],
  "tests": [
    {"src": "tag:vlyntro-server", "accept": ["tag:vlyntro-backup:8000"], "deny": ["tag:vlyntro-backup:8001", "tag:vlyntro-backup:8002", "tag:vlyntro-server:22"]}
  ]
}
```

No rule lets servers reach each other, or the NAS reach any server. Join each server to the tailnet with
`tag:vlyntro-server` and vlyntro-core-01 with both `tag:vlyntro-server` and `tag:vlyntro-controller`. Use
one-off, pre-approved auth keys generated per server, never a reusable key.

Check: the policy's `tests` pass when saving it. From a tagged server, `nc -z <nas> 8001` is refused.
ABB's **Task List** shows the next scheduled ABB backups succeeding as before.

## 4. TLS certificate

Tailscale can issue a publicly trusted certificate for the NAS's MagicDNS name (HTTPS must be enabled
for the tailnet in the admin console):

```sh
sudo /var/packages/Tailscale/target/bin/tailscale cert --cert-file /volume1/vlyntro-backups/tls/server.crt \
  --key-file /volume1/vlyntro-backups/tls/server.key <nas>.<tailnet>.ts.net
```

The certificate lasts 90 days. Add a **Scheduled Task** (weekly, `root`) that reruns the command and
restarts the container, so the new certificate is loaded:

```sh
sudo docker restart vlyntro-backup-backup-server-1
```

Check: `/volume1/vlyntro-backups/tls/` holds both files, and the key is readable only by root.

## 5. Install the backup server (approval)

1. In Deploy, **Settings → Backup server**, copy the controller key and save it as
   `/volume1/vlyntro-backups/trust/controller.pub` (File Station → upload, or SSH). It is mounted read-only. The registrar only
   accepts requests signed by this key.
2. Copy `ops/synology/compose.yaml` into `/volume1/docker/vlyntro-backup/` and create a `.env` next to it:

   ```sh
   BACKUP_SERVER_IMAGE=ghcr.io/kingnazz/vlyntro-backup-server@sha256:<digest from CI>
   TAILSCALE_IP=100.x.y.z
   BACKUP_SHARE=/volume1/vlyntro-backups
   CERT_DIR=/volume1/vlyntro-backups/tls
   ```

3. **[verify]** If the GHCR package is private: **Container Manager → Registry → Settings → Add**,
   `https://ghcr.io`, with a GitHub token that has only `read:packages`.
4. **Container Manager → Project → Create**: name `vlyntro-backup`, path `/volume1/docker/vlyntro-backup`,
   source "Use existing docker-compose.yml". Start it.
5. **[verify]** Container Manager shows the container healthy and its log prints the controller fingerprint
   and both listeners. Compare the fingerprint with the one in Deploy's Settings.

The container runs with a read-only filesystem, all capabilities dropped except the three needed to manage
its files, `no-new-privileges`, and 512 MB of memory. Its ports are published on the Tailscale address only.

## 6. DSM firewall (approval)

**Control Panel → Security → Firewall → Edit Rules** for the profile in use. If the Tailscale interface is
listed separately, add the rules on that interface; otherwise use **All interfaces**:

| Order | Ports | Source | Action |
| --- | --- | --- | --- |
| 1 | 8000, 8001, 8002 (TCP) | 100.64.0.0/10 (Tailscale) | Allow |
| 2 | 8000, 8001, 8002 (TCP) | All | Deny |

The tailnet policy is what limits which tagged devices reach which port; the firewall makes sure nothing
outside the tailnet reaches them at all. Add these two rules only: do not reorder, edit or remove the existing
rules, including those for ABB and DSM. Both rules match only ports 8000 to 8002. Also confirm:

- no router port forwarding for these ports;
- QuickConnect is not relaying them;
- DSM's own interface is not exposed to the internet.

Check: from a phone on mobile data (off the tailnet), the ports do not answer. From a tagged server,
`curl -s -o /dev/null -w '%{http_code}' https://<nas>.<tailnet>.ts.net:8000/` prints `401`. Run one ABB backup
task manually (**Back up now**); it succeeds as it did before the change.

## 7. Connect Deploy

In Deploy, **Settings → Backup server**:

- **Backup server address:** `https://<nas>.<tailnet>.ts.net:8000`
- **Maintenance address:** `https://<nas>.<tailnet>.ts.net:8001`
- **Registrar address:** `https://<nas>.<tailnet>.ts.net:8002`
- **Restic image:** the digest-pinned `restic/restic` image.
- **Defaults:** frequency, restore-test interval and retention. The scheduler uses intervals. Coordinate runs outside ABB's measured window before enabling unattended work (see
  [coexistence](#coexistence-with-active-backup-for-business)).
- **Failure notifications:** a Slack or Teams webhook, or an email relay.
- **Secondary copy (optional):** see step 9.

Saving creates the maintenance account through the registrar. Then:

- **Backups → Back up Deploy now** creates Deploy's own repository and first backup.
- **Show recovery credentials** gives the repository address and password: store them in the password
  manager next to the offline recovery key.

Existing production CRMs are listed under **Not protected**; **Protect now** creates their repositories.
New CRMs are protected when they are provisioned.

Each server's agent policy gets a `backup` section that pins the NAS as its only allowed destination.
Onboarding writes it on new servers. On already-onboarded servers it needs a one-time root edit of
`/etc/vlyntro/agent-policy.json` (approval):

```json
"backup": {"restic_image": "restic/restic@sha256:<digest>", "endpoints": ["https://<nas>.<tailnet>.ts.net:8000"], "network": "bridge"}
```

Check: **Backups** shows each CRM protected with a recovery point and, within the restore-test interval, a
passed restore test. The NAS's `config/servers.htpasswd` lists one random `r-…` account per CRM, plus a
`deploy-…` account for Deploy.

## 8. Storage monitoring

- Deploy reads the volume's total and free space and each repository's size from the registrar every hour.
  It warns at 80% use and alerts when the NAS is unreachable.
- Also enable DSM's own alerts (**Control Panel → Notification**) for volume usage, disk health (S.M.A.R.T.)
  and failed snapshot tasks.
- Per-customer quotas are not enforced by rest-server. The shared folder quota caps the total, and Deploy
  shows each repository's size so a runaway server is visible.

## 9. Optional secondary copy

For a copy that survives losing the NAS, create a bucket on an S3-compatible provider:

1. Turn on **versioning and object lock** (compliance mode, for example 30 days) when you create the bucket.
2. Create a key limited to that bucket.
3. Enter `s3:https://<endpoint>/<bucket>` and the key in Deploy's settings.

Deploy copies each repository after maintenance. Only Deploy holds this key, never a customer server.

## Recovery from the NAS side

- **A repository was damaged or emptied:** restore the `repositories/<account>` folder from an immutable
  snapshot (**Snapshot Replication → Snapshots → Restore**, or browse it and copy back), then run a restore
  test from Deploy.
- **A server is compromised:** Deploy's **Recover onto a replacement server** rotates the account's
  password. The old server's copy stops working at once. Its earlier recovery points are untouched.
- **The NAS is lost:** restore from the secondary bucket (`restic -r s3:… restore`), or rebuild the NAS from
  this runbook and let the next scheduled backups repopulate it. The recovery credentials and the offline
  recovery key in the password manager are what make the bucket readable.

## No Container Manager

If DSM does not offer Container Manager, run the same image on a small always-on Docker host on the LAN, such
as a mini PC. Do not use the Mac Studio's CI virtual machine: it is disposable and runs pull-request code. On that host:

- join that host to the tailnet as `tag:vlyntro-backup`;
- mount the NAS's `vlyntro-backups` folder on it over NFS, restricted to that host's IP;
- keep the immutable snapshots on the NAS.

Everything else in this runbook applies unchanged.

## Rollback

Stop the Container Manager project and remove the tailnet grants. Existing repositories stay on the NAS,
and so do the immutable snapshots. The existing ArcSales backup arrangement and Active Backup for Business are
not touched by any step here.

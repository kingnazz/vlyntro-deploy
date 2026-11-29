# Disaster recovery runbook

What Deploy can recover, and how. Backups are automated in Phase 4: every protected CRM and Deploy itself are
backed up to the Synology ([runbook](../phase-4/runbook-synology.md), [architecture](../phase-4/architecture.md)).
Each scenario ends with a check.

## What must survive

| Item | Where | Why it matters |
| --- | --- | --- |
| Customer CRMs (database, configuration and secrets, volumes) | Their own restic repositories on the NAS, optionally copied to S3 | Customer data; the original secrets keep encrypted application data readable |
| Deploy's state (`control.db`, controller identity, CRM webhook secret) | Deploy's own repository on the NAS | Servers, customers, repository passwords (sealed), journal |
| Deploy's backup credentials (repository address and password) | Password manager (**Backups → Show recovery credentials**) | The only way to rebuild Deploy if vlyntro-core-01 is lost |
| Offline recovery private key | Password manager | Opens escrowed repository passwords and transfers without Deploy |
| Immutable snapshots of the backup shared folder | Synology Snapshot Replication | Survive ransomware and a compromised maintenance account |

## Controller state backup

Automatic, daily, and after **Backups → Back up Deploy now**. It is an online SQLite copy of `control.db`,
plus the controller identity and the CRM webhook secret, in Deploy's own repository, under the same
retention rules. Check the **Vlyntro Deploy itself** panel on the Backups page.

## Scenario: vlyntro-core-01 is lost

Customer production CRMs run on their own servers and keep working. Demos on core-01 are lost with it.

1. Provision a replacement VPS, join it to the tailnet as `tag:vlyntro-controller` and `tag:vlyntro-server`,
   and follow the [deployment runbook](runbook-deployment.md) up to step 2, without starting the stack.
2. Put the two values from the password manager in files readable only by root, then restore into the
   controller state volume:

   ```sh
   docker run --rm -v vlyntro-deploy_controller-state:/state -v /root/dr:/dr:ro "$DEPLOY_IMAGE" \
     python backups.py restore-controller --repository-file /dr/repository --password-file /dr/password --target /state
   ```

   It prints "journal chain verified" and "controller identity restored".
3. Start the stack. Because the identity is the same, every remote agent reconnects on its own and the NAS
   registrar still recognises the controller.
4. Re-onboard the new core-01 itself: its old agent key is gone, so revoke the old record and register the
   new one. Recreate lost demos from their customer pages.

Check: every customer server shows Online, Backups shows every CRM protected, and the audit log reports
the chain verified.

## Scenario: a customer's VPS is lost

1. Register and onboard a replacement server (no SSH commands needed). Its policy pins the NAS.
2. **Backups → the CRM → Restore or recover → Recover onto a replacement server**: choose the server and a
   recovery point (normally the latest), then type the confirmation. Deploy provisions the same package
   version and restores the original secrets, the database and the volumes. It runs migrations and leaves
   the CRM staged, with email and background jobs off.
3. Before anything changes, Deploy fences the old server for this CRM:
   - its backup repository stops being issued to anyone;
   - commands the old server has not collected are withdrawn;
   - nothing for this CRM is sent to it again, even if it comes back online.

   Only then does Deploy rotate the NAS password, so credentials held by the lost server stop working and the
   old server cannot be handed the new ones. The repository moves to the new server once it is provisioned.
   If the recovery is interrupted, for example because the NAS is unreachable, the fence stays: start the
   recovery again onto the same server. Deploy refuses a different target until that recovery is finished.
4. Point the customer's DNS at the new address. Then enable the route and go-live, which needs approval.

Check: sign in on the new server, compare record counts with the recovery point's row counts on the
Backups page, then approve go-live.

## Scenario: data deleted or corrupted inside a CRM

**Backups → the CRM → Restore or recover → Restore in place**: choose the recovery point from before the
damage and type the confirmation.

1. Deploy takes a recovery point of the current state first. Without it the restore does not start.
2. Deploy restores beside the live data while the CRM keeps running:
   - into a new database, checked table by table against the row counts recorded at backup time;
   - into new volumes, read back against the snapshot.

   If the recovery point is incomplete, nothing live changes and the CRM never stops.
3. The CRM stops. In one transaction its database is renamed aside and the restored one takes its name. Each
   volume is copied aside and replaced from its restored copy, checked by digest.
4. The CRM starts **staged**: outbound delivery off and background jobs stopped. Deploy confirms that on the
   running containers. Check the data, then approve go-live to resume delivery.

If anything in steps 3 and 4 fails, Deploy puts back the previous database and volumes, checks them against
the row counts and digests taken just before the swap, and restarts the CRM as it was. If it cannot prove
that, the job ends as **needs review** and the previous copies are kept for you.

The previous database (`<name>_pre_<job>`) and volumes (`<volume>-pre-<job>`) from the latest restore are kept
for a manual rollback. The next restore replaces them, and removing the CRM removes them.

## Blocked recovery

A restore, or an update whose migration had started, that cannot prove the instance is back in a known state ends
as **needs review** and leaves `recovery.json` in the project's directory on the server
(`<packages root>/<project>/recovery.json`). Until that file is removed:

- the application services stay stopped; only the database runs;
- the configuration on disk has outbound delivery off and the activation staged;
- every database copy and recovery volume is kept: the live name, `<db>_pre_<job>` (the original before the restore),
  `<db>_failed_<job>` or `<db>_restore_<job>` (the restored copy), and the `-pre-` and `-restore-` volumes;
- the agent refuses every action on the project except logs, DNS and health checks and isolated restore tests,
  across restarts.

`recovery.json` records its `phase`, which copies exist, and, once measured, what the original looked like before the swap
(`baseline`): the database OID, every table's row count and every volume's digest. Verified outcomes are appended to
`recovery-history.jsonl` before the record is removed. See [recovery safety](../phase-5/recovery.md).

To resolve:

1. Read `recovery.json` (`phase`, `reason`, `cause`, `services`, `databases`, `volumes`, `baseline`). `services` lists what was
   confirmed stopped; if it is missing, the state of the services could not be determined: check them first.
   Without a `baseline`, the application was stopped before the original could be measured and the swap never began;
   confirm the data by hand before continuing.
2. Find the original database by identity, not by name. Run `SELECT oid, datname FROM pg_database;` as the database
   user. The original has `baseline.original_oid`. If it is not under the live name, rename the live database aside
   and the original back in one transaction, with the application stopped.
3. Compare each live volume's digest with `baseline.digests`. Copy the `-pre-` volume back where it differs.
4. Check the row counts against `baseline.counts`. Do not continue until the database, its counts and every volume
   match. If they cannot be made to match, restore from a recovery point instead.
5. Remove `recovery.json`, acknowledge the job in Deploy, then go live (or resume) from Deploy.
6. Drop the copies you no longer need. Deploy never drops them while a project is blocked.

The backup acceptance (`ops/verify-backups.py`, "Fail-closed rollback") runs this procedure after each failure it
injects.

## Scenario: the NAS is lost, or its backups are encrypted by ransomware

- **Ransomware or a deleted repository:** restore the `repositories` folder (or one account's folder) from
  an immutable snapshot in Snapshot Replication. Then run a restore test from Deploy for each CRM.
- **The NAS is gone:** with the optional S3 copy, restic can restore directly from the bucket using the
  repository password from Deploy, or from the escrow with the offline recovery key. Rebuild the NAS from
  the Synology runbook; the next scheduled backups repopulate it.

## Scenario: an agent key or server is compromised

Revoke the server (**Servers → server → Revoke**, typed confirmation). Its
key is rejected immediately and pending commands are cancelled. Rebuild the
server, then onboard it again; it gets a new key.

## Scenario: the controller key is compromised

Treat it as a compromise of every approved action. Stop the controller,
generate a new identity (delete `controller-identity.json`; a new one is
created at start), then re-enroll each server: revoke, issue a code, run
`agent.py enroll` with the new fingerprint. Rotate the CRM webhook secret and
review the journal for actions you did not approve.

## Scenario: a promotion goes wrong

Before the rollback window closes (14 days after completion), open the
promotion and use **Roll back this promotion**: production pauses (its data
is kept) and the demo resumes. Revert any DNS records that were changed.
Data entered in production after go-live stays in the paused instance; export
it before discarding anything.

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
3. Deploy moves the repository to the new server and rotates its NAS password, so credentials held by the
   lost server stop working.
4. Point the customer's DNS at the new address. Then enable the route and go-live, which needs approval.

Check: sign in on the new server, compare record counts with the recovery point's row counts on the
Backups page, then approve go-live.

## Scenario: data deleted or corrupted inside a CRM

**Backups → the CRM → Restore or recover → Restore in place**: choose the recovery point from before the
damage and type the confirmation. Deploy takes a recovery point of the current state first, so the restore
can itself be undone. The CRM restarts.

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

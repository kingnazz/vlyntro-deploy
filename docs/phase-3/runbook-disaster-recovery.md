# Disaster recovery runbook

What Deploy can recover today, and how. Automated offsite backups are not
built yet (see the [security review](security-review.md#residual-risks-and-gaps-not-built-in-this-phase)),
so two procedures below are manual until they are.

## What must survive

| Item | Where | Why it matters |
| --- | --- | --- |
| `control.db` | controller state volume | Servers, keys, customers, instances, promotions, journal |
| `controller-identity.json` | controller state volume | Agents pin its public key; losing it means re-enrolling every server |
| `metrics.db` | controller state volume | History only; safe to lose |
| `crm-webhook-secret` | controller state volume | Re-sharable with Vlyntro CRM |
| Offline recovery private key | password manager | Opens transfers and backups if Deploy is gone |
| Each instance's `generated.json` and env files | `/srv/vlyntro/projects/<project>/` on its server | Database password and app secrets |
| Each instance's database and volumes | Docker volumes on its server | Customer data |

## Controller state backup

Interim procedure until the offsite executor ships. Run nightly on
vlyntro-core-01 from root's crontab:

```sh
docker run --rm -v vlyntro-deploy_controller-state:/state:ro -v /var/backups/vlyntro-deploy:/out \
  python:3.12-slim python -c "import sqlite3; s=sqlite3.connect('/state/control.db'); d=sqlite3.connect('/out/control.db'); s.backup(d)"
tar -C /var/backups/vlyntro-deploy -cf - control.db -C /var/lib/docker/volumes/vlyntro-deploy_controller-state/_data controller-identity.json crm-webhook-secret \
  | age -r "<offline recovery age recipient>" > /var/backups/vlyntro-deploy/state-$(date -u +%F).tar.age
```

Copy the `.age` file off the server (Mac Studio pull over SSH, or an
S3-compatible bucket) and keep 14 daily and 8 weekly copies. Test a restore
monthly on the Mac Studio.

## Scenario: vlyntro-core-01 is lost

Customer production CRMs run on their own servers and keep working. Demos on
core-01 are lost with it unless their volumes were backed up.

1. Provision a replacement VPS and follow the
   [deployment runbook](runbook-deployment.md) up to step 2.
2. Decrypt the latest state archive with the offline key and copy
   `control.db`, `controller-identity.json` and `crm-webhook-secret` into the
   new `controller-state` volume before starting the controller.
3. Start the stack. Because the identity is the same, every remote agent
   reconnects on its own; nothing needs re-enrolling.
4. Re-onboard the new core-01 itself (step 3 of the deployment runbook): its
   old agent key is gone, so revoke the old record and register the new one.
5. Recreate lost demos from their customer pages.

Check: every customer server shows Online, and the audit log reports the
chain verified.

## Scenario: a customer's VPS is lost

1. Register and onboard a replacement server (no SSH commands needed).
2. Restore the database from the latest dump and the volumes from their
   archives into a new packaged instance. Until the restore action is built,
   do this with the Phase 2 restore procedure on the new server.
3. Point the customer's DNS at the new address and use the domain stage of a
   promotion (or the route action) to enable HTTPS.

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

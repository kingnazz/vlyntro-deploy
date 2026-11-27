# Migration checklist: Vlyntro Dev and ArcSales to vlyntro-core-01

Plan for consolidating the two existing servers onto vlyntro-core-01. Nothing
here has been executed. Every box marked **approval** needs the owner's
explicit go-ahead at the time, and no VPS subscription is ever cancelled by
Deploy.

These are live production stacks with real data, so they move with a **full
copy** of their databases and volumes, not the demo-to-production selective
transfer. Deploy automates the parts listed as "Deploy"; full-copy restore
into a packaged instance is not built yet and is marked "manual".

## Workloads

| Source | Workloads | Data | Singletons that must never run twice |
| --- | --- | --- | --- |
| vlyntro-dev (1 vCPU, 1.6 GB, swap in use) | Vlyntro CRM (app, PostgreSQL 17, backup loop, RFP collector) serving crm., proposals. and invoice.vlyntro.com; Summit CRM (app, PostgreSQL 17, documents volume) behind an access gate; shared Caddy | `vlyntro_crm` (dump about 4.8 MiB), `summit_crm`, Summit documents | CRM in-process workers (`MAIL_WORKER`, `OUTREACH_WORKER`, `REMINDER_WORKER`, `RECURRING_WORKER`), RFP collector, backup loop |
| ArcSales VPS | ArcSales API, frontend, procurement-document service, PostgreSQL 16 and Redis 7. Coffee World and Vlyntro Agents also run on this host. | ArcSales database, both production environment files, and procurement documents. Existing TITAN export also includes Redis persistence and neighboring stack data. | Validate API-hosted outreach and scheduler suppression, procurement service behavior and the queue rebuild with outbound disabled. |
| Vlyntro Dev additions | DFCRM test project with web, worker, PostgreSQL 16 and a backup service. Both Deploy preview and Access projects are also present. | DFCRM database and storage, plus Deploy SQLite, executor state and preview CA. | Decide which workloads stay on the source. Rehearse each included workload separately. |

ArcSales is the higher-risk move: duplicate outreach emails damage sender
reputation and customer trust. Treat its singletons as the critical path.

## 1. Prepare (no production impact)

- [ ] Deploy runs on core-01 and core-01 is onboarded ([deployment runbook](runbook-deployment.md)).
- [ ] **approval** Install agents on vlyntro-dev and the ArcSales VPS through
      onboarding (bootstrap steps `accounts agent service` only: no firewall,
      SSH or proxy changes on these hosts). Their policies start with every
      project `protected`, so the agents only report.
- [ ] Deploy: both servers report; the isolation audit and application pages
      list their containers, volumes and resource use. Record seven days of
      measurements before sizing limits.
- [ ] Audit ArcSales from the telemetry: services, images, volumes, databases,
      domains, cron and background processes. Write its worker inventory here.
- [ ] Package each app (`vlyntro-package.json` with digests from CI). The
      [vlyntro-crm mapping](packages/vlyntro-crm.json) is ready; ArcSales and
      Summit need theirs. Close the adoption items in the
      [package contract](package-contract.md#adoption-checklists).
- [ ] Size limits from the measured p95/p99 (Resources page recommendations),
      within the provisional budgets: ArcSales 4 GB, Vlyntro CRM 3 GB, clients
      3 GB, Deploy 1 GB, shared 2 GB, headroom 3 GB.

## 2. Rehearse on core-01 (no production impact)

For each app, in this order: Summit, Vlyntro CRM, ArcSales.

- [ ] Deploy: provision the package on core-01 as `crm-<app>-rehearsal` with
      activation `staged` (singletons stopped, outbound disabled, no domain).
- [ ] Manual: take a fresh `pg_dump -Fc` on the source (the existing backup
      scripts do this), copy it to core-01 over the operator's machine, and
      `pg_restore` into the rehearsal database. Restore volumes the same way.
- [ ] Verify: row counts per table match the source dump (`pg_restore --list`
      plus counts), migrations are current, the health endpoint passes, and a
      login works through an internal route.
- [ ] Record restore duration and dump size; they set the cutover window.
- [ ] Tear down the rehearsal (typed `DELETE` confirmation).

## 3. Cut over (per app; schedule a quiet window)

- [ ] **approval** Lower the DNS TTL of every hostname to 300 seconds at least
      a day before.
- [ ] Deploy: provision the production instance on core-01, staged.
- [ ] **approval** Stop the source's singletons first (workers, schedulers,
      mailers, collectors), then the source app. Confirm in Deploy that none of
      them is running on the source before continuing.
- [ ] Manual: final dump and volume copy; restore into the staged instance;
      verify counts against the final dump.
- [ ] **approval** DNS change: point the hostnames at core-01. Deploy checks DNS
      from core-01 and enables HTTPS when it resolves.
- [ ] **approval** Go live on core-01: enable outbound and singletons only
      after confirming the source singletons are still stopped.
- [ ] Verify from outside: public health checks, a login, one proposal and one
      invoice page (Vlyntro CRM), the Summit access gate, ArcSales sending a
      single test email to an internal address.

## 4. Rollback (until the source is decommissioned)

Stop the core-01 instance's singletons and app, restart the source app and
then its singletons, and revert DNS. Data written on core-01 after cutover
must be exported and reapplied to the source before rollback is complete.

## 5. Decommission recommendations

- Keep each source server running but stopped for 14 days after a clean
  cutover, then keep its final dump and volume archives (encrypted, off the
  server) for 90 days.
- Revoke the source agent, remove the server from Deploy, and delete the old
  shared Caddy routes only after DNS has been on core-01 for a week.
- **Cancel the VPS subscriptions manually** in the provider console after the
  retention period. Deploy never cancels subscriptions.

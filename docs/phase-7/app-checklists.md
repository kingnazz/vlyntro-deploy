# Application checklists

These are checklists only. None of these repositories or running applications was opened for writing, changed or
deployed. Each move needs its own owner-approved plan, a rehearsal and a rollback.

## Common gate for a Phase 7 production release

- [ ] Repository approved in **Connect GitHub**, built by the release workflow with its blob pin, on the Mac Studio runner.
- [ ] Framework is Next.js (standalone) or a Vite static site, with the generated Dockerfile.
- [ ] Stateless: no database, no volumes, no workers and no scheduled jobs in the manifest. Anything stateful stays on
      the catalogue path with the recovery gate.
- [ ] Ran healthy on staging at the commit being promoted.
- [ ] Runtime values listed in the manifest. Secrets are entered at promotion and sealed to the server.
- [ ] A production server that opted in to `repository_release`, with enough measured free memory.
- [ ] Domain: the owner controls it and can point an A record at the server. Or an approved `VLYNTRO_PRODUCTION_NAMESPACE`.
- [ ] Off-host backups configured on the production server (preflight checks this).
- [ ] Owner approval for the first promotion and for any DNS change.

## David's Flooring CRM (DFCRM)

Known: web, worker, PostgreSQL 16, a backup service and storage ([release readiness](../release-readiness.md)).
`davidsflooring-dev.vlyntro.com` was a Caddy placeholder at audit time.

- **Phase 7 eligibility: no.** It has a database, a worker and storage.
- [ ] Decide its destination (stay on Vlyntro Dev, or a production server through the catalogue CRM path).
- [ ] Package with a manifest that declares the database, worker and storage volumes.
- [ ] Rehearse an off-host database and storage restore with per-table counts before any move.
- [ ] Fix the public HTTPS health probe (TLS failed at audit time).

## AutoConnect (`demo-automotive`, automotive.vlyntro.com)

- **Do not change.** It is a live demo; nothing in Phase 7 touches it, and the rollout probe diff must show it unchanged.
- [ ] If it ever becomes a production release: confirm the framework and that it is stateless, then rehearse on a
      disposable production server with a test domain first.
- [ ] Its Mac Studio runner is already 4 vCPU / 8 GiB / 40 GB. Account for it in the runner pool before adding an
      `app-release` runner.

## Vlyntro CRM (crm.vlyntro.com)

Known: PostgreSQL 17, running on `vlyntro-core-01` through the catalogue path. The off-host dump succeeded on
December 8 at 04:36 UTC.

- **Phase 7 eligibility: no.** It is stateful and already has the data-aware update and recovery gate.
- [ ] Keep updates on the catalogue path (`app-update` with the recovery gate).
- [ ] Replace any placeholder digests in its package with the published ones before the next update.

## Vlyntrobot site (bot.vlyntro.com)

Known: Astro front end and Hono server, SQLite on a `/data` volume, private installer downloads
([hosting review](../phase-6/vlyntrobot-hosting.md)).

- **Phase 7 eligibility: no.** It has a volume and SQLite, and Astro is not a supported release framework.
- [ ] Follow the existing hosting review: a catalogue package with the `data` volume and the application-consistent backup.
- [ ] Allow `ghcr.io/vlyntro/` and a read-only registry login on the chosen server.

## Fresh Beer Kits

Not inspected: its repository was not read in this phase.

- [ ] Identify the framework, data stores and payment or order integrations.
- [ ] If it is a stateless Next.js or Vite storefront that keeps orders in a hosted provider, it is a Phase 7
      candidate: run it through the common gate above.
- [ ] If it stores orders or customers itself, it needs the catalogue path with backups and a restore rehearsal.
- [ ] Payment provider keys are runtime secrets. Use test keys on staging and live keys only at promotion, entered by the owner.

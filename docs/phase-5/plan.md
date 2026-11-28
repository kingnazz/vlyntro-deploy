# Phase 5 plan: infrastructure control plane

Status: in development on `vlyntro/elegant-newton-tinvcn`. No production server, DNS record, provider account or
live workload is changed by this phase, and no server is purchased. Provider calls in tests and CI go to mocks.

## 1. What exists and what Phase 5 reuses

Reviewed: every module, the Phase 3 and 4 architecture, plans and security reviews, release readiness, the CI
workflow and the acceptance scripts. Baseline: 129 unit tests pass.

| Existing piece | Phase 5 builds on it by |
| --- | --- |
| Controller queue (`executor.py`): reviewed jobs, typed confirmations, single worker, `needs review` for uncertain outcomes, hash-chained journal | Provider purchases, power operations and reconciliation are controller jobs in the same queue, with the same confirmation and journal. |
| Fleet registry and signed agents (`fleet.py`, `agent.py`) | A provisioned server is registered exactly like a manual one and enrolls through the same one-time code. |
| Onboarding (`onboarding.py`) with its `Provider` placeholder | Provider adapters fill the two manual steps: the bootstrap key is attached through the provider's SSH key API, and the host key is fixed before boot through cloud-init, so the pin needs no scan. The bootstrap itself, its key removal and its SSH verification are unchanged. |
| Sealed settings (`backups.seal`, `vault.py`) | Provider tokens are sealed to the controller (and the recovery key) in the same way as the backup secrets. |
| Customers, instances, demos, promotion (`lifecycle.py`, `promotion.py`) | Customer assignment, costs and revenue attach to the existing customer and instance records. Moving a customer to a dedicated VPS is the existing promotion, started from a server Deploy provisioned. |
| Console (`console.py`, `pages.py`, `style.css`): server-rendered, no JavaScript, strict CSP | New pages and the new navigation use the same form, field and status helpers. |

## 2. Verified provider capabilities

Checked against the official sources on 2026-11-28. Adapters call only these endpoints.

| Capability | Hetzner Cloud (OpenAPI spec, `api.hetzner.cloud/v1`) | DigitalOcean (API v2 reference, `api.digitalocean.com/v2`) | SSD Nodes (`ssdnodes.com/api-docs`, `api.ssdnodes.com`) |
| --- | --- | --- | --- |
| Auth | `Authorization: Bearer` project token | `Authorization: Bearer` token | `Authorization: Bearer` token |
| Regions | `GET /locations` | `GET /v2/regions` | none |
| Plans and prices | `GET /server_types`: `prices[]` per location, `price_monthly.net/gross` strings | `GET /v2/sizes`: `price_monthly`, `price_hourly`, `regions` | none |
| Operating systems | `GET /images?type=system` | `GET /v2/images?type=distribution` | `GET /operating-systems` (shown only) |
| SSH keys | `GET/POST /ssh_keys`, `DELETE /ssh_keys/{id}` | `GET/POST /v2/account/keys`, `DELETE /v2/account/keys/{id}` | none |
| Create | `POST /servers`: `name`, `server_type`, `image`, `location`, `ssh_keys`, `user_data` (32 KiB), `labels` | `POST /v2/droplets`: `name`, `size`, `image`, `region`, `ssh_keys`, `user_data` (64 KiB), `tags` | **not available** |
| Find by marker | `GET /servers?label_selector=` | `GET /v2/droplets?tag_name=` | `GET /servers` (paged `page_id`) |
| Details | `GET /servers/{id}` | `GET /v2/droplets/{id}` | `GET /servers/{id}`: `state`, `ip`, `operatingsystem`, `cpu`, `mem`, `disk` |
| Renewal | not applicable (hourly, monthly cap) | not applicable | `nextduedate`, `billingcycle` on `GET /servers` |
| Power | `POST /servers/{id}/actions/reboot`, `poweroff`, `poweron`, `shutdown` | `POST /v2/droplets/{id}/actions` with `type` `reboot`, `power_off`, `power_on`, `shutdown` | `POST /servers/{id}/action/{start\|stop\|restart}` |
| Idempotency key | **none documented**; server names are unique per project (`409 uniqueness_error`) | **none documented**; names are not unique | n/a |
| Rate limits | 3600/hour per project, `RateLimit-*` headers | 5000/hour and 250/minute, `ratelimit-*` headers | 2000/day, 100/hour, 5/minute |

Deliberately not wrapped: server deletion on every provider (Deploy never cancels a subscription; Phase 3
constraint), and the SSD Nodes root password, reinstall, console and snapshot-restore endpoints (they reveal
credentials or destroy data).

## 3. Design decisions

**Adapters (`providers.py`).** One interface: `check`, `catalog` (regions, plans with monthly price, images),
`servers`, `server`, `find`, `ensure_ssh_key`, `create`, `power`. Each adapter declares what it supports and
refuses the rest. The HTTP transport is injected, so unit tests and CI use recorded mocks (`provider_mocks.py`)
and never reach a provider. The transport verifies TLS, refuses redirects, caps response size and time, and
only talks to the adapter's fixed base URL.

**Credentials.** A token is submitted once through an operator form, forwarded by the dashboard over the
controller socket, sealed to the controller's box key and the recovery key, and never returned by any view.
Views show only the connection's name, provider and last check. Only the controller process opens it; the
dashboard and browser never hold it. Provider egress is from the controller container, which already has
egress for Access signing keys and bootstrap SSH.

**Catalog cache.** Regions, plans and images are fetched by an explicit operator refresh and cached. Pages never
trigger provider calls.

**Spending.** A purchase is a *provisioning intent*:

1. **Quote.** The operator chooses connection, region, plan, image, server ID, environment and customer. The
   controller prices it from the cached catalog and checks the budget: purchases must be enabled, the plan's
   monthly price must be within the per-server limit, and committed monthly spend plus this plan must be
   within the monthly limit.
2. **Approve.** A separate approval types the amount: `APPROVE 4.51 EUR/MONTH northwind-prod`. The amount and
   the plan are re-checked at approval and again when the job runs; a catalog price change voids the approval.
3. **Create.** The controller job registers the server, issues the onboarding key, generates the host key,
   then creates the server with a deterministic name and an intent marker (Hetzner label, DigitalOcean tag).

Purchasing is off by default and needs two switches: the console setting and `PROVIDER_PURCHASES=enabled` in
the controller's environment. Development, CI and the preview never set the variable.

**Duplicate-purchase prevention.** Provider APIs have no idempotency key, so Deploy provides it:

- one intent per server ID (unique index), and one active intent per connection and name;
- the job looks up the intent marker before every create and adopts a server it finds instead of buying again;
- the state moves to `creating` in a committed transaction before the request is sent. A lost response or an
  interrupted worker leaves the intent `uncertain`, never `approved`, so nothing retries the purchase;
- `uncertain` is resolved only by **Check with provider**, which looks up the marker. Found: adopted. Not
  found: the intent fails and the operator must quote and approve again;
- Hetzner additionally rejects a second server with the same name.

**Host key without trust on first use.** The controller generates the server's Ed25519 host key and passes it in
cloud-init `ssh_keys` with `ssh_deletekeys` and no generated keys, so the fingerprint is pinned before the server
exists. User data is readable from the provider's metadata service on the server, so for these servers the
bootstrap ends with a new `hostkeys` step that replaces the host keys; Deploy never uses SSH to that server again.

**Server classification and ownership.** Each server gets an owner (Vlyntro or a customer), an environment
class (production, demo, development, shared), a monthly cost, a currency and a renewal date. Provider servers
take their cost from the plan and their renewal from SSD Nodes' `nextduedate` where available.

**Maintenance.** A server in maintenance receives no new demos, deployments or promotions. Reboot, power off
and power on are controller jobs with a typed confirmation, available only for servers linked to a provider
that supports them, and refused while the server runs a production instance unless it is in maintenance.

**Customer economics.** Revenue per customer (monthly, currency, renewal), cost of dedicated servers in full and
of shared servers split by instance count, and the estimated margin. These are planning estimates and are
labelled so.

## 4. Release blocker carried into this phase

**PostgreSQL uncertain commit in the staged restore swap** (`backup_agent.restore_action`). The swap renames the
live database aside and the staged one into place in one transaction through `psql`. If `psql` raises after the
server committed (the exec session dies, the client times out, the container stops), `done['database']` stays
`False`. The rollback then skips renaming the databases back and skips the row-count proof, the error path
drops the staging name, and the job reports *rolled back; the data is as it was before* while the live
database is the restored copy. The same class of uncertainty exists for the rollback's own rename.

Fix (Stage 5, built): after a failed or uncertain rename, never infer the outcome from the
exception. Read `pg_database` and decide from which names exist: committed, not committed, or unknown. Unknown
ends as `needs review` with every copy kept. Regression tests cover each failure point.

This remains a **release blocker until independently verified**, whatever the tests say. Phase 5 does not relax any
existing gate: restores still need a pre-restore point, staged activation and a separate go-live.

## 5. Stages

Each stage is a self-contained, tested series of commits. This session can push only one branch, so they share
one stacked draft pull request, with each stage's commits separable into their own pull request on request.

| Stage | Content | Tests |
| --- | --- | --- |
| 0 | This plan; the restore blocker recorded in release readiness | — |
| 1 | `providers.py` adapters (Hetzner, DigitalOcean, SSD Nodes, manual), transport, sealed connections, catalog cache | Adapter contract tests against mocks, credential isolation (no view returns a token) |
| 2 | Provisioning intents, budgets, spending approval, duplicate prevention, auto-registration and pinned onboarding | Spending approval, budget, kill switch, lost response, interrupted worker, adoption, Hetzner uniqueness |
| 3 | Server ownership and classification, maintenance, provider power operations, SSD Nodes discovery and renewals, customer revenue, costs and margins | Ownership, maintenance gating, power confirmation, margin arithmetic |
| 4 | Navigation (Overview, Servers, Applications, Customers, Deployments, Backups, Activity, Settings) and console pages for providers, provisioning and costs; five-skill UI review; screenshots | Console tests, application lifecycle acceptance against the harness |
| 5 | Restore uncertain-commit fix | Failure at every point of the swap and rollback |
| 6 | Deployment wizard on the package path: approved packages, websites and custom applications as packages, server choice including a newly provisioned one, environment, domain, limits, database and backup policy | Wizard validation, end-to-end on the reference package |
| 7 | Application management: deployment history, logs, updates and rollback by digest, environment variables, domains and certificates, cloning a development environment, archiving | Lifecycle acceptance on disposable containers |

GitHub repositories enter as packages: CI in the application's repository builds digest-pinned images and
publishes `vlyntro-package.json`; Deploy never builds on a server.

The five UI/UX skills used for review: `frontend-design`, `emil-design-engineering`,
`make-interfaces-feel-better`, `web-design-guidelines` and `accessibility-review`.

## 6. Out of scope

Purchasing servers, connecting real provider accounts, enrolling or rebooting real servers, DNS changes,
changes to Cloudflare Access, merging, and releasing images. CI stays on the Mac Studio worker only.

## 7. Stages 6 and 7: applications

Built on the package path, not beside it. Every application is a packaged instance and every change is an agent
action in the existing queue.

| Requirement | How |
| --- | --- |
| One-click deployment wizard | `app-deploy`: choose a package, customer, environment, server, domain, size and backups; one request queues `provision`, then the controller advances DNS, HTTPS and health, and backups on its own (`applications.pump`). Production starts staged; go-live is typed. |
| GitHub repositories | `source-connect` reads `vlyntro-package.json` at the commit a branch or tag resolves to (`GET /repos/{owner}/{repo}/commits/{ref}`, then `contents/{path}?ref=<sha>`). The manifest must name that repository as its source; images stay digest-pinned and built by the repository's CI. `source-refresh` registers a new version. Private repositories take a sealed fine-grained token. |
| CRM and website templates | Package `category` (`crm`, `website`, `app`) decides the project prefix (`crm-`, `site-`, `app-`; `demo-` and `dev-` by environment). [Website template](packages/website.json); the Vlyntro CRM package is unchanged. |
| Existing or new VPS | Any online server whose root-owned policy accepts the prefix, or a server being bought: the deployment waits and starts when it comes online. |
| Secrets | `configure`: only variables the package declares as `supply`, sealed to the server, never shown again. The contract keeps supplied values production-only. |
| Update, rollback | `upgrade` by digest with a pre-deploy recovery point; migrations run forward; a failed update puts the previous files back and starts them. Rollback runs the previous images without migrating; data goes back only through a restore. |
| Clone | A development copy on the same server from the latest recovery point. The source's backup credentials never leave the server that holds them, production-supplied values and the gate are not copied, outbound is off, there is no egress, and the source keeps its repository. |
| Archive | Stops the application behind a paused notice; volumes and backups stay. Production needs a recovery point from the last 24 hours. |
| DNS, HTTPS, health | Connected Cloudflare zones get an A record (`GET /zones?name=`, `GET` and `POST /zones/{id}/dns_records`); an existing record is accepted only if it already points at the server and is never changed or deleted. Other domains show the record to add and wait for it. `health-check` connects from the server to the proxy with the hostname's SNI, verifies the certificate (public CAs, or the proxy's local CA on test servers) and requests the package's health path. |
| Resources, backups | Size scales the package's default limits (half, default, double); exact limits stay under Resources. Backups daily or every six hours; production cannot turn them off. |

New agent actions (`configure`, `upgrade`, `health-check`) and prefixes (`dev-`, `site-`, `app-`) are in the bootstrap
policy for new servers. Existing servers keep their root-owned policy until its owner adds them.

## 8. Status

| Stage | Status | Evidence |
| --- | --- | --- |
| 0 Plan, blocker recorded | Done | This document; [release readiness](../release-readiness.md) |
| 1 Provider adapters and connections | Built | `providers.py`, `infrastructure.py`; `test_providers.py` |
| 2 Purchases under spending approval | Built | `test_provisioning.py` |
| 3 Ownership, maintenance, power, margins | Built | `test_infrastructure.py` |
| 4 Navigation and console pages | Built; five-skill review applied | `pages_infra.py`, `console.py`; console tests; [security notes](security-review.md) |
| 5 Restore uncertain-commit fix | Built and exercised on real PostgreSQL; **remains a release blocker until independently verified** | `backup_agent.rename_outcome`; `StagedRestoreTests`; cases A to C in `ops/verify-backups.py` |
| 6 Deployment wizard, GitHub, DNS | Built | `applications.py`, `pages_apps.py`; `test_applications.py`; `ops/verify-applications.py` |
| 7 Application management | Built | Same; development copy in `ops/verify-backups.py` |

The acceptance tests run on disposable Docker on the Mac Studio worker. GitHub and Cloudflare are in-process
stand-ins shaped like their documented responses; no real provider, GitHub or Cloudflare API was called.

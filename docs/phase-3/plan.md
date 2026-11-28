# Phase 3 audit and implementation plan

Status: in development on `claude/vlyntro-deploy-phase-3-nnbxa1`, stacked on
PR #2 (`codex/phase-2-control-plane`). No production server, DNS record or
live workload is changed by this phase.

## 1. Audit of the current platform

Sources reviewed: `main` (PR #1, merged), PR #2 (open draft, eight commits,
hosted CI green), `docs/server-audit.md`, `docs/phase-2.md`, all Python
modules, Compose files, systemd unit, CI workflow and verification scripts.
Baseline on this branch: 33 unit tests pass, and the PR #2 Docker rehearsal
(`ops/verify-operations.py`) passes against a disposable local daemon.

### What exists and is worth keeping

| Area | Implementation | Keep as |
| --- | --- | --- |
| Host inventory | `collect_host.py` runs from cron, reads Docker metadata through explicit inspect templates (no `.Config.Env`), probes allowlisted HTTPS endpoints, publishes an atomic 0640 snapshot. | The agent's collection library. |
| Web origin | `app.py`, stdlib HTTP, no Docker socket, read-only root filesystem, strict CSP with no script source, CSRF bound to the Access assertion, exact `Origin` check. | The dashboard process. |
| Identity | `access.py` verifies Cloudflare Access RS256 assertions with issuer, audience, `type=app` and exact email roles. Fails closed when JWKS is unreachable. | Unchanged. Reused by the gateway. |
| Privileged path | `executor.py` + `runtime.py`: Unix socket, independent JWT verification, typed actor-bound confirmation, single worker, persistent journal, interrupted/uncertain outcomes held for review, Compose fingerprint pinning, hard-protected projects. | The controller's queue and approval model, and the agent's fixed operation library. |
| Recovery | PostgreSQL 17 logical dumps, idle-volume tar, checksummed manifest, restore verified in network-disabled containers in CI. | The backup data plane. |
| CI | Hosted Linux job with isolated Docker tests; owner-only Mac Studio job gated by a variable. | Mac Studio worker only (rootless Docker), with the fleet, Demo-to-Production and backup acceptance tests. |

### Gaps against the Phase 3 objective

1. **Single host.** The dashboard reads one local snapshot and `Monitor`
   rejects a host change. Server registration stores a pending row that can
   never connect.
2. **Root-equivalent process handles web requests.** The executor parses
   dashboard requests and holds Docker group membership in the same process.
   A request-handling defect is a host-root defect.
3. **Fingerprint blocks managed edits.** `compose_sha256` hashes the raw
   resolved configuration, so any Deploy-managed change (resource limits,
   release digests) invalidates approval of the whole project.
4. **Job uniqueness is per project name**, which collides when the same
   project exists on a source and a destination during migration.
5. **Backups stay on the same VPS**, unencrypted at rest, capped at 1 GiB. The
   journal is mutable and lives on the managed host.
6. **No resource governance.** Managed applications have no declared limits.
   Restart counts, OOM kills, process counts, network and volume sizes are not
   collected. There is no history beyond the latest sample.
7. **Migration is a single database row** (source, destination).
8. **No client project registry** for Compose workloads. The lifecycle states
   in `app.py` only apply to the legacy Dokploy inventory.
9. **Single-page UI** with anchors and no charts, forecasts or per-server views.
10. **Capacity evidence.** vlyntro-dev is 1 vCPU / 1.6 GiB with swap in use.
    ArcSales has not been audited by this repository, so its workload is an
    unknown that blocks its migration sign-off.

## 2. Architecture decision: outbound agents

| Option | Credentials held centrally | Inbound exposure on managed servers | Blast radius of a compromised control plane | Verdict |
| --- | --- | --- | --- | --- |
| Extend the Phase 2 executor to reach remote hosts over SSH (Coolify/Dokploy model) | SSH keys with Docker access to every server | SSH from the control plane | Root on every server | Rejected |
| Run the Phase 2 executor on each server and expose its socket through a tunnel | Access service tokens | A privileged API per server | Any action the remote executor accepts | Rejected |
| **Outbound agent per server, signed pull-based commands, local policy** | Only public keys | None | Only actions each server's own local policy allows on its approved projects | **Selected** |

The selected model keeps every useful Phase 2 property and moves it to the
right side of the trust boundary:

- The **controller** (Phase 2 `executor.py`, extended) owns the queue,
  approvals, journal, scheduler, metrics and alerts. In agent mode it has no
  Docker access and runs in a locked-down container.
- Each **agent** (`agent.py`) is the only root-equivalent component. It
  initiates every connection, verifies controller-signed commands against a
  pinned key, checks its own root-owned policy, executes fixed `runtime.py`
  operations, and reports signed results.
- The **gateway** (`gateway.py`) is a stateless HTTP relay on a separate
  service-token-only Access hostname. It forwards signed envelopes to the
  controller's agent socket. It never sees an operator identity.
- The local Phase 2 deployment keeps working: `executor.py` without agent
  configuration still executes in-process exactly as before.

## 3. Components to deliver

| Module | Responsibility |
| --- | --- |
| `protocol.py` | Canonical JSON, Ed25519 envelopes with domain separation, controller command signatures, replay protection (time window + strictly increasing sequence + nonce), enrollment proof. |
| `vault.py` | Chunked STREAM AEAD (ChaCha20-Poly1305) with per-file data keys wrapped to multiple X25519 recipients. Truncation, reordering and header tampering are detected. |
| `fleet.py` | Server registry, enrollment codes, revocation, heartbeat, telemetry ingest, command queue, per-server snapshots. |
| `metrics.py` | Time series (raw 48 h, 15-minute rollups 35 days, 6-hour rollups 400 days), range queries, linear capacity forecasts. |
| `resources.py` | Resource specs, validation, aggregate capacity and budget analysis, override rendering, fingerprint v2, recommendations from measurements, previews. |
| `alerts.py` | Configurable rules, pending/firing/resolved lifecycle, acknowledgements, signed webhook notifications. |
| `offsite.py` | Storage backends: local directory, controller relay, S3-compatible (SigV4). |
| `backups.py` | Backup policies, schedules, GFS retention, verification and restore-test records, Deploy self-backup. |
| `migration.py` | Fourteen-stage migration state machine with approval gates, singleton guard, DNS and rollback plans, decommission recommendations. |
| `lifecycle.py` | Client project registry, kinds (internal tool, client production, demo), transitions, structured templates, delete safeguards. |
| `releases.py` | GitHub OIDC verification, digest-pinned release requests, release history and rollback. |
| `isolation.py` | Isolation audit from telemetry (privilege, networks, published ports, Docker socket mounts, shared volumes). |
| `agent.py`, `gateway.py` | Processes described above. |
| `pages.py`, `charts.py` | Multi-page server-rendered dashboard and inline SVG charts (no JavaScript). |

## 4. Non-negotiable constraints carried into the design

- No endpoint accepts shell, YAML or Compose text from the web. Every
  mutation is a named action with a structured, schema-validated payload that
  the agent renders itself. Fixed argv lists only; no `shell=True`.
- Two independent allow decisions for every action: the controller's central
  policy and the agent's local root-owned policy. The agent's policy cannot be
  widened remotely.
- Declarative Compose is the source of truth. Resource limits and release
  digests live in Deploy-managed override files listed in the project's
  Compose file set, so plain `docker compose up` reproduces them.
- Production cutover, DNS changes, destructive operations and source shutdown
  require an explicit approval gate plus typed confirmation. Permanent delete
  additionally requires an archived project, a verified offsite backup, a
  passed restore test and an elapsed hold period.
- DNS is never written. VPS subscriptions are never cancelled.
- Every privileged event is appended to a hash-chained journal that is
  included in the encrypted offsite self-backup.

## 5. Delivery sequence

Delivered as one stacked pull request with self-contained, individually
tested commits (this session may push only one branch; each commit can be
split into its own PR on request):

1. Plan and architecture (this document).
2. Signed protocol and encryption vault.
3. Fleet registry, telemetry, metrics, agent, gateway, extended collector.
4. Declarative resource management with preview and rollback.
5. Alerts, offsite stores, backup policies, restore tests, self-backup.
6. Migration engine, client lifecycle, releases and CI integration.
7. Multi-page dashboard with charts, five-skill UI/UX review, screenshots.
8. Docker end-to-end fleet rehearsal wired into CI.
9. Security review, deployment and disaster recovery runbooks, the Vlyntro Dev
   and ArcSales migration checklist.

## 6. Out of scope for this phase

Enrolling real servers, installing agents on vlyntro-dev, ArcSales or
vlyntro-core-01, writing to the shared Caddy, Cloudflare DNS changes, live
migration, merging, and deploying the new topology. These are approval steps
in the deployment runbook.

## 7. Direction change: Demo-to-Production first

Mid-phase, the owner set the product's primary purpose: provision, demonstrate,
sell, deploy and manage custom CRMs for customers, with the acceptance test
"create a customer demo, close the sale, register a dedicated VPS and promote
the CRM into production through the dashboard without manually editing server
configuration or running SSH commands". Generic infrastructure features were
re-scoped to what that workflow needs.

Reading `kingnazz/vlyntro-crm`, `Vlyntro/DavidsFlooring-CRM-VPS` and
`kingnazz/summitcrm-alpha` shaped the design: three independent single-tenant
codebases (Prisma and Drizzle), none with runtime branding, seed tagging, a
global outbound switch or selective export. Hence a thin
[package contract](package-contract.md), Deploy-enforced demo safety (no
egress, no production secrets, access gate) and a clean-start promotion that
always works.

## 8. Status at the end of this phase

| Area | Status |
| --- | --- |
| Signed agents, fleet registry, telemetry, metrics, gateway | Built and tested |
| Declarative resource limits with preview and rollback | Built; apply and rollback verified on real containers |
| Package contract, packaged instances, managed proxy routes | Built; verified with a reference CRM |
| One-click demos, credentials, expiry, CRM events | Built and tested |
| VPS onboarding over a pinned one-time SSH session | Built; verified against a disposable sshd target |
| Guided Promote to Production with rollback | Built; the full journey passes `ops/verify-demo-to-production.py` |
| Multi-page dashboard, desktop and iPhone | Built; five-skill review applied |
| Architecture, security review, runbooks, migration checklist | Written |
| Independent security review of the agent side | 15 findings: 14 fixed with regression tests, 1 accepted design limit |
| Encrypted offsite backups, restore tests, controller self-backup | Built in Phase 4 ([plan](../phase-4/plan.md)) |
| Alert thresholds and notifications | **Not built** (alerts are derived on page load) |
| Digest releases with GitHub OIDC, generic full-copy migration | **Not built** (designed; checklist covers the manual steps) |

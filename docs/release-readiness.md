# Seattle migration readiness

**Decision: hold the production cutover.** Seattle is prepared at the OS level. The Mac Studio suites are green and TITAN is retaining current ArcSales backups. Production enrollment, replacement recovery safety, and workload-level restore rehearsals still need evidence.

Audited November 26 Pacific / November 27 UTC. All source-server and TITAN checks were read-only. The Seattle work was limited to base packages, SSH, the firewall and socket-directory preparation.

## Pull requests and verification

| Change | Verified result |
| --- | --- |
| [PR #5](https://github.com/kingnazz/vlyntro-deploy/pull/5) | Already merged at `2f07cd5`. The workflow uses the repository-scoped Mac Studio Linux ARM64 runner without a paid hosted fallback. |
| [PR #2](https://github.com/kingnazz/vlyntro-deploy/pull/2) | Reconciled with main at `7b7294e`. Preview, Cloudflare Access and isolated Compose operations and recovery passed. [Mac Studio run](https://github.com/kingnazz/vlyntro-deploy/actions/runs/45960890257) |
| [PR #3](https://github.com/kingnazz/vlyntro-deploy/pull/3) | Reconciled with PR #2. All four jobs passed on the Mac Studio at `d3fcba7`. [Mac Studio run](https://github.com/kingnazz/vlyntro-deploy/actions/runs/45966197752) |

- **Unit and access.** 115 tests passed, including signing, replay handling, policy, package validation and backup controls. The HTTPS preview and unsigned-origin rejection passed. A fresh production Compose stack started and the dashboard, gateway and a fixture host agent connected to its Unix sockets.
- **Operations.** The Compose rehearsal exercised discovery, logs, start, stop, restart, redeploy, backup, archive and resume. It restored a fixture PostgreSQL row and a persistent file to separate isolated targets.
- **Migration acceptance.** The reference CRM demo stayed gated and isolated. The suite exercised signed sales events, pinned SSH bootstrap, encrypted selective transfer, owner approvals, HTTPS activation and demo retirement.
- **Backup acceptance.** The suite exercised per-repository access and append-only checks, restore with verified attachment bytes and PostgreSQL counts, retention, controller and replacement-server recovery, and an S3-compatible secondary. The NAS, customer servers and data were disposable fixtures.

The CI investigation added the missing Python venv package to the Mac worker, corrected permissions for the production Compose state and sockets, and replaced the volume dry run with a restore and byte verification. Subsequent runner fixes handled the worker's private umask, interrupted test projects, registry readiness and Ubuntu Compose's handling of a disabled health check. PRs #2 and #3 remain open. The combined branch should be reviewed before either lands.

## Seattle VPS

`vlyntro-core-01` is an amd64 Ubuntu 26.04.1 LTS host with 4 vCPUs, about 15 GiB usable RAM and about 296 GiB free at the initial check. Docker 29.1.3 and Compose 2.40.3 are installed. Docker, SSH and Fail2ban are active. I verified a new pinned-host root session with the existing key after disabling password and keyboard-interactive SSH and enabling default-deny UFW with TCP 22 allowed. There were zero containers at verification.

`/etc/vlyntro-deploy` is root-only. The systemd-tmpfiles rule recreates `/run/vlyntro-deploy` at boot with UID 10001, group `docker` and mode `2750` so the controller and host agent can share a socket. The application, agents and tunnel await release and configuration.

## Source server inventory

| Host | Current evidence | Recovery work |
| --- | --- | --- |
| Vlyntro Dev | Six active Compose projects. Vlyntro CRM and Summit use PostgreSQL 17. DFCRM has its own PostgreSQL 16, web, worker, backup service and storage. Shared Caddy, the Access stack and the private preview also run here. About 11 GiB free and 511 MiB swap in use during audit. Vlyntro CRM health, proposals and invoices passed. The Summit origin returned the expected 401. DFCRM's containers were healthy, while its public HTTPS health probe failed TLS. | Preserve the proxy, Deploy state and preview CA if in scope. Inventory DFCRM and decide its destination before announcing the consolidation scope. Verify Vlyntro CRM off-host restore, Summit database and attachments, and DFCRM database and storage. Root-only backup jobs and off-host configuration were outside the SSH account's visibility. |
| ArcSales VPS | ArcSales runs API, frontend, procurement-document service, PostgreSQL 16 and Redis 7. Coffee World and Vlyntro Agents share the host. The ArcSales API was healthy and public HTTPS returned 200. About 13 GiB free at audit time. | Resolve procurement-document storage, shared host dependencies and outbound singleton ownership. Rehearse with mail and external integrations suppressed and rebuild the queue with fresh Redis. Include both environment files and test decrypting settings. |

## ArcSales and TITAN

The read-only [ArcSales PR #135 audit](https://github.com/kingnazz/ArcSales/pull/135) ran over the existing SSH connection. ArcSales has pre-deploy and nightly local dumps in addition to the off-host pull. The VPS prepares a consistent export at 11 p.m. Pacific with up to five minutes of jitter and retains three generations. TITAN pulls the read-only rsync module over SSH on TCP 2222 at 11:30 p.m.

DSM showed **Sales-VPS successful at 11:30:06 p.m. Pacific on November 26**, **27 retained versions**, and the next pull at 11:30 p.m. on November 27. The saved setup record specifies 30 daily, eight weekly and 12 monthly versions, with a minimum of 10. The corresponding VPS generation `20261127T070405Z` held four logical database dumps, Redis persistence, both ArcSales environment files, host files and nine container images. The state archive measured 97,643,353 bytes and matched the manifest SHA-256. Earlier records document a November 1 NAS file restore and separate isolated database restores. A fresh full application restore from an ABB version remains outstanding.

TITAN reported DSM 7.2.2-72806 Update 10, installed Container Manager, and a healthy Volume 1 with 3.6 TB free of 40 TB. The separate `vlyntro-backups` share and the three tailnet-only listeners are planned in the [Synology runbook](phase-4/runbook-synology.md) and [integration specification](phase-4/synology-integration-spec.md). The plan preserves the existing ABB store, TCP 2222 pull, schedules and retention. Current Snapshot Replication/immutability and Tailscale TUN readiness still need verification. Size the prospective quota after accounting for ABB growth, and confirm backup and maintenance windows across the other ABB jobs. The current Deploy scheduler uses elapsed intervals rather than a wall-clock backup window.

## Independent review and release blockers

| Priority | Finding and disposition |
| --- | --- |
| High | **Fence the old agent during replacement recovery.** `recover()` rotates the NAS password before moving the repository mapping. During the gap the old source still has the active mapping and the backup credential builder can issue it the new password. Revoke and block dispatch to the old agent before rotation, handle interrupted recovery without reissuing credentials, and prove this with an online-source regression test. Treat external fencing as mandatory for a live recovery until fixed. [Recovery and dispatch](../backups.py) |
| High | **Harden partial SSH bootstrap.** Remote key removal occurs near the end of the bootstrap's SSH step. The controller erases its stored private key after an error or timeout, which cannot confirm removal of the corresponding public key on the host. Later Ubuntu drop-ins can also lose to an earlier password-authentication directive. Require effective SSH policy verification and explicit cleanup or a provider-console recovery procedure after a partial run. Seattle's separate key-only policy was verified directly. [Bootstrap implementation](../onboarding.py) |
| High | **Prove production restore safety.** The live restore path stops services and drops the destination database before loading the selected dump. A failure can leave the instance down with a partial restore. The disposable test restores as the database superuser and isolates the network. Verify complete restores into fresh staging, design a rollback or swap with a validated pre-restore point, and verify outbound suppression before enabling operator recovery. [Agent restore implementation](../backup_agent.py) |
| Release | **Produce release artifacts and configure the controller.** Build and record linux/amd64 digests for Deploy and the backup server, validate the Cloudflare Access and service-token paths with the production configuration, and escrow the recovery key and controller credentials. Use the dedicated Mac worker for verification. |
| Rollout | **Package and rehearse the real workloads.** The Vlyntro CRM example still uses placeholder digests. ArcSales and Summit require application packages or separately accepted full-copy procedures. Confirm whether DFCRM and the other co-hosted services are moving. Measure recovery time and validate per-table counts, attachments, login, workers and rollback in isolation. |
| Rollout | **Validate TITAN on the real tailnet.** Confirm available immutable snapshots or an independent object-locked copy, reserve capacity, verify private TLS and the controller-only maintenance and registrar paths, and verify the existing ABB task after any authorized integration. Repeat isolated restores before relying on the new layer. |

Production DNS records and workloads were left in place. No live migration or source-server shutdown occurred. No open PR was merged and no production release was published.

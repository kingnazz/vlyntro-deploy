# Release readiness: Phases 2 to 4 and the Seattle migration

Status on 2026-11-27. Nothing has been merged, deployed or changed on any production server, the NAS, the
tailnet or DNS. Every item marked **approval** needs the owner's go-ahead at the time.

The Seattle migration means consolidating vlyntro-dev and ArcSales onto **vlyntro-core-01** (SSD Nodes,
Seattle). The steps are in the [migration checklist](phase-3/migration-checklist.md).

## Pull requests

| PR | Branch | State | What it needs |
| --- | --- | --- | --- |
| #5 | `ci/mac-studio-only` | Merged into `main` | Nothing. This is the CI everything else now follows. |
| #2 | `codex/phase-2-control-plane` into `main` | Draft. Its workflow still uses hosted runners and conflicts with `main`. | It becomes mergeable once #3 is merged into it (recommended order below). |
| #3 | `claude/vlyntro-deploy-phase-3-nnbxa1` into #2's branch | Draft. Reconciled with `main`. | Owner review, then a green run on the Mac worker. |
| #4 | `codex/migrate-python-verification` into `main` | Draft, superseded | Close it. Its only change routes CI to the Mac with a GitHub-hosted fallback; `main` already runs Mac-only through #5. With the fallback removed, nothing is left. |

### Recommended merge order (approval at each step)

1. Review #3. It contains all of #2, `main` (with #5) and Phases 3 and 4.
2. Approve #3 with a GitHub review. Under #5's trigger rules, the Mac worker then runs all four jobs on exactly
   the approved commit.
3. Merge #3 into `codex/phase-2-control-plane`.
4. #2 now holds the reconciled workflow and merges into `main` without conflicts. Merge it after its own run on
   the worker passes.
5. Close #4 as superseded by #5.

If #2 must land on its own first, reconcile it the same way:

- merge `main` into its branch;
- take this branch's `.github/workflows/verify.yml` without the `demo-to-production` and `backups` jobs;
- bring over `ops/docker-netns.sh`, the `runtime.DOCKER_SOCKET` constant and the `ops/verify-operations.py`
  changes from this branch.

## What this pass changed (no new features)

- **CI follows #5.**
  - The workflow keeps #5's trigger gate, runner check and concurrency rules exactly.
  - The Phase 2, 3 and 4 jobs move onto the Mac worker, one after another. Each runs only if the gated first job
    succeeded, and still runs when an earlier acceptance job failed.
  - The hosted jobs and `sudo` are gone.
- **Rootless Docker.**
  - `ops/docker-netns.sh` runs an acceptance test inside the rootless daemon's user and network namespaces.
    There it reaches container addresses and can remove files written by container users. On rootful Docker it
    runs the command unchanged.
  - Production code still pins `/var/run/docker.sock`. It is now one constant (`runtime.DOCKER_SOCKET`), which only
    the tests repoint at the runner's socket.
  - The test VPS takes the Docker socket's group as it sees it.
  - The bootstrap's proxy publishes no host ports when onboarding is set to `publish: none`. Only the API sets
    this, for isolated test servers; real servers still publish 80 and 443. Rootless Docker cannot bind ports
    below 1024.
- **Stability.**
  - A failed bootstrap no longer leaves the proxy behind: its cleanup is registered before the bootstrap starts.
  - Test containers are removed with their anonymous volumes, so a long-lived worker does not fill up.
  - All three acceptance scripts refuse to run unless the Docker host is disposable: a GitHub-hosted runner, or
    `VLYNTRO_DISPOSABLE_DOCKER=1`, which only the Mac jobs set.
- **Found by the first runs on the worker** (ARM64, Ubuntu's Docker packages, umask 0077) and fixed:
  - **Product: deployments failed on Ubuntu's Compose.** Compose 2.40.3, as packaged by Ubuntu 24.04, fails
    `up --wait` with "has no healthcheck configured" for a service that disables an inherited healthcheck. The
    reference CRM's worker does exactly that. The agent now starts services and checks the same rule (running,
    and healthy where a healthcheck exists) through the Engine, so a server's Compose version cannot fail a
    go-live. This matters for servers onboarded with their existing Docker, such as vlyntro-dev and ArcSales.
  - **File modes followed the builder's umask.**
    - The registrar's account files now get 0640 explicitly.
    - The reference CRM image fixes its code's modes; under 0077 its user could not read `/app/crm.py`.
    - The backup server image fixes its modes the same way.
    - The test directories shared with the VPS get 0755 explicitly.
  - **Test-only fixes.**
    - A unit test no longer needs a reachable Docker daemon.
    - The test registry is retried until it answers.
    - Each acceptance run first removes what an interrupted run left. A cancelled CI job is killed before its
      cleanup, and the worker's daemon outlives the job.
    - When an agent reports "Docker command failed", the acceptance tests print the Docker command and the CLI's
      error.
- **Docs.**
  - The README, Phase 2 and Phase 3 CI sections now match #5.
  - The [Synology runbook](phase-4/runbook-synology.md) and the
    [integration specification](phase-4/synology-integration-spec.md) now target TITAN and keep Active Backup
    for Business unchanged.

## Verification

| Check | Where | Result |
| --- | --- | --- |
| Unit suite (113 tests) | Sandbox | Pass |
| Demo-to-Production acceptance | Sandbox, rootless Docker 29 as an unprivileged user, through `ops/docker-netns.sh` | Pass |
| Backup and disaster recovery acceptance, including the isolation attacks | Same | Pass |
| Compose operations rehearsal (Phase 2) | Same | Pass |
| Preview check | Mac worker, `main` run 45957488597 (PR #5) | Pass |
| Unit suite, preview and Access checks | Mac worker (Docker 29.1.3 and Compose 2.40.3 from Ubuntu 24.04, no Buildx, umask 0077) | Pass since `5c5bff5` |
| Compose operations rehearsal, Demo-to-Production and backup acceptance | Mac worker | **Pass:** all four jobs green in run 45965029415 (commit `bd112f5`) |
| Earlier worker runs | Mac worker | Each failure was fixed and is listed under "Found by the first runs on the worker" |

The sandbox is x86-64; the worker is ARM64. Every image the tests pin by digest (`restic/restic:0.18.1`,
`restic/rest-server:0.14.0`) is a multi-architecture index that includes arm64. Images such as PostgreSQL and
Caddy are resolved by tag at run time.

## Production rollout checklist

Run the sections in order. Stop at any failed check.

### A. Release

- [ ] **approval** Merge in the order above, each merge after a green run on the Mac worker.
- [ ] Publish the Deploy image and the backup server image for **linux/amd64** and record their digests. See
      blocker 3: TITAN is x86-64, core-01 almost certainly is, and the worker builds arm64.
- [ ] Generate the offline recovery keypair and store the private half in the password manager
      ([deployment runbook](phase-3/runbook-deployment.md#0-prerequisites)).

### B. Controller on vlyntro-core-01

- [ ] **approval** Cloudflare: keep the existing `deploy.vlyntro.com` Access application with MFA and add
      `agents.vlyntro.com` with Service Auth ([deployment runbook](phase-3/runbook-deployment.md#1-cloudflare-approval)).
- [ ] **approval** First boot and self-onboarding of core-01 (deployment runbook, sections 2 and 3).
- [ ] Check: the dashboard is reachable only through Access, and core-01 reports in **Servers**.

### C. TITAN (the RS3617xs+)

- [ ] Before any change, record Active Backup for Business's tasks, schedules, retention, shared folder size and
      network paths. Note which devices reach TITAN and on which ports.
- [ ] Confirm the DSM and Snapshot Replication versions, that Container Manager is offered, and whether the
      RS3617xs+ supports immutable snapshots ([runbook section 0](phase-4/runbook-synology.md#0-prerequisites)).
- [ ] **approval** Create the shared folder `vlyntro-backups` with a quota that leaves room for ABB's growth
      (section 1).
- [ ] **approval** Set up snapshots for `vlyntro-backups` only (section 2).
- [ ] **approval** Tailscale on TITAN (section 3). Merge the tailnet policy, with `tests` entries for ABB's
      existing paths.
- [ ] Issue the TLS certificate and install the backup server (sections 4 and 5).
- [ ] **approval** Add the two DSM firewall rules, with no other rule changed (section 6).
- [ ] Check: the runbook's port checks pass, and one manual ABB backup task succeeds afterwards.

### D. Connect Deploy (runbook section 7)

- [ ] Enter the three NAS addresses, the pinned restic image and the failure webhook. Pick a backup window outside
      ABB's.
- [ ] **Back up Deploy now**, then store the controller's recovery credentials in the password manager.
- [ ] **approval** Add the `backup` section to the agent policy of any server onboarded before Phase 4.
- [ ] Check: the controller's recovery point appears. A test webhook is delivered and its signature verifies.

### E. Seattle migration (per app: Summit, Vlyntro CRM, ArcSales)

- [ ] Prepare and rehearse as in the [migration checklist](phase-3/migration-checklist.md), sections 1 and 2.
- [ ] Each packaged instance on core-01 is protected at provisioning. Wait for **three passed restore tests**
      before the cutover, and before retiring any older backup.
- [ ] **approval** Cut over (migration checklist, section 3). Deploy takes a pre-migration recovery point before
      export, transfer and import.
- [ ] Keep existing ABB backups and the source servers' own dumps running throughout. Retiring any of them is a
      separate approval after the rollback window.

## Blockers before the Seattle migration

| # | Blocker | Kind | What clears it |
| --- | --- | --- | --- |
| 1 | CI on the Mac worker. **Cleared:** all four jobs pass on the Mac worker (run 45965029415). Keep the VM on one concurrent job. | Done | None. Rerun on every change, as the trigger rules already do. |
| 2 | PRs #2 and #3 are unreviewed drafts; #4 is open. | Hard | Owner review, then the merges and the close listed above. |
| 3 | No workflow publishes the Deploy or backup server images. A build on the ARM64 worker would not run on TITAN (x86-64) or, almost certainly, on core-01. | Hard | Owner decision: add a publish job that cross-builds for `linux/amd64` on the worker (it has no Buildx today: install Buildx and QEMU on the VM), or build on a trusted amd64 machine and record the digests. Confirm core-01's architecture. |
| 4 | The live ArcSales audit has not run: this session has no SSH access to the VPS or TITAN. | Hard for ArcSales | Run the read-only `deploy/backup-audit.sh` from ArcSales PR #135, then fill in the integration specification's open questions. |
| 5 | ArcSales has no Deploy package, and Phase 4 protects only packaged instances. Adopting an unpackaged project is specified but not built. | Hard for ArcSales | Package ArcSales (migration checklist, section 1). Until then its existing backups (ABB and the pre-deploy dumps) stay its protection. |
| 6 | Moving a live, unpackaged app onto core-01 is a manual dump and restore. | Known, planned | Follow migration checklist sections 2 and 3. Protection starts as soon as the packaged instance is provisioned. |
| 7 | TITAN is unverified for this design: DSM and Snapshot Replication versions, Container Manager, immutable snapshot support on the RS3617xs+, Tailscale in TUN mode, ABB's network paths. | Hard for offsite backups | Runbook sections 0 and 3, checked on the device. Without immutable snapshots, use the object-locked S3 secondary for the ransomware backstop. |
| 8 | Tailscale tags, grants and the DSM firewall are not covered by tests. CI uses a private Docker network. | Soft | The runbook's checks, run on the real tailnet. |
| 9 | `pg_restore` runs as the database superuser. A server compromised before a backup could plant SQL in its own recovery points. | Accepted risk, needs sign-off | Choose recovery points from before a compromise; restore tests run with no network. A non-superuser restore is a follow-up ([security review](phase-4/security-review.md#residual-risks)). |
| 10 | The offline recovery key and the controller's recovery credentials do not exist yet. | Hard | Rollout sections A and D. |

Nothing here needs a production change to diagnose. Blocker 1 is cleared; 2 and 3 remain on the release path; 4, 5 and 7 gate
ArcSales and offsite backups; the rest are sign-offs.

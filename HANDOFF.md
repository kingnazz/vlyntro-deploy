# Handoff: Vlyntro Deploy Phase 6 to production

For the operator (Codex on the Mac Studio) who deploys with the existing pinned SSH identity. This repository never
holds or transfers private keys, and nothing below weakens Cloudflare Access, the agent policy or SSH hardening.

**December 10, 2026, 06:20 UTC: production runs `phase-5.21`** (commit `c93b290`), with `phase-5.19` as the
rollback target. See [Release record: phase-5.21](#release-record-phase-521) at the end of this file. The sections
below are kept as the Phase 6 procedure; the December 4 note that follows is historical.

**Phase 7 (production releases of repository applications)** is released in `phase-5.17` but switched off: no
production agent has opted in, so **Promote to production** refuses on every server. See
[docs/phase-7](docs/phase-7/README.md) and its [rollout notes](docs/phase-7/rollout.md) for the opt-in and the
disposable-server rehearsal that comes first.

**December 4, 2026, 11:47 a.m. Pacific — rollout held before production or staging changes.** A pinned SSH probe
on `vlyntro-core-01` found `phase-5.4`, commit `1b9918f3148b305f5afbc2d4e9bb96b1b0b0e38b`, on the
controller, dashboard, and both gateways. The live AMD64 image reference is
`vlyntro-phase5-deploy@sha256:6c60c6b1e27d6e02ff60a19e4b5f3015c3db4c41ba3b03d539ea985421bdcfd4`.
The remediation below preserves the candidate image and uses the exact live image for rollback. See the
[preflight record](docs/phase-6/rollout.md) for gate evidence before changing the server.

## Release

| Item | Value |
| --- | --- |
| Pull requests | [#11](https://github.com/kingnazz/vlyntro-deploy/pull/11) (Phase 6.1) then [#12](https://github.com/kingnazz/vlyntro-deploy/pull/12) (Phase 6.2), merged into `main` in that order. |
| Candidate commit | `a084925c5e8e4d2fa982f57090b72fe152fe4c91` (`main`, merge of #12), version `phase-5.5`. |
| Candidate images | `ghcr.io/kingnazz/vlyntro-deploy@sha256:da3369263279aa6e151902bbd5fa1aebea227ae3c412e3a172044992dca06bde`<br>`ghcr.io/kingnazz/vlyntro-backup-server@sha256:30a5e3a29dd9fa25fa4300e7fbe4091e9d1af2eb720f5f679a857069cd73a412`<br>Published by **Build Linux AMD64 images** ([run 47296804430](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47296804430)); each is a manifest list checked to contain `linux/amd64`. |
| CI | **Verify** on the same `main` commit, on runner `vlyntro-deploy-mac-studio`, all four jobs green. Do not deploy a digest whose commit's Verify run is not green. |
| Schema | No `user_version` change since `1b9918f3`; Phase 6 adds tables only. The previous image opens the same database. |
| Compose | `compose.fleet.yaml` gains two controller variables (`VLYNTRO_REPOSITORY_POLICY`, empty means repository hosting is off; `VLYNTRO_APPLICATION_NAMESPACE`, default `apps.vlyntro.com`). |

## Gates (all must hold before step 6)

| Gate | State |
| --- | --- |
| Docker DNS in CI (rootless resolver) | Fixed in #11 (`c9150ad`, `fc74901`); the AMD64 Next.js build passed on the Mac Studio. |
| PostgreSQL uncertain-commit restore, fail-closed rollback | Independently verified ([review](docs/phase-6/recovery-gate-review.md)); nine real-PostgreSQL cases passed on the Mac Studio. |
| Verify green on the candidate `main` commit | Done: run 47296804475, all four jobs green. |
| Off-host backup of Deploy taken and verified | Blocked. The configured repository is the lab backup container on core-01. No secondary is configured and `/root/stage.env` is absent. |
| Staged candidate on a restored copy passes `stage.sh check` | Pending a verified off-host restore. |
| Rollback rehearsed on staging | Pending. `stage.sh rollback` uses the exact local image in a detached network namespace with only the migrated copy mounted. |
| Staging Access application and hostname | Owner: needed only for the signed-in walk-through in step 4. Without it, step 4's automated checks still run and the walk-through happens on production in step 7 with the rollback ready. |

## Commands

Run from the reviewed rollout checkout on the Mac Studio. `core-01` stands for the existing pinned SSH
connection to `vlyntro-core-01`. The rollout checkout supplies the scripts and the candidate Compose file. The
published candidate image remains pinned to `a084925c`.

### 0. Identify the candidate

```bash
git fetch origin
CANDIDATE_COMMIT=a084925c5e8e4d2fa982f57090b72fe152fe4c91
git merge-base --is-ancestor "$CANDIDATE_COMMIT" origin/main
git diff --exit-code "$CANDIDATE_COMMIT" HEAD -- compose.fleet.yaml
gh run list --repo kingnazz/vlyntro-deploy --workflow verify.yml --commit "$CANDIDATE_COMMIT" --json databaseId,conclusion
gh run list --repo kingnazz/vlyntro-deploy --workflow release.yml --commit "$CANDIDATE_COMMIT" --json databaseId,conclusion
gh run view 47296804430 --repo kingnazz/vlyntro-deploy --log |
  grep -oE 'ghcr.io/kingnazz/vlyntro-[a-z-]+:[0-9a-f]{40}@sha256:[0-9a-f]{64}' |
  sed -E 's/:[0-9a-f]{40}@/@/' | sort -u
export CANDIDATE_IMAGE=ghcr.io/kingnazz/vlyntro-deploy@sha256:da3369263279aa6e151902bbd5fa1aebea227ae3c412e3a172044992dca06bde
```

The rollout scripts run from the reviewed checkout. Step 3 requires the image's OCI revision to equal
`CANDIDATE_COMMIT`. Deploying a later candidate requires its own digests and green Verify run.

### 1. Inspect production (read-only)

```bash
ssh core-01 'DEPLOY_PROJECT=vlyntro-deploy-phase5 bash -s' < ops/rollout/probe.sh > probe-before.txt
ssh core-01 "docker inspect vlyntro-deploy-phase5-controller-1 --format \
  '{{index .Config.Labels \"com.docker.compose.project.working_dir\"}} {{index .Config.Labels \"com.docker.compose.project.config_files\"}} {{index .Config.Labels \"com.docker.compose.project.environment_file\"}}'"
ssh core-01 "sudo grep '^DEPLOY_IMAGE=' /etc/vlyntro-deploy/phase5/fleet.env"
```

Record `PRODUCTION_IMAGE` and `PRODUCTION_REVISION` from the live probe. For the observed rollback image, the
local digest is also the full Docker image ID. Validation checks the full reference, local image ID, OCI revision,
`linux/amd64`, and the running image of all four Deploy services.

### 2. Off-host backup of Deploy (and the applications)

1. Confirm the repository is hosted independently of `vlyntro-core-01`. The lab container on core-01 does not meet
   this gate. Use the approved [Synology destination](docs/phase-4/runbook-synology.md) or an already approved
   off-host repository. The root-only escrow stays on the target host.
2. Dashboard → **Backups → Back up Deploy now**. Confirm a fresh snapshot in **Vlyntro Deploy itself**. Record its
   recovery point ID as `RESTORE_SNAPSHOT` after verifying it exists in the off-host repository.
3. Verify each production CRM's off-host recovery point from the last 24 hours. Use its established backup runbook
   for a CRM that is managed separately from Deploy.
4. Verify the controller point by restoring it into fresh staging with the checked rollout files from step 3.
   Run the following as root in `/root/vlyntro-phase6-rollout`.

```bash
set -a; . /root/stage.env; set +a
ops/rollout/stage.sh restore
```

Expect `PASS journal chain verified` and `PASS controller identity restored and matches live production`.
`/root/stage.env` (root-owned, mode 0600) sets `CANDIDATE_IMAGE`, `CANDIDATE_COMMIT`, `PRODUCTION_IMAGE`,
`PRODUCTION_REVISION`, `RESTORE_SNAPSHOT`, and `DR_DIR`. Use a root-owned mode 0700 `DR_DIR` with escrowed
`repository` and `password` files (mode 0600 or 0400). It also sets `ACCESS_TEAM`, `STAGE_ACCESS_AUDIENCE`,
`ACCESS_VIEWERS`, `ACCESS_OPERATORS`, `STAGE_ORIGIN`, `STAGE_CSRF_SECRET` and, for a separate staging tunnel,
`STAGE_TUNNEL_TOKEN_FILE`. When the off-host repository is a tailnet name (TITAN), set `STAGE_RESTORE_NETWORK` to a non-internal user-defined bridge network such as `vlyntro-backup-egress`: Docker's default `bridge` cannot resolve MagicDNS names. The restore passes credentials over stdin to the unprivileged container and verifies
its restored controller identity against the live public key.

### 3. Put the candidate files and image on the server

Copy the reviewed `compose.fleet.yaml`, `compose.stage.yaml`, and `ops/rollout/` into a separate root-owned 0700
checkout tree at `/root/vlyntro-phase6-rollout`. Leave the live Compose files in `/opt/vlyntro-deploy-phase5` in place.
Pull the digest using authorized read-only GHCR access (or the approved December 1 artifact transfer path with
verified release identity). The imported reference must resolve to the published digest, OCI revision and platform.
Prepare the optional staging-only tunnel image locally before starting staging with `--pull never`.

```bash
ssh core-01 "docker image inspect $CANDIDATE_IMAGE --format \
  '{{index .Config.Labels \"org.opencontainers.image.revision\"}} {{.Os}}/{{.Architecture}}'"
```

From the reviewed checkout on the server with `/root/stage.env` exported, run `ops/rollout/switch.sh check`.
It verifies the exact Docker images, the running service labels, and the four-file Compose configuration without
changing production. Run the step 2 restore with these files before staging.

### 4. Stage on the restored copy

Run from `/root/vlyntro-phase6-rollout` with `/root/stage.env` exported.

```bash
ops/rollout/stage.sh up
ops/rollout/stage.sh check
```

Expect `PASS` for `runs_candidate`, `observe_only`, `clean_start`, `anonymous_refused`, and
`production_unchanged`. With a separate staging Access application, also walk the signed-in acceptance list in
[the rollout record](docs/phase-6/rollout.md). Mutations must be refused with "observe-only staging controller".
Without that application, run the automated checks with distinct staging settings and no tunnel. Signed-in operator
and viewer acceptance remains part of step 7.

### 5. Rehearse rollback on staging

```bash
ops/rollout/stage.sh rollback
ops/rollout/stage.sh destroy
```

`rollback` first checks that the candidate opened the copied database, then stops only the staging project. The exact
live image initializes the old fleet controller against the migrated database in a one-shot container with `--network
none`, no worker, no agent listener and no published RPC. It verifies the database, journal, identity, anonymous refusal,
and unchanged production containers. All rollback checks must pass. Then type `DESTROY vlyntro-deploy-stage` to remove
the staging copy and its production-derived identity. If a check fails, stop the rollout and clean up the copy.

### 6. Promote (owner approval required)

From `/root/vlyntro-phase6-rollout` with `/root/stage.env` exported, after all previous gates and owner approval:

```bash
ops/rollout/switch.sh promote
```

The script preserves a checksummed copy of the environment and base Compose file at
`/etc/vlyntro-deploy/phase5/phase6-rollback`. It uses project `vlyntro-deploy-phase5` with the live protected
environment and these files in order: `compose.fleet.yaml`, `compose.seattle.yaml`, `compose.prod-agent.yaml`,
`compose.prod-dashboard.yaml`. It starts only `dashboard`, `controller`, `gateway`, and `gateway-production` with
`--no-deps --no-build --pull never`. An unsuccessful switch restores the saved files and restarts the previous image.
Take the after probe from the Mac Studio.

```bash
ssh core-01 'DEPLOY_PROJECT=vlyntro-deploy-phase5 bash -s' < ops/rollout/probe.sh > probe-after.txt
```

### 7. Acceptance on production (within 15 minutes, else roll back)

1. `curl -sI https://deploy.vlyntro.com/` from outside: `302` to the Cloudflare Access login; certificate valid for
   `deploy.vlyntro.com` (`openssl s_client -connect deploy.vlyntro.com:443 -servername deploy.vlyntro.com`).
2. Sign in as an operator and as a viewer; anonymous access is refused.
3. Footer shows the candidate commit and version.
4. **Servers**: every server Online, fresh reports within two minutes, same capabilities as in `probe-before.txt`.
5. **Applications**: every CRM shows the same status, version, domains and history; their health checks pass.
6. **Backups**: latest recovery points and the Deploy self-backup listed as before.
7. `diff <(grep -v '^# probe' probe-before.txt) <(grep -v '^# probe' probe-after.txt)`: only the four `vlyntro-deploy-phase5`
   services change. The tunnel and every CRM container, image and state are identical.

### 8. Rollback

From `/root/vlyntro-phase6-rollout` with `/root/stage.env` exported:

```bash
ops/rollout/switch.sh rollback
```

The script checks the saved files, restores the previous image on all four services through the same Compose overlays,
and verifies the running image. Take `probe-rollback.txt` with `DEPLOY_PROJECT=vlyntro-deploy-phase5` and repeat step 7
against `PRODUCTION_IMAGE`. If the controller database itself is damaged, follow the
[disaster recovery runbook](docs/phase-3/runbook-disaster-recovery.md) with the verified off-host snapshot.

## Application hosting: what is proven and what is not

Proven on disposable infrastructure in CI (`ops/verify-applications.py`, `ops/verify-backups.py`,
`ops/verify-operations.py`):

| Capability | Evidence |
| --- | --- |
| GitHub repository selection and review | Connect a repository; review a branch and directory against the pinned workflow policy (Phase 6). |
| Next.js deployment | Verified AMD64 release, staged behind the gate on its own internal network. |
| React/Vite deployment | Static Vite site, SPA fallback, 404 for missing files. |
| Automatic DNS and HTTPS | Cloudflare record created, certificate issued, health passed. |
| Custom domain | Manual-DNS environment waits on the exact record, then DNS, HTTPS and health. |
| Environment variables and secrets | Write-only secrets reach only the container; runtime variables for staged repository apps; build-time names refused. |
| Logs and health | Recent logs; on-demand health check through HTTPS. |
| Update and rollback | Packages 1.0.0 → 1.1.0 → 1.0.0; repository apps to a newly reviewed commit and back. |
| Archive | Paused notice, volumes kept, unarchived behind the same gate. |
| Persistent storage and backups | Customer volumes in recovery points; staged restore with digests and row counts; fail-closed rollback. |

### Application hosting limits and rollout status

- **Permanent deletion** of an application from the dashboard (agent `teardown` exists; archive is the supported path).
- **Application-consistent scheduled backups for SQLite apps** (use Archive → Back up now → Unarchive; see below).
- The disposable production demonstrations are pending. Both reference release artifacts identify candidate
  `a084925c5e8e4d2fa982f57090b72fe152fe4c91` and `linux/amd64`.
  - Next.js: `ghcr.io/kingnazz/vlyntro-deploy-nextjs-reference@sha256:f994b8b4ad6104e94eab40759e47784b297946bb85e985fe0f69bf6edf2c82b3`. [Next.js release](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47296804433)
  - React/Vite: `ghcr.io/kingnazz/vlyntro-deploy-static-reference@sha256:975110e24a8dc67513773f17a6347d3ea9461e414d413edb4e0d1f995ff0b7f0`. [React/Vite release](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47296804510)

## VlyntroBot (bot.vlyntro.com)

The December 4 preflight found VlyntroBot PR #9 open at `389e2ce5` with four passing checks. Its manifest
still sets `RELEASE_PUBLIC_KEY` as `supply` for production only. The registry allowlist, read-only credentials
for any private image, and signed release staging remain pending. [PR #9](https://github.com/Vlyntro/VlyntroBot/pull/9)

Before the first deployment, follow [VlyntroBot hosting](docs/phase-6/vlyntrobot-hosting.md).

1. **Image source:** add `ghcr.io/vlyntro/` to `packages.registries` in `/etc/vlyntro/agent-policy.json` and under
   Settings → Server onboarding; read-only `docker login ghcr.io` as `vlyntro-agent` if the image is private.
2. **Backups:** take database recovery points with **Archive → Back up now → Unarchive**. A live backup of its WAL-mode
   SQLite was reproduced corrupt; stopped backups restored exactly.
3. **Staging uploads:** pin `RELEASE_PUBLIC_KEY` as a manifest `value` (VlyntroBot PR), stage it as a gated demo, and
   upload through the gate with `X-Vlyntro-Upstream-Authorization` (Deploy change in #12). Production uses the same
   image digest after the staged signed release passes.
4. Deploy **only signed, approved** releases. Do not deploy VlyntroBot PR #9 until it is merged and its image digest
   is published by its own CI.

## Remaining gates

- Confirm fresh off-host controller and CRM recovery points. The current controller backup points to the same VPS,
  and a separate destination and root-only escrow are needed for the restore.
- Verify the candidate digest on the target, pass staging acceptance and rehearse the exact rollback image. If using a
  staging Access application, confirm its separate hostname and audience.
- Obtain owner approval only after the backup, staging and rollback gates pass. Signed-in operator and viewer
  acceptance remains required within the production window.

## Release record: phase-5.5

| Item | Value |
| --- | --- |
| Merged | [#11](https://github.com/kingnazz/vlyntro-deploy/pull/11) as `fefd960`, then [#12](https://github.com/kingnazz/vlyntro-deploy/pull/12) as `a084925`, December 4, 2026. |
| Pre-merge gate | [Run 47294144949](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47294144949) on `9e4e749`, runner `vlyntro-deploy-mac-studio`: Python and packaging, Isolated Compose operations and backup restore, Demo-to-Production acceptance, Backup and disaster recovery acceptance all green. Merging #12 produced the same tree (`0d7c928`). |
| Verify on `main` | [Run 47296804475](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47296804475) on `a084925`: all four jobs green on `vlyntro-deploy-mac-studio`. |
| Release | [Run 47296804430](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47296804430) on `a084925`, version `phase-5.5`. |
| `vlyntro-deploy` | `ghcr.io/kingnazz/vlyntro-deploy@sha256:da3369263279aa6e151902bbd5fa1aebea227ae3c412e3a172044992dca06bde` |
| `vlyntro-backup-server` | `ghcr.io/kingnazz/vlyntro-backup-server@sha256:30a5e3a29dd9fa25fa4300e7fbe4091e9d1af2eb720f5f679a857069cd73a412` |
| Live rollback target | `phase-5.4`, commit `1b9918f3148b305f5afbc2d4e9bb96b1b0b0e38b`, local image `vlyntro-phase5-deploy@sha256:6c60c6b1e27d6e02ff60a19e4b5f3015c3db4c41ba3b03d539ea985421bdcfd4`. Rollback rehearsal pending. |

Fixes found by the Mac Studio gate on the way (all in #12): the static reference's `serve.mjs` was unreadable under
the runner's umask 0077; a gated app received an empty `Authorization` header (now none unless the client sends
`X-Vlyntro-Upstream-Authorization`); the static reference's demo memory limit was too small under emulation.

## Release record: phase-5.13

Promoted December 8, 2026 at 06:23 UTC with owner approval, after the gates below. Operator and viewer acceptance
passed within the 15-minute window.

| Item | Value |
| --- | --- |
| Merged | [#17](https://github.com/kingnazz/vlyntro-deploy/pull/17) (dashboard redesign, usage charts and 30-day health) as `279ee1e`, then [#18](https://github.com/kingnazz/vlyntro-deploy/pull/18) (metric rollups from the controller tick) as `360e8f9`. Both commits labelling the reference apps as release 2 (`465aa06`, `d628a1e`) are included. |
| Verify on `main` | [Run 47994873819](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47994873819) on `360e8f9`: all four jobs green on `vlyntro-deploy-mac-studio`. |
| Release | [Run 47994873958](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47994873958) on `360e8f9`, version `phase-5.13`. |
| `vlyntro-deploy` | `ghcr.io/kingnazz/vlyntro-deploy@sha256:daca1f97ec17ce8afa84a3fead847fadc37ded5bbd3ad075b9b6579fdd79554f`, checked on the target for OCI revision `360e8f9` and `linux/amd64`. |
| `vlyntro-backup-server` | `ghcr.io/kingnazz/vlyntro-backup-server@sha256:e0d2a232e02d0984dae503b8e5fcccd9a28af429baf1feaf6566f758d0131b8f` (published; the backup server on TITAN was not changed). |
| Schema and Compose | No schema change and no Compose file change since `a084925`. |
| Off-host backup | Fresh controller recovery point `6d2df66d` on the TITAN repository, taken by the owner before staging. The vlyntro-crm off-host dump succeeded at 04:36 UTC the same day. |
| Staging | `stage.sh restore` passed journal chain (386 entries) and identity. `stage.sh check` passed `runs_candidate`, `observe_only`, `clean_start`, `anonymous_refused` and `production_unchanged`. |
| Rollback rehearsal | `stage.sh rollback` with the exact `phase-5.5` image passed controller start, journal and identity, anonymous refusal and unchanged production. The staging copy was destroyed. |
| Promotion | `switch.sh check` then `switch.sh promote`. Only the four Deploy services changed in the probe diff; the tunnel and every application container were identical. Public `302` to Cloudflare Access, certificate valid. All four servers reported within seconds. |
| Live rollback target | `phase-5.5`, commit `a084925c5e8e4d2fa982f57090b72fe152fe4c91`, `ghcr.io/kingnazz/vlyntro-deploy@sha256:da3369263279aa6e151902bbd5fa1aebea227ae3c412e3a172044992dca06bde`. Saved pair at `/etc/vlyntro-deploy/phase5/phase6-rollback`; the earlier `phase-5.4` pair is kept as `phase6-rollback.phase-5.4-20261206`. |

Found on the way:

- **Metric rollups never ran in production.** Only tests and the preview called `Metrics.rollup()`, so ranges past
  48 hours were empty and raw samples were never pruned (3.2 million rows over 7.4 days). Fixed in #18. On the
  first production tick the controller wrote 241,243 rollups and pruned raw samples to 48 hours.
- **`switch.sh promote` saves a fresh rollback pair only when none exists.** Move the previous release's
  `phase6-rollback` directory aside before promoting the next release, or the check refuses with "saved environment
  does not match the recorded rollback reference". The refusal happens before any change.
- **The controller self-backup holds `control.db` only,** not `metrics.db`, so staging cannot exercise charts. The new
  usage views were also rendered offline, with the candidate image and `--network none`, against a copy of
  production's databases; all of them rendered.
- **The candidate image is private on GHCR.** It was pulled on the target with a short-lived `read:packages` login,
  and `docker logout` left `/root/.docker/config.json` empty.

## Release record: phase-5.17

Promoted December 8, 2026 at 18:19 UTC on the owner's instruction. There was no independent review of #21 or #22
before the merge. Operator acceptance passed within the 15-minute window; viewer sign-in was not checked.

| Item | Value |
| --- | --- |
| Merged | [#21](https://github.com/kingnazz/vlyntro-deploy/pull/21) (Phase 7 production releases) as `7cf8355`, then [#22](https://github.com/kingnazz/vlyntro-deploy/pull/22) (Mac Studio runner kit, not applied) as `d00635a`. Also carries [#20](https://github.com/kingnazz/vlyntro-deploy/pull/20) (Connect GitHub). |
| Verify on `main` | [Run 48124633934](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48124633934) on `d00635a`: all four jobs green on `vlyntro-deploy-mac-studio`. |
| Release | [Run 48124633929](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48124633929) on `d00635a`, version `phase-5.17`. |
| `vlyntro-deploy` | `ghcr.io/kingnazz/vlyntro-deploy@sha256:5cfdf74dc0eb9701ddb837352e7098715a39d9ed0c195f2ea705d3c85f84fa4e`, checked on the target for OCI revision `d00635a` and `linux/amd64`. |
| `vlyntro-backup-server` | `ghcr.io/kingnazz/vlyntro-backup-server@sha256:4a4f78b1860378f2667a280a77e831e753875348c159da015258bc57083bacfc` (published; the backup server on TITAN was not changed). |
| Schema and Compose | Additive: table `production_releases` and index `production_release_state` (`user_version` 8). `compose.fleet.yaml` gains `VLYNTRO_PRODUCTION_NAMESPACE` (#21) and the two Connect GitHub variables (#20), all empty by default. |
| Off-host backup | Fresh controller recovery point `3744d46c` on the TITAN repository, taken with **Back up Deploy now** before staging. |
| Staging | `stage.sh restore` passed journal chain (404 entries) and identity. `stage.sh check` passed `runs_candidate`, `observe_only`, `clean_start`, `anonymous_refused` and `production_unchanged`. |
| Rollback rehearsal | `stage.sh rollback` with the exact `phase-5.13` image passed controller start, journal and identity, anonymous refusal and unchanged production. The staging copy was destroyed. |
| Promotion | The `phase-5.5` pair was moved to `phase6-rollback.phase-5.5-20261208`, then `switch.sh check` and `switch.sh promote`. Only the four Deploy services changed in the probe diff; the tunnel and every application container were identical. Public `302` to Cloudflare Access, certificate valid. All four servers Online. **Production releases** lists none, and **Promote to production** reports that no production server accepts releases. No errors or restarts on the four services. |
| Live rollback target | `phase-5.13`, commit `360e8f94200cabaf95dc21b10d58ffae57953a77`, `ghcr.io/kingnazz/vlyntro-deploy@sha256:daca1f97ec17ce8afa84a3fead847fadc37ded5bbd3ad075b9b6579fdd79554f`. Saved pair at `/etc/vlyntro-deploy/phase5/phase6-rollback`. |

Found on the way: `/etc/vlyntro-deploy/phase5/.phase6-rollout.lock` is the `flock` file that `switch.sh` opens on every
run. It is always empty and needs no clean-up; the Phase 7 rollout notes called it stale by mistake.

## Release record: phase-5.19

Promoted December 9, 2026 at 04:51 UTC on the owner's instruction, after the gates below. Operator and viewer acceptance
passed within the 15-minute window.

| Item | Value |
| --- | --- |
| Merged | [#24](https://github.com/kingnazz/vlyntro-deploy/pull/24) (Phase 8: repository applications with PostgreSQL, migrations, workers and volumes) as `c72c6dc`, at its tested head `4a5f3ec`, where all four Verify jobs had passed. |
| Verify on `main` | [Run 48226505850](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48226505850) on `c72c6dc`: all four jobs green on `vlyntro-deploy-mac-studio`. The first attempt failed only in backup and disaster recovery acceptance, on a restic lock race that is fixed in the pull request that adds this record. Rerunning that job passed. |
| Release | [Run 48226505794](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48226505794) on `c72c6dc`, version `phase-5.19`. |
| `vlyntro-deploy` | `ghcr.io/kingnazz/vlyntro-deploy@sha256:ef8dea781dfacd1c6b5a4b2647b9ac1077fbbff24a2e7e8add5232d7e553a2a3`, checked on the target for OCI revision `c72c6dc` and `linux/amd64`. |
| `vlyntro-backup-server` | `ghcr.io/kingnazz/vlyntro-backup-server@sha256:e01afd25be18aa031bdc8e1510449f85d361760af06bbdc86bd8c59941f38031` (published; the backup server on TITAN was not changed). |
| Schema and Compose | No schema change and no Compose file change since `d00635a`. |
| Off-host backup | Fresh controller recovery point `87339ad4` on the TITAN repository, taken by the owner with **Back up Deploy now** before staging. |
| Staging | `stage.sh restore` passed journal chain (430 entries) and identity. `stage.sh check` passed `runs_candidate`, `observe_only`, `clean_start`, `anonymous_refused` and `production_unchanged`. |
| Rollback rehearsal | `stage.sh rollback` with the exact `phase-5.17` image passed controller start, journal and identity, anonymous refusal and unchanged production. The staging copy was destroyed. |
| Promotion | The `phase-5.13` pair was moved to `phase6-rollback.phase-5.13-20261208`, then `switch.sh check` and `switch.sh promote`. Only the four Deploy services changed in the probe diff; the tunnel and every application container were identical. Public `302` to Cloudflare Access. All four servers reported within seconds, with no errors in the Deploy logs. |
| Live rollback target | `phase-5.17`, commit `d00635a0b1f617738d1bb126d512b4656ba309ea`, `ghcr.io/kingnazz/vlyntro-deploy@sha256:5cfdf74dc0eb9701ddb837352e7098715a39d9ed0c195f2ea705d3c85f84fa4e`. Saved pair at `/etc/vlyntro-deploy/phase5/phase6-rollback`; `/root/stage.env.phase-5.17-20261209` keeps the previous staging settings. |

Phase 8 is released but dormant. Stateful applications need three things in a production agent's policy: a `backup`
section, `restore-offsite` allowed, and a backup repository for the application. The agent-side checks in
`instances.py`, `agent.py` and `runtime.py` reach a server only when its agent is updated, which is a separate,
owner-approved step. Stateful applications have not yet run on a real production agent; that needs a disposable-server
rehearsal first.

## Release record: phase-5.21

Promoted December 10, 2026 at 06:20 UTC on the owner's instruction, after the gates below. Operator and viewer
acceptance passed within the 15-minute window.

| Item | Value |
| --- | --- |
| Merged | [#26](https://github.com/kingnazz/vlyntro-deploy/pull/26) (restic waits for locks, and the phase-5.19 record) as `ebab46f`, then [#25](https://github.com/kingnazz/vlyntro-deploy/pull/25) (Node.js server profile: Express, Fastify, Hono, Koa) as `c93b290`, each at the head its Verify had passed. |
| Verify on `main` | [Run 48471941115](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48471941115) on `c93b290`: all four jobs green on the first attempt, including backup and disaster recovery acceptance. |
| Release | [Run 48471941119](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48471941119) on `c93b290`, version `phase-5.21`. |
| `vlyntro-deploy` | `ghcr.io/kingnazz/vlyntro-deploy@sha256:12b00eae40974633eab8315613b26fdbba14302648102b7cf597f5c1ed487761`, checked on the target for OCI revision `c93b290`, `linux/amd64` and version `phase-5.21`. |
| `vlyntro-backup-server` | `ghcr.io/kingnazz/vlyntro-backup-server@sha256:b39e20805fe861916801d524097f0c2dc5b8d5cb09d031c22986f45ef3902d55` (published; the backup server on TITAN was not changed). |
| Node.js reference | [Run 48471941081](https://github.com/kingnazz/vlyntro-deploy/actions/runs/48471941081) built and published `ghcr.io/kingnazz/vlyntro-deploy-node-reference` on the Mac Studio runner for the first time. It has not been reviewed, staged or promoted: an administrator must first approve `reference-node.yml` and allow that image prefix. |
| Schema and Compose | No schema change and no Compose file change since `c72c6dc`. |
| Off-host backup | Fresh controller recovery point `222d3a2f` on the TITAN repository, taken by the owner with **Back up Deploy now** before staging. |
| Staging | `stage.sh restore` passed journal chain (464 entries) and identity. `stage.sh check` passed `runs_candidate`, `observe_only`, `clean_start`, `anonymous_refused` and `production_unchanged`, with no errors in the staging logs. |
| Rollback rehearsal | `stage.sh rollback` with the exact `phase-5.19` image passed controller start, journal and identity, anonymous refusal and unchanged production. The staging copy was destroyed. |
| Promotion | The `phase-5.17` pair was moved to `phase6-rollback.phase-5.17-20261210`, then `switch.sh check` and `switch.sh promote`. Only the four Deploy services changed in the probe diff; the tunnel and every application container were identical. Public `302` to Cloudflare Access, CRM health `ok`, all four servers reporting within seconds, and no errors in the Deploy logs. |
| Live rollback target | `phase-5.19`, commit `c72c6dca67cd635b075e33dfe59561bd7c18e375`, `ghcr.io/kingnazz/vlyntro-deploy@sha256:ef8dea781dfacd1c6b5a4b2647b9ac1077fbbff24a2e7e8add5232d7e553a2a3`. Saved pair at `/etc/vlyntro-deploy/phase5/phase6-rollback`; `/root/stage.env.phase-5.19-20261210` keeps the previous staging settings. |

The lock wait from #26 is live on the controller, for its maintenance, self-backup and secondary copies. Its agent half,
and the agent-side Phase 8 checks, reach a server only when that server's agent is updated, which is still a separate,
owner-approved step.


# Handoff: Vlyntro Deploy Phase 6 to production

For the operator (Codex on the Mac Studio) who deploys with the existing pinned SSH identity. This repository never
holds or transfers private keys, and nothing below weakens Cloudflare Access, the agent policy or SSH hardening.

**December 4, 2026, 11:47 a.m. Pacific — rollout held before production or staging changes.** A pinned SSH probe
on `vlyntro-core-01` found `phase-5.4`, commit `1b9918f3148b305f5afbc2d4e9bb96b1b0b0e38b`, on the
controller, dashboard, and both gateways. The live AMD64 image reference is
`vlyntro-phase5-deploy@sha256:6c60c6b1e27d6e02ff60a19e4b5f3015c3db4c41ba3b03d539ea985421bdcfd4`.
The documented staging and rollback commands are incompatible with that target. See [the preflight record](docs/phase-6/rollout.md)
and **Remaining blockers** before running any of the commands that write to the server.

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
| Off-host backup of Deploy taken and verified | Pending. The pinned probe found no `/root/stage.env`. Fresh controller and CRM recovery points and an off-host restore are still required. |
| Staged candidate on a restored copy passes `stage.sh check` | Pending. `stage.sh restore` rejects the observed local production image reference. |
| Rollback rehearsed on staging | Blocked. The live `phase-5.4` controller lacks `--observe-only`, required by `compose.stage.yaml`. |
| Staging Access application and hostname | Owner: needed only for the signed-in walk-through in step 4. Without it, step 4's automated checks still run and the walk-through happens on production in step 7 with the rollback ready. |

## Commands

Run from a checkout of the candidate `main` commit on the Mac Studio. `core-01` stands for the existing pinned SSH
alias for vlyntro-core-01; replace it with that alias.

### 0. Identify the candidate

```bash
git fetch origin
CANDIDATE_COMMIT=a084925c5e8e4d2fa982f57090b72fe152fe4c91
git merge-base --is-ancestor "$CANDIDATE_COMMIT" origin/main && git checkout --detach "$CANDIDATE_COMMIT"
gh run list --repo kingnazz/vlyntro-deploy --workflow verify.yml --commit "$CANDIDATE_COMMIT" --json databaseId,conclusion
gh run list --repo kingnazz/vlyntro-deploy --workflow release.yml --commit "$CANDIDATE_COMMIT" --json databaseId,conclusion
gh run view 47296804430 --repo kingnazz/vlyntro-deploy --log |
  grep -oE 'ghcr.io/kingnazz/vlyntro-[a-z-]+:[0-9a-f]{40}@sha256:[0-9a-f]{64}' |
  sed -E 's/:[0-9a-f]{40}@/@/' | sort -u
export CANDIDATE_IMAGE=ghcr.io/kingnazz/vlyntro-deploy@sha256:da3369263279aa6e151902bbd5fa1aebea227ae3c412e3a172044992dca06bde
```

The candidate is pinned to the recorded release, not to the tip of `main`: every push to `main` publishes new images
(later commits so far change documentation only), and step 3 requires the image's revision label to equal
`CANDIDATE_COMMIT`. Deploying a later commit means recording its digests and green Verify run first.

### 1. Inspect production (read-only)

```bash
ssh core-01 'DEPLOY_PROJECT=vlyntro-deploy-phase5 bash -s' < ops/rollout/probe.sh > probe-before.txt
ssh core-01 "docker inspect vlyntro-deploy-phase5-controller-1 --format \
  '{{index .Config.Labels \"com.docker.compose.project.working_dir\"}} {{index .Config.Labels \"com.docker.compose.project.config_files\"}} {{index .Config.Labels \"com.docker.compose.project.environment_file\"}}'"
ssh core-01 "sudo grep '^DEPLOY_IMAGE=' /etc/vlyntro-deploy/phase5/fleet.env"
```

Record `PRODUCTION_IMAGE`, the working directory, the ordered Compose files, the project, and the env file. The
current project is `vlyntro-deploy-phase5` with working directory `/opt/vlyntro-deploy-phase5` and env file
`/etc/vlyntro-deploy/phase5/fleet.env`. Preserve the overlay order and `gateway-production` when reconciling the
promotion and rollback commands before resuming.

> **Rollout on hold.** Steps 2–8 below preserve the approved sequence. Resume when the staging and rollback
> commands have been reconciled with the production layout and exact rollback image recorded above.

### 2. Off-host backup of Deploy (and the applications)

1. Dashboard → **Backups → Back up Deploy now**. In **Vlyntro Deploy itself**, confirm a new snapshot with today's
   time and a verified journal.
2. For every production application (the CRMs), confirm a recovery point from the last 24 hours, or **Back up now**.
3. Prove the controller backup restores (this is also step 4's input):

```bash
ssh core-01 'sudo -i bash -c "cd $DEPLOY_DIR && set -a && . /root/stage.env && set +a && ops/rollout/stage.sh restore"'
```

Expect `journal chain verified` and `controller identity restored`. `/root/stage.env` (mode 0600) sets
`CANDIDATE_IMAGE`, `PRODUCTION_IMAGE`, `DR_DIR` (root-only directory with the escrowed `repository` and `password`
files), and the staging Access values `ACCESS_TEAM`, `STAGE_ACCESS_AUDIENCE`, `ACCESS_VIEWERS`, `ACCESS_OPERATORS`,
`STAGE_ORIGIN`, `STAGE_CSRF_SECRET` (and optionally `STAGE_TUNNEL_TOKEN_FILE`).

### 3. Put the candidate files and image on the server

```bash
ssh core-01 "cd $DEPLOY_DIR && cp -p compose.fleet.yaml compose.fleet.yaml.pre-phase6"
scp compose.fleet.yaml compose.stage.yaml core-01:$DEPLOY_DIR/
scp -r ops/rollout core-01:$DEPLOY_DIR/ops/
ssh core-01 "docker pull $CANDIDATE_IMAGE && docker image inspect $CANDIDATE_IMAGE \
  --format '{{index .Config.Labels \"org.opencontainers.image.revision\"}} {{.Os}}/{{.Architecture}}'"
```

The revision must equal `CANDIDATE_COMMIT` and the platform `linux/amd64`. If the server cannot pull from GHCR, use the
transfer route used on December 1 (`staging-export.yml`) and check the same two values after `docker load`.

### 4. Stage on the restored copy

```bash
ssh core-01 'sudo -i bash -c "cd $DEPLOY_DIR && set -a && . /root/stage.env && set +a && ops/rollout/stage.sh up && ops/rollout/stage.sh check"'
```

Every line must read `PASS` (`runs_candidate`, `observe_only`, `clean_start`, `anonymous_refused`,
`production_unchanged`). With a staging Access application, also walk the acceptance list below at `STAGE_ORIGIN`;
any change there must be refused with "observe-only staging controller".

### 5. Rehearse rollback on staging

```bash
ssh core-01 'sudo -i bash -c "cd $DEPLOY_DIR && set -a && . /root/stage.env && set +a && CANDIDATE_IMAGE=$PRODUCTION_IMAGE ops/rollout/stage.sh up && CANDIDATE_IMAGE=$PRODUCTION_IMAGE ops/rollout/stage.sh check"'
```

The previous image must start cleanly on the database the candidate just opened (proves the schema is backward
compatible). Then `stage.sh destroy` (type `DESTROY vlyntro-deploy-stage`): the copy holds the controller identity.

### 6. Promote (owner approval required)

```bash
ssh core-01 "sudo cp -p /etc/vlyntro-deploy/fleet.env /etc/vlyntro-deploy/fleet.env.pre-phase6"
ssh core-01 "sudo sed -i -e 's#^DEPLOY_IMAGE=.*#DEPLOY_IMAGE=$CANDIDATE_IMAGE#' -e \"s#^DEPLOYED_AT=.*#DEPLOYED_AT=\$(date -u +%Y-%m-%dT%H:%M:%SZ)#\" /etc/vlyntro-deploy/fleet.env"
ssh core-01 "cd $DEPLOY_DIR && sudo docker compose -p vlyntro-deploy --env-file /etc/vlyntro-deploy/fleet.env -f compose.fleet.yaml config --quiet"
ssh core-01 "cd $DEPLOY_DIR && sudo docker compose -p vlyntro-deploy --env-file /etc/vlyntro-deploy/fleet.env -f compose.fleet.yaml up -d --no-build --pull never dashboard controller gateway"
ssh core-01 'bash -s' < ops/rollout/probe.sh > probe-after.txt
```

Only `dashboard`, `controller` and `gateway` are recreated. The tunnel and every CRM Compose project are left alone.

### 7. Acceptance on production (within 15 minutes, else roll back)

1. `curl -sI https://deploy.vlyntro.com/` from outside: `302` to the Cloudflare Access login; certificate valid for
   `deploy.vlyntro.com` (`openssl s_client -connect deploy.vlyntro.com:443 -servername deploy.vlyntro.com`).
2. Sign in as an operator and as a viewer; anonymous access is refused.
3. Footer shows the candidate commit and version.
4. **Servers**: every server Online, fresh reports within two minutes, same capabilities as in `probe-before.txt`.
5. **Applications**: every CRM shows the same status, version, domains and history; their health checks pass.
6. **Backups**: latest recovery points and the Deploy self-backup listed as before.
7. `diff <(grep -v '^# probe' probe-before.txt) <(grep -v '^# probe' probe-after.txt)`: only the `vlyntro-deploy`
   dashboard, controller and gateway lines change; every CRM container, image and state is identical.

### 8. Rollback

```bash
ssh core-01 "sudo cp -p /etc/vlyntro-deploy/fleet.env.pre-phase6 /etc/vlyntro-deploy/fleet.env"
ssh core-01 "cd $DEPLOY_DIR && sudo cp -p compose.fleet.yaml.pre-phase6 compose.fleet.yaml"
ssh core-01 "cd $DEPLOY_DIR && sudo docker compose -p vlyntro-deploy --env-file /etc/vlyntro-deploy/fleet.env -f compose.fleet.yaml up -d --no-build --pull never dashboard controller gateway"
ssh core-01 'bash -s' < ops/rollout/probe.sh > probe-rollback.txt
```

The rollback is a digest swap: no data change is needed (no schema version change). Repeat the acceptance list
against `PRODUCTION_IMAGE`. Only if the controller database itself were damaged: restore it from the step 2 snapshot
with `backups.py restore-controller` per the [disaster recovery runbook](docs/phase-3/runbook-disaster-recovery.md).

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

## Remaining blockers

- Reconcile the stage restore image check and rehearse the exact `phase-5.4` rollback target in isolation. The image-name guard requires a GHCR reference, and the old controller cannot run the staging command as written. Preserve the observe-only requirement for the candidate and keep the rollback copy isolated from production.
- Reconcile steps 3, 6 and 8 with the live project, ordered Compose overlays, four Deploy services and protected env file. Subsequent attempts on the pinned SSH route timed out after the successful baseline probe.
- Verify fresh off-host controller and CRM recovery points. The root-only `/root/stage.env` was absent. Establish the approved escrow path and use it to verify the restored controller identity and journal.
- Confirm the separate staging Access application if using the signed-in staging walk-through. Signed-in operator and viewer acceptance remain required for production.
- Obtain owner approval for step 6 after the backup, staging and rollback gates pass.

## Release record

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

# Deploy rollout to deploy.vlyntro.com

**December 4, 2026 — rollout held during preflight.** The pinned SSH probe reached `vlyntro-core-01`.
The documented rollback rehearsal cannot run with the live image. See [HANDOFF.md](../../HANDOFF.md)
for the existing rollout procedure and the remaining gates.

## 1. Production and release evidence

| Check | Result |
| --- | --- |
| Live Deploy, pinned SSH at 11:47 a.m. Pacific | Controller, dashboard, `gateway`, and `gateway-production` all reported `phase-5.4`, commit `1b9918f3148b305f5afbc2d4e9bb96b1b0b0e38b`, platform `linux/amd64`, running with zero restarts. |
| Live image | `vlyntro-phase5-deploy@sha256:6c60c6b1e27d6e02ff60a19e4b5f3015c3db4c41ba3b03d539ea985421bdcfd4`. The December 1 [transfer](https://github.com/kingnazz/vlyntro-deploy/actions/runs/46769657037) exported the corresponding [published release](https://github.com/kingnazz/vlyntro-deploy/actions/runs/46768905760). |
| Live Compose | Project `vlyntro-deploy-phase5`, working directory `/opt/vlyntro-deploy-phase5`, protected env `/etc/vlyntro-deploy/phase5/fleet.env`. The controller, dashboard and production gateway record the files in this order: `compose.fleet.yaml`, `compose.seattle.yaml`, `compose.prod-agent.yaml`, `compose.prod-dashboard.yaml`. The running tunnel records the first two. |
| Candidate CI | [Verify run 47296804475](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47296804475) passed all four jobs on `vlyntro-deploy-mac-studio` at `a084925c5e8e4d2fa982f57090b72fe152fe4c91`. |
| Candidate registry images | [Release run 47296804430](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47296804430) pushed and checked both indexes for `linux/amd64`. Deploy `sha256:da3369263279aa6e151902bbd5fa1aebea227ae3c412e3a172044992dca06bde`; backup server `sha256:30a5e3a29dd9fa25fa4300e7fbe4091e9d1af2eb720f5f679a857069cd73a412`. The independent target-host pull and label check are pending. |
| Public baseline | TLS verified. `deploy.vlyntro.com` returned `302` to Cloudflare Access. `crm.vlyntro.com/api/health` reported app and database `ok`, release `1c5308c`. Proposals and Invoice returned `200`; Portal returned `307`. These are preflight observations. |

## 2. Gates before staging

| Gate | State |
| --- | --- |
| PostgreSQL uncertain-commit restore and fail-closed rollback | Verified independently. [Recovery gate review](recovery-gate-review.md) |
| Fresh off-host backup and restore | Pending. `/root/stage.env` was absent during the pinned probe. Backups, their destination and the escrowed restore input still need verification. |
| Staging restore and safe rollback | Blocked. `stage.sh` requires a `ghcr.io/kingnazz/vlyntro-deploy@sha256:…` reference for restore and staging. The live image uses a local digest reference. The [live controller source](https://github.com/kingnazz/vlyntro-deploy/blob/1b9918f3148b305f5afbc2d4e9bb96b1b0b0e38b/executor.py) predates `--observe-only`, which the staging Compose file passes to both images during the documented rehearsal. |
| Production and rollback Compose commands | Pending reconciliation with the live project, ordered overlays, `gateway-production` and protected env file. The example commands below are held for this topology. |
| Staging Access | Owner confirmation pending for a separate hostname and AUD if using the signed-in staging walk-through. |
| Owner promotion approval | Pending successful backup, staging and rollback gates. |

## 3. Staging in isolation

`compose.stage.yaml` and `ops/rollout/stage.sh` run the candidate beside production as project
`vlyntro-deploy-stage`. The controller runs `--observe-only` on a copy of production state restored from Deploy's
self-backup. It has no work loop, no agent socket, no gateway and refuses every change, so it cannot dispatch to
agents or call Cloudflare, providers or the backup server. Production's project, volumes, agent socket directory,
gateway, tunnel and hostname are never named.

```bash
sudo -i                                  # on vlyntro-core-01, with the escrowed DR files in a root-only directory
set -a; . /root/stage.env; set +a        # CANDIDATE_IMAGE, PRODUCTION_IMAGE, DR_DIR and the staging Access values
ops/rollout/stage.sh restore             # expect "journal chain verified" and "controller identity restored"
ops/rollout/stage.sh up
ops/rollout/stage.sh check
```

Smoke-tested in a disposable Docker host: the observe-only controller started with no agent socket and the
dashboard refused an anonymous request with 401.

### Acceptance through the staging hostname

1. Anonymous access is denied by Access; a viewer and an operator from the allow lists sign in.
2. The footer shows the candidate's version and commit.
3. **Servers**: every enrolled server is listed with the same presence and capabilities as production.
4. **Applications**: every application, including the production CRMs, shows the same status, version, domains and history.
5. **Backups**: the latest recovery points and Deploy's own self-backup match production.
6. Any change (for example **Check health**) is refused with "observe-only staging controller".
7. `stage.sh check` passes, including *production containers unchanged*.
8. `probe.sh` before and after shows the same production CRM containers, images and states.

## 4. Promote and roll back

Only after every gate above passes and the owner approves the promotion:

1. **Backups → Back up Deploy now** on production, and confirm it in the *Vlyntro Deploy itself* panel.
2. Record the current `DEPLOY_IMAGE` from the protected `.env` (this is the rollback target).
3. Set `DEPLOY_IMAGE` to the candidate digest and `DEPLOYED_AT` to the current UTC time, then
   `docker compose -p vlyntro-deploy -f compose.fleet.yaml up -d dashboard controller gateway`.
   The CRMs are separate Compose projects managed by the host agent and are not restarted.
4. Confirm the footer version, agent reports within two minutes, and the acceptance list against production.
5. Roll back by restoring the recorded digest and repeating step 3. The PR #11 and Phase 6.2 schema additions are
   new tables only (no `user_version` change), so an earlier image opens the same database. A candidate that bumps
   `user_version` (for example PR #10's v9) needs a restore of the step 1 backup instead.

Finish with `stage.sh destroy`: the staging copy holds the controller identity and must not outlive acceptance.

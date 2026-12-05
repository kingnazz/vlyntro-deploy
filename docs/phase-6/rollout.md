# Deploy rollout to deploy.vlyntro.com

**December 4, 2026 — rollout held during preflight.** The pinned SSH probe reached `vlyntro-core-01`.
The rollout scripts handle the installed legacy image and the four-file Compose project. Promotion remains gated
on live off-host restore and staging evidence. See [HANDOFF.md](../../HANDOFF.md) for the operating procedure.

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
| Fresh off-host backup and restore | Blocked. Production points to `vlyntro-phase5-lab-backup` on the same VPS. There is no configured secondary or `/root/stage.env`. The latest controller point was recorded at 01:00:50 UTC on Dec 4 and is unverified. |
| Staging restore and safe rollback | Pending an off-host restore. The staging script validates the installed rollback image and rehearses legacy controller startup with all networking disabled. |
| Production and rollback Compose commands | `switch.sh` uses the live project, protected env file, ordered Compose files, and exactly four services. Run its read-only configuration check before asking for approval. |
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
ops/rollout/stage.sh restore             # uses the verified off-host RESTORE_SNAPSHOT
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

## 4. Rehearse, promote and roll back

Run `ops/rollout/stage.sh rollback` after candidate staging passes. It shuts down staging and starts the exact installed
rollback image against the migrated copy. The legacy launcher uses the image's real fleet controller initialization and
Unix request handler, without starting a worker or agent listener. The rehearsal is isolated with `--network none`, an
in-container Unix socket, a read-only root filesystem, and only the staging state volume. It verifies the controller
journal and identity and checks that production containers stayed unchanged. Destroy the staging copy after the check.

Use `ops/rollout/switch.sh check`, then request owner approval. `switch.sh promote` switches only the dashboard,
controller and both gateways through the four-file production project. The tunnel and CRM services remain outside that
command. Use `switch.sh rollback` with the checksummed pair if post-promotion checks fail. See
[HANDOFF.md](../../HANDOFF.md) for the 15-minute acceptance window and recovery procedure.

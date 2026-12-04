# Deploy rollout to deploy.vlyntro.com

Status on December 3, 2026: **held at the first safety gate.** The running production digest has not been
observed this session, because the Mac Studio (which holds the pinned SSH identity) was not reachable. Nothing on
vlyntro-core-01, Cloudflare or DNS was changed.

## 1. Reconciliation of PRs #6 and #9 (repository evidence)

| Item | Evidence |
| --- | --- |
| PR #6 (Phase 5 control plane, restore fix) | Merged November 29 as `9be4d2b`. [Main verification](https://github.com/kingnazz/vlyntro-deploy/actions/runs/46308522768) passed. |
| PR #9 (AMD64 images, update recovery fencing) | Merged December 1 as `1b9918f3148b305f5afbc2d4e9bb96b1b0b0e38b`, the current `main`. [Exact head verification](https://github.com/kingnazz/vlyntro-deploy/actions/runs/46765733912) and [merged-main verification](https://github.com/kingnazz/vlyntro-deploy/actions/runs/46768904585) passed all four jobs on runner `vlyntro-deploy-mac-studio`. |
| Release images for `main` | [Build run 46768905760](https://github.com/kingnazz/vlyntro-deploy/actions/runs/46768905760) on `vlyntro-deploy-mac-studio`: `ghcr.io/kingnazz/vlyntro-deploy@sha256:59b0d902f457afece37187b890f44910209de0f90182a0ebf068709cdb3d2598` and `ghcr.io/kingnazz/vlyntro-backup-server@sha256:5244444e789bd80123d5b0a5cb9b442e6b73142090c3948be5fe0152ffe314cb`. |
| Transfer to Seattle | [Export run 46769657037](https://github.com/kingnazz/vlyntro-deploy/actions/runs/46769657037) pulled both digests, checked `linux/amd64` and revision `1b9918f3…`, and saved archives: `deploy.tar.gz` `62ff454b…e38f`, `backup.tar.gz` `afbe362f…346f`, `deploy.identity` `185cf206…3330`, `backup.identity` `a5d15bf6…08c2`. |
| Public endpoint | `https://deploy.vlyntro.com/` answered an anonymous request with `302` to the Cloudflare Access login (December 3, 23:19 UTC). The running version is only visible to signed-in users and on the server. |

**Not yet established:** which digest production runs. The Phase 6 plan records a December 1 cutover (Phase 5.4)
from the Mac Studio's records, which are not in the repository. Run the probe to settle it:

```bash
ssh <pinned vlyntro-core-01 alias> 'bash -s' < ops/rollout/probe.sh > probe-before.txt
```

- If the `controller` and `dashboard` repo digests are `sha256:59b0d902…2598` with revision `1b9918f3…`, production
  already runs the latest merged dashboard. The next candidate is PR #11 plus the Phase 6.2 work, after it merges.
- If they show an earlier digest, `main` at `1b9918f3` is the candidate below.

## 2. Gates before staging

| Gate | Owner | State |
| --- | --- | --- |
| Fresh Mac Studio CI for the candidate commit | Operator | Blocked: runner offline (see the [runner runbook](../ops/mac-studio-runner.md)). `main` itself passed on December 1. |
| PostgreSQL uncertain-commit restore fix independently verified | Independent reviewer | Verified December 4 ([review](recovery-gate-review.md)); passed on the Mac Studio in runs 47230866164 and 47066872914. |
| Fail-closed rollback (no start on unverified data) independently verified | Independent reviewer | Verified December 4 ([review](recovery-gate-review.md)). |
| Deploy's own self-backup is current and restores | Operator | `stage.sh restore` proves it on a copy. |
| Staging Access application and tunnel route | Owner (Cloudflare) | Needs approval: a separate hostname and AUD, for example `deploy-staging.vlyntro.com`. |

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

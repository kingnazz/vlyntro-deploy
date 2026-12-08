# Mac Studio CI worker: diagnosis and recovery

The repository's only CI worker is a dedicated Linux ARM64 Multipass VM on the Mac Studio with rootless Docker,
registered as runner `vlyntro-deploy-mac-studio` with label `vlyntro-deploy-mac-studio-linux-arm64`. There is no
GitHub-hosted fallback. Paid hosted runners need the owner's approval.

## Current setup (read-only audit, December 8, 2026)

| Item | Value |
| --- | --- |
| VM | `vlyntro-deploy-ci-arm64`, Ubuntu 24.04, 1 vCPU, 2 GiB, 16 GB disk. Built by hand from `vlyntro-deploy-runner-guest.sh` in `~/Infrastructure/github-actions`, not by the generic provisioner. |
| Runner | Account `vlyntro-deploy-runner`, home `/var/lib/vlyntro-deploy-runner`, unit `vlyntro-deploy-actions-runner.service` (`CPUQuota=100%`, `UMask=0077`). |
| Docker | Rootless Docker 29.1.3 as `vlyntro-deploy-ci-docker.service`, socket `/run/vlyntro-deploy-ci-docker/docker.sock` (the runner's `DOCKER_HOST`). Root `docker.service` is masked. |
| AMD64 | QEMU 10.2.3 at `/usr/local/libexec/ci-binfmt/qemu-x86_64`, binfmt flags `FP`, from `verify-ci-amd64.sh`. |
| Scheduling | The user LaunchAgent `com.vlyntro.github-ci-on-demand` (`on-demand-ci.py`, every 60 s) starts the VM when a job is queued. It drains and stops it after 5 idle minutes, and it runs only while the owner is logged in. Admission goes through `ci-supervisor.pl`. |
| Operator actions | `python3 ~/Infrastructure/github-actions/on-demand-ci.py --arcbuild ACTION vlyntro-deploy-ci-arm64` with `vm-stop`, `vm-start`, `vm-restart`, `runner-pause`, `runner-resume`, `runner-restart`, `maintenance-on` and `maintenance-off`. These take the scheduler's lock and refuse during a build. `--status` is read-only. |
| Gaps | Buildx is downloaded unpinned by the workflow, nothing prunes Docker, and there are no memory limits. The [app-release profile kit](../../ops/mac-studio/app-release/README.md) proposes fixes, unapplied. |

## Earlier incident: December 3, 2026

- GitHub shows the two pull-request runs queued with no runner assigned:
  [run 47066872914](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47066872914) (PR #11 at `fca4091c`) and
  [run 47003167251](https://github.com/kingnazz/vlyntro-deploy/actions/runs/47003167251) (PR #10 at `fa0b3c90`).
  Both wait in "Python and packaging"; GitHub fails a job that has waited 24 hours.
- The last jobs the runner completed were on December 1 (merged-main verification, the AMD64 build and the Seattle export).
- Earlier reports: `multipass list` and guest commands time out, and the guest logged I/O errors.
- The Mac Studio was not reachable from the cloud session that wrote this, so the steps below have not been run.

## 1. Diagnose (read-only)

```bash
bash ops/mac-studio/diagnose.sh <instance-name> > runner-diagnosis.txt 2>&1
```

It bounds every command with a time limit and changes nothing. Read it in this order:

| Finding | Likely cause | Go to |
| --- | --- | --- |
| `df -h /` shows the Mac's data volume nearly full, or the daemon log shows `No space left` / qcow growth errors | The guest's sparse disk image cannot grow; guest writes fail as I/O errors and ext4 remounts read-only | 2a |
| Guest `findmnt` shows `ro`, and dmesg shows `EXT4-fs error` or `remount-ro` with free host space | Guest filesystem damaged after an earlier I/O failure | 2c |
| `multipass list` times out but `pgrep` shows the VM process | multipassd is wedged; the guest may be fine | 2b |
| No VM process and `multipass list` times out | Daemon and VM both down | 2b, then 2c |
| Guest healthy, runner service inactive or GitHub shows it offline | Runner service or its registration | 2d |

## 2. Recover (each step needs the owner's go-ahead; none deletes a VM or its data)

Never run `multipass delete`, `multipass purge`, `multipass restore`, or remove anything under the multipassd
storage directory. Keep the existing VM until a replacement has passed CI.

**2a. Free host space.** Remove host files outside Multipass storage (Xcode DerivedData, simulator runtimes,
Homebrew caches, old downloads) until the data volume has at least 15% free. Do not compact or move the disk image.
Then continue with 2b.

**2b. Restart the Multipass daemon.** This does not delete instances:

```bash
sudo launchctl kickstart -k system/com.canonical.multipassd
multipass list
```

If the instance is `Stopped` or `Suspended`, start it with `multipass start <instance>`. If `Unknown` persists,
stop here and collect a new diagnosis.

**2c. Repair a damaged guest filesystem.** Copy the disk image first (with the VM stopped and the host having
room for a full copy) to a dated backup outside the multipassd directory, so the repair can be undone. Then boot
the guest, check `dmesg`, and if the root filesystem stays read-only, schedule a full check on next boot
(`sudo touch /forcefsck` on older images, or `fsck.mode=force` once from the GRUB menu through `multipass shell`).
If the check cannot repair it, build a replacement as in 2e and keep this VM untouched for later inspection.

**2d. Runner service.** Prefer the scheduler's verified action
`on-demand-ci.py --arcbuild runner-restart vlyntro-deploy-ci-arm64`; in the guest the unit is
`vlyntro-deploy-actions-runner.service`. If GitHub no longer knows the runner, register again from
**Settings → Actions → Runners → New self-hosted runner** with the same name and only the labels `self-hosted`,
`Linux`, `ARM64` and `vlyntro-deploy-mac-studio-linux-arm64`, repository scope only, one job at a time
(do not use `--ephemeral` or a group shared with other repositories).

**2e. Replacement worker (only if the VM cannot be recovered).** Create a new instance beside the old one with
Ubuntu 24.04 and the [app-release profile](../../ops/mac-studio/app-release/README.md) (2 vCPU, 3 GiB, 24 GB; the pool
budget is 16 GiB across at most 3 active VMs, so larger sizes block other projects). Install rootless Docker with
Compose, the pinned Buildx, QEMU 10.2.3, `python3-venv`, `curl`, `openssl`, `openssh-client`, `util-linux` and `jq`. Register it
as above. Do not install a runner on vlyntro-core-01 or any customer or production server.

## 3. Execute the pending verification

Once GitHub shows the runner **Idle**, the queued runs start by themselves in order. If they have expired, re-run
them from the Actions page on the same commits, or use **Run workflow** on the branch. Expected order:
PR #11 (or the stacked Phase 6.2 PR, which includes it), then PR #10. Each run has four jobs; the acceptance jobs
share the worker's Docker daemon and run one after another.

Record the run URLs and the runner name in the pull requests, then ask for the independent review.

# Mac Studio CI worker: diagnosis and recovery

The repository's only CI worker is a dedicated Linux ARM64 Multipass VM on the Mac Studio with rootless Docker,
registered as runner `vlyntro-deploy-mac-studio` with label `vlyntro-deploy-mac-studio-linux-arm64`. There is no
GitHub-hosted fallback. Paid hosted runners need the owner's approval.

## State on December 3, 2026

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

**2d. Runner service.** In the guest: `sudo systemctl status 'actions.runner.*'`, then
`sudo systemctl restart 'actions.runner.*'`. If GitHub no longer knows the runner, register again from
**Settings → Actions → Runners → New self-hosted runner** with the same name and only the labels `self-hosted`,
`Linux`, `ARM64` and `vlyntro-deploy-mac-studio-linux-arm64`, repository scope only, one job at a time
(do not use `--ephemeral` or a group shared with other repositories).

**2e. Replacement worker (only if the VM cannot be recovered).** Create a new instance beside the old one with
Ubuntu 24.04, at least 4 CPUs, 8 GiB memory and a 120 GiB disk. Install rootless Docker with Compose and Buildx,
`python3-venv`, `curl`, `openssl`, `openssh-client`, `util-linux` and `jq` (see the CI section of the README). Register it
as above. Do not install a runner on vlyntro-core-01 or any customer or production server.

## 3. Execute the pending verification

Once GitHub shows the runner **Idle**, the queued runs start by themselves in order. If they have expired, re-run
them from the Actions page on the same commits, or use **Run workflow** on the branch. Expected order:
PR #11 (or the stacked Phase 6.2 PR, which includes it), then PR #10. Each run has four jobs; the acceptance jobs
share the worker's Docker daemon and run one after another.

Record the run URLs and the runner name in the pull requests, then ask for the independent review.

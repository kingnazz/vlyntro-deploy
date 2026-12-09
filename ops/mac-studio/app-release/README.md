# App-release runner profile (kit, not applied)

A reviewable profile for the Mac Studio VM that builds Deploy and the repository applications it hosts
(`vlyntro-deploy-ci-arm64`, runner `vlyntro-deploy-mac-studio`). **Nothing here has been applied.** The live runner
configuration in `~/Infrastructure/github-actions` is not under version control and other sessions edit it, so every
step below needs the owner's approval at the time and a backup first.

## Why

Read-only audit, December 8, 2026:
- The VM has **1 vCPU, 2 GiB and a 16 GB disk** (63% used), and amd64 builds run under QEMU emulation.
- **Buildx is not provisioned.** `docker/setup-buildx-action` downloaded the latest release (v0.39.1) at job time, with
  no version pin and no checksum check.
- **Nothing prunes Docker.** It holds 3.1 GB of images, 1.6 GB of build cache and 270 volumes. Disk pressure caused the
  December 3 guest I/O incident.
- **There are no memory limits.** A runaway build can wedge the guest instead of failing the job.

The pin matches what runs today. On December 8 the downloaded plugin on the VM
(`/var/lib/vlyntro-deploy-runner/.docker/cli-plugins/docker-buildx`) hashed to
`05c88e0f9152825e609a1cdb391faf14d5f94d23d071eaecb87bae69d98da8b8`. That is the `linux-arm64` entry of the
upstream v0.39.1 `checksums.txt`, so pinning it changes no build output.

## Profile

| Setting | Today | Profile |
| --- | --- | --- |
| vCPU / memory / disk | 1 / 2048 MiB / 16 GB | 2 / 3072 MiB / 24 GB (`pins.env`) |
| Buildx | v0.39.1, unpinned download | v0.39.1, SHA-256 checked, installed system-wide; `release.yml` pins `version: v0.39.1` |
| QEMU | 10.2.3 from pinned `tonistiigi/binfmt`, rule flags `FP` | unchanged, now checked by `health.sh` |
| Docker | rootless 29.1.3, `vlyntro-deploy-ci-docker.service` | unchanged, plus `MemoryMax=2304M` |
| Runner | `vlyntro-deploy-actions-runner.service` | unchanged, plus `MemoryMax=768M` |
| Cleanup | none | `vlyntro-ci-cleanup.timer` every 6 h. It never runs during a job. It keeps 3 GB of build cache and images used in the last 7 days. |
| Health | `on-demand-ci.py --status` | plus `health.sh` inside the guest (read-only) |

Budget: the pool limit is 16 GiB with at most 3 active VMs. Adding 1 GiB to this VM still leaves the reserved 4 GiB for
Scout. The memory and vCPU change uses the scheduler's existing `profile_overrides`, so `ci-supervisor.pl` and its
hard-coded pool rows are not edited. The pool row still records a 16 GB disk for the SSD headroom check; the real
disk is 8 GB larger, which that check undercounts by the same amount.

## Apply (owner approval for each block)

Run on the Mac Studio, from a checkout of this branch, with the Python the scheduler uses. Every VM state change goes
through the scheduler's verified operator actions (`on-demand-ci.py --arcbuild ...`). Those actions take its lock,
drain the runner first and refuse while a build is running. The only raw Multipass command is the disk growth.

```bash
GA=~/Infrastructure/github-actions; VM=vlyntro-deploy-ci-arm64; KIT=ops/mac-studio/app-release
OD() { python3 "$GA/on-demand-ci.py" --arcbuild "$@"; }
stamp=$(date -u +%Y%m%dT%H%M%SZ); mkdir -p "$GA/backup.app-release.$stamp"
cp -p "$GA/ci-resource-policy.json" "$GA/backup.app-release.$stamp/"
multipass info "$VM" | grep -E 'State|CPU|Memory|Disk'
```

1. Stop safely, record the new allocation and grow the disk. Increases go through `profile_overrides`, which the
   scheduler applies on every start; `vm-configure` only supports reductions.

```bash
OD vm-stop "$VM"                 # drains the runner, refuses during a build, verifies Stopped
OD maintenance-on "$VM"
python3 - "$GA/ci-resource-policy.json" <<'PY'
import json, sys, os, tempfile
path = sys.argv[1]; policy = json.load(open(path))
policy.setdefault('profile_overrides', {})['vlyntro-deploy-ci-arm64'] = {'memory_mib': 3072, 'cpus': 2}
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path)); os.write(fd, (json.dumps(policy, indent=2) + '\n').encode()); os.close(fd)
os.replace(tmp, path)
PY
perl "$GA/ci-supervisor.pl" --validate-profiles && echo "policy accepted"   # refuses an invalid override
multipass set "local.$VM.disk=24G"
OD maintenance-off "$VM"
OD vm-start "$VM"                # applies 2 vCPU / 3072 MiB, verifies Running
OD maintenance-on "$VM"          # keep the idle drain away while installing
```

2. Install the guest pieces.

```bash
multipass exec "$VM" -- sudo install -d -m 0755 /usr/local/libexec/vlyntro-ci
for f in pins.env buildx.sh cleanup.sh health.sh; do multipass transfer "$KIT/$f" "$VM:/tmp/$f"; done
multipass exec "$VM" -- sudo install -m 0755 /tmp/buildx.sh /tmp/cleanup.sh /tmp/health.sh /usr/local/libexec/vlyntro-ci/
multipass exec "$VM" -- sudo install -m 0644 /tmp/pins.env /usr/local/libexec/vlyntro-ci/
multipass exec "$VM" -- sudo bash /usr/local/libexec/vlyntro-ci/buildx.sh install
for f in vlyntro-ci-cleanup.service vlyntro-ci-cleanup.timer runner-limits.conf docker-limits.conf; do multipass transfer "$KIT/$f" "$VM:/tmp/$f"; done
multipass exec "$VM" -- sudo install -m 0644 /tmp/vlyntro-ci-cleanup.service /tmp/vlyntro-ci-cleanup.timer /etc/systemd/system/
multipass exec "$VM" -- sudo install -D -m 0644 /tmp/runner-limits.conf /etc/systemd/system/vlyntro-deploy-actions-runner.service.d/limits.conf
multipass exec "$VM" -- sudo install -D -m 0644 /tmp/docker-limits.conf /etc/systemd/system/vlyntro-deploy-ci-docker.service.d/limits.conf
multipass exec "$VM" -- sudo systemctl daemon-reload
multipass exec "$VM" -- sudo systemctl restart vlyntro-deploy-ci-docker.service vlyntro-deploy-actions-runner.service
multipass exec "$VM" -- sudo systemctl enable --now vlyntro-ci-cleanup.timer
multipass exec "$VM" -- df -h /
multipass exec "$VM" -- bash /usr/local/libexec/vlyntro-ci/health.sh
```

Ubuntu cloud images grow the root filesystem at boot. If `df -h /` still shows about 16 GB, grow it on the device
that `findmnt -no SOURCE /` names (`growpart <disk> <partition>`, then `resize2fs <device>`).

3. Hand the VM back to the scheduler and prove it with a run.

```bash
OD maintenance-off "$VM"
gh workflow run verify.yml --repo kingnazz/vlyntro-deploy --ref main
```

## Roll back

```bash
OD maintenance-on "$VM"
multipass exec "$VM" -- sudo systemctl disable --now vlyntro-ci-cleanup.timer
multipass exec "$VM" -- sudo rm -f /etc/systemd/system/vlyntro-ci-cleanup.service /etc/systemd/system/vlyntro-ci-cleanup.timer \
  /etc/systemd/system/vlyntro-deploy-actions-runner.service.d/limits.conf /etc/systemd/system/vlyntro-deploy-ci-docker.service.d/limits.conf
multipass exec "$VM" -- sudo systemctl daemon-reload
OD vm-stop "$VM"                 # allowed under maintenance; drains and verifies Stopped
cp -p "$GA/backup.app-release.<stamp>/ci-resource-policy.json" "$GA/ci-resource-policy.json"
OD vm-configure "$VM" 1 2048 24  # a reduction, verified; the disk value must equal the current disk
OD maintenance-off "$VM"
```

The larger disk stays; Multipass cannot shrink it. The system-wide Buildx plugin can also stay: it is the same
version the action uses, and the action prefers its own copy.

## Not changed here, on purpose

The reference workflows (`reference-nextjs.yml`, `reference-node.yml`, `reference-static.yml`) and the release template that Deploy
generates for application repositories still let the action choose Buildx. Their Git blob hashes are pinned by the
repository approvals, so editing them would mark every approved repository as drifted and stop its releases. Pin
them in a separate change that is re-approved at the same time.

#!/usr/bin/env bash
# Read-only diagnosis of the Mac Studio's Multipass CI worker. Run on the Mac Studio as the operator:
#   bash ops/mac-studio/diagnose.sh [instance-name] > runner-diagnosis.txt 2>&1   (default vlyntro-deploy-ci-arm64)
# It changes nothing: no restart, stop, start, delete, purge, snapshot, mount or registration. Every command has a
# time limit, so a hung multipassd or guest cannot hang the diagnosis. Review the output before sharing it; it prints
# no tokens, but runner logs can name repositories and job IDs.
set -uo pipefail
export LC_ALL=C
instance=${1:-vlyntro-deploy-ci-arm64}
limit=${LIMIT:-20}

# macOS has no timeout(1). Run a command with a time limit and report a timeout explicitly.
run() {
  local seconds=$1; shift
  echo "\$ $*"
  "$@" & local pid=$!
  ( sleep "$seconds"; kill -TERM "$pid" 2>/dev/null && echo "!! timed out after ${seconds}s: $*" ) & local watcher=$!
  wait "$pid"; local status=$?
  kill "$watcher" 2>/dev/null; wait "$watcher" 2>/dev/null
  [[ $status -eq 0 ]] || echo "!! exit $status"
  echo
}

echo "# Mac Studio runner diagnosis $(date -u +%Y-%m-%dT%H:%M:%SZ)"
run 5 sw_vers
run 5 uptime
run 5 sysctl -n hw.memsize hw.ncpu
run 10 memory_pressure -Q
echo "## Host disk (a full APFS container makes every guest disk fail with I/O errors)"
run 10 df -h /
run 10 diskutil apfs list
echo "## Multipass storage"
for dir in "/var/root/Library/Application Support/multipassd" "/Library/Application Support/com.canonical.multipass"; do
  run 60 sudo -n du -sh "$dir"
done
run 30 sudo -n find "/var/root/Library/Application Support/multipassd" -maxdepth 4 -name '*.img' -exec ls -lh {} +

echo "## Multipass daemon"
run "$limit" multipass version
run 5 pgrep -lf multipassd
run 5 pgrep -lf 'qemu-system|com.apple.Virtualization'
run 10 sudo -n launchctl print system/com.canonical.multipassd
run "$limit" multipass list --format json
[[ -n $instance ]] && run "$limit" multipass info "$instance" --format json

echo "## Daemon log: last I/O, disk and timeout errors"
for log in /Library/Logs/Multipass/multipassd.log; do
  [[ -r $log ]] && grep -Ei 'i/o|error|timeout|disk|qcow|no space|failed' "$log" | tail -60
done
run 60 log show --last 2h --style compact --predicate 'process CONTAINS "multipass" OR process CONTAINS "qemu"'

echo "## Host kernel: storage errors in the last 2 hours"
run 60 log show --last 2h --style compact --predicate 'eventMessage CONTAINS[c] "I/O error" OR eventMessage CONTAINS[c] "disk"'

if [[ -n $instance ]]; then
  echo "## Guest $instance (read-only commands)"
  g() { run "$limit" multipass exec "$instance" -- "$@"; }
  g uptime
  g df -h /
  g findmnt -no OPTIONS /
  g sh -c 'dmesg 2>/dev/null | grep -Ei "i/o error|ext4-fs|remount|blk_update|buffer i/o|hung task" | tail -40 || sudo -n dmesg | grep -Ei "i/o error|ext4-fs|remount|blk_update|buffer i/o|hung task" | tail -40'
  g systemctl list-units --all --plain --no-pager 'vlyntro-deploy-*' 'vlyntro-ci-*' 'docker*'
  g journalctl -u vlyntro-deploy-actions-runner.service -n 40 --no-pager
  g journalctl -u vlyntro-deploy-ci-docker.service -n 20 --no-pager
  g sh -c 'sudo -n find /var/lib/vlyntro-deploy-runner -maxdepth 2 -name .runner -exec grep -hE "agentName|poolName|gitHubUrl" {} +'
  g sudo -n -u vlyntro-deploy-runner env DOCKER_HOST=unix:///run/vlyntro-deploy-ci-docker/docker.sock docker system df
  g sh -c 'test -x /usr/local/libexec/vlyntro-ci/health.sh && bash /usr/local/libexec/vlyntro-ci/health.sh || echo "app-release health check not installed"'
fi

echo "## On-demand scheduler (read-only status)"
run 30 python3 "$HOME/Infrastructure/github-actions/on-demand-ci.py" --status

echo "## GitHub's view of the runner (needs gh authenticated as the repository owner)"
run 20 gh api repos/kingnazz/vlyntro-deploy/actions/runners --jq '.runners[] | "\(.name) \(.status) busy=\(.busy) labels=\([.labels[].name] | join(","))"'
run 20 gh api 'repos/kingnazz/vlyntro-deploy/actions/runs?status=queued' --jq '.workflow_runs[] | "\(.id) \(.name) \(.head_branch) \(.head_sha[0:12]) \(.created_at)"'
echo "# end"

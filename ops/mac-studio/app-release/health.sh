#!/usr/bin/env bash
# Read-only health check of an app-release CI guest. Run inside the guest; it changes nothing and prints one line
# per check, then exits non-zero if any check failed.
#   bash health.sh
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=pins.env
. "$here/pins.env"
runner=vlyntro-deploy-actions-runner.service
daemon=vlyntro-deploy-ci-docker.service
qemu=/usr/local/libexec/ci-binfmt/qemu-x86_64
failed=0
ok() { echo "ok   $*"; }
fail() { echo "FAIL $*"; failed=1; }

for unit in "$runner" "$daemon"; do
  systemctl is-active --quiet "$unit" && ok "$unit active" || fail "$unit not active"
done
systemctl is-active --quiet vlyntro-ci-cleanup.timer && ok "cleanup timer active" || fail "cleanup timer not active"
bash "$here/buildx.sh" check || failed=1
if [[ -x $qemu ]] && "$qemu" --version | grep -q "version $QEMU_VERSION"; then ok "qemu $QEMU_VERSION"; else fail "qemu at $qemu is not $QEMU_VERSION"; fi
rule=/proc/sys/fs/binfmt_misc/qemu-x86_64
if [[ -r $rule ]] && grep -q '^enabled' "$rule" && grep -q "interpreter $qemu" "$rule" && grep -q '^flags: .*F' "$rule"; then
  ok "binfmt rule uses $qemu with F"
else
  fail "binfmt rule missing, disabled, or not using $qemu with flag F"
fi
used=$(df --output=pcent / | tail -1 | tr -dc 0-9)
(( used < 80 )) && ok "root filesystem ${used}% used" || fail "root filesystem ${used}% used (cleanup or grow the disk)"
for unit in "$runner" "$daemon"; do
  max=$(systemctl show -p MemoryMax --value "$unit")
  [[ $max != infinity && -n $max ]] && ok "$unit MemoryMax=$max" || fail "$unit has no MemoryMax"
done
cpus=$(nproc); mem=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
(( cpus >= PROFILE_CPUS )) && ok "$cpus vCPU" || fail "$cpus vCPU, profile wants $PROFILE_CPUS"
(( mem >= PROFILE_MEMORY_MIB * 9 / 10 )) && ok "${mem} MiB memory" || fail "${mem} MiB memory, profile wants $PROFILE_MEMORY_MIB"
exit $failed

#!/usr/bin/env bash
# Run a command where it can reach Docker's container addresses, with the same privileges over test files
# that the containers have.
#
# Rootful Docker (a disposable host where the caller is root): runs the command unchanged.
# Rootless Docker (the Mac Studio worker): container addresses live in the daemon's own network namespace,
# and files written by container users belong to the runner's subordinate IDs. Enter the daemon's user and
# network namespaces with nsenter. Inside them the runner is root over its own IDs only: it can reach
# test containers and clean up what they wrote, and gains nothing on the host.
set -euo pipefail
(($#)) || { echo "usage: $0 command [args...]" >&2; exit 2; }

if ! docker info --format '{{json .SecurityOptions}}' | grep -q rootless; then
  exec "$@"
fi

runtime=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
pid=$(cat "$runtime/docker.pid" 2>/dev/null || pgrep -u "$(id -u)" -xo dockerd || true)
[[ $pid =~ ^[0-9]+$ ]] || { echo "Rootless Docker is running but its daemon process was not found." >&2; exit 1; }

# RootlessKit 2 with --detach-netns keeps dockerd in the host network and puts containers in a detached
# namespace under its state directory. Older RootlessKit runs dockerd itself in the containers' namespace.
detached=""
for state in "${ROOTLESSKIT_STATE_DIR:-}" "$runtime/dockerd-rootless"; do
  if [[ -n $state && -e /proc/$pid/root$state/netns ]]; then
    detached=/proc/$pid/root$state/netns
    break
  fi
done
if [[ -n $detached ]]; then
  exec nsenter --target "$pid" --user --preserve-credentials --net="$detached" -- "$@"
fi
# RootlessKit installs the resolver for this network in its mount namespace. Resolve the
# checkout path after entering it so relative arguments still refer to the checkout.
exec nsenter --target "$pid" --user --preserve-credentials --net --mount --wdns="$(pwd -P)" -- "$@"

#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
umask 0027
exec /usr/bin/flock -n -E 0 inventory/collector.lock /usr/bin/timeout 50s \
  /usr/bin/python3 collect_host.py --config inventory.json --output inventory/snapshot.json

#!/usr/bin/env bash
# Bounded Docker cleanup for the CI guest's rootless daemon. Runs from vlyntro-ci-cleanup.timer as the runner
# account. It never runs while a job is in progress, and it keeps a warm build cache so builds stay fast.
#   DOCKER_HOST          the runner's rootless daemon socket (set by the unit)
#   KEEP_BUILD_CACHE     build cache to keep (default 3GB)
#   KEEP_IMAGES_FOR      keep unused images newer than this (default 168h)
set -euo pipefail
: "${DOCKER_HOST:?DOCKER_HOST must name the runner daemon socket}"
keep_cache=${KEEP_BUILD_CACHE:-3GB}
keep_images=${KEEP_IMAGES_FOR:-168h}

if pgrep -f 'Runner.Worker' >/dev/null; then
  echo "a job is running; skipping cleanup"
  exit 0
fi
before=$(df --output=pcent / | tail -1 | tr -dc 0-9)
docker container prune --force --filter "until=24h"
docker image prune --all --force --filter "until=$keep_images"
docker builder prune --force --keep-storage "$keep_cache"
# Only anonymous volumes; named volumes are left for the acceptance jobs to remove themselves.
docker volume prune --force
after=$(df --output=pcent / | tail -1 | tr -dc 0-9)
echo "root filesystem ${before}% -> ${after}% used"

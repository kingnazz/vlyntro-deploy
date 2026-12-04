#!/usr/bin/env bash
# Read-only snapshot of what Vlyntro Deploy and its neighbours are running on a server. Changes nothing.
# Run it over the existing pinned SSH connection, from the operator's machine:
#   ssh <pinned-alias> 'bash -s' < ops/rollout/probe.sh > probe-before.txt
# It prints image digests, OCI revision/version labels and container states. It never prints environment values
# other than DEPLOY_VERSION, DEPLOY_REVISION and DEPLOYED_AT, and never reads volumes, .env files or secrets.
set -uo pipefail
export LC_ALL=C
project=${DEPLOY_PROJECT:-vlyntro-deploy}

echo "# probe $(hostname) $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "kernel $(uname -r); up $(uptime -p 2>/dev/null || uptime)"
df -hP / /var/lib/docker 2>/dev/null | awk 'NR==1 || !seen[$0]++'
docker version --format 'docker client {{.Client.Version}} server {{.Server.Version}}' 2>&1
docker compose version 2>&1 | head -1

echo
echo "## $project containers"
ids=$(docker ps -a -q --filter "label=com.docker.compose.project=$project")
if [[ -z $ids ]]; then
  echo "none"
fi
for id in $ids; do
  docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}} {{.Name}} state={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} started={{.State.StartedAt}} restarts={{.RestartCount}}' "$id"
  ref=$(docker inspect --format '{{.Config.Image}}' "$id")
  image=$(docker inspect --format '{{.Image}}' "$id")
  echo "  configured image: $ref"
  echo "  image id:         $image"
  docker image inspect --format '  repo digests:     {{join .RepoDigests " "}}
  oci revision:     {{index .Config.Labels "org.opencontainers.image.revision"}}
  oci version:      {{index .Config.Labels "org.opencontainers.image.version"}}
  platform:         {{.Os}}/{{.Architecture}}' "$image" 2>&1
  docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$id" | grep -E '^(DEPLOY_VERSION|DEPLOY_REVISION|DEPLOYED_AT)=' | sed 's/^/  env /'
done

echo
echo "## $project volumes (names and creation only)"
docker volume ls -q --filter "label=com.docker.compose.project=$project" | while read -r volume; do
  docker volume inspect --format '{{.Name}} created={{.CreatedAt}}' "$volume"
done

echo
echo "## Every Compose project on this host (baseline: must be unchanged by staging)"
docker ps -a --format '{{.Label "com.docker.compose.project"}}|{{.Names}}|{{.State}}|{{.Status}}|{{.Image}}' |
  sort | awk -F'|' '{ printf "%-32s %-40s %-9s %s\n", ($1 == "" ? "(no project)" : $1), $2, $3, $5 }'

echo
echo "## Vlyntro services"
systemctl list-units --all --no-pager --plain 'vlyntro*' 2>/dev/null | sed '/^$/,$d'
echo "# end"

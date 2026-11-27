#!/usr/bin/env bash
# Start the production Compose services with empty state and synthetic Access settings.
set -euo pipefail
scratch=$(mktemp -d)
project="vlyntro-fleet-test-$$"
export DEPLOY_IMAGE="vlyntro-deploy:fleet-test-$$"
export ACCESS_TEAM=test-team ACCESS_OPERATORS=owner@example.test AGENT_SERVICE_TOKENS=fixture-client-id
export ACCESS_AUDIENCE AGENTS_ACCESS_AUDIENCE ACCESS_CSRF_SECRET
ACCESS_AUDIENCE=$(printf '%064d' 1)
AGENTS_ACCESS_AUDIENCE=$(printf '%064d' 2)
ACCESS_CSRF_SECRET=$(openssl rand -hex 32)
export AGENT_SOCKET_DIR="$scratch/agents" TUNNEL_TOKEN_FILE="$scratch/token"
compose=(docker compose --project-name "$project" -f compose.fleet.yaml)
cleanup() {
  "${compose[@]}" down --volumes >/dev/null 2>&1 || true
  if docker image inspect "$DEPLOY_IMAGE" >/dev/null 2>&1; then
    docker run --rm --network none --user 0:0 -v "$AGENT_SOCKET_DIR:/agents" "$DEPLOY_IMAGE" \
      sh -ec 'rm -f /agents/agent.sock && chown 0:0 /agents'
  fi
  docker image rm "$DEPLOY_IMAGE" >/dev/null 2>&1 || true
  rmdir "$AGENT_SOCKET_DIR" 2>/dev/null || true
  rm -f "$TUNNEL_TOKEN_FILE"
  rmdir "$scratch"
}
trap cleanup EXIT
mkdir "$AGENT_SOCKET_DIR"
touch "$TUNNEL_TOKEN_FILE"
docker build --quiet --tag "$DEPLOY_IMAGE" .
# Model the host tmpfiles rule inside the same UID mapping as the rootless daemon.
docker run --rm --network none --user 0:0 -v "$AGENT_SOCKET_DIR:/agents" "$DEPLOY_IMAGE" \
  sh -ec 'chown 10001:1234 /agents && chmod 2750 /agents'
"${compose[@]}" up -d controller dashboard gateway
for i in {1..45}; do
  if "${compose[@]}" exec -T controller test -S /agents/agent.sock; then break; fi
  sleep 1
done
probe='import socket,sys; s=socket.socket(socket.AF_UNIX); s.settimeout(3); s.connect(sys.argv[1]); s.close()'
"${compose[@]}" exec -T dashboard python -c "$probe" /control/worker.sock
"${compose[@]}" exec -T gateway python -c "$probe" /agents/agent.sock
docker run --rm --network none --user 12345:1234 -v "$AGENT_SOCKET_DIR:/agents:ro" \
  "$DEPLOY_IMAGE" python -c "$probe" /agents/agent.sock
for container in $("${compose[@]}" ps -q); do
  test "$(docker inspect --format '{{len .HostConfig.PortBindings}}' "$container")" = 0
done
echo 'Fleet controller started with fresh state. Dashboard, gateway and host agent could connect.'

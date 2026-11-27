#!/usr/bin/env bash
set -euo pipefail

scratch=$(mktemp -d)
project="vlyntro-preview-test-$$"
compose=(docker compose --project-name "$project" --env-file "$scratch/env" -f compose.preview.yaml -f "$scratch/override.yaml")
cleanup() {
  "${compose[@]}" down --volumes >/dev/null 2>&1 || true
  rm -rf "$scratch"
}
trap cleanup EXIT
chmod 0755 "$scratch"
mkdir "$scratch/inventory"
password=$(openssl rand -hex 32)
printf 'ADMIN_PASSWORD=%s\nCSRF_SECRET=%s\nINVENTORY_DIR=%s\nINVENTORY_GID=%s\n' \
  "$password" "$(openssl rand -hex 32)" "$scratch/inventory" "$(id -g)" > "$scratch/env"
cat > "$scratch/override.yaml" <<CONFIG
services:
  dashboard:
    env_file: !override ["$scratch/env"]
  preview:
    ports: !override ["127.0.0.1::443"]
CONFIG
python3 - "$scratch/inventory/snapshot.json" <<'PY'
import datetime, json, sys
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps({
    'schema': 1, 'host': 'ci-preview', 'collected_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
    'errors': [], 'containers': [],
}))
PY
# The Mac worker runs with umask 0077, and under rootless Docker the dashboard's group is not the
# runner's group. Make only the synthetic snapshot readable; the env file holding the password stays 0600.
chmod 0755 "$scratch/inventory"
chmod 0644 "$scratch/inventory/snapshot.json"
"${compose[@]}" run --rm --no-deps -T preview caddy validate --config /etc/caddy/Caddyfile
"${compose[@]}" up -d --build
binding=$("${compose[@]}" port preview 443)
[[ $binding == 127.0.0.1:* ]]
test "$(docker inspect --format '{{len .HostConfig.PortBindings}}' "$("${compose[@]}" ps -q dashboard)")" = 0
port=${binding##*:}
for _ in {1..20}; do
  if "${compose[@]}" cp preview:/data/caddy/pki/authorities/local/root.crt "$scratch/root.crt"; then break; fi
  sleep 1
done
proxy=(curl --silent --show-error --noproxy '*' --max-time 4 --cacert "$scratch/root.crt"
  --resolve "deploy.vlyntro.com:$port:127.0.0.1" "https://deploy.vlyntro.com:$port/")
for _ in {1..20}; do
  code=$("${proxy[@]}" --output /dev/null --write-out '%{http_code}') && [[ $code == 401 ]] && break
  sleep 1
done
[[ $code == 401 ]]
printf 'user = "admin:%s"\n' "$password" | "${proxy[@]}" --config - --fail > "$scratch/page"
grep -Fq 'ci-preview' "$scratch/page"
grep -Fq 'Deployment history' "$scratch/page"
printf 'Private HTTPS preview passed on %s\n' "$binding"

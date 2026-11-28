#!/usr/bin/env bash
set -euo pipefail
scratch=$(mktemp -d)
project="vlyntro-access-test-$$"
compose=(docker compose --project-name "$project" --env-file "$scratch/config" -f compose.access.yaml)
cleanup() {
  "${compose[@]}" down --volumes >/dev/null 2>&1 || true
  rm -rf "$scratch"
}
trap cleanup EXIT
chmod 0755 "$scratch"
mkdir "$scratch/inventory" "$scratch/control"
touch "$scratch/token"
cat > "$scratch/config" <<CONFIG
ACCESS_TEAM=test-team
ACCESS_AUDIENCE=$(printf '%064d' 0)
ACCESS_VIEWERS=authorized@example.test
ACCESS_OPERATORS=operator@example.test
ACCESS_CSRF_SECRET=$(openssl rand -hex 32)
INVENTORY_GID=$(id -g)
TUNNEL_UID=$(id -u)
INVENTORY_DIR=$scratch/inventory
EXECUTOR_SOCKET_DIR=$scratch/control
TUNNEL_TOKEN_FILE=$scratch/token
CONFIG
"${compose[@]}" --profile tunnel config --format json | python3 -c '
import json,sys
config=json.load(sys.stdin)
for service in config["services"].values():
    assert not service.get("ports")
dashboard = config["services"]["dashboard"]
assert dashboard["environment"]["AUTH_MODE"] == "cloudflare"
assert "ADMIN_PASSWORD" not in dashboard["environment"]
assert all(row.get("read_only") and row["target"] in ("/inventory","/control") for row in dashboard["volumes"] if row["type"]=="bind")
'
"${compose[@]}" up -d --build dashboard
dashboard=$("${compose[@]}" ps -q dashboard)
test "$(docker inspect --format '{{len .HostConfig.PortBindings}}' "$dashboard")" = 0
"${compose[@]}" exec -T dashboard python - <<'PY'
import time, urllib.error, urllib.request
for _ in range(20):
    try:
        req = urllib.request.Request('http://127.0.0.1:8080/', headers={
            'Cf-Access-Authenticated-User-Email': 'operator@example.test',
            'Authorization': 'Basic dGVzdDp0ZXN0',
        })
        with urllib.request.urlopen(req, timeout=2):
            raise AssertionError('Origin served a spoofed identity')
    except urllib.error.HTTPError as exc:
        assert exc.code == 401
        break
    except urllib.error.URLError:
        time.sleep(0.25)
else:
    raise AssertionError('Dashboard origin failed to start')
print('Access origin denies unsigned requests and publishes no ports')
PY

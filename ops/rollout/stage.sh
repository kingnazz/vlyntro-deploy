#!/usr/bin/env bash
# Stage a Deploy release with no production mounts, agent credentials or published ports.
#   stage.sh restore   Restore the pinned off-host snapshot into a fresh stage volume.
#   stage.sh up        Start the candidate dashboard and native observe-only controller.
#   stage.sh check     Check staging and verify production containers remain unchanged.
#   stage.sh rollback  Stop staging and rehearse the exact live image on the migrated copy.
#   stage.sh destroy   Delete only the staging copy after explicit confirmation.
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
source ops/rollout/common.sh
project=vlyntro-deploy-stage
state_volume="${project}_controller-state"
working=/run/vlyntro-deploy-stage
baseline=$working/production-baseline
restored=$working/restored-snapshot
compose=(docker compose --project-name "$project" -f compose.stage.yaml)
profiles=()
[[ -n ${STAGE_TUNNEL_TOKEN_FILE:-} ]] && profiles=(--profile tunnel)

production() {
  docker ps --all --no-trunc --format '{{.Label "com.docker.compose.project"}}|{{.ID}}|{{.Names}}|{{.Image}}|{{.State}}' |
    awk -F '|' -v stage="$project" '$1 != stage' | LC_ALL=C sort
}

production_unchanged() {
  local current
  [[ -f $baseline ]] || return 1
  current=$(production) || return 1
  diff "$baseline" <(printf '%s\n' "$current")
}

rollback_image() {
  local id
  id=$(check_image rollback "${PRODUCTION_IMAGE:-}" "${PRODUCTION_REVISION:-}") || return 1
  check_live_image "$PRODUCTION_IMAGE" "$id"
  printf '%s\n' "$id"
}

check_candidate() {
  local image controller dashboard command mounts logs code service id
  image=$(check_image candidate "${CANDIDATE_IMAGE:-}" "${CANDIDATE_COMMIT:-}") || return 1
  controller=$("${compose[@]}" ps -q controller) || return 1
  dashboard=$("${compose[@]}" ps -q dashboard) || return 1
  [[ -n $controller && -n $dashboard ]] || die 'staging is not running'
  for service in "$controller" "$dashboard"; do
    id=$(docker inspect --format '{{.Config.Image}}|{{.Image}}|{{.State.Running}}' "$service") || return 1
    [[ $id == "$CANDIDATE_IMAGE|$image|true" ]] || die 'staging did not start the verified candidate'
  done
  echo 'PASS runs_candidate'
  command=$(docker inspect --format '{{json .Config.Cmd}}' "$controller") || return 1
  mounts=$(docker inspect --format '{{range .Mounts}}{{if not (and (eq .Type "tmpfs") (eq .Destination "/tmp"))}}{{.Type}}:{{.Name}}:{{.Destination}} {{end}}{{end}}' "$controller") || return 1
  [[ $command == '["python","executor.py","--state","/state","--socket","/control/worker.sock","--observe-only"]' &&
     $mounts == *"volume:${project}_control-socket:/control "* && $mounts == *"volume:$state_volume:/state "* &&
     $(wc -w <<< "$mounts") -eq 2 ]] || die 'staging is not isolated in native observe-only mode'
  echo 'PASS observe_only'
  logs=$(docker logs "$controller" 2>&1) || return 1
  if grep -Eiq 'traceback|error|database is locked' <<< "$logs"; then die 'staging controller startup reported errors'; fi
  "${compose[@]}" exec -T controller python -c 'import socket, time
for attempt in range(10):
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(1)
            connection.connect("/control/worker.sock")
        break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit("Controller Unix socket did not become ready")' || die 'staging controller did not open its control socket'
  echo 'PASS clean_start'
  code=$("${compose[@]}" exec -T dashboard python -c 'import urllib.request, urllib.error
try:
    urllib.request.urlopen("http://127.0.0.1:8080/", timeout=5); print(200)
except urllib.error.HTTPError as error:
    print(error.code)') || return 1
  [[ $code == 401 || $code == 403 ]] || die 'staging dashboard did not refuse an anonymous request'
  echo 'PASS anonymous_refused'
  production_unchanged || die 'non-staging containers changed during staging'
  echo 'PASS production_unchanged'
}

case "${1:-}" in
  restore|up|check|rollback|down|destroy) ;;
  *) sed -n '2,7p' "$0"; exit 2 ;;
esac
install -d -m 0700 "$working"
exec 9>"$working/lock"
flock -n 9 || die 'another staging operation is running'

case $1 in
  restore)
    image=$(rollback_image)
    network=$(restore_network) || exit 1
    [[ ${RESTORE_SNAPSHOT:-} =~ ^([a-f0-9]{8}|[a-f0-9]{64})$ ]] || die 'set the verified off-host snapshot ID'
    [[ -d ${DR_DIR:-} && ! -L $DR_DIR && $(stat -c '%u:%a' "$DR_DIR") == 0:700 ]] ||
      die 'DR_DIR must be a root-owned 0700 directory'
    for name in repository password; do
      file=$DR_DIR/$name
      [[ -f $file && ! -L $file && $(stat -c '%u:%a' "$file") =~ ^0:[46]00$ ]] ||
        die 'recovery credentials must be regular root-owned 0600 or 0400 files'
    done
    identity=$(docker exec "$production_project-controller-1" python -c \
      'from executor import controller_identity; from pathlib import Path; p = Path("/state/controller-identity.json"); assert p.is_file(); print(controller_identity(p).sign_public)')
    [[ $identity =~ ^[A-Za-z0-9_+/=-]+$ ]] || die 'could not read the live public controller identity'
    if docker volume inspect "$state_volume" >/dev/null 2>&1; then
      die "$state_volume already exists; destroy the old staging copy first"
    fi
    docker volume create --label "com.docker.compose.project=$project" --label com.docker.compose.volume=controller-state \
      "$state_volume" >/dev/null
    if ! { cat -- "$DR_DIR/repository" && printf '\0' && cat -- "$DR_DIR/password"; } |
      docker run --rm -i --pull never --network "$network" --read-only --tmpfs /tmp --cap-drop ALL \
        --security-opt no-new-privileges --memory 512m --cpus 1 --pids-limit 128 --mount "type=volume,source=$state_volume,target=/state" "$image" \
        python -c "$(cat ops/rollout/restore_stage.py)" "$RESTORE_SNAPSHOT" "$identity"; then
      docker volume rm "$state_volume" >/dev/null
      die 'the off-host restore gate failed'
    fi
    printf '%s\n' "$RESTORE_SNAPSHOT" > "$restored"
    ;;
  up)
    check_image candidate "${CANDIDATE_IMAGE:-}" "${CANDIDATE_COMMIT:-}" >/dev/null
    [[ -f $restored && $(<"$restored") == "${RESTORE_SNAPSHOT:-}" ]] || die 'restore the selected snapshot first'
    [[ $(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "$state_volume") == "$project" ]] ||
      die 'run restore first'
    [[ ${STAGE_ORIGIN:-} =~ ^https://[a-z0-9.-]+$ && $STAGE_ORIGIN != https://deploy.vlyntro.com ]] ||
      die 'set a distinct HTTPS staging origin'
    production_audience=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$production_project-dashboard-1" |
      sed -n 's/^ACCESS_AUDIENCE=//p')
    [[ -n $production_audience && -n ${STAGE_ACCESS_AUDIENCE:-} && $STAGE_ACCESS_AUDIENCE != "$production_audience" ]] ||
      die 'set a staging-only Access audience'
    if [[ ! -e $baseline ]]; then
      observed=$(production)
      printf '%s\n' "$observed" > "$baseline"
    fi
    "${compose[@]}" "${profiles[@]}" config --quiet
    "${compose[@]}" "${profiles[@]}" up -d --no-build --pull never
    ;;
  check)
    check_candidate
    ;;
  rollback)
    check_candidate
    image=$(rollback_image)
    "${compose[@]}" --profile tunnel stop
    docker run --rm -i --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
      --tmpfs /tmp --memory 256m --cpus 1 --pids-limit 128 \
      --mount "type=volume,source=$state_volume,target=/state" "$image" python - < ops/rollout/legacy_rehearsal.py
    production_unchanged || die 'non-staging containers changed during the rollback rehearsal'
    echo 'PASS rollback_production_unchanged'
    ;;
  down)
    "${compose[@]}" --profile tunnel stop
    ;;
  destroy)
    read -r -p "Type DESTROY $project to remove staging containers and volumes: " answer
    [[ $answer == "DESTROY $project" ]] || die 'not confirmed'
    for suffix in controller-state dashboard-data control-socket; do
      volume=${project}_$suffix
      if owner=$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "$volume" 2>/dev/null); then
        [[ $owner == "$project" ]] || die 'refusing to delete a volume that does not belong to staging'
      fi
    done
    "${compose[@]}" --profile tunnel down --volumes --remove-orphans
    if docker volume inspect "$state_volume" >/dev/null 2>&1; then
      docker volume rm "$state_volume" >/dev/null
    fi
    rm -f -- "$baseline" "$restored"
    ;;
esac

#!/usr/bin/env bash
# Stage a Deploy release beside production on vlyntro-core-01 without touching production.
#
#   stage.sh restore   Restore Deploy's latest self-backup into the staging volume (proves the backup restores).
#   stage.sh up        Start the candidate dashboard and an observe-only controller on that copy.
#   stage.sh check     Anonymous denial, migration on the copy, no agent socket, production unchanged.
#   stage.sh down      Stop staging (volumes kept).
#   stage.sh destroy   Remove staging containers and volumes. Requires typing DESTROY vlyntro-deploy-stage.
#
# Only ever operates on Compose project vlyntro-deploy-stage. Production (project vlyntro-deploy), its volumes,
# the agent socket directory, the gateway and the production tunnel are never named or mounted.
# Environment (in a root-only file sourced by the operator, never committed):
#   CANDIDATE_IMAGE   ghcr.io/kingnazz/vlyntro-deploy@sha256:...  (the release under test)
#   PRODUCTION_IMAGE  the digest production runs now (from probe.sh); used for the restore
#   DR_DIR            root-only directory holding the escrowed 'repository' and 'password' files
#   ACCESS_TEAM, STAGE_ACCESS_AUDIENCE, ACCESS_VIEWERS, ACCESS_OPERATORS, STAGE_ORIGIN, STAGE_CSRF_SECRET
#   STAGE_TUNNEL_TOKEN_FILE (optional; a staging-only tunnel)
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
project=vlyntro-deploy-stage
digest='^ghcr\.io/kingnazz/vlyntro-deploy@sha256:[a-f0-9]{64}$'
compose=(docker compose --project-name "$project" -f compose.stage.yaml)
profiles=()
[[ -n ${STAGE_TUNNEL_TOKEN_FILE:-} ]] && profiles=(--profile tunnel)
state_volume="${project}_controller-state"

die() { echo "stage: $*" >&2; exit 1; }
need_image() { [[ ${!1:-} =~ $digest ]] || die "$1 must be a digest-pinned Deploy image"; }
production() { bash ops/rollout/probe.sh | sed -n '/^## Every Compose project/,/^## Vlyntro services/p' | grep -v "^$project "; }

case "${1:-}" in
  restore)
    need_image PRODUCTION_IMAGE
    [[ -d ${DR_DIR:-} && -r $DR_DIR/repository && -r $DR_DIR/password ]] || die "DR_DIR needs the escrowed repository and password files"
    [[ $(stat -c %a "$DR_DIR") =~ ^7[0-5]0$|^700$ ]] || die "DR_DIR must not be world-readable"
    if docker volume inspect "$state_volume" >/dev/null 2>&1; then
      die "$state_volume already exists. Run destroy first for a fresh restore."
    fi
    docker volume create --label "com.docker.compose.project=$project" --label com.docker.compose.volume=controller-state \
      "$state_volume" >/dev/null
    docker run --rm --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
      -v "$state_volume:/state" -v "$DR_DIR:/dr:ro" "$PRODUCTION_IMAGE" \
      python backups.py restore-controller --repository-file /dr/repository --password-file /dr/password --target /state
    echo "stage: restored into $state_volume (expect 'journal chain verified' and 'controller identity restored' above)"
    ;;
  up)
    need_image CANDIDATE_IMAGE
    docker volume inspect "$state_volume" >/dev/null 2>&1 || die "run restore first"
    production > "${TMPDIR:-/tmp}/vlyntro-stage-baseline.txt"
    "${compose[@]}" "${profiles[@]}" config --quiet
    "${compose[@]}" "${profiles[@]}" up -d --no-build --pull always
    ;;
  check)
    need_image CANDIDATE_IMAGE
    controller=$("${compose[@]}" ps -q controller)
    dashboard=$("${compose[@]}" ps -q dashboard)
    [[ -n $controller && -n $dashboard ]] || die "staging is not running"
    runs_candidate() { [[ $(docker inspect --format '{{.Config.Image}}' "$controller" "$dashboard" | sort -u) == "$CANDIDATE_IMAGE" ]]; }
    observe_only() {
      local command mounts
      command=$(docker inspect --format '{{json .Config.Cmd}}' "$controller")
      mounts=$(docker inspect --format '{{range .Mounts}}{{.Source}} {{end}}' "$controller")
      [[ $command == *--observe-only* && $command != *--agent-socket* && $mounts != */run/vlyntro-deploy* ]]
    }
    clean_start() { [[ $(docker inspect --format '{{.State.Status}}' "$controller") == running ]] &&
                    ! docker logs "$controller" 2>&1 | grep -Eiq 'traceback|error|database is locked'; }
    anonymous_refused() {
      local code
      code=$("${compose[@]}" exec -T dashboard python -c 'import urllib.request, urllib.error
try:
    urllib.request.urlopen("http://127.0.0.1:8080/", timeout=5); print(200)
except urllib.error.HTTPError as error:
    print(error.code)')
      [[ $code == 401 || $code == 403 ]]
    }
    production_unchanged() {
      local fields='{print $1, $2, $3, $NF}'
      diff <(awk "$fields" "${TMPDIR:-/tmp}/vlyntro-stage-baseline.txt") <(production | awk "$fields")
    }
    failed=0
    for test in runs_candidate observe_only clean_start anonymous_refused production_unchanged; do
      if "$test"; then echo "PASS $test"; else echo "FAIL $test"; failed=1; fi
    done
    echo "Next: sign in at $STAGE_ORIGIN through its Access application and walk the acceptance list in docs/phase-6/rollout.md."
    exit $failed
    ;;
  down)
    "${compose[@]}" --profile tunnel stop
    ;;
  destroy)
    read -r -p "Type DESTROY $project to remove staging containers and volumes: " answer
    [[ $answer == "DESTROY $project" ]] || die "not confirmed"
    "${compose[@]}" --profile tunnel down --volumes --remove-orphans
    docker volume rm "$state_volume" 2>/dev/null || true
    ;;
  *)
    sed -n '2,9p' "$0"; exit 2
    ;;
esac

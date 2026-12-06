#!/usr/bin/env bash
# Shared identity checks for the existing Seattle control plane.
production_project=vlyntro-deploy-phase5
production_dir=/opt/vlyntro-deploy-phase5
production_env=/etc/vlyntro-deploy/phase5/fleet.env
production_overlays=(compose.seattle.yaml compose.prod-agent.yaml compose.prod-dashboard.yaml)
production_services=(dashboard controller gateway gateway-production)

die() { printf 'rollout: %s\n' "$*" >&2; exit 1; }

check_image() {
  local role=$1 ref=$2 revision=$3 row id platform label digests
  local registry='ghcr\.io/kingnazz/vlyntro-deploy'
  local local_release='vlyntro-phase5-deploy'
  [[ $revision =~ ^[a-f0-9]{40}$ ]] || die "set the recorded $role revision"
  case $role in
    candidate) [[ $ref =~ ^${registry}@sha256:[a-f0-9]{64}$ ]] || die 'candidate must be pinned to the Deploy GHCR digest' ;;
    rollback) [[ $ref =~ ^(${local_release}|${registry})@sha256:[a-f0-9]{64}$ ]] || die 'rollback must use a pinned Deploy image' ;;
    *) die 'unknown image role' ;;
  esac
  row=$(docker image inspect --format '{{.Id}}|{{.Os}}/{{.Architecture}}|{{index .Config.Labels "org.opencontainers.image.revision"}}|{{range .RepoDigests}}{{.}} {{end}}' "$ref") ||
    die "could not inspect the local $role image"
  IFS='|' read -r id platform label digests <<< "$row"
  [[ $id =~ ^sha256:[a-f0-9]{64}$ && $platform == linux/amd64 && $label == "$revision" ]] ||
    die "$role image ID, platform or OCI revision does not match"
  [[ " $digests " == *" $ref "* ]] || die "$role digest is not registered on the inspected image"
  if [[ $ref == "$local_release"@* ]]; then
    [[ ${ref#*@} == "$id" ]] || die 'local rollback digest must equal the content-addressed image ID'
  fi
  printf '%s\n' "$id"
}

restore_network() {
  # The off-host repository may be a tailnet name that Docker's default bridge cannot resolve; a user-defined
  # network uses Docker's embedded DNS, which forwards to the host resolver.
  local network=${STAGE_RESTORE_NETWORK:-bridge}
  [[ $network =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$ && $network != host && $network != none ]] ||
    die 'STAGE_RESTORE_NETWORK must name a Docker bridge network'
  [[ $(docker network inspect --format '{{.Driver}} {{.Internal}}' "$network") == 'bridge false' ]] ||
    die 'STAGE_RESTORE_NETWORK must be an existing non-internal bridge network'
  printf '%s\n' "$network"
}

check_live_image() {
  local ref=$1 id=$2 service row
  for service in "${production_services[@]}"; do
    row=$(docker inspect --format '{{.Config.Image}}|{{.Image}}|{{.State.Running}}' "$production_project-$service-1") ||
      die "cannot inspect production $service"
    [[ $row == "$ref|$id|true" ]] || die "production $service is not running the expected image"
  done
}

production_compose() {
  local base=$1 env_file=$2 file
  shift 2
  local files=(-f "$base")
  for file in "${production_overlays[@]}"; do files+=(-f "$production_dir/$file"); done
  docker compose --project-name "$production_project" --project-directory "$production_dir" \
    --env-file "$env_file" "${files[@]}" --profile tunnel "$@"
}

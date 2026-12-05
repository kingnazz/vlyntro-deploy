#!/usr/bin/env bash
# Run check before owner approval. Run promote only after owner approval; rollback uses the saved pair.
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
source ops/rollout/common.sh
source_compose=$PWD/compose.fleet.yaml
live_compose=$production_dir/compose.fleet.yaml
saved=${production_env%/*}/phase6-rollback

env_image() {
  local value
  value=$(sed -n 's/^DEPLOY_IMAGE=//p' "$1")
  [[ -n $value && $value != *$'\n'* ]] || die 'expected exactly one DEPLOY_IMAGE assignment'
  printf '%s\n' "$value"
}

check_topology() {
  local service result configs=$live_compose file
  for file in "${production_overlays[@]}"; do configs+=",$production_dir/$file"; done
  for service in "${production_services[@]}"; do
    result=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}|{{index .Config.Labels "com.docker.compose.project.config_files"}}|{{index .Config.Labels "com.docker.compose.project.environment_file"}}' \
      "$production_project-$service-1")
    [[ $result == "$production_project|$production_dir|$configs|$production_env" ]] ||
      die "production $service does not match the recorded Compose project, files and environment"
  done
}

check_promotion() {
  check_topology
  [[ -f $production_env && ! -L $production_env && -f $live_compose && ! -L $live_compose ]] ||
    die 'live Compose and environment must be regular files'
  rollback_ref=$(env_image "$production_env")
  [[ $rollback_ref == "${PRODUCTION_IMAGE:-}" ]] || die 'fleet.env does not match the recorded rollback reference'
  rollback_id=$(check_image rollback "$rollback_ref" "${PRODUCTION_REVISION:-}")
  check_live_image "$rollback_ref" "$rollback_id"
  candidate_id=$(check_image candidate "${CANDIDATE_IMAGE:-}" "${CANDIDATE_COMMIT:-}")
  DEPLOY_IMAGE=$CANDIDATE_IMAGE production_compose "$source_compose" "$production_env" config --quiet
  echo 'PASS exact images and four-file production Compose configuration'
}

verify_saved() {
  (cd "$saved" && sha256sum --check --status SHA256SUMS) || die 'saved rollback files failed checksum verification'
  rollback_ref=$(env_image "$saved/fleet.env")
  [[ $rollback_ref == "${PRODUCTION_IMAGE:-}" ]] || die 'saved environment does not match the recorded rollback reference'
  rollback_id=$(check_image rollback "$rollback_ref" "${PRODUCTION_REVISION:-}")
}

replace_file() {
  local source=$1 target=$2 temp
  temp=$(mktemp "${target%/*}/.phase6-$(basename "$target").XXXXXX") || return 1
  if ! cp --preserve=mode,ownership,timestamps -- "$source" "$temp" || ! mv -f -- "$temp" "$target"; then
    rm -f -- "$temp"
    return 1
  fi
}

restart_deploy() {
  production_compose "$live_compose" "$production_env" config --quiet &&
    production_compose "$live_compose" "$production_env" up -d --no-deps --no-build --pull never "${production_services[@]}"
}

restore_previous() {
  verify_saved
  replace_file "$saved/fleet.env" "$production_env" &&
    replace_file "$saved/compose.fleet.yaml" "$live_compose" &&
    restart_deploy || return 1
  check_live_image "$rollback_ref" "$rollback_id"
  echo 'PASS restored the previous image on all four Deploy services'
}

case "${1:-}" in
  check|promote|rollback) ;;
  *) die 'usage: switch.sh check|promote|rollback' ;;
esac
[[ $(hostname -s) == vlyntro-core-01 && $(id -u) == 0 ]] || die 'run as root on the pinned vlyntro-core-01 host'
[[ $source_compose != "$live_compose" ]] || die 'keep the reviewed rollout checkout separate from the live deployment directory'
unset DEPLOY_IMAGE DEPLOYED_AT

if [[ $1 == check ]]; then
  check_promotion
  exit
fi

exec 9>"${production_env%/*}/.phase6-rollout.lock"
flock -n 9 || die 'another production rollout operation is running'

if [[ $1 == rollback ]]; then
  current_ref=$(env_image "$production_env")
  [[ $current_ref == "${CANDIDATE_IMAGE:-}" || $current_ref == "${PRODUCTION_IMAGE:-}" ]] ||
    die 'live environment is outside this rollout'
  restore_previous
  exit
fi

check_promotion
if [[ ! -e $saved ]]; then
  pending=$(mktemp -d "${saved}.XXXXXX")
  trap 'rm -f -- "$pending/fleet.env" "$pending/compose.fleet.yaml" "$pending/SHA256SUMS"; rmdir -- "$pending"' EXIT
  cp -a -- "$production_env" "$pending/fleet.env"
  cp -a -- "$live_compose" "$pending/compose.fleet.yaml"
  (cd "$pending" && sha256sum fleet.env compose.fleet.yaml > SHA256SUMS)
  mv -T -- "$pending" "$saved"
  trap - EXIT
fi
verify_saved
cmp -s "$production_env" "$saved/fleet.env" && cmp -s "$live_compose" "$saved/compose.fleet.yaml" ||
  die 'the existing rollback snapshot does not match the current live configuration'

new_env=$(mktemp "${production_env%/*}/.phase6-candidate.XXXXXX")
trap 'rm -f -- "$new_env"' EXIT
awk -v image="$CANDIDATE_IMAGE" -v deployed="$(date -u +%Y-%m-%dT%H:%M:%SZ)" '
  /^DEPLOY_IMAGE=/ {print "DEPLOY_IMAGE=" image; next}
  /^DEPLOYED_AT=/ {print "DEPLOYED_AT=" deployed; stamped=1; next}
  {print}
  END {if (!stamped) print "DEPLOYED_AT=" deployed}
' "$production_env" > "$new_env"
chmod --reference="$production_env" "$new_env"
chown --reference="$production_env" "$new_env"
production_compose "$source_compose" "$new_env" config --quiet

if ! (replace_file "$new_env" "$production_env" &&
      replace_file "$source_compose" "$live_compose" &&
      restart_deploy && check_live_image "$CANDIDATE_IMAGE" "$candidate_id"); then
  echo 'Promotion failed. Restoring the saved environment and Compose file.' >&2
  restore_previous || die 'automatic rollback failed; use the saved pair for recovery'
  die 'promotion failed and rollback completed'
fi

echo 'PASS candidate started on dashboard, controller and both gateways. Begin the 15-minute acceptance window.'

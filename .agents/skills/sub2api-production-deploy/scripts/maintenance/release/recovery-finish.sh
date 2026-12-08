#!/usr/bin/env bash
set -Eeuo pipefail

release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
bundle_assets_dir=$(dirname -- "${BASH_SOURCE[0]}")
bundle_assets_dir=$(cd -- "$bundle_assets_dir" && pwd -P)
export RECOVERY_ASSETS_DIR=$bundle_assets_dir
if [[ -d $release_dir/.recovered && ! -L $release_dir/.recovered ]]; then
  export ACTIVE_CLAIM="$release_dir/.recovered"
fi
source "$bundle_assets_dir/context.sh"
source "$bundle_assets_dir/recovery-checkpoint.sh"
if [[ -n ${RECOVERY_INTERRUPT_AFTER_PHASE:-} ]]; then source "$bundle_assets_dir/recovery-isolation.sh"; fi
unset COMPOSE_FILE COMPOSE_PROFILES COMPOSE_ENV_FILES COMPOSE_PATH_SEPARATOR DOCKER_HOST DOCKER_CONTEXT
export RECOVERY_HELPER_BUNDLE_SHA256=${RECOVERY_HELPER_BUNDLE_SHA256:?verified helper bundle SHA is required}
export RELEASE_DIR=$release_dir
if [[ -n ${RECOVERY_DRILL_AUTHORIZATION:-} ]]; then
  # context.sh must have authenticated the distinct offline domain and run
  # the real isolation guard before the Gate-free Guest path can proceed.
  [[ ${recovery_drill_context_verified:-} == 1 && ${RECOVERY_DRILL_MODE:-} == 1 ]] || exit 1
  export RECOVERY_DRILL_AUTHORIZATION
  unset RECOVERY_HELPER_GATE RECOVERY_HELPER_SIGNATURE
else
  export RECOVERY_HELPER_GATE=${RECOVERY_HELPER_GATE:?signed helper authorization Gate is required}
  export RECOVERY_HELPER_SIGNATURE=${RECOVERY_HELPER_SIGNATURE:?helper authorization signature is required}
fi

recovery_checkpoint_assert_directory "$release_dir"
checkpoint_root="$release_dir/recovery-checkpoints"
recovery_checkpoint_assert_directory "$checkpoint_root"
recovery_checkpoint_assert_file "$checkpoint_root/identity"
# The existing bound identity survives plaintext cleanup. Do not invent a new
# point or image identity from current runtime state after deleting the dump.
point_sha=$(sed -n 's/^recovery_point_sha256=//p' "$checkpoint_root/identity")
pre_image_id=$(sed -n 's/^pre_image_id=//p' "$checkpoint_root/identity")
checkpoint_bundle=$RECOVERY_HELPER_BUNDLE_SHA256
if [[ ${RECOVERY_FINISH_ONLY:-false} == true ]]; then
  [[ -z ${RECOVERY_DRILL_AUTHORIZATION:-} && $active_claim != "$release_dir/.consumed" ]]
  original_gate="$active_claim/gate.json"
  original_signature="$active_claim/gate.sig"
  recovery_checkpoint_assert_file "$original_gate"
  recovery_checkpoint_assert_file "$original_signature"
  openssl pkeyutl -verify -pubin -inkey "$recovery_trust" -rawin \
    -in "$original_gate" -sigfile "$original_signature" >/dev/null 2>&1
  checkpoint_bundle=$(jq -er --arg release "$release_id" --arg image "$pre_image_id" \
    'select(.manifest.release_id == $release and .evidence.production_current_image_id == $image)
     | .manifest.recovery_helper_bundle_sha256' "$original_gate")
  jq -e --arg release "$release_id" --arg image "$pre_image_id" \
    '.manifest.release_id != $release and .evidence.production_current_image_id == $image' \
    "$RECOVERY_HELPER_GATE" >/dev/null
fi
recovery_checkpoint_init "$checkpoint_root" "$release_id" "$point_sha" "$pre_image_id" "$checkpoint_bundle"
recovery_checkpoint_completed nginx_restored
if [[ ${RECOVERY_FINISH_ONLY:-false} == true ]]; then
  recovery_checkpoint_completed backup_units_restored
fi
if [[ -e $state_dir/recovery-point.tar || -L $state_dir/recovery-point.tar ]]; then
  [[ -f $state_dir/recovery-point.tar && ! -L $state_dir/recovery-point.tar ]]
  _required_1=$(sha256sum "$state_dir/recovery-point.tar" | awk '{print $1}')
  [[ ${_required_1} == "$point_sha" ]]
fi

log_directory="$release_dir/logs"
if [[ ! -e $log_directory && ! -L $log_directory ]]; then install -d -o root -g root -m 700 -- "$log_directory"; fi
recovery_checkpoint_assert_directory "$log_directory"
raw_log=${SUB2API_RELEASE_RAW_LOG:-$log_directory/production.raw.log}
[[ $raw_log == "$log_directory/production.raw.log" ]]
if [[ ! -e $raw_log && ! -L $raw_log ]]; then install -o root -g root -m 600 /dev/null "$raw_log"; fi
_required_2=$(stat -c '%u:%g:%a:%h' "$raw_log")
[[ -f $raw_log && ! -L $raw_log && ${_required_2} == 0:0:600:1 ]]
exec 2>>"$raw_log"
exec 9>/run/lock/sub2api-backup-global.lock
flock -n 9

recovery_finish_run_helper() {
  local helper=${1:?helper basename is required}
  case "$helper" in restore-backup-units.sh|cleanup-state.sh|reconcile.sh) ;; *) return 1 ;; esac
  [[ -f $bundle_assets_dir/$helper && ! -L $bundle_assets_dir/$helper ]] || return 1
  STATE_ROOT=/opt/sub2api/backups/release-state STATE_DIR="$state_dir" \
    RELEASE_LOCK_HELD=true bash "$bundle_assets_dir/$helper" >>"$raw_log" 2>&1
}

recovery_finish_verify_application() {
  [[ -f $active_slot_file && ! -L $active_slot_file ]] || return 1
  _required_3=$(stat -c '%u:%g:%a:%h' "$active_slot_file") || return 1
  [[ ${_required_3} == 0:0:600:1 ]] || return 1
  local container port image
  container=$(sed -n 's/^container=//p' "$active_slot_file") || return 1
  port=$(sed -n 's/^port=//p' "$active_slot_file") || return 1
  image=$(sed -n 's/^image_id=//p' "$active_slot_file") || return 1
  [[ $container == sub2api && ($port == 18080 || $port == 18081) && $image == "$pre_image_id" ]] || return 1
  _required_4=$(docker inspect -f '{{.Image}}' "$container") || return 1
  [[ ${_required_4} == "$pre_image_id" ]] || return 1
  _required_5=$(docker inspect -f '{{.State.Health.Status}}' "$container") || return 1
  [[ ${_required_5} == healthy ]] || return 1
  _required_6=$(systemctl is-active nginx 2>/dev/null) || return 1
  [[ ${_required_6} == active ]] || return 1
  nginx -t >/dev/null 2>&1 || return 1
  recovery_checkpoint_assert_file "$checkpoint_root/nginx.fingerprint" || return 1
  local current_nginx_fingerprint
  current_nginx_fingerprint=$(nginx -T 2>&1 | sha256sum | awk '{print $1}') || return 1
  [[ $current_nginx_fingerprint == "$(<"$checkpoint_root/nginx.fingerprint")" ]] || return 1
  local upstream=${NGINX_MANAGED_UPSTREAM:-/etc/nginx/conf.d/sub2api-release-upstream.conf}
  [[ -f $upstream && ! -L $upstream ]] || return 1
  grep -Fq "server 127.0.0.1:$port;" "$upstream" || return 1
}

recovery_finish_backup_fingerprint() (
  set -Eeuo pipefail
  local unit path enabled active digest
  for unit in sub2api-backup.service sub2api-backup.timer; do
    path="/etc/systemd/system/$unit"
    [[ -f $path && ! -L $path ]] || return 1
    _required_7=$(stat -c '%u:%g:%a:%h' "$path") || return 1
    [[ ${_required_7} == 0:0:644:1 ]] || return 1
    digest=$(sha256sum "$path" | awk '{print $1}') || return 1
    enabled=$(sub2api_required_systemctl is-enabled "$unit") || return 1
    active=$(sub2api_required_systemctl is-active "$unit") || return 1
    [[ $enabled =~ ^(enabled|disabled|static|indirect|generated|alias)$ ]] || return 1
    [[ $active =~ ^(active|inactive|failed)$ ]] || return 1
    printf '%s|%s|%s|%s\n' "$unit" "$digest" "$enabled" "$active" || return 1
  done
)

recovery_finish_apply_backup_units() {
  recovery_finish_run_helper restore-backup-units.sh || return 1
  local restored_fingerprint
  restored_fingerprint=$(recovery_finish_backup_fingerprint) || return 1
  recovery_checkpoint_store backup-units.fingerprint "$restored_fingerprint" || return 1
}

recovery_finish_inactive_backup_fingerprint() {
  local saved=$1 service timer
  service=${saved%%$'\n'*}
  timer=${saved#*$'\n'}
  [[ $service =~ ^sub2api-backup\.service\|[0-9a-f]{64}\|(enabled|disabled|static|indirect|generated|alias)\|(failed|inactive)$ ]] || return 1
  [[ $timer =~ ^sub2api-backup\.timer\|[0-9a-f]{64}\|enabled\|active$ ]] || return 1
  printf '%s|inactive\n%s\n' "${service%|*}" "$timer"
}

recovery_finish_completed_claim() {
  [[ ${RECOVERY_FINISH_ONLY:-false} == true && -z ${RECOVERY_DRILL_AUTHORIZATION:-} ]] || return 1
  [[ $active_claim == "$release_dir/.recovered" ]] || return 1
  [[ ! -e $release_dir/.consumed && ! -L $release_dir/.consumed ]] || return 1
  recovery_checkpoint_completed claim_reconciled || return 1
}

recovery_finish_verify_backup_units() {
  recovery_finish_verify_application || return 1
  _required_8=$(sub2api_required_systemctl is-active sub2api-backup.service 2>/dev/null) || return 1
  [[ ${_required_8} != active ]] || return 1
  _required_9=$(sub2api_required_systemctl is-enabled sub2api-backup.timer 2>/dev/null) || return 1
  [[ ${_required_9} == enabled ]] || return 1
  _required_10=$(sub2api_required_systemctl is-active sub2api-backup.timer 2>/dev/null) || return 1
  [[ ${_required_10} == active ]] || return 1
  if [[ ! -e $checkpoint_root/backup-units.fingerprint && ! -L $checkpoint_root/backup-units.fingerprint ]]; then
    # A process can die after the unit helper's atomic commit but before the
    # checkpoint write. Its committed branch verifies without restoring again.
    [[ ! -e $checkpoint_root/backup_units_restored.done && ! -L $checkpoint_root/backup_units_restored.done ]] || return 1
    [[ -f $state_dir/restored.committed && ! -L $state_dir/restored.committed ]] || return 1
    recovery_finish_run_helper restore-backup-units.sh || return 1
    local adopted_fingerprint
    adopted_fingerprint=$(recovery_finish_backup_fingerprint) || return 1
    recovery_checkpoint_store backup-units.fingerprint "$adopted_fingerprint" || return 1
  fi
  recovery_checkpoint_assert_file "$checkpoint_root/backup-units.fingerprint" || return 1
  local current_fingerprint saved_fingerprint inactive_fingerprint
  current_fingerprint=$(recovery_finish_backup_fingerprint) || return 1
  saved_fingerprint=$(<"$checkpoint_root/backup-units.fingerprint")
  if [[ $current_fingerprint != "$saved_fingerprint" ]]; then
    recovery_finish_completed_claim || return 1
    inactive_fingerprint=$(recovery_finish_inactive_backup_fingerprint "$saved_fingerprint") || return 1
    [[ $current_fingerprint == "$inactive_fingerprint" ]] || return 1
  fi
}

recovery_finish_clear_backup_failure() {
  recovery_finish_completed_claim || return 1
  recovery_finish_verify_claim_reconcile || return 1
  local current_fingerprint saved_fingerprint inactive_fingerprint
  saved_fingerprint=$(<"$checkpoint_root/backup-units.fingerprint")
  inactive_fingerprint=$(recovery_finish_inactive_backup_fingerprint "$saved_fingerprint") || return 1
  current_fingerprint=$(recovery_finish_backup_fingerprint) || return 1
  if [[ $current_fingerprint != "$inactive_fingerprint" ]]; then
    # The original fingerprint is immutable. Clear only the historical failed
    # state after proving the restored claim and both exact live unit identities.
    [[ $current_fingerprint == "$saved_fingerprint" ]] || return 1
    systemctl reset-failed sub2api-backup.service || return 1
    current_fingerprint=$(recovery_finish_backup_fingerprint) || return 1
    [[ $current_fingerprint == "$inactive_fingerprint" ]] || return 1
  fi
  recovery_finish_verify_claim_reconcile || return 1
}

recovery_finish_apply_state_cleanup() {
  recovery_finish_run_helper cleanup-state.sh || return 1
}
recovery_finish_verify_state_cleanup() {
  recovery_finish_verify_backup_units || return 1
  recovery_checkpoint_assert_file "$active_claim/plaintext-cleaned" || return 1
  if [[ -e $state_dir || -L $state_dir ]]; then
    recovery_checkpoint_assert_directory "$state_dir" || return 1
    local file
    _required_inventory_1=()
    sub2api_capture_nul _required_inventory_1 find "$state_dir" -mindepth 1 -maxdepth 1 -print0 || return 1
    for file in "${_required_inventory_1[@]}"; do
      case "${file##*/}" in
        recovery-point.age|recovery-point.age.sha256|pre-image-id|backup-result|backup-result.sha256|backup-failure) ;;
        *) return 1 ;;
      esac
      [[ -f $file && ! -L $file ]] || return 1
      local file_metadata
      file_metadata=$(stat -c '%u:%g:%a:%h' "$file") || return 1
      case "$file_metadata" in 0:0:400:1|0:0:600:1) ;; *) return 1 ;; esac
    done
    [[ -f $state_dir/recovery-point.age && -f $state_dir/recovery-point.age.sha256 ]] || return 1
    (cd -- "$state_dir" && sha256sum -c recovery-point.age.sha256 >/dev/null) || return 1
    [[ $(<"$state_dir/pre-image-id") == "$pre_image_id" ]] || return 1
  fi
}

recovery_finish_resume_state_cleanup() {
  local started="$checkpoint_root/state_cleanup.started"
  local done="$checkpoint_root/state_cleanup.done"
  local receipt="$active_claim/plaintext-cleaned"
  if [[ (-e $started || -L $started) && ! -e $done && ! -L $done && ! -e $receipt && ! -L $receipt ]]; then
    # A started cleanup may retry only while the bound plaintext and verified
    # encrypted recovery point still exist. Other interrupted phases only adopt.
    recovery_checkpoint_assert_file "$started" || return 1
    [[ $(<"$started") == "$RECOVERY_CHECKPOINT_IDENTITY"$'\nphase=state_cleanup' ]] || return 1
    [[ $active_claim != "$release_dir/.consumed" && $active_claim != "$release_dir/.recovered" ]] || return 1
    recovery_checkpoint_completed backup_units_restored || return 1
    recovery_finish_verify_backup_units || return 1
    recovery_checkpoint_assert_directory "$state_dir" || return 1
    local file metadata encrypted_checksum
    for file in recovery-point.tar recovery-point.age recovery-point.age.sha256 pre-image-id; do
      [[ -f $state_dir/$file && ! -L $state_dir/$file ]] || return 1
      metadata=$(stat -c '%u:%g:%a:%h' "$state_dir/$file") || return 1
      case "$metadata" in 0:0:400:1|0:0:600:1) ;; *) return 1 ;; esac
    done
    [[ $(<"$state_dir/pre-image-id") == "$pre_image_id" ]] || return 1
    encrypted_checksum=$(cd -- "$state_dir" && sha256sum recovery-point.age) || return 1
    [[ $encrypted_checksum == "$(<"$state_dir/recovery-point.age.sha256")" ]] || return 1
    recovery_finish_apply_state_cleanup || return 1
  fi
  recovery_checkpoint_run state_cleanup recovery_finish_verify_state_cleanup recovery_finish_apply_state_cleanup
}

recovery_finish_apply_claim_reconcile() {
  [[ $active_claim == /opt/sub2api/releases/.active-release ]] || return 1
  recovery_finish_run_helper reconcile.sh || return 1
  active_claim="$release_dir/.recovered"
  export ACTIVE_CLAIM=$active_claim
}
recovery_finish_verify_claim_reconcile() {
  [[ -d $release_dir/.recovered && ! -L $release_dir/.recovered ]] || return 1
  [[ ! -e /opt/sub2api/releases/.active-release && ! -L /opt/sub2api/releases/.active-release ]] || return 1
  active_claim="$release_dir/.recovered"
  recovery_checkpoint_assert_file "$active_claim/marker" || return 1
  grep -Fxq "release_id=$release_id" "$active_claim/marker" || return 1
  recovery_finish_verify_state_cleanup || return 1
}

# Invoke directly. Callbacks also propagate failures explicitly when a replay
# caller uses a conditional, and verifiers never modify application data.
recovery_finish_verify_application
recovery_checkpoint_run backup_units_restored recovery_finish_verify_backup_units recovery_finish_apply_backup_units
recovery_finish_resume_state_cleanup
recovery_checkpoint_run claim_reconciled recovery_finish_verify_claim_reconcile recovery_finish_apply_claim_reconcile
if [[ ${RECOVERY_FINISH_ONLY:-false} == true ]]; then
  recovery_finish_clear_backup_failure
fi
printf 'backup_units_restored=true\nplaintext_state_removed=true\nrelease_claim_reconciled=true\n'
printf 'recovery_helper_bundle_sha256=%s\n' "$RECOVERY_HELPER_BUNDLE_SHA256"

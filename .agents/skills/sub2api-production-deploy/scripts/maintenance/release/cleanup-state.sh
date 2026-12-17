#!/usr/bin/env bash
set -Eeuo pipefail

release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
ACTIVE_CLAIM=${ACTIVE_CLAIM:-/opt/sub2api/releases/.active-release}
if [[ -n ${RECOVERY_ASSETS_DIR:-} ]]; then
  source "$RECOVERY_ASSETS_DIR/context.sh"
else
  source "$ACTIVE_CLAIM/assets/context.sh"
fi
verify_migrations_restored() {
  local observed actual result
  [[ -f $state_dir/pre-migrations.tsv && ! -L $state_dir/pre-migrations.tsv ]] || return 1
  observed=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT filename,checksum FROM schema_migrations ORDER BY filename") || return 1
  actual=$(mktemp) || return 1
  if [[ -n $observed ]]; then
    if ! printf '%s\n' "$observed" > "$actual"; then
      rm -f -- "$actual" || return 1
      return 1
    fi
  fi
  if diff -u "$state_dir/pre-migrations.tsv" "$actual" >/dev/null; then result=0; else result=$?; fi
  rm -f -- "$actual" || return 1
  return "$result"
}
active_container_from_slot() {
  [[ -f /opt/sub2api/active-app && ! -L /opt/sub2api/active-app ]] || return 1
  sed -n 's/^container=//p' /opt/sub2api/active-app
}
assert_cleanup_application_state() {
  local active_container health nginx_state timer_state
  active_container=$(active_container_from_slot) || return 1
  health=$(docker inspect -f '{{.State.Health.Status}}' "$active_container") || return 1
  [[ $health == healthy ]] || return 1
  nginx_state=$(systemctl is-active nginx) || return 1
  [[ $nginx_state == active ]] || return 1
  timer_state=$(systemctl is-enabled sub2api-backup.timer) || return 1
  [[ $timer_state == enabled ]]
}
assert_coordinated_ingress_cleanup_state() {
  local txn=$1 recovery_marker=$2 checkpoint_root="$release_dir/recovery-checkpoints"
  local marker bundle point image fingerprint nginx_state
  local marker_format='^restored_at=[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$'
  [[ $active_claim == /opt/sub2api/releases/.active-release && -n ${RECOVERY_ASSETS_DIR:-} &&
     ${RECOVERY_HELPER_BUNDLE_SHA256:-} =~ ^[0-9a-f]{64}$ ]] || return 1
  source "$RECOVERY_ASSETS_DIR/recovery-checkpoint.sh" || return 1
  recovery_checkpoint_assert_directory "$state_dir" || return 1
  recovery_checkpoint_assert_directory "$checkpoint_root" || return 1
  for marker in "$txn/identity" "$txn/rollback-complete" "$recovery_marker" \
                "$checkpoint_root/identity" "$checkpoint_root/nginx.fingerprint"; do
    recovery_checkpoint_assert_file "$marker" || return 1
  done
  [[ $(<"$txn/identity") == "release_id=$release_id" &&
     $(<"$txn/rollback-complete") =~ $marker_format &&
     $(<"$recovery_marker") =~ $marker_format ]] || return 1
  bundle=$(sed -n 's/^recovery_helper_bundle_sha256=//p' "$checkpoint_root/identity") || return 1
  if [[ $bundle != "$RECOVERY_HELPER_BUNDLE_SHA256" ]]; then
    # The executable helper and the existing checkpoints have separate identities.
    local original_gate="$active_claim/gate.json" original_signature="$active_claim/gate.sig"
    recovery_checkpoint_assert_file "$original_gate" || return 1
    recovery_checkpoint_assert_file "$original_signature" || return 1
    openssl pkeyutl -verify -pubin -inkey "$recovery_trust" -rawin \
      -in "$original_gate" -sigfile "$original_signature" >/dev/null 2>&1 || return 1
    jq -e --arg release "$release_id" --arg bundle "$bundle" \
      '.manifest.release_id == $release and .manifest.recovery_helper_bundle_sha256 == $bundle' \
      "$original_gate" >/dev/null || return 1
  fi
  point=$(sed -n 's/^recovery_point_sha256=//p' "$checkpoint_root/identity") || return 1
  image=$(sed -n 's/^pre_image_id=//p' "$checkpoint_root/identity") || return 1
  recovery_checkpoint_init "$checkpoint_root" "$release_id" "$point" "$image" "$bundle" || return 1
  recovery_checkpoint_completed nginx_restored || return 1
  nginx_state=$(systemctl is-active nginx) || return 1
  [[ $nginx_state == active ]] || return 1
  fingerprint=$(nginx -T 2>&1 | sha256sum | awk '{print $1}') || return 1
  [[ $fingerprint == "$(<"$checkpoint_root/nginx.fingerprint")" ]]
}

assert_ingress_transaction_cleanup_state() {
  local txn=${1:?transaction directory is required}
  [[ -d $txn && ! -L $txn ]] || return 1
  local marker
  for marker in applied rollback-complete rollback-failure; do
    if [[ -e $txn/$marker || -L $txn/$marker ]]; then
      [[ -f $txn/$marker && ! -L $txn/$marker ]] || return 1
    fi
  done
  [[ ! -e $txn/rollback-failure && ! -L $txn/rollback-failure ]] || return 1
  if [[ $active_claim == "$release_dir/.consumed" ]]; then
    [[ -f $txn/applied && ! -L $txn/applied ]] || return 1
    [[ ! -e $txn/rollback-complete && ! -L $txn/rollback-complete ]] || return 1
    [[ ! -e $state_dir/nginx-recovery-restored && ! -L $state_dir/nginx-recovery-restored ]] || return 1
  else
    if [[ -f $txn/rollback-complete ]]; then
      [[ ! -e $txn/applied && ! -L $txn/applied ]] || return 1
      if [[ -e $state_dir/nginx-recovery-restored || -L $state_dir/nginx-recovery-restored ]]; then
        assert_coordinated_ingress_cleanup_state "$txn" "$state_dir/nginx-recovery-restored" || return 1
      fi
    else
      [[ -f $state_dir/nginx-recovery-restored && ! -L $state_dir/nginx-recovery-restored ]] || return 1
      [[ ! -e $txn/rollback-complete && ! -L $txn/rollback-complete ]] || return 1
    fi
  fi
}
assert_cleanup_state() {
  local txn=${1:?transaction directory is required}
  local recovery_marker="$state_dir/nginx-recovery-restored"
  local has_recovery=false
  local has_txn=false
  local has_applied=false
  local has_rollback=false

  if [[ -e $recovery_marker || -L $recovery_marker ]]; then
    [[ -f $recovery_marker && ! -L $recovery_marker ]] || return 1
    has_recovery=true
  fi
  if [[ -e $txn || -L $txn ]]; then
    assert_ingress_transaction_cleanup_state "$txn" || return 1
    has_txn=true
    [[ -f $txn/applied ]] && has_applied=true
    [[ -f $txn/rollback-complete ]] && has_rollback=true
  fi

  # A coordinated restore writes nginx-recovery-restored only after restoring
  # and validating the exact pre-release Nginx snapshot. The earlier ingress
  # applied marker is then stale transaction history and can be consumed here.
  if [[ $active_claim != "$release_dir/.consumed" && $has_recovery == true &&
        $has_applied == true && $has_rollback == false ]]; then
    rm -f -- "$txn/applied" || return 1
    has_applied=false
  fi

  if [[ $active_claim == "$release_dir/.consumed" ]]; then
    [[ $has_txn == true && $has_applied == true && $has_rollback == false && $has_recovery == false ]]
  elif [[ $has_rollback == true ]]; then
    [[ $has_txn == true && $has_applied == false ]]
  elif [[ ${deployment_mode:-} == downtime && $has_txn == false && $has_recovery == false &&
          $active_claim == /opt/sub2api/releases/.active-release && -z ${RECOVERY_ASSETS_DIR:-} ]]; then
    [[ -f $state_dir/restored.committed && ! -L $state_dir/restored.committed ]] || return 1
    source "$assets_dir/downtime.sh" || return 1
    local deploy_dir=/opt/sub2api
    assert_downtime_unmigrated || return 1
    assert_cleanup_application_state || return 1
  else
    [[ $has_recovery == true && $has_applied == false && $has_rollback == false ]]
  fi
}
state_cleanup=removed
published_cleanup=false
if [[ $active_claim == "$release_dir/.consumed" && ${context_profile:-0} -ge 297 &&
      ( -e $active_claim/plaintext-cleaned || -L $active_claim/plaintext-cleaned ) ]]; then
  [[ -f $active_claim/plaintext-cleaned && ! -L $active_claim/plaintext-cleaned &&
     $(stat -c '%U:%G:%a:%h' "$active_claim/plaintext-cleaned") == root:root:400:1 &&
     $(<"$active_claim/plaintext-cleaned") =~ ^cleaned_at=[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]
  [[ -d $state_dir && ! -L $state_dir && $(realpath -e "$state_dir") == "$state_dir" ]]
  for file in recovery-point.age recovery-point.age.sha256 pre-image-id backup-result backup-result.sha256; do
    [[ -f $state_dir/$file && ! -L $state_dir/$file && $(stat -c '%h' "$state_dir/$file") == 1 ]]
  done
  unexpected=$(find "$state_dir" -mindepth 1 -maxdepth 1 \( ! -type f -o \( ! -name recovery-point.age ! -name recovery-point.age.sha256 \
    ! -name pre-image-id ! -name backup-result ! -name backup-result.sha256 ! -name backup-failure \) \) -print -quit)
  [[ -z $unexpected ]]
  (cd "$state_dir" && sha256sum --strict -c recovery-point.age.sha256 backup-result.sha256 >/dev/null)
  assert_cleanup_application_state
  printf 'plaintext_state_removed=true\nstate_cleanup=recovery_point_preserved\n'
  exit 0
fi
if [[ ${deployment_mode:-} == downtime && -z ${RECOVERY_ASSETS_DIR:-} &&
      $active_claim == /opt/sub2api/releases/.active-release && ${FREEZE_RECOVERY_ONLY:-false} != true ]]; then
  for path in "$active_claim/freeze-capturing" "$active_claim/freeze-restored"; do
    [[ ! -e $path && ! -L $path ]]
  done
  if [[ -e $state_dir || -L $state_dir || -e $active_claim/freeze-published || -L $active_claim/freeze-published ||
        -e $active_claim/freeze-cleanup || -L $active_claim/freeze-cleanup ]]; then
    exec 9>/run/lock/sub2api-backup-global.lock
    flock -n 9
    source "$assets_dir/freeze-recovery.sh"
    if [[ ${PUBLISHED_CLEANUP_RETRY:-false} == true ]]; then
      freeze_private_file "$active_claim/freeze-cleanup" 400
    fi
    published_cleanup=true
  fi
fi
[[ ${PUBLISHED_CLEANUP_RETRY:-false} != true || $published_cleanup == true ]]
if [[ ${FREEZE_RECOVERY_ONLY:-false} == true ]]; then
  [[ $active_claim == /opt/sub2api/releases/.active-release && -z ${RECOVERY_ASSETS_DIR:-} && $deployment_mode == downtime ]]
  umask 077
  exec 9>/run/lock/sub2api-backup-global.lock
  flock -n 9
  source "$assets_dir/freeze-recovery.sh"
  recover_incomplete_freeze
elif [[ $published_cleanup == true ]]; then
  cleanup_published_freeze
elif [[ -d $state_dir && ! -L $state_dir ]]; then
  ingress_txn="$state_dir/nginx-ingress-transaction"
  assert_cleanup_state "$ingress_txn"
  if [[ -e $state_dir/recovery-point.age || -L $state_dir/recovery-point.age ||
        -e $state_dir/recovery-point.age.sha256 || -L $state_dir/recovery-point.age.sha256 ]]; then
    [[ -f $state_dir/recovery-point.age && ! -L $state_dir/recovery-point.age ]]
    [[ -f $state_dir/recovery-point.age.sha256 && ! -L $state_dir/recovery-point.age.sha256 ]]
    retained=()
    if [[ ${blue_green_v1:-false} == true && $active_claim != "$release_dir/.consumed" && -f $state_dir/bg-reverse-drained ]]; then
      bg_same_record reverse-drained "$release_id"
      retained=(! -name bg-rollback-intent ! -name route-switched ! -name old-container-id ! -name bg-reverse-drained)
    fi
    find "$state_dir" -mindepth 1 -maxdepth 1 "${retained[@]}" \
      ! -name recovery-point.age ! -name recovery-point.age.sha256 ! -name pre-image-id \
      ! -name backup-result ! -name backup-result.sha256 ! -name backup-failure \
      -exec rm -rf -- {} +
    state_cleanup=recovery_point_preserved
  elif [[ -f $state_dir/pre-image-id && -f $state_dir/SHA256SUMS ]]; then
    [[ ! -e $state_dir/recovery-point.age && ! -L $state_dir/recovery-point.age ]]
    [[ ! -e $state_dir/recovery-point.age.sha256 && ! -L $state_dir/recovery-point.age.sha256 ]]
    (cd "$state_dir" && sha256sum -c SHA256SUMS >/dev/null)
    verify_migrations_restored
    assert_cleanup_application_state
    rm -rf -- "$state_dir"
  else
    [[ ! -e $state_dir/pre-image-id && ! -L $state_dir/pre-image-id ]]
    [[ ! -e $state_dir/SHA256SUMS && ! -L $state_dir/SHA256SUMS ]]
    [[ -f $state_dir/restored.committed && ! -L $state_dir/restored.committed ]]
    verify_migrations_restored
    assert_cleanup_application_state
    rm -rf -- "$state_dir"
  fi
else
  [[ ! -e $state_dir && ! -L $state_dir ]]
  assert_cleanup_application_state
  _required_1001=$(sub2api_required_systemctl is-active sub2api-backup.service 2>/dev/null)
  [[ ${_required_1001} != active ]]
fi
cleaned_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
cleaned_tmp=$(mktemp "$active_claim/.plaintext-cleaned.XXXXXXXX")
printf 'cleaned_at=%s\n' "$cleaned_at" > "$cleaned_tmp"
chmod 400 "$cleaned_tmp"
mv -T -- "$cleaned_tmp" "$active_claim/plaintext-cleaned"
printf 'plaintext_state_removed=true\n'
printf 'state_cleanup=%s\n' "$state_cleanup"

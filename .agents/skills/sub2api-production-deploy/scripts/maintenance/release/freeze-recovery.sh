#!/usr/bin/env bash
# Sourced under the backup lock. The claim survives removal of a partial capture.
freeze_units=(sub2api-backup.service sub2api-backup.timer)
freeze_system=/etc/systemd/system
freeze_upstream=/etc/nginx/conf.d/sub2api-release-upstream.conf

freeze_private_file() {
  local metadata
  [[ -f $1 && ! -L $1 ]] || return 1
  metadata=$(stat -c '%u:%g:%a:%h' "$1") || return 1
  [[ $metadata == 0:0:"$2":1 ]]
}

freeze_runtime_identity() {
  local gate="$active_claim/gate.json" old image_ref runtime nginx slot_image slot_release hosts health file rows snapshot digest
  [[ $manifest_schema == 2 && $deployment_mode == downtime && -z ${RECOVERY_ASSETS_DIR:-} &&
     $active_claim == /opt/sub2api/releases/.active-release && $active_slot_file == /opt/sub2api/active-app &&
     $release_dir == "/opt/sub2api/releases/$release_id" &&
     $state_dir == "/opt/sub2api/backups/release-state/$release_id" ]] || return 1
  if (( ${context_profile:-0} >= 297 )); then
    bg_downtime_slot "$active_container" "$active_instance_id" || return 1
  else
    [[ $active_container == sub2api ]] || return 1
  fi
  if [[ ${1:-} != cleanup ]]; then
    for file in "$active_claim/freeze-published" "$active_claim/freeze-cleanup"; do
      [[ ! -e $file && ! -L $file ]] || return 1
    done
  fi
  for file in "$release_dir/.consumed" "$release_dir/.recovered" "$release_dir/recovery-checkpoints"; do
    [[ ! -e $file && ! -L $file ]] || return 1
  done
  freeze_private_file "$gate" 400 || return 1
  freeze_private_file "$active_claim/gate.sig" 400 || return 1
  freeze_private_file "$active_claim/release_id" 400 || return 1
  [[ $(<"$active_claim/release_id") == "release_id=$release_id" ]] || return 1
  openssl pkeyutl -verify -pubin -inkey /opt/sub2api-release-trust/vm-gate-ed25519.pub -rawin \
    -in "$gate" -sigfile "$active_claim/gate.sig" >/dev/null 2>&1 || return 1
  old=$(jq -er --arg id "$release_id" --arg candidate "$candidate_image_id" '
    select(.gate_version == 2 and (.profile_id|type) == "number" and (.profile_id|tostring) == .manifest.profile and
           .manifest.schema == 2 and .manifest.deployment_mode == "downtime" and .manifest.release_id == $id and
           .evidence.candidate_image_id == $candidate) | .evidence.production_current_image_id' "$gate") || return 1
  [[ $old =~ ^sha256:[a-f0-9]{64}$ && $old != "$candidate_image_id" && -f $active_slot_file && ! -L $active_slot_file &&
     -f $freeze_upstream && ! -L $freeze_upstream ]] || return 1
  slot_image=$(sed -n 's/^image_id=//p' "$active_slot_file") || return 1
  slot_release=$(sed -n 's/^release_id=//p' "$active_slot_file") || return 1
  [[ $slot_image == "$old" && $slot_release != "$release_id" && $active_instance_id != "$release_id-active" ]] || return 1
  printf 'upstream sub2api_release_backend {\n    server 127.0.0.1:%s;\n    keepalive 128;\n}\n' "$active_port" | cmp -s - "$freeze_upstream" || return 1
  hosts=$(docker ps -a --format '{{.Names}}') || return 1
  hosts=$'\n'$hosts$'\n'
  [[ $hosts == *$'\n'"$active_container"$'\n'* && $hosts != *$'\n'"sub2api-candidate-$release_id"$'\n'* &&
     $hosts != *$'\n'"sub2api-migrate-$release_id"$'\n'* ]] || return 1
  hosts=$(find "$release_dir" -maxdepth 2 \( -name '*migration*committed*' -o -name 'route-switch*' -o -name 'nginx-ingress-transaction' -o -name 'downtime-drain-intent' \) -print -quit) || return 1
  [[ -z $hosts ]] || return 1
  runtime=$(docker inspect -f '{{.Id}} {{.State.StartedAt}} {{.Image}} {{.State.Status}} {{.State.Health.Status}}' "$active_container") || return 1
  [[ $runtime =~ ^[0-9a-f]{64}\ [^[:space:]]+\ $old\ running\ healthy$ ]] || return 1
  if (( ${context_profile:-0} >= 297 )); then
    bg_assert_slot_runtime "$active_container" "$active_instance_id" "${runtime%% *}" "$old" running || return 1
  fi
  for file in sub2api-postgres sub2api-redis; do
    health=$(docker inspect -f '{{.State.Health.Status}}' "$file") || return 1
    [[ $health == healthy ]] || return 1
  done
  health=$(sub2api_required_systemctl is-active nginx) || return 1
  nginx=$(systemctl show nginx -p InvocationID --value) || return 1
  [[ $health == active && $nginx =~ ^[0-9a-f]{32}$ ]] || return 1
  curl -fsS --max-time 5 -o /dev/null "http://127.0.0.1:$active_port/health" || return 1
  source "$assets_dir/runtime-identity.sh" || return 1
  image_ref=$(docker inspect -f '{{.Config.Image}}' "$active_container") || return 1
  resolve_production_commit "$old" "$image_ref" || return 1
  rows=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT COALESCE(json_agg(json_build_object('filename',filename,'checksum',checksum) ORDER BY filename),'[]'::json) FROM schema_migrations" | tr -d '\r\n') || return 1
  snapshot=$(jq -acSn --arg image "$old" --arg commit "$production_current_commit_sha" --argjson rows "$rows" \
    '{current_image_id:$image,production_current_commit_sha:$commit,schema_migrations:$rows}') || return 1
  digest=$(printf '%s' "$snapshot" | sha256sum) || return 1
  jq -e --arg digest "${digest%% *}" '.evidence.production_snapshot_sha256 == $digest' "$gate" >/dev/null || return 1
  printf '%s\n' "$release_id" "$runtime" "$nginx" || return 1
  sha256sum "$gate" "$active_claim/gate.sig" "$active_slot_file" "$freeze_upstream"
}

freeze_fingerprint() {
  local source=$1 unit path enabled active checksum identity
  identity=$(freeze_runtime_identity "$source") || return 1
  for unit in "${freeze_units[@]}"; do
    if [[ $source != snapshot ]]; then
      path="$freeze_system/$unit"
      [[ -f $path && ! -L $path ]] || return 1
      enabled=$(sub2api_required_systemctl is-enabled "$unit") || return 1
      active=$(sub2api_required_systemctl is-active "$unit") || return 1
    else
      path="$state_dir/$unit"
      enabled=$(cat "$path.enabled") || return 1
      active=$(cat "$path.active") || return 1
    fi
    case "$unit:$enabled:$active" in
      sub2api-backup.service:static:inactive|sub2api-backup.service:disabled:inactive|sub2api-backup.service:enabled:inactive|sub2api-backup.service:indirect:inactive|sub2api-backup.timer:enabled:active) ;;
      *) return 1 ;;
    esac
    checksum=$(sha256sum < "$path") || return 1
    identity+=" $unit:$enabled:$active:${checksum%% *}"
  done
  printf '%s' "$identity" | sha256sum | awk '{print $1}'
}

freeze_marker() {
  local tmp
  tmp=$(mktemp "$active_claim/.freeze.XXXXXXXX") || return 1
  printf '%s\n' "$2" > "$tmp" && chmod 400 "$tmp" && mv -T -- "$tmp" "$1"
}

begin_freeze_capture() {
  local marker="$active_claim/freeze-capturing" digest path
  for path in "$state_dir" "$marker" "$active_claim/freeze-restored" "$active_claim/downtime-resumed" "$active_claim/plaintext-cleaned"; do
    [[ ! -e $path && ! -L $path ]] || return 1
  done
  digest=$(freeze_fingerprint live) || return 1
  [[ $digest =~ ^[0-9a-f]{64}$ ]] || return 1
  freeze_marker "$marker" "$digest"
}

# Bind the final bytes before either rename. An interrupted publication can
# only have the exact sealed temporary file or the exact sealed manifest.
publish_freeze_capture() {
  local marker="$active_claim/freeze-capturing" identity sums
  freeze_private_file "$marker" 400 || return 1
  identity=$(cat "$marker") || return 1
  [[ $identity =~ ^[0-9a-f]{64}$ ]] || return 1
  sums=$(sha256sum < "$state_dir/SHA256SUMS.tmp") || return 1
  freeze_marker "$marker" "$identity ${sums%% *}" || return 1
  mv -T -- "$state_dir/SHA256SUMS.tmp" "$state_dir/SHA256SUMS" || return 1
  mv -T -- "$marker" "$active_claim/freeze-published"
}

verify_freeze_manifest() {
  local marker=$1 file=$2 value sums
  freeze_private_file "$marker" 400 || return 1
  freeze_private_file "$file" 600 || return 1
  value=$(cat "$marker") || return 1
  sums=$(sha256sum < "$file") || return 1
  [[ $value =~ ^[0-9a-f]{64}\ [0-9a-f]{64}$ && ${value#* } == "${sums%% *}" ]] || return 1
  (cd "$state_dir" && sha256sum --strict -c "$file" >/dev/null)
}

verify_published_freeze() {
  local path
  for path in "$active_claim/freeze-capturing" "$active_claim/freeze-restored" "$active_claim/freeze-cleanup" "$state_dir/SHA256SUMS.tmp"; do
    [[ ! -e $path && ! -L $path ]] || return 1
  done
  verify_freeze_manifest "$active_claim/freeze-published" "$state_dir/SHA256SUMS"
}

# Only the verified, resumed application can seal a deletion plan. A retry
# may see a subset of the original entries, never a replacement directory.
published_cleanup_inventory() {
  local invalid
  invalid=$(find "$state_dir" -mindepth 1 \( -name $'*\n*' -o \( ! -type d \( ! -type f -o -links +1 \) \) \) -print -quit) || return 1
  [[ -z $invalid ]] || return 1
  (cd "$state_dir" && find . -mindepth 1 -printf '%D:%i:%y:%P\n' | LC_ALL=C sort)
}

cleanup_published_freeze() {
  local intent="$active_claim/freeze-cleanup" published="$active_claim/freeze-published" resumed="$active_claim/downtime-resumed"
  local fingerprint binding image inventory extra identity=absent point=absent stored metadata plan digest
  freeze_private_file "$published" 400 || return 1
  freeze_private_file "$resumed" 400 || return 1
  [[ $(<"$published") =~ ^[0-9a-f]{64}\ [0-9a-f]{64}$ && ! -L $state_dir && ! -L $active_claim/plaintext-cleaned ]] || return 1
  image=$(jq -er '.evidence.production_current_image_id' "$active_claim/gate.json") || return 1
  [[ $(<"$resumed") == "$release_id $image" ]] || return 1
  fingerprint=$(freeze_fingerprint cleanup) || return 1
  binding=$(sha256sum "$published" "$resumed" | sha256sum) || return 1
  if [[ -e $state_dir ]]; then
    [[ -d $state_dir ]] || return 1
    metadata=$(stat -c '%u:%g:%a' "$state_dir") || return 1
    [[ $metadata == 0:0:700 ]] || return 1
    identity=$(stat -c '%d:%i' "$state_dir") || return 1
    [[ $identity =~ ^[0-9]+:[0-9]+$ ]] || return 1
    inventory=$(published_cleanup_inventory) || return 1
    if [[ -e $state_dir/recovery-point.age || -e $state_dir/recovery-point.age.sha256 ]]; then
      [[ -f $state_dir/recovery-point.age && -f $state_dir/recovery-point.age.sha256 &&
         -f $state_dir/pre-image-id && $(<"$state_dir/pre-image-id") == "$image" ]] || return 1
      point=$(sha256sum < "$state_dir/recovery-point.age") || return 1
      point=${point%% *}
      [[ $(<"$state_dir/recovery-point.age.sha256") == "$point  recovery-point.age" ]] || return 1
    fi
  fi
  if [[ -e $intent || -L $intent ]]; then
    freeze_private_file "$intent" 400 || return 1
    read -r stored < "$intent" || return 1
    plan=$(tail -n +2 "$intent") || return 1
    digest=$(printf '%s\n' "$plan" | sha256sum) || return 1
    [[ $stored == "$fingerprint ${binding%% *} $point ${digest%% *}" && $plan == *$'\n'* ]] || return 1
    if [[ $identity == absent ]]; then
      return 0
    fi
    [[ ${plan%%$'\n'*} == "$identity" ]] || return 1
    if [[ -n $inventory ]]; then
      extra=$(tail -n +3 "$intent" | LC_ALL=C comm -23 <(printf '%s\n' "$inventory") -) || return 1
      [[ -z $extra ]] || return 1
    fi
  else
    [[ $identity != absent && ! -e $active_claim/plaintext-cleaned && ! -L $active_claim/plaintext-cleaned ]] || return 1
    verify_published_freeze || return 1
    [[ -f $state_dir/restored.committed && -f $state_dir/downtime-resume-intent &&
       $(<"$state_dir/downtime-resume-intent") == "$release_id" ]] || return 1
    assert_cleanup_state "$state_dir/nginx-ingress-transaction" || return 1
    verify_migrations_restored || return 1
    plan="$identity"$'\n'"$inventory"
    digest=$(printf '%s\n' "$plan" | sha256sum) || return 1
    freeze_marker "$intent" "$fingerprint ${binding%% *} $point ${digest%% *}"$'\n'"$plan" || return 1
  fi
  if [[ $point == absent ]]; then
    rm -rf -- "$state_dir" || return 1
  else
    find "$state_dir" -mindepth 1 -maxdepth 1 \
      ! -name recovery-point.age ! -name recovery-point.age.sha256 ! -name pre-image-id \
      ! -name backup-result ! -name backup-result.sha256 ! -name backup-failure \
      -exec rm -rf -- {} + || return 1
    state_cleanup=recovery_point_preserved
  fi
}

freeze_inventory() {
  local path real metadata name
  local -a files
  real=$(realpath -e -- "$state_dir") || return 1
  metadata=$(stat -c '%u:%g:%a' "$state_dir") || return 1
  [[ $real == "$state_dir" && $metadata == 0:0:700 ]] || return 1
  load_release_compose_files /opt/sub2api || return 1
  sub2api_capture_nul files find "$state_dir" -mindepth 1 -maxdepth 1 -print0 || return 1
  for path in "${files[@]}"; do
    name=${path##*/}
    freeze_private_file "$path" 600 || return 1
    case "$name" in
      sub2api-backup.service|sub2api-backup.timer|sub2api-backup.service.enabled|sub2api-backup.timer.enabled|sub2api-backup.service.active|sub2api-backup.timer.active|backup-units.sha256|masked.committed|restored.committed) ;;
      .env|no-release-active-override|pre-image-id|pre-image-ref|pre-active-app|pre-migrations.tsv|nginx-upstream.conf|old-slot|old-container-id|SHA256SUMS.tmp|SHA256SUMS) ;;
      *) [[ " ${release_compose_files[*]} " == *" $name "* && $name =~ ^[A-Za-z0-9_.-]+\.ya?ml$ ]] || return 1 ;;
    esac
  done
  freeze_files=("${files[@]}")
}

verify_interrupted_freeze() {
  local marker="$active_claim/freeze-capturing" value sums staging path
  local unit actual enabled status digest snapshot masked=0 units_unchanged=true
  local -a units=("${freeze_units[@]}") freeze_files=()
  for path in "$active_claim/freeze-restored" "$active_claim/downtime-resumed" "$active_claim/plaintext-cleaned"; do
    [[ ! -e $path && ! -L $path ]] || return 1
  done
  freeze_private_file "$marker" 400 || return 1
  value=$(cat "$marker") || return 1
  [[ $value =~ ^[0-9a-f]{64}(\ [0-9a-f]{64})?$ && ${value%% *} == "$1" ]] || return 1
  staging=$(find /opt/sub2api/backups/release-state -mindepth 1 -maxdepth 1 -name ".$release_id.staging.*" -print -quit) || return 1
  [[ -z $staging ]] || return 1
  freeze_inventory || return 1
  if [[ $value != "$1" ]]; then
    sums="$state_dir/SHA256SUMS"
    if [[ -f $sums.tmp ]]; then
      [[ ! -e $sums ]] || return 1
      sums+=.tmp
    fi
    verify_freeze_manifest "$marker" "$sums" || return 1
  else
    [[ ! -e $state_dir/SHA256SUMS ]] || return 1
  fi
  snapshot=$(cd "$state_dir" && sha256sum "${units[@]}" "${units[@]/%/.enabled}" "${units[@]/%/.active}") || return 1
  printf '%s\n' "$snapshot" | cmp -s - "$state_dir/backup-units.sha256" || return 1
  digest=$(freeze_fingerprint snapshot) || return 1
  [[ $digest == "$1" ]] || return 1
  for unit in "${units[@]}"; do
    path="$freeze_system/$unit"
    enabled=$(sub2api_required_systemctl is-enabled "$unit") || return 1
    status=$(sub2api_required_systemctl is-active "$unit") || return 1
    if [[ -L $path ]]; then
      actual=$(readlink -- "$path") || return 1
      [[ $actual == /dev/null && $enabled == masked && $status == inactive ]] || return 1
      masked=$((masked + 1))
    else
      [[ -f $path && $enabled == "$(<"$state_dir/$unit.enabled")" ]] || return 1
      [[ $status == inactive || $status == "$(<"$state_dir/$unit.active")" ]] || return 1
      [[ $status == "$(<"$state_dir/$unit.active")" ]] || units_unchanged=false
      cmp -s "$path" "$state_dir/$unit" || return 1
    fi
  done
  if [[ -f $state_dir/masked.committed ]]; then
    [[ $(<"$state_dir/masked.committed") =~ ^masked_at=[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || return 1
  else
    # A mask aborted before the commit can only have the six originals and
    # their digest. Reject loss of the marker after capture has begun.
    [[ ${#freeze_files[@]} == 7 || ( ${#freeze_files[@]} == 8 && -f $state_dir/restored.committed ) ]] || return 1
    if (( masked == 0 )) && [[ $units_unchanged == true && ! -f $state_dir/restored.committed ]]; then
      freeze_units_unchanged=true
    fi
  fi
  if [[ -f $state_dir/restored.committed ]]; then
    [[ $(<"$state_dir/restored.committed") =~ ^restored_at=[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || return 1
  fi
}

recover_incomplete_freeze() {
  local pending="$active_claim/freeze-capturing" restored="$active_claim/freeze-restored" marker digest image
  local freeze_expected value staging
  local -a freeze_files=()
  marker=$restored
  if [[ -e $pending || -L $pending ]]; then
    [[ ! -e $restored && ! -L $restored && ! -e $active_claim/downtime-resumed && ! -L $active_claim/downtime-resumed ]] || return 1
    marker=$pending
  fi
  freeze_private_file "$marker" 400 || return 1
  value=$(cat "$marker") || return 1
  [[ $value =~ ^[0-9a-f]{64}(\ [0-9a-f]{64})?$ ]] || return 1
  freeze_expected=${value%% *}
  staging=$(find /opt/sub2api/backups/release-state -mindepth 1 -maxdepth 1 -name ".$release_id.staging.*" -print -quit) || return 1
  [[ -z $staging && ! -L $state_dir && ! -L $active_claim/plaintext-cleaned ]] || return 1
  if [[ -e $active_claim/plaintext-cleaned ]]; then
    [[ $marker == "$restored" && ! -e $state_dir && -f $active_claim/downtime-resumed ]] || return 1
    freeze_private_file "$active_claim/plaintext-cleaned" 400 || return 1
  fi
  if [[ $marker == "$pending" ]]; then
    if [[ -d $state_dir ]]; then
      STATE_ROOT=/opt/sub2api/backups/release-state STATE_DIR="$state_dir" \
        "$assets_dir/restore-backup-units.sh" --interrupted-freeze "$freeze_expected" >/dev/null || return 1
    else
      [[ ! -e $state_dir && $value == "$freeze_expected" ]] || return 1
    fi
  fi
  if [[ -e $state_dir || -L $state_dir ]]; then freeze_inventory || return 1; fi
  digest=$(freeze_fingerprint live) || return 1
  [[ $digest == "$freeze_expected" ]] || return 1
  if [[ $marker == "$pending" ]]; then mv -T -- "$pending" "$restored" || return 1; fi
  image=$(jq -er '.evidence.production_current_image_id' "$active_claim/gate.json") || return 1
  if [[ -e $active_claim/downtime-resumed || -L $active_claim/downtime-resumed ]]; then
    freeze_private_file "$active_claim/downtime-resumed" 400 || return 1
    [[ $(<"$active_claim/downtime-resumed") == "$release_id $image" ]] || return 1
  else
    freeze_marker "$active_claim/downtime-resumed" "$release_id $image" || return 1
  fi
  if (( ${#freeze_files[@]} )); then rm -f -- "${freeze_files[@]}" || return 1; fi
  if [[ -d $state_dir ]]; then rmdir -- "$state_dir" || return 1; fi
  [[ ! -e $state_dir && ! -L $state_dir ]] || return 1
  printf 'backup_units_restored=true\nrunning_image_id=%s\n' "$image"
}

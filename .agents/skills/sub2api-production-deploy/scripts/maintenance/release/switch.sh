#!/usr/bin/env bash
set -Eeuo pipefail

deploy_dir=${DEPLOY_DIR:-/opt/sub2api}
release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
pre_state_dir="/opt/sub2api/backups/release-state/${release_dir##*/}"
switch_init_failure_file="$pre_state_dir/switch-init-failure"
record_switch_init_failure() {
  local code=${1:-unknown}
  local failed_line=${2:-unknown}
  if [[ -d $pre_state_dir && ! -L $pre_state_dir ]]; then
    local tmp="$switch_init_failure_file.tmp.$$"
    if printf 'switch_failure_stage=initialized\nswitch_failure_substage=initial_contract\nswitch_failure_code=%s\nswitch_failure_line=%s\n' "$code" "$failed_line" > "$tmp" &&
      chmod 600 "$tmp" && mv -T -- "$tmp" "$switch_init_failure_file"; then
      :
    else
      rm -f -- "$tmp"
    fi
  fi
  exit 1
}
trap 'record_switch_init_failure context_source "$LINENO"' ERR
source /opt/sub2api/releases/.active-release/assets/context.sh
trap - ERR
release_profile=$profile
if [[ $profile == 238 || $profile == 239 || $profile == 240 || $profile == 241 ]]; then
  # Profiles 238-241 all inherit profile-237 schema assertions. Keep the
  # original release_profile intact for their migration-specific handling.
  profile=237
fi
cd "$deploy_dir"
load_release_compose_files "$deploy_dir"
bg_retry=false
bg_start=false
if [[ $deployment_mode == downtime ]]; then
  source "$assets_dir/downtime.sh"
  exec 9>/run/lock/sub2api-backup-global.lock
  flock -n 9
  assert_downtime_frozen
else
  _required_1=$(docker inspect -f '{{.State.Health.Status}}' "$active_container")
  [[ ${_required_1} == healthy ]]
  _required_2=$(systemctl is-active nginx)
  [[ ${_required_2} == active ]]
  if [[ ${blue_green_v1:-false} == true ]]; then
    exec 8>/run/lock/sub2api-production-release.lock
    flock -n 8
    exec 9>/run/lock/sub2api-backup-global.lock
    flock -n 9
    (cd "$state_dir" && sha256sum --status -c SHA256SUMS)
    [[ ${BG_PHASE:-} == migrate || ${BG_PHASE:-} == start ]]
    if [[ $BG_PHASE == start ]]; then
      bg_start=true
      bg_same_record backup-verified "$release_id" "$(sha256sum "$state_dir/backup-result" | awk '{print $1}')"
    else
      bg_verify_backup
    fi
    old_image=$(<"$state_dir/pre-image-id")
    [[ $(jq -er '.manifest.expires_at' "$active_claim/gate.json") -gt $(date +%s) ]]
    gate_digest=$(sha256sum "$active_claim/gate.json" | awk '{print $1}')
    if [[ $bg_start == true || ( ${BG_RESUME:-false} == true && -e $state_dir/bg-migration-intent ) ]]; then
      bg_same_record migration-intent "$release_id" "$old_image" "$candidate_image_id" "$gate_digest"
      [[ ! -e $state_dir/bg-candidate-intent && ! -e $state_dir/bg-rollback-intent ]]
      bg_retry=true
    else
      [[ ! -e $state_dir/bg-migration-intent && ! -L $state_dir/bg-migration-intent ]]
    fi
    bg_baseline
  fi
fi
_required_3=$(docker image inspect -f '{{.Id}}' "$candidate_image_id")
[[ ${_required_3} == "$candidate_image_id" ]]
[[ -d $state_dir && ! -L $state_dir ]]
switch_stage_file="$state_dir/switch-stage"
mark_switch_stage() {
  local value=${1:?switch stage is required}
  [[ $value =~ ^(initialized|downtime_stopped|migration_started|migration_completed|schema_verified|migration_committed|downtime_compose_prepared|candidate_started|candidate_healthy|candidate_network_verified|candidate_port_verified|candidate_probe_started|candidate_http_verified|candidate_headers_verified|background_activated|active_health_verified|prompt_audit_verified|runtime_verified)$ ]] || return 1
  printf '%s\n' "$value" > "$switch_stage_file.tmp.$$"
  chmod 600 "$switch_stage_file.tmp.$$"
  mv -T -- "$switch_stage_file.tmp.$$" "$switch_stage_file"
}

migration_substage=not_started
migration_failure_code=none
migration_failure_file="$state_dir/migration-switch-failure"
mark_migration_substage() {
  local value=${1:?migration substage is required}
  [[ $value =~ ^(migration_record_verification|schema_contract_assertion|schema_stage_marker|migration_container_identity|migration_container_exit|migration_marker_prepare|migration_marker_manifest|migration_marker_publish|migration_195_postflight)$ ]] || return 1
  migration_substage=$value
  local tmp="$state_dir/migration-switch-substage.tmp.$$"
  printf '%s\n' "$value" > "$tmp"
  chmod 600 "$tmp"
  mv -T -- "$tmp" "$state_dir/migration-switch-substage"
}

mark_migration_failure_context() {
  local substage=${1:?migration substage is required}
  local failure_code=${2:?migration failure code is required}
  [[ $failure_code =~ ^(migration_record_checksum|schema_assertion|schema_stage_marker|migration_container|migration_marker|migration_195_postflight)$ ]] || return 1
  migration_failure_code=$failure_code
  mark_migration_substage "$substage"
}

record_migration_failure() {
  local failure_line=${1:?migration failure line is required}
  local status=${2:?migration failure status is required}
  if [[ $status -ne 0 && $migration_substage != not_started ]]; then
    local tmp="$migration_failure_file.tmp.$$"
    local failure_stage=unknown
    if [[ -f $switch_stage_file && ! -L $switch_stage_file ]]; then
      failure_stage=$(<"$switch_stage_file")
    fi
    if [[ $failure_stage =~ ^(migration_completed|schema_verified)$ ]] &&
      printf 'switch_failure_stage=%s\nswitch_failure_substage=%s\nswitch_failure_code=%s\nswitch_failure_line=%s\n' "$failure_stage" "$migration_substage" "$migration_failure_code" "$failure_line" > "$tmp" &&
      chmod 600 "$tmp" && mv -T -- "$tmp" "$migration_failure_file"; then
      :
    else
      rm -f -- "$tmp"
    fi
  fi
  return "$status"
}
mark_switch_stage initialized
trap 'record_switch_init_failure initial_contract "$LINENO"' ERR
 if [[ $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  [[ -f $state_dir/migration-195-plan.sha256 && ! -L $state_dir/migration-195-plan.sha256 ]]
  migration_status=$(<"$state_dir/migration-195-status")
  export MIGRATION_STATUS="$migration_status"
fi
 if [[ $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  [[ -f $state_dir/migration-232-status && ! -L $state_dir/migration-232-status ]]
  migration_232_status=$(<"$state_dir/migration-232-status")
  [[ $migration_232_status == absent || $migration_232_status == verified ]]
   if [[ $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
    [[ -f $state_dir/migration-233-status && ! -L $state_dir/migration-233-status ]]
    migration_233_status=$(<"$state_dir/migration-233-status")
    [[ $migration_233_status == absent || $migration_233_status == verified ]]
  fi
   if [[ $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
    [[ -f $state_dir/migration-234-status && ! -L $state_dir/migration-234-status ]]
    migration_234_status=$(<"$state_dir/migration-234-status")
    [[ $migration_234_status == absent || $migration_234_status == verified ]]
  fi
   if [[ $release_profile == 238 || $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
    [[ -f $state_dir/migration-237-status && ! -L $state_dir/migration-237-status ]]
    migration_237_status=$(<"$state_dir/migration-237-status")
    [[ $migration_237_status == absent || $migration_237_status == verified ]]
  fi
   if [[ $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
    [[ -f $state_dir/migration-238-status && ! -L $state_dir/migration-238-status ]]
    migration_238_status=$(<"$state_dir/migration-238-status")
    [[ $migration_238_status == absent || $migration_238_status == verified ]]
    [[ -f $state_dir/migration-239-status && ! -L $state_dir/migration-239-status ]]
    migration_239_status=$(<"$state_dir/migration-239-status")
    [[ $migration_239_status == absent || $migration_239_status == verified ]]
     if [[ $release_profile == 240 || $release_profile == 241 ]]; then
      [[ -f $state_dir/migration-240-status && ! -L $state_dir/migration-240-status ]]
      migration_240_status=$(<"$state_dir/migration-240-status")
      [[ $migration_240_status == absent || $migration_240_status == verified ]]
      [[ -f $state_dir/migration-241-status && ! -L $state_dir/migration-241-status ]]
      migration_241_status=$(<"$state_dir/migration-241-status")
      [[ $migration_241_status == absent || $migration_241_status == verified ]]
      if [[ $release_profile == 241 ]]; then
        for number in 242 243 244 245; do
          status_file="$state_dir/migration-${number}-status"
          [[ -f $status_file && ! -L $status_file ]]
          status=$(<"$status_file")
          [[ $status == absent || $status == verified ]]
        done
      fi
    fi
  fi
fi
active_compose_json=$(docker compose "${release_compose_args[@]}" config --format json)
candidate_network_mode=$(sub2api_compose_network_mode "$active_compose_json" "$active_port")
candidate_health_url=$(sub2api_healthcheck_url "$candidate_network_mode" "$candidate_port")
candidate_override="$state_dir/docker-compose.release-candidate.yml"
override_tmp="$candidate_override.tmp.$$"
{
  printf 'services:\n  sub2api:\n    image: %s\n    environment:\n' "$candidate_image_id"
  if [[ $candidate_network_mode == host ]]; then
    printf '      SERVER_HOST: 127.0.0.1\n      SERVER_PORT: "%s"\n' "$candidate_port"
  else
    printf '      SERVER_HOST: 0.0.0.0\n      SERVER_PORT: "8080"\n'
  fi
  printf '      UPSTREAM_SYNC_AUTO_ENABLED: ${UPSTREAM_SYNC_AUTO_ENABLED:-true}\n'
  printf '    healthcheck:\n'
  printf '      test: ["CMD", "wget", "-q", "-T", "5", "-O", "/dev/null", "%s"]\n' "$candidate_health_url"
} > "$override_tmp"
chmod 600 "$override_tmp"
mv -T -- "$override_tmp" "$candidate_override"
export BIND_HOST=127.0.0.1
export SERVER_PORT="$candidate_port"
candidate_compose_args=("${release_compose_args[@]}" -f "$candidate_override")
compose_image=$(docker compose "${candidate_compose_args[@]}" config --format json | jq -r '.services.sub2api.image // empty')
_required_4=$(docker image inspect -f '{{.Id}}' "$compose_image")
[[ ${_required_4} == "$candidate_image_id" ]]
candidate_compose_json=$(docker compose "${candidate_compose_args[@]}" config --format json)
_required_5=$(sub2api_compose_network_mode "$candidate_compose_json" "$candidate_port")
[[ ${_required_5} == "$candidate_network_mode" ]]
assert_sub2api_healthcheck_contract "$candidate_compose_json" "$candidate_network_mode" "$candidate_port"
jq -e '.services.sub2api.environment.UPSTREAM_SYNC_AUTO_ENABLED == "true"' <<<"$candidate_compose_json" >/dev/null
manifest_schema=$(jq -er '.manifest.schema' "$active_claim/gate.json")
if [[ $manifest_schema == 2 ]]; then
  migration_inventory=$(jq -r '.evidence.migration_evidence.pending[]?.filename' "$active_claim/gate.json")
  migrations=()
  if [[ -n $migration_inventory ]]; then mapfile -t migrations <<<"$migration_inventory"; fi
else
  migration_inventory=$(jq -r '.manifest.migrations[]' "$active_claim/gate.json")
  migrations=()
  if [[ -n $migration_inventory ]]; then mapfile -t migrations <<<"$migration_inventory"; fi
fi
if [[ $bg_start == true ]]; then
  [[ $manifest_schema == 2 && -f $state_dir/migration-committed && ! -L $state_dir/migration-committed ]]
  _required_arg_4=$(jq -er '.manifest.catalog_sha256' "$active_claim/gate.json")
  bg_same_record migration-verified "$release_id" "$_required_arg_4" "$gate_digest"
  bg_same_record migration-checked "$release_id" "$gate_digest" "$(sha256sum "$state_dir/migration-committed" | awk '{print $1}')"
  bg_restart_proof check "$active_container" "$active_instance_id" "$active_release_id" "$old_image"
  trap - ERR
else
migration_container="sub2api-migrate-$release_id"
if [[ $bg_retry == true ]]; then
  prior_migration=$(<"$state_dir/bg-migration-container")
  [[ $prior_migration == "$migration_container" || $prior_migration == "$migration_container-retry-"* ]]
  if [[ -n $(docker ps -aq -f "name=^${prior_migration}$") ]]; then
    prior_identity=$(docker inspect -f '{{.Image}} {{.State.Status}}' "$prior_migration")
    [[ $prior_identity == "$candidate_image_id exited" ]]
  fi
  migration_container="$migration_container-retry-$$"
fi
_required_6=$(docker ps -aq -f "name=^${migration_container}$")
[[ -z ${_required_6} ]]
if [[ $deployment_mode == downtime ]]; then
  billing_database_selection switch
  mark_switch_stage downtime_stopped
fi
begin_migration() {
  if [[ $deployment_mode == downtime ]]; then
    assert_downtime_point
    if (( context_profile >= 297 )); then assert_billing_volume "$candidate_compose_json" "$(sed -n '4p' "$state_dir/billing-fence")"; fi
    assert_legacy_handoff ordinary-to-managed check
    assert_downtime_point
  fi
  mark_switch_stage migration_started
}
if [[ $manifest_schema == 2 ]]; then
  execution_plan="$state_dir/migration-plan.json"
  migration_plan_stderr="$state_dir/migration-plan.stderr"
  if [[ $bg_retry == true ]]; then migration_plan_stderr="$state_dir/migration-plan-retry.$$.stderr"; fi
  migration_plan_stderr_tmp="$migration_plan_stderr.tmp.$$"
  [[ ! -e $migration_plan_stderr && ! -L $migration_plan_stderr ]]
  : > "$migration_plan_stderr_tmp"
  chmod 600 "$migration_plan_stderr_tmp"
  mv -T -- "$migration_plan_stderr_tmp" "$migration_plan_stderr"
  expected_pending=$(jq -c '.evidence.migration_evidence.pending | map({filename,checksum}) | sort_by(.filename, .checksum)' "$active_claim/gate.json")
  expected_catalog=$(jq -er '.manifest.catalog_sha256' "$active_claim/gate.json")
  expected_policy=$(jq -er '.manifest.checksum_policy_sha256' "$active_claim/gate.json")
  expected_snapshot=$(jq -er '.evidence.production_snapshot_sha256' "$active_claim/gate.json")
  plan_verified=false
  for plan_attempt in 1 2 3; do
    execution_plan_tmp="$execution_plan.tmp.$$.${plan_attempt}"
    planner_exit=0
    if docker compose "${candidate_compose_args[@]}" run --rm --no-deps sub2api /app/sub2api --migration-plan-json > "$execution_plan_tmp" 2>> "$migration_plan_stderr"; then
      planner_exit=0
    else
      planner_exit=$?
    fi
    plan_valid=false
    actual_pending='[]'
    actual_pending_count=unknown
    actual_pending_sha256=unknown
    actual_catalog=unknown
    actual_policy=unknown
    if [[ $planner_exit -eq 0 ]] && jq -e 'type == "object" and (.conflicts|length)==0 and (.unknown|length)==0 and .existing_checksums_verified==true' "$execution_plan_tmp" >/dev/null 2>&1; then
      plan_valid=true
      actual_pending=$(jq -c '.pending | map({filename,checksum}) | sort_by(.filename, .checksum)' "$execution_plan_tmp")
      actual_pending_count=$(jq -r 'length' <<<"$actual_pending")
      actual_pending_sha256=$(printf '%s' "$actual_pending" | sha256sum | awk '{print $1}')
      actual_catalog=$(jq -er '.catalog_sha256' "$execution_plan_tmp")
      actual_policy=$(jq -er '.checksum_policy_sha256' "$execution_plan_tmp")
    fi
    pending_matches=false
    if [[ $actual_pending == "$expected_pending" ]] || { [[ $bg_retry == true ]] && bg_pending_matches "$expected_pending" "$actual_pending"; }; then pending_matches=true; fi
    if [[ $plan_valid == true && $pending_matches == true && $actual_catalog == "$expected_catalog" && $actual_policy == "$expected_policy" ]]; then
      # The migration runner drops privileges to the application user. Keep
      # the verified plan root-owned and read-only, but readable by that user.
      chmod 444 "$execution_plan_tmp"
      mv -T -- "$execution_plan_tmp" "$execution_plan"
      plan_verified=true
      break
    fi

    # A retry is safe only while the production migration snapshot remains
    # byte-for-byte bound to the signed Gate. This distinguishes a transient
    # read/planner inconsistency from real production drift after preflight.
    snapshot_rows=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT COALESCE(json_agg(json_build_object('filename',filename,'checksum',checksum) ORDER BY filename),'[]'::json) FROM schema_migrations" | tr -d '\r\n')
    current_image=$(docker inspect -f '{{.Image}}' "$active_container")
    image_ref=$(docker inspect -f '{{.Config.Image}}' "$active_container")
    source "$assets_dir/runtime-identity.sh"
    resolve_production_commit "$current_image" "$image_ref"
    snapshot_document=$(jq -cSn --arg image "$current_image" --arg commit "$production_current_commit_sha" --argjson rows "$snapshot_rows" '{current_image_id:$image,production_current_commit_sha:$commit,schema_migrations:$rows}')
    current_snapshot=$(printf '%s' "$snapshot_document" | sha256sum | awk '{print $1}')
    [[ $current_snapshot == "$expected_snapshot" ]]

    mismatch_tmp="$state_dir/migration-plan-mismatch.tmp.$$"
    _required_arg_2=$(jq -r 'length' <<<"$expected_pending")
    _required_arg_1=$(printf '%s' "$expected_pending" | sha256sum | awk '{print $1}')
    printf 'attempt=%s\nplanner_exit=%s\nplan_valid=%s\nactual_pending_count=%s\nexpected_pending_count=%s\nactual_pending_sha256=%s\nexpected_pending_sha256=%s\ncatalog_matches=%s\npolicy_matches=%s\n' \
      "$plan_attempt" \
      "$planner_exit" \
      "$plan_valid" \
      "$actual_pending_count" \
      "${_required_arg_2}" \
      "$actual_pending_sha256" \
      "${_required_arg_1}" \
      "$([[ $actual_catalog == "$expected_catalog" ]] && echo true || echo false)" \
      "$([[ $actual_policy == "$expected_policy" ]] && echo true || echo false)" > "$mismatch_tmp"
    chmod 600 "$mismatch_tmp"
    mv -T -- "$mismatch_tmp" "$state_dir/migration-plan-mismatch"
    rm -f -- "$execution_plan_tmp"
    [[ $plan_attempt -eq 3 ]] || sleep 2
  done
  [[ $plan_verified == true ]]
  begin_migration
  if [[ ${blue_green_v1:-false} == true ]]; then
    input_dir="$state_dir/online-input-$$"
    bg_signed_inputs "$input_dir"
    bg_restart_proof arm "$active_container" "$active_instance_id" "$active_release_id" "$old_image"
    bg_record migration-container "$migration_container"
    bg_record migration-intent "$release_id" "$old_image" "$candidate_image_id" "$gate_digest"
    online_result=$(docker compose "${candidate_compose_args[@]}" run -T \
      -v "$input_dir/gate.json:/input/gate.json:ro" -v "$input_dir/gate.sig:/input/gate.sig:ro" \
      -v "$input_dir/gate.pub:/input/gate.pub:ro" \
      -e "SUB2API_RELEASE_ID=$release_id" -e "SUB2API_OLD_IMAGE_ID=$old_image" -e "SUB2API_CANDIDATE_IMAGE_ID=$candidate_image_id" \
      --name "$migration_container" --no-deps sub2api /app/sub2api --migration-online-json /input/gate.json)
    jq -es --arg id "$release_id" --arg catalog "$expected_catalog" \
      '. == [{online_migration_verified:true,release_id:$id,catalog_sha256:$catalog,pending:[]}]' <<<"$online_result" >/dev/null
    bg_restart_proof confirm "$active_container" "$active_instance_id" "$active_release_id" "$old_image"
    bg_record migration-verified "$release_id" "$expected_catalog" "$gate_digest"
  else
    run_release_logged_command docker compose "${candidate_compose_args[@]}" run -v "$execution_plan:/input/migration-plan.json:ro" --name "$migration_container" --no-deps sub2api /app/sub2api --migration-apply-plan-json /input/migration-plan.json
  fi
else
  begin_migration
  run_release_logged_command docker compose "${candidate_compose_args[@]}" run --name "$migration_container" --no-deps sub2api /app/sub2api --migrate-only
fi
mark_switch_stage migration_completed
trap 'record_migration_failure "$LINENO" "$?"' ERR
mark_migration_failure_context migration_record_verification migration_record_checksum
if [[ $manifest_schema == 2 ]]; then
  _required_inventory_4=$(jq -r '.evidence.migration_evidence.pending[] | [.filename,.checksum] | @tsv' "$active_claim/gate.json")
  while IFS=$'\t' read -r migration migration_checksum; do
    [[ -n $migration ]] || continue
    recorded=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT checksum FROM schema_migrations WHERE filename='$migration'")
    [[ $recorded == "$migration_checksum" ]]
  done <<<"$_required_inventory_4"
  final_plan="$state_dir/migration-plan-final.json"
  docker compose "${candidate_compose_args[@]}" run --rm --no-deps sub2api /app/sub2api --migration-plan-json > "$final_plan"
  jq -e '(.pending|length)==0 and (.conflicts|length)==0 and (.unknown|length)==0 and .existing_checksums_verified==true' "$final_plan" >/dev/null
  _required_10=$(jq -er '.catalog_sha256' "$final_plan")
  _required_9=$(jq -er '.manifest.catalog_sha256' "$active_claim/gate.json")
  [[ ${_required_10} == ${_required_9} ]]
  _required_12=$(jq -er '.checksum_policy_sha256' "$final_plan")
  _required_11=$(jq -er '.manifest.checksum_policy_sha256' "$active_claim/gate.json")
  [[ ${_required_12} == ${_required_11} ]]
  chmod 600 "$final_plan"
else
  _required_inventory_3=$(jq -r '.manifest.migration_sha256 | to_entries[] | [.key,.value] | @tsv' "$active_claim/gate.json")
  while IFS=$'\t' read -r migration migration_checksum; do
    [[ -n $migration ]] || continue
    recorded=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT checksum FROM schema_migrations WHERE filename='$migration'")
    [[ $recorded == "$migration_checksum" ]]
  done <<<"$_required_inventory_3"
fi
mark_migration_failure_context schema_contract_assertion schema_assertion
  if [[ $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  managed_monitor_key_name_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT character_maximum_length, (SELECT COUNT(*) FROM api_keys k JOIN channel_monitors m ON m.id=k.managed_monitor_id AND m.managed_api_key_id=k.id WHERE k.purpose='managed_monitor' AND k.deleted_at IS NULL AND k.name IS DISTINCT FROM '监控-' || BTRIM(m.name)) FROM information_schema.columns WHERE table_schema='public' AND table_name='api_keys' AND column_name='name'")
  [[ $managed_monitor_key_name_state == '103|0' ]]
fi
  if [[ $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  reasoning_effort_policy_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT COALESCE(MAX(CASE WHEN column_name='max_reasoning_effort' THEN data_type || ':' || is_nullable || ':' || column_default END),''), COALESCE(MAX(CASE WHEN column_name='reasoning_effort_mappings' THEN data_type || ':' || is_nullable || ':' || column_default END),'') FROM information_schema.columns WHERE table_schema='public' AND table_name='groups' AND column_name IN ('max_reasoning_effort','reasoning_effort_mappings')")
  [[ $reasoning_effort_policy_state == *'character varying:NO:'*"''::character varying"*'|'*'jsonb:NO:'*"'[]'::jsonb"* ]]
fi
  if [[ $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  alipay_mobile_precreate_deep_link_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT COUNT(*), COUNT(*) FILTER (WHERE value IN ('true','false')) FROM settings WHERE key='ALIPAY_MOBILE_PRECREATE_DEEP_LINK'")
  [[ $alipay_mobile_precreate_deep_link_state == '1|1' ]]
  group_auth_cache_image_generation_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT COUNT(*) FILTER (WHERE pg_get_functiondef(p.oid) LIKE '%OLD.allow_image_generation IS NOT DISTINCT FROM NEW.allow_image_generation%'), (SELECT COUNT(*) FROM pg_trigger t WHERE t.tgrelid='groups'::regclass AND t.tgname='trg_groups_auth_cache_invalidation' AND NOT t.tgisinternal AND t.tgenabled <> 'D') FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname='enqueue_group_auth_cache_invalidation' AND pg_get_function_identity_arguments(p.oid)=''")
  [[ $group_auth_cache_image_generation_state == '1|1' ]]
  composite_model_routes_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='composite_model_routes'), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid='composite_model_routes'::regclass AND contype='c' AND conname IN ('composite_model_routes_match_type_check','composite_model_routes_endpoint_check','composite_model_routes_target_platform_check')), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid='composite_model_routes'::regclass AND contype='f' AND confrelid='groups'::regclass AND confdeltype='c'), (SELECT COUNT(*) FROM pg_indexes WHERE schemaname='public' AND tablename='composite_model_routes' AND indexname IN ('idx_composite_model_routes_unique_active','idx_composite_model_routes_group_enabled','idx_composite_model_routes_group_priority'))")
  [[ $composite_model_routes_state == '13|3|1|3' ]]
fi
if [[ $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  session_id_columns_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT COUNT(*) FILTER (WHERE table_name='usage_logs' AND data_type='character varying' AND character_maximum_length=255 AND is_nullable='YES'), COUNT(*) FILTER (WHERE table_name='batch_image_jobs' AND data_type='character varying' AND character_maximum_length=255 AND is_nullable='YES') FROM information_schema.columns WHERE table_schema='public' AND column_name='session_id'")
  [[ $session_id_columns_state == '1|1' ]]
  live_request_type_state=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT COUNT(*)=1 AND BOOL_AND(pg_get_constraintdef(oid) LIKE '%request_type <= 5%') FROM pg_constraint WHERE conrelid='usage_logs'::regclass AND conname='usage_logs_request_type_check'")
  [[ $live_request_type_state == t ]]
  group_allow_live_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT data_type,is_nullable,column_default FROM information_schema.columns WHERE table_schema='public' AND table_name='groups' AND column_name='allow_live'")
  [[ $group_allow_live_state == 'boolean|NO|false' ]]
  email_alias_index_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT i.indisvalid,i.indisready,pg_get_expr(i.indexprs,i.indrelid)='replace(lower(TRIM(BOTH FROM email)), ''.''::text, ''''::text)',pg_get_expr(i.indpred,i.indrelid)='(deleted_at IS NULL)',o.opcname='text_pattern_ops' FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_opclass o ON o.oid=i.indclass[0] WHERE c.relname='idx_users_email_dot_stripped'")
  [[ $email_alias_index_state == 't|t|t|t|t' ]]
fi
if [[ $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  passkey_schema_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT to_regclass('public.passkey_user_handles') IS NOT NULL, to_regclass('public.passkey_credentials') IS NOT NULL, (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='passkey_user_handles' AND ((column_name='user_id' AND data_type='bigint' AND is_nullable='NO') OR (column_name='user_handle' AND data_type='bytea' AND is_nullable='NO') OR (column_name='created_at' AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='passkey_credentials' AND ((column_name='id' AND data_type='bigint' AND is_nullable='NO' AND column_default LIKE 'nextval(%') OR (column_name='user_id' AND data_type='bigint' AND is_nullable='NO') OR (column_name='credential_id' AND data_type='bytea' AND is_nullable='NO') OR (column_name='name' AND data_type='character varying' AND character_maximum_length=100 AND is_nullable='NO' AND column_default LIKE '''Passkey''%') OR (column_name='credential_data' AND data_type='jsonb' AND is_nullable='NO') OR (column_name='last_used_at' AND data_type='timestamp with time zone' AND is_nullable='YES') OR (column_name IN ('created_at','updated_at') AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('passkey_user_handles'::regclass,'passkey_credentials'::regclass) AND contype='p'), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('passkey_user_handles'::regclass,'passkey_credentials'::regclass) AND contype='u'), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('passkey_user_handles'::regclass,'passkey_credentials'::regclass) AND contype='f' AND confrelid='users'::regclass AND confdeltype='c'), (SELECT COUNT(*) FROM pg_indexes WHERE schemaname='public' AND tablename='passkey_credentials' AND indexname IN ('passkey_credentials_user_id_idx','passkey_credentials_last_used_at_idx'))")
  [[ $passkey_schema_state == 't|t|3|8|2|2|2|2' ]]
fi
if [[ $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  user_usage_aggregation_schema_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT to_regclass('public.usage_dashboard_user_hourly') IS NOT NULL, to_regclass('public.usage_dashboard_user_daily') IS NOT NULL, to_regclass('public.usage_dashboard_user_backfill_state') IS NOT NULL, (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='usage_dashboard_user_hourly' AND ((column_name='bucket_start' AND data_type='timestamp with time zone' AND is_nullable='NO') OR (column_name='user_id' AND data_type='bigint' AND is_nullable='NO') OR (column_name IN ('input_tokens','output_tokens','cache_creation_tokens','cache_read_tokens') AND data_type='bigint' AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name IN ('user_spend','account_cost') AND data_type='numeric' AND numeric_precision=20 AND numeric_scale=10 AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name='computed_at' AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='usage_dashboard_user_daily' AND ((column_name='bucket_date' AND data_type='date' AND is_nullable='NO') OR (column_name='user_id' AND data_type='bigint' AND is_nullable='NO') OR (column_name IN ('input_tokens','output_tokens','cache_creation_tokens','cache_read_tokens') AND data_type='bigint' AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name IN ('user_spend','account_cost') AND data_type='numeric' AND numeric_precision=20 AND numeric_scale=10 AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name='computed_at' AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='usage_dashboard_user_backfill_state' AND ((column_name='id' AND data_type='smallint' AND is_nullable='NO') OR (column_name IN ('earliest_covered_date','last_completed_date') AND data_type='date' AND is_nullable='YES') OR (column_name='status' AND data_type='character varying' AND character_maximum_length=20 AND is_nullable='NO' AND column_default LIKE '''unavailable''%') OR (column_name IN ('coverage_start','coverage_end','target_end','completed_at') AND data_type='timestamp with time zone' AND is_nullable='YES') OR (column_name='attempt_count' AND data_type='bigint' AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name='last_error' AND data_type='text' AND is_nullable='YES') OR (column_name='updated_at' AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('usage_dashboard_user_hourly'::regclass,'usage_dashboard_user_daily'::regclass,'usage_dashboard_user_backfill_state'::regclass) AND contype='p'), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('usage_dashboard_user_hourly'::regclass,'usage_dashboard_user_daily'::regclass) AND contype='f' AND confrelid='users'::regclass AND confdeltype='c'), (SELECT COUNT(*) FROM pg_indexes WHERE schemaname='public' AND indexname IN ('idx_usage_dashboard_user_hourly_user_bucket','idx_usage_dashboard_user_daily_user_bucket')), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid='usage_dashboard_user_backfill_state'::regclass AND contype='c'), (SELECT COUNT(*)=1 AND BOOL_AND(id=1 AND status IN ('available','building','partial','unavailable')) FROM usage_dashboard_user_backfill_state)")
  [[ $user_usage_aggregation_schema_state == 't|t|t|9|9|11|3|2|2|3|t' ]]
fi
if [[ $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  group_profit_control_schema_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT COUNT(*) FILTER (WHERE column_name='profit_control_enabled' AND data_type='boolean' AND is_nullable='NO' AND column_default='false'), COUNT(*) FILTER (WHERE column_name IN ('profit_min_margin','profit_safety_buffer') AND data_type='numeric' AND numeric_precision=10 AND numeric_scale=4 AND is_nullable='NO' AND column_default='0') FROM information_schema.columns WHERE table_schema='public' AND table_name='groups'")
  [[ $group_profit_control_schema_state == '1|2' ]]
  group_profit_auth_cache_trigger_definition=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT pg_get_functiondef('enqueue_group_auth_cache_invalidation()'::regprocedure)")
  for trigger_field in status is_exclusive allow_image_generation platform subscription_type rate_multiplier peak_rate_enabled peak_start peak_end peak_rate_multiplier profit_control_enabled profit_min_margin profit_safety_buffer deleted_at; do
    grep -Fq "OLD.$trigger_field IS NOT DISTINCT FROM NEW.$trigger_field" <<<"$group_profit_auth_cache_trigger_definition"
  done
  group_profit_auth_cache_trigger_state=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT COUNT(*) FROM pg_trigger t WHERE t.tgrelid='groups'::regclass AND t.tgname='trg_groups_auth_cache_invalidation' AND NOT t.tgisinternal AND t.tgenabled <> 'D'")
  [[ $group_profit_auth_cache_trigger_state == 1 ]]
fi
if [[ $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  usage_log_response_model_schema_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT COUNT(*) FILTER (WHERE column_name='upstream_response_model' AND data_type='character varying' AND character_maximum_length=200 AND is_nullable='YES'), COUNT(*) FILTER (WHERE column_name='upstream_model_mismatch' AND data_type='boolean' AND is_nullable='YES') FROM information_schema.columns WHERE table_schema='public' AND table_name='usage_logs'")
  [[ $usage_log_response_model_schema_state == '1|1' ]]
  usage_log_upstream_model_columns_verified=true
  usage_log_model_mismatch_index_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT i.indisvalid,i.indisready,pg_get_expr(i.indpred,i.indrelid)='(upstream_model_mismatch IS TRUE)',pg_get_indexdef(i.indexrelid) LIKE '%(created_at DESC, id DESC)%' FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace n ON n.oid=t.relnamespace WHERE n.nspname='public' AND t.relname='usage_logs' AND c.relname='idx_usage_logs_upstream_model_mismatch_created_at'")
  [[ $usage_log_model_mismatch_index_state == 't|t|t|t' ]]
  usage_log_upstream_model_mismatch_index_verified=true
fi
if [[ $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  channel_monitor_v2_schema_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "WITH expected_tables(name) AS (VALUES
    ('channel_monitor_v2_config'),('channel_monitor_v2_metrics_1m'),('channel_monitor_v2_user_metrics_1m'),('channel_monitor_v2_error_metrics_1m'),('channel_monitor_v2_latency_histograms_1m'),('channel_monitor_v2_watermarks'),('channel_monitor_v2_metrics_rollup'),('channel_monitor_v2_user_metrics_rollup'),('channel_monitor_v2_error_metrics_rollup'),('channel_monitor_v2_latency_histograms_rollup')
  ), expected_indexes(name) AS (VALUES
    ('idx_channel_monitor_v2_metrics_platform_time'),('idx_channel_monitor_v2_metrics_group_time'),('idx_channel_monitor_v2_metrics_model_time'),('idx_channel_monitor_v2_user_metrics_user_time'),('idx_channel_monitor_v2_user_metrics_time'),('idx_channel_monitor_v2_errors_time'),('idx_channel_monitor_v2_errors_category_time'),('idx_channel_monitor_v2_histograms_time'),('idx_channel_monitor_v2_metrics_rollup_platform_time'),('idx_channel_monitor_v2_metrics_rollup_group_time'),('idx_channel_monitor_v2_metrics_rollup_model_time'),('idx_channel_monitor_v2_user_rollup_user_time'),('idx_channel_monitor_v2_user_rollup_time'),('idx_channel_monitor_v2_errors_rollup_time'),('idx_channel_monitor_v2_errors_rollup_category_time'),('idx_channel_monitor_v2_histograms_rollup_time')
  ) SELECT
    (SELECT COUNT(*) FROM expected_tables WHERE to_regclass('public.' || name) IS NOT NULL),
    (SELECT COUNT(*) FROM pg_constraint WHERE contype='p' AND conrelid IN (SELECT to_regclass('public.' || name) FROM expected_tables)),
    (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='channel_monitor_v2_config' AND ((column_name='id' AND data_type='smallint' AND is_nullable='NO') OR (column_name='version' AND data_type='integer' AND is_nullable='NO') OR (column_name='enabled' AND data_type='boolean' AND is_nullable='NO') OR (column_name='refresh_interval_seconds' AND data_type='integer' AND is_nullable='NO') OR (column_name='platforms' AND data_type='jsonb' AND is_nullable='NO') OR (column_name='group_ids' AND data_type='ARRAY' AND is_nullable='NO') OR (column_name='updated_by' AND data_type='bigint' AND is_nullable='YES') OR (column_name='updated_at' AND data_type='timestamp with time zone' AND is_nullable='NO') OR (column_name='ignored_error_categories' AND data_type='ARRAY' AND is_nullable='NO') OR (column_name='health_thresholds' AND data_type='jsonb' AND is_nullable='NO'))),
    (SELECT COUNT(*) FROM pg_constraint WHERE contype='c' AND conrelid IN (SELECT to_regclass('public.' || name) FROM expected_tables)),
    (SELECT COUNT(*) FROM expected_indexes e JOIN pg_class c ON c.relname=e.name JOIN pg_namespace n ON n.oid=c.relnamespace AND n.nspname='public' JOIN pg_index i ON i.indexrelid=c.oid WHERE i.indisvalid AND i.indisready),
    (SELECT COUNT(*) FROM expected_tables WHERE has_table_privilege(current_user, 'public.' || name, 'SELECT,INSERT,UPDATE,DELETE'))")
  [[ $channel_monitor_v2_schema_state == '10|10|10|9|16|10' ]]
  channel_monitor_v2_defaults_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT
    (SELECT value FROM settings WHERE key='channel_monitor_mode'),
    (SELECT value FROM settings WHERE key='channel_monitor_hide_throughput'),
    (SELECT refresh_interval_seconds FROM channel_monitor_v2_config WHERE id=1),
    (SELECT enabled FROM channel_monitor_v2_config WHERE id=1),
    (SELECT cardinality(ignored_error_categories) FROM channel_monitor_v2_config WHERE id=1),
    (SELECT (health_thresholds->>'minimum_sample')::integer FROM channel_monitor_v2_config WHERE id=1),
    (SELECT (health_thresholds->>'warning_cache_rate')::numeric FROM channel_monitor_v2_config WHERE id=1),
    (SELECT (health_thresholds->>'critical_cache_rate')::numeric FROM channel_monitor_v2_config WHERE id=1),
    (SELECT platforms::text LIKE '%gpt-5.6-luna%' FROM channel_monitor_v2_config WHERE id=1),
    (SELECT platforms::text LIKE '%lcodex%' FROM channel_monitor_v2_config WHERE id=1)")
  [[ $channel_monitor_v2_defaults_state == 'v1|true|300|t|8|50|0|0|t|f' ]]
  group_media_pricing_schema_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT
    COUNT(*) FILTER (WHERE column_name='video_model_prices' AND data_type='jsonb' AND is_nullable='YES'),
    COUNT(*) FILTER (WHERE column_name IN ('audio_realtime_price_per_min','audio_tts_price_per_million_chars','audio_stt_price_per_hour','search_price_per_1k') AND data_type='numeric' AND numeric_precision=20 AND numeric_scale=8 AND is_nullable='YES')
  FROM information_schema.columns WHERE table_schema='public' AND table_name='groups'")
  [[ $group_media_pricing_schema_state == '1|4' ]]
  MIGRATION_STATUS="$migration_232_status" "$assets_dir/migration-232-assert.sh" postflight
  if [[ $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
    MIGRATION_STATUS="$migration_233_status" "$assets_dir/migration-233-assert.sh" postflight
  fi
  if [[ $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
    group_model_pricing_schema_state=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT COUNT(*) FILTER (WHERE column_name='long_context_pricing_enabled' AND data_type='boolean' AND is_nullable='NO' AND column_default='true'), COUNT(*) FILTER (WHERE column_name='model_pricing' AND data_type='jsonb' AND is_nullable='YES') FROM information_schema.columns WHERE table_schema='public' AND table_name='groups'")
    [[ $group_model_pricing_schema_state == '1|1' ]]
    MIGRATION_STATUS="$migration_234_status" "$assets_dir/migration-234-assert.sh" postflight
  fi
  channel_monitor_v2_schema_verified=true
  channel_monitor_v2_defaults_verified=true
  group_media_pricing_schema_verified=true
  group_media_auth_cache_trigger_verified=true
fi
if [[ $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  migration_239_context="$state_dir/migration-239-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_239_context"
  chmod 400 "$migration_239_context"
  ASSERT_CONTEXT_FILE="$migration_239_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER=sub2api ASSERT_DB_NAME=sub2api MIGRATION_STATUS="$migration_239_status" RELEASE_DIR="$state_dir" "$assets_dir/migration-239-assert.sh" postflight
fi
if [[ $release_profile == 240 || $release_profile == 241 ]]; then
  migration_240_context="$state_dir/migration-240-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_240_context"
  chmod 400 "$migration_240_context"
  ASSERT_CONTEXT_FILE="$migration_240_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER=sub2api ASSERT_DB_NAME=sub2api MIGRATION_STATUS="$migration_240_status" RELEASE_DIR="$state_dir" "$assets_dir/migration-240-assert.sh" postflight
  printf 'migration_240_schema_state=verified\n'
  printf 'migration_240_schema_verified=true\n'
  printf 'migration_240_postflight=pass\n'
  migration_241_context="$state_dir/migration-241-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_241_context"
  chmod 400 "$migration_241_context"
  ASSERT_CONTEXT_FILE="$migration_241_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER=sub2api ASSERT_DB_NAME=sub2api MIGRATION_STATUS="$migration_241_status" RELEASE_DIR="$state_dir" "$assets_dir/migration-241-assert.sh" postflight
  printf 'migration_241_schema_state=verified\n'
  printf 'migration_241_schema_verified=true\n'
  printf 'migration_241_postflight=pass\n'
  if [[ $release_profile == 241 ]]; then
    for number in 242 243 244 245; do
      context="$state_dir/migration-${number}-context.sh"
      printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$context"
      chmod 400 "$context"
      status_file="$state_dir/migration-${number}-status"
      status=$(<"$status_file")
      ASSERT_CONTEXT_FILE="$context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER=sub2api ASSERT_DB_NAME=sub2api MIGRATION_STATUS="$status" RELEASE_DIR="$state_dir" "$assets_dir/migration-${number}-assert.sh" postflight
      printf 'migration_%s_schema_state=verified\n' "$number"
      printf 'migration_%s_schema_verified=true\n' "$number"
      printf 'migration_%s_postflight=pass\n' "$number"
    done
  fi
fi
mark_migration_failure_context schema_stage_marker schema_stage_marker
if [[ ( ${release_profile_contract_verified:-} == 1 || $release_profile == 264 || $release_profile == 265 || $release_profile == 266 || $release_profile == 267 || $release_profile == 268 || $release_profile == 269 || $release_profile == 270 || $release_profile == 271 || $release_profile == 272 || $release_profile == 273 || $release_profile == 274 || $release_profile == 275 || $release_profile == 276 || $release_profile == 277 || $release_profile == 278 || $release_profile == 279 || $release_profile == 280 || $release_profile == 281 || $release_profile == 282 || $release_profile == 283 || $release_profile == 284 || $release_profile == 285 || $release_profile == 286 ) && $deployment_mode == downtime ]]; then
  # The signed helper runs after old writers exit and before the new process.
  source "$assets_dir/activity-reward-cost-postflight.sh"
  sub2api_activity_reward_cost_postflight
fi
mark_switch_stage schema_verified
trap - ERR
mark_migration_failure_context migration_container_identity migration_container
_required_13=$(docker inspect -f '{{.Image}}' "$migration_container")
[[ ${_required_13} == "$candidate_image_id" ]]
mark_migration_failure_context migration_container_exit migration_container
_required_14=$(docker inspect -f '{{.State.ExitCode}}' "$migration_container")
[[ ${_required_14} == 0 ]]
if [[ $manifest_schema == 2 ]]; then
  mark_migration_failure_context migration_marker_prepare migration_marker
  marker_tmp="$state_dir/.migration-committed.tmp.$$"
  _required_arg_5=$(jq -cS '.evidence.migration_evidence.pending' "$active_claim/gate.json" | tr -d '\n' | sha256sum | awk '{print $1}')
  _required_arg_4=$(jq -er '.manifest.catalog_sha256' "$active_claim/gate.json")
  _required_arg_3=$(jq -er '.evidence.production_snapshot_sha256' "$active_claim/gate.json")
  printf 'plan_sha256=%s\ncatalog_sha256=%s\nproduction_snapshot_sha256=%s\n' \
    "${_required_arg_5}" \
    "${_required_arg_4}" \
    "${_required_arg_3}" > "$marker_tmp"
  _required_inventory_2=$(jq -r '.evidence.migration_evidence.pending[] | [.filename,.checksum] | @tsv' "$active_claim/gate.json")
  while IFS=$'\t' read -r migration migration_checksum; do
    [[ -n $migration ]] || continue
    printf 'migration=%s checksum=%s\n' "$migration" "$migration_checksum" >> "$marker_tmp"
  done <<<"$_required_inventory_2"
  chmod 600 "$marker_tmp"
  mark_migration_failure_context migration_marker_publish migration_marker
  if [[ $bg_retry == true && -f $state_dir/migration-committed && ! -L $state_dir/migration-committed ]]; then
    cmp -s "$marker_tmp" "$state_dir/migration-committed"
    rm -f -- "$marker_tmp"
  else
    [[ ! -e $state_dir/migration-committed && ! -L $state_dir/migration-committed ]]
    mv -T -- "$marker_tmp" "$state_dir/migration-committed"
  fi
elif [[ $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  mark_migration_failure_context migration_marker_prepare migration_marker
  migration_checksum=$(jq -er '.manifest.migration_sha256["195_upstream_scheduling_monitor_rates.sql"]' "$active_claim/gate.json")
  migration_manifest_sha256=$(jq -cS '.manifest.migration_sha256' "$active_claim/gate.json" | sha256sum | awk '{print $1}')
  marker_tmp="$state_dir/.migration-committed.tmp.$$"
  mark_migration_failure_context migration_marker_manifest migration_marker
  printf 'plan_sha256=%s\nmigration_manifest_sha256=%s\n' "$(<"$state_dir/migration-195-plan.sha256")" "$migration_manifest_sha256" > "$marker_tmp"
  _required_inventory_1=$(jq -r '.manifest.migration_sha256 | to_entries[] | [.key,.value] | @tsv' "$active_claim/gate.json")
  while IFS=$'\t' read -r migration migration_checksum; do
    [[ -n $migration ]] || continue
    printf 'migration=%s checksum=%s\n' "$migration" "$migration_checksum" >> "$marker_tmp"
  done <<<"$_required_inventory_1"
  chmod 600 "$marker_tmp"
  mark_migration_failure_context migration_marker_publish migration_marker
  [[ ! -e $state_dir/migration-committed && ! -L $state_dir/migration-committed ]]
  mv -T -- "$marker_tmp" "$state_dir/migration-committed"
  mark_migration_failure_context migration_195_postflight migration_195_postflight
  "$assets_dir/migration-195-assert.sh" postflight_db
fi
trap - ERR
mark_switch_stage migration_committed
docker rm "$migration_container" >/dev/null 2>&1
if [[ ${blue_green_v1:-false} == true ]]; then
  bg_record migration-checked "$release_id" "$gate_digest" "$(sha256sum "$state_dir/migration-committed" | awk '{print $1}')"
  printf 'migration_checked=true\n'
  exit 0
fi
fi
candidate_start_exit=0
candidate_original_exit_code=unknown
candidate_start_failure_line=0
candidate_command=()
if (( context_profile >= 297 )); then
  bg_prepare_restart_dir "$release_dir/restart-input" "$candidate_instance_id" "$candidate_image_id"
  [[ ! -e $release_dir/restart-input/active && ! -L $release_dir/restart-input/active ]]
fi
if [[ $deployment_mode == downtime ]]; then
  if (( context_profile >= 297 )); then
    bg_assert_slot_runtime "$active_container" "$active_instance_id" "$(<"$state_dir/old-container-id")" "$(<"$state_dir/pre-image-id")" exited
    assert_legacy_handoff ordinary-to-managed
  else
    [[ $active_container == sub2api ]]
  fi
  candidate_container=sub2api
  candidate_port=$active_port
  candidate_instance_id=$final_instance_id
  active_override_tmp="$deploy_dir/docker-compose.release-active.yml.tmp.$$"
  write_release_active_override "$active_override_tmp" "$candidate_image_id" "$candidate_instance_id" "$candidate_port" "$candidate_network_mode" true
  chmod 600 "$active_override_tmp"
  env_tmp="$deploy_dir/.env.active.$$"
  awk '!/^(COMPOSE_FILE|SUB2API_RELEASE_IMAGE|BIND_HOST|SERVER_PORT)=/' "$deploy_dir/.env" > "$env_tmp"
  _required_arg_6=$(release_compose_value_with_active_override)
  printf 'COMPOSE_FILE=%s\n' "${_required_arg_6}" >> "$env_tmp"
  printf 'SUB2API_RELEASE_IMAGE=%s\nBIND_HOST=127.0.0.1\nSERVER_PORT=%s\n' "$candidate_image_id" "$candidate_port" >> "$env_tmp"
  chmod --reference="$deploy_dir/.env" "$env_tmp"
  # A failed recreation can leave either file at the old or new revision.
  # Record both intended values before replacing either one.
  sha256sum "$active_override_tmp" | awk '{print $1}' > "$state_dir/candidate-override.sha256"
  sha256sum "$env_tmp" | awk '{print $1}' > "$state_dir/candidate-env.sha256"
  mv -T -- "$active_override_tmp" "$deploy_dir/docker-compose.release-active.yml"
  mv -T -- "$env_tmp" "$deploy_dir/.env"
  load_release_compose_files "$deploy_dir"
  candidate_compose_args=("${release_compose_args[@]}")
  candidate_compose_json=$(docker compose "${candidate_compose_args[@]}" config --format json)
  jq -e '.services.sub2api.environment.SUB2API_CHANNEL_MONITOR_PUBLIC_READY_FILE == "/app/data/.sub2api-channel-monitor-public-ready"' <<<"$candidate_compose_json" >/dev/null
  _required_15=$(assert_sub2api_compose_closure "$deploy_dir" "$candidate_port" "$candidate_image_id" "$candidate_instance_id")
  [[ ${_required_15} == "$candidate_network_mode" ]]
  mark_switch_stage downtime_compose_prepared
  if (( context_profile >= 297 )); then
    assert_billing_volume "$candidate_compose_json" "$(sed -n '4p' "$state_dir/billing-fence")"
    record_billing_state start-intent "$release_id" "$candidate_image_id" "$candidate_instance_id"
  fi
  candidate_start_failure_line=$((LINENO + 1))
  run_release_logged_command docker compose "${candidate_compose_args[@]}" up -d --no-deps --force-recreate sub2api || {
    candidate_start_exit=$?
    candidate_original_exit_code=$candidate_start_exit
  }
else
  _required_16=$(docker ps -aq -f "name=^${candidate_container}$")
  if [[ $bg_start == true ]]; then
    [[ ${BG_CAPACITY_AT:-} =~ ^[0-9]{10}$ ]]
    capacity_now=$(date +%s)
    (( capacity_now >= BG_CAPACITY_AT && capacity_now-BG_CAPACITY_AT < 60 ))
    bg_record capacity-verified "$release_id" "$gate_digest" "$BG_CAPACITY_AT"
    if [[ -n $_required_16 ]]; then
      [[ ${BG_RESUME:-false} == true ]]
      bg_attest_launch "$(docker inspect -f '{{.Id}}' "$candidate_container")"
    else
      [[ ! -e $state_dir/bg-started && ! -e $state_dir/bg-candidate-boot ]]
    fi
  fi
  if [[ $bg_retry == true && -n ${_required_16} ]]; then
    bg_same_record start-intent "$release_id" "$candidate_image_id" "$candidate_container" "$candidate_port"
    candidate_identity=$(docker inspect -f '{{.Image}} {{.State.Status}}' "$candidate_container")
    [[ $candidate_identity == "$candidate_image_id running" ]]
  else
  [[ -z ${_required_16} ]]
  candidate_run_args=(run -d --name "$candidate_container" --no-deps)
  if [[ ${blue_green_v1:-false} == true ]]; then
    if [[ -e $state_dir/bg-start-intent || -L $state_dir/bg-start-intent ]]; then
      bg_same_record start-intent "$release_id" "$candidate_image_id" "$candidate_container" "$candidate_port"
    else
      bg_record start-intent "$release_id" "$candidate_image_id" "$candidate_container" "$candidate_port"
    fi
    bg_launch_intent create
    candidate_run_args+=(--label "sub2api.launch=$bg_launch_nonce")
    candidate_run_args+=(-e SUB2API_RELEASE_MODE=blue_green -v "$release_dir/restart-input:/run/sub2api-rollback:ro")
    candidate_command=(/bin/sh /run/sub2api-rollback/start.sh)
  fi
  [[ $candidate_network_mode == host ]] || candidate_run_args+=(--service-ports)
  candidate_start_failure_line=$((LINENO + 1))
  run_release_logged_command docker compose "${candidate_compose_args[@]}" "${candidate_run_args[@]}" \
    -e "SUB2API_INSTANCE_ID=$candidate_instance_id" \
    -e SUB2API_CHANNEL_MONITOR_PUBLIC_READY_FILE= \
    -e SUB2API_BACKGROUND_ACTIVATION_FILE=/app/data/.sub2api-active-instance sub2api "${candidate_command[@]}" || {
      candidate_start_exit=$?
      candidate_original_exit_code=$candidate_start_exit
    }
  fi
fi
candidate_failure_file="$state_dir/candidate-failure"
capture_candidate_failure() {
  local failure_line=${1:?candidate failure line is required}
  local forced_failure_kind=${2:-}
  local failure_tmp
  local candidate_state=missing
  local candidate_health=missing
  local candidate_exit_code=unknown
  local candidate_oom_killed=unknown
  local candidate_restart_count=unknown
  local candidate_health_log_entries=unknown
  local candidate_failure_kind=container_missing
  local candidate_log_capture=not_configured
  [[ $failure_line =~ ^[0-9]+$ ]] || return 1
  [[ $candidate_original_exit_code == unknown || $candidate_original_exit_code =~ ^[0-9]+$ ]] || return 1
  if docker inspect "$candidate_container" >/dev/null 2>&1; then
    candidate_state=$(docker inspect -f '{{.State.Status}}' "$candidate_container" 2>/dev/null || true)
    candidate_health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$candidate_container" 2>/dev/null || true)
    candidate_exit_code=$(docker inspect -f '{{.State.ExitCode}}' "$candidate_container" 2>/dev/null || true)
    candidate_oom_killed=$(docker inspect -f '{{.State.OOMKilled}}' "$candidate_container" 2>/dev/null || true)
    candidate_restart_count=$(docker inspect -f '{{.RestartCount}}' "$candidate_container" 2>/dev/null || true)
    candidate_health_log_entries=$(docker inspect -f '{{if .State.Health}}{{len .State.Health.Log}}{{else}}0{{end}}' "$candidate_container" 2>/dev/null || true)
    case "$candidate_state" in
      created|running|paused|restarting|removing|exited|dead) ;;
      *) candidate_state=unknown ;;
    esac
    case "$candidate_health" in
      starting|healthy|unhealthy|none) ;;
      *) candidate_health=unknown ;;
    esac
    [[ $candidate_exit_code =~ ^[0-9]+$ ]] || candidate_exit_code=unknown
    [[ $candidate_oom_killed == true || $candidate_oom_killed == false ]] || candidate_oom_killed=unknown
    [[ $candidate_restart_count =~ ^[0-9]+$ ]] || candidate_restart_count=unknown
    [[ $candidate_health_log_entries =~ ^[0-9]+$ ]] || candidate_health_log_entries=unknown
    case "$candidate_state" in
      exited|dead) candidate_failure_kind=container_exited ;;
      unknown) candidate_failure_kind=inspect_failed ;;
      *)
        if [[ $candidate_health == unhealthy ]]; then
          candidate_failure_kind=health_unhealthy
        elif [[ $candidate_health == healthy ]]; then
          candidate_failure_kind=post_start_contract_failure
        else
          candidate_failure_kind=health_timeout
        fi
        ;;
    esac
  fi
  if [[ -n $forced_failure_kind ]]; then
    [[ $forced_failure_kind == runtime_contract_mismatch || $forced_failure_kind == activation_marker_write_failed || $forced_failure_kind == background_activation_timeout ]] || return 1
    candidate_failure_kind=$forced_failure_kind
  fi
  if [[ -n ${SUB2API_RELEASE_RAW_LOG:-} ]]; then
    candidate_log_capture=unavailable
    [[ $SUB2API_RELEASE_RAW_LOG == "$release_dir/logs/production.raw.log" && -f $SUB2API_RELEASE_RAW_LOG && ! -L $SUB2API_RELEASE_RAW_LOG ]] || return 1
    _required_17=$(stat -c '%U:%G:%a:%h' "$SUB2API_RELEASE_RAW_LOG") || return 1
    [[ ${_required_17} == root:root:600:1 ]] || return 1
    {
      _required_arg_7=$(date -u +%Y-%m-%dT%H:%M:%SZ) || return 1
      printf '\n[%s] stage=candidate_failure stream=container\n' "${_required_arg_7}" || return 1
      printf 'candidate_state=%s candidate_health=%s candidate_exit_code=%s candidate_original_exit_code=%s candidate_oom_killed=%s candidate_restart_count=%s candidate_health_log_entries=%s candidate_failure_kind=%s failure_line=%s\n' \
        "$candidate_state" "$candidate_health" "$candidate_exit_code" "$candidate_original_exit_code" "$candidate_oom_killed" "$candidate_restart_count" "$candidate_health_log_entries" "$candidate_failure_kind" "$failure_line" || return 1
      _required_arg_8=$(date -u +%Y-%m-%dT%H:%M:%SZ) || return 1
      printf '[%s] stage=candidate_failure stream=healthcheck\n' "${_required_arg_8}" || return 1
      docker inspect -f '{{range .State.Health.Log}}{{printf "start=%s end=%s exit_code=%d output=%q\n" .Start .End .ExitCode .Output}}{{end}}' "$candidate_container" 2>&1 || true
      docker logs --since 15m "$candidate_container" 2>&1 || true
    } >> "$SUB2API_RELEASE_RAW_LOG" || return 1
    candidate_log_capture=saved
  fi
  failure_tmp="$candidate_failure_file.tmp.$$"
  [[ ! -e $failure_tmp && ! -L $failure_tmp ]] || return 1
  if ! printf 'candidate_failure_kind=%s\ncandidate_state=%s\ncandidate_health=%s\ncandidate_exit_code=%s\ncandidate_original_exit_code=%s\ncandidate_oom_killed=%s\ncandidate_restart_count=%s\ncandidate_health_log_entries=%s\ncandidate_log_capture=%s\ncandidate_failure_line=%s\n' \
    "$candidate_failure_kind" "$candidate_state" "$candidate_health" "$candidate_exit_code" "$candidate_original_exit_code" "$candidate_oom_killed" "$candidate_restart_count" "$candidate_health_log_entries" "$candidate_log_capture" "$failure_line" > "$failure_tmp" ||
     ! chmod 600 "$failure_tmp" ||
     ! _required_18=$(stat -c '%U:%G:%a:%h' "$failure_tmp") ||
     [[ ${_required_18} != root:root:600:1 ]] ||
     [[ -e $candidate_failure_file || -L $candidate_failure_file ]] ||
     ! mv -T -- "$failure_tmp" "$candidate_failure_file"; then
    rm -f -- "$failure_tmp"
    return 1
  fi
  [[ -f $candidate_failure_file && ! -L $candidate_failure_file ]] || return 1
  _required_19=$(stat -c '%U:%G:%a:%h' "$candidate_failure_file") || return 1
  [[ ${_required_19} == root:root:600:1 ]] || return 1
  _required_20=$(grep -c '^candidate_' "$candidate_failure_file") || return 1
  [[ ${_required_20} == 10 ]] || return 1
  grep -Fxq "candidate_failure_line=$failure_line" "$candidate_failure_file" || return 1
  grep -Fxq "candidate_original_exit_code=$candidate_original_exit_code" "$candidate_failure_file" || return 1
}
candidate_failure_capture_marker="$state_dir/candidate-failure-capture-started"
candidate_failure_capture_started=false
candidate_failure_committed=false
candidate_unhandled_failure_line=0
candidate_headers=
capture_candidate_failure_once() {
  local failure_line=${1:?candidate failure line is required}
  local forced_failure_kind=${2:-}
  local capture_marker_tmp
  trap - ERR
  [[ $failure_line =~ ^[0-9]+$ ]] || return 1
  if [[ -f $candidate_failure_capture_marker && ! -L $candidate_failure_capture_marker ]]; then
    _required_21=$(stat -c '%U:%G:%a:%h' "$candidate_failure_capture_marker") || return 1
    [[ ${_required_21} == root:root:600:1 ]] || return 1
    grep -Fxq 'candidate_failure_capture_started=true' "$candidate_failure_capture_marker" || return 1
    grep -Fxq "candidate_failure_line=$failure_line" "$candidate_failure_capture_marker" || return 1
    candidate_failure_capture_started=true
    if [[ -f $candidate_failure_file && ! -L $candidate_failure_file ]]; then
      _required_22=$(stat -c '%U:%G:%a:%h' "$candidate_failure_file") || return 1
      [[ ${_required_22} == root:root:600:1 ]] || return 1
      _required_23=$(grep -c '^candidate_' "$candidate_failure_file") || return 1
      [[ ${_required_23} == 10 ]] || return 1
      grep -Fxq "candidate_failure_line=$failure_line" "$candidate_failure_file" || return 1
      candidate_failure_committed=true
      return 0
    fi
    return 1
  fi
  [[ ! -e $candidate_failure_capture_marker && ! -L $candidate_failure_capture_marker ]] || return 1
  capture_marker_tmp="$candidate_failure_capture_marker.tmp.$$"
  if ! printf 'candidate_failure_capture_started=true\ncandidate_failure_line=%s\n' "$failure_line" > "$capture_marker_tmp" ||
     ! chmod 600 "$capture_marker_tmp" ||
     ! mv -T -- "$capture_marker_tmp" "$candidate_failure_capture_marker"; then
    rm -f -- "$capture_marker_tmp"
    return 1
  fi
  candidate_failure_capture_started=true
  if ! capture_candidate_failure "$failure_line" "$forced_failure_kind"; then
    return 1
  fi
  candidate_failure_committed=true
}
remember_candidate_failure_line() {
  candidate_unhandled_failure_line=${1:-0}
}
capture_candidate_failure_on_exit() {
  local exit_code=$?
  trap - ERR EXIT
  set +e
  if [[ -n $candidate_headers ]]; then
    rm -f -- "$candidate_headers"
  fi
  if [[ $exit_code -ne 0 && $candidate_failure_committed == false ]]; then
    [[ $candidate_unhandled_failure_line =~ ^[0-9]+$ ]] || candidate_unhandled_failure_line=0
    capture_status=1
    if [[ $candidate_failure_capture_started == false ]] && capture_candidate_failure_once "$candidate_unhandled_failure_line"; then
      capture_status=0
    fi
    if [[ $capture_status -ne 0 ]]; then
      if [[ -n ${SUB2API_RELEASE_RAW_LOG:-} && $SUB2API_RELEASE_RAW_LOG == "$release_dir/logs/production.raw.log" && -f $SUB2API_RELEASE_RAW_LOG && ! -L $SUB2API_RELEASE_RAW_LOG ]]; then
        _required_arg_9=$(date -u +%Y-%m-%dT%H:%M:%SZ) || return 1
        printf '\n[%s] stage=candidate_failure_capture status=failed failure_line=%s original_exit_code=%s\n' \
          "${_required_arg_9}" "$candidate_unhandled_failure_line" "$candidate_original_exit_code" >> "$SUB2API_RELEASE_RAW_LOG"
      fi
      exit_code=98
    fi
  fi
  exit "$exit_code"
}
trap 'remember_candidate_failure_line "$LINENO"' ERR
trap capture_candidate_failure_on_exit EXIT
if [[ $candidate_start_exit -ne 0 ]]; then
  capture_candidate_failure_once "$candidate_start_failure_line"
  exit "$candidate_start_exit"
fi
mark_switch_stage candidate_started
if ! assert_sub2api_runtime_contract "$candidate_container" "$candidate_image_id" "$candidate_network_mode" "$candidate_port"; then
  capture_candidate_failure_once "$LINENO" runtime_contract_mismatch
  exit 1
fi
candidate_ready=false
if [[ ${blue_green_v1:-false} == true ]]; then
  started_id=$(docker inspect -f '{{.Id}}' "$candidate_container")
  bg_attest_launch "$started_id"
  if [[ -e $state_dir/bg-started ]]; then
    bg_same_record started "$release_id" "$candidate_container" "$started_id"
  else
    bg_record started "$release_id" "$candidate_container" "$started_id"
  fi
  last_boot=
  if [[ -e $state_dir/bg-candidate-boot ]]; then last_boot=$(<"$state_dir/bg-candidate-boot"); fi
  candidate_boot=$(bg_ready "$candidate_container" "$candidate_instance_id" "$candidate_port" "$candidate_image_id" "$bg_launch_time" "$last_boot")
  bg_attest_launch "$started_id"
  if [[ -n $last_boot ]]; then bg_same_record candidate-boot "$candidate_boot"; else bg_record candidate-boot "$candidate_boot"; fi
  candidate_ready=true
else
for _ in {1..90}; do
  candidate_state_now=$(docker inspect -f '{{.State.Status}}' "$candidate_container" 2>/dev/null)
  candidate_health_now=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$candidate_container" 2>/dev/null)
  if [[ $candidate_health_now == healthy ]]; then
    candidate_ready=true
    break
  fi
  [[ -n $candidate_state_now ]] || break
  [[ $candidate_state_now != exited && $candidate_state_now != dead ]] || break
  sleep 2
done
fi
if [[ $candidate_ready != true ]]; then
  capture_candidate_failure_once "$LINENO"
  exit 1
fi
candidate_runtime_image=$(docker inspect -f '{{.Image}}' "$candidate_container" 2>/dev/null)
candidate_runtime_health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$candidate_container" 2>/dev/null)
if [[ $candidate_runtime_image != "$candidate_image_id" || $candidate_runtime_health != healthy ]]; then
  capture_candidate_failure_once "$LINENO"
  exit 1
fi
mark_switch_stage candidate_healthy
if (( context_profile >= 297 )); then
  bg_restart_mount "$candidate_container" "$release_dir/restart-input" "$candidate_instance_id" "$candidate_image_id"
fi
assert_sub2api_runtime_contract "$candidate_container" "$candidate_image_id" "$candidate_network_mode" "$candidate_port"
mark_switch_stage candidate_network_verified
mark_switch_stage candidate_port_verified
printf 'container=%s\nport=%s\nimage_id=%s\ninstance_id=%s\n' "$candidate_container" "$candidate_port" "$candidate_image_id" "$candidate_instance_id" > "$state_dir/candidate-app"
chmod 600 "$state_dir/candidate-app"
candidate_headers=$(mktemp /tmp/sub2api-candidate-health.XXXXXX)
mark_switch_stage candidate_probe_started
candidate_http_code=000
candidate_curl_exit=0
for _ in {1..30}; do
  if candidate_http_code=$(curl -sS -D "$candidate_headers" -o /dev/null -w '%{http_code}' "http://127.0.0.1:${candidate_port}/health"); then
    candidate_curl_exit=0
  else
    candidate_curl_exit=$?
  fi
  printf '%s\n' "$candidate_http_code" > "$state_dir/candidate-http.code"
  printf '%s\n' "$candidate_curl_exit" > "$state_dir/candidate-curl.exit"
  chmod 600 "$state_dir/candidate-http.code" "$state_dir/candidate-curl.exit"
  [[ $candidate_curl_exit == 0 && $candidate_http_code == 200 ]] && break
  sleep 1
done
[[ $candidate_curl_exit == 0 && $candidate_http_code == 200 ]]
mark_switch_stage candidate_http_verified
assert_http_header_equals "$candidate_headers" X-Sub2API-Instance "$candidate_instance_id"
assert_http_header_equals "$candidate_headers" X-Sub2API-Background-Ready false
mark_switch_stage candidate_headers_verified
if [[ $deployment_mode == blue-green ]]; then
  _required_24=$(docker inspect -f '{{.State.Health.Status}}' "$active_container")
  [[ ${_required_24} == healthy ]]
else
  if (( context_profile >= 297 )); then
    source "$assets_dir/blue-green.sh"
    billing_sample=$(bg_probe "$candidate_container" "$candidate_instance_id")
    jq -e '.billing_managed and .ready and (.draining or .background_failed | not)' <<<"$billing_sample" >/dev/null
    [[ $(bg_data_dir "$candidate_container") == "$(sed -n '4p' "$state_dir/billing-fence")" ]]
  fi
  if ! write_release_activation_marker "$candidate_container" "$candidate_instance_id"; then
    capture_candidate_failure_once "$LINENO" activation_marker_write_failed
    exit 1
  fi
  background_ready=false
  for _ in {1..120}; do
    : > "$candidate_headers"
    if background_http_code=$(curl -sS -D "$candidate_headers" -o /dev/null -w '%{http_code}' "http://127.0.0.1:${candidate_port}/health" 2>/dev/null) && [[ $background_http_code == 200 ]] &&
       assert_http_header_equals "$candidate_headers" X-Sub2API-Instance "$candidate_instance_id" &&
       assert_http_header_equals "$candidate_headers" X-Sub2API-Background-Ready true; then
      background_ready=true
      break
    fi
    sleep 1
  done
  if [[ $background_ready != true ]]; then
    capture_candidate_failure_once "$LINENO" background_activation_timeout
    exit 1
  fi
  slot_tmp="$active_slot_file.tmp.$$"
  printf 'container=sub2api\nport=%s\nimage_id=%s\nrelease_id=%s\ninstance_id=%s\n' \
    "$candidate_port" "$candidate_image_id" "$release_id" "$candidate_instance_id" > "$slot_tmp"
  chmod 600 "$slot_tmp"
  mv -T -- "$slot_tmp" "$active_slot_file"
  mark_switch_stage background_activated
fi
mark_switch_stage active_health_verified
assert_prompt_audit_disabled
mark_switch_stage prompt_audit_verified
if [[ $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  "$assets_dir/migration-195-assert.sh" postflight_runtime
fi
mark_switch_stage runtime_verified
trap - ERR EXIT
rm -f "$candidate_headers"
candidate_headers=
printf 'migration_verified=true\n'
if [[ ${blue_green_v1:-false} == true ]]; then
  bg_same_record migration-verified "$release_id" "$_required_arg_4" "$gate_digest"
  head -n 3 "$state_dir/migration-committed"
  printf 'old_boot=%s\ncandidate_boot=%s\n' "$(jq -er '.boot_id' "$state_dir/bg-baseline")" "$candidate_boot"
fi
printf 'running_image_id=%s\n' "$candidate_image_id"
printf 'internal_health=pass\n'
printf 'public_traffic_enabled=false\n'
printf 'candidate_container=%s\n' "$candidate_container"
printf 'candidate_port=%s\n' "$candidate_port"
printf 'active_container=%s\n' "$active_container"
printf 'active_port=%s\n' "$active_port"
printf 'background_activation=%s\n' "$([[ $deployment_mode == downtime ]] && printf pass || printf pending)"
if [[ $deployment_mode == downtime ]] && billing_database_selected; then
  printf 'billing_database_baseline_sha256=%s\n' "$BILLING_DATABASE_BASELINE_SHA256"
fi
if [[ $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'managed_monitor_key_names_verified=true\n'
fi
if [[ $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'reasoning_effort_policy_verified=true\n'
fi
if [[ $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'alipay_mobile_precreate_migration_verified=true\n'
  printf 'group_auth_cache_image_generation_verified=true\n'
  printf 'composite_model_routes_verified=true\n'
fi
if [[ $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'session_id_columns_verified=true\n'
  printf 'live_request_type_verified=true\n'
  printf 'group_allow_live_verified=true\n'
  printf 'email_alias_index_verified=true\n'
fi
if [[ $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'passkey_schema_verified=true\n'
fi
if [[ $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'user_usage_aggregation_schema_verified=true\n'
fi
if [[ $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'group_profit_control_schema_verified=true\n'
  printf 'group_profit_auth_cache_trigger_verified=true\n'
fi
if [[ $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'usage_log_upstream_model_columns_verified=true\n'
  printf 'usage_log_upstream_model_mismatch_index_verified=true\n'
fi
if [[ $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'channel_monitor_v2_schema_verified=true\n'
  printf 'channel_monitor_v2_defaults_verified=true\n'
  printf 'group_media_pricing_schema_verified=true\n'
  printf 'group_media_auth_cache_trigger_verified=true\n'
fi
if [[ $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'migration_233_duplicate_keys=0\n'
  printf 'migration_233_index_verified=true\n'
  printf 'migration_233_table_state=verified\n'
  printf 'migration_233_columns_verified=true\n'
  printf 'migration_233_health_index_verified=true\n'
  printf 'migration_233_privileges_verified=true\n'
  printf 'migration_233_trigger_verified=true\n'
  printf 'migration_233_postflight=pass\n'
fi
if [[ $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'migration_234_schema_state=verified\n'
  printf 'migration_234_schema_verified=true\n'
  printf 'migration_234_postflight=pass\n'
fi
if [[ $profile == 237 || $profile == 238 || $profile == 239 ]]; then
  printf 'migration_235_schema_state=verified\n'
  printf 'migration_235_schema_verified=true\n'
  printf 'migration_235_postflight=pass\n'
  printf 'migration_236_schema_state=verified\n'
  printf 'migration_236_schema_verified=true\n'
  printf 'migration_236_postflight=pass\n'
fi
if [[ $release_profile == 238 || $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  migration_237_context="$state_dir/migration-237-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_237_context"
  chmod 400 "$migration_237_context"
  migration_237_status=$(<"$state_dir/migration-237-status")
  ASSERT_CONTEXT_FILE="$state_dir/migration-237-context.sh" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER=sub2api ASSERT_DB_NAME=sub2api MIGRATION_STATUS="$migration_237_status" RELEASE_DIR="$state_dir" "$assets_dir/migration-237-assert.sh" postflight
  printf 'migration_237_schema_state=verified\n'
  printf 'migration_237_schema_verified=true\n'
  printf 'migration_237_postflight=pass\n'
fi
if [[ $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  migration_238_context="$state_dir/migration-238-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_238_context"
  chmod 400 "$migration_238_context"
  migration_238_status=$(<"$state_dir/migration-238-status")
  ASSERT_CONTEXT_FILE="$migration_238_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER=sub2api ASSERT_DB_NAME=sub2api MIGRATION_STATUS="$migration_238_status" RELEASE_DIR="$state_dir" "$assets_dir/migration-238-assert.sh" postflight
  printf 'migration_238_schema_state=verified\n'
  printf 'migration_238_schema_verified=true\n'
  printf 'migration_238_postflight=pass\n'
fi

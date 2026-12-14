#!/usr/bin/env bash
# Sourced by the signed production assets. No standalone maintenance entry point.
assert_downtime_baseline() {
  local file image migrations
  [[ $deployment_mode == downtime && $active_container == sub2api ]] || return 1
  (cd "$state_dir" && sha256sum --strict -c SHA256SUMS >/dev/null) || return 1
  image=$(docker inspect -f '{{.Image}}' "$active_container") || return 1
  [[ $image == "$(<"$state_dir/pre-image-id")" ]] || return 1
  if [[ $manifest_schema == 2 ]]; then
    jq -e --arg image "$image" '.evidence.production_current_image_id == $image' "$active_claim/gate.json" >/dev/null || return 1
  fi
  cmp -s "$state_dir/nginx-upstream.conf" /etc/nginx/conf.d/sub2api-release-upstream.conf || return 1
  cmp -s "$state_dir/old-slot" "$active_slot_file" || return 1
  local container_id
  container_id=$(docker inspect -f '{{.Id}}' "$active_container") || return 1
  [[ $container_id =~ ^[a-f0-9]{64}$ && $container_id == "$(<"$state_dir/old-container-id")" ]] || return 1
  load_release_compose_files "$deploy_dir" || return 1
  for file in .env "${release_compose_files[@]}"; do
    [[ -f $state_dir/$file && ! -L $state_dir/$file ]] || return 1
    cmp -s "$state_dir/$file" "$deploy_dir/$file" || return 1
  done
  migrations=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c 'SELECT filename,checksum FROM schema_migrations ORDER BY filename') || return 1
  [[ $migrations == "$(<"$state_dir/pre-migrations.tsv")" ]]
}

assert_before_downtime_migration() {
  local file containers stage
  assert_downtime_baseline || return 1
  for file in migration-committed route-switch-intent route-switched nginx-recovery-restored; do
    [[ ! -e $state_dir/$file && ! -L $state_dir/$file ]] || return 1
  done
  if [[ -e $state_dir/switch-stage || -L $state_dir/switch-stage ]]; then
    [[ -f $state_dir/switch-stage && ! -L $state_dir/switch-stage ]] || return 1
    stage=$(<"$state_dir/switch-stage") || return 1
    [[ $stage == initialized || $stage == downtime_stopped ]] || return 1
  fi
  containers=$(docker ps -aq -f "name=^sub2api-migrate-$release_id$") || return 1
  [[ -z $containers ]] || return 1
}

assert_rollback_ingress() {
  if [[ -e $state_dir/nginx-ingress-transaction || -L $state_dir/nginx-ingress-transaction ]]; then
    local txn="$state_dir/nginx-ingress-transaction"
    [[ -d $txn && ! -L $txn && -f $txn/rollback-complete && ! -L $txn/rollback-complete &&
       ! -e $txn/applied && ! -L $txn/applied && ! -e $txn/rollback-failure && ! -L $txn/rollback-failure ]] || return 1
  fi
}

assert_downtime_unmigrated() {
  assert_before_downtime_migration || return 1
  assert_rollback_ingress
}

# A v2 empty plan still publishes migration-committed and replaces sub2api.
# Recheck the entire live ledger and signed marker on each rollback attempt.
assert_empty_plan_rollback() {
  local marker="$state_dir/migration-committed" image migrations expected containers file plan catalog snapshot
  [[ $deployment_mode == downtime && $active_container == sub2api && $manifest_schema == 2 ]] || return 1
  [[ -f $marker && ! -L $marker && -f $state_dir/downtime-stopped && ! -L $state_dir/downtime-stopped ]] || return 1
  local metadata
  metadata=$(stat -c '%U:%G:%a:%h' "$marker") || return 1
  [[ $metadata == root:root:600:1 ]] || return 1
  [[ -f $state_dir/downtime-drain-intent && ! -L $state_dir/downtime-drain-intent &&
     $(<"$state_dir/downtime-drain-intent") == "$release_id" ]] || return 1
  for file in "$state_dir/route-switch-intent" "$state_dir/route-switched" "$state_dir/nginx-recovery-restored" "$release_dir/recovery-checkpoints" "$release_dir/.consumed"; do
    [[ ! -e $file && ! -L $file ]] || return 1
  done
  (cd "$state_dir" && sha256sum --strict -c SHA256SUMS >/dev/null) || return 1
  image=$(<"$state_dir/pre-image-id") || return 1
  [[ $image =~ ^sha256:[a-f0-9]{64}$ && $image != "$candidate_image_id" ]] || return 1
  jq -e --arg image "$image" --arg candidate "$candidate_image_id" --arg release "$release_id" '
    .manifest.schema==2 and .manifest.deployment_mode=="downtime" and .manifest.release_id==$release and
    .evidence.production_current_image_id==$image and .evidence.candidate_image_id==$candidate and
    .evidence.migration_evidence.pending==[]' "$active_claim/gate.json" >/dev/null || return 1
  plan=$(printf '[]' | sha256sum | awk '{print $1}') || return 1
  catalog=$(jq -er '.manifest.catalog_sha256' "$active_claim/gate.json") || return 1
  snapshot=$(jq -er '.evidence.production_snapshot_sha256' "$active_claim/gate.json") || return 1
  [[ $catalog =~ ^[a-f0-9]{64}$ && $snapshot =~ ^[a-f0-9]{64}$ ]] || return 1
  expected=$(printf 'plan_sha256=%s\ncatalog_sha256=%s\nproduction_snapshot_sha256=%s\n' "$plan" "$catalog" "$snapshot") || return 1
  [[ $(<"$marker") == "$expected" ]] || return 1
  containers=$(docker ps -aq -f "name=^sub2api-migrate-$release_id$") || return 1
  [[ -z $containers ]] || return 1
  migrations=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c 'SELECT filename,checksum FROM schema_migrations ORDER BY filename') || return 1
  [[ -n $migrations && $migrations == "$(<"$state_dir/pre-migrations.tsv")" ]] || return 1
  cmp -s "$state_dir/nginx-upstream.conf" /etc/nginx/conf.d/sub2api-release-upstream.conf || return 1
  local observed
  observed=$(docker image inspect -f '{{.Id}}' "$image") || return 1
  [[ $observed == "$image" ]]
}

assert_rollback_config() {
  local file=$1 digest_file=$2 digest
  [[ ! -L $deploy_dir/$file && ! -L $state_dir/$file ]] || return 1
  if [[ ! -e $deploy_dir/$file ]]; then
    [[ $file == docker-compose.release-active.yml && -f $state_dir/no-release-active-override ]]
    return
  fi
  [[ -f $deploy_dir/$file ]] || return 1
  if cmp -s "$state_dir/$file" "$deploy_dir/$file"; then return 0; fi
  [[ -f $state_dir/$digest_file && ! -L $state_dir/$digest_file ]] || return 1
  digest=$(sha256sum "$deploy_dir/$file" | awk '{print $1}') || return 1
  [[ $digest =~ ^[a-f0-9]{64}$ && $digest == "$(<"$state_dir/$digest_file")" ]]
}

resume_empty_plan_application() {
  local current names nginx_state file id running
  assert_empty_plan_rollback || return 1
  assert_rollback_ingress || return 1
  nginx_state=$(sub2api_required_systemctl is-active nginx) || return 1
  [[ $active_port == "$old_port" && -f $active_slot_file && ! -L $active_slot_file ]] || return 1
  if ! cmp -s "$state_dir/old-slot" "$active_slot_file"; then
    local expected_slot
    expected_slot=$(printf 'container=sub2api\nport=%s\nimage_id=%s\nrelease_id=%s\ninstance_id=%s\n' "$old_port" "$candidate_image_id" "$release_id" "$candidate_instance_id") || return 1
    [[ $(<"$active_slot_file") == "$expected_slot" ]] || return 1
  fi
  names=$(docker ps -a --format '{{.Names}}') || return 1
  current=absent
  if [[ $'\n'"$names"$'\n' == *$'\nsub2api\n'* ]]; then
    current=$(docker inspect -f '{{.Image}}' sub2api) || return 1
    [[ $current == "$candidate_image_id" || $current == "$old_image" ]] || return 1
    id=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' sub2api | sed -n 's/^SUB2API_INSTANCE_ID=//p') || return 1
    [[ $current == "$candidate_image_id" && $id == "$candidate_instance_id" ||
       $current == "$old_image" && $id == "$old_instance_id" ]] || return 1
  fi
  load_release_compose_files "$state_dir" || return 1
  for file in "${release_compose_files[@]}"; do
    [[ $file == docker-compose.release-active.yml ]] || cmp -s "$state_dir/$file" "$deploy_dir/$file" || return 1
  done
  assert_rollback_config .env candidate-env.sha256 || return 1
  assert_rollback_config docker-compose.release-active.yml candidate-override.sha256 || return 1
  if [[ -e $state_dir/downtime-resume-intent || -L $state_dir/downtime-resume-intent ]]; then
    [[ $current == "$old_image" && -f $state_dir/downtime-resume-intent && ! -L $state_dir/downtime-resume-intent ]] || return 1
    return 0
  fi
  [[ $nginx_state == inactive ]] || return 1
  if [[ $current == "$candidate_image_id" ]]; then
    docker stop -t 60 sub2api >/dev/null || return 1
  fi
  for file in .env docker-compose.release-active.yml; do
    [[ ! -L $deploy_dir/$file && ! -L $state_dir/$file ]] || return 1
    if [[ -f $state_dir/$file ]]; then
      install -m 600 "$state_dir/$file" "$deploy_dir/$file.rollback.$$" || return 1
      mv -T -- "$deploy_dir/$file.rollback.$$" "$deploy_dir/$file" || return 1
    else
      [[ $file == docker-compose.release-active.yml && -f $state_dir/no-release-active-override ]] || return 1
      rm -f -- "$deploy_dir/$file" || return 1
    fi
  done
  assert_sub2api_compose_closure "$deploy_dir" "$old_port" "$old_image" "$old_instance_id" >/dev/null || return 1
  assert_empty_plan_rollback || return 1
  if [[ $current != "$old_image" ]]; then
    assert_no_application_writers || return 1
    load_release_compose_files "$deploy_dir" || return 1
    docker compose "${release_compose_args[@]}" up -d --no-deps --pull never --force-recreate sub2api >/dev/null 2>&1 || return 1
  else
    running=$(docker inspect -f '{{.State.Status}}' sub2api) || return 1
    if [[ $running == exited ]]; then
      assert_no_application_writers || return 1
      docker start sub2api >/dev/null || return 1
    else
      [[ $running == running ]] || return 1
    fi
  fi
  current=$(docker inspect -f '{{.Image}}' sub2api) || return 1
  [[ $current == "$old_image" ]] || return 1
  install -m 600 "$state_dir/old-slot" "$active_slot_file.rollback.$$" || return 1
  mv -T -- "$active_slot_file.rollback.$$" "$active_slot_file" || return 1
}

assert_downtime_online() {
  local health nginx_state
  assert_downtime_unmigrated || return 1
  [[ ! -e $state_dir/downtime-drain-intent && ! -L $state_dir/downtime-drain-intent ]] || return 1
  health=$(docker inspect -f '{{.State.Health.Status}}' "$active_container") || return 1
  nginx_state=$(sub2api_required_systemctl is-active nginx) || return 1
  [[ $health == healthy && $nginx_state == active ]]
}

outbox_watermark() {
  local password watermark
  password=$(release_redis_password) || return 1
  [[ -n $password ]] || return 1
  watermark=$(printf '%s\n' "$password" | timeout 3s docker exec -i sub2api-redis sh -c '
    IFS= read -r REDISCLI_AUTH || exit 1
    export REDISCLI_AUTH
    exec redis-cli --no-auth-warning --raw GET sched:v2:outbox:watermark
  ' | tr -d '\r') || return 1
  [[ $watermark =~ ^(0|[1-9][0-9]{0,18})$ && $watermark -ge 0 ]] || return 1
  printf '%s\n' "$watermark"
}

core_counts_sql="SELECT 'accounts='||count(*) FROM accounts UNION ALL SELECT 'users='||count(*) FROM users UNION ALL SELECT 'api_keys='||count(*) FROM api_keys UNION ALL SELECT 'upstream_configs='||count(*) FROM upstream_configs UNION ALL SELECT 'upstream_keys='||count(*) FROM upstream_keys"
core_digests_sql="SELECT 'accounts='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM accounts t UNION ALL SELECT 'users='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM users t UNION ALL SELECT 'api_keys='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM api_keys t UNION ALL SELECT 'upstream_configs='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM upstream_configs t UNION ALL SELECT 'upstream_keys='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM upstream_keys t"
# Consumed rows may be pruned. MAX(id) is a replay target, not an upper bound.
outbox_bounds_sql='SELECT COALESCE(MAX(id),0), (SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM scheduler_outbox_id_seq) FROM scheduler_outbox'
assert_outbox_checkpoint() {
  local watermark bounds
  watermark=$(outbox_watermark) || return 1
  bounds=$(timeout 3s docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "$outbox_bounds_sql") || return 1
  [[ $bounds =~ ^([0-9]+)\|([0-9]+)$ && $watermark -ge ${BASH_REMATCH[1]} && $watermark -le ${BASH_REMATCH[2]} && $watermark -ge ${1:-0} ]]
}

wait_for_outbox_checkpoint() {
  local drain_deadline=$((SECONDS + 30))
  while (( SECONDS < drain_deadline )); do
    if assert_outbox_checkpoint "${1:-0}"; then return 0; fi
    sleep 1 || return 1
  done
  return 1
}

assert_no_application_writers() {
  local container containers inspection is_application
  containers=$(docker ps -q) || return 1
  while IFS= read -r container; do
    [[ -n $container ]] || continue
    inspection=$(docker inspect "$container") || return 1
    is_application=$(jq -er 'if type!="array" or length!=1 or (.[0].Config|type)!="object" then error("invalid container state") else any(.[]; (.Config.Labels["com.docker.compose.service"] == "sub2api") or any([.Path, .Config.Entrypoint[]?, .Config.Cmd[]?][]; type=="string" and (.=="sub2api" or test("(^|[^A-Za-z0-9_./-])/app/sub2api([^A-Za-z0-9_./-]|$)")))) | tostring end' <<<"$inspection") || return 1
    [[ $is_application == false ]] || return 1
  done <<<"$containers"
}

downtime_stop_identity() {
  local identity
  identity=$(docker inspect -f '{{.Id}} {{.State.StartedAt}} {{.State.FinishedAt}} {{.State.Status}} {{.State.ExitCode}}' "$active_container") || return 1
  [[ $identity =~ ^[0-9a-f]{64}\ [^[:space:]]+\ [^[:space:]]+\ exited\ 0$ ]] || return 1
  printf '%s\n' "$identity"
}

assert_downtime_frozen() {
  local identity state sessions
  assert_downtime_baseline || return 1
  [[ -f $state_dir/downtime-stopped && ! -L $state_dir/downtime-stopped ]] || return 1
  identity=$(downtime_stop_identity) || return 1
  [[ $identity == "$(<"$state_dir/downtime-stopped")" ]] || return 1
  state=$(sub2api_required_systemctl is-active nginx) || return 1
  [[ $state == inactive ]] || return 1
  assert_no_application_writers || return 1
  sessions=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT count(*) + (SELECT count(*) FROM pg_prepared_xacts WHERE database=current_database()) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'") || return 1
  [[ $sessions == 0 ]] || return 1
  local clients password
  password=$(release_redis_password) || return 1
  [[ -n $password ]] || return 1
  clients=$(printf '%s\n' "$password" | docker exec -i sub2api-redis sh -c '
    IFS= read -r REDISCLI_AUTH || exit 1
    export REDISCLI_AUTH
    exec redis-cli --no-auth-warning --raw CLIENT LIST
  ' | awk '/^id=/ {n++; next} NF {exit 1} END {print n+0}') || return 1
  [[ $clients == 1 ]]
}

drain_downtime_ingress() {
  local drained state deadline=$((SECONDS + 300))
  assert_downtime_baseline || return 1
  # QUIT closes listeners and lets existing workers finish without systemd's
  # stop timeout killing active requests. Never escalate a drain timeout.
  printf '%s\n' "$release_id" > "$state_dir/downtime-drain-intent" || return 1
  nginx -s quit >/dev/null 2>&1 || return 1
  drained=$(wait_for_application_drain "$active_container" 300) || return 1
  [[ $drained == 0 ]] || return 1
  while (( SECONDS < deadline )); do
    state=$(sub2api_required_systemctl is-active nginx) || return 1
    if [[ $state == inactive ]]; then
      drained=$(wait_for_application_drain "$active_container" 5) || return 1
      [[ $drained == 0 ]] || return 1
      return 0
    fi
    [[ $state == active ]] || return 1
    sleep 1
  done
  return 1
}

assert_backup_files() {
  local file digest
  for file in backup-result recovery-point.tar recovery-point.age; do
    [[ -f $state_dir/$file && ! -L $state_dir/$file && -f $state_dir/$file.sha256 && ! -L $state_dir/$file.sha256 ]] || return 1
    digest=$(sha256sum "$state_dir/$file" | awk '{print $1}') || return 1
    [[ $digest =~ ^[a-f0-9]{64}$ && "$(<"$state_dir/$file.sha256")" == "$digest  $file" ]] || return 1
    if [[ $file == recovery-point.age ]]; then
      grep -Fxq "artifact_sha256=$digest" "$state_dir/backup-result" || return 1
    fi
  done
  grep -Fxq 'no_restart_path_proven=true' "$state_dir/backup-result" || return 1
  grep -Fxq 'local_restore_point_ready=true' "$state_dir/backup-result" || return 1
  grep -Fxq 'redis_backup_mode=rdb' "$state_dir/backup-result" || return 1
}

assert_frozen_backup_receipt() {
  assert_backup_files || return 1
  grep -Fxq 'writes_frozen=true' "$state_dir/backup-result" || return 1
  local manifest expected
  manifest=$(tar -xOf "$state_dir/recovery-point.tar" ./metadata/manifest.txt) || return 1
  expected=$(printf 'release_id=%s\ncandidate_image_id=%s\npre_switch_image_id=%s\nwrites_frozen=true\nredis_backup_mode=rdb\n' "$release_id" "$candidate_image_id" "$(<"$state_dir/pre-image-id")") || return 1
  [[ $manifest == "$expected" ]] || return 1
}

online_snapshot_metadata() {
  printf 'backup_capture=online\ncross_store_writes_frozen=false\npostgres_consistency=single_export_snapshot\npostgres_globals_consistency=independent_catalog_read\nredis_consistency=single_rdb_snapshot\nfiles_consistency=online_copy\nredis_started_at=%s\npostgres_snapshot_at=%s\nfiles_copied_at=%s\n' "$redis_started_at" "$postgres_snapshot_at" "$files_copied_at"
}

assert_online_backup_receipt() {
  local receipt_sha=$1 manifest expected redis_started_at postgres_snapshot_at files_copied_at
  [[ $receipt_sha =~ ^[a-f0-9]{64}$ ]] || return 1
  assert_backup_files || return 1
  [[ $(<"$state_dir/backup-result.sha256") == "$receipt_sha  backup-result" ]] || return 1
  grep -Fxq 'traffic_preserved=true' "$state_dir/backup-result" || return 1
  redis_started_at=$(sed -n 's/^redis_started_at=//p' "$state_dir/backup-result") || return 1
  postgres_snapshot_at=$(sed -n 's/^postgres_snapshot_at=//p' "$state_dir/backup-result") || return 1
  files_copied_at=$(sed -n 's/^files_copied_at=//p' "$state_dir/backup-result") || return 1
  local stamp
  for stamp in "$redis_started_at" "$postgres_snapshot_at" "$files_copied_at"; do
    [[ $stamp =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || return 1
  done
  manifest=$(tar -xOf "$state_dir/recovery-point.tar" ./metadata/manifest.txt) || return 1
  expected=$(printf 'release_id=%s\ncandidate_image_id=%s\npre_switch_image_id=%s\ntraffic_preserved=true\nredis_backup_mode=rdb\n' "$release_id" "$candidate_image_id" "$(<"$state_dir/pre-image-id")" && online_snapshot_metadata) || return 1
  [[ $manifest == "$expected" ]]
}

assert_promoted_point() {
  [[ -f $state_dir/promoted-receipt.sha256 && ! -L $state_dir/promoted-receipt.sha256 ]] || return 1
  assert_online_backup_receipt "$(<"$state_dir/promoted-receipt.sha256")"
}

assert_downtime_point() {
  assert_promoted_point || return 1
  assert_downtime_frozen
}

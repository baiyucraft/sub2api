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

assert_downtime_unmigrated() {
  assert_before_downtime_migration || return 1
  if [[ -e $state_dir/nginx-ingress-transaction || -L $state_dir/nginx-ingress-transaction ]]; then
    local txn="$state_dir/nginx-ingress-transaction"
    [[ -d $txn && ! -L $txn && -f $txn/rollback-complete && ! -L $txn/rollback-complete &&
       ! -e $txn/applied && ! -L $txn/applied && ! -e $txn/rollback-failure && ! -L $txn/rollback-failure ]] || return 1
  fi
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

assert_frozen_backup_receipt() {
  local file digest
  for file in backup-result recovery-point.tar recovery-point.age; do
    [[ -f $state_dir/$file && ! -L $state_dir/$file && -f $state_dir/$file.sha256 && ! -L $state_dir/$file.sha256 ]] || return 1
    digest=$(sha256sum "$state_dir/$file" | awk '{print $1}') || return 1
    [[ $digest =~ ^[a-f0-9]{64}$ && "$(<"$state_dir/$file.sha256")" == "$digest  $file" ]] || return 1
    if [[ $file == recovery-point.age ]]; then
      grep -Fxq "artifact_sha256=$digest" "$state_dir/backup-result" || return 1
    fi
  done
  grep -Fxq 'writes_frozen=true' "$state_dir/backup-result" || return 1
  grep -Fxq 'no_restart_path_proven=true' "$state_dir/backup-result" || return 1
  grep -Fxq 'local_restore_point_ready=true' "$state_dir/backup-result" || return 1
  grep -Fxq 'redis_backup_mode=rdb' "$state_dir/backup-result" || return 1
  local manifest expected
  manifest=$(tar -xOf "$state_dir/recovery-point.tar" ./metadata/manifest.txt) || return 1
  expected=$(printf 'release_id=%s\ncandidate_image_id=%s\npre_switch_image_id=%s\nwrites_frozen=true\nredis_backup_mode=rdb\n' "$release_id" "$candidate_image_id" "$(<"$state_dir/pre-image-id")") || return 1
  [[ $manifest == "$expected" ]] || return 1
}

assert_downtime_point() {
  assert_frozen_backup_receipt || return 1
  assert_downtime_frozen
}

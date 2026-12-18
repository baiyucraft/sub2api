#!/usr/bin/env bash
# Sourced by the signed production assets. No standalone maintenance entry point.
assert_downtime_baseline() {
  local file image migrations
  [[ $deployment_mode == downtime || ${blue_green_v1:-false} == true ]] || return 1
  if (( ${context_profile:-0} >= 297 )); then
    bg_downtime_slot "$active_container" "$active_instance_id" || return 1
  else
    [[ $active_container == sub2api ]] || return 1
  fi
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
  if (( ${context_profile:-0} >= 297 )); then
    local status
    status=$(docker inspect -f '{{.State.Status}}' "$active_container") || return 1
    bg_assert_slot_runtime "$active_container" "$active_instance_id" "$container_id" "$image" "$status" || return 1
  fi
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
  [[ $deployment_mode == downtime && $manifest_schema == 2 ]] || return 1
  if (( ${context_profile:-0} >= 297 )); then
    bg_downtime_slot "$active_container" "$active_instance_id" || return 1
  else
    [[ $active_container == sub2api ]] || return 1
  fi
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
  local current names nginx_state file id running old_container=sub2api original
  if (( ${context_profile:-0} >= 297 )); then
    old_container=$(sed -n 's/^container=//p' "$state_dir/pre-active-app") || return 1
    bg_downtime_slot "$old_container" "$old_instance_id" || return 1
  fi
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
    [[ -f $state_dir/downtime-resume-intent && ! -L $state_dir/downtime-resume-intent && $active_container == "$old_container" ]] || return 1
    if [[ $old_container != sub2api ]]; then
      bg_assert_slot_runtime "$old_container" "$old_instance_id" "$(<"$state_dir/old-container-id")" "$old_image" running || return 1
      cmp -s "$state_dir/old-slot" "$active_slot_file" || return 1
    else
      [[ $current == "$old_image" ]] || return 1
    fi
    return 0
  fi
  [[ $nginx_state == inactive ]] || return 1
  if [[ $current == "$candidate_image_id" ]]; then
    active_container=sub2api stop_downtime_application candidate "$candidate_image_id" || return $?
  fi
  if [[ $current != "$old_image" || $(docker inspect -f '{{.State.Status}}' sub2api) == exited ]]; then
    assert_legacy_handoff managed-to-ordinary || return 1
  elif [[ -e $state_dir/billing-ordinary-to-managed-intent ]]; then
    cmp -s "$state_dir/billing-ordinary-to-managed-intent" "$state_dir/billing-managed-to-ordinary-done" || return 1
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
  if [[ $old_container != sub2api ]]; then
    original=$(<"$state_dir/old-container-id") || return 1
    running=$(docker inspect -f '{{.State.Status}}' "$old_container") || return 1
    bg_assert_slot_runtime "$old_container" "$old_instance_id" "$original" "$old_image" "$running" || return 1
    if [[ $running == exited ]]; then
      assert_no_application_writers || return 1
      docker start "$original" >/dev/null || return 1
    fi
    bg_assert_slot_runtime "$old_container" "$old_instance_id" "$original" "$old_image" running || return 1
  elif [[ $current != "$old_image" ]]; then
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
  current=$(docker inspect -f '{{.Image}}' "$old_container") || return 1
  [[ $current == "$old_image" ]] || return 1
  install -m 600 "$state_dir/old-slot" "$active_slot_file.rollback.$$" || return 1
  mv -T -- "$active_slot_file.rollback.$$" "$active_slot_file" || return 1
  active_container=$old_container
  active_instance_id=$old_instance_id
  active_release_id=${old_release_id:-}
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
  local container containers inspection is_application allowed=${1:-}
  local -a probe=()
  if [[ -n $allowed ]]; then probe=(downtime_probe); fi
  [[ -z $allowed || $allowed =~ ^[a-f0-9]{64}$ ]] || return 1
  containers=$("${probe[@]}" docker ps -q --no-trunc) || return $?
  while IFS= read -r container; do
    [[ -n $container ]] || continue
    if [[ $container == "$allowed" ]]; then allowed=; continue; fi
    inspection=$("${probe[@]}" docker inspect "$container") || return $?
    is_application=$(jq -er 'if type!="array" or length!=1 or (.[0].Config|type)!="object" then error("invalid container state") else any(.[]; (.Config.Labels["com.docker.compose.service"] == "sub2api") or any([.Path, .Config.Entrypoint[]?, .Config.Cmd[]?][]; type=="string" and (.=="sub2api" or test("(^|[^A-Za-z0-9_./-])/app/sub2api([^A-Za-z0-9_./-]|$)")))) | tostring end' <<<"$inspection") || return 1
    [[ $is_application == false ]] || return 1
  done <<<"$containers"
  [[ -z $allowed ]]
}

downtime_stop_identity() {
  local identity stop
  identity=$(docker inspect -f '{{.Id}} {{.State.StartedAt}} {{.State.FinishedAt}} {{.State.Status}} {{.State.ExitCode}}' "$active_container") || return 1
  [[ $identity =~ ^[0-9a-f]{64}\ [^[:space:]]+\ [^[:space:]]+\ exited\ 0$ ]] || return 1
  if [[ -e $state_dir/downtime-stop-intent || -L $state_dir/downtime-stop-intent ]]; then
    [[ -f $state_dir/downtime-stop-intent && ! -L $state_dir/downtime-stop-intent ]] || return 1
    stop=$(<"$state_dir/downtime-stop-intent") || return 1
    [[ $stop == "$(<"$state_dir/old-container-id") $(<"$state_dir/pre-image-id") ${stop##* }" &&
       $identity == "${stop%% *} ${stop##* } "* ]] || return 1
  fi
  printf '%s\n' "$identity"
}

assert_downtime_frozen() {
  local identity state
  assert_downtime_baseline || return 1
  [[ -f $state_dir/downtime-stopped && ! -L $state_dir/downtime-stopped ]] || return 1
  identity=$(downtime_stop_identity) || return 1
  [[ $identity == "$(<"$state_dir/downtime-stopped")" ]] || return 1
  state=$(sub2api_required_systemctl is-active nginx) || return 1
  [[ $state == inactive ]] || return 1
  assert_no_application_writers || return 1
  assert_downtime_storage_idle
}

assert_downtime_storage_idle() {
  local sessions clients password
  sessions=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT count(*) + (SELECT count(*) FROM pg_prepared_xacts WHERE database=current_database()) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'") || return 1
  [[ $sessions == 0 ]] || return 1
  password=$(release_redis_password) || return 1
  [[ -n $password ]] || return 1
  clients=$(printf '%s\n' "$password" | docker exec -i sub2api-redis sh -c '
    IFS= read -r REDISCLI_AUTH || exit 1
    export REDISCLI_AUTH
    exec redis-cli --no-auth-warning --raw CLIENT LIST
  ' | awk '/^id=/ {n++; next} NF {exit 1} END {print n+0}') || return 1
  [[ $clients == 1 ]]
}

downtime_failure() {
  # Only fixed reason codes leave this helper. SSH withholds raw stderr.
  printf 'downtime_failure=%s\n' "$2" >&2
  return "$1"
}

assert_downtime_drain_intent() {
  [[ -f $state_dir/downtime-drain-intent && ! -L $state_dir/downtime-drain-intent &&
     $(<"$state_dir/downtime-drain-intent") == "$release_id" && ! -L $state_dir/downtime-resume-intent ]] || return 1
  if [[ $1 == reopen ]]; then
    [[ -f $state_dir/downtime-resume-intent && $(<"$state_dir/downtime-resume-intent") == "$release_id" ]]
  else
    [[ ! -e $state_dir/downtime-resume-intent ]]
  fi
}

# SECONDS is integral. At the inclusive deadline allow one final sample, but
# never accept a result that crosses the deadline. Bound only read-only clients.
downtime_probe() {
  local remaining=5 code=0
  # The timeout signal must reach only local read-only clients, never a stop,
  # start or other service mutation. Docker exec here only reads TCP counters.
  case "$*" in
    'systemctl is-active nginx'|'ps -eo comm='|'ps -eo args='|'docker ps -q --no-trunc'|'docker inspect '*) ;;
    "docker exec ${active_container:-sub2api} awk -v port="*' /proc/net/tcp /proc/net/tcp6') ;;
    *) return 1 ;;
  esac
  if [[ -n ${downtime_deadline:-} ]]; then
    remaining=$((downtime_deadline - SECONDS))
    (( remaining >= 0 )) || return 70
    (( remaining > 0 )) || remaining=1
    (( remaining <= 5 )) || remaining=5
  fi
  timeout --signal=KILL "${remaining}s" "$@" || code=$?
  if (( code == 124 || code == 137 )); then return 79; fi
  return "$code"
}

downtime_nginx_state() {
  sub2api_required_systemctl --downtime-probe is-active nginx
}

downtime_probe_failure() {
  case $1 in
    70) downtime_failure 70 ingress_timeout ;;
    79) downtime_failure 79 sample_timeout ;;
    *) downtime_failure "$2" "$3" ;;
  esac
}

downtime_runtime() {
  local value
  value=$(downtime_probe docker inspect -f '{{.Id}} {{.Image}} {{.State.StartedAt}} {{.State.Status}}' "$active_container") || return $?
  [[ $value =~ ^[a-f0-9]{64}\ sha256:[a-f0-9]{64}\ [^[:space:]]+\ (running|exited)$ ]] || return 1
  printf '%s\n' "$value"
}

# A lost stop reply is not evidence of exit. A different StartedAt can only
# resume after a matching exit was observed and a restart authorized here.
assert_downtime_generation() {
  local runtime=$1 generation=${1% *} stop restart intent="$state_dir/downtime-stop-intent"
  [[ ${generation#* } == "$(<"$state_dir/pre-image-id") "* ]] || return 1
  if [[ ${empty_plan:-false} == false ]]; then
    [[ ${generation%% *} == "$(<"$state_dir/old-container-id")" ]] || return 1
    if [[ -e $intent || -L $intent ]]; then
      [[ -f $intent && ! -L $intent ]] || return 1
      stop=$(<"$intent") || return 1
      [[ $stop =~ ^[a-f0-9]{64}\ sha256:[a-f0-9]{64}\ [^[:space:]]+$ && ${stop% *} == "${generation% *}" ]] || return 1
      if [[ $generation == "$stop" ]]; then
        [[ $runtime == *' exited' ]] || return 75
      else
        restart="$state_dir/downtime-restart-intent"
        [[ $runtime == *' running' && -f $restart && ! -L $restart && $(<"$restart") == "$release_id $stop" &&
           ( ${2:-} == started || -f $state_dir/downtime-resume-generation ) ]] || return 1
      fi
    fi
  fi
  if [[ -e $state_dir/downtime-resume-generation || -L $state_dir/downtime-resume-generation ]]; then
    [[ $runtime == *' running' && -f $state_dir/downtime-resume-generation && ! -L $state_dir/downtime-resume-generation &&
       $(<"$state_dir/downtime-resume-generation") == "$release_id $generation" ]] || return 1
  else
    [[ ! -e $state_dir/downtime-resume-intent && ! -L $state_dir/downtime-resume-intent ]] || return 1
  fi
}

downtime_listener_sockets() {
  local mode port=8080 hex
  mode=$(downtime_probe docker inspect -f '{{.HostConfig.NetworkMode}}' "$active_container") || return $?
  [[ -n $mode ]] || return 1
  if [[ $mode == host ]]; then
    port=$active_port
    [[ $port == 18080 || $port == 18081 ]] || return 1
  fi
  printf -v hex '%04X' "$port" || return 1
  downtime_probe docker exec "$active_container" awk -v port=":$hex" '
    FNR==1 { if ($2!="local_address") exit 1; headers++; next }
    $2 ~ (port "$") && $4=="01" {
      if ($10 !~ /^[0-9]+$/ || $10==0 || ++count>65536) exit 1
      print $10
    }
    END { if (headers!=2) exit 1 }' /proc/net/tcp /proc/net/tcp6
}

observe_downtime_requests() {
  local runtime before after current
  assert_downtime_online || return 1
  runtime=$(downtime_runtime) || return $?
  assert_downtime_generation "$runtime" || return 1
  before=$(downtime_listener_sockets) || return $?
  sleep 10 || return 1
  after=$(downtime_listener_sockets) || return $?
  current=$(downtime_runtime) || return $?
  [[ $current == "$runtime" && $current == *' running' ]] || return 1
  assert_downtime_online || return 1
  printf '%s\n--\n%s\n' "$before" "$after" | awk '
    /^--$/ { second=1; next }
    NF==0 { next }
    !/^[1-9][0-9]*$/ { exit 1 }
    !second { seen[$1]=1; next }
    { active++; if ($1 in seen) persistent++ }
    END { printf "active_connections=%d\npersistent_connections=%d\n", active,persistent }'
}

downtime_application_sample() {
  local phase=$1 runtime after connections workers code=0
  runtime=$(downtime_runtime) || return $?
  assert_downtime_generation "$runtime" || code=$?
  if [[ $code == 75 && $phase == resume ]]; then printf 'timeout\n'; return; fi
  [[ $code == 0 ]] || return 1
  if [[ $runtime == *' exited' ]]; then
    [[ $phase == resume ]] || return 1
    printf '0\n'; return
  fi
  connections=$(application_connection_count "$active_container" downtime_probe) || code=$?
  case $code in 70|79) return "$code" ;; esac
  after=$(downtime_runtime) || return $?
  if [[ $phase == resume && $after == "${runtime% *} exited" ]]; then
    printf '0\n'; return
  fi
  [[ $code == 0 && $after == "$runtime" && $connections =~ ^[0-9]+$ ]] || return 1
  workers=$(nginx_draining_worker_count downtime_probe) || return $?
  [[ $workers =~ ^[0-9]+$ ]] || return 1
  if [[ $connections == 0 && $workers == 0 ]]; then printf '0\n'; else printf 'timeout\n'; fi
}

# A QUIT in flight can leave systemd active while the last response drains.
# Use one deadline for the service, workers and connections, including retries.
wait_for_downtime_ingress() {
  local phase=$1 downtime_deadline state drained processes seen_inactive=false remaining
  case $phase in
    drain|resume) downtime_deadline=$((SECONDS + 600)) ;;
    verify|reopen) downtime_deadline=$((SECONDS + 10)) ;;
    *) return 1 ;;
  esac
  while :; do
    assert_downtime_drain_intent "$phase" || { downtime_failure 73 drain_intent_changed; return $?; }
    state=$(downtime_nginx_state) || { downtime_probe_failure "$?" 71 nginx_unknown; return $?; }
    case $state in
      active|deactivating)
        [[ $phase != verify && $phase != reopen && $seen_inactive == false ]] || { downtime_failure 73 nginx_reactivated; return $?; } ;;
      inactive)
        seen_inactive=true
        # A service state alone cannot exclude lingering or unmanaged workers.
        processes=$(downtime_probe ps -eo comm=) || { downtime_probe_failure "$?" 71 processes_unknown; return $?; }
        [[ -n $processes ]] || { downtime_failure 71 processes_unknown; return $?; }
        if [[ ! $processes =~ (^|[[:space:]])nginx($|[[:space:]]) ]]; then
          drained=$(downtime_application_sample "$phase") || { downtime_probe_failure "$?" 72 drain_unknown; return $?; }
          case $drained in
            0)
              state=$(downtime_nginx_state) || { downtime_probe_failure "$?" 71 nginx_unknown; return $?; }
              [[ $state == inactive ]] || { downtime_failure 73 nginx_reactivated; return $?; }
              assert_downtime_drain_intent "$phase" || { downtime_failure 73 drain_intent_changed; return $?; }
              (( SECONDS <= downtime_deadline )) || { downtime_failure 70 ingress_timeout; return $?; }
              return 0 ;;
            timeout) ;;
            *) downtime_failure 72 drain_unknown; return $? ;;
          esac
        fi ;;
      *) downtime_failure 71 nginx_unknown; return $? ;;
    esac
    remaining=$((downtime_deadline - SECONDS))
    [[ $phase == drain || $phase == resume ]] && (( remaining > 0 )) || { downtime_failure 70 ingress_timeout; return $?; }
    sleep "$((remaining < 2 ? remaining : 2))" || return 1
  done
}

drain_downtime_ingress() {
  assert_downtime_online || return 1
  [[ ! -e $state_dir/downtime-resume-intent && ! -L $state_dir/downtime-resume-intent &&
     ! -e $state_dir/downtime-stop-intent && ! -L $state_dir/downtime-stop-intent ]] || return 1
  printf '%s\n' "$release_id" > "$state_dir/downtime-drain-intent.tmp" || return 1
  mv -T -- "$state_dir/downtime-drain-intent.tmp" "$state_dir/downtime-drain-intent" || return 1
  nginx -s quit >/dev/null 2>&1 || { downtime_failure 74 nginx_quit_failed; return $?; }
  wait_for_downtime_ingress drain
}

record_billing_state() {
  local target="$state_dir/billing-$1" tmp
  shift
  [[ ! -L $target ]] || return 1
  if [[ -e $target ]]; then
    [[ -f $target && $(stat -c '%U:%G:%a:%h' "$target") == root:root:600:1 ]] || return 1
    printf '%s\n' "$@" | cmp -s - "$target"
    return $?
  fi
  tmp=$(mktemp "$target.XXXXXX") || return 1
  printf '%s\n' "$@" > "$tmp" && chmod 600 "$tmp" && sync -f "$tmp" && mv -T -- "$tmp" "$target" && sync -f "$target"
}

billing_private_file() {
  [[ -f $1 && ! -L $1 && -s $1 && $(stat -c '%U:%G:%a:%h' "$1") == root:root:600:1 ]]
}

# A signed choice is mandatory on both forward entries. During recovery the
# original signed Gate and the pinned local precheck are the only authority.
billing_database_selection() {
  local phase=$1 signed
  if [[ ${context_profile:-0} != 298 ]]; then
    [[ -z ${BILLING_DATABASE_BASELINE_B64+x} && -z ${BILLING_DATABASE_BASELINE_SHA256+x} ]] && ! billing_database_selected
    return $?
  fi
  signed=$(jq -er '.manifest | if has("billing_database_baseline_sha256") then
    .billing_database_baseline_sha256 | select(type=="string" and test("^[a-f0-9]{64}$")) else "absent" end' "$active_claim/gate.json") || return 1
  if [[ $signed == absent ]]; then
    [[ -z ${BILLING_DATABASE_BASELINE_B64+x} && -z ${BILLING_DATABASE_BASELINE_SHA256+x} &&
       ! -e $state_dir/billing-database && ! -L $state_dir/billing-database ]]
    return $?
  fi
  [[ $context_profile == 298 && $deployment_mode == downtime && $manifest_schema == 2 &&
     $active_release_id == 296-* && ${#migrations[@]} == 0 && $signed == "${BILLING_DATABASE_BASELINE_SHA256:-}" ]] || return 1
  if [[ $phase == stop ]]; then
    [[ -n ${BILLING_DATABASE_BASELINE_B64:-} && ! -e $state_dir/billing-database && ! -L $state_dir/billing-database ]] || return 1
    record_billing_state database "$signed" || return 1
  else
    [[ -z ${BILLING_DATABASE_BASELINE_B64+x} ]] || return 1
    billing_private_file "$state_dir/billing-database" && [[ $(<"$state_dir/billing-database") == "$signed" ]] || return 1
  fi
}

billing_database_selected() {
  [[ -e $state_dir/billing-database || -L $state_dir/billing-database ]]
}

billing_database_evidence() {
  local action=$1 receipt signed
  shift
  billing_private_file "$state_dir/billing-database" || return 1
  signed=$(jq -er '.manifest.billing_database_baseline_sha256' "$active_claim/gate.json") || return 1
  [[ $signed =~ ^[a-f0-9]{64}$ && $(<"$state_dir/billing-database") == "$signed" &&
     $deployment_mode == downtime && $context_profile == 298 ]] || return 1
  receipt=$(sha256sum "$state_dir/backup-result" | awk '{print $1}') || return 1
  [[ $receipt =~ ^[a-f0-9]{64}$ && $(<"$state_dir/backup-result.sha256") == "$receipt  backup-result" ]] || return 1
  if [[ $action == precheck ]]; then [[ $receipt == "$PROMOTED_RECEIPT_SHA256" ]] || return 1; fi
  timeout -k 2 90 python3 -I -S -B "$assets_dir/billing_baseline.py" "$action" "$release_id" "$receipt" "$@"
}

billing_database_idle() {
  local data=$1 password result marker
  [[ $(downtime_nginx_state) == inactive ]] && assert_no_application_writers && assert_downtime_storage_idle || return 1
  [[ -d $data && ! -L $data && $(realpath -e "$data") == "$data" && ! -L $data/.sub2api-settlements ]] || return 1
  for marker in "$data/.sub2api-ordinary-quota-active" "$data/.sub2api-settlements/.legacy-quota" "$data/.sub2api-settlements/".quota-*; do
    [[ ! -e $marker && ! -L $marker ]] || return 1
  done
  password=$(release_redis_password) || return 1
  [[ -n $password ]] || return 1
  result=$(printf '%s\n' "$password" | timeout 5 docker exec -i sub2api-redis sh -c '
    IFS= read -r REDISCLI_AUTH || exit 1
    export REDISCLI_AUTH
    exec redis-cli --no-auth-warning --raw EXISTS billing:upq:dirty billing:upq:flushing
  ') || return 1
  [[ $result == 0 ]]
}

billing_database_compare() {
  local data=$1 proof=$2 step=$3
  billing_database_idle "$data" &&
    billing_database_evidence compare "$proof" "$step" &&
    billing_database_idle "$data"
}

# A successful application handoff commits the volume marker last. If its
# caller died before recording done, verify both stores before skipping work.
billing_database_mode_matches() {
  local data=$1 direction=$2 digest=$3 password remote
  local mode="$data/.sub2api-billing-mode" candidate="$data/.sub2api-billing-candidate"
  [[ -f $mode && ! -L $mode && -f $candidate && ! -L $candidate ]] || return 1
  printf '%s:%s' "$direction" "$digest" | cmp -s - "$mode" || return 1
  printf '%s:%s-active' "$digest" "$release_id" | cmp -s - "$candidate" || return 1
  password=$(release_redis_password) || return 1
  [[ -n $password ]] || return 1
  remote=$(printf '%s\n' "$password" | timeout 5 docker exec -i sub2api-redis sh -c '
    IFS= read -r REDISCLI_AUTH || exit 1
    export REDISCLI_AUTH
    exec redis-cli --no-auth-warning --raw GET billing:writer-mode
  ') || return 1
  [[ $remote == "$direction:$digest" ]]
}

billing_precheck_digest() {
  local history="$state_dir/billing-history" precheck="$state_dir/billing-precheck.json" digest historical
  if billing_database_selected; then
    billing_database_evidence precheck-digest
    return $?
  fi
  billing_private_file "$history" && billing_private_file "$precheck" || return 1
  digest=$(sha256sum "$precheck" | awk '{print $1}') || return 1
  historical=$(sha256sum "$history" | awk '{print $1}') || return 1
  [[ $digest =~ ^[0-9a-f]{64}$ && $historical =~ ^[0-9a-f]{64}$ ]] || return 1
  jq -es --arg release "$release_id" --arg old "$(<"$state_dir/pre-image-id")" --arg historical "$historical" '
    length == 1 and (.[0] | .schema == 1 and .release_id == $release and .old_image_id == $old and
    .history_sha256 == $historical and .unresolved == 0 and .historical_quota == "verified" and
    all(.source_id, .through, .reviewer; type == "string" and test("\\S")))' "$precheck" >/dev/null || return 1
  [[ $(sha256sum "$precheck" | awk '{print $1}') == "$digest" ]] || return 1
  printf '%s\n' "$digest"
}

prepare_billing_review() {
  local digest
  (( ${context_profile:-0} >= 297 )) || return 0
  if billing_database_selected; then
    billing_database_evidence precheck || return 1
    unset BILLING_DATABASE_BASELINE_B64
  fi
  if [[ $active_release_id =~ ^([1-9][0-9]{2,8})- ]] && (( BASH_REMATCH[1] >= 297 )); then return 0; fi
  digest=$(billing_precheck_digest) || return 1
  record_billing_state baseline "$digest"
}

billing_writer_fence() {
  local role=$1 identifier=$2 runtime=$3 mode=ordinary data policy previous sample
  policy=$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$identifier") || return 1
  [[ $policy =~ ^(no|always|unless-stopped)$ ]] || return 1
  if [[ $role == old ]]; then
    if [[ $active_release_id =~ ^([1-9][0-9]{2,8})- ]] && (( BASH_REMATCH[1] >= 297 )); then
      source "$assets_dir/blue-green.sh" || return 1
      sample=$(bg_probe "$identifier" "$active_instance_id") || return 1
      jq -e '.ready and .background_ready and .settlement_verified and .pending_settlements == 0 and (.draining or .background_failed | not)' <<<"$sample" >/dev/null || return 1
      mode=managed
    fi
    if [[ $mode == ordinary ]]; then
      local baseline
      baseline=$(billing_precheck_digest) || return 1
      billing_private_file "$state_dir/billing-baseline" && [[ $(<"$state_dir/billing-baseline") == "$baseline" ]] || return 1
      record_billing_state review-required "$release_id" "${runtime% *}" "$candidate_image_id" "$baseline" || return 1
    fi
    data=$(docker inspect "$identifier" | jq -er '.[0].Mounts | map(select(.Destination == "/app/data" or (.Destination | startswith("/app/data/")))) |
      select(length == 1 and .[0].Destination == "/app/data" and .[0].RW == true) | .[0].Source') || return 1
    [[ $data =~ ^/[a-zA-Z0-9_./-]+$ && -d $data && ! -L $data && $(realpath -e "$data") == "$data" ]] || return 1
    previous=$policy
    if [[ -e $state_dir/billing-fence ]]; then
      previous=$(sed -n '5p' "$state_dir/billing-fence") || return 1
      [[ $previous =~ ^(no|always|unless-stopped)$ && ( $policy == no || $policy == "$previous" ) ]] || return 1
    fi
    record_billing_state fence "$release_id" "${runtime% *}" "$mode" "$data" "$previous" || return 1
  fi
  docker update --restart=no "$identifier" >/dev/null || return 1
  [[ $(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$identifier") == no ]]
}

assert_billing_volume() {
  local config=$1 expected=$2 source
  source=$(jq -er '. as $compose | .services.sub2api |
    select((.environment.DATA_DIR // "/app/data") == "/app/data") |
    .volumes | map(select(.target == "/app/data" or (.target | startswith("/app/data/")))) |
    select(length == 1) | .[0] | select(.target == "/app/data" and (.read_only // false) == false) |
    if .type == "bind" then .source
    elif .type == "volume" and (.volume.subpath // "") == "" then $compose.volumes[.source].name
    else empty end' <<<"$config") || return 1
  if [[ $source != /* ]]; then
    [[ $source =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || return 1
    source=$(docker volume inspect -f '{{.Mountpoint}}' "$source") || return 1
  fi
  [[ $source == "$expected" && $source == /* ]]
}

billing_handoff_command() {
  local direction=$1 digest=$2 data=$3 override="$state_dir/billing-compose.yml" result image config
  local -a flags=(-e SUB2API_BILLING_CANDIDATE_NEVER_STARTED=)
  if [[ $direction == managed-to-ordinary && ! -e $state_dir/billing-start-intent && ! -L $state_dir/billing-start-intent ]]; then
    local original candidates
    original=$(<"$state_dir/old-container-id") || return 1
    candidates=$(docker ps -aq --no-trunc --filter "ancestor=$candidate_image_id") || return 1
    [[ -z $candidates && $(docker inspect -f '{{.Id}}' "$active_container") == "$original" &&
       $(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$original") == no &&
       $(downtime_stop_identity) == "$(<"$state_dir/downtime-stopped")" ]] || return 1
    assert_no_application_writers || return 1
    flags=(-e SUB2API_BILLING_CANDIDATE_NEVER_STARTED=1)
  fi
  load_release_compose_files "$deploy_dir" || return 1
  [[ $candidate_image_id =~ ^sha256:[0-9a-f]{64}$ && $digest =~ ^[0-9a-f]{64}$ ]] || return 1
  record_billing_state compose.yml 'services:' '  sub2api:' "    image: $candidate_image_id" || return 1
  config=$(docker compose "${release_compose_args[@]}" -f "$override" config --format json) || return 1
  assert_billing_volume "$config" "$data" || return 1
  image=$(jq -er '.services.sub2api.image' <<<"$config") || return 1
  [[ $image == "$candidate_image_id" && $(docker image inspect -f '{{.Id}}' "$image") == "$candidate_image_id" ]] || return 1
  result=$(docker compose "${release_compose_args[@]}" -f "$override" run --rm -T --no-deps --pull never --entrypoint /app/sub2api \
    -v "$data:/app/data:rw" -e DATA_DIR=/app/data -e "SUB2API_BILLING_CANDIDATE_INSTANCE=$release_id-active" \
    "${flags[@]}" -e "SUB2API_BILLING_RECONCILIATION_SHA256=$digest" \
    sub2api "-billing-handoff-json=$direction") || return 1
  jq -es --arg direction "$direction" --arg digest "$digest" 'length == 1 and (.[0] | .schema == 1 and .direction == $direction and
    .reconciliation_sha256 == $digest and .pending_quota == 0 and .cache_cleared == true)' <<<"$result" >/dev/null
}

billing_audit_digest() {
  local runtime=$1 stopped=$2 request="$state_dir/billing-request" proof="$state_dir/billing-reconciliation"
  local audit="$state_dir/billing-audit.json" ledger="$state_dir/billing-ledger" audit_sha path baseline
  if billing_database_selected; then
    billing_private_file "$request" || return 1
    printf '%s\n' "$release_id" "$runtime" "$stopped" "$candidate_image_id" | cmp -s - "$request" || return 1
    if [[ -e $state_dir/billing-restore-required && ! -e $state_dir/migration-committed &&
          ! -L $state_dir/migration-committed && ! -e $state_dir/billing-ordinary-to-managed-intent &&
          ! -L $state_dir/billing-ordinary-to-managed-intent ]]; then
      billing_database_evidence restore-digest
    else
      billing_database_evidence audit-digest
    fi
    return $?
  fi
  baseline=$(billing_precheck_digest) || return 1
  billing_private_file "$state_dir/billing-baseline" && [[ $(<"$state_dir/billing-baseline") == "$baseline" ]] || return 1
  billing_private_file "$state_dir/billing-review-required" || return 1
  printf '%s\n' "$release_id" "$runtime" "$candidate_image_id" "$baseline" | cmp -s - "$state_dir/billing-review-required" || return 1
  for path in "$request" "$proof" "$audit" "$ledger"; do
    billing_private_file "$path" || return 1
  done
  [[ $proof -nt $request && $audit -nt $request ]] || return 1
  printf '%s\n' "$release_id" "$runtime" "$stopped" "$candidate_image_id" | cmp -s - "$request" || return 1
  audit_sha=$(sha256sum "$audit" | awk '{print $1}') || return 1
  jq -es --arg release "$release_id" --arg stopped "$stopped" --arg baseline "$baseline" 'length == 1 and (.[0] | .schema == 1 and .release_id == $release and
    .precheck_sha256 == $baseline and .final_delta == "verified" and
    .stopped == $stopped and .historical_quota == "verified" and .deferred_writes == "settled" and .balance == "verified" and
    .unresolved == 0 and (.ledger_sha256 | test("^[a-f0-9]{64}$")) and (.reviewer | type == "string" and test("\\S")))' "$audit" >/dev/null || return 1
  { cat "$request"; printf '%s\n' "$audit_sha"; } | cmp -s - "$proof" || return 1
  [[ $(sha256sum "$ledger" | awk '{print $1}') == $(jq -er .ledger_sha256 "$audit") &&
     $(sha256sum "$audit" | awk '{print $1}') == "$audit_sha" ]] || return 1
  sha256sum "$proof" | awk '{print $1}'
}

approve_billing_review() {
  local runtime=$1 stopped=$2 proof="$state_dir/billing-reconciliation" started deadline elapsed=$SECONDS now digest
  [[ ! -e $state_dir/billing-window && ! -L $state_dir/billing-window &&
     ! -e $state_dir/billing-restore-approved && ! -L $state_dir/billing-restore-approved ]] || return 1
  started=$(date +%s) || return 1
  [[ $started =~ ^[1-9][0-9]{8,10}$ ]] || return 1
  deadline=$((started + 120))
  record_billing_state window "$release_id" "$runtime" "$stopped" "$started" "$deadline" || return 1
  record_billing_state request "$release_id" "$runtime" "$stopped" "$candidate_image_id" || return 1
  if billing_database_selected; then
    billing_database_idle "$data" && billing_database_evidence audit && billing_database_idle "$data" || return 1
  fi
  while [[ ! -e $proof && ! -L $proof ]]; do
    (( SECONDS >= elapsed && SECONDS - elapsed < 120 )) || return 1
    sleep 2 || return 1
  done
  digest=$(billing_audit_digest "$runtime" "$stopped") || return 1
  now=$(date +%s) || return 1
  [[ $digest =~ ^[0-9a-f]{64}$ && $now =~ ^[1-9][0-9]{8,10}$ ]] || return 1
  (( now >= started && now < deadline && SECONDS >= elapsed && SECONDS - elapsed < 120 )) || return 1
  record_billing_state approved "$digest"
}

assert_billing_restore_approval() {
  local runtime=$1 stopped=$2 digest
  digest=$(billing_audit_digest "$runtime" "$stopped") || return 1
  [[ $digest =~ ^[0-9a-f]{64}$ ]] || return 1
  if [[ -e $state_dir/billing-ordinary-to-managed-intent || -L $state_dir/billing-ordinary-to-managed-intent ]]; then
    local receipt
    for receipt in approved ordinary-to-managed-intent managed-to-ordinary-intent managed-to-ordinary-done; do
      billing_private_file "$state_dir/billing-$receipt" && [[ $(<"$state_dir/billing-$receipt") == "$digest" ]] || return 1
    done
  else
    [[ ${billing_restore_sha256:-} == "$digest" ]] || return 1
    billing_private_file "$state_dir/billing-restore-approved" &&
      [[ $(<"$state_dir/billing-restore-approved") == "$digest" ]] || return 1
  fi
}

assert_legacy_handoff() {
  local direction=$1 phase=${2:-apply} stopped runtime mode data policy digest completed=false
  (( ${context_profile:-0} >= 297 )) || return 0
  [[ $direction == ordinary-to-managed || $direction == managed-to-ordinary ]] || return 1
  [[ -f $state_dir/downtime-stop-intent && ! -L $state_dir/downtime-stop-intent ]] || return 1
  billing_private_file "$state_dir/billing-fence" || return 1
  runtime=$(<"$state_dir/downtime-stop-intent") || return 1
  mode=$(sed -n '3p' "$state_dir/billing-fence") || return 1
  data=$(sed -n '4p' "$state_dir/billing-fence") || return 1
  policy=$(sed -n '5p' "$state_dir/billing-fence") || return 1
  [[ $runtime == "$(<"$state_dir/old-container-id") $(<"$state_dir/pre-image-id") "* && $mode =~ ^(managed|ordinary)$ &&
     $data =~ ^/[a-zA-Z0-9_./-]+$ && $(realpath -e "$data") == "$data" && $policy =~ ^(no|always|unless-stopped)$ ]] || return 1
  record_billing_state fence "$release_id" "$runtime" "$mode" "$data" "$policy" || return 1
  if [[ $direction == ordinary-to-managed ]]; then
    [[ ! -e $state_dir/billing-restore-required && ! -L $state_dir/billing-restore-required ]] || return 1
    [[ $(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "${runtime%% *}") == no ]] || return 1
    if [[ $phase == check ]]; then assert_downtime_frozen || return 1; fi
    [[ $(downtime_stop_identity) == "$(<"$state_dir/downtime-stopped")" ]] || return 1
    [[ $mode != managed ]] || return 0
    [[ ! -e $state_dir/billing-restore-approved && ! -L $state_dir/billing-restore-approved ]] || return 1
    [[ ! -e $state_dir/billing-managed-to-ordinary-intent && ! -L $state_dir/billing-managed-to-ordinary-intent ]] || return 1
  else
    if [[ $mode == managed ]]; then
      [[ -z ${billing_restore_sha256:-} && ! -e $state_dir/billing-review-required && ! -L $state_dir/billing-review-required &&
         ! -e $state_dir/billing-ordinary-to-managed-intent && ! -L $state_dir/billing-ordinary-to-managed-intent ]]
      return $?
    fi
  fi
  [[ $(downtime_nginx_state) == inactive ]] && assert_no_application_writers || return 1
  if [[ $direction == managed-to-ordinary && ! -e $state_dir/billing-ordinary-to-managed-intent && ! -L $state_dir/billing-ordinary-to-managed-intent ]]; then
    local marker
    for marker in ordinary-to-managed-done managed-to-ordinary-intent managed-to-ordinary-done start-intent; do
      [[ ! -e $state_dir/billing-$marker && ! -L $state_dir/billing-$marker ]] || return 1
    done
    [[ $(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "${runtime%% *}") == no ]] || return 1
    stopped=$(downtime_stop_identity) || return 1
    if [[ -e $state_dir/downtime-stopped || -L $state_dir/downtime-stopped ]]; then
      [[ -f $state_dir/downtime-stopped && ! -L $state_dir/downtime-stopped && $(<"$state_dir/downtime-stopped") == "$stopped" ]] || return 1
    fi
    record_billing_state restore-required "$release_id" "$runtime" "$stopped" "$candidate_image_id" || return 1
    record_billing_state request "$release_id" "$runtime" "$stopped" "$candidate_image_id" || return 1
    if billing_database_selected; then
      billing_database_idle "$data" || return 1
      if [[ ! -e $state_dir/migration-committed && ! -L $state_dir/migration-committed ]]; then
        billing_database_evidence restore >/dev/null || return 1
      fi
    fi
    [[ ${billing_restore_sha256:-} =~ ^[a-f0-9]{64}$ ]] || return 1
    digest=$(billing_audit_digest "$runtime" "$stopped") || return 1
    [[ $digest == "$billing_restore_sha256" ]] || return 1
    if [[ -e $state_dir/migration-committed || -L $state_dir/migration-committed ]]; then
      billing_private_file "$state_dir/billing-approved" && [[ $(<"$state_dir/billing-approved") == "$digest" ]] || return 1
      if billing_database_selected; then billing_database_compare "$data" "$digest" return-before || return 1; fi
    fi
    assert_downtime_storage_idle || return 1
    [[ ! -L $data/.sub2api-settlements ]] || return 1
    for marker in "$data/.sub2api-ordinary-quota-active" "$data/.sub2api-settlements/.legacy-quota" "$data/.sub2api-settlements/".quota-*; do
      [[ ! -e $marker && ! -L $marker ]] || return 1
    done
    record_billing_state restore-approved "$digest" || return 1
    [[ $(downtime_stop_identity) == "$stopped" && $(downtime_nginx_state) == inactive ]] && assert_no_application_writers || return 1
    assert_billing_restore_approval "$runtime" "$stopped"
    return $?
  fi
  stopped=$(<"$state_dir/downtime-stopped") || return 1
  if [[ $phase == check ]]; then
    [[ $direction == ordinary-to-managed ]] && approve_billing_review "$runtime" "$stopped"
    return $?
  fi
  digest=$(billing_audit_digest "$runtime" "$stopped") || return 1
  billing_private_file "$state_dir/billing-approved" && [[ $digest =~ ^[0-9a-f]{64}$ && $(<"$state_dir/billing-approved") == "$digest" ]] || return 1
  if billing_database_selected; then
    billing_database_compare "$data" "$digest" "$direction-before" || return 1
    if [[ -e $state_dir/billing-$direction-intent || -L $state_dir/billing-$direction-intent ]]; then
      billing_private_file "$state_dir/billing-$direction-intent" &&
        [[ $(<"$state_dir/billing-$direction-intent") == "$digest" ]] || return 1
      if [[ -e $data/.sub2api-billing-mode || -L $data/.sub2api-billing-mode ]]; then
        local observed_mode
        [[ -f $data/.sub2api-billing-mode && ! -L $data/.sub2api-billing-mode ]] || return 1
        observed_mode=$(cat "$data/.sub2api-billing-mode") || return 1
        if [[ $observed_mode == "$direction:$digest" ]]; then
          billing_database_mode_matches "$data" "$direction" "$digest" || return 1
          completed=true
        fi
      fi
    fi
    if [[ -e $state_dir/billing-$direction-done || -L $state_dir/billing-$direction-done ]]; then
      [[ $direction == managed-to-ordinary && $completed == true ]] && assert_billing_restore_approval "$runtime" "$stopped"
      return $?
    fi
  fi
  record_billing_state ordinary-to-managed-intent "$digest" || return 1
  record_billing_state "$direction-intent" "$digest" || return 1
  assert_no_application_writers || return 1
  if [[ $completed != true ]]; then billing_handoff_command "$direction" "$digest" "$data" || return 1; fi
  if billing_database_selected; then
    billing_database_mode_matches "$data" "$direction" "$digest" || return 1
    billing_database_compare "$data" "$digest" "$direction-after" || return 1
  fi
  [[ $(downtime_nginx_state) == inactive ]] || return 1
  assert_no_application_writers || return 1
  [[ $(billing_audit_digest "$runtime" "$stopped") == "$digest" ]] || return 1
  record_billing_state "$direction-done" "$digest"
}

restore_billing_restart() {
  local identifier=$1 previous
  (( ${context_profile:-0} >= 297 )) || return 0
  if [[ ! -e $state_dir/billing-fence && ! -L $state_dir/billing-fence ]]; then
    [[ -z ${billing_restore_sha256:-} && ! -e $state_dir/downtime-stop-intent && ! -L $state_dir/downtime-stop-intent ]]
    return $?
  fi
  billing_private_file "$state_dir/billing-fence" && [[ $(sed -n '1p' "$state_dir/billing-fence") == "$release_id" ]] || return 1
  if [[ -e $state_dir/downtime-stop-intent && $(sed -n '3p' "$state_dir/billing-fence") == ordinary ]]; then
    assert_billing_restore_approval "$(<"$state_dir/downtime-stop-intent")" "$(sed -n '3p' "$state_dir/billing-request")" || return 1
  fi
  if [[ -e $state_dir/billing-ordinary-to-managed-intent ]]; then
    cmp -s "$state_dir/billing-ordinary-to-managed-intent" "$state_dir/billing-managed-to-ordinary-done" || return 1
  fi
  previous=$(sed -n '5p' "$state_dir/billing-fence") || return 1
  [[ $previous =~ ^(no|always|unless-stopped)$ && $(docker inspect -f '{{.Image}}' "$identifier") == "$old_image" ]] || return 1
  docker update --restart="$previous" "$identifier" >/dev/null || return 1
  [[ $(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$identifier") == "$previous" ]]
}

stop_downtime_application() {
  local role=$1 expected_image=$2 runtime id state current
  runtime=$(downtime_runtime) || { downtime_probe_failure "$?" 72 application_unknown; return $?; }
  id=${runtime%% *}
  [[ $runtime == "$id $expected_image "* ]] || return 1
  if [[ $role == old ]]; then
    [[ $id == "$(<"$state_dir/old-container-id")" && $runtime == *' running' ]] || return 1
    assert_no_application_writers "$id" || { downtime_probe_failure "$?" 76 application_writers_unproven; return $?; }
    wait_for_downtime_ingress verify || return $?
  else
    [[ $role == candidate && $expected_image == "$candidate_image_id" ]] || return 1
  fi
  state=$(downtime_nginx_state) || { downtime_probe_failure "$?" 71 nginx_unknown; return $?; }
  [[ $state == inactive ]] || { downtime_failure 73 nginx_reactivated; return $?; }
  if (( ${context_profile:-0} >= 297 )); then billing_writer_fence "$role" "$id" "$runtime" || return 1; fi
  if [[ $role == old ]]; then
    current=$(downtime_runtime) || { downtime_probe_failure "$?" 72 application_unknown; return $?; }
    [[ $current == "$runtime" ]] || { downtime_failure 73 generation_changed; return $?; }
    printf '%s\n' "${runtime% *}" > "$state_dir/downtime-stop-intent.tmp" || return 1
    mv -T -- "$state_dir/downtime-stop-intent.tmp" "$state_dir/downtime-stop-intent" || return 1
  fi
  current=$(downtime_runtime) || { downtime_probe_failure "$?" 72 application_unknown; return $?; }
  [[ $current == "$runtime" ]] || { downtime_failure 73 generation_changed; return $?; }
  # Only bound the client. A finite Docker grace period escalates to SIGKILL.
  timeout 65s docker stop -t -1 "$id" >/dev/null || { downtime_failure 75 application_stop_unconfirmed; return $?; }
  current=$(downtime_runtime) || { downtime_probe_failure "$?" 75 application_stop_unconfirmed; return $?; }
  [[ $current == "${runtime% *} exited" ]] || { downtime_failure 75 application_stop_unconfirmed; return $?; }
}

downtime_old_http_ready() {
  local headers=$1 url=$2 code
  shift 2
  : > "$headers" || return 1
  code=$(curl -sS --max-time 3 -D "$headers" -o /dev/null -w '%{http_code}' -H 'Connection: close' "$@" "$url" 2>/dev/null) || return 1
  [[ $code == 200 ]] || return 1
  if [[ -n $old_instance_id ]]; then
    assert_http_header_equals "$headers" X-Sub2API-Instance "$old_instance_id" || return 1
    assert_http_header_equals "$headers" X-Sub2API-Background-Ready true || return 1
  fi
}

assert_resume_runtime() {
  local observed health
  observed=$(downtime_runtime) || { downtime_probe_failure "$?" 72 application_unknown; return $?; }
  [[ $observed == "$running_runtime" ]] && assert_downtime_generation "$observed" || { downtime_failure 73 generation_changed; return $?; }
  health=$(downtime_probe docker inspect -f '{{.State.Health.Status}}' "$running_id") || { downtime_probe_failure "$?" 72 application_unknown; return $?; }
  [[ $health == healthy ]] || { downtime_failure 77 application_unhealthy; return $?; }
}

check_resume_readiness() {
  local deadline=$((SECONDS + 60))
  while ! downtime_old_http_ready "$headers" "http://127.0.0.1:$old_port/health"; do
    (( SECONDS < deadline )) || { downtime_failure 80 background_not_ready; return $?; }
    sleep 1 || return 1
  done
  wait_for_outbox_checkpoint || { downtime_failure 81 outbox_unconfirmed; return $?; }
  assert_resume_runtime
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

#!/usr/bin/env bash
set -Eeuo pipefail
trap 'rc=$?; printf "vm_validate_failure_line=%s status=%s\\n" "$LINENO" "$rc"; exit "$rc"' ERR
# Legacy Gate profile allowlists are retained for historical releases.

required_commands=(awk chmod cp curl date df diff docker find flock git grep gzip head id install jq ln mkdir mv python3 rm sed seq sha256sum sleep sort ss stat tar tr xargs)
for command_name in "${required_commands[@]}"; do
  command -v "$command_name" >/dev/null 2>&1 || exit 127
done
docker info >/dev/null 2>&1
git --version >/dev/null 2>&1

load_vm_build_helper() {
  local helper_relative=.agents/skills/sub2api-production-deploy/scripts/release/vm-build-common.sh
  local helper="$source_dir/$helper_relative" expected actual
  expected=$(jq -er --arg key "$helper_relative" '.release_asset_sha256[$key]' "$manifest") || return 1
  [[ $expected =~ ^[0-9a-f]{64}$ && -f $helper && ! -L $helper ]] || return 1
  actual=$(sha256sum "$helper" | awk '{print $1}') || return 1
  [[ $actual == "$expected" ]] || return 1
  source "$helper"
}

prepare_vm_build_proof() {
  local directory=$1 proof="$1/proof.json" expected_sha
  VM_BUILD_FAILURE_CODE=build_dependency_contract
  VM_BUILD_FAILURE_PHASE=contract
  VM_BUILD_FAILURE_ROLE=none
  VM_BUILD_FAILURE_METHOD=unknown
  [[ -f $manifest && ! -L $manifest && $(stat -c '%u:%g:%a:%h' "$manifest") == 0:0:400:1 ]] || return 1
  [[ ! -e $proof && ! -L $proof ]] || return 1
  jq -e 'has("build_dependencies") and has("build_dependencies_sha256") and (.build_dependencies|type=="object")
    and (.build_dependencies_sha256|type=="string" and test("^[0-9a-f]{64}$"))' "$manifest" >/dev/null || return 1
  (set -o noclobber; jq -cS '.build_dependencies' "$manifest" > "$proof") || return 1
  chmod 400 "$proof" || return 1
  expected_sha=$(jq -er '.build_dependencies_sha256' "$manifest") || return 1
  vm_build_use_proof "$proof" "$expected_sha" "$release_id" "$commit" "$source_dir/Dockerfile" || return 1
}

record_vm_build_failure_details() {
  local directory=$1 phase=${VM_BUILD_FAILURE_PHASE:-contract} role=${VM_BUILD_FAILURE_ROLE:-none} method=${VM_BUILD_FAILURE_METHOD:-unknown}
  case $phase in contract|identity|metadata|manifest|config|layer|dependency|candidate|run) ;; *) phase=contract;; esac
  case $role in none|frontend|node|golang|alpine|postgres) ;; *) role=none;; esac
  case $method in HEAD|GET|unknown) ;; *) method=unknown;; esac
  printf '%s\n' "$phase" > "$directory/build-failure-phase"
  printf '%s\n' "$role" > "$directory/build-failure-role"
  printf '%s\n' "$method" > "$directory/build-failure-method"
  printf '0\n' > "$directory/build-retry-count"
  chmod 400 "$directory/build-failure-phase" "$directory/build-failure-role" "$directory/build-failure-method" "$directory/build-retry-count"
}

# A successful inventory distinguishes an absent tag from a failed daemon query.
# jq -e uses the same nonzero channel for false and query failures. Required
# control predicates render a boolean with -r, validate it, and only then
# return the intentional false status. Called directly, never in a pipeline.
required_jq_predicate() {
  local predicate_value
  predicate_value=$(jq -r "$@") || exit $?
  case $predicate_value in
    true) return 0 ;;
    false) return 1 ;;
    *) exit 1 ;;
  esac
}

image_id_for_tag() {
  local image_tag=$1 inventory image_id
  inventory=$(docker image ls --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}') || return $?
  image_id=$(printf '%s\n' "$inventory" | awk -v tag="$image_tag" '$1 == tag {print $2}') || return $?
  [[ -z $image_id || $image_id =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  printf '%s' "$image_id"
}

# Probe restores must create objects as the same role that runs migrations.
# Accept only an unambiguous literal role in the generated config; aliases,
# merges, duplicate keys and flow mappings cannot prove the application's user.
assert_probe_database_user() {
  local config=$1 owner=$2
  [[ -f $config && ! -L $config && $owner =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
  awk -v expected="$owner" '
    BEGIN { section=0; sections=0; users=0; invalid=0 }
    /^[ \t]*\t/ { invalid=1 }
    /^[^[:space:]#]/ {
      section=0
      key=$0; sub(/:.*/, "", key); gsub(/["\047[:space:]]/, "", key)
      if (tolower(key) == "database") {
        sections++
        if ($0 !~ /^database:[[:space:]]*(#.*)?$/) invalid=1
        section=1; direct_indent=0
      }
      next
    }
    section && /^[[:space:]]+[^[:space:]#]/ {
      match($0,/[^[:space:]]/); indent=RSTART-1
      if (direct_indent == 0) direct_indent=indent
      if (indent < direct_indent) invalid=1
      if (indent != direct_indent) next
      if ($0 ~ /^[[:space:]]*<</) invalid=1
      key=$0; sub(/:.*/, "", key); gsub(/["\047[:space:]]/, "", key)
      if (tolower(key) != "user") next
      users++
      if ($0 !~ /^[[:space:]]*user:/) invalid=1
      value=$0
      sub(/^[[:space:]]*user:[[:space:]]*/, "", value)
      sub(/[[:space:]]+#.*$/, "", value)
      sub(/[[:space:]]*$/, "", value)
      if (value ~ /^"[A-Za-z_][A-Za-z0-9_]*"$/ || value ~ /^\047[A-Za-z_][A-Za-z0-9_]*\047$/)
        value=substr(value,2,length(value)-2)
      if (value !~ /^[A-Za-z_][A-Za-z0-9_]*$/ || value != expected) invalid=1
    }
    END { exit (invalid || sections != 1 || users != 1) }
  ' "$config"
}

restore_probe_database() {
  local database=$1 owner=$2 container=${3:-sub2api-postgres}
  [[ $database =~ ^sub2api_(v2|probe)_[A-Za-z0-9_]+$ && $owner =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
  docker exec -i -e DB_OWNER="$owner" "$container" /bin/sh -lc \
    'exec pg_restore --exit-on-error --no-owner --role "$DB_OWNER" -U "${POSTGRES_USER:-postgres}" -d "$1"' sh "$database"
}

capacity_probe_psql() {
  [[ $capacity_pg_container =~ ^[0-9a-f]{64}$ ]] || return 1
  docker exec -i -e 'PGOPTIONS=-c statement_timeout=30000 -c lock_timeout=10000' "$capacity_pg_container" sh -c \
    'exec psql -XwAt -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d "$1"' sh "$1"
}

capacity_probe_identity() {
  [[ $probe_db =~ ^sub2api_v2_[0-9a-f]{24}$ && $database_owner =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
  capacity_probe_psql "$probe_db" <<SQL
SELECT oid FROM pg_database WHERE datname = current_database()
  AND datname = '$probe_db' AND pg_get_userbyid(datdba) = '$database_owner'
  AND NOT datistemplate AND NOT pg_is_in_recovery();
SQL
}

drop_capacity_probe_database() {
  local oid=$1 absent
  [[ $probe_db =~ ^sub2api_v2_[0-9a-f]{24}$ && $oid =~ ^[1-9][0-9]{0,9}$ &&
    $database_owner =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
  # DROP's own database lock refuses late connections. Never terminate an
  # unrelated backend or act on a name that no longer matches the owned OID.
  absent=$(capacity_probe_psql postgres <<SQL
SELECT format('DROP DATABASE %I', datname) FROM pg_database
  WHERE datname = '$probe_db' AND oid = $oid AND pg_get_userbyid(datdba) = '$database_owner'
    AND NOT datistemplate AND NOT pg_is_in_recovery()
    AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE datid = $oid)
    AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database = '$probe_db')
\gexec
SELECT NOT EXISTS (SELECT FROM pg_database WHERE datname = '$probe_db' OR oid = $oid);
SQL
  ) || return 1
  [[ ${absent##*$'\n'} == t ]]
}

# All images and commands consume the same temporary DB/Redis authority.
# VM credentials are never copied into manifests, logs or production assets.
prepare_probe_connection() {
  local relative=.agents/skills/sub2api-production-deploy/scripts/release/vm-probe-config.py
  local helper="$source_dir/$relative" expected actual pg_image identity
  expected=$(jq -er --arg key "$relative" '.release_asset_sha256[$key]' "$manifest") || return 1
  [[ $expected =~ ^[0-9a-f]{64}$ && -f $helper && ! -L $helper ]] || return 1
  actual=$(sha256sum "$helper" | awk '{print $1}') || return 1
  [[ $actual == "$expected" ]] || return 1
  (umask 077; set -o noclobber; docker inspect -f '{{json .Config.Env}}' sub2api-dev | \
    jq -c '[.[] | select(test("^(DATABASE_(HOST|PORT|USER|PASSWORD|DBNAME|SSLMODE)|CONFIG_FILE|DATA_DIR)="))]' \
      > "$state_dir/probe-vm-environment.json") || return 1
  python3 "$helper" --vm-config "$data_dir/config.yaml" --probe-config "$probe_dir/config.yaml" \
    --database "$probe_db" --output "$state_dir/probe-connection" \
    --environment-file "$state_dir/probe-vm-environment.json" || return 1
  rm -f -- "$state_dir/probe-vm-environment.json" || return 1
  probe_connection_env="$state_dir/probe-connection/connection.env"
  IFS= read -r probe_role < "$state_dir/probe-connection/role" || return 1
  [[ $probe_role =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
  assert_probe_database_user "$probe_dir/config.yaml" "$probe_role" || return 1
  pg_image=$(docker inspect -f '{{.Image}}' sub2api-postgres) || return 1
  [[ $pg_image =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  identity=$(docker run --rm --pull never --tmpfs /var/lib/postgresql:rw,nosuid --network "$probe_network" \
    --env-file "$state_dir/probe-connection/postgres.env" --entrypoint psql "$pg_image" \
    -X -w -A -t -F '|' -v ON_ERROR_STOP=1 -c 'SELECT current_user,current_database()') || return 1
  [[ $identity == "$probe_role|sub2api_dev" ]] || return 1
}

wait_for_redis_ready() {
  local container=$1 max_seconds=${2:-180} diagnostics_path=${3:-}
  local state loading ping
  for _ in $(seq 1 "$max_seconds"); do
    state=$(docker inspect -f '{{.State.Status}}' "$container" 2>/dev/null) || return $?
    if [[ "$state" != running ]]; then
      [[ -z "$diagnostics_path" ]] || write_redis_probe_diagnostics "$container" "$diagnostics_path" container_not_running "$max_seconds"
      return 1
    fi
    ping=$(docker exec "$container" redis-cli PING 2>/dev/null | tr -d '\r') || ping=
    [[ "$ping" == PONG ]] && return 0
    if [[ "$ping" == NOAUTH* || "$ping" == ERR* ]]; then
      [[ -z "$diagnostics_path" ]] || write_redis_probe_diagnostics "$container" "$diagnostics_path" redis_command_rejected "$max_seconds"
      return 1
    fi
    loading=$(docker exec "$container" redis-cli INFO persistence 2>/dev/null | sed -n 's/^loading:\([01]\)\r*$/\1/p') || loading=
    if [[ -n "$loading" && "$loading" != 0 && "$loading" != 1 ]]; then
      [[ -z "$diagnostics_path" ]] || write_redis_probe_diagnostics "$container" "$diagnostics_path" redis_loading_state_invalid "$max_seconds"
      return 1
    fi
    sleep 1
  done
  [[ -z "$diagnostics_path" ]] || write_redis_probe_diagnostics "$container" "$diagnostics_path" startup_timeout "$max_seconds"
  return 1
}

write_redis_probe_diagnostics() {
  local container=$1 path=$2 reason=$3 wait_seconds=$4
  local state=absent exit_code=unknown oom_killed=unknown health=none restart_count=unknown
  local ping_result=unavailable loading=unknown log_bytes=0 log_error_lines=0 log_loading_lines=0
  local log_file=
  state=$(docker inspect -f '{{.State.Status}}' "$container" 2>/dev/null || true)
  [[ -n "$state" ]] || state=absent
  exit_code=$(docker inspect -f '{{.State.ExitCode}}' "$container" 2>/dev/null || true)
  [[ -n "$exit_code" ]] || exit_code=unknown
  oom_killed=$(docker inspect -f '{{.State.OOMKilled}}' "$container" 2>/dev/null || true)
  [[ -n "$oom_killed" ]] || oom_killed=unknown
  health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container" 2>/dev/null || true)
  [[ -n "$health" ]] || health=unknown
  restart_count=$(docker inspect -f '{{.RestartCount}}' "$container" 2>/dev/null || true)
  [[ -n "$restart_count" ]] || restart_count=unknown
  ping_result=$(docker exec "$container" redis-cli PING 2>/dev/null | tr -d '\r\n' | cut -c1-80 || true)
  [[ -n "$ping_result" ]] || ping_result=unavailable
  loading=$(docker exec "$container" redis-cli INFO persistence 2>/dev/null | sed -n 's/^loading:\([01]\)\r*$/\1/p' | head -n1 || true)
  [[ -n "$loading" ]] || loading=unknown
  log_file=$(mktemp 2>/dev/null || true)
  if [[ -n "$log_file" ]]; then
    docker logs --tail 200 "$container" >"$log_file" 2>&1 || true
    log_bytes=$(wc -c <"$log_file" | tr -d '[:space:]')
    log_error_lines=$(grep -Eic 'error|fatal|panic|permission denied|unknown option|invalid' "$log_file" || true)
    log_loading_lines=$(grep -Eic 'loading|rdb|aof' "$log_file" || true)
    rm -f -- "$log_file"
  fi
  {
    printf 'reason=%s\n' "$reason"
    printf 'wait_seconds=%s\n' "$wait_seconds"
    printf 'container_status=%s\n' "$state"
    printf 'exit_code=%s\n' "$exit_code"
    printf 'oom_killed=%s\n' "$oom_killed"
    printf 'health_status=%s\n' "$health"
    printf 'restart_count=%s\n' "$restart_count"
    printf 'redis_ping=%s\n' "$ping_result"
    printf 'redis_loading=%s\n' "$loading"
    printf 'log_bytes=%s\n' "$log_bytes"
    printf 'log_error_lines=%s\n' "$log_error_lines"
    printf 'log_loading_lines=%s\n' "$log_loading_lines"
  } >"$path.tmp"
  chmod 600 "$path.tmp"
  mv -T -- "$path.tmp" "$path"
  chmod 400 "$path"
}

manifest=${1:?manifest path is required}
output_dir=${2:?output directory is required}
production_snapshot=${3:-}
pre_gate_descriptor=${4:-}
space_cleaner=${5:-}
prebuild_cleanup_applied=${6:-false}
reuse_image=${7:-}
reuse_sha=${8:-}
reuse_archive="${manifest%/*}/reissue.tar.gz"
source_dir=/opt/sub2api-src
deploy_dir=/opt/sub2api-deploy
data_dir="$deploy_dir/data-dev"
state_root="$deploy_dir/release-gates"
{
  required_query_1=$(id -u)
  [[ ${required_query_1} == 0 ]]
}
unit_lock=/usr/local/libexec/.sub2api-release-unit.lock
{
  required_query_2=$(stat -c '%U:%G:%a:%h' "$unit_lock")
  [[ -f $unit_lock && ! -L $unit_lock && ${required_query_2} == root:root:600:1 ]]
}
exec 8<>"$unit_lock"
{
  required_query_3=$(stat -Lc '%U:%G:%a:%h' /proc/self/fd/8)
  [[ ${required_query_3} == root:root:600:1 ]]
}
flock -s 8
[[ -f $manifest && ! -L $manifest ]]
commit=$(jq -er '.commit_sha' "$manifest")
release_id=$(jq -er '.release_id' "$manifest")
version=$(jq -er '.version' "$manifest")
tag="sub2api:baiyu-$version-$commit"
test_tag="sub2api:vm-test-$commit"
[[ $commit =~ ^[0-9a-f]{40}$ ]]
profile=$(jq -er '.profile' "$manifest")
manifest_schema=$(jq -er '.schema' "$manifest")
billing_selected=$(jq -r 'has("billing_database_baseline_sha256")' "$manifest")
[[ $billing_selected == true || $billing_selected == false ]]
if [[ $billing_selected == true ]]; then
  jq -e '
    .schema == 2 and .profile == "298" and .deployment_mode == "downtime" and .launch_mode == "worker" and
    (has("online_migration") | not) and .new_migrations == [] and
    (.billing_database_baseline_sha256 | type == "string" and test("\\A[a-f0-9]{64}\\z")) and
    (.recovery_gate.base_commit | type == "string" and test("\\A[a-f0-9]{40}\\z")) and
    .recovery_gate.target_commit == .commit_sha and .recovery_gate.base_commit != .commit_sha
  ' "$manifest" >/dev/null
  billing_source=$(jq -er '.recovery_gate.base_commit' "$manifest")
fi
if [[ -n $reuse_image || -n $reuse_sha || -e $reuse_archive || -L $reuse_archive ]]; then
  [[ $manifest_schema == 2 && $profile =~ ^[1-9][0-9]{2,8}$ && $profile -ge 297 &&
     $reuse_image =~ ^sha256:[0-9a-f]{64}$ && $reuse_sha =~ ^[0-9a-f]{64}$ &&
     -f $reuse_archive && ! -L $reuse_archive && $(stat -c '%u:%a:%h' "$reuse_archive") == 0:400:1 ]]
  jq -e '.deployment_mode == "blue-green" and (.online_migration.steps | length > 0)' "$manifest" >/dev/null
fi
if [[ "$manifest_schema" == 2 ]]; then
  configured_profile=false
  if [[ "$profile" =~ ^[1-9][0-9]{2,8}$ ]] && (( profile > 286 )); then
    configured_profile=true
    [[ "$release_id" =~ ^[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
  else
    [[ "$profile" == 286 ]]
    [[ "$release_id" =~ ^286-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
  fi
  [[ "$release_id" == "$profile-${commit:0:12}-"* ]]
  {
    required_query_4=$(jq -er '.release_asset_layout' "$manifest") || exit $?
    [[ ${required_query_4} == skill-v1 ]]
  }
  {
    required_query_5=$(jq -er '.vm_identity' "$manifest") || exit $?
    [[ ${required_query_5} == sub2api-dev ]]
  }
  {
    required_query_6=$(jq -er '.origin' "$manifest") || exit $?
    [[ ${required_query_6} == https://github.com/baiyucraft/sub2api.git ]]
  }
  {
    required_query_7=$(jq -er '.migration_catalog | type' "$manifest") || exit $?
    [[ ${required_query_7} == array ]]
  }
  {
    required_query_8=$(jq -er '.catalog_sha256' "$manifest") || exit $?
    [[ ${required_query_8} =~ ^[0-9a-f]{64}$ ]]
  }
  {
    required_query_9=$(jq -er '.checksum_policy_sha256' "$manifest") || exit $?
    [[ ${required_query_9} =~ ^[0-9a-f]{64}$ ]]
  }
  if [[ "$profile" == 254 ]]; then
    [[ "$version" == 0.2.7-baiyu ]]
    {
      required_query_10=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_10} == 253 ]]
    }
    jq -e '.new_migrations == ["278_fork_group_ttft_guard_policies.sql", "279_proxy_ip_groups.sql", "280_plugin_runtime_state.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 255 ]]; then
    [[ "$version" == 0.2.8-baiyu ]]
    {
      required_query_11=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_11} == 254 ]]
    }
    jq -e '.new_migrations == ["281_content_moderation_engine_meta.sql", "282_channel_reasoning_effort_multipliers.sql", "283_affiliate_ledger_operation_id.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 256 ]]; then
    [[ "$version" == 0.2.9-baiyu ]]
    {
      required_query_12=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_12} == 255 ]]
    }
    jq -e '.new_migrations == []' "$manifest" >/dev/null
  elif [[ "$profile" == 257 ]]; then
    [[ "$version" == 0.2.9-baiyu ]]
    {
      required_query_13=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_13} == 256 ]]
    }
    jq -e '.new_migrations == ["284_unified_proxy_bindings.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 258 ]]; then
    [[ "$version" == 0.2.10-baiyu ]]
    {
      required_query_14=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_14} == 257 ]]
    }
    jq -e '.new_migrations == []' "$manifest" >/dev/null
  elif [[ "$profile" == 259 ]]; then
    [[ "$version" == 0.2.11-baiyu ]]
    {
      required_query_15=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_15} == 258 ]]
    }
    jq -e '.new_migrations == []' "$manifest" >/dev/null
  elif [[ "$profile" == 260 ]]; then
    [[ "$version" == 0.2.11-baiyu ]]
    {
      required_query_16=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_16} == 259 ]]
    }
    jq -e '.new_migrations == ["285_upstream_null_rate_lifecycle.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 261 ]]; then
    [[ "$version" == 0.2.13-baiyu ]]
    {
      required_query_17=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_17} == 260 ]]
    }
    jq -e '.new_migrations == ["286_add_payment_order_bonus_amount.sql", "287_add_typesafe_platform.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 262 ]]; then
    [[ "$version" == 0.2.13-baiyu ]]
    {
      required_query_18=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_18} == 261 ]]
    }
    jq -e '.new_migrations == ["288_upstream_confidence_distribution.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 263 ]]; then
    [[ "$version" == 0.2.14-baiyu ]]
    {
      required_query_19=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_19} == 262 ]]
    }
    jq -e '.new_migrations == []' "$manifest" >/dev/null
  elif [[ "$profile" == 264 ]]; then
    [[ "$version" == 0.2.14-baiyu ]]
    {
      required_query_20=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_20} == 263 ]]
    }
    jq -e '.new_migrations == ["289_activity_reward_costs.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 265 ]]; then
    [[ "$version" == 0.2.15-baiyu ]]
    {
      required_query_21=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_21} == 264 ]]
    }
    jq -e '.new_migrations == ["290_drop_platform_check_constraints.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 266 ]]; then
    [[ "$version" == 0.2.15-baiyu ]]
    {
      required_query_22=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_22} == 265 ]]
    }
    jq -e '.new_migrations == ["291_user_invoice_annotations.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 267 ]]; then
    [[ "$version" == 0.2.16-baiyu ]]
    {
      required_query_23=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_23} == 266 ]]
    }
    jq -e '.new_migrations == ["292_group_i18n.sql", "293_gemini_cached_contents.sql", "294_gemini_cached_contents_channel_usage.sql", "295_gemini_cached_contents_mutation_lease.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 268 ]]; then
    [[ "$version" == 0.2.16-baiyu ]]
    {
      required_query_24=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_24} == 267 ]]
    }
    jq -e '.new_migrations == ["296_upstream_cache_guard.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 269 ]]; then
    [[ "$version" == 0.2.16-baiyu ]]
    {
      required_query_25=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_25} == 268 ]]
    }
    jq -e '.new_migrations == ["297_upstream_cache_guard_account_scope.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 270 ]]; then
    [[ "$version" == 0.2.16-baiyu ]]
    {
      required_query_26=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_26} == 269 ]]
    }
    jq -e '.new_migrations == ["298_group_scheduling_protection_policies.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 271 ]]; then
    [[ "$version" == 0.2.16-baiyu ]]
    {
      required_query_27=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_27} == 270 ]]
    }
    jq -e '.new_migrations == ["299_upstream_cache_guard_revisions.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 272 ]]; then
    [[ "$version" == 0.2.17-baiyu ]]
    {
      required_query_28=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_28} == 271 ]]
    }
    jq -e '.new_migrations == []' "$manifest" >/dev/null
  elif [[ "$profile" == 273 ]]; then
    [[ "$version" == 0.2.17-baiyu ]]
    {
      required_query_29=$(jq -er '.parent_profile' "$manifest") || exit $?
      [[ ${required_query_29} == 272 ]]
    }
    jq -e '.new_migrations == ["300_upstream_health_history_index.sql"]' "$manifest" >/dev/null
  elif [[ "$profile" == 274 ]]; then
    [[ "$version" == 0.2.17-baiyu ]]
    required_parent_274=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_274 == 273 ]]
    jq -e '.new_migrations == ["301_upstream_cache_guard_admissions.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 275 ]]; then
    [[ "$version" == 0.2.18-baiyu ]]
    required_parent_275=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_275 == 274 ]]
    jq -e '.new_migrations == ["302_enable_gemini_image_generation_groups.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 276 ]]; then
    [[ "$version" == 0.2.18-baiyu ]]
    required_parent_276=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_276 == 275 ]]
    jq -e '.new_migrations == ["303_group_strip_optional_image_tools.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 277 ]]; then
    [[ "$version" == 0.2.19-baiyu ]]
    required_parent_277=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_277 == 276 ]]
    jq -e '.new_migrations == ["304_upstream_confidence_fingerprint.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 278 ]]; then
    [[ "$version" == 0.2.20-baiyu ]]
    required_parent_278=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_278 == 277 ]]
    jq -e '.new_migrations == [] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 279 ]]; then
    [[ "$version" == 0.2.21-baiyu ]]
    required_parent_279=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_279 == 278 ]]
    jq -e '.new_migrations == [] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 280 ]]; then
    [[ "$version" == 0.2.22-baiyu ]]
    required_parent_280=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_280 == 279 ]]
    jq -e '.new_migrations == [] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 281 ]]; then
    [[ "$version" == 0.2.19-baiyu ]]
    required_parent_281=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_281 == 280 ]]
    jq -e '.new_migrations == ["305_scoped_admin_api_keys.sql", "306_group_image_count_billing.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 282 ]]; then
    [[ "$version" == 0.2.19-baiyu ]]
    required_parent_282=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_282 == 281 ]]
    jq -e '.new_migrations == ["307_user_default_group_rate_percent.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 283 ]]; then
    [[ "$version" == 0.2.20-baiyu ]]
    required_parent_283=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_283 == 282 ]]
    jq -e '.new_migrations == ["308_mcp_oauth.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 284 ]]; then
    [[ "$version" == 0.2.21-baiyu ]]
    required_parent_284=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_284 == 283 ]]
    jq -e '.new_migrations == ["309_add_usage_logs_api_key_cost_index_notx.sql", "310_openai_cache_write_ttl.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 285 ]]; then
    [[ "$version" == 0.2.22-baiyu ]]
    required_parent_285=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_285 == 284 ]]
    jq -e '.new_migrations == ["311_group_force_openai_ultrafast.sql", "312_group_usage_rollup_nonblocking_build.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  elif [[ "$profile" == 286 ]]; then
    [[ "$version" == 0.2.23-baiyu ]]
    required_parent_286=$(jq -er '.parent_profile' "$manifest") || exit $?
    [[ $required_parent_286 == 285 ]]
    jq -e '.new_migrations == ["313_channel_pricing_ultrafast_multiplier.sql"] and .deployment_mode == "downtime"' "$manifest" >/dev/null
  else
    [[ "$configured_profile" == true ]]
  fi
  recovery_gate_mode=$(jq -er '.recovery_gate.mode' "$manifest")
  [[ "$recovery_gate_mode" == fast || "$recovery_gate_mode" == specialized || "$recovery_gate_mode" == full ]]
  bluegreen_drill=false
  if (( profile >= 297 )); then
    release_mode=$(jq -er '.deployment_mode' "$manifest")
    if [[ $release_mode == blue-green ]]; then
      [[ $recovery_gate_mode != fast ]]
      bluegreen_drill=true
    else
      [[ $release_mode == downtime ]]
      jq -e 'has("online_migration") | not' "$manifest" >/dev/null
    fi
  fi
  [[ -n "$production_snapshot" && -f "$production_snapshot" && ! -L "$production_snapshot" ]]
  [[ -n "$space_cleaner" && -f "$space_cleaner" && ! -L "$space_cleaner" && -x "$space_cleaner" ]]
  [[ "$prebuild_cleanup_applied" == true || "$prebuild_cleanup_applied" == false ]]
  recovery_path= recovery_sha= compatibility_path= compatibility_sha=
  if [[ "$recovery_gate_mode" != fast ]]; then
    [[ -n "$pre_gate_descriptor" && -f "$pre_gate_descriptor" && ! -L "$pre_gate_descriptor" ]]
    jq -e 'type == "object" and .schema == 1 and .restore_points_verified == true and (.production_recovery_path|type)=="string" and (.production_image_archive_path|type)=="string"' "$pre_gate_descriptor" >/dev/null
    recovery_path=$(jq -er '.production_recovery_path' "$pre_gate_descriptor")
    recovery_sha=$(jq -er '.production_recovery_sha256' "$pre_gate_descriptor")
    compatibility_path=$(jq -er '.production_image_archive_path' "$pre_gate_descriptor")
    compatibility_sha=$(jq -er '.production_image_archive_sha256' "$pre_gate_descriptor")
    [[ "$recovery_path" =~ ^/opt/sub2api-deploy/release-input/pre-gate\.[A-Za-z0-9]+/production-recovery\.tar$ ]]
    [[ "$compatibility_path" =~ ^/opt/sub2api-deploy/release-input/pre-gate\.[A-Za-z0-9]+/production-current-image\.tar\.gz$ ]]
    [[ "$recovery_sha" =~ ^[0-9a-f]{64}$ && "$compatibility_sha" =~ ^[0-9a-f]{64}$ ]]
    [[ -f "$recovery_path" && ! -L "$recovery_path" && -f "$compatibility_path" && ! -L "$compatibility_path" ]]
    {
      required_query_30=$(sha256sum "$recovery_path" | awk '{print $1}') || exit $?
      [[ ${required_query_30} == "$recovery_sha" ]]
    }
    {
      required_query_31=$(sha256sum "$compatibility_path" | awk '{print $1}') || exit $?
      [[ ${required_query_31} == "$compatibility_sha" ]]
    }
  fi
  # The production snapshot digest is a cross-language contract.  Keep the
  # VM validator on jq's canonical sorted-key representation so it matches
  # production_snapshot.snapshot_sha256() and remains stable after persistence.
  snapshot_digest=$(jq -cS '{current_image_id, production_current_commit_sha, schema_migrations}' "$production_snapshot" | tr -d '\n' | sha256sum | awk '{print $1}')
  {
    required_query_32=$(jq -er '.production_snapshot_sha256' "$manifest")
    [[ "$snapshot_digest" == "${required_query_32}" ]]
  }
  jq -e 'type == "object" and (.current_image_id|type)=="string" and (.production_current_commit_sha|type)=="string" and (.schema_migrations|type)=="array"' "$production_snapshot" >/dev/null
  if [[ $billing_selected == true ]]; then
    jq -e --arg source "$billing_source" '.production_current_commit_sha == $source' "$production_snapshot" >/dev/null
  fi
  {
    required_query_33=$(jq -er '.current_image_id' "$production_snapshot")
    required_query_34=$(jq -er '.production_current_image_id' "$manifest")
    [[ ${required_query_33} == "${required_query_34}" ]]
  }
  {
    required_query_35=$(jq -er '.migration_catalog | map(.filename) == (map(.filename) | sort)' "$manifest")
    [[ ${required_query_35} == true ]]
  }
  {
    required_query_36=$(jq -er '.migration_catalog | map(select((.filename|type)!="string" or (.checksum|type)!="string")) | length' "$manifest")
    [[ ${required_query_36} == 0 ]]
  }
  state_dir="$state_root/$release_id"
  [[ "$output_dir" == "$state_dir/output" ]]
  [[ ! -e "$state_dir" && ! -L "$state_dir" ]]
  install -d -m 700 "$state_root" "$state_dir" "$output_dir"
  : > "$state_dir/validator.stderr"
  chmod 600 "$state_dir/validator.stderr"
  exec 2>"$state_dir/validator.stderr"
  install -m 400 "$manifest" "$state_dir/manifest.json"
  manifest="$state_dir/manifest.json"
  printf '%s\n' preflight > "$state_dir/stage"
  old_image_id=$(jq -er '.production_current_image_id' "$manifest")
  [[ "$old_image_id" =~ ^sha256:[0-9a-f]{64}$ ]]
  tag="sub2api:baiyu-$version-$commit"
  old_image_tag="sub2api:vm-old-$release_id"
  old_image_tag_created=false
  v2_stage=preflight
  mark_v2_stage() {
    v2_stage=$1
    printf '%s\n' "$v2_stage" > "$state_dir/stage.tmp"
    chmod 600 "$state_dir/stage.tmp"
    mv -T -- "$state_dir/stage.tmp" "$state_dir/stage"
  }
  protect_old_image() {
    [[ "$old_image_tag_created" == false ]]
    existing_old_image_id=$(image_id_for_tag "$old_image_tag") || return $?
    if [[ -n "$existing_old_image_id" ]]; then
      # A detached/restarted validator may leave the release tag behind. Reuse
      # it only when it still protects the exact production image; a mismatch
      # remains fail-closed.
      [[ "$existing_old_image_id" == "$old_image_id" ]]
      old_image_tag_created=true
      return 0
    fi
    docker tag "$old_image_id" "$old_image_tag" >/dev/null
    old_image_tag_created=true
    {
      required_query_37=$(docker image inspect -f '{{.Id}}' "$old_image_tag") || return $?
      [[ ${required_query_37} == "$old_image_id" ]]
    }
  }
  assert_old_image_protected() {
    [[ "$old_image_tag_created" == true ]]
    {
      required_query_38=$(docker image inspect -f '{{.Id}}' "$old_image_tag") || return $?
      [[ ${required_query_38} == "$old_image_id" ]]
    }
  }
  cleanup_old_image_tag() {
    local remaining_old_tags remaining_tag
    [[ "$old_image_tag_created" == true ]] || return 0
    docker image rm "$old_image_tag" >/dev/null 2>&1 || return 1
    remaining_old_tags=$(docker image ls --format '{{.Repository}}:{{.Tag}}') || return 1
    while IFS= read -r remaining_tag; do
      [[ $remaining_tag != "$old_image_tag" ]] || return 1
    done <<<"$remaining_old_tags"
    old_image_tag_created=false
  }
  on_v2_failure() {
    code=$?
    failed_line=${BASH_LINENO[0]:-0}
    trap - ERR INT TERM
    printf 'vm_v2_%s\n' "$v2_stage" > "$state_dir/failure-category"
    printf '%s\n' "$failed_line" > "$state_dir/failure-line"
    printf 'status=%s stage=%s\n' "$code" "$v2_stage" > "$state_dir/failure-detail"
    if [[ $v2_stage == candidate_build || $v2_stage == build_dependencies ]]; then
      build_failure_code=${VM_BUILD_FAILURE_CODE:-build_unknown}
      [[ $build_failure_code != none ]] || build_failure_code=build_unknown
      printf '%s\n' "$build_failure_code" > "$state_dir/build-failure-code"
      chmod 400 "$state_dir/build-failure-code"
      record_vm_build_failure_details "$state_dir"
    fi
    chmod 400 "$state_dir/failure-category" "$state_dir/failure-line" "$state_dir/failure-detail"
    cleanup_old_image_tag || true
    docker image rm "${candidate_image_id:-}" >/dev/null 2>&1 || true
    exit "$code"
  }
  trap on_v2_failure ERR INT TERM
  cd "$source_dir"
  [[ -f .sub2api-deploy-worktree ]]
  source_origin=$(git remote get-url origin)
  [[ "$source_origin" == https://github.com/baiyucraft/sub2api.git ]]
  # Preserve the VM's verified Git egress environment. The remote-tracking
  # refspec is explicit and forced so a stale local origin/main cannot block
  # synchronization without changing the remote branch.
  git fetch --no-tags --depth=1 origin \
    +main:refs/remotes/origin/main >/dev/null 2>&1
  {
    required_query_39=$(git rev-parse origin/main)
    [[ ${required_query_39} == "$commit" ]]
  }
  git reset --hard "$commit" >/dev/null
  {
    required_query_40=$(git rev-parse HEAD)
    [[ ${required_query_40} == "$commit" ]]
  }
  contract_path=.release/contract.json
  contract_entry=$(git ls-tree "$commit" -- "$contract_path")
  verified_profile_contract=
  if [[ -n "$contract_entry" ]]; then
    [[ "$contract_entry" == "100644 blob "*$'\t'"$contract_path" ]]
    contract_helper_relative=.agents/skills/sub2api-production-deploy/scripts/maintenance/release/profile-contract.sh
    contract_helper="$source_dir/$contract_helper_relative"
    contract_helper_entry=$(git ls-tree "$commit" -- "$contract_helper_relative")
    [[ "$contract_helper_entry" == "100644 blob "*$'\t'"$contract_helper_relative" ]]
    [[ -f "$contract_helper" && ! -L "$contract_helper" ]]
    contract_helper_git=$(git show "$commit:$contract_helper_relative" | sha256sum)
    contract_helper_sha=$(sha256sum "$contract_helper")
    [[ "${contract_helper_git%% *}" == "${contract_helper_sha%% *}" ]]
    source "$contract_helper"
    verified_profile_contract="$state_dir/profile-contract.json"
    (umask 077; set -o noclobber; git show "$commit:$contract_path" > "$verified_profile_contract")
    chmod 400 "$verified_profile_contract"
    if [[ "$configured_profile" == true ]]; then
      validate_release_profile_contract "$manifest" "$verified_profile_contract" "$profile"
      if [[ $billing_selected == true ]]; then
        # The normal candidate fetch is shallow. Only obtain the exact old
        # commit when the VM does not already hold that object.
        if ! git cat-file -e "$billing_source^{commit}" 2>/dev/null; then
          git fetch --no-tags --depth=1 origin "$billing_source" >/dev/null 2>&1
        fi
        billing_entry=$(git ls-tree "$billing_source" -- "$contract_path")
        [[ "$billing_entry" == "100644 blob "*$'\t'"$contract_path" ]]
        git show "$billing_source:$contract_path" | jq -es --slurpfile target "$verified_profile_contract" '
          length == 1 and .[0].schema == 1 and .[0].profiles[-1].profile == "296" and
          .[0].profiles == $target[0].profiles[:-2]
        ' >/dev/null
      fi
    else
      validate_release_profile_contract_file "$verified_profile_contract"
      jq -e '.profiles == []' "$verified_profile_contract" >/dev/null
    fi
  else
    [[ "$configured_profile" == false ]]
  fi
  # The manifest catalog is derived from Git blobs. Rehydrate migrations from
  # the same commit so a stale CRLF working tree cannot change embedded checksums.
  git clean -fdx -- backend/migrations >/dev/null
  git archive --format=tar "$commit" -- backend/migrations | tar -xf - -C "$source_dir"
  jq -r '.release_asset_sha256 | to_entries[] | [.key,.value] | @tsv' "$manifest" > "$state_dir/release-assets-inventory.tsv"
  while IFS=$'\t' read -r relative expected; do
    [[ -f "$source_dir/$relative" && ! -L "$source_dir/$relative" ]]
    {
      required_query_41=$(sha256sum "$source_dir/$relative" | awk '{print $1}') || exit $?
      [[ ${required_query_41} == "$expected" ]]
    }
  done < "$state_dir/release-assets-inventory.tsv"
  if [[ "$recovery_gate_mode" != fast ]]; then
    loaded_old_image=$(gzip -dc "$compatibility_path" | docker load | sed -n 's/^Loaded image ID: //p' | tail -n1)
    [[ -z "$loaded_old_image" || "$loaded_old_image" == "$old_image_id" ]]
    {
      required_query_42=$(docker image inspect -f '{{.Id}}' "$old_image_id") || exit $?
      [[ ${required_query_42} == "$old_image_id" ]]
    }
    protect_old_image
    assert_old_image_protected
    rm -f -- "$compatibility_path"
  fi
  mark_v2_stage build_dependencies
  load_vm_build_helper
  install -d -m 700 "$state_dir/build-dependencies"
  prepare_vm_build_proof "$state_dir/build-dependencies"
  mark_v2_stage candidate_build
  build_log="$state_dir/build.log"
  if [[ -n $reuse_image ]]; then
    [[ $(sha256sum "$reuse_archive" | awk '{print $1}') == "$reuse_sha" ]]
    loaded_candidate=$(gzip -dc "$reuse_archive" | docker load)
    [[ $loaded_candidate == "Loaded image ID: $reuse_image" ]]
    docker tag "$reuse_image" "$tag"
  else
    required_query_43=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    vm_build_candidate "$build_log" \
      --build-arg COMMIT="$commit" --build-arg VERSION="$version" \
      --build-arg DATE="${required_query_43}" -t "$tag" .
  fi
  candidate_image_id=$(docker image inspect -f '{{.Id}}' "$tag")
  [[ -z $reuse_image || $candidate_image_id == "$reuse_image" ]]
  candidate_image_size=$(docker image inspect -f '{{.Size}}' "$tag")
  [[ "$candidate_image_id" =~ ^sha256:[0-9a-f]{64}$ && "$candidate_image_size" =~ ^[0-9]+$ ]]
  candidate_version=$(docker run --rm --entrypoint /app/sub2api "$candidate_image_id" --version 2>&1)
  printf '%s\n' "$candidate_version" > "$state_dir/candidate-version.log"
  chmod 600 "$state_dir/candidate-version.log"
  candidate_commit_match=false
  candidate_version_match=false
  [[ "$candidate_version" == *"commit: $commit"* ]] && candidate_commit_match=true
  [[ "$candidate_version" == *"Sub2API $version"* ]] && candidate_version_match=true
  printf 'candidate_commit_match=%s\n' "$candidate_commit_match" > "$state_dir/candidate-identity"
  printf 'candidate_version_match=%s\n' "$candidate_version_match" >> "$state_dir/candidate-identity"
  chmod 400 "$state_dir/candidate-identity"
  [[ "$candidate_commit_match" == true && "$candidate_version_match" == true ]]
  mark_v2_stage candidate_cli
  candidate_help=$(docker run --rm --entrypoint /app/sub2api "$candidate_image_id" -h 2>&1)
  printf '%s\n' "$candidate_help" > "$state_dir/candidate-help.log"
  chmod 600 "$state_dir/candidate-help.log"
  candidate_cli_match=false
  [[ "$candidate_help" == *"-migration-plan-json"* && "$candidate_help" == *"-migration-plan-snapshot-json"* ]] && candidate_cli_match=true
  printf 'candidate_cli_match=%s\n' "$candidate_cli_match" > "$state_dir/candidate-cli-contract"
  chmod 400 "$state_dir/candidate-cli-contract"
  [[ "$candidate_cli_match" == true ]]
  mark_v2_stage post_build_space
  post_build_space_dry_run="$state_dir/post-build-space-dry-run"
  "$space_cleaner" dry-run "$commit" > "$post_build_space_dry_run"
  chmod 400 "$post_build_space_dry_run"
  post_build_space_status=$(sed -n 's/^space_status=//p' "$post_build_space_dry_run")
  [[ "$post_build_space_status" == sufficient || "$post_build_space_status" == insufficient ]]
  if [[ "$post_build_space_status" == insufficient ]]; then
    [[ "$prebuild_cleanup_applied" == false ]]
    post_build_space_apply="$state_dir/post-build-space-apply"
    "$space_cleaner" apply "$commit" > "$post_build_space_apply"
    chmod 400 "$post_build_space_apply"
    post_build_space_verified="$state_dir/post-build-space-verified"
    "$space_cleaner" dry-run "$commit" > "$post_build_space_verified"
    chmod 400 "$post_build_space_verified"
    {
      required_query_44=$(sed -n 's/^space_status=//p' "$post_build_space_verified") || exit $?
      [[ ${required_query_44} == sufficient ]]
    }
  fi
  probe_suffix=$(printf '%s' "$release_id" | sha256sum | awk '{print $1}')
  probe_db="sub2api_v2_${probe_suffix:0:24}"
  probe_dir="$state_dir/probe-data"
  probe_network="sub2api-v2-net-${probe_suffix:0:12}"
  probe_redis="sub2api-v2-redis-${probe_suffix:0:12}"
  probe_app="sub2api-v2-app-${probe_suffix:0:12}"
  old_probe_app="sub2api-v2-old-${probe_suffix:0:12}"
  recovery_dir="$state_dir/production-recovery"
  probe_redis_data="$state_dir/probe-redis-data"
  probe_database_created=false
  probe_network_created=false
  probe_postgres_connected=false
  probe_redis_created=false
  probe_app_created=false
  old_probe_app_created=false
  probe_redis_id=
  probe_app_id=
  old_probe_app_id=
  migration_capacity_pid=
  migration_capacity_evidence=/dev/null
  capacity_pg_container=
  probe_database_oid=
  probe_database_identity_required=false
  growth_probe_started=false
  record_capacity_disposition() {
    (umask 077; set -o noclobber; printf '%s\n' "$1" > "$state_dir/migration-capacity-disposition")
  }
  cleanup_v2() {
    if [[ -n ${migration_capacity_pid:-} ]]; then
      kill "$migration_capacity_pid" 2>/dev/null || true
      wait "$migration_capacity_pid" 2>/dev/null || true
    fi
    if [[ $probe_app_created == true ]]; then docker rm -f -v "$probe_app_id" >/dev/null 2>&1 || true; fi
    if [[ $old_probe_app_created == true ]]; then docker rm -f -v "$old_probe_app_id" >/dev/null 2>&1 || true; fi
    if [[ $probe_redis_created == true ]]; then docker rm -f -v "$probe_redis_id" >/dev/null 2>&1 || true; fi
    if [[ $probe_postgres_connected == true ]]; then docker network disconnect "$probe_network" sub2api-postgres >/dev/null 2>&1 || true; fi
    if [[ $probe_network_created == true ]]; then docker network rm "$probe_network" >/dev/null 2>&1 || true; fi
    if [[ $probe_database_created == true ]]; then
      if [[ ${probe_database_identity_required:-false} == true ]]; then
        if ! drop_capacity_probe_database "$probe_database_oid"; then
          printf 'Manual cleanup required for capacity probe %s (OID %s)\n' "$probe_db" "$probe_database_oid" >&2
        fi
      else
        docker exec sub2api-postgres sh -lc "dropdb --if-exists -U \"\${POSTGRES_USER:-postgres}\" $probe_db" >/dev/null 2>&1 || true
      fi
    fi
    rm -rf "$probe_dir" "$recovery_dir" "$probe_redis_data" "$state_dir/probe-connection" "$state_dir/probe-vm-environment.json"
    if [[ ${bluegreen_drill:-false} == true ]]; then rm -rf "$state_dir/probe-online"; fi
  }
  trap cleanup_v2 EXIT
  if [[ "$recovery_gate_mode" == fast ]]; then
    mark_v2_stage fast_probe
  else
    mark_v2_stage restore_probe
    install -d -m 700 "$recovery_dir"
    tar -C "$recovery_dir" -xf "$recovery_path"
    (cd "$recovery_dir" && sha256sum -c SHA256SUMS >/dev/null)
    [[ -s "$recovery_dir/database/sub2api.dump" && -s "$recovery_dir/redis/dump.rdb" ]]
    {
      required_query_45=$(sed -n 's/^current_image_id=//p' "$recovery_dir/manifest") || exit $?
      [[ ${required_query_45} == "$old_image_id" ]]
    }
    rm -f -- "$recovery_path"
  fi
  install -d -m 700 "$probe_dir"
  if [[ "$recovery_gate_mode" == fast ]]; then
    cp -a "$data_dir/." "$probe_dir/"
  else
    cp -a "$recovery_dir/config/data/." "$probe_dir/"
  fi
  mark_v2_stage probe_config_identity
  docker network create "$probe_network" >/dev/null
  probe_network_created=true
  docker network connect --alias sub2api-postgres "$probe_network" sub2api-postgres
  probe_postgres_connected=true
  prepare_probe_connection
  database_owner=$probe_role
  if [[ $recovery_gate_mode == fast ]]; then mark_v2_stage fast_probe; else mark_v2_stage restore_probe; fi
  if [[ ${profile:-} == 301 && $recovery_gate_mode == full && $release_mode == downtime ]]; then
    capacity_pg_container=$(docker inspect -f '{{.Id}}' sub2api-postgres) || capacity_pg_container=
    [[ $capacity_pg_container =~ ^[0-9a-f]{64}$ ]] || capacity_pg_container=
  fi
  docker exec sub2api-postgres sh -lc "createdb -U \"\${POSTGRES_USER:-postgres}\" -O \"$database_owner\" $probe_db"
  probe_database_created=true
  if [[ -n ${capacity_pg_container:-} && $(docker inspect -f '{{.Id}}' sub2api-postgres) == "$capacity_pg_container" ]]; then
    probe_database_oid=$(capacity_probe_identity) || probe_database_oid=
  fi
  # GRANT cannot authorize ALTER TABLE or CREATE OR REPLACE FUNCTION. Restore
  # every object under the application role in this disposable database only.
  if [[ "$recovery_gate_mode" == fast ]]; then
    docker exec sub2api-postgres sh -lc 'pg_dump -Fc -Z 1 -U "${POSTGRES_USER:-postgres}" -d sub2api_dev' | \
      restore_probe_database "$probe_db" "$database_owner"
  else
    restore_probe_database "$probe_db" "$database_owner" < "$recovery_dir/database/sub2api.dump"
  fi
  [[ -f "$probe_dir/config.yaml" && ! -L "$probe_dir/config.yaml" ]]
  redis_image=$(docker inspect -f '{{.Config.Image}}' sub2api-redis)
  redis_volume_args=(--tmpfs /data:rw,nosuid)
  redis_probe_diagnostics="$state_dir/redis-probe-diagnostics"
  redis_wait_seconds=180
  if [[ "$recovery_gate_mode" != fast ]]; then
    install -d -m 700 "$probe_redis_data"
    install -m 600 "$recovery_dir/redis/dump.rdb" "$probe_redis_data/dump.rdb"
    if ! docker run --rm --entrypoint redis-check-rdb -v "$probe_redis_data/dump.rdb:/tmp/probe.rdb:ro" "$redis_image" /tmp/probe.rdb >/dev/null 2>&1; then
      write_redis_probe_diagnostics "$probe_redis" "$redis_probe_diagnostics" rdb_validation_failed "$redis_wait_seconds"
      exit 1
    fi
    redis_uid=$(docker run --rm --entrypoint sh "$redis_image" -lc 'id -u redis 2>/dev/null || id -u' | tr -d '\r')
    redis_gid=$(docker run --rm --entrypoint sh "$redis_image" -lc 'id -g redis 2>/dev/null || id -g' | tr -d '\r')
    [[ "$redis_uid" =~ ^[0-9]+$ && "$redis_gid" =~ ^[0-9]+$ ]]
    chown -R "$redis_uid:$redis_gid" "$probe_redis_data"
    redis_volume_args=(-v "$probe_redis_data:/data")
    redis_rdb_bytes=$(stat -c '%s' "$probe_redis_data/dump.rdb")
    [[ "$redis_rdb_bytes" =~ ^[0-9]+$ ]]
    redis_wait_seconds=$((180 + (redis_rdb_bytes / 10485760) * 60))
    (( redis_wait_seconds > 600 )) && redis_wait_seconds=600
  fi
  probe_redis_id=$(docker create --name "$probe_redis" --network "$probe_network" --network-alias probe-redis "${redis_volume_args[@]}" "$redis_image" redis-server --save '' --appendonly no)
  [[ $probe_redis_id =~ ^[0-9a-f]{64}$ ]]
  probe_redis_created=true
  docker start "$probe_redis_id" >/dev/null
  wait_for_redis_ready "$probe_redis" "$redis_wait_seconds" "$redis_probe_diagnostics"
  if [[ "$recovery_gate_mode" != fast ]]; then
    redis_backup_keys=$(sed -n 's/^redis_keys=//p' "$recovery_dir/manifest")
    redis_backup_expires=$(sed -n 's/^redis_expires=//p' "$recovery_dir/manifest")
    redis_already_expired=$(sed -n 's/^redis_already_expired=//p' "$recovery_dir/manifest")
    redis_restored_keys=$(docker exec "$probe_redis" redis-cli DBSIZE | tr -d '\r')
    redis_keyspace=$(docker exec "$probe_redis" redis-cli INFO keyspace | tr -d '\r')
    redis_restored_expires=$(printf '%s\n' "$redis_keyspace" | sed -n 's/^db[0-9]*:keys=[0-9]*,expires=\([0-9]*\).*/\1/p' | awk '{sum += $1} END {print sum + 0}')
    [[ $redis_backup_keys =~ ^[0-9]+$ && $redis_backup_expires =~ ^[0-9]+$ && $redis_already_expired =~ ^[0-9]+$ ]]
    [[ $redis_restored_keys =~ ^[0-9]+$ && $redis_restored_expires =~ ^[0-9]+$ ]]
    [[ $redis_already_expired -le $redis_backup_expires && $redis_backup_expires -le $redis_backup_keys ]]
    [[ $redis_backup_keys -ge $redis_restored_keys && $redis_backup_expires -ge $redis_restored_expires ]]
    redis_backup_persistent=$((redis_backup_keys - redis_backup_expires))
    redis_restored_persistent=$((redis_restored_keys - redis_restored_expires))
    [[ $redis_restored_persistent -ge $redis_backup_persistent ]]
  fi
  # The candidate entrypoint drops to uid 1000. Keep the root-only source
  # untouched and expose a read-only copy with no write bits to the container.
  plan_snapshot="$state_dir/production-snapshot.json"
  install -o 0 -g 0 -m 444 "$production_snapshot" "$plan_snapshot"
  {
    required_query_46=$(stat -c '%u:%g:%a:%h' "$plan_snapshot")
    [[ -f "$plan_snapshot" && ! -L "$plan_snapshot" && ${required_query_46} == 0:0:444:1 ]]
  }
  mark_v2_stage migration_plan_before
  if plan_before=$(docker run --rm --network none --env-file "$probe_connection_env" -v "$plan_snapshot:/input/production-snapshot.json:ro" "$candidate_image_id" /app/sub2api --migration-plan-snapshot-json /input/production-snapshot.json 2>"$state_dir/plan-before.log"); then
    plan_before_exit=0
  else
    plan_before_exit=$?
  fi
  printf '%s' "$plan_before" > "$state_dir/plan-before.json"
  printf '%s\n' "$plan_before_exit" > "$state_dir/plan-before.exit"
  chmod 400 "$state_dir/plan-before.json" "$state_dir/plan-before.exit"
  [[ "$plan_before_exit" == 0 && -n "$plan_before" ]]
  printf '%s' "$plan_before" | jq -e 'type == "object" and (.pending|type)=="array" and (.conflicts|type)=="array" and (.conflicts|length)==0 and (.unknown|type)=="array" and (.unknown|length)==0 and .existing_checksums_verified==true' >/dev/null
  {
    required_query_47=$(printf '%s' "$plan_before" | jq -r '.catalog_sha256')
    required_query_48=$(jq -r '.catalog_sha256' "$manifest")
    [[ ${required_query_47} == ${required_query_48} ]]
  }
  {
    required_query_49=$(printf '%s' "$plan_before" | jq -r '.checksum_policy_sha256')
    required_query_50=$(jq -r '.checksum_policy_sha256' "$manifest")
    [[ ${required_query_49} == ${required_query_50} ]]
  }
  if actual_plan=$(docker run --rm --network="$probe_network" --env-file "$probe_connection_env" -v "$probe_dir:/app/data" "$candidate_image_id" /app/sub2api --migration-plan-json 2>"$state_dir/plan-actual.log"); then
    actual_plan_exit=0
  else
    actual_plan_exit=$?
  fi
  printf '%s' "$actual_plan" > "$state_dir/plan-actual.json"
  printf '%s\n' "$actual_plan_exit" > "$state_dir/plan-actual.exit"
  chmod 400 "$state_dir/plan-actual.json" "$state_dir/plan-actual.exit"
  [[ "$actual_plan_exit" == 0 ]]
  printf '%s' "$actual_plan" | jq -e 'type == "object" and (.pending|type)=="array" and (.conflicts|type)=="array" and (.conflicts|length)==0 and (.unknown|type)=="array" and (.unknown|length)==0 and .existing_checksums_verified==true' >/dev/null
  plan_before_pending=$(printf '%s' "$plan_before" | jq -c '.pending | map({filename,checksum})')
  if [[ $billing_selected == true ]]; then
    [[ $plan_before_pending == '[]' && $candidate_image_id != "$required_query_34" ]]
  fi
  actual_plan_pending=$(printf '%s' "$actual_plan" | jq -c '.pending | map({filename,checksum})')
  # A fast probe clones the independent VM development database, not the
  # production snapshot. Keep production admission evidence separate from the
  # isolated database plan used by hooks and migration application.
  observed_catalog_sha256=$(printf '%s' "$actual_plan" | jq -er '.catalog_sha256') || exit $?
  expected_catalog_sha256=$(jq -er '.catalog_sha256' "$manifest") || exit $?
  [[ $observed_catalog_sha256 =~ ^[0-9a-f]{64}$ && $observed_catalog_sha256 == "$expected_catalog_sha256" ]]
  observed_checksum_policy_sha256=$(printf '%s' "$actual_plan" | jq -er '.checksum_policy_sha256') || exit $?
  expected_checksum_policy_sha256=$(jq -er '.checksum_policy_sha256' "$manifest") || exit $?
  [[ $observed_checksum_policy_sha256 =~ ^[0-9a-f]{64}$ && $observed_checksum_policy_sha256 == "$expected_checksum_policy_sha256" ]]
  probe_plan=$actual_plan
  if [[ "$recovery_gate_mode" == fast ]]; then
    {
      required_query_51=$(printf '%s' "$plan_before" | jq -r '.pending | length') || exit $?
      [[ ${required_query_51} == 0 ]]
    }
    # Prepare only the disposable development fixture. This does not prove
    # production migration preflight or production backup recovery: production
    # has no pending migration, while this independent clone can be older.
    mark_v2_stage fast_fixture_bootstrap
    install -o 0 -g 0 -m 444 "$state_dir/plan-actual.json" "$state_dir/fixture-bootstrap-before.json"
    if docker run --rm --network="$probe_network" --env-file "$probe_connection_env" -v "$probe_dir:/app/data" -v "$state_dir/fixture-bootstrap-before.json:/input/migration-plan.json:ro" "$candidate_image_id" /app/sub2api --migration-apply-plan-json /input/migration-plan.json >"$state_dir/fixture-bootstrap.log" 2>&1; then
      fixture_bootstrap_exit=0
    else
      fixture_bootstrap_exit=$?
    fi
    printf '%s\n' "$fixture_bootstrap_exit" > "$state_dir/fixture-bootstrap.exit"
    chmod 400 "$state_dir/fixture-bootstrap.exit"
    [[ $fixture_bootstrap_exit == 0 ]]
    if probe_plan=$(docker run --rm --network="$probe_network" --env-file "$probe_connection_env" -v "$probe_dir:/app/data" "$candidate_image_id" /app/sub2api --migration-plan-json 2>"$state_dir/fixture-bootstrap-after.log"); then
      fixture_plan_exit=0
    else
      fixture_plan_exit=$?
    fi
    printf '%s\n' "$fixture_plan_exit" > "$state_dir/fixture-bootstrap-after.exit"
    printf '%s' "$probe_plan" > "$state_dir/fixture-bootstrap-after.json"
    chmod 400 "$state_dir/fixture-bootstrap-after.exit" "$state_dir/fixture-bootstrap-after.json"
    [[ $fixture_plan_exit == 0 ]]
    printf '%s' "$probe_plan" | jq -e 'type == "object" and (.pending|type)=="array" and (.pending|length)==0 and (.conflicts|type)=="array" and (.conflicts|length)==0 and (.unknown|type)=="array" and (.unknown|length)==0 and .existing_checksums_verified==true' >/dev/null
    observed_catalog_sha256=$(printf '%s' "$probe_plan" | jq -er '.catalog_sha256') || exit $?
    observed_checksum_policy_sha256=$(printf '%s' "$probe_plan" | jq -er '.checksum_policy_sha256') || exit $?
    [[ $observed_catalog_sha256 =~ ^[0-9a-f]{64}$ && $observed_catalog_sha256 == "$expected_catalog_sha256" ]]
    [[ $observed_checksum_policy_sha256 =~ ^[0-9a-f]{64}$ && $observed_checksum_policy_sha256 == "$expected_checksum_policy_sha256" ]]
  else
    [[ "$plan_before_pending" == "$actual_plan_pending" ]]
  fi
  migration_assertion_dir="$source_dir/.agents/skills/sub2api-production-deploy/scripts/maintenance/release"
  hook_context="$state_dir/migration-hook-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$profile" "$state_dir" > "$hook_context"
  chmod 400 "$hook_context"
  if [[ "$recovery_gate_mode" != fast ]]; then
    printf '%s  recovery-point.age\n' "$recovery_sha" > "$state_dir/recovery-point.age.sha256"
    chmod 400 "$state_dir/recovery-point.age.sha256"
  fi
  hook_results_file="$state_dir/hook-results.json"
  printf '{}\n' > "$hook_results_file"
  chmod 600 "$hook_results_file"
  is_pending_v2() {
    required_jq_predicate --arg filename "$1" '.pending | any(.filename == $filename)' <<<"$probe_plan"
  }
  record_hook_v2() {
    local filename=$1 phase=$2 temporary="$hook_results_file.tmp"
    jq --arg filename "$filename" --arg phase "$phase" '.[$filename][$phase]=true' "$hook_results_file" > "$temporary"
    chmod 600 "$temporary"
    mv -T -- "$temporary" "$hook_results_file"
  }
  run_hook_v2() {
    local filename=$1 script=$2 phase=$3 status=$4
    printf '%s\n' "$filename" > "$state_dir/migration-hook-filename"
    printf '%s\n' "$phase" > "$state_dir/migration-hook-phase"
    printf '%s\n' "$status" > "$state_dir/migration-hook-status"
    chmod 400 "$state_dir/migration-hook-filename" "$state_dir/migration-hook-phase" "$state_dir/migration-hook-status"
    if ! ASSERT_CONTEXT_FILE="$hook_context" ASSERT_CONFIG_FILE="$probe_dir/config.yaml" ASSERT_MANIFEST_FILE="$manifest" \
      ASSERT_PROFILE_CONTRACT_FILE="$verified_profile_contract" \
      ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" \
      ASSERT_VM_ISOLATED_DB="$probe_db" ASSERT_MIGRATION_FILE="$source_dir/backend/migrations/$filename" \
      ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS="$status" RELEASE_DIR="$state_dir" \
      bash "$migration_assertion_dir/$script" "$phase" >"$state_dir/migration-hook.stdout" 2>"$state_dir/migration-hook.stderr"; then
      printf '%s\n' migration_hook_assertion_failed > "$state_dir/failure-category"
      printf '%s\n' "${BASH_LINENO[0]:-0}" > "$state_dir/failure-line"
      chmod 400 "$state_dir/failure-category" "$state_dir/failure-line" "$state_dir/migration-hook.stdout" "$state_dir/migration-hook.stderr"
      return 1
    fi
    rm -f "$state_dir/migration-hook.stdout" "$state_dir/migration-hook.stderr"
    record_hook_v2 "$filename" "$phase"
  }
  for filename in \
    242_user_platform_quotas_add_cn_providers.sql \
    195_upstream_scheduling_monitor_rates.sql \
    232_clear_non_grok_video_generation_config.sql \
    233_upstream_management.sql \
    239_reconcile_non_grok_video_pricing.sql \
    243_backfill_codex_fingerprint_seed.sql \
    244_channel_model_time_pricing.sql \
    245_channel_monitor_quota_mode.sql \
    254_enable_balance_notifications_for_existing_users.sql \
    285_upstream_null_rate_lifecycle.sql \
    297_upstream_cache_guard_account_scope.sql \
    298_group_scheduling_protection_policies.sql \
    299_upstream_cache_guard_revisions.sql \
    301_upstream_cache_guard_admissions.sql; do
    is_pending_v2 "$filename" || continue
    case "$filename" in
      195_*) script=migration-195-assert.sh ;;
      232_*) script=migration-232-assert.sh ;;
      233_*) script=migration-233-assert.sh ;;
      239_*) script=migration-239-assert.sh ;;
      242_*) script=migration-242-assert.sh ;;
      243_*) script=migration-243-assert.sh ;;
      244_*) script=migration-244-assert.sh ;;
      245_*) script=migration-245-assert.sh ;;
      254_*) script=migration-254-assert.sh ;;
      285_*) script=migration-285-assert.sh ;;
      297_*) script=migration-297-assert.sh ;;
      298_*) script=migration-298-assert.sh ;;
      299_*) script=migration-299-assert.sh ;;
      301_*) script=migration-301-assert.sh ;;
    esac
    run_hook_v2 "$filename" "$script" preflight absent
    case "$filename" in
      195_*|232_*|239_*) run_hook_v2 "$filename" "$script" bind absent ;;
    esac
  done
  lifecycle_filename=285_upstream_null_rate_lifecycle.sql
  lifecycle_in_catalog=false
  if required_jq_predicate --arg filename "$lifecycle_filename" '.migration_catalog | any(.filename == $filename)' "$manifest" >/dev/null; then
    lifecycle_in_catalog=true
    if ! is_pending_v2 "$lifecycle_filename"; then
      printf '%s' "$probe_plan" | jq -e --arg filename "$lifecycle_filename" '.existing | any(.filename == $filename and .status == "existing")' >/dev/null
      run_hook_v2 "$lifecycle_filename" migration-285-assert.sh preflight verified
    fi
  fi
  account_scope_filename=297_upstream_cache_guard_account_scope.sql
  account_scope_in_catalog=false
  if required_jq_predicate --arg filename "$account_scope_filename" '.migration_catalog | any(.filename == $filename)' "$manifest" >/dev/null; then
    account_scope_in_catalog=true
    if ! is_pending_v2 "$account_scope_filename"; then
      printf '%s' "$probe_plan" | jq -e --arg filename "$account_scope_filename" '.existing | any(.filename == $filename and .status == "existing")' >/dev/null
      run_hook_v2 "$account_scope_filename" migration-297-assert.sh preflight verified
    fi
  fi
  protection_filename=298_group_scheduling_protection_policies.sql
  protection_in_catalog=false
  if required_jq_predicate --arg filename "$protection_filename" '.migration_catalog | any(.filename == $filename)' "$manifest" >/dev/null; then
    protection_in_catalog=true
    if ! is_pending_v2 "$protection_filename"; then
      printf '%s' "$probe_plan" | jq -e --arg filename "$protection_filename" '.existing | any(.filename == $filename and .status == "existing")' >/dev/null
      run_hook_v2 "$protection_filename" migration-298-assert.sh preflight verified
    fi
  fi
  revisions_filename=299_upstream_cache_guard_revisions.sql
  revisions_in_catalog=false
  if required_jq_predicate --arg filename "$revisions_filename" '.migration_catalog | any(.filename == $filename)' "$manifest" >/dev/null; then
    revisions_in_catalog=true
    if ! is_pending_v2 "$revisions_filename"; then
      printf '%s' "$probe_plan" | jq -e --arg filename "$revisions_filename" '.existing | any(.filename == $filename and .status == "existing")' >/dev/null
      run_hook_v2 "$revisions_filename" migration-299-assert.sh preflight verified
    fi
  fi
  admissions_filename=301_upstream_cache_guard_admissions.sql
  admissions_in_catalog=false
  if required_jq_predicate --arg filename "$admissions_filename" '.migration_catalog | any(.filename == $filename)' "$manifest" >/dev/null; then
    admissions_in_catalog=true
    if ! is_pending_v2 "$admissions_filename"; then
      printf '%s' "$probe_plan" | jq -e --arg filename "$admissions_filename" '.existing | any(.filename == $filename and .status == "existing")' >/dev/null
      run_hook_v2 "$admissions_filename" migration-301-assert.sh preflight verified
    fi
  fi
  plan_apply="$state_dir/migration-plan-apply.json"
  if [[ "$recovery_gate_mode" == fast ]]; then
    install -o 0 -g 0 -m 444 "$state_dir/fixture-bootstrap-after.json" "$plan_apply"
  else
    install -o 0 -g 0 -m 444 "$state_dir/plan-actual.json" "$plan_apply"
  fi
  {
    required_query_52=$(stat -c '%u:%g:%a:%h' "$plan_apply")
    [[ -f "$plan_apply" && ! -L "$plan_apply" && ${required_query_52} == 0:0:444:1 ]]
  }
  if [[ $profile == 301 && $recovery_gate_mode == full && $release_mode == downtime ]]; then
    migration_capacity_scope=$(jq -r '(.existing | length) == 369 and
      ([.pending[] | .filename[0:4]] == [range(319;330) | tostring + "_"]) and
      all(.pending[]; .non_transactional == false)' "$plan_apply")
    if [[ $migration_capacity_scope == true ]]; then
      mark_v2_stage migration_capacity_prepare
      capacity_relative=.agents/skills/sub2api-production-deploy/scripts/release/vm_migration_capacity.py
      capacity_helper="$source_dir/$capacity_relative"
      capacity_expected=$(jq -er --arg path "$capacity_relative" '.release_asset_sha256[$path]' "$manifest")
      [[ -f $capacity_helper && ! -L $capacity_helper && $capacity_expected =~ ^[0-9a-f]{64}$ ]]
      capacity_actual=$(sha256sum "$capacity_helper")
      [[ ${capacity_actual%% *} == "$capacity_expected" ]]
      capacity_dump=$(awk '$2 == "./database/sub2api.dump" { print $1 }' "$recovery_dir/SHA256SUMS")
      [[ $capacity_dump =~ ^[0-9a-f]{64}$ ]]
      capacity_identity_args=()
      if [[ $probe_database_oid =~ ^[1-9][0-9]{0,9}$ ]]; then
        capacity_identity_args=(--container "$capacity_pg_container" --probe-oid "$probe_database_oid")
      fi
      python3 -IB "$capacity_helper" --manifest "$manifest" --snapshot "$plan_snapshot" --plan "$plan_apply" \
        --state "$state_dir" --database "$probe_db" --candidate "$candidate_image_id" \
        --archive-sha "$recovery_sha" --dump-sha "$capacity_dump" "${capacity_identity_args[@]}" >"$state_dir/migration-capacity.log" 2>&1 &
      migration_capacity_pid=$!
      for _ in $(seq 1 360); do
        [[ ! -f $state_dir/migration-capacity-ready ]] || break
        kill -0 "$migration_capacity_pid" 2>/dev/null || break
        sleep 0.5
      done
      if [[ ! -f $state_dir/migration-capacity-ready ]] || ! kill -0 "$migration_capacity_pid" 2>/dev/null; then
        kill "$migration_capacity_pid" 2>/dev/null || true
        wait "$migration_capacity_pid" 2>/dev/null || true
        migration_capacity_pid=
        record_capacity_disposition measurement_unavailable_before_migration
      fi
    fi
  fi
  mark_v2_stage migration_apply
  old_probe_options=()
  candidate_probe_options=()
  if (( profile >= 297 )) && [[ $release_mode == downtime && ( -e $probe_dir/.sub2api-billing-mode || -L $probe_dir/.sub2api-billing-mode ) ]]; then
    [[ -f $probe_dir/.sub2api-billing-mode && ! -L $probe_dir/.sub2api-billing-mode ]]
    writer_mode=$(<"$probe_dir/.sub2api-billing-mode")
    [[ $writer_mode =~ ^(ordinary-to-managed|managed-to-ordinary):[0-9a-f]{64}$ ]]
    if [[ $writer_mode == ordinary-to-managed:* ]]; then
      health_options=(-e SUB2API_RELEASE_MODE=downtime -e SUB2API_BACKGROUND_ACTIVATION_FILE=/app/data/.sub2api-active-instance)
      old_probe_options=("${health_options[@]}" -e "SUB2API_INSTANCE_ID=$release_id-probe-old")
      candidate_probe_options=("${health_options[@]}" -e "SUB2API_INSTANCE_ID=$release_id-probe-new")
    fi
  fi
  if [[ $bluegreen_drill == true ]]; then
    assert_old_image_protected
    drill_relative=.agents/skills/sub2api-production-deploy/scripts/release/bluegreen_vm.py
    drill_digest=$(sha256sum "$source_dir/$drill_relative")
    drill_expected=$(jq -er --arg path "$drill_relative" '.release_asset_sha256[$path]' "$manifest")
    [[ ${drill_digest%% *} == "$drill_expected" ]]
    python3 -ISB "$source_dir/$drill_relative" --recovery-probe "$manifest" "$candidate_image_id"
    probe_options=(-v "$state_dir/probe-online:/input:ro" -e "SUB2API_RELEASE_ID=$release_id"
      -e "SUB2API_OLD_IMAGE_ID=$old_image_id" -e "SUB2API_CANDIDATE_IMAGE_ID=$candidate_image_id"
      -e SUB2API_MIGRATION_MODE=verify-only)
    health_options=(-e SUB2API_RELEASE_MODE=blue_green -e SUB2API_BACKGROUND_ACTIVATION_FILE=/app/data/.sub2api-active-instance)
    old_probe_options=("${probe_options[@]}" "${health_options[@]}" -e "SUB2API_INSTANCE_ID=$release_id-probe-old" -e SUB2API_ROLLBACK_GATE=/input/gate.json)
    candidate_probe_options=("${health_options[@]}" -e "SUB2API_INSTANCE_ID=$release_id-probe-new" -e SUB2API_MIGRATION_MODE=verify-only)
    mark_v2_stage bluegreen_old_protocol
    old_probe_app_id=$(docker create --pull=never --name "$old_probe_app" --network="$probe_network" --env-file "$probe_connection_env" \
      "${probe_options[@]}" "${health_options[@]}" -e "SUB2API_INSTANCE_ID=$release_id-probe-before" \
      -v "$state_dir/probe-online:/run/sub2api-rollback/active:ro" -e SUB2API_ROLLBACK_GATE=/run/sub2api-rollback/active/gate.json \
      -e SERVER_HOST=0.0.0.0 -e SERVER_PORT=8080 -e UPSTREAM_SYNC_AUTO_ENABLED=false -v "$probe_dir:/app/data" "$old_image_id")
    [[ $old_probe_app_id =~ ^[0-9a-f]{64}$ ]]
    old_probe_app_created=true
    docker start "$old_probe_app_id" >/dev/null
    old_protocol=false
    for _ in $(seq 1 90); do
      [[ $(docker inspect -f '{{.State.Running}}' "$old_probe_app_id") == true ]] || break
      if docker exec "$old_probe_app_id" wget -q -T 3 -O /dev/null http://127.0.0.1:8080/health; then
        if docker exec "$old_probe_app_id" wget -q -T 3 -O - http://127.0.0.1:18081/internal/release |
            jq -es --arg id "$release_id-probe-before" 'length==1 and (.[0] | .schema==1 and .instance_id==$id and
              .ready==true and .billing_managed==true and .background_ready==false and .background_failed==false and .draining==false and
              .settlement_verified==true and .pending_durable==0)' >/dev/null; then
          old_protocol=true
          break
        fi
      fi
      sleep 2
    done
    if [[ $old_protocol != true ]]; then
      printf 'blue-green paused: old application needs explicit downtime bootstrap or protocol repair\n' >&2
      exit 1
    fi
    docker stop --time 45 "$old_probe_app_id" >/dev/null
    [[ $(docker inspect -f '{{.State.ExitCode}}' "$old_probe_app_id") == 0 ]]
    docker rm -v "$old_probe_app_id" >/dev/null
    old_probe_app_created=false
    mark_v2_stage bluegreen_online_apply
    docker run --rm --network="$probe_network" --env-file "$probe_connection_env" -v "$probe_dir:/app/data" \
      "${probe_options[@]}" "$candidate_image_id" /app/sub2api --migration-online-json /input/gate.json \
      >"$state_dir/migrate-candidate.log" 2>"$state_dir/migrate-online.stderr"
    jq -es --arg id "$release_id" --arg catalog "$expected_catalog_sha256" 'length==1 and (.[0] |
      .online_migration_verified==true and .release_id==$id and .catalog_sha256==$catalog and .pending==[])' \
      "$state_dir/migrate-candidate.log" >/dev/null
  else
    docker run --rm --network="$probe_network" --env-file "$probe_connection_env" -v "$probe_dir:/app/data" -v "$plan_apply:/input/migration-plan.json:ro" "$candidate_image_id" /app/sub2api --migration-apply-plan-json /input/migration-plan.json >"$state_dir/migrate-candidate.log" 2>&1
  fi
  mark_v2_stage migration_plan_after
  plan_after=$(docker run --rm --network="$probe_network" --env-file "$probe_connection_env" -v "$probe_dir:/app/data" "$candidate_image_id" /app/sub2api --migration-plan-json 2>"$state_dir/plan-after.log")
  printf '%s' "$plan_after" | jq -e 'type == "object" and (.pending|type)=="array" and (.pending|length)==0 and (.conflicts|type)=="array" and (.conflicts|length)==0 and (.unknown|type)=="array" and (.unknown|length)==0 and .existing_checksums_verified==true' >/dev/null
  observed_catalog_sha256=$(printf '%s' "$plan_after" | jq -er '.catalog_sha256') || exit $?
  expected_catalog_sha256=$(jq -er '.catalog_sha256' "$manifest") || exit $?
  [[ $observed_catalog_sha256 =~ ^[0-9a-f]{64}$ && $observed_catalog_sha256 == "$expected_catalog_sha256" ]]
  observed_checksum_policy_sha256=$(printf '%s' "$plan_after" | jq -er '.checksum_policy_sha256') || exit $?
  expected_checksum_policy_sha256=$(jq -er '.checksum_policy_sha256' "$manifest") || exit $?
  [[ $observed_checksum_policy_sha256 =~ ^[0-9a-f]{64}$ && $observed_checksum_policy_sha256 == "$expected_checksum_policy_sha256" ]]
  printf '%s' "$plan_after" > "$state_dir/plan-after.json"
  if [[ -n $migration_capacity_pid ]]; then
    mark_v2_stage migration_capacity_replay
    chmod 444 "$state_dir/plan-after.json"
    docker run --rm --pull never --network="$probe_network" --env-file "$probe_connection_env" \
      -v "$probe_dir:/app/data" -v "$state_dir/plan-after.json:/input/migration-plan.json:ro" \
      "$candidate_image_id" /app/sub2api --migration-apply-plan-json /input/migration-plan.json \
      >"$state_dir/migration-capacity-replay.log" 2>&1
  fi
  for filename in \
    242_user_platform_quotas_add_cn_providers.sql \
    195_upstream_scheduling_monitor_rates.sql \
    232_clear_non_grok_video_generation_config.sql \
    233_upstream_management.sql \
    239_reconcile_non_grok_video_pricing.sql \
    243_backfill_codex_fingerprint_seed.sql \
    244_channel_model_time_pricing.sql \
    245_channel_monitor_quota_mode.sql \
    254_enable_balance_notifications_for_existing_users.sql \
    285_upstream_null_rate_lifecycle.sql \
    297_upstream_cache_guard_account_scope.sql \
    298_group_scheduling_protection_policies.sql \
    299_upstream_cache_guard_revisions.sql \
    301_upstream_cache_guard_admissions.sql; do
    is_pending_v2 "$filename" || continue
    case "$filename" in
      195_*) run_hook_v2 "$filename" migration-195-assert.sh postflight_db verified ;;
      232_*) run_hook_v2 "$filename" migration-232-assert.sh postflight verified ;;
      233_*) run_hook_v2 "$filename" migration-233-assert.sh postflight verified ;;
      239_*) run_hook_v2 "$filename" migration-239-assert.sh postflight verified ;;
      242_*) run_hook_v2 "$filename" migration-242-assert.sh postflight verified ;;
      243_*) run_hook_v2 "$filename" migration-243-assert.sh postflight verified ;;
      244_*) run_hook_v2 "$filename" migration-244-assert.sh postflight verified ;;
      245_*) run_hook_v2 "$filename" migration-245-assert.sh postflight verified ;;
      254_*) run_hook_v2 "$filename" migration-254-assert.sh postflight verified ;;
      285_*) run_hook_v2 "$filename" migration-285-assert.sh postflight verified ;;
      297_*) run_hook_v2 "$filename" migration-297-assert.sh postflight verified ;;
      298_*) run_hook_v2 "$filename" migration-298-assert.sh postflight verified ;;
      299_*) run_hook_v2 "$filename" migration-299-assert.sh postflight verified ;;
      301_*) run_hook_v2 "$filename" migration-301-assert.sh postflight verified ;;
    esac
  done
  if [[ "$lifecycle_in_catalog" == true ]]; then
    if ! is_pending_v2 "$lifecycle_filename"; then
      run_hook_v2 "$lifecycle_filename" migration-285-assert.sh postflight verified
    fi
    run_hook_v2 "$lifecycle_filename" migration-285-assert.sh vm_semantics verified
    run_hook_v2 "$lifecycle_filename" migration-285-assert.sh verified_replay verified
  fi
  if [[ "$account_scope_in_catalog" == true ]]; then
    if ! is_pending_v2 "$account_scope_filename"; then
      run_hook_v2 "$account_scope_filename" migration-297-assert.sh postflight verified
    fi
    run_hook_v2 "$account_scope_filename" migration-297-assert.sh vm_semantics verified
    run_hook_v2 "$account_scope_filename" migration-297-assert.sh verified_replay verified
  fi
  if [[ "$protection_in_catalog" == true ]]; then
    if ! is_pending_v2 "$protection_filename"; then
      run_hook_v2 "$protection_filename" migration-298-assert.sh postflight verified
    fi
    run_hook_v2 "$protection_filename" migration-298-assert.sh vm_semantics verified
    run_hook_v2 "$protection_filename" migration-298-assert.sh verified_replay verified
  fi
  if [[ "$revisions_in_catalog" == true ]]; then
    if ! is_pending_v2 "$revisions_filename"; then
      run_hook_v2 "$revisions_filename" migration-299-assert.sh postflight verified
    fi
    run_hook_v2 "$revisions_filename" migration-299-assert.sh vm_semantics verified
    run_hook_v2 "$revisions_filename" migration-299-assert.sh verified_replay verified
  fi
  if [[ "$admissions_in_catalog" == true ]]; then
    if ! is_pending_v2 "$admissions_filename"; then
      run_hook_v2 "$admissions_filename" migration-301-assert.sh postflight verified
    fi
    run_hook_v2 "$admissions_filename" migration-301-assert.sh vm_semantics verified
    run_hook_v2 "$admissions_filename" migration-301-assert.sh verified_replay verified
  fi
  if [[ "$recovery_gate_mode" != fast ]]; then
    mark_v2_stage old_image_health
    assert_old_image_protected
    docker image inspect "$old_image_id" >/dev/null
    old_probe_app_id=$(docker create --name "$old_probe_app" --network="$probe_network" --env-file "$probe_connection_env" "${old_probe_options[@]}" -e SERVER_HOST=0.0.0.0 -e SERVER_PORT=8080 -e UPSTREAM_SYNC_AUTO_ENABLED=false -v "$probe_dir:/app/data" --health-cmd 'wget -q -T 5 -O /dev/null http://127.0.0.1:8080/health || exit 1' --health-interval 5s --health-timeout 5s --health-start-period 5s --health-retries 12 "$old_image_id")
    [[ $old_probe_app_id =~ ^[0-9a-f]{64}$ ]]
    old_probe_app_created=true
    docker start "$old_probe_app_id" >/dev/null
    for _ in $(seq 1 90); do
      {
        required_query_53=$(docker inspect -f '{{.State.Health.Status}}' "$old_probe_app") || exit $?
        [[ ${required_query_53} == healthy ]]
      } && break
      sleep 2
    done
    {
      required_query_54=$(docker inspect -f '{{.Image}}' "$old_probe_app") || exit $?
      [[ ${required_query_54} == "$old_image_id" ]]
    }
    {
      required_query_55=$(docker inspect -f '{{.State.Health.Status}}' "$old_probe_app") || exit $?
      [[ ${required_query_55} == healthy ]]
    }
    docker rm -f -v "$old_probe_app_id" >/dev/null
    old_probe_app_created=false
  fi
  mark_v2_stage candidate_health
  if [[ "$configured_profile" == true || "$profile" == 264 || "$profile" == 265 || "$profile" == 266 || "$profile" == 267 || "$profile" == 268 || "$profile" == 269 || "$profile" == 270 || "$profile" == 271 || $profile == 272 || $profile == 273 || $profile == 274 || $profile == 275 || $profile == 276 || $profile == 277 || $profile == 278 || $profile == 279 || $profile == 280 || $profile == 281 || $profile == 282 || $profile == 283 || $profile == 284 || $profile == 285 || $profile == 286 ]]; then
    # Exercise the maintenance mode against the restored isolated Redis before
    # starting any new application process. Never touch the production cache.
    sentinel="sub2api:release-cache-sentinel:$release_id"
    dashboard_prefix="sub2api:release-cache:$release_id:"
    dashboard_key="${dashboard_prefix}dashboard:stats:v1"
    docker exec "$probe_redis" redis-cli SET "$sentinel" preserve >/dev/null
    docker exec "$probe_redis" redis-cli SET "$dashboard_key" stale >/dev/null
    {
      required_query_56=$(docker exec "$probe_redis" redis-cli GET "$dashboard_key") || exit $?
      [[ ${required_query_56} == stale ]]
    }
    for cache_attempt in 1 2; do
      cache_result=$(docker run --rm --network="$probe_network" --env-file "$probe_connection_env" -e DASHBOARD_CACHE_KEY_PREFIX="$dashboard_prefix" -v "$probe_dir:/app/data" "$candidate_image_id" /app/sub2api --clear-dashboard-cache 2>"$state_dir/dashboard-cache-refresh-$cache_attempt.log")
      jq -e 'keys==["dashboard_cache_cleared"] and .dashboard_cache_cleared==true' <<<"$cache_result" >/dev/null
      {
        required_query_57=$(docker exec "$probe_redis" redis-cli EXISTS "$dashboard_key") || exit $?
        [[ ${required_query_57} == 0 ]]
      }
      {
        required_query_58=$(docker exec "$probe_redis" redis-cli GET "$sentinel") || exit $?
        [[ ${required_query_58} == preserve ]]
      }
    done
    docker exec "$probe_redis" redis-cli DEL "$sentinel" >/dev/null
  fi
  probe_app_id=$(docker create --name "$probe_app" --network="$probe_network" --env-file "$probe_connection_env" "${candidate_probe_options[@]}" -e SERVER_HOST=0.0.0.0 -e SERVER_PORT=8080 -e UPSTREAM_SYNC_AUTO_ENABLED=false -p 127.0.0.1::8080 -v "$probe_dir:/app/data" --health-cmd 'wget -q -T 5 -O /dev/null http://127.0.0.1:8080/health || exit 1' --health-interval 5s --health-timeout 5s --health-start-period 5s --health-retries 12 "$candidate_image_id")
  [[ $probe_app_id =~ ^[0-9a-f]{64}$ ]]
  probe_app_created=true
  docker start "$probe_app_id" >/dev/null
  for _ in $(seq 1 90); do
    {
      required_query_59=$(docker inspect -f '{{.State.Health.Status}}' "$probe_app") || exit $?
      [[ ${required_query_59} == healthy ]]
    } && break
    sleep 2
  done
  {
    required_query_60=$(docker inspect -f '{{.Image}}' "$probe_app")
    [[ ${required_query_60} == "$candidate_image_id" ]]
  }
  {
    required_query_61=$(docker inspect -f '{{.State.Health.Status}}' "$probe_app")
    [[ ${required_query_61} == healthy ]]
  }
  probe_port=$(docker port "$probe_app" 8080/tcp | sed -n 's/^127\.0\.0\.1://p')
  [[ "$probe_port" =~ ^[1-9][0-9]{0,4}$ ]]
  {
    required_query_62=$(curl -sS --max-time 15 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$probe_port/health")
    [[ ${required_query_62} == 200 ]]
  }
  # Current Gate v2 profiles are health-only: do not read API keys or issue application
  # availability requests. Candidate container health and the /health route
  # are the only runtime availability checks in this Gate.
  if is_pending_v2 195_upstream_scheduling_monitor_rates.sql; then
    run_hook_v2 195_upstream_scheduling_monitor_rates.sql migration-195-assert.sh postflight_runtime verified
  fi
  if [[ -n $migration_capacity_pid ]]; then
    mark_v2_stage migration_capacity_complete
    (umask 077; set -o noclobber; : > "$state_dir/migration-capacity-finish")
    if wait "$migration_capacity_pid"; then
      migration_capacity_pid=
      capacity_observation="$state_dir/migration-capacity.json"
      [[ -f $capacity_observation && ! -L $capacity_observation ]]
      [[ $(stat -c '%u:%g:%a:%h' "$capacity_observation") == 0:0:400:1 ]]
      capacity_budget_predicate='
        (([.peak_data_growth_bytes, (.database_bytes_after - .database_bytes_before)] | max) +
         ([.peak_wal_growth_bytes, .wal_generated_bytes] | max) +
         ([.peak_temp_growth_bytes, .temp_generated_bytes] | max)) <= 268435456 | tostring
        '
      capacity_within_budget=$(jq -er "$capacity_budget_predicate" "$capacity_observation")
      if [[ $capacity_within_budget == true ]]; then
        migration_capacity_evidence=$capacity_observation
      else
        record_capacity_disposition exceeds_256_mib
      fi
    else
      migration_capacity_pid=
      record_capacity_disposition measurement_unavailable_after_migration
    fi
  fi
  integration_verified=true
  vm_restore_verified=false
  restore_points_verified=false
  if [[ "$recovery_gate_mode" != fast ]]; then
    vm_restore_verified=true
    restore_points_verified=true
  fi
  start_growth_candidate() {
    local status image port http attempt
    # No second copy of the database or application runs concurrently. Use
    # the same health-only settings and disposable connection as round one.
    probe_app_id=$(docker create --pull=never --name "$probe_app" --network="$probe_network" \
      --env-file "$probe_connection_env" "${candidate_probe_options[@]}" \
      -e SERVER_HOST=0.0.0.0 -e SERVER_PORT=8080 -e UPSTREAM_SYNC_AUTO_ENABLED=false \
      -p 127.0.0.1::8080 -v "$probe_dir:/app/data" \
      --health-cmd 'wget -q -T 5 -O /dev/null http://127.0.0.1:8080/health || exit 1' \
      --health-interval 5s --health-timeout 5s --health-start-period 5s --health-retries 12 \
      "$candidate_image_id") || return 1
    [[ $probe_app_id =~ ^[0-9a-f]{64}$ ]] || return 1
    probe_app_created=true
    image=$(docker inspect -f '{{.Image}}' "$probe_app_id") || return 1
    [[ $image == "$candidate_image_id" ]] || return 1
    docker start "$probe_app_id" >/dev/null || return 1
    for ((attempt=0; attempt<90; attempt++)); do
      status=$(docker inspect -f '{{.State.Health.Status}}' "$probe_app_id") || return 1
      [[ $status == healthy ]] && break
      [[ $status == starting ]] || return 1
      sleep 2 || return 1
    done
    [[ $status == healthy ]] || return 1
    port=$(docker port "$probe_app_id" 8080/tcp) || return 1
    [[ $port =~ ^127\.0\.0\.1:([1-9][0-9]{0,4})$ ]] || return 1
    http=$(curl -sS --max-time 15 -o /dev/null -w '%{http_code}' "http://127.0.0.1:${BASH_REMATCH[1]}/health") || return 1
    [[ $http == 200 ]]
  }
  run_capacity_growth_trial() {
    local growth_state=$state_dir/migration-capacity-growth
    local dump=$recovery_dir/database/sub2api.dump
    local original_oid=$probe_database_oid observed_oid random_oid growth_oid dump_digest expires
    local growth_within_budget
    local -a growth_args candidate_command
    [[ $original_oid =~ ^[1-9][0-9]{0,9}$ && $probe_db == "sub2api_v2_${probe_suffix:0:24}" &&
      $database_owner == "$probe_role" &&
      $old_probe_app_created == false && $probe_app_created == true &&
      $old_probe_app_id =~ ^[0-9a-f]{64}$ && $probe_app_id =~ ^[0-9a-f]{64}$ &&
      -f $dump && ! -L $dump ]] || return 1
    expires=$(jq -er .expires_at "$manifest") || return 1
    [[ $expires =~ ^[1-9][0-9]+$ ]] && (( $(date +%s) < expires )) || return 1
    dump_digest=$(sha256sum "$dump") || return 1
    [[ ${dump_digest%% *} == "$capacity_dump" ]] || return 1
    observed_oid=$(capacity_probe_identity) || return 1
    [[ $observed_oid == "$original_oid" ]] || return 1
    random_oid=$(od -An -N4 -tu4 /dev/urandom | tr -d '[:space:]') || return 1
    [[ $random_oid =~ ^[0-9]{1,10}$ ]] || return 1
    growth_oid=$(( (random_oid & 1073741823) | 2147483648 ))
    [[ $growth_oid != "$original_oid" ]] || return 1
    mkdir -m 700 "$growth_state" || return 1
    docker stop --time 45 "$probe_app_id" >"$growth_state/app-stop.log" 2>&1 || return 1
    docker rm -v "$probe_app_id" >"$growth_state/app-remove.log" 2>&1 || return 1
    probe_app_created=false

    probe_database_identity_required=true
    drop_capacity_probe_database "$original_oid" >"$growth_state/database-drop.log" 2>&1 || return 1
    # Preassign the new OID so an interrupted CREATE or restore can still
    # identify the owned database. Never reuse an existing database.
    probe_database_oid=$growth_oid
    growth_probe_started=true
    capacity_probe_psql postgres >"$growth_state/database-create.log" 2>&1 <<SQL || return 1
CREATE DATABASE "$probe_db" WITH OWNER "$database_owner" OID $growth_oid;
SQL
    observed_oid=$(capacity_probe_identity) || return 1
    [[ $observed_oid == "$growth_oid" ]] || return 1
    restore_probe_database "$probe_db" "$probe_role" "$capacity_pg_container" <"$dump" \
      >"$growth_state/database-restore.log" 2>&1 || return 1

    growth_args=(--manifest "$manifest" --snapshot "$plan_snapshot" --state "$growth_state" --database "$probe_db"
      --candidate "$candidate_image_id" --archive-sha "$recovery_sha" --dump-sha "$capacity_dump"
      --container "$capacity_pg_container" --probe-oid "$growth_oid" --original-oid "$original_oid"
      --growth-base "$capacity_observation")
    python3 -IB "$capacity_helper" "${growth_args[@]}" --plan "$plan_apply" --prepare-growth "$database_owner" \
      >"$growth_state/prepare.log" 2>&1 || return 1
    candidate_command=(docker run --rm --pull never --network="$probe_network" --env-file "$probe_connection_env"
      -v "$probe_dir:/app/data")
    "${candidate_command[@]}" "$candidate_image_id" /app/sub2api --migration-plan-json \
      >"$growth_state/plan-before.json" 2>"$growth_state/plan-before.log" || return 1
    jq -es 'length == 2 and .[0] == .[1]' "$plan_apply" "$growth_state/plan-before.json" >/dev/null || return 1
    chmod 444 "$growth_state/plan-before.json" || return 1

    python3 -IB "$capacity_helper" "${growth_args[@]}" --plan "$growth_state/plan-before.json" \
      >"$growth_state/migration-capacity.log" 2>&1 &
    migration_capacity_pid=$!
    for _ in $(seq 1 360); do
      [[ ! -f $growth_state/migration-capacity-ready ]] || break
      kill -0 "$migration_capacity_pid" 2>/dev/null || break
      sleep 0.5
    done
    [[ -f $growth_state/migration-capacity-ready ]] && kill -0 "$migration_capacity_pid" 2>/dev/null || return 1
    "${candidate_command[@]}" -v "$growth_state/plan-before.json:/input/migration-plan.json:ro" "$candidate_image_id" \
      /app/sub2api --migration-apply-plan-json /input/migration-plan.json >"$growth_state/migrate.log" 2>&1 || return 1
    "${candidate_command[@]}" "$candidate_image_id" /app/sub2api --migration-plan-json \
      >"$growth_state/plan-after.json" 2>"$growth_state/plan-after.log" || return 1
    jq -es 'length == 2 and .[0] == .[1] and .[1].pending == [] and (.[1].existing | length) == 380' \
      "$state_dir/plan-after.json" "$growth_state/plan-after.json" >/dev/null || return 1
    chmod 444 "$growth_state/plan-after.json" || return 1
    "${candidate_command[@]}" -v "$growth_state/plan-after.json:/input/migration-plan.json:ro" "$candidate_image_id" \
      /app/sub2api --migration-apply-plan-json /input/migration-plan.json >"$growth_state/replay.log" 2>&1 || return 1
    start_growth_candidate >"$growth_state/app-health.log" 2>&1 || return 3
    (umask 077; set -o noclobber; : >"$growth_state/migration-capacity-finish") || return 1
    if ! wait "$migration_capacity_pid"; then
      migration_capacity_pid=
      return 1
    fi
    migration_capacity_pid=
    local growth=$growth_state/migration-capacity.json
    [[ -f $growth && ! -L $growth && $(stat -c '%u:%g:%a:%h' "$growth") == 0:0:400:1 ]] || return 1
    growth_within_budget=$(jq -er "$capacity_budget_predicate" "$growth") || return 1
    [[ $growth_within_budget == true ]] || return 2
    (umask 077; set -o noclobber; jq -e --slurpfile growth "$growth" '
      if ($growth | length) == 1 then . + {growth_trial:$growth[0]} else error("invalid growth trial") end
      ' "$capacity_observation" >"$growth_state/combined.json") || return 1
    chmod 400 "$growth_state/combined.json" || return 1
    migration_capacity_evidence=$growth_state/combined.json
  }
  if [[ $migration_capacity_evidence != /dev/null ]]; then
    mark_v2_stage migration_capacity_growth
    growth_disposition=verified
    if run_capacity_growth_trial; then
      :
    else
      case $? in
        2) growth_disposition=exceeds_256_mib ;;
        3) growth_disposition=candidate_unhealthy ;;
        *) growth_disposition=measurement_unavailable ;;
      esac
    fi
    if [[ -n $migration_capacity_pid ]]; then
      kill "$migration_capacity_pid" 2>/dev/null || true
      wait "$migration_capacity_pid" 2>/dev/null || true
      migration_capacity_pid=
    fi
    (umask 077; set -o noclobber; printf '%s\n' "$growth_disposition" >"$state_dir/migration-capacity-growth-disposition")
    if [[ $growth_probe_started == true && $probe_app_created == true ]]; then
      docker stop --time 45 "$probe_app_id" >/dev/null
      docker rm -v "$probe_app_id" >/dev/null
      probe_app_created=false
    fi
    [[ $growth_disposition != candidate_unhealthy ]] || exit 1
    if [[ $probe_database_identity_required == true ]]; then
      if drop_capacity_probe_database "$probe_database_oid"; then
        probe_database_created=false
      elif [[ $growth_probe_started == true ]]; then
        # Let the EXIT trap try again and report the owned database if it
        # remains. Do not emit new evidence over a failed growth cleanup.
        exit 1
      fi
    fi
  fi
  mark_v2_stage candidate_archive
  if [[ "$recovery_gate_mode" != fast ]]; then
    assert_old_image_protected
  fi
  candidate_archive="$state_dir/candidate.tar.gz"
  if [[ -n $reuse_image ]]; then
    install -m 400 "$reuse_archive" "$candidate_archive"
  else
    docker save "$candidate_image_id" | gzip -1 > "$candidate_archive"
  fi
  candidate_archive_sha=$(sha256sum "$candidate_archive" | awk '{print $1}')
  [[ -z $reuse_sha || $candidate_archive_sha == "$reuse_sha" ]]
  candidate_size=$(stat -c '%s' "$candidate_archive")
  [[ "$candidate_size" =~ ^[1-9][0-9]*$ ]]
  pending_json=$(printf '%s' "$plan_before" | jq --slurpfile hooks "$hook_results_file" '[.pending[] | . as $item | ($hooks[0][.filename] // null) as $result | if $result == null then {filename,checksum} else {filename,checksum,preflight:true,postflight:true,hook_results:$result,rollback_policy:"coordinated_restore"} end]')
  {
    required_query_63=$(jq -r '.production_snapshot_sha256' "$manifest")
    # Only the watermark is used below. The full catalog and plan together
    # approach Linux's per-argument limit before the Gate can be assembled.
    required_query_64=$(jq -ecs 'if length == 1 and (.[0] | type == "object") then
      .[0] | {database_high_watermark} else error("invalid migration plan") end' "$state_dir/plan-before.json")
    jq -n --slurpfile m "$manifest" --slurpfile hooks "$hook_results_file" --slurpfile capacity "$migration_capacity_evidence" --arg image "$candidate_image_id" --arg archive "$candidate_archive_sha" --arg old_image_id "$old_image_id" --arg snapshot_sha "${required_query_63}" --argjson size "$candidate_size" --argjson pending "$pending_json" --argjson plan_before "${required_query_64}" --argjson vm_restore_verified "$vm_restore_verified" --argjson restore_points_verified "$restore_points_verified" \
    '{gate_version:2,profile_id:($m[0].profile|tonumber),manifest:$m[0],evidence:{candidate_image_id:$image,candidate_archive_sha256:$archive,candidate_size:$size,integration_verified:true,vm_restore_verified:$vm_restore_verified,vm_database_boundary:true,vm_redis_boundary:true,data_dev_boundary:true,production_current_image_id:$old_image_id,production_snapshot_sha256:$snapshot_sha,catalog_sha256:$m[0].catalog_sha256,checksum_policy_sha256:$m[0].checksum_policy_sha256,checksum_policy_version:"sub2api-migration-checksum-policy-v1",migration_evidence:{database_high_watermark:($plan_before.database_high_watermark // null),pending:$pending,existing_checksums_verified:true,isolated_upgrade_verified:true,final_schema_verified:true},release_policy:{canary_verified:"not_checked",restore_points_verified:$restore_points_verified}}}
    | ($m[0].migration_catalog | map(select(.filename == "285_upstream_null_rate_lifecycle.sql")) | first) as $lifecycle
    | if $lifecycle == null then . else .evidence.migration_evidence.migration_285 =
        ($hooks[0][$lifecycle.filename] + {checksum:$lifecycle.checksum}) end
    | ($m[0].migration_catalog | map(select(.filename == "297_upstream_cache_guard_account_scope.sql")) | first) as $account_scope
    | if $account_scope == null then . else .evidence.migration_evidence.migration_297 =
        ($hooks[0][$account_scope.filename] + {checksum:$account_scope.checksum}) end
    | ($m[0].migration_catalog | map(select(.filename == "298_group_scheduling_protection_policies.sql")) | first) as $protection
    | if $protection == null then . else .evidence.migration_evidence.migration_298 =
        ($hooks[0][$protection.filename] + {checksum:$protection.checksum}) end
    | ($m[0].migration_catalog | map(select(.filename == "299_upstream_cache_guard_revisions.sql")) | first) as $revisions
    | if $revisions == null then . else .evidence.migration_evidence.migration_299 =
        ($hooks[0][$revisions.filename] + {checksum:$revisions.checksum}) end
    | ($m[0].migration_catalog | map(select(.filename == "301_upstream_cache_guard_admissions.sql")) | first) as $admissions
    | if $admissions == null then . else .evidence.migration_evidence.migration_301 =
        ($hooks[0][$admissions.filename] + {checksum:$admissions.checksum}) end
    | if $capacity == [] then . elif ($capacity | length) == 1 then .evidence.migration_capacity = $capacity[0]
      else error("invalid VM migration capacity evidence") end'
  } > "$output_dir/gate.json"
  if [[ $bluegreen_drill == true ]]; then
    mark_v2_stage bluegreen_drill
    assert_old_image_protected
    drill_relative=.agents/skills/sub2api-production-deploy/scripts/release/bluegreen_vm.py
    drill_digest=$(sha256sum "$source_dir/$drill_relative")
    drill_expected=$(jq -er --arg path "$drill_relative" '.release_asset_sha256[$path]' "$manifest")
    [[ ${drill_digest%% *} == "$drill_expected" ]]
    drill_python=python3
    if [[ -x /opt/sub2api-deploy/bluegreen-venv/bin/python3 ]]; then
      drill_python=/opt/sub2api-deploy/bluegreen-venv/bin/python3
    fi
    "$drill_python" -IB "$source_dir/$drill_relative" "$output_dir/gate.json"
    assert_old_image_protected
    mark_v2_stage bluegreen_verified
  fi
  chmod 400 "$output_dir/gate.json"
  install -m 400 "$candidate_archive" "$output_dir/candidate.tar.gz"
  if [[ "$configured_profile" == true ]]; then
    gate_digest=$(sha256sum "$output_dir/gate.json")
    (umask 077; set -o noclobber; printf '%s\n' "${gate_digest%% *}" > "$state_dir/gate-contract-authorization")
    chmod 400 "$state_dir/gate-contract-authorization"
  fi
  /usr/local/libexec/sub2api-sign-gate "$output_dir/gate.json" "$output_dir/gate.sig"
  sha256sum "$output_dir/gate.json" "$output_dir/gate.sig" "$output_dir/candidate.tar.gz" > "$output_dir/SHA256SUMS"
  chmod 400 "$output_dir/gate.sig" "$candidate_archive" "$output_dir/SHA256SUMS"
  printf 'candidate_image_id=%s\ncandidate_archive_sha256=%s\n' "$candidate_image_id" "$candidate_archive_sha"
  if [[ "$recovery_gate_mode" != fast ]]; then
    mark_v2_stage old_image_tag_cleanup
    cleanup_old_image_tag
  fi
  exit 0
fi
[[ $release_id =~ ^(182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286)-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
[[ $profile == 182 || $profile == 187 || $profile == 191 || $profile == 192 || $profile == 194 || $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $profile == 240 || $profile == 241 || $profile == 242 || $profile == 243 || $profile == 244 || $profile == 245 || $profile == 246 || $profile == 247 || $profile == 248 || $profile == 249 || $profile == 250 || $profile == 251 || $profile == 252 || $profile == 253 || $profile == 254 || $profile == 255 || $profile == 256 || $profile == 257 || $profile == 258 || $profile == 259 || $profile == 260 || $profile == 261 || $profile == 262 || $profile == 263 || $profile == 264 || $profile == 265 || $profile == 266 || $profile == 267 || $profile == 268 || $profile == 269 || $profile == 270 || $profile == 271 || $profile == 272 || $profile == 273 || $profile == 274 || $profile == 275 || $profile == 276 || $profile == 277 || $profile == 278 || $profile == 279 || $profile == 280 || $profile == 281 || $profile == 282 || $profile == 283 || $profile == 284 || $profile == 285 || $profile == 286 ]]
[[ $release_id == "$profile-${commit:0:12}-"* ]]
{
  required_query_65=$(jq -er '.schema' "$manifest")
  [[ ${required_query_65} == 1 ]]
}
{
  required_query_66=$(jq -er '.version' "$manifest")
  [[ ${required_query_66} == "$version" ]]
}
layout_field=$(jq -er 'if has("release_asset_layout") then .release_asset_layout else "__missing__" end' "$manifest")
case "$layout_field" in
  __missing__)
    release_asset_layout=deploy-v1
    release_asset_pattern='^(deploy/(release\.py|release/([^/]+|trust/[^/]+|drverify/[^/]+)|maintenance/release/[^/]+|maintenance/181/(mask-backup-units|restore-backup-units)\.sh))$'
    migration_assertion_dir="$source_dir/deploy/maintenance/release"
    ;;
  skill-v1)
    release_asset_layout=skill-v1
    release_asset_pattern='^(\.agents/skills/sub2api-production-deploy/scripts/(release\.py|release/([^/]+|trust/[^/]+|drverify/[^/]+)|maintenance/release/[^/]+|maintenance/181/(mask-backup-units|restore-backup-units)\.sh|logging/release_logging/[^/]+|windows/[^/]+))$'
    migration_assertion_dir="$source_dir/.agents/skills/sub2api-production-deploy/scripts/maintenance/release"
    ;;
  *)
    exit 1
    ;;
esac
{
  required_query_67=$(jq -er '.migrations | length' "$manifest")
  required_query_68=$(jq -er '.migration_sha256 | length' "$manifest")
  [[ ${required_query_67} == ${required_query_68} ]]
}
jq -e '.migrations as $m | (.migration_sha256 | keys) == ($m | sort)' "$manifest" >/dev/null
if [[ $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  if [[ $profile == 232 ]]; then
    [[ $version == 0.1.173-baiyu ]]
    {
      required_query_69=$(jq -er '.migrations | length' "$manifest") || exit $?
      [[ ${required_query_69} == 49 ]]
    }
    expected_tail='216_channel_monitor_v2.sql|217_channel_monitor_mode.sql|218_channel_monitor_v2_ignored_error_categories.sql|219_channel_monitor_v2_seed_popular_models.sql|220_channel_monitor_v2_health_thresholds.sql|221_channel_monitor_v2_fixed_rollups.sql|222_channel_monitor_v2_rollup_permissions.sql|223_channel_monitor_v2_refresh_5m.sql|224_channel_monitor_v2_full_table_permissions.sql|225_channel_monitor_v2_default_ignore_and_cache.sql|226_channel_monitor_hide_throughput.sql|227_channel_monitor_v2_reset_factory_cache_thresholds.sql|228_channel_monitor_v2_privacy_defaults.sql|229_group_video_model_prices.sql|230_group_audio_voice_pricing.sql|231_group_search_price_per_1k.sql|232_clear_non_grok_video_generation_config.sql'
    {
      required_query_70=$(jq -er '.migrations[-17:] | join("|")' "$manifest") || exit $?
      [[ ${required_query_70} == "$expected_tail" ]]
    }
  elif [[ $profile == 233 || $profile == 234 ]]; then
    if [[ $profile == 233 ]]; then
      [[ $version == 0.1.173-baiyu ]]
    else
      [[ $version == 0.1.175-baiyu ]]
    fi
    {
      required_query_71=$(jq -er '.migrations | length' "$manifest") || exit $?
      [[ ${required_query_71} == 50 ]]
    }
    expected_tail='216_channel_monitor_v2.sql|217_channel_monitor_mode.sql|218_channel_monitor_v2_ignored_error_categories.sql|219_channel_monitor_v2_seed_popular_models.sql|220_channel_monitor_v2_health_thresholds.sql|221_channel_monitor_v2_fixed_rollups.sql|222_channel_monitor_v2_rollup_permissions.sql|223_channel_monitor_v2_refresh_5m.sql|224_channel_monitor_v2_full_table_permissions.sql|225_channel_monitor_v2_default_ignore_and_cache.sql|226_channel_monitor_hide_throughput.sql|227_channel_monitor_v2_reset_factory_cache_thresholds.sql|228_channel_monitor_v2_privacy_defaults.sql|229_group_video_model_prices.sql|230_group_audio_voice_pricing.sql|231_group_search_price_per_1k.sql|232_clear_non_grok_video_generation_config.sql|233_upstream_management.sql'
    {
      required_query_72=$(jq -er '.migrations[-18:] | join("|")' "$manifest") || exit $?
      [[ ${required_query_72} == "$expected_tail" ]]
    }
  elif [[ $profile == 235 || $profile == 236 ]]; then
    if [[ $profile == 235 ]]; then
      [[ $version == 0.1.176-baiyu ]]
    else
      [[ $version == 0.176-baiyu ]]
    fi
    {
      required_query_73=$(jq -er '.migrations | length' "$manifest") || exit $?
      [[ ${required_query_73} == 51 ]]
    }
    expected_tail='216_channel_monitor_v2.sql|217_channel_monitor_mode.sql|218_channel_monitor_v2_ignored_error_categories.sql|219_channel_monitor_v2_seed_popular_models.sql|220_channel_monitor_v2_health_thresholds.sql|221_channel_monitor_v2_fixed_rollups.sql|222_channel_monitor_v2_rollup_permissions.sql|223_channel_monitor_v2_refresh_5m.sql|224_channel_monitor_v2_full_table_permissions.sql|225_channel_monitor_v2_default_ignore_and_cache.sql|226_channel_monitor_hide_throughput.sql|227_channel_monitor_v2_reset_factory_cache_thresholds.sql|228_channel_monitor_v2_privacy_defaults.sql|229_group_video_model_prices.sql|230_group_audio_voice_pricing.sql|231_group_search_price_per_1k.sql|232_clear_non_grok_video_generation_config.sql|233_upstream_management.sql|234_group_model_pricing.sql'
    {
      required_query_74=$(jq -er '.migrations[-19:] | join("|")' "$manifest") || exit $?
      [[ ${required_query_74} == "$expected_tail" ]]
    }
elif [[ $profile == 237 || $profile == 238 || $profile == 239 || $profile == 240 || $profile == 241 ]]; then
    [[ $version == 0.1.177-baiyu ]]
    if [[ $profile == 237 ]]; then
      {
        required_query_75=$(jq -er '.migrations | length' "$manifest") || exit $?
        [[ ${required_query_75} == 53 ]]
      }
      expected_tail='233_upstream_management.sql|234_group_model_pricing.sql|235_group_usage_daily_rollups.sql|236_group_usage_rollup_timezone.sql'
      {
        required_query_76=$(jq -er '.migrations[-4:] | join("|")' "$manifest") || exit $?
        [[ ${required_query_76} == "$expected_tail" ]]
      }
    elif [[ $profile == 238 ]]; then
      {
        required_query_77=$(jq -er '.migrations | length' "$manifest") || exit $?
        [[ ${required_query_77} == 54 ]]
      }
      expected_tail='234_group_model_pricing.sql|235_group_usage_daily_rollups.sql|236_group_usage_rollup_timezone.sql|237_image_cost_routing.sql'
      {
        required_query_78=$(jq -er '.migrations[-4:] | join("|")' "$manifest") || exit $?
        [[ ${required_query_78} == "$expected_tail" ]]
      }
    elif [[ $profile == 239 ]]; then
      {
        required_query_79=$(jq -er '.migrations | length' "$manifest") || exit $?
        [[ ${required_query_79} == 56 ]]
      }
      expected_tail='235_group_usage_daily_rollups.sql|236_group_usage_rollup_timezone.sql|237_image_cost_routing.sql|238_upstream_account_lifecycle.sql|239_reconcile_non_grok_video_pricing.sql'
      {
        required_query_80=$(jq -er '.migrations[-5:] | join("|")' "$manifest") || exit $?
        [[ ${required_query_80} == "$expected_tail" ]]
      }
    elif [[ $profile == 240 ]]; then
      {
        required_query_81=$(jq -er '.migrations | length' "$manifest") || exit $?
        [[ ${required_query_81} == 58 ]]
      }
      expected_tail='237_image_cost_routing.sql|238_upstream_account_lifecycle.sql|239_reconcile_non_grok_video_pricing.sql|240_upstream_observation_preference.sql|241_precise_upstream_effective_rate.sql'
      {
        required_query_82=$(jq -er '.migrations[-5:] | join("|")' "$manifest") || exit $?
        [[ ${required_query_82} == "$expected_tail" ]]
      }
    else
      [[ $profile == 241 ]]
      [[ $version == 0.1.178-baiyu ]]
      {
        required_query_83=$(jq -er '.migrations | length' "$manifest") || exit $?
        [[ ${required_query_83} == 62 ]]
      }
      expected_tail='239_reconcile_non_grok_video_pricing.sql|240_upstream_observation_preference.sql|241_precise_upstream_effective_rate.sql|242_user_platform_quotas_add_cn_providers.sql|243_backfill_codex_fingerprint_seed.sql|244_channel_model_time_pricing.sql|245_channel_monitor_quota_mode.sql'
      {
        required_query_84=$(jq -er '.migrations[-7:] | join("|")' "$manifest") || exit $?
        [[ ${required_query_84} == "$expected_tail" ]]
      }
    fi
  fi
fi
release_profile=$profile
if [[ $profile == 241 ]]; then
  profile=240
fi
if [[ $profile == 240 ]]; then
  profile=239
fi
if [[ $profile == 239 ]]; then
  # Profile 239 inherits profile-238 and profile-237 assertions. Keep the
  # original profile for lifecycle migration checks below.
  profile=238
fi
if [[ $profile == 238 ]]; then
  # Profile 238 inherits every profile-237 semantic assertion; keep the
  # original profile for the new migration-specific checks below.
  profile=237
fi
{
  required_query_85=$(jq -er '.vm_identity' "$manifest")
  [[ ${required_query_85} == sub2api-dev ]]
}
{
  required_query_86=$(jq -er '.origin' "$manifest")
  [[ ${required_query_86} == https://github.com/baiyucraft/sub2api.git ]]
}
{
  required_query_87=$(jq -er '.vm_validator_sha256' "$manifest")
  required_query_88=$(sha256sum "$0" | awk '{print $1}')
  [[ ${required_query_87} == "${required_query_88}" ]]
}
{
  required_query_89=$(jq -er '.vm_gate_signer_sha256' "$manifest")
  required_query_90=$(sha256sum /usr/local/libexec/sub2api-sign-gate | awk '{print $1}')
  [[ ${required_query_89} == "${required_query_90}" ]]
}
{
  required_query_91=$(jq -er '.vm_dr_signer_sha256' "$manifest")
  required_query_92=$(sha256sum /usr/local/libexec/sub2api-sign-dr-evidence | awk '{print $1}')
  [[ ${required_query_91} == "${required_query_92}" ]]
}
for release_asset in "$0" /usr/local/libexec/sub2api-sign-gate /usr/local/libexec/sub2api-sign-dr-evidence; do
  {
    required_query_93=$(stat -c '%U:%G:%a' "$release_asset")
    [[ -f $release_asset && ! -L $release_asset && ${required_query_93} == root:root:700 ]]
  }
done
state_dir="$state_root/$release_id"
[[ $output_dir == "$state_dir/output" ]]
[[ ! -e $state_dir && ! -L $state_dir ]]
install -d -m 700 "$state_root"
exec 9>"$state_root/release.lock"
flock -n 9
install -d -m 700 "$state_dir" "$state_dir/backup" "$output_dir"
: > "$state_dir/validator.stderr"
chmod 600 "$state_dir/validator.stderr"
exec 2>"$state_dir/validator.stderr"
install -m 400 "$manifest" "$state_dir/manifest.json"
manifest="$state_dir/manifest.json"
mark_stage() {
  printf '%s\n' "$1" > "$state_dir/stage.tmp"
  mv -T -- "$state_dir/stage.tmp" "$state_dir/stage"
}
mark_stage preflight

cd "$source_dir"
[[ -f .sub2api-deploy-worktree ]]
{
  required_query_94=$(git remote get-url origin)
  [[ ${required_query_94} == https://github.com/baiyucraft/sub2api.git ]]
}
worktree_status=$(git status --porcelain --untracked-files=all)
filtered_status=$(printf '%s\n' "$worktree_status" | awk '$0 != "?? .sub2api-deploy-worktree" && length($0)')
[[ -z $filtered_status ]]
git fetch origin +main:refs/remotes/origin/main >/dev/null 2>&1
{
  required_query_95=$(git rev-parse origin/main)
  [[ ${required_query_95} == "$commit" ]]
}
git reset --hard "$commit" >/dev/null
jq -r '.release_asset_sha256 | to_entries[] | [.key,.value] | @tsv' "$manifest" > "$state_dir/release-assets-inventory.tsv"
while IFS=$'\t' read -r relative expected; do
  [[ $relative =~ $release_asset_pattern ]]
  [[ -f $source_dir/$relative && ! -L $source_dir/$relative ]]
  {
    required_query_96=$(sha256sum "$source_dir/$relative" | awk '{print $1}') || exit $?
    [[ ${required_query_96} == "$expected" ]]
  }
done < "$state_dir/release-assets-inventory.tsv"
bash "$source_dir/.agents/skills/sub2api-production-deploy/scripts/tests/release/compose-contract-integration.sh" >/dev/null
if [[ $release_asset_layout == skill-v1 ]]; then
  source "$migration_assertion_dir/compose-contract.sh"
fi
[[ -d $data_dir && ! -L $data_dir ]]
old_image_id=$(docker inspect -f '{{.Image}}' sub2api-dev)
old_image_ref=$(docker inspect -f '{{.Config.Image}}' sub2api-dev)
{
  required_query_97=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' sub2api-dev)
  [[ ${required_query_97} == healthy ]]
}
compat_image_id=$old_image_id
if [[ $profile == 215 ]]; then
  compat_merge_commit=$(git rev-list --first-parent --merges -n 1 "$commit")
  [[ $compat_merge_commit =~ ^[0-9a-f]{40}$ ]]
  compat_commit=$(git rev-parse "$compat_merge_commit^1")
  [[ $compat_commit =~ ^[0-9a-f]{40}$ ]]
  compat_tag="sub2api:baiyu-0.1.171-baiyu-$compat_commit"
  compat_image_id=$(docker image inspect -f '{{.Id}}' "$compat_tag")
  [[ $compat_image_id =~ ^sha256:[0-9a-f]{64}$ ]]
fi
if [[ $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  compat_version=$(jq -er '.compatibility_version' "$manifest")
  compat_commit=$(jq -er '.compatibility_commit' "$manifest")
  expected_compat_image_id=$(jq -er '.compatibility_image_id' "$manifest")
  [[ $compat_version == 0.1.172-baiyu ]]
  [[ $compat_commit == 74e47e67205084750ccd994c331ead328e4ce35b ]]
  [[ $expected_compat_image_id == sha256:cd3dff0ce18762d7faa9d4a4492eb770b616f9b01b66256ce6280c2f4855abd6 ]]
  compat_tag="sub2api:baiyu-$compat_version-$compat_commit"
  compat_image_id=$(docker image inspect -f '{{.Id}}' "$compat_tag")
  [[ $compat_image_id == "$expected_compat_image_id" ]]
fi
extract_config() {
  local section=$1 field=$2
  sed -n "/^${section}:/,/^[^[:space:]]/p" "$data_dir/config.yaml" | sed -n "s/^[[:space:]]*${field}:[[:space:]]*//p" | head -n1 | tr -d '"'
}
db_host=$(extract_config database host)
redis_host=$(extract_config redis host)
server_port=$(extract_config server port)
[[ $db_host =~ ^(127\.0\.0\.1|localhost)$ ]]
[[ $redis_host =~ ^(127\.0\.0\.1|localhost)$ ]]
[[ $server_port =~ ^[0-9]+$ ]]
{
  required_query_98=$(ss -ltn | awk '$4 ~ /:5432$/ {n++} END{print n+0}')
  [[ ${required_query_98} -ge 1 ]]
}
{
  required_query_99=$(ss -ltn | awk '$4 ~ /:6379$/ {n++} END{print n+0}')
  [[ ${required_query_99} -ge 1 ]]
}

free_before=$(df -PB1 /var/lib/docker 2>/dev/null | awk 'NR==2{print $4}' || df -PB1 / | awk 'NR==2{print $4}')
database_size=$(docker exec sub2api-postgres sh -lc \
  'psql -X -A -t -U "${POSTGRES_USER:-postgres}" -d postgres -c "SELECT pg_database_size('"'"'sub2api_dev'"'"')"' \
  | tr -d '\r')
current_image_size=$(docker image inspect -f '{{.Size}}' "$old_image_id" 2>/dev/null) || current_image_size=
if [[ ! $current_image_size =~ ^[0-9]+$ ]]; then
  current_image_size=$(docker inspect --size -f '{{.SizeRootFs}}' sub2api-dev 2>/dev/null)
fi
[[ $current_image_size =~ ^[0-9]+$ && $current_image_size -gt 0 ]]
required_before=$((database_size * 2 + current_image_size * 2 + 1073741824))
[[ $free_before -gt $required_before ]]
preexisting_tag_image=$(image_id_for_tag "$tag")
cleanup_candidate_tag() {
  local current_tag_image
  current_tag_image=$(image_id_for_tag "$tag") || return $?
  if [[ -n $current_tag_image && $current_tag_image != "$preexisting_tag_image" ]]; then
    docker image rm "$tag" >/dev/null 2>&1 || true
    docker image rm "$current_tag_image" >/dev/null 2>&1 || true
  fi
  if [[ -n $preexisting_tag_image ]] && docker image inspect "$preexisting_tag_image" >/dev/null 2>&1; then
    docker tag "$preexisting_tag_image" "$tag" >/dev/null 2>&1 || true
  fi
}
on_build_failure() {
  code=$?
  trap - ERR INT TERM
  printf '%s\n' "$build_stage" > "$state_dir/failure-category"
  build_failure_code=${VM_BUILD_FAILURE_CODE:-build_unknown}
  [[ $build_failure_code != none ]] || build_failure_code=build_unknown
  printf '%s\n' "$build_failure_code" > "$state_dir/build-failure-code"
  chmod 400 "$state_dir/build-failure-code"
  record_vm_build_failure_details "$state_dir"
  rm -f "$state_dir/candidate.tar.gz"
  cleanup_candidate_tag
  exit "$code"
}
trap on_build_failure ERR INT TERM
export DOCKER_BUILDKIT=1
build_stage=build_dependencies
mark_stage "$build_stage"
load_vm_build_helper
install -d -m 700 "$state_dir/build-dependencies"
prepare_vm_build_proof "$state_dir/build-dependencies"
build_stage=candidate_build
mark_stage "$build_stage"
build_log="$state_dir/build.log"
required_query_100=$(date -u +%Y-%m-%dT%H:%M:%SZ)
vm_build_candidate "$build_log" \
  --build-arg COMMIT="$commit" --build-arg VERSION="$version" \
  --build-arg DATE="${required_query_100}" -t "$tag" .
candidate_image_id=$(docker image inspect -f '{{.Id}}' "$tag")
candidate_size=$(docker image inspect -f '{{.Size}}' "$tag")
[[ $candidate_image_id =~ ^sha256:[0-9a-f]{64}$ ]]
free_after_build=$(df -PB1 /var/lib/docker 2>/dev/null | awk 'NR==2{print $4}' || df -PB1 / | awk 'NR==2{print $4}')
required_free=$((database_size * 2 + candidate_size + 1073741824))
[[ $free_after_build -gt $required_free ]]
trap - ERR INT TERM
probe_suffix=$(printf '%s' "$release_id" | sha256sum | awk '{print $1}')
probe_db="sub2api_probe_${probe_suffix:0:24}"
probe_dir="$state_dir/probe-data"
probe_redis="sub2api-probe-redis-${probe_suffix:0:12}"
probe_app="sub2api-probe-app-${probe_suffix:0:12}"
old_probe_app="sub2api-probe-old-${probe_suffix:0:12}"
probe_network="sub2api-probe-net-${probe_suffix:0:12}"
redis_image=$(docker inspect -f '{{.Config.Image}}' sub2api-redis)
probe_database_created=false
probe_network_created=false
probe_postgres_connected=false
probe_redis_created=false
probe_app_created=false
old_probe_app_created=false
probe_redis_id=
probe_app_id=
old_probe_app_id=
create_probe_database() {
  docker exec -i -e DB_OWNER="$database_owner" sub2api-postgres sh -lc 'psql -X -v ON_ERROR_STOP=1 -v db_owner="$DB_OWNER" -U "${POSTGRES_USER:-postgres}" -d postgres' >/dev/null <<SQL
SELECT format('CREATE DATABASE %I OWNER %I', '$probe_db', :'db_owner') \gexec
SQL
}
cleanup_probe() {
  if [[ $probe_app_created == true ]]; then docker rm -f -v "$probe_app_id" >/dev/null 2>&1 || true; fi
  if [[ $old_probe_app_created == true ]]; then docker rm -f -v "$old_probe_app_id" >/dev/null 2>&1 || true; fi
  if [[ $probe_redis_created == true ]]; then docker rm -f -v "$probe_redis_id" >/dev/null 2>&1 || true; fi
  if [[ $probe_postgres_connected == true ]]; then docker network disconnect "$probe_network" sub2api-postgres >/dev/null 2>&1 || true; fi
  if [[ $probe_network_created == true ]]; then docker network rm "$probe_network" >/dev/null 2>&1 || true; fi
  if [[ $probe_database_created == true ]]; then
    docker exec sub2api-postgres sh -lc "dropdb --if-exists -U \"\${POSTGRES_USER:-postgres}\" $probe_db" >/dev/null 2>&1 || true
  fi
  rm -rf "$probe_dir" "$state_dir/probe.dump" "$state_dir/probe-connection" "$state_dir/probe-vm-environment.json"
}
on_failure() {
  code=$?
  failed_line=${1:-0}
  trap - ERR INT TERM
  [[ $failed_line =~ ^[0-9]+$ ]] || failed_line=0
  category=unknown
  current_stage=$(<"$state_dir/stage")
  if [[ $current_stage == probe_config_identity ]]; then
    category=probe_config_identity
  fi
  if [[ $current_stage == migration_assertion_* || $current_stage == runtime_assertion_* ]]; then
    category=$current_stage
  fi
  if [[ $current_stage == old_image_compatibility_* ]]; then
    category=$current_stage
  fi
  if [[ $current_stage == candidate_health || $current_stage == candidate_background_activation ]]; then
    category=$current_stage
  fi
  if [[ $current_stage == old_image_compatibility_auth && -f $state_dir/old-image-auth-status ]]; then
    old_image_auth_status=$(<"$state_dir/old-image-auth-status")
    [[ $old_image_auth_status =~ ^[0-9]{3}$ ]] && category="old_image_compatibility_auth_http_$old_image_auth_status"
  fi
  if [[ -f $state_dir/migrate-candidate.log ]]; then
    category=migration_other
    grep -qi 'migration 182:' "$state_dir/migrate-candidate.log" && category=migration_182_semantic
    grep -qi 'migration 195:' "$state_dir/migrate-candidate.log" && category=migration_195_semantic
    failed_migration=$(sed -n 's/.*apply migration \([0-9][0-9a-z]*\)_[^:]*:.*/\1/p' "$state_dir/migrate-candidate.log" | head -n1)
    [[ -z $failed_migration || $failed_migration =~ ^[0-9][0-9a-z]*$ ]] || failed_migration=
    [[ -n $failed_migration ]] && category="migration_file_$failed_migration"
    grep -qi 'relation .*group_rate_snapshots.* does not exist' "$state_dir/migrate-candidate.log" && category=migration_missing_group_rate_snapshots
    grep -qi 'relation .*groups.* does not exist' "$state_dir/migrate-candidate.log" && category=migration_missing_groups
    grep -qi 'relation .*timezone_lock.* does not exist' "$state_dir/migrate-candidate.log" && category=migration_missing_timezone_lock
    grep -qi 'function pg_advisory_xact_lock.* does not exist' "$state_dir/migrate-candidate.log" && category=migration_missing_advisory_function
    grep -qi 'column .*timezone.* does not exist' "$state_dir/migrate-candidate.log" && category=migration_missing_timezone_column
    timezone_length=$(sed -n 's/.*timezone_len=\([0-9][0-9]*\).*/\1/p' "$state_dir/migrate-candidate.log" | head -n1)
    timezone_sha=$(sed -n 's/.*timezone_sha=\([0-9a-f][0-9a-f]*\).*/\1/p' "$state_dir/migrate-candidate.log" | head -n1)
    [[ -z $timezone_length || $timezone_length =~ ^[0-9]+$ ]] || timezone_length=
    [[ -z $timezone_sha || $timezone_sha =~ ^[0-9a-f]{12}$ ]] || timezone_sha=
    grep -qi 'Failed to load migration config' "$state_dir/migrate-candidate.log" && category=migration_config
    grep -qi 'create schema_migrations\|check schema_migrations\|list migrations' "$state_dir/migrate-candidate.log" && category=migration_runner_init
    grep -qi 'acquire migrations lock\|release migrations lock' "$state_dir/migrate-candidate.log" && category=migration_advisory_lock
    grep -qi 'invalid timezone\|ensure group rate timezone snapshots' "$state_dir/migrate-candidate.log" && category=migration_timezone
    grep -qi 'invalid timezone .*unknown time zone' "$state_dir/migrate-candidate.log" && category=migration_go_timezone
    grep -qi 'invalid value for parameter .*TimeZone\|unrecognized configuration parameter .*TimeZone' "$state_dir/migrate-candidate.log" && category=migration_database_timezone
    grep -qi 'group rate snapshot' "$state_dir/migrate-candidate.log" && category=migration_group_rate_snapshot
    grep -qi 'checksum' "$state_dir/migrate-candidate.log" && category=migration_checksum
    grep -qi 'already exists\|duplicate' "$state_dir/migrate-candidate.log" && category=migration_duplicate
    grep -qi 'does not exist\|undefined' "$state_dir/migrate-candidate.log" && category=migration_missing_object
    grep -qi 'constraint\|violat' "$state_dir/migrate-candidate.log" && category=migration_constraint
    grep -qi 'syntax' "$state_dir/migrate-candidate.log" && category=migration_syntax
    grep -qi 'permission denied\|must be owner' "$state_dir/migrate-candidate.log" && category=migration_permission
    grep -qi 'connection refused\|no such host\|dial tcp' "$state_dir/migrate-candidate.log" && category=migration_connection
    grep -qi 'timeout\|deadline exceeded' "$state_dir/migrate-candidate.log" && category=migration_timeout
    migration_sqlstate=$(sed -n 's/.*sqlstate=\([0-9A-Z][0-9A-Z]*\).*/\1/p' "$state_dir/migrate-candidate.log" | head -n1)
    [[ -z $migration_sqlstate || $migration_sqlstate =~ ^[0-9A-Z]{5}$ ]] || migration_sqlstate=
    [[ -n $migration_sqlstate ]] && category="migration_sqlstate_$migration_sqlstate"
    if [[ $category == migration_timezone || $category == migration_group_rate_snapshot ]] && [[ -n $timezone_length && -n $timezone_sha ]]; then
      category="migration_timezone_${timezone_length}_$timezone_sha"
    fi
    chmod 400 "$state_dir/migrate-candidate.log" || true
  fi
  if [[ -f $state_dir/stage && ( $(<"$state_dir/stage") == candidate_health || $(<"$state_dir/stage") == candidate_background_activation ) ]] && docker inspect "$probe_app" >/dev/null 2>&1; then
    probe_log="$state_dir/probe-app.log"
    docker logs --tail 300 "$probe_app" > "$probe_log" 2>&1 || true
    grep -qi 'permission denied' "$probe_log" && category=permission
    grep -qi 'connection refused\|no such host\|dial tcp' "$probe_log" && category=connection
    grep -qi 'redis' "$probe_log" && category=redis
    # Only classify database failures when an error-like token is present on
    # the same log line. Ordinary startup messages mentioning the database
    # must not mask the real candidate stage (for example activation timeout).
    grep -Eiq '(error|failed|fatal|panic).*(database|postgres)|(database|postgres).*(error|failed|fatal|panic)' "$probe_log" && category=database
    grep -qi 'address already in use' "$probe_log" && category=port_conflict
    grep -qi 'panic\|fatal' "$probe_log" && category=fatal
    chmod 400 "$probe_log" || true
  fi
  if [[ -f $state_dir/stage && $(<"$state_dir/stage") == candidate_background_activation ]]; then
    if [[ -f ${activation_headers:-} && ! -L ${activation_headers:-} ]]; then
      cp -- "$activation_headers" "$state_dir/candidate-background-headers"
      chmod 400 "$state_dir/candidate-background-headers" || true
      if grep -Eiq '^x-sub2api-background-failure:[[:space:]]*[a-z0-9_]+[[:space:]]*$' "$activation_headers"; then
        sed -nE 's/^x-sub2api-background-failure:[[:space:]]*([a-z0-9_]+)[[:space:]]*$/\1/ip' "$activation_headers" | head -n1 > "$state_dir/candidate-background-header-failure"
        chmod 400 "$state_dir/candidate-background-header-failure" || true
      fi
    fi
    marker_source=
    if docker inspect "$probe_app" >/dev/null 2>&1; then
      marker_source=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Source}}{{end}}{{end}}' "$probe_app" 2>/dev/null)
    fi
    if [[ -n $marker_source && -f $marker_source/.sub2api-active-instance && ! -L $marker_source/.sub2api-active-instance ]]; then
      cp -- "$marker_source/.sub2api-active-instance" "$state_dir/candidate-activation-marker"
      chmod 400 "$state_dir/candidate-activation-marker" || true
    fi
    if [[ -n $marker_source ]]; then
      marker_exists=false
      [[ -f $marker_source/.sub2api-active-instance && ! -L $marker_source/.sub2api-active-instance ]] && marker_exists=true
      printf 'source_kind=%s marker_exists=%s\n' \
        "$(case "$marker_source" in "$probe_dir") printf expected;; /opt/sub2api-deploy/release-gates/*) printf release_gate;; *) printf other;; esac)" \
        "$marker_exists" > "$state_dir/candidate-marker-location"
      chmod 400 "$state_dir/candidate-marker-location" || true
    fi
  fi
  printf '%s\n' "$category" > "$state_dir/failure-category"
  printf '%s\n' "$failed_line" > "$state_dir/failure-line"
  chmod 400 "$state_dir/failure-category" "$state_dir/failure-line" || true
  if [[ -f $state_dir/validator.stderr && ! -L $state_dir/validator.stderr ]]; then
    chmod 400 "$state_dir/validator.stderr" || true
  fi
  cleanup_probe
  rm -f "$state_dir/candidate.tar.gz"
  cleanup_candidate_tag
  exit "$code"
}
trap 'on_failure $LINENO' ERR INT TERM

mark_stage isolated_database
install -d -m 700 "$probe_dir"
docker network create "$probe_network" >/dev/null 2>&1
probe_network_created=true
docker network connect --alias sub2api-postgres "$probe_network" sub2api-postgres >/dev/null 2>&1
probe_postgres_connected=true
cp -a "$data_dir/." "$probe_dir/"
mark_stage probe_config_identity
prepare_probe_connection
database_owner=$probe_role
mark_stage isolated_database
docker exec sub2api-postgres sh -lc 'pg_dump -Fc -Z 1 -U "${POSTGRES_USER:-postgres}" -d sub2api_dev' > "$state_dir/probe.dump"
create_probe_database
probe_database_created=true
restore_probe_database "$probe_db" "$database_owner" < "$state_dir/probe.dump" >/dev/null 2>&1

mark_stage isolated_redis
probe_redis_id=$(docker create --name "$probe_redis" --network "$probe_network" --network-alias probe-redis --tmpfs /data:rw,nosuid "$redis_image" redis-server --save '' --appendonly no 2>/dev/null)
[[ $probe_redis_id =~ ^[0-9a-f]{64}$ ]]
probe_redis_created=true
docker start "$probe_redis_id" >/dev/null 2>&1
wait_for_redis_ready "$probe_redis" 180 "$state_dir/redis-probe-diagnostics"

mark_stage migrate_candidate
probe_timezone=$(sed -n 's/^timezone:[[:space:]]*//p' "$probe_dir/config.yaml" | head -n1 | tr -d '"\r')
[[ $probe_timezone =~ ^UTC$|^[a-zA-Z_+-]+(/[a-zA-Z0-9_+-]+)+$ ]]
docker run --rm --entrypoint sh -e PROBE_TIMEZONE="$probe_timezone" "$candidate_image_id" -lc 'test -f "/usr/share/zoneinfo/$PROBE_TIMEZONE"' >/dev/null 2>&1
fixture_rejected=false
restore_completed=false
clean_preflight=false
verified_replay=false
verified_low_watermark_rejected=false
managed_monitor_key_names_verified=false
reasoning_effort_policy_verified=false
alipay_mobile_precreate_migration_verified=false
group_auth_cache_image_generation_verified=false
composite_model_routes_verified=false
session_id_columns_verified=false
live_request_type_verified=false
group_allow_live_verified=false
email_alias_index_verified=false
live_runtime_capability_verified=false
passkey_schema_verified=false
user_usage_aggregation_schema_verified=false
group_profit_control_schema_verified=false
group_profit_auth_cache_trigger_verified=false
usage_log_upstream_model_columns_verified=false
usage_log_upstream_model_mismatch_index_verified=false
channel_monitor_v2_schema_verified=false
channel_monitor_v2_defaults_verified=false
group_media_pricing_schema_verified=false
group_media_auth_cache_trigger_verified=false
migration_232_data_plan_verified=false
migration_232_postflight_verified=false
migration_233_preflight_verified=false
migration_235_schema_verified=false
migration_236_schema_verified=false
migration_237_schema_verified=false
migration_238_schema_verified=false
migration_239_schema_verified=false
 migration_240_schema_verified=false
 migration_241_schema_verified=false
 migration_242_schema_verified=false
 migration_243_schema_verified=false
 migration_244_schema_verified=false
 migration_245_schema_verified=false
migration_233_postflight_verified=false
migration_234_preflight_verified=false
migration_235_preflight_verified=false
migration_236_preflight_verified=false
migration_237_preflight_verified=false
migration_238_preflight_verified=false
migration_239_preflight_verified=false
 migration_240_preflight_verified=false
 migration_241_preflight_verified=false
 migration_242_preflight_verified=false
 migration_243_preflight_verified=false
 migration_244_preflight_verified=false
 migration_245_preflight_verified=false
vm_old_image_compatibility_verified=false
migration_211_status=not_applicable
migration_212_status=not_applicable
migration_214_status=not_applicable
migration_215_status=not_applicable
migration_216_status=not_applicable
migration_217_status=not_applicable
migration_218_status=not_applicable
migration_219_status=not_applicable
migration_220_status=not_applicable
migration_221_status=not_applicable
migration_222_status=not_applicable
migration_223_status=not_applicable
migration_224_status=not_applicable
migration_225_status=not_applicable
migration_226_status=not_applicable
migration_227_status=not_applicable
migration_228_status=not_applicable
migration_229_status=not_applicable
migration_230_status=not_applicable
migration_231_status=not_applicable
migration_232_status=not_applicable
migration_233_status=not_applicable
migration_234_status=not_applicable
migration_237_status=not_applicable
migration_238_status=not_applicable
migration_239_status=not_applicable
migration_240_status=not_applicable
migration_241_status=not_applicable
 migration_242_status=not_applicable
 migration_243_status=not_applicable
 migration_244_status=not_applicable
 migration_245_status=not_applicable
if [[ $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_212_status
  profile_212_migration_status() {
    local filename=$1 migration_number expected actual command_status
    migration_number=${filename%%_*}
    mark_stage "migration_assertion_status_${migration_number}"
    if expected=$(jq -er --arg filename "$filename" '.migration_sha256[$filename]' "$manifest"); then
      command_status=0
    else
      command_status=$?
    fi
    if [[ $command_status != 0 || ! $expected =~ ^[0-9a-f]{64}$ ]]; then
      mark_stage "migration_assertion_status_manifest_${migration_number}"
      return 1
    fi
    if actual=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT checksum FROM schema_migrations WHERE filename='$filename'\"" 2>/dev/null | tr -d '\r\n'); then
      command_status=0
    else
      command_status=$?
    fi
    if [[ $command_status != 0 ]]; then
      mark_stage "migration_assertion_status_query_${migration_number}"
      return 1
    fi
    if [[ -z $actual ]]; then
      printf 'absent\n'
    else
      if [[ ! $actual =~ ^[0-9a-f]{64}$ || $actual != "$expected" ]]; then
        mark_stage "migration_assertion_status_checksum_${migration_number}"
        return 1
      fi
      printf 'verified\n'
    fi
  }
  migration_211_status=$(profile_212_migration_status 211_group_profit_control.sql)
  migration_212_status=$(profile_212_migration_status 212_group_profit_control_auth_cache_invalidation.sql)
fi
if [[ $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  migration_214_status=$(profile_212_migration_status 214_add_usage_log_upstream_response_model.sql)
  migration_215_status=$(profile_212_migration_status 215_add_usage_log_upstream_model_mismatch_index_notx.sql)
fi
if [[ $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  migration_216_status=$(profile_212_migration_status 216_channel_monitor_v2.sql)
  migration_217_status=$(profile_212_migration_status 217_channel_monitor_mode.sql)
  migration_218_status=$(profile_212_migration_status 218_channel_monitor_v2_ignored_error_categories.sql)
  migration_219_status=$(profile_212_migration_status 219_channel_monitor_v2_seed_popular_models.sql)
  migration_220_status=$(profile_212_migration_status 220_channel_monitor_v2_health_thresholds.sql)
  migration_221_status=$(profile_212_migration_status 221_channel_monitor_v2_fixed_rollups.sql)
  migration_222_status=$(profile_212_migration_status 222_channel_monitor_v2_rollup_permissions.sql)
  migration_223_status=$(profile_212_migration_status 223_channel_monitor_v2_refresh_5m.sql)
  migration_224_status=$(profile_212_migration_status 224_channel_monitor_v2_full_table_permissions.sql)
  migration_225_status=$(profile_212_migration_status 225_channel_monitor_v2_default_ignore_and_cache.sql)
  migration_226_status=$(profile_212_migration_status 226_channel_monitor_hide_throughput.sql)
  migration_227_status=$(profile_212_migration_status 227_channel_monitor_v2_reset_factory_cache_thresholds.sql)
  migration_228_status=$(profile_212_migration_status 228_channel_monitor_v2_privacy_defaults.sql)
  migration_229_status=$(profile_212_migration_status 229_group_video_model_prices.sql)
  migration_230_status=$(profile_212_migration_status 230_group_audio_voice_pricing.sql)
  migration_231_status=$(profile_212_migration_status 231_group_search_price_per_1k.sql)
  migration_232_status=$(profile_212_migration_status 232_clear_non_grok_video_generation_config.sql)
fi
if [[ $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  migration_233_status=$(profile_212_migration_status 233_upstream_management.sql)
fi
if [[ $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  migration_234_status=$(profile_212_migration_status 234_group_model_pricing.sql)
fi
if [[ $profile == 237 ]]; then
  migration_235_status=$(profile_212_migration_status 235_group_usage_daily_rollups.sql)
  migration_236_status=$(profile_212_migration_status 236_group_usage_rollup_timezone.sql)
fi
if [[ $release_profile == 238 || $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  migration_237_status=$(profile_212_migration_status 237_image_cost_routing.sql)
fi
if [[ $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  migration_238_status=$(profile_212_migration_status 238_upstream_account_lifecycle.sql)
  migration_239_status=$(profile_212_migration_status 239_reconcile_non_grok_video_pricing.sql)
  if [[ $release_profile == 240 || $release_profile == 241 ]]; then
    migration_240_status=$(profile_212_migration_status 240_upstream_observation_preference.sql)
    migration_241_status=$(profile_212_migration_status 241_precise_upstream_effective_rate.sql)
    if [[ $release_profile == 241 ]]; then
      migration_242_status=$(profile_212_migration_status 242_user_platform_quotas_add_cn_providers.sql)
      migration_243_status=$(profile_212_migration_status 243_backfill_codex_fingerprint_seed.sql)
      migration_244_status=$(profile_212_migration_status 244_channel_model_time_pricing.sql)
      migration_245_status=$(profile_212_migration_status 245_channel_monitor_quota_mode.sql)
    fi
  fi
fi
if [[ $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_195_fixture
  migration_195_context="$state_dir/migration-195-context.sh"
  printf 'profile=%q\nrelease_profile=%q\nstate_dir=%q\n' "$profile" "$release_profile" "$state_dir" > "$migration_195_context"
  chmod 400 "$migration_195_context"
  fixture_key_id=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT k.id FROM upstream_keys k JOIN accounts a ON a.upstream_key_id=k.id WHERE k.rate_multiplier IS NOT NULL ORDER BY k.id LIMIT 1\"")
  [[ $fixture_key_id =~ ^[0-9]+$ ]]
  fixture_key_hash=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT md5(row_to_json(k)::text) FROM upstream_keys k WHERE id=$fixture_key_id\"")
  [[ $fixture_key_hash =~ ^[0-9a-f]{32}$ ]]
  docker exec sub2api-postgres sh -lc "psql -X -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"UPDATE upstream_keys SET rate_multiplier=NULL WHERE id=$fixture_key_id\"" >/dev/null
  if ASSERT_CONTEXT_FILE="$migration_195_context" ASSERT_CONFIG_FILE="$probe_dir/config.yaml" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS=absent RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-195-assert.sh" preflight >/dev/null 2>&1; then
    false
  fi
  fixture_rejected=true
  docker exec sub2api-postgres sh -lc "dropdb -U \"\${POSTGRES_USER:-postgres}\" $probe_db" >/dev/null 2>&1
  probe_database_created=false
  create_probe_database
  probe_database_created=true
  restore_probe_database "$probe_db" "$database_owner" < "$state_dir/probe.dump" >/dev/null 2>&1
  {
    required_query_101=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT to_regclass('public.accounts') IS NOT NULL AND to_regclass('public.upstream_keys') IS NOT NULL\"") || exit $?
    [[ ${required_query_101} == t ]]
  }
  {
    required_query_102=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT md5(row_to_json(k)::text) FROM upstream_keys k WHERE id=$fixture_key_id\"") || exit $?
    [[ ${required_query_102} == "$fixture_key_hash" ]]
  }
  restore_completed=true
  probe_migration_195_recorded=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FROM schema_migrations WHERE filename='195_upstream_scheduling_monitor_rates.sql'\"" | tr -d '\r')
  [[ $probe_migration_195_recorded =~ ^[01]$ ]]
  migration_195_status=absent
  if [[ $probe_migration_195_recorded == 1 ]]; then
    docker exec -i sub2api-postgres sh -lc "psql -X -q -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db" >/dev/null <<'SQL'
WITH expected_accounts AS (
  SELECT COALESCE(jsonb_agg(id ORDER BY id), '[]'::jsonb) AS ids,
         COUNT(*) AS affected
    FROM accounts
   WHERE deleted_at IS NULL
     AND upstream_key_id IS NOT NULL
)
INSERT INTO scheduler_outbox (event_type, payload)
SELECT 'account_bulk_changed', jsonb_build_object('account_ids', expected_accounts.ids)
  FROM expected_accounts
 WHERE expected_accounts.affected > 0
   AND NOT EXISTS (
     SELECT 1
       FROM scheduler_outbox
      WHERE event_type = 'account_bulk_changed'
        AND payload->'account_ids' = expected_accounts.ids
   );
SQL
    probe_outbox_highwater=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COALESCE(MAX(id),0) FROM scheduler_outbox\"" | tr -d '\r')
    [[ $probe_outbox_highwater =~ ^[0-9]+$ ]]
    docker exec "$probe_redis" redis-cli SET sched:v2:outbox:watermark "$probe_outbox_highwater" >/dev/null
    migration_195_status=verified
  fi
  ASSERT_CONTEXT_FILE="$migration_195_context" ASSERT_CONFIG_FILE="$probe_dir/config.yaml" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS="$migration_195_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-195-assert.sh" preflight >/dev/null
  clean_preflight=true
  cp "$state_dir/migration-195-data-plan.sha256" "$state_dir/fake-recovery.sha256"
  printf '%s  recovery-point.age\n' "$(<"$state_dir/fake-recovery.sha256")" > "$state_dir/recovery-point.age.sha256"
  ASSERT_CONTEXT_FILE="$migration_195_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS="$migration_195_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-195-assert.sh" bind >/dev/null
fi
if [[ $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  docker exec sub2api-postgres sh -lc "psql -X -q -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"INSERT INTO settings (key,value,updated_at) VALUES ('ALIPAY_MOBILE_PRECREATE_DEEP_LINK','true',NOW()) ON CONFLICT (key) DO UPDATE SET value='true',updated_at=NOW()\"" >/dev/null
fi
if [[ $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  migration_232_context="$state_dir/migration-232-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$profile" "$state_dir" > "$migration_232_context"
  chmod 400 "$migration_232_context"
  if [[ $migration_232_status == absent ]]; then
    fixture_group_id=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT id FROM groups WHERE platform IS DISTINCT FROM 'grok' AND platform IS DISTINCT FROM 'composite' ORDER BY id LIMIT 1\"")
    [[ $fixture_group_id =~ ^[1-9][0-9]*$ ]]
    docker exec sub2api-postgres sh -lc "psql -X -q -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"UPDATE groups SET video_price_480p=0.1234 WHERE id=$fixture_group_id\"" >/dev/null
  fi
  ASSERT_CONTEXT_FILE="$migration_232_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_232_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-232-assert.sh" preflight >/dev/null
  cp "$state_dir/migration-232-data-plan.sha256" "$state_dir/migration-232-fake-recovery.sha256"
  printf '%s  recovery-point.age\n' "$(<"$state_dir/migration-232-fake-recovery.sha256")" > "$state_dir/recovery-point.age.sha256"
  ASSERT_CONTEXT_FILE="$migration_232_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_232_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-232-assert.sh" bind >/dev/null
  migration_232_data_plan_verified=true
fi
if [[ $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  migration_233_context="$state_dir/migration-233-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$profile" "$state_dir" > "$migration_233_context"
  chmod 400 "$migration_233_context"
  ASSERT_CONTEXT_FILE="$migration_233_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_233_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-233-assert.sh" preflight >/dev/null
  migration_233_preflight_verified=true
fi
if [[ $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  group_model_pricing_context="$state_dir/migration-234-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$profile" "$state_dir" > "$group_model_pricing_context"
  chmod 400 "$group_model_pricing_context"
  ASSERT_CONTEXT_FILE="$group_model_pricing_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_234_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-234-assert.sh" preflight >/dev/null
  migration_234_preflight_verified=true
fi
if [[ $profile == 237 ]]; then
  ASSERT_CONTEXT_FILE="$group_model_pricing_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_235_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-235-assert.sh" preflight >/dev/null
  migration_235_preflight_verified=true
  ASSERT_CONTEXT_FILE="$group_model_pricing_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_236_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-236-assert.sh" preflight >/dev/null
  migration_236_preflight_verified=true
fi
if [[ $release_profile == 238 || $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  migration_237_context="$state_dir/migration-237-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_237_context"
  chmod 400 "$migration_237_context"
  ASSERT_CONTEXT_FILE="$migration_237_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_237_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-237-assert.sh" preflight >/dev/null
  migration_237_preflight_verified=true
fi
if [[ $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  migration_238_context="$state_dir/migration-238-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_238_context"
  chmod 400 "$migration_238_context"
  ASSERT_CONTEXT_FILE="$migration_238_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_238_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-238-assert.sh" preflight >/dev/null
  migration_238_preflight_verified=true
  migration_239_context="$state_dir/migration-239-context.sh"
  printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_239_context"
  chmod 400 "$migration_239_context"
  if [[ $migration_239_status == absent ]]; then
    fixture_group_id=$(docker exec sub2api-postgres psql -X -A -t -U "$database_owner" -d "$probe_db" -c "SELECT id FROM groups WHERE platform IS DISTINCT FROM 'grok' AND platform IS DISTINCT FROM 'composite' ORDER BY id LIMIT 1")
    [[ $fixture_group_id =~ ^[1-9][0-9]*$ ]]
    docker exec sub2api-postgres psql -X -v ON_ERROR_STOP=1 -U "$database_owner" -d "$probe_db" -c "UPDATE groups SET video_price_480p=0.12345678 WHERE id=$fixture_group_id" >/dev/null
  fi
  ASSERT_CONTEXT_FILE="$migration_239_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_239_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-239-assert.sh" preflight >/dev/null
  # Profile 239 inherits migration 232, so both data plans must bind to the
  # same coordinated recovery point. Replacing this file here invalidates the
  # earlier migration-232 bound checksum and makes its postflight fail.
  [[ -f $state_dir/recovery-point.age.sha256 && ! -L $state_dir/recovery-point.age.sha256 ]]
  ASSERT_CONTEXT_FILE="$migration_239_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_239_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-239-assert.sh" bind >/dev/null
  migration_239_preflight_verified=true
    if [[ $release_profile == 240 || $release_profile == 241 ]]; then
    migration_240_context="$state_dir/migration-240-context.sh"
    printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_240_context"
    chmod 400 "$migration_240_context"
    ASSERT_CONTEXT_FILE="$migration_240_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_240_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-240-assert.sh" preflight >/dev/null
    migration_240_preflight_verified=true
    migration_241_context="$state_dir/migration-241-context.sh"
    printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_241_context"
    chmod 400 "$migration_241_context"
    ASSERT_CONTEXT_FILE="$migration_241_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_241_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-241-assert.sh" preflight >/dev/null
    migration_241_preflight_verified=true
      if [[ $release_profile == 241 ]]; then
        for number in 242 243 244 245; do
          migration_context="$state_dir/migration-${number}-context.sh"
          printf 'profile=%q\nstate_dir=%q\n' "$release_profile" "$state_dir" > "$migration_context"
          chmod 400 "$migration_context"
          status_var="migration_${number}_status"
          migration_status=${!status_var}
          ASSERT_CONTEXT_FILE="$migration_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-${number}-assert.sh" preflight >/dev/null
          eval "migration_${number}_preflight_verified=true"
        done
      fi
    fi
fi
docker run --rm --network "$probe_network" --env-file "$probe_connection_env" -v "$probe_dir:/app/data" "$candidate_image_id" /app/sub2api --migrate-only >"$state_dir/migrate-candidate.log" 2>&1
rm -f "$state_dir/migrate-candidate.log"
if [[ $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_195_postflight_db
  ASSERT_CONTEXT_FILE="$migration_195_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS="$migration_195_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-195-assert.sh" postflight_db >/dev/null
  consumed_event_id=$(<"$state_dir/migration-195-outbox-event.id")
  if [[ $migration_195_status == absent ]]; then
    [[ $consumed_event_id =~ ^[1-9][0-9]*$ ]]
  else
    [[ $consumed_event_id =~ ^[0-9]+$ ]]
  fi
  sentinel_event_id=$(docker exec sub2api-postgres sh -lc "psql -X -q -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"INSERT INTO scheduler_outbox (event_type,payload) VALUES ('account_changed','{}'::jsonb) RETURNING id\"" | tr -d '\r')
  [[ $sentinel_event_id =~ ^[1-9][0-9]*$ ]]
  [[ $consumed_event_id == 0 || $sentinel_event_id -gt $consumed_event_id ]]
  docker exec sub2api-postgres sh -lc "psql -X -q -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"WITH expected_accounts AS (SELECT COALESCE(jsonb_agg(id ORDER BY id),'[]'::jsonb) AS ids FROM accounts WHERE deleted_at IS NULL AND upstream_key_id IS NOT NULL) DELETE FROM scheduler_outbox o USING expected_accounts e WHERE o.event_type='account_bulk_changed' AND o.payload->'account_ids'=e.ids\"" >/dev/null
  mark_stage migration_assertion_profile_195_low_watermark
  low_watermark=$((sentinel_event_id - 1))
  docker exec "$probe_redis" redis-cli SET sched:v2:outbox:watermark "$low_watermark" >/dev/null
  migration_195_low_state="$state_dir/migration-195-verified-low"
  migration_195_low_context="$state_dir/migration-195-verified-low-context.sh"
  install -d -m 700 "$migration_195_low_state"
  printf 'profile=%q\nstate_dir=%q\n' "$profile" "$migration_195_low_state" > "$migration_195_low_context"
  chmod 400 "$migration_195_low_context"
  if ASSERT_CONTEXT_FILE="$migration_195_low_context" ASSERT_CONFIG_FILE="$probe_dir/config.yaml" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS=verified RELEASE_DIR="$migration_195_low_state" bash "$migration_assertion_dir/migration-195-assert.sh" preflight >/dev/null 2>&1; then
    false
  fi
  verified_low_watermark_rejected=true
  docker exec "$probe_redis" redis-cli SET sched:v2:outbox:watermark "$sentinel_event_id" >/dev/null
  mark_stage migration_assertion_profile_195_verified_replay
  migration_195_verified_state="$state_dir/migration-195-verified"
  migration_195_verified_context="$state_dir/migration-195-verified-context.sh"
  install -d -m 700 "$migration_195_verified_state"
  printf 'profile=%q\nstate_dir=%q\n' "$profile" "$migration_195_verified_state" > "$migration_195_verified_context"
  chmod 400 "$migration_195_verified_context"
  ASSERT_CONTEXT_FILE="$migration_195_verified_context" ASSERT_CONFIG_FILE="$probe_dir/config.yaml" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS=verified RELEASE_DIR="$migration_195_verified_state" bash "$migration_assertion_dir/migration-195-assert.sh" preflight >/dev/null
  cp "$migration_195_verified_state/migration-195-data-plan.sha256" "$migration_195_verified_state/fake-recovery.sha256"
  printf '%s  recovery-point.age\n' "$(<"$migration_195_verified_state/fake-recovery.sha256")" > "$migration_195_verified_state/recovery-point.age.sha256"
  ASSERT_CONTEXT_FILE="$migration_195_verified_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS=verified RELEASE_DIR="$migration_195_verified_state" bash "$migration_assertion_dir/migration-195-assert.sh" bind >/dev/null
  ASSERT_CONTEXT_FILE="$migration_195_verified_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS=verified RELEASE_DIR="$migration_195_verified_state" bash "$migration_assertion_dir/migration-195-assert.sh" postflight_db >/dev/null
fi
if [[ $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage old_image_compatibility_start
  if [[ $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
    mark_stage old_image_compatibility_version
    old_image_version_output=$(docker run --rm --entrypoint /app/sub2api "$compat_image_id" --version 2>&1)
    if [[ $profile == 215 ]]; then
      grep -Fq 'Sub2API 0.1.171-baiyu ' <<<"$old_image_version_output"
    else
      grep -Fq 'Sub2API 0.1.172-baiyu ' <<<"$old_image_version_output"
    fi
    unset old_image_version_output
  fi
  old_probe_app_id=$(docker create --name "$old_probe_app" --network "$probe_network" --env-file "$probe_connection_env" \
    -e SERVER_HOST=0.0.0.0 -e SERVER_PORT="$server_port" -e UPSTREAM_SYNC_AUTO_ENABLED=false \
    -p "127.0.0.1::$server_port" \
    --health-cmd "wget -q -T 5 -O /dev/null http://127.0.0.1:$server_port/health || exit 1" \
    --health-interval 5s --health-timeout 5s --health-start-period 5s --health-retries 6 \
    -v "$probe_dir:/app/data" "$compat_image_id" 2>/dev/null)
  [[ $old_probe_app_id =~ ^[0-9a-f]{64}$ ]]
  old_probe_app_created=true
  docker start "$old_probe_app_id" >/dev/null 2>&1
  mark_stage old_image_compatibility_health
  for _ in $(seq 1 90); do
    {
      required_query_103=$(docker inspect -f '{{.State.Health.Status}}' "$old_probe_app") || exit $?
      [[ ${required_query_103} == healthy ]]
    } && break
    sleep 2
  done
  mark_stage old_image_compatibility_image
  {
    required_query_104=$(docker inspect -f '{{.Image}}' "$old_probe_app") || exit $?
    [[ ${required_query_104} == "$compat_image_id" ]]
  }
  mark_stage old_image_compatibility_health
  {
    required_query_105=$(docker inspect -f '{{.State.Health.Status}}' "$old_probe_app") || exit $?
    [[ ${required_query_105} == healthy ]]
  }
  mark_stage old_image_compatibility_network
  old_probe_port=$(docker port "$old_probe_app" "$server_port/tcp" | sed -n 's/^127\.0\.0\.1://p')
  [[ $old_probe_port =~ ^[1-9][0-9]{0,4}$ && $old_probe_port -le 65535 ]]
  mark_stage old_image_compatibility_auth
  if old_image_auth_status=$(curl -q --noproxy '*' --silent --show-error --output /dev/null --write-out '%{http_code}' --max-time 10 "http://127.0.0.1:$old_probe_port/api/v1/auth/me"); then
    old_image_auth_command_status=0
  else
    old_image_auth_command_status=$?
  fi
  printf '%s\n' "$old_image_auth_command_status" > "$state_dir/old-image-auth.exit"
  printf '%s' "$old_image_auth_status" > "$state_dir/old-image-auth.status"
  chmod 400 "$state_dir/old-image-auth.exit" "$state_dir/old-image-auth.status"
  if [[ $old_image_auth_command_status == 0 && $old_image_auth_status =~ ^[0-9]{3}$ ]]; then
    printf '%s\n' "$old_image_auth_status" > "$state_dir/old-image-auth-status"
  fi
  [[ $old_image_auth_command_status == 0 ]]
  [[ $old_image_auth_status == 401 ]]
  rm -f "$state_dir/old-image-auth-status"
  docker rm -f -v "$old_probe_app_id" >/dev/null
  old_probe_app_created=false
  vm_old_image_compatibility_verified=true
fi
if [[ $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage runtime_fixture_profile_206_sequences
  docker exec -i sub2api-postgres sh -lc "psql -X -q -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db" >/dev/null <<'SQL'
SELECT setval(pg_get_serial_sequence('groups','id'), COALESCE(MAX(id),0)+1, false) FROM groups;
SELECT setval(pg_get_serial_sequence('api_keys','id'), COALESCE(MAX(id),0)+1, false) FROM api_keys;
SELECT setval(pg_get_serial_sequence('group_rate_snapshots','id'), COALESCE(MAX(id),0)+1, false) FROM group_rate_snapshots;
SELECT setval(pg_get_serial_sequence('upstream_events','id'), COALESCE(MAX(id),0)+1, false) FROM upstream_events;
SQL
  mark_stage runtime_fixture_profile_206_admin
  admin_user_id=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT id FROM users WHERE role='admin' AND status='active' AND deleted_at IS NULL ORDER BY id LIMIT 1\"" | tr -d '\r')
  [[ $admin_user_id =~ ^[1-9][0-9]*$ ]]
  fixture_admin_key="admin-vm-gate-profile-206-${release_id}"
  fixture_live_key="sk-vm-gate-profile-206-${release_id}"
  fixture_live_group="vm-gate-live-${release_id}"
  mark_stage runtime_fixture_profile_206_insert
  docker exec -i \
    -e FIXTURE_ADMIN_KEY="$fixture_admin_key" \
    -e FIXTURE_ADMIN_USER_ID="$admin_user_id" \
    -e FIXTURE_LIVE_KEY="$fixture_live_key" \
    -e FIXTURE_LIVE_GROUP="$fixture_live_group" \
    sub2api-postgres sh -lc "psql -X -q -v ON_ERROR_STOP=1 -v fixture_admin_key=\"\$FIXTURE_ADMIN_KEY\" -v fixture_admin_user_id=\"\$FIXTURE_ADMIN_USER_ID\" -v fixture_live_key=\"\$FIXTURE_LIVE_KEY\" -v fixture_live_group=\"\$FIXTURE_LIVE_GROUP\" -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db" >/dev/null <<'SQL'
INSERT INTO settings (key,value,updated_at)
VALUES ('admin_api_key', :'fixture_admin_key', NOW())
ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value,updated_at=EXCLUDED.updated_at;
INSERT INTO settings (key,value,updated_at)
VALUES (
  'admin_compliance_acknowledgement:' || :'fixture_admin_user_id',
  json_build_object(
    'version','v2026.06.10',
    'document_zh','docs/legal/admin-compliance.zh.md',
    'document_en','docs/legal/admin-compliance.en.md',
    'admin_user_id',(:'fixture_admin_user_id')::bigint,
    'accepted_at',NOW()
  )::text,
  NOW()
)
ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value,updated_at=EXCLUDED.updated_at;
UPDATE users SET balance=GREATEST(balance,100), concurrency=GREATEST(concurrency,1)
WHERE id=(:'fixture_admin_user_id')::bigint;
WITH fixture_group AS (
  INSERT INTO groups (name,status,platform,subscription_type,allow_live,created_at,updated_at)
  VALUES (:'fixture_live_group','active','openai','standard',true,NOW(),NOW())
  RETURNING id
)
INSERT INTO api_keys (key,name,status,quota,quota_used,user_id,group_id,created_at,updated_at)
SELECT :'fixture_live_key','vm-gate-live','active',0,0,(:'fixture_admin_user_id')::bigint,id,NOW(),NOW()
FROM fixture_group;
SQL
fi

mark_stage candidate_health
activation_instance="$release_id-vm-gate"
rm -f "$probe_dir/.sub2api-active-instance"
probe_app_id=$(docker create --name "$probe_app" --network "$probe_network" --env-file "$probe_connection_env" \
  -e SERVER_HOST=0.0.0.0 -e SERVER_PORT="$server_port" -e UPSTREAM_SYNC_AUTO_ENABLED=false \
  -e "SUB2API_INSTANCE_ID=$activation_instance" \
  -e SUB2API_BACKGROUND_ACTIVATION_FILE=/app/data/.sub2api-active-instance \
  -p "127.0.0.1::$server_port" \
  --health-cmd "wget -q -T 5 -O /dev/null http://127.0.0.1:$server_port/health || exit 1" \
  --health-interval 5s --health-timeout 5s --health-start-period 5s --health-retries 6 \
  -v "$probe_dir:/app/data" "$candidate_image_id" 2>/dev/null)
[[ $probe_app_id =~ ^[0-9a-f]{64}$ ]]
probe_app_created=true
docker start "$probe_app_id" >/dev/null 2>&1
for _ in $(seq 1 90); do
  {
    required_query_106=$(docker inspect -f '{{.State.Health.Status}}' "$probe_app") || exit $?
    [[ ${required_query_106} == healthy ]]
  } && break
  sleep 2
done
{
  required_query_107=$(docker inspect -f '{{.Image}}' "$probe_app")
  [[ ${required_query_107} == "$candidate_image_id" ]]
}
{
  required_query_108=$(docker inspect -f '{{.State.Health.Status}}' "$probe_app")
  [[ ${required_query_108} == healthy ]]
}
if [[ $release_asset_layout == skill-v1 ]]; then
  mark_stage candidate_background_activation
  probe_app_port=$(docker port "$probe_app" "$server_port/tcp" | sed -n 's/^127\.0\.0\.1://p')
  [[ $probe_app_port =~ ^[1-9][0-9]{0,4}$ && $probe_app_port -le 65535 ]]
  activation_headers="$state_dir/activation-health.headers"
  {
    required_query_109=$(curl -sS -D "$activation_headers" -o /dev/null -w '%{http_code}' "http://127.0.0.1:$probe_app_port/health") || exit $?
    [[ ${required_query_109} == 200 ]]
  }
  assert_http_header_equals "$activation_headers" X-Sub2API-Instance "$activation_instance"
  assert_http_header_equals "$activation_headers" X-Sub2API-Background-Ready false
  if ! write_release_activation_marker "$probe_app" "$activation_instance"; then
    printf '%s\n' "${RELEASE_ACTIVATION_MARKER_FAILURE_REASON:-unknown}" > "$state_dir/candidate-background-failure"
    chmod 400 "$state_dir/candidate-background-failure" || true
    exit 1
  fi
  marker_before_loop=false
  [[ -f "$probe_dir/.sub2api-active-instance" && ! -L "$probe_dir/.sub2api-active-instance" ]] && marker_before_loop=true
  printf 'before_loop=%s\n' "$marker_before_loop" > "$state_dir/candidate-marker-presence"
  chmod 400 "$state_dir/candidate-marker-presence" || true
  activation_ready=false
  for _ in $(seq 1 120); do
    : > "$activation_headers"
    if activation_http_status=$(curl -sS -D "$activation_headers" -o /dev/null -w '%{http_code}' "http://127.0.0.1:$probe_app_port/health" 2>/dev/null) &&
       [[ $activation_http_status == 200 ]] &&
       assert_http_header_equals "$activation_headers" X-Sub2API-Instance "$activation_instance" &&
       assert_http_header_equals "$activation_headers" X-Sub2API-Background-Ready true; then
      activation_ready=true
      break
    fi
    sleep 1
  done
  marker_after_loop=false
  [[ -f "$probe_dir/.sub2api-active-instance" && ! -L "$probe_dir/.sub2api-active-instance" ]] && marker_after_loop=true
  printf 'after_loop=%s\n' "$marker_after_loop" >> "$state_dir/candidate-marker-presence"
  rm -f "$activation_headers"
  [[ $activation_ready == true ]]
fi

if [[ $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage runtime_assertion_profile_206_live_capability
  probe_app_port=$(docker port "$probe_app" "$server_port/tcp" | sed -n 's/^127\.0\.0\.1://p')
  [[ $probe_app_port =~ ^[1-9][0-9]{0,4}$ && $probe_app_port -le 65535 ]]
  live_capability_status=$(curl --silent --show-error --max-time 10 \
    --output "$state_dir/live-capability-response.json" --write-out '%{http_code}' \
    -H "x-api-key: $fixture_admin_key" \
    "http://127.0.0.1:$probe_app_port/api/v1/admin/groups/live-capability")
  printf '%s\n' "$live_capability_status" > "$state_dir/live-capability-status"
  [[ $live_capability_status == 200 ]]
  live_capability_response=$(<"$state_dir/live-capability-response.json")
  rm -f "$state_dir/live-capability-response.json"
  jq -e '.code == 0 and .data.supported == false and (.data.reason | type == "string") and (.data.reason | length > 0)' >/dev/null <<<"$live_capability_response"
  fixture_live_key_id=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT id FROM api_keys WHERE key='$fixture_live_key'\"" | tr -d '\r')
  [[ $fixture_live_key_id =~ ^[1-9][0-9]*$ ]]
  live_usage_before=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FROM usage_logs WHERE api_key_id=$fixture_live_key_id AND request_type=5\"" | tr -d '\r')
  live_redis_before=$(docker exec "$probe_redis" sh -lc "redis-cli --scan --pattern 'live:*'; redis-cli --scan --pattern 'concurrency:live:*'" | awk 'NF{n++} END{print n+0}')
  [[ $live_usage_before == 0 && $live_redis_before == 0 ]]
  live_http_status=$(curl --silent --show-error --max-time 10 \
    --output "$state_dir/live-runtime-response.json" --write-out '%{http_code}' \
    -H "Authorization: Bearer $fixture_live_key" -H "Content-Type: application/json" \
    --data-binary '{"sdp":"v=0\r\n","session":{"model":"gpt-live-vm-gate"}}' \
    "http://127.0.0.1:$probe_app_port/v1/live")
  [[ $live_http_status == 503 ]]
  jq -e '.error.type == "api_error" and (.error.message | type == "string") and (.error.message | length > 0)' >/dev/null "$state_dir/live-runtime-response.json"
  rm -f "$state_dir/live-runtime-response.json"
  live_usage_after=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FROM usage_logs WHERE api_key_id=$fixture_live_key_id AND request_type=5\"" | tr -d '\r')
  live_redis_after=$(docker exec "$probe_redis" sh -lc "redis-cli --scan --pattern 'live:*'; redis-cli --scan --pattern 'concurrency:live:*'" | awk 'NF{n++} END{print n+0}')
  [[ $live_usage_after == 0 && $live_redis_after == 0 ]]
  unset fixture_admin_key fixture_live_key fixture_live_group live_capability_response
  live_runtime_capability_verified=true
fi

mark_stage migration_assertions
mark_stage migration_assertion_checksums
jq -r '.migration_sha256 | to_entries[] | [.key,.value] | @tsv' "$manifest" > "$state_dir/migration-checksum-inventory.tsv"
while IFS=$'\t' read -r migration migration_checksum; do
  recorded_checksum=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT checksum FROM schema_migrations WHERE filename='$migration'\"")
  [[ $recorded_checksum == "$migration_checksum" ]]
done < "$state_dir/migration-checksum-inventory.tsv"
mark_stage migration_assertion_account_rates
{
  required_query_110=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FROM accounts a JOIN upstream_keys k ON k.id=a.upstream_key_id WHERE a.upstream_key_id IS NOT NULL AND (a.rate_multiplier IS DISTINCT FROM k.rate_multiplier OR a.priority IS DISTINCT FROM ROUND(k.rate_multiplier*100)::int)\"")
  [[ ${required_query_110} == 0 ]]
}
{
  required_query_111=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FROM accounts WHERE extra ?| ARRAY['upstream_rate_multiplier','upstream_source_rate_multiplier','upstream_recharge_rate','upstream_effective_cost_multiplier','sub2api_upstream_rate_multiplier']\"")
  [[ ${required_query_111} == 0 ]]
}
if [[ $profile == 194 || $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_prompt_audit
  prompt_audit_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"WITH config AS (SELECT COALESCE(NULLIF((SELECT value FROM settings WHERE key='prompt_audit_config'), ''), '{}')::jsonb AS value) SELECT NOT COALESCE((value->>'enabled')::boolean, false) AND NOT COALESCE((value->>'blocking_enabled')::boolean, false) AND NOT COALESCE((value->>'store_pass_events')::boolean, false) AND jsonb_typeof(COALESCE(value->'endpoints', '[]'::jsonb)) = 'array' AND jsonb_array_length(COALESCE(value->'endpoints', '[]'::jsonb)) = 0, (SELECT COUNT(*) FROM prompt_audit_jobs), (SELECT COUNT(*) FROM prompt_audit_events) FROM config\"")
  [[ $prompt_audit_state == 't|0|0' ]]
fi
if [[ $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_managed_monitor
  managed_monitor_key_name_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT character_maximum_length, (SELECT COUNT(*) FROM api_keys k JOIN channel_monitors m ON m.id=k.managed_monitor_id AND m.managed_api_key_id=k.id WHERE k.purpose='managed_monitor' AND k.deleted_at IS NULL AND k.name IS DISTINCT FROM '监控-' || BTRIM(m.name)) FROM information_schema.columns WHERE table_schema='public' AND table_name='api_keys' AND column_name='name'\"")
  [[ $managed_monitor_key_name_state == '103|0' ]]
  managed_monitor_key_names_verified=true
fi
if [[ $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_reasoning_effort
  reasoning_effort_policy_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COALESCE(MAX(CASE WHEN column_name='max_reasoning_effort' THEN data_type || ':' || is_nullable || ':' || column_default END),''), COALESCE(MAX(CASE WHEN column_name='reasoning_effort_mappings' THEN data_type || ':' || is_nullable || ':' || column_default END),'') FROM information_schema.columns WHERE table_schema='public' AND table_name='groups' AND column_name IN ('max_reasoning_effort','reasoning_effort_mappings')\"")
  [[ $reasoning_effort_policy_state == *'character varying:NO:'*"''::character varying"*'|'*'jsonb:NO:'*"'[]'::jsonb"* ]]
  reasoning_effort_policy_verified=true
fi
if [[ $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_202_alipay
  alipay_mobile_precreate_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*)=1 AND BOOL_AND(value='true') FROM settings WHERE key='ALIPAY_MOBILE_PRECREATE_DEEP_LINK'\"")
  [[ $alipay_mobile_precreate_state == t ]]
  alipay_mobile_precreate_migration_verified=true
  mark_stage migration_assertion_profile_202_group_auth
  group_auth_cache_image_state=$(docker exec -i sub2api-postgres sh -lc "psql -X -q -A -t -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db" <<'SQL'
BEGIN;
DO $$
DECLARE
  target_group_id BIGINT;
  target_user_id BIGINT;
  fixture_key TEXT := 'sk-vm-gate-profile-202-auth-cache';
  before_count BIGINT;
  after_image_change BIGINT;
  after_unrelated_change BIGINT;
BEGIN
  SELECT id INTO STRICT target_group_id FROM groups WHERE deleted_at IS NULL ORDER BY id LIMIT 1;
  SELECT id INTO STRICT target_user_id FROM users WHERE deleted_at IS NULL ORDER BY id LIMIT 1;
  INSERT INTO api_keys (user_id,key,name,group_id,status)
  VALUES (target_user_id,fixture_key,'vm-gate-profile-202',target_group_id,'active');
  SELECT COUNT(*) INTO before_count FROM auth_cache_invalidation_outbox WHERE cache_key=encode(sha256(convert_to(fixture_key,'UTF8')),'hex');
  UPDATE groups SET allow_image_generation=NOT allow_image_generation WHERE id=target_group_id;
  SELECT COUNT(*) INTO after_image_change FROM auth_cache_invalidation_outbox WHERE cache_key=encode(sha256(convert_to(fixture_key,'UTF8')),'hex');
  UPDATE groups SET name=name WHERE id=target_group_id;
  SELECT COUNT(*) INTO after_unrelated_change FROM auth_cache_invalidation_outbox WHERE cache_key=encode(sha256(convert_to(fixture_key,'UTF8')),'hex');
  IF after_image_change <> before_count + 1 OR after_unrelated_change <> after_image_change THEN
    RAISE EXCEPTION 'profile 202 group auth-cache invalidation contract failed';
  END IF;
END;
$$;
ROLLBACK;
SELECT true;
SQL
)
  [[ $group_auth_cache_image_state == t ]]
  group_auth_cache_image_generation_verified=true
  mark_stage migration_assertion_profile_202_composite
  composite_model_routes_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT to_regclass('public.composite_model_routes') IS NOT NULL, COALESCE((SELECT confdeltype='c' FROM pg_constraint WHERE conrelid='public.composite_model_routes'::regclass AND contype='f' LIMIT 1),false), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid='public.composite_model_routes'::regclass AND contype='c')=3, (SELECT COUNT(*) FROM pg_indexes WHERE schemaname='public' AND tablename='composite_model_routes' AND indexname IN ('idx_composite_model_routes_unique_active','idx_composite_model_routes_group_enabled','idx_composite_model_routes_group_priority'))=3\"")
  [[ $composite_model_routes_state == 't|t|t|t' ]]
  composite_model_routes_verified=true
fi
if [[ $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_206_session_id
  session_id_columns_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FILTER (WHERE table_name='usage_logs' AND data_type='character varying' AND character_maximum_length=255 AND is_nullable='YES'), COUNT(*) FILTER (WHERE table_name='batch_image_jobs' AND data_type='character varying' AND character_maximum_length=255 AND is_nullable='YES') FROM information_schema.columns WHERE table_schema='public' AND column_name='session_id'\"")
  [[ $session_id_columns_state == '1|1' ]]
  session_id_columns_verified=true
  mark_stage migration_assertion_profile_206_live_request_type
  live_request_type_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*)=1 AND BOOL_AND(pg_get_constraintdef(oid) LIKE '%request_type <= 5%') FROM pg_constraint WHERE conrelid='usage_logs'::regclass AND conname='usage_logs_request_type_check'\"")
  [[ $live_request_type_state == t ]]
  live_request_type_verified=true
  mark_stage migration_assertion_profile_206_group_allow_live
  group_allow_live_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT data_type,is_nullable,column_default FROM information_schema.columns WHERE table_schema='public' AND table_name='groups' AND column_name='allow_live'\"")
  [[ $group_allow_live_state == 'boolean|NO|false' ]]
  group_allow_live_verified=true
  mark_stage migration_assertion_profile_206_email_alias_index
  email_alias_index_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT i.indisvalid,i.indisready,pg_get_expr(i.indexprs,i.indrelid)='replace(lower(TRIM(BOTH FROM email)), ''.''::text, ''''::text)',pg_get_expr(i.indpred,i.indrelid)='(deleted_at IS NULL)',o.opcname='text_pattern_ops' FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_opclass o ON o.oid=i.indclass[0] WHERE c.relname='idx_users_email_dot_stripped'\"")
  [[ $email_alias_index_state == 't|t|t|t|t' ]]
  email_alias_index_verified=true
fi
if [[ $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_208_passkey_schema
  passkey_schema_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT to_regclass('public.passkey_user_handles') IS NOT NULL, to_regclass('public.passkey_credentials') IS NOT NULL, (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='passkey_user_handles' AND ((column_name='user_id' AND data_type='bigint' AND is_nullable='NO') OR (column_name='user_handle' AND data_type='bytea' AND is_nullable='NO') OR (column_name='created_at' AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='passkey_credentials' AND ((column_name='id' AND data_type='bigint' AND is_nullable='NO' AND column_default LIKE 'nextval(%') OR (column_name='user_id' AND data_type='bigint' AND is_nullable='NO') OR (column_name='credential_id' AND data_type='bytea' AND is_nullable='NO') OR (column_name='name' AND data_type='character varying' AND character_maximum_length=100 AND is_nullable='NO' AND column_default LIKE '''Passkey''%') OR (column_name='credential_data' AND data_type='jsonb' AND is_nullable='NO') OR (column_name='last_used_at' AND data_type='timestamp with time zone' AND is_nullable='YES') OR (column_name IN ('created_at','updated_at') AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('passkey_user_handles'::regclass,'passkey_credentials'::regclass) AND contype='p'), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('passkey_user_handles'::regclass,'passkey_credentials'::regclass) AND contype='u'), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('passkey_user_handles'::regclass,'passkey_credentials'::regclass) AND contype='f' AND confrelid='users'::regclass AND confdeltype='c'), (SELECT COUNT(*) FROM pg_indexes WHERE schemaname='public' AND tablename='passkey_credentials' AND indexname IN ('passkey_credentials_user_id_idx','passkey_credentials_last_used_at_idx'))\"")
  [[ $passkey_schema_state == 't|t|3|8|2|2|2|2' ]]
  passkey_schema_verified=true
fi
if [[ $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_209_user_usage_aggregation_schema
  user_usage_aggregation_schema_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT to_regclass('public.usage_dashboard_user_hourly') IS NOT NULL, to_regclass('public.usage_dashboard_user_daily') IS NOT NULL, to_regclass('public.usage_dashboard_user_backfill_state') IS NOT NULL, (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='usage_dashboard_user_hourly' AND ((column_name='bucket_start' AND data_type='timestamp with time zone' AND is_nullable='NO') OR (column_name='user_id' AND data_type='bigint' AND is_nullable='NO') OR (column_name IN ('input_tokens','output_tokens','cache_creation_tokens','cache_read_tokens') AND data_type='bigint' AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name IN ('user_spend','account_cost') AND data_type='numeric' AND numeric_precision=20 AND numeric_scale=10 AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name='computed_at' AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='usage_dashboard_user_daily' AND ((column_name='bucket_date' AND data_type='date' AND is_nullable='NO') OR (column_name='user_id' AND data_type='bigint' AND is_nullable='NO') OR (column_name IN ('input_tokens','output_tokens','cache_creation_tokens','cache_read_tokens') AND data_type='bigint' AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name IN ('user_spend','account_cost') AND data_type='numeric' AND numeric_precision=20 AND numeric_scale=10 AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name='computed_at' AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='usage_dashboard_user_backfill_state' AND ((column_name='id' AND data_type='smallint' AND is_nullable='NO') OR (column_name IN ('earliest_covered_date','last_completed_date') AND data_type='date' AND is_nullable='YES') OR (column_name='status' AND data_type='character varying' AND character_maximum_length=20 AND is_nullable='NO' AND column_default LIKE '''unavailable''%') OR (column_name IN ('coverage_start','coverage_end','target_end','completed_at') AND data_type='timestamp with time zone' AND is_nullable='YES') OR (column_name='attempt_count' AND data_type='bigint' AND is_nullable='NO' AND column_default LIKE '0%') OR (column_name='last_error' AND data_type='text' AND is_nullable='YES') OR (column_name='updated_at' AND data_type='timestamp with time zone' AND is_nullable='NO' AND column_default LIKE 'now()%'))), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('usage_dashboard_user_hourly'::regclass,'usage_dashboard_user_daily'::regclass,'usage_dashboard_user_backfill_state'::regclass) AND contype='p'), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid IN ('usage_dashboard_user_hourly'::regclass,'usage_dashboard_user_daily'::regclass) AND contype='f' AND confrelid='users'::regclass AND confdeltype='c'), (SELECT COUNT(*) FROM pg_indexes WHERE schemaname='public' AND indexname IN ('idx_usage_dashboard_user_hourly_user_bucket','idx_usage_dashboard_user_daily_user_bucket')), (SELECT COUNT(*) FROM pg_constraint WHERE conrelid='usage_dashboard_user_backfill_state'::regclass AND contype='c'), (SELECT COUNT(*)=1 AND BOOL_AND(id=1 AND status IN ('available','building','partial','unavailable')) FROM usage_dashboard_user_backfill_state)\"")
  [[ $user_usage_aggregation_schema_state == 't|t|t|9|9|11|3|2|2|3|t' ]]
  user_usage_aggregation_schema_verified=true
fi
if [[ $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_212_profit_schema
  group_profit_control_schema_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FILTER (WHERE column_name='profit_control_enabled' AND data_type='boolean' AND is_nullable='NO' AND column_default='false'), COUNT(*) FILTER (WHERE column_name IN ('profit_min_margin','profit_safety_buffer') AND data_type='numeric' AND numeric_precision=10 AND numeric_scale=4 AND is_nullable='NO' AND column_default='0') FROM information_schema.columns WHERE table_schema='public' AND table_name='groups'\"")
  [[ $group_profit_control_schema_state == '1|2' ]]
  group_profit_control_schema_verified=true
  mark_stage migration_assertion_profile_212_auth_cache_trigger
  group_profit_trigger_definition=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT pg_get_functiondef('enqueue_group_auth_cache_invalidation()'::regprocedure)\"")
  for trigger_field in status is_exclusive allow_image_generation platform subscription_type rate_multiplier peak_rate_enabled peak_start peak_end peak_rate_multiplier profit_control_enabled profit_min_margin profit_safety_buffer deleted_at; do
    grep -Fq "OLD.$trigger_field IS NOT DISTINCT FROM NEW.$trigger_field" <<<"$group_profit_trigger_definition"
  done
  group_profit_trigger_state=$(docker exec -i sub2api-postgres sh -lc "psql -X -q -A -t -v ON_ERROR_STOP=1 -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db" <<'SQL'
BEGIN;
DO $$
DECLARE
  target_group_id BIGINT;
  target_user_id BIGINT;
  fixture_key TEXT := 'sk-vm-gate-profile-212-auth-cache';
  before_count BIGINT;
  after_profit_change BIGINT;
  after_image_change BIGINT;
  after_unrelated_change BIGINT;
BEGIN
  SELECT id INTO STRICT target_group_id FROM groups WHERE deleted_at IS NULL ORDER BY id LIMIT 1;
  SELECT id INTO STRICT target_user_id FROM users WHERE deleted_at IS NULL ORDER BY id LIMIT 1;
  INSERT INTO api_keys (user_id,key,name,group_id,status)
  VALUES (target_user_id,fixture_key,'vm-gate-profile-212',target_group_id,'active');
  SELECT COUNT(*) INTO before_count FROM auth_cache_invalidation_outbox WHERE cache_key=encode(sha256(convert_to(fixture_key,'UTF8')),'hex');
  UPDATE groups SET profit_control_enabled=NOT profit_control_enabled WHERE id=target_group_id;
  SELECT COUNT(*) INTO after_profit_change FROM auth_cache_invalidation_outbox WHERE cache_key=encode(sha256(convert_to(fixture_key,'UTF8')),'hex');
  UPDATE groups SET allow_image_generation=NOT allow_image_generation WHERE id=target_group_id;
  SELECT COUNT(*) INTO after_image_change FROM auth_cache_invalidation_outbox WHERE cache_key=encode(sha256(convert_to(fixture_key,'UTF8')),'hex');
  UPDATE groups SET name=name WHERE id=target_group_id;
  SELECT COUNT(*) INTO after_unrelated_change FROM auth_cache_invalidation_outbox WHERE cache_key=encode(sha256(convert_to(fixture_key,'UTF8')),'hex');
  IF after_profit_change <> before_count + 1 OR after_image_change <> after_profit_change + 1 OR after_unrelated_change <> after_image_change THEN
    RAISE EXCEPTION 'profile 212 group auth-cache invalidation contract failed';
  END IF;
END;
$$;
ROLLBACK;
SELECT true;
SQL
)
  [[ $group_profit_trigger_state == t ]]
  group_profit_auth_cache_trigger_verified=true
fi
if [[ $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_215_usage_log_model
  usage_log_upstream_model_columns_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FILTER (WHERE column_name='upstream_response_model' AND data_type='character varying' AND character_maximum_length=200 AND is_nullable='YES'), COUNT(*) FILTER (WHERE column_name='upstream_model_mismatch' AND data_type='boolean' AND is_nullable='YES') FROM information_schema.columns WHERE table_schema='public' AND table_name='usage_logs'\"")
  [[ $usage_log_upstream_model_columns_state == '1|1' ]]
  usage_log_upstream_model_columns_verified=true
  usage_log_upstream_model_mismatch_index_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT i.indisvalid,i.indisready,pg_get_expr(i.indpred,i.indrelid)='(upstream_model_mismatch IS TRUE)',pg_get_indexdef(i.indexrelid) LIKE '%(created_at DESC, id DESC)%' FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace n ON n.oid=t.relnamespace WHERE n.nspname='public' AND t.relname='usage_logs' AND c.relname='idx_usage_logs_upstream_model_mismatch_created_at'\"")
  [[ $usage_log_upstream_model_mismatch_index_state == 't|t|t|t' ]]
  usage_log_upstream_model_mismatch_index_verified=true
fi
if [[ $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_232_channel_monitor_media
  ASSERT_CONTEXT_FILE="$migration_232_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_232_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-232-assert.sh" postflight >/dev/null
  channel_monitor_v2_schema_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"WITH expected_tables(name) AS (VALUES ('channel_monitor_v2_config'),('channel_monitor_v2_metrics_1m'),('channel_monitor_v2_user_metrics_1m'),('channel_monitor_v2_error_metrics_1m'),('channel_monitor_v2_latency_histograms_1m'),('channel_monitor_v2_watermarks'),('channel_monitor_v2_metrics_rollup'),('channel_monitor_v2_user_metrics_rollup'),('channel_monitor_v2_error_metrics_rollup'),('channel_monitor_v2_latency_histograms_rollup')), expected_indexes(name) AS (VALUES ('idx_channel_monitor_v2_metrics_platform_time'),('idx_channel_monitor_v2_metrics_group_time'),('idx_channel_monitor_v2_metrics_model_time'),('idx_channel_monitor_v2_user_metrics_user_time'),('idx_channel_monitor_v2_user_metrics_time'),('idx_channel_monitor_v2_errors_time'),('idx_channel_monitor_v2_errors_category_time'),('idx_channel_monitor_v2_histograms_time'),('idx_channel_monitor_v2_metrics_rollup_platform_time'),('idx_channel_monitor_v2_metrics_rollup_group_time'),('idx_channel_monitor_v2_metrics_rollup_model_time'),('idx_channel_monitor_v2_user_rollup_user_time'),('idx_channel_monitor_v2_user_rollup_time'),('idx_channel_monitor_v2_errors_rollup_time'),('idx_channel_monitor_v2_errors_rollup_category_time'),('idx_channel_monitor_v2_histograms_rollup_time')) SELECT (SELECT COUNT(*) FROM expected_tables WHERE to_regclass('public.' || name) IS NOT NULL), (SELECT COUNT(*) FROM pg_constraint WHERE contype='p' AND conrelid IN (SELECT to_regclass('public.' || name) FROM expected_tables)), (SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='channel_monitor_v2_config' AND ((column_name='id' AND data_type='smallint' AND is_nullable='NO') OR (column_name='version' AND data_type='integer' AND is_nullable='NO') OR (column_name='enabled' AND data_type='boolean' AND is_nullable='NO') OR (column_name='refresh_interval_seconds' AND data_type='integer' AND is_nullable='NO') OR (column_name='platforms' AND data_type='jsonb' AND is_nullable='NO') OR (column_name='group_ids' AND data_type='ARRAY' AND is_nullable='NO') OR (column_name='updated_by' AND data_type='bigint' AND is_nullable='YES') OR (column_name='updated_at' AND data_type='timestamp with time zone' AND is_nullable='NO') OR (column_name='ignored_error_categories' AND data_type='ARRAY' AND is_nullable='NO') OR (column_name='health_thresholds' AND data_type='jsonb' AND is_nullable='NO'))), (SELECT COUNT(*) FROM pg_constraint WHERE contype='c' AND conrelid IN (SELECT to_regclass('public.' || name) FROM expected_tables)), (SELECT COUNT(*) FROM expected_indexes e JOIN pg_class c ON c.relname=e.name JOIN pg_namespace n ON n.oid=c.relnamespace AND n.nspname='public' JOIN pg_index i ON i.indexrelid=c.oid WHERE i.indisvalid AND i.indisready), (SELECT COUNT(*) FROM expected_tables WHERE has_table_privilege(current_user, 'public.' || name, 'SELECT,INSERT,UPDATE,DELETE'))\"")
  [[ $channel_monitor_v2_schema_state == '10|10|10|9|16|10' ]]
  channel_monitor_v2_defaults_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT (SELECT value FROM settings WHERE key='channel_monitor_mode'), (SELECT value FROM settings WHERE key='channel_monitor_hide_throughput'), (SELECT refresh_interval_seconds FROM channel_monitor_v2_config WHERE id=1), (SELECT enabled FROM channel_monitor_v2_config WHERE id=1), (SELECT cardinality(ignored_error_categories) FROM channel_monitor_v2_config WHERE id=1), (SELECT (health_thresholds->>'minimum_sample')::integer FROM channel_monitor_v2_config WHERE id=1), (SELECT (health_thresholds->>'warning_cache_rate')::numeric FROM channel_monitor_v2_config WHERE id=1), (SELECT (health_thresholds->>'critical_cache_rate')::numeric FROM channel_monitor_v2_config WHERE id=1), (SELECT platforms::text LIKE '%gpt-5.6-luna%' FROM channel_monitor_v2_config WHERE id=1), (SELECT platforms::text LIKE '%lcodex%' FROM channel_monitor_v2_config WHERE id=1)\"")
  [[ $channel_monitor_v2_defaults_state == 'v1|true|300|t|8|50|0|0|t|f' ]]
  group_media_pricing_schema_state=$(docker exec sub2api-postgres sh -lc "psql -X -A -t -F '|' -U \"\${POSTGRES_USER:-postgres}\" -d $probe_db -c \"SELECT COUNT(*) FILTER (WHERE column_name='video_model_prices' AND data_type='jsonb' AND is_nullable='YES'), COUNT(*) FILTER (WHERE column_name IN ('audio_realtime_price_per_min','audio_tts_price_per_million_chars','audio_stt_price_per_hour','search_price_per_1k') AND data_type='numeric' AND numeric_precision=20 AND numeric_scale=8 AND is_nullable='YES') FROM information_schema.columns WHERE table_schema='public' AND table_name='groups'\"")
  [[ $group_media_pricing_schema_state == '1|4' ]]
  migration_232_verified_state="$state_dir/migration-232-verified"
  migration_232_verified_context="$state_dir/migration-232-verified-context.sh"
  install -d -m 700 "$migration_232_verified_state"
  printf 'profile=%q\nstate_dir=%q\n' "$profile" "$migration_232_verified_state" > "$migration_232_verified_context"
  chmod 400 "$migration_232_verified_context"
  ASSERT_CONTEXT_FILE="$migration_232_verified_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS=verified RELEASE_DIR="$migration_232_verified_state" bash "$migration_assertion_dir/migration-232-assert.sh" preflight >/dev/null
  cp "$migration_232_verified_state/migration-232-data-plan.sha256" "$migration_232_verified_state/fake-recovery.sha256"
  printf '%s  recovery-point.age\n' "$(<"$migration_232_verified_state/fake-recovery.sha256")" > "$migration_232_verified_state/recovery-point.age.sha256"
  ASSERT_CONTEXT_FILE="$migration_232_verified_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS=verified RELEASE_DIR="$migration_232_verified_state" bash "$migration_assertion_dir/migration-232-assert.sh" bind >/dev/null
  ASSERT_CONTEXT_FILE="$migration_232_verified_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS=verified RELEASE_DIR="$migration_232_verified_state" bash "$migration_assertion_dir/migration-232-assert.sh" postflight >/dev/null
  channel_monitor_v2_schema_verified=true
  channel_monitor_v2_defaults_verified=true
  group_media_pricing_schema_verified=true
  group_media_auth_cache_trigger_verified=true
  migration_232_postflight_verified=true
fi
if [[ $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_profile_233_upstream_management
  ASSERT_CONTEXT_FILE="$migration_233_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_233_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-233-assert.sh" postflight >/dev/null
  migration_233_postflight_verified=true
fi
if [[ $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  ASSERT_CONTEXT_FILE="$group_model_pricing_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_234_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-234-assert.sh" postflight >/dev/null
  migration_234_schema_verified=true
fi
if [[ $profile == 237 ]]; then
  ASSERT_CONTEXT_FILE="$group_model_pricing_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_235_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-235-assert.sh" postflight >/dev/null
  ASSERT_CONTEXT_FILE="$group_model_pricing_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_236_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-236-assert.sh" postflight >/dev/null
  migration_235_schema_verified=true
  migration_236_schema_verified=true
fi
if [[ $release_profile == 238 || $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  ASSERT_CONTEXT_FILE="$migration_237_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_237_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-237-assert.sh" postflight >/dev/null
  migration_237_schema_verified=true
fi
if [[ $release_profile == 239 || $release_profile == 240 || $release_profile == 241 ]]; then
  ASSERT_CONTEXT_FILE="$migration_238_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_238_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-238-assert.sh" postflight >/dev/null
  migration_238_schema_verified=true
  ASSERT_CONTEXT_FILE="$migration_239_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_239_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-239-assert.sh" postflight >/dev/null
  migration_239_schema_verified=true
  if [[ $release_profile == 240 || $release_profile == 241 ]]; then
    ASSERT_CONTEXT_FILE="$migration_240_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_240_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-240-assert.sh" postflight >/dev/null
    migration_240_schema_verified=true
    ASSERT_CONTEXT_FILE="$migration_241_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_241_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-241-assert.sh" postflight >/dev/null
    migration_241_schema_verified=true
    if [[ $release_profile == 241 ]]; then
      for number in 242 243 244 245; do
        migration_context="$state_dir/migration-${number}-context.sh"
        status_var="migration_${number}_status"
        migration_status=${!status_var}
        ASSERT_CONTEXT_FILE="$migration_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" MIGRATION_STATUS="$migration_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-${number}-assert.sh" postflight >/dev/null
        eval "migration_${number}_schema_verified=true"
      done
    fi
  fi
fi
if [[ $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]]; then
  mark_stage migration_assertion_195_runtime_current
  ASSERT_CONTEXT_FILE="$migration_195_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS="$migration_195_status" RELEASE_DIR="$state_dir" bash "$migration_assertion_dir/migration-195-assert.sh" postflight_runtime >/dev/null
  mark_stage migration_assertion_195_runtime_replay
  ASSERT_CONTEXT_FILE="$migration_195_verified_context" ASSERT_DB_CONTAINER=sub2api-postgres ASSERT_DB_USER="$database_owner" ASSERT_DB_NAME="$probe_db" ASSERT_REDIS_CONTAINER="$probe_redis" MIGRATION_STATUS=verified RELEASE_DIR="$migration_195_verified_state" bash "$migration_assertion_dir/migration-195-assert.sh" postflight_runtime >/dev/null
  verified_replay=true
fi

mark_stage isolated_cleanup
cleanup_probe
{
  required_query_112=$(docker inspect -f '{{.Image}}' sub2api-dev)
  [[ ${required_query_112} == "$old_image_id" ]]
}
{
  required_query_113=$(docker inspect -f '{{.State.Health.Status}}' sub2api-dev)
  [[ ${required_query_113} == healthy ]]
}
integration_verified=true
vm_restore_verified=true

docker save "$candidate_image_id" | gzip -1 > "$state_dir/candidate.tar.gz"
candidate_archive_sha=$(sha256sum "$state_dir/candidate.tar.gz" | awk '{print $1}')
trap - ERR INT TERM
rm -f "$state_dir/validator.stderr"

mark_stage gate_signing
fail_gate_signing() {
  local category=${1:?gate signing failure category is required}
  local failed_line=${2:?gate signing failure line is required}
  local detail=${3:-none}
  [[ $category =~ ^gate_signing_(payload|canonicalize|publish|signature|archive|checksum)$ ]]
  printf '%s\n' "$category" > "$state_dir/failure-category.tmp"
  printf '%s\n' "$failed_line" > "$state_dir/failure-line.tmp"
  printf '%s\n' "$detail" > "$state_dir/failure-detail.tmp"
  chmod 400 "$state_dir/failure-category.tmp" "$state_dir/failure-line.tmp" "$state_dir/failure-detail.tmp"
  mv -T -- "$state_dir/failure-category.tmp" "$state_dir/failure-category"
  mv -T -- "$state_dir/failure-line.tmp" "$state_dir/failure-line"
  mv -T -- "$state_dir/failure-detail.tmp" "$state_dir/failure-detail"
  exit 1
}
gate_payload_tmp="$output_dir/gate.payload.tmp"
gate_json_tmp="$output_dir/gate.json.tmp"
gate_payload_stderr="$state_dir/gate-payload.stderr"
[[ $candidate_size =~ ^[0-9]+$ ]] || fail_gate_signing gate_signing_payload "$LINENO" candidate_size
gate_bool_args=(
  managed_monitor_key_names_verified reasoning_effort_policy_verified alipay_mobile_precreate_migration_verified
  group_auth_cache_image_generation_verified composite_model_routes_verified session_id_columns_verified
  live_request_type_verified group_allow_live_verified email_alias_index_verified live_runtime_capability_verified
  passkey_schema_verified user_usage_aggregation_schema_verified group_profit_control_schema_verified
  group_profit_auth_cache_trigger_verified usage_log_upstream_model_columns_verified usage_log_upstream_model_mismatch_index_verified
  channel_monitor_v2_schema_verified channel_monitor_v2_defaults_verified group_media_pricing_schema_verified
  group_media_auth_cache_trigger_verified migration_232_data_plan_verified migration_232_postflight_verified
  migration_233_preflight_verified migration_233_postflight_verified migration_234_preflight_verified
  migration_235_preflight_verified migration_236_preflight_verified migration_237_preflight_verified
  migration_238_preflight_verified migration_239_preflight_verified migration_240_preflight_verified
  migration_241_preflight_verified migration_235_schema_verified migration_236_schema_verified
  migration_237_schema_verified migration_238_schema_verified migration_239_schema_verified
  migration_240_schema_verified migration_241_schema_verified vm_old_image_compatibility_verified
  fixture_rejected restore_completed clean_preflight verified_replay verified_low_watermark_rejected
)
for gate_bool_arg in "${gate_bool_args[@]}"; do
  gate_bool_value=${!gate_bool_arg}
  [[ $gate_bool_value == true || $gate_bool_value == false ]] || fail_gate_signing gate_signing_payload "$LINENO" "$gate_bool_arg"
done
exec 7>&2
exec 2> "$gate_payload_stderr"
if ! jq -n --slurpfile manifest "$manifest" \
  --arg candidate_image_id "$candidate_image_id" \
  --arg candidate_archive_sha256 "$candidate_archive_sha" \
  --argjson candidate_size "$candidate_size" \
  --argjson prompt_audit_disabled "$([[ $profile == 194 || $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]] && printf true || printf false)" \
  --argjson migration_195_verified "$([[ $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 ]] && printf true || printf false)" \
  --argjson managed_monitor_key_names_verified "$managed_monitor_key_names_verified" \
  --argjson reasoning_effort_policy_verified "$reasoning_effort_policy_verified" \
  --argjson alipay_mobile_precreate_migration_verified "$alipay_mobile_precreate_migration_verified" \
  --argjson group_auth_cache_image_generation_verified "$group_auth_cache_image_generation_verified" \
  --argjson composite_model_routes_verified "$composite_model_routes_verified" \
  --argjson session_id_columns_verified "$session_id_columns_verified" \
  --argjson live_request_type_verified "$live_request_type_verified" \
  --argjson group_allow_live_verified "$group_allow_live_verified" \
  --argjson email_alias_index_verified "$email_alias_index_verified" \
  --argjson live_runtime_capability_verified "$live_runtime_capability_verified" \
  --argjson passkey_schema_verified "$passkey_schema_verified" \
  --argjson user_usage_aggregation_schema_verified "$user_usage_aggregation_schema_verified" \
  --argjson group_profit_control_schema_verified "$group_profit_control_schema_verified" \
  --argjson group_profit_auth_cache_trigger_verified "$group_profit_auth_cache_trigger_verified" \
  --arg migration_211_status "$migration_211_status" \
  --arg migration_212_status "$migration_212_status" \
  --arg migration_214_status "$migration_214_status" \
  --arg migration_215_status "$migration_215_status" \
  --arg migration_216_status "$migration_216_status" \
  --arg migration_217_status "$migration_217_status" \
  --arg migration_218_status "$migration_218_status" \
  --arg migration_219_status "$migration_219_status" \
  --arg migration_220_status "$migration_220_status" \
  --arg migration_221_status "$migration_221_status" \
  --arg migration_222_status "$migration_222_status" \
  --arg migration_223_status "$migration_223_status" \
  --arg migration_224_status "$migration_224_status" \
  --arg migration_225_status "$migration_225_status" \
  --arg migration_226_status "$migration_226_status" \
  --arg migration_227_status "$migration_227_status" \
  --arg migration_228_status "$migration_228_status" \
  --arg migration_229_status "$migration_229_status" \
  --arg migration_230_status "$migration_230_status" \
  --arg migration_231_status "$migration_231_status" \
  --arg migration_232_status "$migration_232_status" \
  --arg migration_233_status "$migration_233_status" \
  --arg migration_234_status "$migration_234_status" \
  --arg migration_235_status "$migration_235_status" \
  --arg migration_236_status "$migration_236_status" \
  --arg migration_237_status "$migration_237_status" \
  --arg migration_238_status "$migration_238_status" \
  --arg migration_239_status "$migration_239_status" \
  --arg migration_240_status "$migration_240_status" \
  --arg migration_241_status "$migration_241_status" \
  --arg migration_242_status "$migration_242_status" \
  --arg migration_243_status "$migration_243_status" \
  --arg migration_244_status "$migration_244_status" \
  --arg migration_245_status "$migration_245_status" \
  --argjson usage_log_upstream_model_columns_verified "$usage_log_upstream_model_columns_verified" \
  --argjson usage_log_upstream_model_mismatch_index_verified "$usage_log_upstream_model_mismatch_index_verified" \
  --argjson channel_monitor_v2_schema_verified "$channel_monitor_v2_schema_verified" \
  --argjson channel_monitor_v2_defaults_verified "$channel_monitor_v2_defaults_verified" \
  --argjson group_media_pricing_schema_verified "$group_media_pricing_schema_verified" \
  --argjson group_media_auth_cache_trigger_verified "$group_media_auth_cache_trigger_verified" \
  --argjson migration_232_data_plan_verified "$migration_232_data_plan_verified" \
  --argjson migration_232_postflight_verified "$migration_232_postflight_verified" \
  --argjson migration_233_preflight_verified "$migration_233_preflight_verified" \
  --argjson migration_233_postflight_verified "$migration_233_postflight_verified" \
  --argjson migration_234_preflight_verified "$migration_234_preflight_verified" \
  --argjson migration_234_schema_verified "${migration_234_schema_verified:-false}" \
  --argjson migration_235_preflight_verified "$migration_235_preflight_verified" \
  --argjson migration_236_preflight_verified "$migration_236_preflight_verified" \
  --argjson migration_235_schema_verified "$migration_235_schema_verified" \
  --argjson migration_236_schema_verified "$migration_236_schema_verified" \
  --argjson migration_237_preflight_verified "$migration_237_preflight_verified" \
  --argjson migration_237_schema_verified "$migration_237_schema_verified" \
  --argjson migration_238_preflight_verified "$migration_238_preflight_verified" \
  --argjson migration_238_schema_verified "$migration_238_schema_verified" \
  --argjson migration_239_preflight_verified "$migration_239_preflight_verified" \
  --argjson migration_239_schema_verified "$migration_239_schema_verified" \
  --argjson migration_240_preflight_verified "$migration_240_preflight_verified" \
  --argjson migration_240_schema_verified "$migration_240_schema_verified" \
  --argjson migration_241_preflight_verified "$migration_241_preflight_verified" \
  --argjson migration_241_schema_verified "$migration_241_schema_verified" \
  --argjson migration_242_preflight_verified "$migration_242_preflight_verified" \
  --argjson migration_243_preflight_verified "$migration_243_preflight_verified" \
  --argjson migration_244_preflight_verified "$migration_244_preflight_verified" \
  --argjson migration_245_preflight_verified "$migration_245_preflight_verified" \
  --argjson migration_242_schema_verified "$migration_242_schema_verified" \
  --argjson migration_243_schema_verified "$migration_243_schema_verified" \
  --argjson migration_244_schema_verified "$migration_244_schema_verified" \
  --argjson migration_245_schema_verified "$migration_245_schema_verified" \
  --arg vm_old_image_id "$compat_image_id" \
  --argjson vm_old_image_compatibility_verified "$vm_old_image_compatibility_verified" \
  --argjson fixture_rejected "$fixture_rejected" \
  --argjson restore_completed "$restore_completed" \
  --argjson clean_preflight "$clean_preflight" \
  --argjson verified_replay "$verified_replay" \
  --argjson verified_low_watermark_rejected "$verified_low_watermark_rejected" \
   '{manifest:$manifest[0],evidence:{candidate_image_id:$candidate_image_id,candidate_archive_sha256:$candidate_archive_sha256,candidate_size:$candidate_size,integration_verified:true,vm_restore_verified:true,vm_database_boundary:true,vm_redis_boundary:true,data_dev_boundary:true,prompt_audit_disabled:$prompt_audit_disabled,migration_195_verified:$migration_195_verified,managed_monitor_key_names_verified:$managed_monitor_key_names_verified,reasoning_effort_policy_verified:$reasoning_effort_policy_verified,alipay_mobile_precreate_migration_verified:$alipay_mobile_precreate_migration_verified,group_auth_cache_image_generation_verified:$group_auth_cache_image_generation_verified,composite_model_routes_verified:$composite_model_routes_verified,session_id_columns_verified:$session_id_columns_verified,live_request_type_verified:$live_request_type_verified,group_allow_live_verified:$group_allow_live_verified,email_alias_index_verified:$email_alias_index_verified,live_runtime_capability_verified:$live_runtime_capability_verified,passkey_schema_verified:$passkey_schema_verified,user_usage_aggregation_schema_verified:$user_usage_aggregation_schema_verified,migration_211_status:$migration_211_status,migration_212_status:$migration_212_status,migration_214_status:$migration_214_status,migration_215_status:$migration_215_status,migration_216_status:$migration_216_status,migration_217_status:$migration_217_status,migration_218_status:$migration_218_status,migration_219_status:$migration_219_status,migration_220_status:$migration_220_status,migration_221_status:$migration_221_status,migration_222_status:$migration_222_status,migration_223_status:$migration_223_status,migration_224_status:$migration_224_status,migration_225_status:$migration_225_status,migration_226_status:$migration_226_status,migration_227_status:$migration_227_status,migration_228_status:$migration_228_status,migration_229_status:$migration_229_status,migration_230_status:$migration_230_status,migration_231_status:$migration_231_status,migration_232_status:$migration_232_status,migration_233_status:$migration_233_status,migration_234_status:$migration_234_status,migration_235_status:$migration_235_status,migration_236_status:$migration_236_status,migration_237_status:$migration_237_status,migration_238_status:$migration_238_status,migration_239_status:$migration_239_status,migration_240_status:$migration_240_status,migration_241_status:$migration_241_status,migration_235_preflight_verified:$migration_235_preflight_verified,migration_236_preflight_verified:$migration_236_preflight_verified,migration_237_preflight_verified:$migration_237_preflight_verified,migration_238_preflight_verified:$migration_238_preflight_verified,migration_239_preflight_verified:$migration_239_preflight_verified,migration_240_preflight_verified:$migration_240_preflight_verified,migration_241_preflight_verified:$migration_241_preflight_verified,migration_235_schema_verified:$migration_235_schema_verified,migration_236_schema_verified:$migration_236_schema_verified,migration_237_schema_verified:$migration_237_schema_verified,migration_238_schema_verified:$migration_238_schema_verified,migration_239_schema_verified:$migration_239_schema_verified,migration_240_schema_verified:$migration_240_schema_verified,migration_241_schema_verified:$migration_241_schema_verified,usage_log_upstream_model_columns_verified:$usage_log_upstream_model_columns_verified,usage_log_upstream_model_mismatch_index_verified:$usage_log_upstream_model_mismatch_index_verified,channel_monitor_v2_schema_verified:$channel_monitor_v2_schema_verified,channel_monitor_v2_defaults_verified:$channel_monitor_v2_defaults_verified,group_media_pricing_schema_verified:$group_media_pricing_schema_verified,group_media_auth_cache_trigger_verified:$group_media_auth_cache_trigger_verified,migration_232_data_plan_verified:$migration_232_data_plan_verified,migration_232_postflight_verified:$migration_232_postflight_verified,migration_233_preflight_verified:$migration_233_preflight_verified,migration_233_postflight_verified:$migration_233_postflight_verified,migration_234_preflight_verified:$migration_234_preflight_verified,migration_234_schema_verified:$migration_234_schema_verified,group_profit_control_schema_verified:$group_profit_control_schema_verified,group_profit_auth_cache_trigger_verified:$group_profit_auth_cache_trigger_verified,vm_old_image_id:$vm_old_image_id,vm_old_image_compatibility_verified:$vm_old_image_compatibility_verified,fixture_rejected:$fixture_rejected,restore_completed:$restore_completed,clean_preflight:$clean_preflight,verified_replay:$verified_replay,verified_low_watermark_rejected:$verified_low_watermark_rejected}}' > "$gate_payload_tmp"; then
  fail_gate_signing gate_signing_payload "$LINENO"
fi
[[ -s $gate_payload_tmp ]] || fail_gate_signing gate_signing_payload "$LINENO"
if [[ $release_profile == 241 ]]; then
  gate_payload_augmented="$gate_payload_tmp.augmented"
  if ! jq --arg migration_242_status "$migration_242_status" \
    --arg migration_243_status "$migration_243_status" \
    --arg migration_244_status "$migration_244_status" \
    --arg migration_245_status "$migration_245_status" \
    --argjson migration_242_preflight_verified "$migration_242_preflight_verified" \
    --argjson migration_243_preflight_verified "$migration_243_preflight_verified" \
    --argjson migration_244_preflight_verified "$migration_244_preflight_verified" \
    --argjson migration_245_preflight_verified "$migration_245_preflight_verified" \
    --argjson migration_242_schema_verified "$migration_242_schema_verified" \
    --argjson migration_243_schema_verified "$migration_243_schema_verified" \
    --argjson migration_244_schema_verified "$migration_244_schema_verified" \
    --argjson migration_245_schema_verified "$migration_245_schema_verified" \
    '.evidence += {migration_242_status:$migration_242_status,migration_243_status:$migration_243_status,migration_244_status:$migration_244_status,migration_245_status:$migration_245_status,migration_242_preflight_verified:$migration_242_preflight_verified,migration_243_preflight_verified:$migration_243_preflight_verified,migration_244_preflight_verified:$migration_244_preflight_verified,migration_245_preflight_verified:$migration_245_preflight_verified,migration_242_schema_verified:$migration_242_schema_verified,migration_243_schema_verified:$migration_243_schema_verified,migration_244_schema_verified:$migration_244_schema_verified,migration_245_schema_verified:$migration_245_schema_verified}' "$gate_payload_tmp" > "$gate_payload_augmented"; then
    fail_gate_signing gate_signing_payload "$LINENO"
  fi
  mv -T -- "$gate_payload_augmented" "$gate_payload_tmp" || fail_gate_signing gate_signing_payload "$LINENO"
fi
chmod 400 "$gate_payload_tmp" || fail_gate_signing gate_signing_payload "$LINENO"
 if ! jq -cS . "$gate_payload_tmp" > "$gate_json_tmp"; then
   fail_gate_signing gate_signing_canonicalize "$LINENO"
 fi
exec 2>&7
exec 7>&-
[[ -s $gate_json_tmp ]] || fail_gate_signing gate_signing_canonicalize "$LINENO"
chmod 400 "$gate_json_tmp" || fail_gate_signing gate_signing_publish "$LINENO"
mv -T -- "$gate_json_tmp" "$output_dir/gate.json" || fail_gate_signing gate_signing_publish "$LINENO"
rm -f -- "$gate_payload_tmp"
/usr/local/libexec/sub2api-sign-gate "$output_dir/gate.json" "$output_dir/gate.sig" || fail_gate_signing gate_signing_signature "$LINENO"
ln "$state_dir/candidate.tar.gz" "$output_dir/candidate.tar.gz" || fail_gate_signing gate_signing_archive "$LINENO"
sha256sum "$output_dir/gate.json" "$output_dir/gate.sig" "$output_dir/candidate.tar.gz" > "$output_dir/SHA256SUMS" || fail_gate_signing gate_signing_checksum "$LINENO"
chmod 400 "$output_dir/gate.json" "$output_dir/gate.sig" "$output_dir/candidate.tar.gz" "$output_dir/SHA256SUMS" || fail_gate_signing gate_signing_checksum "$LINENO"
rm -rf "$state_dir/backup"
rm -f "$state_dir/candidate.tar.gz"
mark_stage verified
printf 'gate_status=verified\n'
printf 'candidate_image_id=%s\n' "$candidate_image_id"
printf 'candidate_archive_sha256=%s\n' "$candidate_archive_sha"

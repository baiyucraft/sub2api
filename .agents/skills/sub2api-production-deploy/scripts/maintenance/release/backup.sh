#!/usr/bin/env bash
set -Eeuo pipefail

# Match the production SSH command limit, including handshake and capture.
# Keep the last minute for termination, local evidence and returning the result.
transfer_clock() {
  python3 -I -B -c 'import time; print(time.monotonic_ns() // 1000000)'
}
transfer_start=$(transfer_clock)
[[ $transfer_start =~ ^(0|[1-9][0-9]{0,16})$ ]]
readonly transfer_start
transfer_last=$transfer_start
transfer_budget() {
  local now seconds
  now=$(transfer_clock) || return 124
  [[ $now =~ ^(0|[1-9][0-9]{0,16})$ && $now -ge $transfer_last ]] || return 124
  transfer_last=$now
  seconds=$(( (transfer_start + 2400000 - now - 60000) / 1000 ))
  (( seconds > ${1:-0} )) || return 124
  export RELEASE_TRANSFER_TIMEOUT_SECONDS=$seconds
}

deploy_dir=${DEPLOY_DIR:-/opt/sub2api}
release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
backup_attempt_id=${BACKUP_ATTEMPT_ID:?BACKUP_ATTEMPT_ID is required}
source /opt/sub2api/releases/.active-release/assets/context.sh
source "$assets_dir/backup-upload.sh"
source "$assets_dir/nginx-ingress-contract.sh"
source "$assets_dir/recovery-compose.sh"
# A release is captured exactly once. Only the transport below can be retried.
[[ ${RELEASE_TRANSPORT_V2:-} == 1 && $manifest_schema == 2 && $backup_attempt_id == "$release_id-1" ]]
[[ $deployment_mode == downtime || ${blue_green_v1:-false} == true ]]
declare -F backup_upload_send_release >/dev/null
[[ ${RELEASE_PRODUCTION_FLOOR:-} =~ ^[1-9][0-9]{0,17}$ && $RELEASE_PRODUCTION_FLOOR -ge 10737418240 ]]
[[ ${RELEASE_NEXT_DAILY_BYTES:-} =~ ^[1-9][0-9]{0,17}$ ]]
recipient_file=${AGE_RECIPIENT_FILE:-/root/.config/sub2api-backup/age-recipient.txt}
[[ -f $recipient_file && ! -L $recipient_file ]]
recipient_sha=$(sha256sum < "$recipient_file")
review_schema=$(jq -er '.manifest.recovery_gate.schema // 1' "$release_dir/gate.json")
if [[ $review_schema == 2 ]]; then
  # The current full review proves possession and actual recovery with this
  # exact dedicated recipient. Bind release backup encryption to the same
  # public key without changing the daily recipient or copying any identity.
  [[ $recipient_file == "$release_dir/backup-recipient.txt" ]]
  _required_1=$(realpath -e -- "$recipient_file")
  [[ -f $recipient_file && ! -L $recipient_file && ${_required_1} == "$recipient_file" ]]
  _required_2=$(stat -c '%U:%G:%a:%h' "$recipient_file")
  [[ ${_required_2} == root:root:400:1 ]]
  approved_recipient=$(jq -er '.manifest.recovery_gate.full_recovery_evidence.payload.source | select(.recipient_type == "age1") | .approved_recipient_sha256' "$release_dir/gate.json")
  [[ $approved_recipient =~ ^[0-9a-f]{64}$ ]]
  observed_recipient=$(python3 - "$recipient_file" <<'PY'
import hashlib, pathlib, re, sys
raw=pathlib.Path(sys.argv[1]).read_bytes()
if re.fullmatch(rb'age1[023456789acdefghjklmnpqrstuvwxyz]{58}\n', raw) is None: raise SystemExit(1)
print(hashlib.sha256(raw[:-1]).hexdigest())
PY
)
  [[ $observed_recipient == "$approved_recipient" ]]
fi
umask 077
work="$state_dir/.backup-work"
plain="$state_dir/recovery-point.tar"
encrypted="$state_dir/recovery-point.age"
backup_stage=initializing
result_file="$state_dir/backup-result"
result_checksum="$state_dir/backup-result.sha256"
failure_file="$state_dir/backup-failure"
transfer_file="$state_dir/backup-transfer"

# No trap may touch another capture's point, RDB or failure evidence.
if [[ ${RELEASE_LOCK_HELD:-false} != true ]]; then
  exec 9>/run/lock/sub2api-backup-global.lock
  flock -n 9
fi
state_path=$(realpath -e -- "$state_dir")
state_permissions=$(stat -c '%u:%g:%a' "$state_dir")
[[ -d $state_dir && ! -L $state_dir && $state_path == "$state_dir" && $state_permissions == 0:0:700 ]]
for file in "$work" "$plain" "$plain.sha256" "$encrypted" "$encrypted.sha256" "$result_file" \
            "$result_checksum" "$failure_file" "$transfer_file" "$transfer_file.sha256" "$state_dir/archive-source"; do
  [[ ! -e $file && ! -L $file && ! -e $file.tmp && ! -L $file.tmp ]]
done
(cd "$state_dir" && sha256sum -c SHA256SUMS >/dev/null)
[[ ${RELEASE_STATE_DEVICE:-} =~ ^(0|[1-9][0-9]{0,17})$ &&
   ${RELEASE_STATE_UNIT:-} =~ ^[1-9][0-9]{0,17}$ && $RELEASE_STATE_UNIT -ge 512 ]]
check_state_space() {
  local available device unit pending
  device=$(stat -Lc %d -- "$state_dir")
  unit=$(stat -f -c %S -- "$state_dir")
  [[ $device == "$RELEASE_STATE_DEVICE" && $unit == "$RELEASE_STATE_UNIT" ]]
  local blocks=$(( ($1 + unit - 1) / unit + ${2:-0} ))
  (( blocks <= (999999999999999999 - RELEASE_PRODUCTION_FLOOR) / unit ))
  pending=$(( blocks * unit ))
  available=$(df -PB1 -- "$state_dir" | awk 'NR==2 {print $4}')
  [[ $available =~ ^[0-9]{1,18}$ && $available -ge $(( RELEASE_PRODUCTION_FLOOR + pending )) ]]
}
check_recipient() {
  local current
  current=$(sha256sum < "$recipient_file")
  [[ $current == "$recipient_sha" ]]
}
[[ ${RELEASE_CAPTURE_BYTES:-} =~ ^[1-9][0-9]{0,17}$ ]]
check_state_space "$RELEASE_CAPTURE_BYTES"
transfer_budget
backup_upload_init
transfer_budget
check_recipient
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
transport="sub2api-$timestamp.tar.age"
artifact="sub2api-$release_id-$timestamp.tar.age"
redis_password=$(release_redis_password)
[[ -n $redis_password ]]
mkdir -m 700 -- "$work"

# The temporary and final names always share a private directory and filesystem.
publish_file() {
  local dest=$1
  [[ -f $dest.tmp && ! -L $dest.tmp && ! -e $dest && ! -L $dest ]]
  sync -- "$dest.tmp"
  mv -nT -- "$dest.tmp" "$dest"
  [[ ! -e $dest.tmp && ! -L $dest.tmp ]]
  sync -- "$state_dir"
}
snapshot_in=
snapshot_pid=
cleanup() {
  code=$?
  if [[ -n $snapshot_in ]]; then
    printf 'ROLLBACK;\n\\q\n' >&"$snapshot_in" 2>/dev/null || true
    exec {snapshot_in}>&-
  fi
  if [[ -n $snapshot_pid ]]; then wait "$snapshot_pid" >/dev/null 2>&1 || true; fi
  if (( code != 0 )); then
    printf 'attempt_id=%s\nstage=%s\nexit_code=%s\n' "$backup_attempt_id" "$backup_stage" "$code" > "$failure_file.tmp"
    chmod 400 "$failure_file.tmp"
    publish_file "$failure_file"
  fi
  if [[ $backup_stage == redis ]]; then
    docker exec sub2api-redis rm -f /tmp/sub2api-release.rdb >/dev/null 2>&1 || true
  fi
  # On failure preserve the state for the signed recovery/cleanup path.
  exit "$code"
}
trap cleanup EXIT
backup_stage=preflight
cd "$deploy_dir"
load_release_compose_files "$deploy_dir"
traffic_field=traffic_preserved
if [[ $deployment_mode == downtime || ${blue_green_v1:-false} == true ]]; then
  source "$assets_dir/downtime.sh"
  assert_downtime_online
else
  _required_3=$(docker inspect -f '{{.State.Health.Status}}' "$active_container")
  [[ ${_required_3} == healthy ]]
  _required_4=$(systemctl is-active nginx)
  [[ ${_required_4} == active ]]
fi
_required_5=$(sub2api_required_systemctl is-active sub2api-backup.service 2>/dev/null)
[[ ${_required_5} != active ]]
_required_6=$(sub2api_required_systemctl is-active sub2api-backup.timer 2>/dev/null)
[[ ${_required_6} != active ]]
_required_7=$(sub2api_required_systemctl is-enabled sub2api-backup.service 2>/dev/null)
[[ ${_required_7} == masked ]]
_required_8=$(sub2api_required_systemctl is-enabled sub2api-backup.timer 2>/dev/null)
[[ ${_required_8} == masked ]]
_required_9=$(docker image inspect -f '{{.Id}}' "$candidate_image_id")
[[ ${_required_9} == "$candidate_image_id" ]]
_required_10=$(docker inspect -f '{{.Image}}' "$active_container")
[[ ${_required_10} == "$(<"$state_dir/pre-image-id")" ]]
compose_image=$(_recovery_compose_config "$deploy_dir" "${release_compose_args[@]}" | jq -r '.services.sub2api.image // empty')
[[ -n $compose_image ]]
_required_11=$(docker image inspect -f '{{.Id}}' "$compose_image")
[[ ${_required_11} == "$(<"$state_dir/pre-image-id")" ]]
install -d -m 700 "$work/database" "$work/redis" "$work/config/app" "$work/config/nginx" "$work/config/certbot" "$work/metadata"
if [[ $deployment_mode == downtime || ${blue_green_v1:-false} == true ]]; then
  assert_downtime_online
  # Match schedulerOutboxRepository.TryAcquireCleanupLock. Polling and writes
  # continue, but events after the RDB watermark must survive until export.
  coproc PG_SNAPSHOT { docker exec -i sub2api-postgres psql -X -q -A -t -v ON_ERROR_STOP=1 -U sub2api -d sub2api; }
  snapshot_pid=$PG_SNAPSHOT_PID
  exec {snapshot_in}>&"${PG_SNAPSHOT[1]}"
  printf "SET idle_session_timeout='15min'; SET lock_timeout='10s'; SELECT 'locked' FROM pg_advisory_lock(hashtext('scheduler_outbox_cleanup'));\n" >&"$snapshot_in"
  IFS= read -r -t 30 cleanup_lock <&"${PG_SNAPSHOT[0]}"
  [[ $cleanup_lock == locked ]]
  watermark_before=$(outbox_watermark)
  redis_started_at=$(date -u +%Y%m%dT%H%M%SZ)
else
  backup_stage=database
  docker exec sub2api-postgres pg_dump -U sub2api -d sub2api -Fc -Z 6 > "$work/database/sub2api.dump"
  docker exec sub2api-postgres pg_dumpall -U sub2api --globals-only > "$work/database/globals.sql"
  [[ -s $work/database/sub2api.dump ]]
fi
backup_stage=redis
redis_command() {
  printf '%s\n' "$redis_password" | docker exec -i sub2api-redis sh -c '
    IFS= read -r REDISCLI_AUTH
    export REDISCLI_AUTH
    exec redis-cli --no-auth-warning "$@"
  ' sh "$@"
}
docker exec sub2api-redis rm -f /tmp/sub2api-release.rdb
redis_command --rdb /tmp/sub2api-release.rdb >/dev/null
redis_rdb_check=$(docker exec sub2api-redis redis-check-rdb /tmp/sub2api-release.rdb)
redis_rdb_keys=$(sed -n 's/^\[info\] \([0-9][0-9]*\) keys read$/\1/p' <<<"$redis_rdb_check")
redis_rdb_expires=$(sed -n 's/^\[info\] \([0-9][0-9]*\) expires$/\1/p' <<<"$redis_rdb_check")
redis_rdb_already_expired=$(sed -n 's/^\[info\] \([0-9][0-9]*\) already expired$/\1/p' <<<"$redis_rdb_check")
[[ $redis_rdb_keys =~ ^[0-9]+$ && $redis_rdb_expires =~ ^[0-9]+$ && $redis_rdb_already_expired =~ ^[0-9]+$ ]]
[[ $redis_rdb_already_expired -le $redis_rdb_expires && $redis_rdb_expires -le $redis_rdb_keys ]]
printf 'keys=%s\nexpires=%s\nalready_expired=%s\n' "$redis_rdb_keys" "$redis_rdb_expires" "$redis_rdb_already_expired" > "$work/metadata/redis-rdb-counts.txt"
docker cp sub2api-redis:/tmp/sub2api-release.rdb "$work/redis/dump.rdb" >/dev/null
docker exec sub2api-redis rm -f /tmp/sub2api-release.rdb
[[ -s $work/redis/dump.rdb ]]
_required_12=$(docker inspect -f '{{.State.Health.Status}}' sub2api-redis)
[[ ${_required_12} == healthy ]]
if [[ $deployment_mode == downtime || ${blue_green_v1:-false} == true ]]; then
  backup_stage=database
  # Bracket the RDB before exporting the database so replay can only lag.
  watermark_after=$(outbox_watermark)
  printf "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL idle_in_transaction_session_timeout='15min'; SELECT pg_export_snapshot(); SELECT pg_advisory_unlock(hashtext('scheduler_outbox_cleanup'));\n" >&"$snapshot_in"
  IFS= read -r -t 30 snapshot_id <&"${PG_SNAPSHOT[0]}"
  [[ $snapshot_id =~ ^[0-9A-F]{8}-[0-9A-F]{8}-[0-9]+$ ]]
  IFS= read -r -t 30 unlocked <&"${PG_SNAPSHOT[0]}"
  [[ $unlocked == t ]]
  postgres_snapshot_at=$(date -u +%Y%m%dT%H%M%SZ)
  timeout 900 docker exec sub2api-postgres pg_dump -U sub2api -d sub2api --snapshot="$snapshot_id" -Fc -Z 6 > "$work/database/sub2api.dump"
  docker exec sub2api-postgres pg_dumpall -U sub2api --globals-only > "$work/database/globals.sql"
  [[ -s $work/database/sub2api.dump && -s $work/database/globals.sql ]]
  pg_snapshot_query() {
    docker exec sub2api-postgres psql -X -q -A -t -v ON_ERROR_STOP=1 -U sub2api -d sub2api -c "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET TRANSACTION SNAPSHOT '$snapshot_id'; $1; COMMIT;"
  }
  pg_snapshot_query "SELECT version(); SELECT datcollate||'|'||datctype FROM pg_database WHERE datname=current_database(); SELECT extname||'|'||extversion FROM pg_extension ORDER BY 1; SELECT filename||'|'||checksum FROM schema_migrations ORDER BY filename" > "$work/metadata/postgres.txt"
  pg_snapshot_query "$core_counts_sql" > "$work/metadata/core-counts.txt"
  pg_snapshot_query "$core_digests_sql" > "$work/metadata/core-content-digests.txt"
  bounds=$(pg_snapshot_query "$outbox_bounds_sql")
  [[ $bounds =~ ^([0-9]+)\|([0-9]+)$ && $watermark_before -le $watermark_after && $watermark_after -le ${BASH_REMATCH[2]} ]]
  printf '%s|%s|%s\n' "$watermark_before" "$watermark_after" "${BASH_REMATCH[1]}" > "$work/metadata/outbox.txt"
  printf 'ROLLBACK;\n\\q\n' >&"$snapshot_in"
  exec {snapshot_in}>&-
  snapshot_in=
  wait "$snapshot_pid"
  snapshot_pid=
fi
backup_stage=config
recovery_compose_snapshot "$deploy_dir" "$work/config/app" >/dev/null
cp -a "$deploy_dir/data" "$work/config/app/data"
(cd "$work/config/app/data" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > "$work/metadata/data.sha256")
nginx -T > "$work/config/nginx/nginx-T.txt" 2>&1
install -d -m 700 "$work/config/nginx/sites-enabled" "$work/config/nginx/conf.d" "$work/config/nginx/snippets" "$work/config/nginx/release-backups" "$work/config/nginx/logrotate"
[[ -f /etc/nginx/nginx.conf && ! -L /etc/nginx/nginx.conf ]]
[[ -d /etc/nginx/sites-enabled && ! -L /etc/nginx/sites-enabled ]]
[[ -d /etc/nginx/conf.d && ! -L /etc/nginx/conf.d ]]
[[ -d /etc/nginx/snippets && ! -L /etc/nginx/snippets ]]
cp -p /etc/nginx/nginx.conf "$work/config/nginx/nginx.conf"
_required_15=$(stat -c '%U:%G:%a:%h' /etc/nginx/nginx.conf)
_required_14=$(stat -c '%U:%G:%a:%h' /etc/nginx/nginx.conf)
_required_13=$(stat -c '%U:%G:%a:%h' /etc/nginx/nginx.conf)
[[ ${_required_15} == root:root:600:1 ||
   ${_required_14} == root:root:640:1 ||
   ${_required_13} == root:root:644:1 ]]
managed_site=$(find_managed_nginx_site)
managed_site_stat=$(stat -c '%U:%G:%a:%h' "$managed_site")
case "$managed_site_stat" in root:root:600:1|root:root:640:1|root:root:644:1) ;; *) exit 1 ;; esac
_required_arg_1=$(basename -- "$managed_site")
cp -p "$managed_site" "$work/config/nginx/sites-enabled/${_required_arg_1}"
printf '%s\n' "$managed_site" > "$work/metadata/nginx-managed-site"
chmod 600 "$work/metadata/nginx-managed-site"
shopt -s nullglob
release_confs=(/etc/nginx/conf.d/sub2api-release-*.conf)
if [[ ${#release_confs[@]} == 0 ]]; then
  : > "$work/config/nginx/conf.d/.none"
else
  for release_conf in "${release_confs[@]}"; do
    [[ $release_conf =~ ^/etc/nginx/conf.d/sub2api-release-[A-Za-z0-9._-]{1,160}\.conf$ ]]
    [[ -f $release_conf && ! -L $release_conf ]]
    _required_16=$(stat -c '%U:%G:%a:%h' "$release_conf")
    [[ ${_required_16} == root:root:600:1 ]]
    cp -p "$release_conf" "$work/config/nginx/conf.d/"
  done
fi
if [[ -e $NGINX_INGRESS_SNIPPET || -L $NGINX_INGRESS_SNIPPET ]]; then
  [[ -f $NGINX_INGRESS_SNIPPET && ! -L $NGINX_INGRESS_SNIPPET ]]
  _required_17=$(stat -c '%U:%G:%a:%h' "$NGINX_INGRESS_SNIPPET")
  [[ ${_required_17} == root:root:600:1 ]]
  _required_arg_2=$(basename -- "$NGINX_INGRESS_SNIPPET")
  cp -p -- "$NGINX_INGRESS_SNIPPET" "$work/config/nginx/snippets/${_required_arg_2}"
else
  : > "$work/config/nginx/snippets/.absent"
fi
if [[ -e $NGINX_OBSERVABILITY_CONF || -L $NGINX_OBSERVABILITY_CONF ]]; then
  [[ -f $NGINX_OBSERVABILITY_CONF && ! -L $NGINX_OBSERVABILITY_CONF ]]
  _required_18=$(stat -c '%U:%G:%a:%h' "$NGINX_OBSERVABILITY_CONF")
  [[ ${_required_18} == root:root:600:1 ]]
  cp -p -- "$NGINX_OBSERVABILITY_CONF" "$work/config/nginx/observability.conf"
else
  : > "$work/config/nginx/observability.absent"
fi
if [[ -e $NGINX_SITE_BACKUP_DIR || -L $NGINX_SITE_BACKUP_DIR ]]; then
  [[ -d $NGINX_SITE_BACKUP_DIR && ! -L $NGINX_SITE_BACKUP_DIR ]]
  _required_19=$(stat -c '%U:%G:%a' "$NGINX_SITE_BACKUP_DIR")
  [[ ${_required_19} == root:root:700 ]]
  _required_20=$(find "$NGINX_SITE_BACKUP_DIR" -mindepth 1 -maxdepth 1 ! -type f -print -quit)
  [[ -z ${_required_20} ]]
  _required_inventory_1=()
  sub2api_capture_nul _required_inventory_1 find "$NGINX_SITE_BACKUP_DIR" -mindepth 1 -maxdepth 1 -type f -print0
  for backup_file in "${_required_inventory_1[@]}"; do
    name=$(basename -- "$backup_file")
    [[ $name =~ ^[A-Za-z0-9._-]{1,240}$ ]]
    _required_21=$(stat -c '%U:%G:%a:%h' "$backup_file")
    [[ ${_required_21} == root:root:600:1 ]]
    cp -p -- "$backup_file" "$work/config/nginx/release-backups/$name"
  done
else
  : > "$work/config/nginx/release-backups/.absent"
fi
if [[ -e $NGINX_UPSTREAM_LOGROTATE || -L $NGINX_UPSTREAM_LOGROTATE ]]; then
  [[ -f $NGINX_UPSTREAM_LOGROTATE && ! -L $NGINX_UPSTREAM_LOGROTATE ]]
  _required_22=$(stat -c '%U:%G:%a:%h' "$NGINX_UPSTREAM_LOGROTATE")
  [[ ${_required_22} == root:root:644:1 ]]
  # The managed release policy uses rotate 14; preserve the source file byte-for-byte.
  cp -p "$NGINX_UPSTREAM_LOGROTATE" "$work/config/nginx/logrotate/"
else
  : > "$work/config/nginx/logrotate/.absent"
fi
shopt -u nullglob
cp -aL /etc/letsencrypt/live "$work/config/certbot/"
cp -a /etc/letsencrypt/archive /etc/letsencrypt/renewal "$work/config/certbot/"
docker inspect "$active_container" sub2api-postgres sub2api-redis --format '{{.Name}} {{.Config.Image}} {{.Image}}' > "$work/metadata/images.txt"
backup_stage=metadata
if [[ $deployment_mode != downtime && ${blue_green_v1:-false} != true ]]; then
  docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT version(); SELECT datcollate||'|'||datctype FROM pg_database WHERE datname=current_database(); SELECT extname||'|'||extversion FROM pg_extension ORDER BY 1; SELECT filename||'|'||checksum FROM schema_migrations ORDER BY filename" > "$work/metadata/postgres.txt"
  docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT 'accounts='||count(*) FROM accounts UNION ALL SELECT 'users='||count(*) FROM users UNION ALL SELECT 'api_keys='||count(*) FROM api_keys UNION ALL SELECT 'upstream_configs='||count(*) FROM upstream_configs UNION ALL SELECT 'upstream_keys='||count(*) FROM upstream_keys" > "$work/metadata/core-counts.txt"
  docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT 'accounts='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM accounts t UNION ALL SELECT 'users='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM users t UNION ALL SELECT 'api_keys='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM api_keys t UNION ALL SELECT 'upstream_configs='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM upstream_configs t UNION ALL SELECT 'upstream_keys='||md5(COALESCE(string_agg(md5(row_to_json(t)::text),'' ORDER BY id),'')) FROM upstream_keys t" > "$work/metadata/core-content-digests.txt"
fi
redis_command INFO keyspace > "$work/metadata/redis.txt"
redis_command DBSIZE | tr -d '\r' > "$work/metadata/redis-dbsize.txt"
redis_command --raw SCAN 0 COUNT 1 >/dev/null
(cd "$work/redis" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > "$work/metadata/redis-files.sha256")
printf 'release_id=%s\ncandidate_image_id=%s\npre_switch_image_id=%s\n%s=true\nredis_backup_mode=rdb\n' "$release_id" "$candidate_image_id" "$(<"$state_dir/pre-image-id")" "$traffic_field" > "$work/metadata/manifest.txt"
if [[ $deployment_mode == downtime || ${blue_green_v1:-false} == true ]]; then
  files_copied_at=$(date -u +%Y%m%dT%H%M%SZ)
  online_snapshot_metadata >> "$work/metadata/manifest.txt"
  assert_downtime_online
fi
(cd "$work" && find . -type f ! -path ./SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > SHA256SUMS)
backup_stage=archive
# Every extracted member can need its own allocation unit, even when many
# small files share one tar block. Include directory and link entries.
extract_size=$(find "$work" -printf '%y %s\n' | awk -v u="$RELEASE_STATE_UNIT" '
  { n=int(($2+u-1)/u); total+=(n ? n : 1)*u }
  END {printf "%.0f\n", total}')
[[ $extract_size =~ ^[1-9][0-9]{0,17}$ ]]
# Include tar headers, long path/link records, end markers and record padding.
archive_size=$(cd "$work" && LC_ALL=C find . -printf '%s %p %l\n' | LC_ALL=C awk '
  { total+=512*(4+int(($1+511)/512)+int((length($0)+511)/512)) }
  END {printf "%.0f\n", total+10240}')
[[ $archive_size =~ ^[1-9][0-9]{0,17}$ ]]
listing_size=$(cd "$work" && LC_ALL=C find . -printf '%p\n' | wc -c)
[[ $listing_size =~ ^[1-9][0-9]{0,17}$ ]]
check_state_space "$archive_size" "$(( (listing_size + RELEASE_STATE_UNIT - 1) / RELEASE_STATE_UNIT + 1 ))"
(set -C; tar -C "$work" -cf - . > "$plain.tmp")
# Compare both directions. tar --compare alone misses an omitted member, and
# listing headers alone would not detect damage to the payload.
(
  cd "$work"
  unusual=$(find . -name $'*\n*' -print -quit)
  [[ -z $unusual ]]
  sha256sum --strict -c SHA256SUMS >/dev/null
  tar --compare -f "$plain.tmp" >/dev/null
  set -C
  LC_ALL=C find . -printf '%p\n' | LC_ALL=C sort > "$state_dir/archive-source"
  tar --quoting-style=literal -tf "$plain.tmp" | sed 's:/$::' | LC_ALL=C sort | cmp -s - "$state_dir/archive-source"
)
rm -- "$state_dir/archive-source"
plain_sha=$(sha256sum < "$plain.tmp")
plain_sha=${plain_sha%% *}
plain_size=$(stat -c %s "$plain.tmp")
[[ $plain_sha =~ ^[0-9a-f]{64}$ && $plain_size =~ ^[1-9][0-9]{0,17}$ ]]
printf '%s  recovery-point.tar\n' "$plain_sha" > "$plain.sha256.tmp"
publish_file "$plain"
publish_file "$plain.sha256"
(cd "$state_dir" && sha256sum --strict -c recovery-point.tar.sha256 >/dev/null)
snapshot_metadata=$(online_snapshot_metadata)
outbox_metadata=$(tar -xOf "$plain" ./metadata/outbox.txt)
[[ $outbox_metadata == "$watermark_before|$watermark_after|${bounds%%|*}" ]]
point_manifest=$(tar -xOf "$plain" ./metadata/manifest.txt)
expected_manifest=$(printf 'release_id=%s\ncandidate_image_id=%s\npre_switch_image_id=%s\ntraffic_preserved=true\nredis_backup_mode=rdb\n%s\n' \
  "$release_id" "$candidate_image_id" "$(<"$state_dir/pre-image-id")" "$snapshot_metadata")
[[ $point_manifest == "$expected_manifest" ]]
# Only a complete, durable, readable tar may replace the reconstructible work tree.
rm -rf -- "$work"
[[ ! -e $work && ! -L $work ]]

backup_stage=encrypt
check_recipient
# One age authentication tag per 64 KiB chunk, with a header allowance.
age_budget=$(( plain_size + ((plain_size + 65535) / 65536) * 16 + 65536 ))
receipt_blocks=$(( (2048 + RELEASE_STATE_UNIT - 1) / RELEASE_STATE_UNIT + 4 ))
check_state_space "$age_budget" "$receipt_blocks"
(set -C; age -R "$recipient_file" "$plain" > "$encrypted.tmp")
check_recipient
artifact_sha=$(sha256sum < "$encrypted.tmp")
artifact_sha=${artifact_sha%% *}
artifact_size=$(stat -c %s "$encrypted.tmp")
[[ $artifact_sha =~ ^[0-9a-f]{64}$ && $artifact_size =~ ^[1-9][0-9]{0,17}$ ]]
if (( RELEASE_NEXT_DAILY_BYTES < artifact_size )); then RELEASE_NEXT_DAILY_BYTES=$artifact_size; fi
export RELEASE_NEXT_DAILY_BYTES
backup_stage=local_restore_point
printf '%s  recovery-point.age\n' "$artifact_sha" > "$encrypted.sha256.tmp"
publish_file "$encrypted"
publish_file "$encrypted.sha256"
point_identity=$(stat -c '%d:%i:%s:%u:%g:%a:%h' "$plain" "$encrypted")
verify_capture() {
  local current metadata file
  check_state_space 0 "$(( receipt_blocks - 1 ))"
  check_recipient
  current=$(stat -c '%d:%i:%s:%u:%g:%a:%h' "$plain" "$encrypted")
  [[ $current == "$point_identity" && ! -L $plain && ! -L $encrypted ]]
  for file in "$plain" "$encrypted"; do
    metadata=$(stat -c '%u:%g:%a:%h' "$file")
    [[ $metadata == 0:0:600:1 ]]
  done
  [[ $(<"$plain.sha256") == "$plain_sha  recovery-point.tar" &&
     $(<"$encrypted.sha256") == "$artifact_sha  recovery-point.age" ]]
  (cd "$state_dir" && sha256sum --strict -c recovery-point.tar.sha256 recovery-point.age.sha256 >/dev/null)
  metadata=$(online_snapshot_metadata)
  [[ $metadata == "$snapshot_metadata" ]]
  assert_downtime_online
}

# Keep one lock, one snapshot, one approved recipient and one deadline. A
# missing acknowledgement may mean the peer already holds this exact file.
transfer_attempt=0
for delay in 0 5 15; do
  transfer_budget "$delay"
  if (( delay )); then
    sleep "$delay"
    transfer_budget
  fi
  backup_stage=local_restore_point
  verify_capture
  transfer_budget
  backup_stage=upload
  (( ++transfer_attempt ))
  printf 'capture=%s transfer=%s transport=%s size=%s sha256=%s\n' \
    "$backup_attempt_id" "$transfer_attempt" "$transport" "$artifact_size" "$artifact_sha" >&2
  if backup_upload_send_release "$transport" "$artifact_sha" "$artifact_size" "$release_id" < "$encrypted" |
      cmp -s - <(printf 'OK %s %s\n' "$transport" "$artifact_sha"); then
    transfer_budget
    break
  else
    # An empty or malformed ACK can fail cmp too. Preserve the sender's
    # timeout instead of retrying on the last nonzero pipeline status.
    status=("${PIPESTATUS[@]}")
    upload_code=${status[0]}
    if (( upload_code == 124 || upload_code == 137 )); then exit "$upload_code"; fi
    transfer_budget
    if (( ! upload_code )); then upload_code=${status[1]}; fi
    if (( transfer_attempt == 3 )); then exit "$upload_code"; fi
  fi
done
backup_stage=commit_result
verify_capture
transfer_budget
backup_completed_at=$(date -u +%Y%m%dT%H%M%SZ)
# Keep the signed stop, billing, restore and finalization receipt byte-compatible.
printf 'artifact=%s\ntransport_artifact=%s\nartifact_size=%s\nartifact_sha256=%s\n%s=true\nredis_backup_mode=rdb\nno_restart_path_proven=true\nlocal_restore_point_ready=true\n' \
  "$artifact" "$transport" "$artifact_size" "$artifact_sha" "$traffic_field" > "$result_file.tmp"
printf '%s\nbackup_completed_at=%s\nbackup_attempt_id=%s\n' "$snapshot_metadata" "$backup_completed_at" "$backup_attempt_id" >> "$result_file.tmp"
chmod 400 "$result_file.tmp"
publish_file "$result_file"
result_sha=$(sha256sum < "$result_file")
printf '%s  backup-result\n' "${result_sha%% *}" > "$result_checksum.tmp"
printf 'backup_transfer_attempt=%s\nrecovery_tar_size=%s\nrecovery_extract_bytes=%s\n' "$transfer_attempt" "$plain_size" "$extract_size" > "$transfer_file.tmp"
chmod 400 "$transfer_file.tmp"
publish_file "$transfer_file"
transfer_sha=$(sha256sum < "$transfer_file")
printf '%s  backup-transfer\n' "${transfer_sha%% *}" > "$transfer_file.sha256.tmp"
chmod 400 "$transfer_file.sha256.tmp" "$result_checksum.tmp"
publish_file "$transfer_file.sha256"
transfer_budget
publish_file "$result_checksum"
trap - EXIT
cat "$result_file" "$transfer_file"

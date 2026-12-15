#!/usr/bin/env bash
# Executed under sub2api-backup-global.lock by sub2api-backup.service.
set -Eeuo pipefail
umask 077
export LC_ALL=C

deploy=/opt/sub2api
root=$deploy/backups/automated
recipient=/root/.config/sub2api-backup/age-recipient.txt
upload_config=/etc/sub2api-daily-upload.json
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
name=sub2api-$timestamp.tar.age
stage=preflight
temporary=
redis_temp=
snapshot_pid=
snapshot_in=

notify() {
  if [[ -n ${HEALTHCHECKS_URL:-} ]]; then
    curl -fsS --max-time 10 --retry 2 "$HEALTHCHECKS_URL${1:-}" >/dev/null 2>&1 || true
  fi
}

cleanup() {
  local code=$?
  trap - EXIT
  trap '' PIPE
  set +e
  if [[ -n $snapshot_in ]]; then
    printf 'ROLLBACK;\n\\q\n' >&"$snapshot_in" 2>/dev/null
    exec {snapshot_in}>&-
  fi
  if [[ -n $snapshot_pid ]]; then wait "$snapshot_pid"; fi
  if [[ $redis_temp =~ ^/tmp/sub2api-daily\.[a-zA-Z0-9]{8}$ ]]; then
    docker exec sub2api-redis rm -rf -- "$redis_temp" || code=1
  fi
  if [[ -n $temporary ]]; then rm -rf -- "$temporary" || code=1; fi
  if (( code != 0 )); then
    printf '%s backup failed at %s\n' "$timestamp" "$stage" > "$root/LAST_FAILURE"
    printf 'daily_backup_failed=%s\n' "$stage" >&3
    notify /fail
  fi
  exit "$code"
}

# Keep command diagnostics, including database output and connection details,
# out of the journal. Report only the current stage or the verified receipt.
exec 3>&1 >/dev/null 2>&1
[[ -d $root && ! -L $root && $(realpath -e "$root") == "$root" ]]
[[ $(stat -c %u:%a "$root") == 0:700 ]]
trap cleanup EXIT
trap 'exit 143' TERM INT
notify /start
[[ ! -e $deploy/releases/.active-release && ! -L $deploy/releases/.active-release ]]
[[ ! -e $root/$name && ! -L $root/$name ]]
[[ -f $recipient && ! -L $recipient && -s $recipient ]]
[[ -f $upload_config && ! -L $upload_config && $(stat -c %u:%a:%h "$upload_config") == 0:600:1 ]]
upload_key=$(jq -er '.key' "$upload_config")
upload_target=$(jq -er '.target' "$upload_config")
upload_port=$(jq -er '.port // 22' "$upload_config")
[[ $upload_port =~ ^[1-9][0-9]{0,4}$ && $upload_port -le 65535 ]]
[[ $upload_key == /root/* && -f $upload_key && ! -L $upload_key ]]
[[ $upload_target =~ ^[A-Za-z_][A-Za-z0-9_-]*@[A-Za-z0-9.-]+$ ]]
temporary=$(mktemp -d "$root/.daily-$timestamp.XXXXXXXX")
work=$temporary/payload
mkdir -p "$work"/{database,redis,config/app,config/nginx,config/certbot,metadata}
cp -- "$deploy/active-app" "$work/config/app/active-app"
cp -- "$work/config/app/active-app" "$temporary/active-app"
active=$(sed -n 's/^container=//p' "$work/config/app/active-app")
port=$(sed -n 's/^port=//p' "$work/config/app/active-app")
release=$(sed -n 's/^release_id=//p' "$work/config/app/active-app")
[[ $active =~ ^[A-Za-z0-9][A-Za-z0-9_.-]+$ && $port =~ ^1808[01]$ ]]
[[ $release =~ ^[0-9]+-([0-9a-f]{12})-[0-9]+-[0-9a-f]{8}$ ]]
revision=${BASH_REMATCH[1]}
gate=$deploy/releases/$release/gate.json
commit=$(jq -er '.manifest.commit_sha' "$gate")
version=$(jq -er '.manifest.version' "$gate")
[[ $commit =~ ^[0-9a-f]{40}$ && $commit == "$revision"* && $version =~ ^[A-Za-z0-9._+-]+$ ]]

check_online() {
  local current
  cmp "$deploy/active-app" "$temporary/active-app"
  current=$(docker inspect --format '{{.Id}} {{.Image}} {{.State.StartedAt}} {{.State.Health.Status}}' \
    "$active" sub2api-postgres sub2api-redis)
  [[ $(grep -c ' healthy$' <<<"$current") == 3 ]]
  [[ -z ${initial:-} || $initial == "$current" ]]
  initial=$current
  systemctl is-active --quiet nginx
  curl -fsS --max-time 8 "http://127.0.0.1:$port/health"
}
check_online
# Read the running container's option, never expose it in argv or the archive metadata.
redis_auth=$(docker inspect sub2api-redis | jq -er '
  .[0].Config | ((.Entrypoint // []) + .Cmd) as $args
  | [range(0;$args|length) as $i | $args[$i] as $arg
      | if ($arg|ascii_downcase) == "--requirepass" then $args[$i+1]
        elif ($arg|ascii_downcase|startswith("--requirepass=")) then $arg[14:]
        else empty end]
  | unique | select(length == 1) | .[0]
  | select(length > 0 and (startswith("--")|not) and (test("[\r\n\u0000]")|not))')
redis() {
  printf '%s\n' "$redis_auth" | docker exec -i sub2api-redis sh -c '
    IFS= read -r REDISCLI_AUTH || exit 1
    export REDISCLI_AUTH
    exec redis-cli -e --no-auth-warning --raw "$@"
  ' sh "$@"
}
[[ $(redis PING) == PONG ]]

stage=config
app=$work/config/app
install -m 600 "$deploy/.env" "$deploy"/docker-compose*.yml "$app/"
[[ -s $app/docker-compose.yml && -d $deploy/data && ! -L $deploy/data ]]
# Copy into a private tree without following symlinks. Keep the historical
# flat files, plus the data layout used by the application and its plugins.
mkdir "$app/data"
tar -C "$deploy/data" --exclude='./logs' -cf - . | tar --no-same-owner -C "$app/data" -xf -
unsafe=$(find "$app/data" ! -type d ! -type f -print -quit)
[[ -z $unsafe && -f $app/data/.installed && -s $app/data/config.yaml ]]
for file in .installed .sub2api-active-instance .sub2api-channel-monitor-public-ready \
    config.yaml model_pricing.json model_pricing.sha256; do
  if [[ -f $app/data/$file ]]; then install -m 600 "$app/data/$file" "$app/$file"; fi
done
nginx -T > "$work/config/nginx/nginx-T.txt" 2>&1
cp -aL /etc/nginx/{nginx.conf,sites-enabled,conf.d,snippets} "$work/config/nginx/"
cp -aL /etc/letsencrypt/live "$work/config/certbot/"
cp -a /etc/letsencrypt/{archive,renewal} "$work/config/certbot/"
docker inspect "$active" sub2api-postgres sub2api-redis \
  --format '{{.Name}} {{.Config.Image}} {{.Image}}' > "$work/metadata/images.txt"

stage=redis
# Keep outbox events from being pruned between the Redis and PostgreSQL cuts.
psql=(docker exec -i sub2api-postgres psql -X -qAt -v ON_ERROR_STOP=1 -U sub2api -d sub2api)
coproc SNAPSHOT { "${psql[@]}"; }
snapshot_pid=$SNAPSHOT_PID
exec {snapshot_in}>&"${SNAPSHOT[1]}"
printf "SET idle_session_timeout='15min'; SET lock_timeout='10s'; SELECT 'locked' FROM pg_advisory_lock(hashtext('scheduler_outbox_cleanup'));\n" >&"$snapshot_in"
IFS= read -r -t 30 locked <&"${SNAPSHOT[0]}"
[[ $locked == locked ]]
before=$(redis GET sched:v2:outbox:watermark)
redis_temp=$(docker exec sub2api-redis mktemp -d /tmp/sub2api-daily.XXXXXXXX)
[[ $redis_temp =~ ^/tmp/sub2api-daily\.[a-zA-Z0-9]{8}$ ]]
redis --rdb "$redis_temp/dump.rdb"
docker exec sub2api-redis redis-check-rdb "$redis_temp/dump.rdb"
docker cp "sub2api-redis:$redis_temp/dump.rdb" "$work/redis/dump.rdb"
[[ -s $work/redis/dump.rdb ]]
docker exec sub2api-redis rm -rf -- "$redis_temp"
redis_temp=
after=$(redis GET sched:v2:outbox:watermark)
[[ $before =~ ^[0-9]+$ && $after =~ ^[0-9]+$ && $before -le $after ]]
redis INFO server persistence keyspace > "$work/metadata/redis.txt"
for kind in refresh_token token_family; do
  printf '%s=' "$kind"
  redis --scan --pattern "$kind:*" | wc -l
done > "$work/metadata/redis-critical-counts.txt"

stage=database
printf "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL idle_in_transaction_session_timeout='15min'; SELECT pg_export_snapshot(); SELECT pg_advisory_unlock(hashtext('scheduler_outbox_cleanup'));\n" >&"$snapshot_in"
IFS= read -r -t 30 snapshot <&"${SNAPSHOT[0]}"
IFS= read -r -t 30 unlocked <&"${SNAPSHOT[0]}"
[[ $snapshot =~ ^[0-9A-F]{8}-[0-9A-F]{8}-[0-9]+$ && $unlocked == t ]]
query() {
  "${psql[@]}" -c "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET TRANSACTION SNAPSHOT '$snapshot'; $1; COMMIT;"
}
query "SELECT version(); SELECT datcollate||'|'||datctype FROM pg_database WHERE datname=current_database(); SELECT extname||'|'||extversion FROM pg_extension ORDER BY 1; SELECT filename||'|'||checksum FROM schema_migrations ORDER BY filename" > "$work/metadata/postgres.txt"
query "SELECT 'accounts='||count(*) FROM accounts UNION ALL SELECT 'upstream_configs='||count(*) FROM upstream_configs UNION ALL SELECT 'upstream_keys='||count(*) FROM upstream_keys UNION ALL SELECT 'users='||count(*) FROM users UNION ALL SELECT 'api_keys='||count(*) FROM api_keys" > "$work/metadata/core-counts.txt"
bounds=$(query 'SELECT COALESCE(MAX(id),0), (SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM scheduler_outbox_id_seq) FROM scheduler_outbox')
[[ $bounds =~ ^([0-9]+)\|([0-9]+)$ && $after -le ${BASH_REMATCH[2]} ]]
printf '%s|%s|%s\n' "$before" "$after" "${BASH_REMATCH[1]}" > "$work/metadata/outbox.txt"
docker exec sub2api-postgres pg_dump -U sub2api -d sub2api --snapshot="$snapshot" -Fc -Z 6 > "$work/database/sub2api.dump"
printf 'ROLLBACK;\n\\q\n' >&"$snapshot_in"
exec {snapshot_in}>&-
snapshot_in=
wait "$snapshot_pid"
snapshot_pid=
docker exec sub2api-postgres pg_dumpall -U sub2api --globals-only > "$work/database/globals.sql"
[[ -s $work/database/globals.sql && -s $work/database/sub2api.dump ]]
docker exec -i sub2api-postgres pg_restore --list < "$work/database/sub2api.dump"
printf 'restore_point_utc=%s\napplication_commit=%s\napplication_version=%s\nbackup_capture=online\ncross_store_writes_frozen=false\nredis_backup_mode=rdb\n' \
  "$timestamp" "$commit" "$version" > "$work/metadata/manifest.txt"
check_online

stage=encrypt
(
  cd "$work"
  find . -type f ! -path ./SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS
  sha256sum --check --strict SHA256SUMS
)
tar -C "$work" -cf - . | age -R "$recipient" -o "$temporary/$name"
size=$(stat -c %s "$temporary/$name")
digest=$(sha256sum "$temporary/$name" | awk '{print $1}')
[[ $size =~ ^[1-9][0-9]*$ && $digest =~ ^[a-f0-9]{64}$ ]]
mv -T "$temporary/$name" "$root/$name"
sync -f "$root/$name"
rm -rf -- "$work"

send() {
  local action=$1 receipt prefix free
  receipt=$(ssh -i "$upload_key" -p "$upload_port" -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes \
    -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o ConnectTimeout=15 \
    "$upload_target" "$action scheduled $name $digest $size")
  prefix="OK $action $name $digest $size "
  free=${receipt#"$prefix"}
  [[ $receipt == "$prefix$free" && $free =~ ^[0-9]+$ && $free -ge 5368709120 ]]
}
stage=upload
send upload < "$root/$name"
stage=confirm
printf '%s  %s\n' "$digest" "$root/$name" | sha256sum -c -
check_online
send confirm < /dev/null
check_online

stage=rotation
# Only timestamp-only daily names participate. Release artifacts carry an ID.
shopt -s nullglob
daily=("$root"/sub2api-????????T??????Z.tar.age)
for path in "${daily[@]}"; do
  [[ ${path##*/} =~ ^sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age$ && -f $path && ! -L $path ]]
done
[[ ${daily[-1]} == "$root/$name" ]]
for (( i=0; i < ${#daily[@]} - 2; ++i )); do
  rm -- "${daily[i]}"
done
rm -f -- "$root/LAST_FAILURE"
notify
printf 'daily_backup_ok=%s bytes=%s sha256=%s\n' "$name" "$size" "$digest" >&3

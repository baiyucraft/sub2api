#!/usr/bin/env bash
set -Eeuo pipefail

deploy_dir=${DEPLOY_DIR:-/opt/sub2api}
release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
source /opt/sub2api/releases/.active-release/assets/context.sh
source "$assets_dir/downtime.sh"
exec 9>/run/lock/sub2api-backup-global.lock
flock -n 9
cd "$deploy_dir"
assert_downtime_online
assert_online_backup_receipt "${PROMOTED_RECEIPT_SHA256:?verified receipt required}"
drain_started_at=$(date -u +%Y%m%dT%H%M%SZ)
drain_downtime_ingress
wait_for_outbox_checkpoint
health=$(docker inspect -f '{{.State.Health.Status}}' "$active_container")
nginx_state=$(sub2api_required_systemctl is-active nginx)
[[ $health == healthy && $nginx_state == inactive ]]
assert_before_downtime_migration
docker stop -t 60 "$active_container" >/dev/null
downtime_stop_identity > "$state_dir/downtime-stopped.tmp"
chmod 400 "$state_dir/downtime-stopped.tmp"
mv -T -- "$state_dir/downtime-stopped.tmp" "$state_dir/downtime-stopped"
assert_downtime_frozen
assert_outbox_checkpoint
stopped_at=$(date -u +%Y%m%dT%H%M%SZ)
printf '%s\n' "$PROMOTED_RECEIPT_SHA256" > "$state_dir/promoted-receipt.sha256"
chmod 400 "$state_dir/promoted-receipt.sha256"
printf 'writes_frozen=true\noutbox_checkpoint=true\ndrain_started_at=%s\nstopped_at=%s\npromoted_receipt_sha256=%s\n' "$drain_started_at" "$stopped_at" "$PROMOTED_RECEIPT_SHA256"

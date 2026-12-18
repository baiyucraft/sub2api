#!/usr/bin/env bash
set -Eeuo pipefail

deploy_dir=${DEPLOY_DIR:-/opt/sub2api}
release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
source /opt/sub2api/releases/.active-release/assets/context.sh
source "$assets_dir/downtime.sh"
source "$assets_dir/freeze-recovery.sh"
exec 9>/run/lock/sub2api-backup-global.lock
flock -n 9
cd "$deploy_dir"
verify_published_freeze
assert_downtime_online
assert_online_backup_receipt "${PROMOTED_RECEIPT_SHA256:?verified receipt required}"
billing_database_selection stop || downtime_failure 76 application_writers_unproven
prepare_billing_review || downtime_failure 76 application_writers_unproven
drain_started_at=$(date -u +%Y%m%dT%H%M%SZ)
drain_downtime_ingress
wait_for_outbox_checkpoint || downtime_failure 81 outbox_unconfirmed
health=$(downtime_probe docker inspect -f '{{.State.Health.Status}}' "$active_container") || downtime_probe_failure "$?" 72 application_unknown
[[ $health == healthy ]] || downtime_failure 77 application_unhealthy
verify_published_freeze
assert_downtime_unmigrated
stop_downtime_application old "$(<"$state_dir/pre-image-id")"
downtime_stop_identity > "$state_dir/downtime-stopped.tmp" || downtime_failure 75 application_stop_unconfirmed
chmod 400 "$state_dir/downtime-stopped.tmp"
mv -T -- "$state_dir/downtime-stopped.tmp" "$state_dir/downtime-stopped"
assert_downtime_frozen
assert_outbox_checkpoint || downtime_failure 81 outbox_unconfirmed
stopped_at=$(date -u +%Y%m%dT%H%M%SZ)
printf '%s\n' "$PROMOTED_RECEIPT_SHA256" > "$state_dir/promoted-receipt.sha256"
chmod 400 "$state_dir/promoted-receipt.sha256"
printf 'writes_frozen=true\noutbox_checkpoint=true\ndrain_started_at=%s\nstopped_at=%s\npromoted_receipt_sha256=%s\n' "$drain_started_at" "$stopped_at" "$PROMOTED_RECEIPT_SHA256"
if billing_database_selected; then printf 'billing_database_baseline_sha256=%s\n' "$BILLING_DATABASE_BASELINE_SHA256"; fi

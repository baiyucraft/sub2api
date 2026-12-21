#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export LC_ALL=C

[[ $# == 4 ]]
mode=$1
expected_plan_sha256=$2
requested_cutoff_epoch=$3
inputs_sha256=$4
[[ $inputs_sha256 =~ ^[0-9a-f]{64}$ ]]
case "$mode" in
  dry-run) [[ $expected_plan_sha256 == - && $requested_cutoff_epoch == - ]] ;;
  apply) [[ $expected_plan_sha256 =~ ^[0-9a-f]{64}$ && $requested_cutoff_epoch =~ ^[1-9][0-9]{0,11}$ ]] ;;
  *) exit 1 ;;
esac
for command_name in awk bash curl date df docker flock grep jq mktemp openssl ps python3 realpath rm sed sha256sum sort systemctl timeout tr wc; do
  command -v "$command_name" >/dev/null 2>&1 || exit 127
done

exec 9>/run/lock/sub2api-production-release.lock
flock -n 9
exec 8>/run/lock/sub2api-backup-global.lock
flock -n 8
state_root=/opt/sub2api/backups/release-state
release_root=/opt/sub2api/releases
retention_days=0
minimum_keep=1
if [[ $mode == apply ]]; then
  cutoff_epoch=$requested_cutoff_epoch
else
  cutoff_epoch=$(date +%s)
fi
release_id_pattern='^(182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286|28[7-9]|29[0-9]|[3-9][0-9]{2}|[1-9][0-9]{3,8})-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$'
work_dir=$(mktemp -d /tmp/sub2api-recovery-retention.XXXXXXXX)
cleanup() { rm -rf -- "$work_dir"; }
trap cleanup EXIT
valid_records=$work_dir/valid-records
protected_records=$work_dir/protected-records
candidates=$work_dir/candidates

assert_idle() {
  local count service rc=0
  [[ -d $state_root && ! -L $state_root && -d $release_root && ! -L $release_root ]]
  [[ ! -e $release_root/.active-release && ! -L $release_root/.active-release ]]
  count=$(ps -eo args= | awk '/docker (build|buildx)|buildctl|release\.py (deploy|deploy-start|reconcile)|release\.supervisor|\/(backup|restore|reconcile|recovery-finish|resume-old|cleanup-state|freeze|blue-green)\.sh([[:space:]]|$)/ && ! /awk/ {count++} END {print count+0}')
  [[ $count == 0 ]]
  service=$(systemctl is-active sub2api-backup.service 2>/dev/null) || rc=$?
  [[ $rc == 3 && ( $service == inactive || $service == failed ) ]]
}

build_protected_set() {
  local marker release_id consumed_at
  : > "$work_dir/consumed-records"
  for marker in "$release_root"/*/.consumed/marker; do
    [[ -e $marker || -L $marker ]] || continue
    [[ -f $marker && ! -L $marker ]] || return 1
    consumed_at=$(sed -n 's/^consumed_at=//p' "$marker") || return $?
    [[ $consumed_at =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || return 1
    release_id=${marker#"$release_root/"}
    release_id=${release_id%%/*}
    [[ $release_id =~ $release_id_pattern ]] || return 1
    printf '%s\t%s\n' "$consumed_at" "$release_id" >> "$work_dir/consumed-records"
  done
  LC_ALL=C sort -r "$work_dir/consumed-records" > "$work_dir/consumed-sorted" || return $?
  # Protect every owner tied at the latest marker. The helper also checks the
  # active slot and rollback dependencies, independent of this second filter.
  awk -F '\t' 'NR==1 {latest=$1} $1==latest {print $2}' "$work_dir/consumed-sorted" >> "$protected_records"
}

build_candidates() {
  local release_id terminal completed bytes links rank=0 protected_status
  LC_ALL=C sort -t $'\t' -k3,3nr "$valid_records" > "$work_dir/sorted-records" || return $?
  while IFS=$'\t' read -r release_id terminal completed bytes links; do
    rank=$((rank + 1))
    if (( rank <= minimum_keep )); then continue; fi
    protected_status=0
    grep -Fxq -- "$release_id" "$protected_records" || protected_status=$?
    case $protected_status in
      0) continue ;;
      1) ;;
      *) return "$protected_status" ;;
    esac
    printf '%s\t%s\t%s\t%s\t%s\n' "$release_id" "$terminal" "$completed" "$bytes" "$links" >> "$candidates"
  done < "$work_dir/sorted-records"
}

helper=${0%/*}/production_recovery_points.py
assert_idle
python3 -I -S -B "$helper" plan "$work_dir" "$cutoff_epoch" "$expected_plan_sha256" "$inputs_sha256"
build_protected_set
: > "$candidates"
build_candidates
while IFS=$'\t' read -r candidate _; do
  [[ $candidate =~ $release_id_pattern ]]
done < "$candidates"
assert_idle
root_free_before_bytes=$(df -PB1 / | awk 'NR==2 {print $4}')
[[ $root_free_before_bytes =~ ^[0-9]+$ ]]
python3 -I -S -B "$helper" "$mode" "$work_dir" "$cutoff_epoch" "$expected_plan_sha256" "$inputs_sha256"
root_free_after_bytes=$(df -PB1 / | awk 'NR==2 {print $4}')
[[ $root_free_after_bytes =~ ^[0-9]+$ ]]
count=$(wc -l < "$candidates" | tr -d ' ')
bytes=$(awk -F '\t' '{total += $4} END {printf "%.0f\n", total+0}' "$candidates")
if [[ $mode == apply ]]; then
  printf 'cleanup_status=completed\ndeleted_count=%s\ndeleted_bytes=%s\ncandidate_count_after=0\n' "$count" "$bytes"
else
  printf 'cleanup_status=ready\ndeleted_count=0\ndeleted_bytes=0\ncandidate_count_after=%s\n' "$count"
fi
printf 'cleanup_mode=%s\nretention_days=%s\nminimum_keep=%s\ncutoff_epoch=%s\n' "$mode" "$retention_days" "$minimum_keep" "$cutoff_epoch"
printf 'root_free_before_bytes=%s\nroot_free_after_bytes=%s\nroot_free_delta_bytes=%s\n' \
  "$root_free_before_bytes" "$root_free_after_bytes" "$((root_free_after_bytes - root_free_before_bytes))"

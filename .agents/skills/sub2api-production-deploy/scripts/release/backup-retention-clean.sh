#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

mode=${1:-dry-run}
plan_sha256=${2:-}
backup_root=${BACKUP_ROOT:-/srv/sub2api-backups}
minimum_free_bytes=${MINIMUM_FREE_BYTES:-5368709120}
retention_days=${RETENTION_DAYS:-15}
minimum_keep_daily=${MINIMUM_KEEP_DAILY:-2}
verified_daily_name=${VERIFIED_DAILY_NAME-}
verified_daily_sha256=${VERIFIED_DAILY_SHA256-}
verified_mode=false

if [[ ${VERIFIED_DAILY_NAME+x} || ${VERIFIED_DAILY_SHA256+x} ]]; then
  [[ -n ${VERIFIED_DAILY_NAME-} && -n ${VERIFIED_DAILY_SHA256-} ]]
  [[ $verified_daily_name =~ ^sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age$ ]]
  [[ $verified_daily_sha256 =~ ^[0-9a-f]{64}$ ]]
  verified_mode=true
fi

[[ $mode == dry-run || $mode == apply ]]
[[ $backup_root == /srv/sub2api-backups ]]
[[ $retention_days =~ ^[0-9]+$ && $retention_days -ge 1 ]]
[[ $minimum_keep_daily =~ ^[0-9]+$ && $minimum_keep_daily -ge 1 ]]
[[ $minimum_free_bytes =~ ^[0-9]+$ ]]
[[ -d $backup_root && ! -L $backup_root ]]
{
  required_query_1=$(realpath -e -- "$backup_root")
  [[ ${required_query_1} == "$backup_root" ]]
}
daily="$backup_root/daily"
[[ -d $daily && ! -L $daily ]]
{
  required_query_daily=$(realpath -e -- "$daily")
  [[ ${required_query_daily} == "$daily" ]]
}
daily_owner=$(stat -c '%U:%G' "$daily")
[[ $daily_owner =~ ^[A-Za-z_][A-Za-z0-9_-]*:[A-Za-z_][A-Za-z0-9_-]*$ ]]
promotion_lock="$backup_root/.release-promotion.lock"
{
  required_query_2=$(stat -c '%h' "$promotion_lock")
  [[ -f $promotion_lock && ! -L $promotion_lock && ${required_query_2} == 1 ]]
}

if [[ $verified_mode == true ]]; then
  # A release promotion may still be copying a transport from daily/.
  # Take the locks in the same order as backup-host-space-clean.sh.
  promotion_identity=$(stat -c '%u:%g:%a:%h:%d:%i' -- "$promotion_lock")
  [[ $promotion_identity == 0:0:640:1:* ]]
  exec 8< "$promotion_lock"
  flock -xn 8
  [[ $(stat -Lc '%u:%g:%a:%h:%d:%i' -- /proc/self/fd/8) == "$promotion_identity" ]]
  retention_lock="$backup_root/.backup-retention.lock"
  [[ -f $retention_lock && ! -L $retention_lock ]]
  lock_identity=$(stat -c '%u:%g:%a:%h:%d:%i' -- "$retention_lock")
  [[ $lock_identity == 0:0:644:1:* ]]
  exec 9< "$retention_lock"
  flock -xn 9
  [[ $(stat -Lc '%u:%g:%a:%h:%d:%i' -- /proc/self/fd/9) == "$lock_identity" ]]
  daily_identity=$(stat -c '%d:%i:%u:%g' -- "$daily")
  inventory=( "$daily"/*.tar.age )
fi

file_identity() {
  stat -c '%d:%i:%u:%g:%a:%h:%s:%y:%z' -- "$1"
}

now_epoch=$(date -u +%s)
cutoff_epoch=$((now_epoch - retention_days * 86400))
[[ $now_epoch =~ ^[0-9]+$ && $cutoff_epoch =~ ^[0-9]+$ ]]

work=$(mktemp -d /tmp/sub2api-backup-retention.XXXXXX)
cleanup() { rm -rf -- "$work"; }
trap cleanup EXIT
entries="$work/entries"
plan="$work/plan"
: > "$entries"
: > "$plan"

for artifact in "$daily"/*.tar.age; do
  [[ -e $artifact || $verified_mode == true && -L $artifact ]] || continue
  {
    required_query_3=$(stat -c '%h' "$artifact")
    [[ -f $artifact && ! -L $artifact && ${required_query_3} == 1 ]]
  }
  checksum="$artifact.sha256"
  {
    required_query_4=$(stat -c '%h' "$checksum")
    [[ -f $checksum && ! -L $checksum && ${required_query_4} == 1 ]]
  }
  {
    required_query_5=$(stat -c '%U:%G' "$artifact")
    [[ ${required_query_5} == "$daily_owner" ]]
  }
  {
    required_query_6=$(stat -c '%U:%G' "$checksum")
    [[ ${required_query_6} == "$daily_owner" ]]
  }
  name=${artifact##*/}
  [[ $name =~ ^sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age$ ]]
  stamp=${name#sub2api-}
  stamp=${stamp%.tar.age}
  date_input="${stamp:0:8} ${stamp:9:2}:${stamp:11:2}:${stamp:13:2}"
  artifact_epoch=$(date -u -d "$date_input" +%s)
  [[ $artifact_epoch =~ ^[0-9]+$ ]]
  if [[ $verified_mode == true ]]; then
    [[ $(date -u -d "@$artifact_epoch" +%Y%m%dT%H%M%SZ) == "$stamp" ]]
    artifact_identity=$(file_identity "$artifact")
    checksum_identity=$(file_identity "$checksum")
  fi
  expected=$(sha256sum "$artifact" | awk '{print $1}')
  {
    required_query_7=$(cat "$checksum")
    required_query_8=$(cat "$checksum")
    [[ ${required_query_7} == "$expected  $name" || ${required_query_8} == "$expected *$name" ]]
  }
  {
    required_query_9=$(stat -c '%Y' "$artifact")
    required_query_10=$(stat -c '%s' "$artifact")
    printf '%s\t%s\t%s\t%s\t%s\n' \
    "$artifact_epoch" "$required_query_9" "$name" "$required_query_10" "$expected"
  } >> "$entries"
  if [[ $verified_mode == true ]]; then
    checksum_size=$(stat -c '%s' "$checksum")
    checksum_digest=$(sha256sum "$checksum" | awk '{print $1}')
    kind=candidate
    if [[ $name == "$verified_daily_name" ]]; then
      [[ $expected == "$verified_daily_sha256" && $required_query_10 =~ ^[1-9][0-9]*$ ]]
      kind=protect
    fi
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "$artifact_epoch" "$kind" "$artifact" "$required_query_10" "$expected" "$artifact_identity" \
      "$checksum_size" "$checksum_digest" "$checksum_identity" >> "$plan"
  fi
done

if [[ $verified_mode == true ]]; then
  LC_ALL=C sort -nr "$plan" > "$work/sorted"
  mv -- "$work/sorted" "$plan"
  IFS=$'\t' read -r newest_epoch kind rest < "$plan"
  [[ $kind == protect ]]
  # Recheck the entire directory and each pair after hashing and before any deletion.
  [[ ! -L $daily && $(stat -c '%d:%i:%u:%g' -- "$daily") == "$daily_identity" ]]
  current_inventory=( "$daily"/*.tar.age )
  [[ ${#current_inventory[@]} == ${#inventory[@]} ]]
  for index in "${!inventory[@]}"; do
    [[ ${current_inventory[index]} == "${inventory[index]}" ]]
  done
  while IFS=$'\t' read -r artifact_epoch kind artifact bytes digest artifact_identity checksum_size checksum_digest checksum_identity; do
    checksum="$artifact.sha256"
    for path in "$artifact" "$checksum"; do
      [[ -f $path && ! -L $path && $(stat -c '%h:%U:%G' -- "$path") == "1:$daily_owner" ]]
    done
    [[ $(file_identity "$artifact") == "$artifact_identity" && $(file_identity "$checksum") == "$checksum_identity" ]]
  done < "$plan"
else
  LC_ALL=C sort -nr "$entries" > "$work/sorted"
  index=0
  while IFS=$'\t' read -r artifact_epoch mtime name bytes digest; do
    index=$((index + 1))
    if (( index > minimum_keep_daily && artifact_epoch < cutoff_epoch )); then
      artifact="$daily/$name"
      checksum="$artifact.sha256"
      printf '%s\t%s\t%s\t%s\n' "$artifact" "$bytes" "$mtime" "$digest" >> "$plan"
      {
        required_query_11=$(stat -c '%s' "$checksum") || exit $?
        required_query_12=$(stat -c '%Y' "$checksum") || exit $?
        required_query_13=$(sha256sum "$checksum" | awk '{print $1}') || exit $?
        printf '%s\t%s\t%s\t%s\n' "$checksum" "${required_query_11}" "${required_query_12}" "${required_query_13}"
      } >> "$plan"
    fi
  done < "$work/sorted"
fi

plan_sha=$(sha256sum "$plan" | awk '{print $1}')
if [[ $verified_mode == true ]]; then
  candidate_count=$(awk -F '\t' '$2 == "candidate" {n+=2} END {print n+0}' "$plan")
  candidate_bytes=$(awk -F '\t' '$2 == "candidate" {s += $4 + $7} END {printf "%.0f\n", s+0}' "$plan")
else
  candidate_count=$(awk 'NF {n++} END {print n+0}' "$plan")
  candidate_bytes=$(awk -F '\t' '{s += $2} END {printf "%.0f\n", s+0}' "$plan")
fi
free_before=$(df -PB1 "$backup_root" | awk 'NR==2 {print $4}')

if [[ $mode == apply ]]; then
  [[ $plan_sha256 =~ ^[0-9a-f]{64}$ && $plan_sha256 == "$plan_sha" ]]
  if [[ $verified_mode == true ]]; then
    while IFS=$'\t' read -r artifact_epoch kind artifact rest; do
      [[ $kind == protect ]] && continue
      name=${artifact##*/}
      [[ $kind == candidate && $artifact == "$daily/$name" && $name != "$verified_daily_name" ]]
      rm -- "$artifact"
      rm -- "$artifact.sha256"
    done < "$plan"
    free_after=$(df -PB1 "$backup_root" | awk 'NR==2 {print $4}')
    (( free_after >= minimum_free_bytes ))
    printf 'cleanup_mode=apply\ncleanup_status=completed\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\nfree_before=%s\nfree_after=%s\nprotected_name=%s\nprotected_sha256=%s\n' \
      "$plan_sha" "$candidate_count" "$candidate_bytes" "$free_before" "$free_after" "$verified_daily_name" "$verified_daily_sha256"
    exit 0
  fi
  lock_file="$backup_root/.backup-retention.lock"
  [[ ! -e $lock_file || ! -L $lock_file ]]
  exec 9>"$lock_file"
  {
    required_query_14=$(stat -c '%h' "$lock_file") || exit $?
    [[ ${required_query_14} == 1 ]]
  }
  flock -n 9
  while IFS=$'\t' read -r path bytes mtime digest; do
    {
      required_query_15=$(stat -c '%h' "$path") || exit $?
      [[ -f $path && ! -L $path && ${required_query_15} == 1 ]]
    }
    {
      required_query_16=$(stat -c '%s' "$path") || exit $?
      [[ ${required_query_16} == "$bytes" ]]
    }
    {
      required_query_17=$(sha256sum "$path" | awk '{print $1}') || exit $?
      [[ ${required_query_17} == "$digest" ]]
    }
    rm -- "$path"
  done < "$plan"
  free_after=$(df -PB1 "$backup_root" | awk 'NR==2 {print $4}')
  (( free_after >= minimum_free_bytes ))
  printf 'retention_days=%s\nminimum_keep_daily=%s\ncutoff_epoch=%s\n' "$retention_days" "$minimum_keep_daily" "$cutoff_epoch"
  printf 'cleanup_mode=apply\ncleanup_status=completed\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\nfree_before=%s\nfree_after=%s\n' \
    "$plan_sha" "$candidate_count" "$candidate_bytes" "$free_before" "$free_after"
else
  if [[ $verified_mode == true ]]; then
    printf 'cleanup_mode=dry-run\ncleanup_status=ready\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\nfree_before=%s\nfree_after=%s\nprotected_name=%s\nprotected_sha256=%s\n' \
      "$plan_sha" "$candidate_count" "$candidate_bytes" "$free_before" "$free_before" "$verified_daily_name" "$verified_daily_sha256"
    exit 0
  fi
  printf 'retention_days=%s\nminimum_keep_daily=%s\ncutoff_epoch=%s\n' "$retention_days" "$minimum_keep_daily" "$cutoff_epoch"
  printf 'cleanup_mode=dry-run\ncleanup_status=ready\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\nfree_before=%s\nfree_after=%s\n' \
    "$plan_sha" "$candidate_count" "$candidate_bytes" "$free_before" "$free_before"
fi

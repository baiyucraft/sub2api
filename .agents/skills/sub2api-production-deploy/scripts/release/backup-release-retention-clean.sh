#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

mode=${1:-dry-run}
plan_arg=${2:-}
shift 2 || true
backup_root=${BACKUP_ROOT:-/srv/sub2api-backups}
release_root=${RELEASE_ROOT:-/srv/sub2api-backups/releases}
retention_days=${RELEASE_RETENTION_DAYS:-30}
keep_recent=${KEEP_RECENT_RELEASES:-1}
keep_recent_per_profile=${KEEP_RECENT_PER_PROFILE:-$keep_recent}
keep_latest_profile_only=${KEEP_LATEST_PROFILE_ONLY:-true}
failed_retention_days=${FAILED_RELEASE_RETENTION_DAYS:-7}

[[ $mode == dry-run || $mode == apply ]]
[[ $backup_root == /srv/sub2api-backups ]]
[[ $release_root == /srv/sub2api-backups/releases ]]
[[ $retention_days =~ ^[0-9]+$ && $retention_days -ge 30 ]]
[[ $keep_recent =~ ^[0-9]+$ && $keep_recent -ge 1 ]]
[[ $keep_recent_per_profile =~ ^[0-9]+$ && $keep_recent_per_profile -ge 1 ]]
[[ $keep_latest_profile_only == true || $keep_latest_profile_only == false ]]
[[ $failed_retention_days =~ ^[0-9]+$ && $failed_retention_days -ge 1 ]]
[[ -d $backup_root && ! -L $backup_root ]]
[[ -d $release_root && ! -L $release_root ]]
observed=$(realpath -e -- "$backup_root")
[[ $observed == "$backup_root" ]]
observed=$(realpath -e -- "$release_root")
[[ $observed == "$release_root" ]]
promotion_lock="$backup_root/.release-promotion.lock"
[[ -f $promotion_lock && ! -L $promotion_lock ]]
observed=$(stat -c '%h' "$promotion_lock")
[[ $observed == 1 ]]

# Apply must rebuild the inventory and protection set while holding both
# maintenance locks.  Taking them only after planning could delete a bundle
# that became protected between the scan and the deletion.
if [[ $mode == apply ]]; then
  retention_lock="$backup_root/.backup-release-retention.lock"
  [[ ! -L $retention_lock && ( ! -e $retention_lock || -f $retention_lock ) ]]
  exec 9>>"$retention_lock"
  observed=$(stat -c '%h' "$retention_lock")
  [[ $observed == 1 ]]
  flock -n 9
  exec 8<"$promotion_lock"
  flock -n 8
fi

work=$(mktemp -d /tmp/sub2api-backup-release-retention.XXXXXX)
cleanup() { rm -f -- "$work"/* 2>/dev/null || true; rmdir -- "$work" 2>/dev/null || true; }
trap cleanup EXIT
all="$work/all"
recent="$work/recent"
protected="$work/protected"
plan="$work/plan"
candidate_ids="$work/candidate-ids"
: > "$all"; : > "$recent"; : > "$protected"; : > "$plan"; : > "$candidate_ids"
release_device=$(stat -c '%d' "$release_root")
now_epoch=$(date +%s)
cutoff=$(( now_epoch - retention_days * 86400 ))
failed_cutoff=$(( now_epoch - failed_retention_days * 86400 ))

verify_bundle() {
  local bundle=$1 release_id=$2 entry_count manifest_release transport sha expected_bundle_checksum name observed
  [[ -d $bundle && ! -L $bundle ]] || return 1
  observed=$(realpath -e -- "$bundle") || return 1
  [[ $observed == "$bundle" ]] || return 1
  observed=$(stat -c '%d' "$bundle") || return 1
  [[ $observed == "$release_device" ]] || return 1
  entry_count=$(find "$bundle" -mindepth 1 -maxdepth 1 -print | wc -l | tr -d '[:space:]') || return 1
  [[ $entry_count == 4 ]] || return 1
  for name in artifact.tar.age artifact.tar.age.sha256 manifest bundle.sha256; do
    [[ -f "$bundle/$name" && -s "$bundle/$name" && ! -L "$bundle/$name" ]] || return 1
    observed=$(stat -c '%h' "$bundle/$name") || return 1
    [[ $observed == 1 ]] || return 1
  done
  manifest_release=$(sed -n 's/^release_id=//p' "$bundle/manifest") || return 1
  transport=$(sed -n 's/^transport_artifact=//p' "$bundle/manifest") || return 1
  sha=$(sed -n 's/^sha256=//p' "$bundle/manifest") || return 1
  [[ $manifest_release == "$release_id" ]] || return 1
  [[ $transport =~ ^sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age$ ]] || return 1
  [[ $sha =~ ^[0-9a-f]{64}$ ]] || return 1
  for name in release_id transport_artifact sha256; do
    observed=$(grep -c "^$name=" "$bundle/manifest") || return 1
    [[ $observed == 1 ]] || return 1
  done
  printf 'release_id=%s\ntransport_artifact=%s\nsha256=%s\n' "$release_id" "$transport" "$sha" | cmp -s - "$bundle/manifest" || return 1
  printf '%s  artifact.tar.age\n' "$sha" | cmp -s - "$bundle/artifact.tar.age.sha256" || return 1
  expected_bundle_checksum=$(cd "$bundle" && sha256sum artifact.tar.age artifact.tar.age.sha256 manifest) || return 1
  [[ ${expected_bundle_checksum%% *} == "$sha" ]] || return 1
  printf '%s\n' "$expected_bundle_checksum" | cmp -s - "$bundle/bundle.sha256" || return 1
}

bundle_identity() {
  local directory=$1
  (cd "$directory" && stat -c '%d:%i:%h:%s:%y:%z' . artifact.tar.age artifact.tar.age.sha256 manifest bundle.sha256 &&
    sha256sum bundle.sha256) | sha256sum | awk '{print $1}'
}

release_is_explicitly_failed() {
  local profile=$1 release_id=$2 log_file="$backup_root/release-logs/$release_id/remote.raw.log"
  [[ -f $log_file && ! -L $log_file ]] || return 1
  grep -Eq '(^|[^0-9])exit=[1-9][0-9]*([^0-9]|$)|stage failed|status=failed' "$log_file" || return 1
  ! grep -Eq 'production_verified|verify-result=verified|status=pass' "$log_file"
}

find "$release_root" -mindepth 2 -maxdepth 2 -type d ! -name '.*' -print | LC_ALL=C sort > "$work/release-dirs"
mapfile -t release_dirs < "$work/release-dirs"
for bundle in "${release_dirs[@]}"; do
  profile_dir=${bundle%/*}; profile=${profile_dir##*/}; release_id=${bundle##*/}
  case "$release_id" in
    candidates|promotion-input|verified-bundles) continue ;;
  esac
  [[ $profile =~ ^[0-9]+$ ]]
  [[ $release_id =~ ^[0-9]+-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
  [[ ${release_id%%-*} == "$profile" ]]
  observed=$(realpath -e -- "$bundle")
  [[ $observed == "$release_root/$profile/$release_id" ]]
  observed=$(stat -c '%d' "$bundle")
  [[ $observed == "$release_device" ]]
  IFS=- read -r _ _ release_epoch _ <<< "$release_id"
  [[ $release_epoch =~ ^[0-9]+$ ]]
  verify_bundle "$bundle" "$release_id" || continue
  identity=$(bundle_identity "$bundle")
  printf '%s\t%s\t%s\t%s\t%s\n' "$profile" "$release_epoch" "$release_id" "$bundle" "$identity" >> "$all"
done

latest_profile=$(cut -f1 "$all" | LC_ALL=C sort -n | tail -n 1)
if [[ $keep_latest_profile_only == true ]]; then
  LC_ALL=C sort -t $'\t' -k2,2nr -k3,3 "$all" \
    | awk -F '\t' -v profile="$latest_profile" -v keep="$keep_recent" '$1 == profile && count++ < keep {print $4}' > "$recent"
else
  LC_ALL=C sort -t $'\t' -k1,1 -k2,2nr -k3,3 "$all" \
    | awk -F '\t' -v keep="$keep_recent_per_profile" 'count[$1]++ < keep {print $4}' > "$recent"
fi
: > "$work/pointers"
find "$release_root" -mindepth 1 -maxdepth 2 -type l \( -name candidate -o -name verified -o -name current -o -name previous -o -name recovery -o -name baseline \) -print0 | LC_ALL=C sort -z > "$work/protected-links"
while IFS= read -r -d '' link; do
  target=$(realpath -e -- "$link" 2>/dev/null)
  [[ -n $target && $target == "$release_root/"* && -d $target && ! -L $target ]]
  printf '%s\0%s\0' "$link" "$target" >> "$work/pointers"
  printf '%s\n' "$target" >> "$protected"
done < "$work/protected-links"
LC_ALL=C sort -u "$protected" -o "$protected"

LC_ALL=C sort -nr -k1,1 -k2,2 "$all" > "$work/sorted-all"
while IFS=$'\t' read -r profile release_epoch release_id bundle identity; do
  [[ -n $bundle ]] || continue
  protected_match=0
  grep -Fxq "$bundle" "$recent" || protected_match=$?
  case $protected_match in
    0) continue ;;
    1) ;;
    *) exit "$protected_match" ;;
  esac
  protected_match=0
  grep -Fxq "$bundle" "$protected" || protected_match=$?
  case $protected_match in
    0) continue ;;
    1) ;;
    *) exit "$protected_match" ;;
  esac
  bundle_mtime=$(stat -c '%Y' "$bundle")
  if [[ $keep_latest_profile_only != true && $bundle_mtime -ge $cutoff ]]; then
    (( bundle_mtime < failed_cutoff )) || continue
    release_is_explicitly_failed "$profile" "$release_id" || continue
  fi
  protection_markers=$(find "$bundle" -mindepth 1 -maxdepth 1 \( -name '.active' -o -name '.prepared' -o -name '.consumed' -o -name '.recovered' -o -name '.reconciliation' -o -name 'recovery-point.*' -o -name 'production-result.json' \) -print -quit)
  [[ -z $protection_markers ]] || continue
  observed=$(bundle_identity "$bundle")
  [[ $observed == "$identity" ]]
  bundle_bytes=$(find "$bundle" -mindepth 1 -maxdepth 1 -type f -printf '%s\n' | awk '{s += $1} END {printf "%.0f\n", s+0}')
  bundle_digest=$(cd "$bundle" && sha256sum artifact.tar.age artifact.tar.age.sha256 manifest bundle.sha256 | sha256sum | awk '{print $1}')
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$release_id" "$bundle" "$bundle_mtime" "$bundle_bytes" "$bundle_digest" "$release_epoch" >> "$plan"
  printf '%s\n' "$release_id" >> "$candidate_ids"
done < "$work/sorted-all"

plan_sha=$(cd "$work" && sha256sum all recent pointers protected plan | sha256sum | awk '{print $1}')
candidate_count=$(wc -l < "$plan" | tr -d '[:space:]')
candidate_bytes=$(awk -F '\t' '{s += $4} END {printf "%.0f\n", s+0}' "$plan")
candidate_release_ids=$(paste -sd, "$candidate_ids")
free_before=$(df -PB1 "$release_root" | awk 'NR==2 {print $4}')

if [[ $mode == dry-run ]]; then
  printf 'cleanup_mode=dry-run\ncleanup_status=ready\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\ncandidate_release_ids=%s\nfree_before=%s\nkeep_recent=%s\nkeep_latest_profile_only=%s\nlatest_profile=%s\nretention_days=%s\n' "$plan_sha" "$candidate_count" "$candidate_bytes" "$candidate_release_ids" "$free_before" "$keep_recent" "$keep_latest_profile_only" "$latest_profile" "$retention_days"
  exit 0
fi

[[ $plan_arg =~ ^[0-9a-f]{64}$ && $plan_arg == "$plan_sha" ]]
[[ $# -ge 1 ]]
declare -A approved=()
for release_id in "$@"; do
  [[ $release_id =~ ^[0-9]+-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
  [[ -z ${approved[$release_id]+x} ]]
  approved[$release_id]=1
  grep -Fxq "$release_id" "$candidate_ids"
done
while IFS=$'\t' read -r profile release_epoch release_id bundle identity; do
  if grep -Fxq "$bundle" "$recent"; then
    verify_bundle "$bundle" "$release_id"
  else
    [[ $? == 1 ]]
  fi
  observed=$(bundle_identity "$bundle")
  [[ $observed == "$identity" ]]
done < "$all"
deleted=0
deleted_bytes=0
while IFS=$'\t' read -r release_id bundle bundle_mtime bundle_bytes bundle_digest release_epoch; do
  [[ ${approved[$release_id]+x} == x ]] || continue
  [[ -d "$bundle" && ! -L "$bundle" ]]
  observed=$(stat -c '%Y' "$bundle")
  [[ $observed == "$bundle_mtime" ]]
  observed=$(find "$bundle" -mindepth 1 -maxdepth 1 -type f -printf '%s\n' | awk '{s += $1} END {printf "%.0f\n", s+0}')
  [[ $observed == "$bundle_bytes" ]]
  observed=$(cd "$bundle" && sha256sum artifact.tar.age artifact.tar.age.sha256 manifest bundle.sha256 | sha256sum | awk '{print $1}')
  [[ $observed == "$bundle_digest" ]]
  verify_bundle "$bundle" "$release_id"
  for name in artifact.tar.age artifact.tar.age.sha256 manifest bundle.sha256; do
    file="$bundle/$name"
    [[ -f "$file" && ! -L "$file" ]]
    observed=$(stat -c '%h' "$file")
    [[ $observed == 1 ]]
    rm -- "$file"
  done
  rmdir -- "$bundle"
  deleted=$((deleted + 1))
  deleted_bytes=$((deleted_bytes + bundle_bytes))
done < "$plan"

free_after=$(df -PB1 "$release_root" | awk 'NR==2 {print $4}')
printf 'cleanup_mode=apply\ncleanup_status=completed\nplan_sha256=%s\ndeleted_count=%s\ndeleted_bytes=%s\nfree_before=%s\nfree_after=%s\n' "$plan_sha" "$deleted" "$deleted_bytes" "$free_before" "$free_after"

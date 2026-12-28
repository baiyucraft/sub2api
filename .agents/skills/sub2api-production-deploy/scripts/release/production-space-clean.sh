#!/usr/bin/env bash
set -Eeuo pipefail
# Historical profiles keep their original authorization. Configured profiles require a signed terminal Gate.

mode=${1:?cleanup mode is required}
release_id=${2:?release ID is required}
expected_current_image=${3:?current image ID is required}
pre_switch_image=${4:?pre-switch image ID is required}
expected_plan_sha256=${5:--}
capture_input=${6:?capture input is required}
protected_recovery_release=${7:?protected recovery release is required}
details=${8:-}
[[ $# -le 8 && ( -z $details || ( $details == --details && $mode == dry-run ) ) ]]
[[ $protected_recovery_release == - || $protected_recovery_release =~ ^[1-9][0-9]{0,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
[[ $mode == dry-run || $mode == apply ]]
[[ $release_id =~ ^(182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286|28[7-9]|29[0-9]|[3-9][0-9]{2}|[1-9][0-9]{3,8})-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
[[ $expected_current_image =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $pre_switch_image =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $expected_current_image != "$pre_switch_image" ]]
if [[ $mode == apply ]]; then
  [[ $expected_plan_sha256 =~ ^[0-9a-f]{64}$ ]]
else
  [[ $expected_plan_sha256 == - ]]
fi

required_commands=(awk chmod cmp cp curl cut date df dirname docker find flock grep jq mktemp mv openssl ps python3 rm sed sha256sum sort stat sync systemctl tr wc)
for command_name in "${required_commands[@]}"; do
  command -v "$command_name" >/dev/null 2>&1 || exit 127
done

exec 9>/run/lock/sub2api-production-release.lock
flock -n 9
exec 8>/run/lock/sub2api-backup-global.lock
flock -n 8
docker info >/dev/null 2>&1

work_dir=$(mktemp -d)
cleanup() {
  rm -rf -- "$work_dir"
}
trap cleanup EXIT

active_claim=/opt/sub2api/releases/.active-release
release_root=/opt/sub2api/releases
state_root=/opt/sub2api/backups/release-state
release_dir="$release_root/$release_id"
consumed_dir="$release_dir/.consumed"
release_state_dir="$state_root/$release_id"
build_cache_max_used_space=2gb
build_cache_reserved_space=2gb
build_cache_policy=all_lru_maxused_${build_cache_max_used_space}_reserved_${build_cache_reserved_space}
candidate_archive_retention_days=3
candidate_archive_min_count=3
candidate_archive_cutoff_epoch=0
candidate_archive_count_before=0
candidate_archive_bytes_before=0
candidate_archive_count_after=0
candidate_archive_candidate_count=0
candidate_archive_candidate_count_after=0
candidate_archive_candidate_bytes=0
candidate_archive_removed=0
candidate_archive_removed_bytes=0
candidate_archive_records="$work_dir/candidate-archive-records"
candidate_archive_sorted="$work_dir/candidate-archive-sorted"
candidate_archive_candidates="$work_dir/candidate-archive-candidates"
capture_plan="$work_dir/capture-plan.jsonl"
capture_inventory="$work_dir/capture-inventory.json"
capture_candidate_count=0
capture_candidate_bytes=0
capture_removed=0
capture_removed_bytes=0

assert_release_idle() {
  [[ ! -e $active_claim && ! -L $active_claim ]]
  local release_dir
  for release_dir in "$release_root"/*; do
    [[ ! -L $release_dir ]]
    [[ -d $release_dir && ! -L $release_dir ]] || continue
    if [[ -e $release_dir/.prepared || -L $release_dir/.prepared ]]; then
      [[ -f $release_dir/.prepared && ! -L $release_dir/.prepared ]]
      if [[ -e $release_dir/.consumed || -L $release_dir/.consumed ]]; then
        [[ -d $release_dir/.consumed && ! -L $release_dir/.consumed ]]
        [[ ! -e $release_dir/.recovered && ! -L $release_dir/.recovered ]]
      else
        [[ -d $release_dir/.recovered && ! -L $release_dir/.recovered ]]
        [[ ! -e $release_dir/.consumed && ! -L $release_dir/.consumed ]]
      fi
    fi
  done
  required_value=$(ps -eo args= | awk '/docker (build|buildx)|buildctl|release\.py (deploy|deploy-start)|release\.supervisor/ && ! /awk/ {count++} END {print count+0}')
  [[ $required_value == 0 ]]
}

verify_configured_cleanup_gate() {
  local release=$1 directory=$2 gate="$2/gate.json" signature="$2/gate.sig"
  local trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
  [[ -d $directory && ! -L $directory && -f $trust && ! -L $trust &&
     -f $gate && ! -L $gate && -f $signature && ! -L $signature ]] || return 1
  openssl pkeyutl -verify -pubin -inkey "$trust" -rawin -in "$gate" -sigfile "$signature" >/dev/null 2>&1 || return 1
  jq -e --arg release "$release" '
    .manifest.schema == 2 and .manifest.release_id == $release and
    .manifest.profile == ($release | split("-")[0]) and
    (.manifest.profile_contract_sha256 | type == "string" and test("^[0-9a-f]{64}$"))
  ' "$gate" >/dev/null
}

assert_release_marker() {
  [[ -d $release_dir && ! -L $release_dir ]]
  [[ -f $release_dir/.prepared && ! -L $release_dir/.prepared ]]
  [[ -d $consumed_dir && ! -L $consumed_dir ]]
  [[ ! -e $release_dir/.recovered && ! -L $release_dir/.recovered ]]
  [[ -f $consumed_dir/marker && ! -L $consumed_dir/marker ]]
  [[ -f $consumed_dir/plaintext-cleaned && ! -L $consumed_dir/plaintext-cleaned ]]
  [[ -f $consumed_dir/CLAIM_SHA256SUMS && ! -L $consumed_dir/CLAIM_SHA256SUMS ]]
  grep -Fxq "release_id=$release_id" "$release_dir/.prepared"
  grep -Fxq "candidate_image_id=$expected_current_image" "$release_dir/.prepared"
  grep -Fxq "release_id=$release_id" "$consumed_dir/marker"
  if (( ${release_id%%-*} > 286 )); then
    verify_configured_cleanup_gate "$release_id" "$consumed_dir" || return 1
  fi
  grep -Fxq "candidate_image_id=$expected_current_image" "$consumed_dir/marker"
  [[ -d $release_state_dir && ! -L $release_state_dir ]]
  [[ -f $release_state_dir/pre-image-id && ! -L $release_state_dir/pre-image-id ]]
  required_value=$(tr -d '\r\n' < "$release_state_dir/pre-image-id")
  [[ $required_value == "$pre_switch_image" ]]
}

assert_release_identity() {
  assert_release_marker
  (cd "$consumed_dir" && sha256sum -c CLAIM_SHA256SUMS >/dev/null)
}

assert_services() {
  [[ -f /opt/sub2api/active-app && ! -L /opt/sub2api/active-app ]]
  local active_container active_port
  active_container=$(sed -n 's/^container=//p' /opt/sub2api/active-app)
  active_port=$(sed -n 's/^port=//p' /opt/sub2api/active-app)
  [[ $active_container =~ ^[A-Za-z0-9_.-]{1,100}$ ]]
  [[ $active_port == 18080 || $active_port == 18081 ]]
  required_value=$(docker inspect -f '{{.Image}}' "$active_container")
  [[ $required_value == "$expected_current_image" ]]
  required_value=$(docker inspect -f '{{.State.Status}}' "$active_container")
  [[ $required_value == running ]]
  required_value=$(docker inspect -f '{{.State.Health.Status}}' "$active_container")
  [[ $required_value == healthy ]]
  required_value=$(docker inspect -f '{{.State.Status}}' sub2api-postgres)
  [[ $required_value == running ]]
  required_value=$(docker inspect -f '{{.State.Health.Status}}' sub2api-postgres)
  [[ $required_value == healthy ]]
  required_value=$(docker inspect -f '{{.State.Status}}' sub2api-redis)
  [[ $required_value == running ]]
  required_value=$(docker inspect -f '{{.State.Health.Status}}' sub2api-redis)
  [[ $required_value == healthy ]]
  required_value=$(systemctl is-active nginx)
  [[ $required_value == active ]]
  # A one-shot backup unit may retain a terminal "failed" state after it exits.
  # Cleanup only needs to prove that no backup job is currently running; the
  # timer must still be active and enabled below.  This matches the doctor and
  # production preflight contract without masking an active backup process.
  local backup_service_state backup_service_status=0
  backup_service_state=$(systemctl is-active sub2api-backup.service 2>/dev/null) || backup_service_status=$?
  # systemctl documents status 3 for an inactive/failed unit. Other query
  # failures, including expected-looking stdout, cannot establish idleness.
  [[ $backup_service_status == 3 && ( $backup_service_state == inactive || $backup_service_state == failed ) ]]
  required_value=$(systemctl is-active sub2api-backup.timer)
  [[ $required_value == active ]]
  required_value=$(systemctl is-enabled sub2api-backup.timer)
  [[ $required_value == enabled ]]
  required_value=$(docker image inspect -f '{{.Id}}' "$pre_switch_image")
  [[ $required_value == "$pre_switch_image" ]]
  required_value=$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$active_port/health")
  [[ $required_value == 200 ]]
}

write_candidate_archive_records() {
  local path relative candidate_release metadata consumed
  : > "$candidate_archive_records"
  find "$release_root" -xdev -mindepth 2 -maxdepth 3 -type f -name candidate.tar.gz -print0 > "$work_dir/archive-inventory" || return 1
  while IFS= read -r -d '' path; do
    [[ -f $path && ! -L $path ]] || continue
    relative=${path#"$release_root/"}
    candidate_release=${relative%%/*}
    [[ $candidate_release =~ ^[0-9]+-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]] || continue
    [[ $relative =~ ^[A-Za-z0-9._/-]+$ ]] || continue
    metadata=$(TZ=UTC0 stat --printf "%Y\t%s\t%h\t$relative\t%d:%i:%z" -- "$path") || return 1
    consumed=$'0\t-'
    if [[ $relative == "$candidate_release/.consumed/candidate.tar.gz" ]]; then
      consumed=$(consumed_archive_time "$candidate_release") || consumed=$'0\t-'
    fi
    printf '%s\t%s\n' "$metadata" "$consumed" >> "$candidate_archive_records" || return 1
  done < "$work_dir/archive-inventory"
}

verify_consumed_archive_owner() {
  local candidate_release=$1 directory="$release_root/$1"
  [[ $candidate_release =~ ^(182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286|28[7-9]|29[0-9]|[3-9][0-9]{2}|[1-9][0-9]{3,8})-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]] || return 1
  [[ -d $directory && ! -L $directory && -d $directory/.consumed && ! -L $directory/.consumed ]] || return 1
  if (( ${candidate_release%%-*} > 286 )); then
    [[ -f $directory/.consumed/marker && ! -L $directory/.consumed/marker ]] || return 1
    grep -Fxq "release_id=$candidate_release" "$directory/.consumed/marker" || return 1
    verify_configured_cleanup_gate "$candidate_release" "$directory/.consumed" || return 1
  fi
}

file_sha256() {
  local digest
  digest=$(sha256sum -- "$1") || return 1
  printf '%s\n' "${digest%% *}"
}

consumed_archive_time() {
  local release=$1 directory="$release_root/$1/.consumed" marker="$release_root/$1/.consumed/marker"
  local issued epoch timestamp image digest metadata
  verify_consumed_archive_owner "$release" || return 1
  [[ -f $marker && ! -L $marker ]] || return 1
  metadata=$(stat -c '%u:%g:%a:%h' -- "$marker") || return 1
  [[ $metadata == 0:0:400:1 ]] || return 1
  digest=$(file_sha256 "$marker") || return 1
  [[ $(sed -n 's/^release_id=//p' "$marker") == "$release" ]] || return 1
  image=$(sed -n 's/^candidate_image_id=//p' "$marker") || return 1
  [[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  timestamp=$(sed -n 's/^consumed_at=//p' "$marker") || return 1
  [[ $timestamp =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || return 1
  epoch=$(date -u -d "$timestamp" +%s) || return 1
  [[ $(date -u -d "@$epoch" +%Y-%m-%dT%H:%M:%SZ) == "$timestamp" ]] || return 1
  issued=${release%-*}
  issued=${issued##*-}
  [[ $issued =~ ^[1-9][0-9]{0,11}$ ]] || return 1
  (( issued <= epoch && epoch <= current_epoch )) || return 1
  if (( ${release%%-*} > 286 )); then
    jq -e --arg image "$image" --argjson consumed "$epoch" '
      .evidence.candidate_image_id == $image and
      (.manifest.created_at | type == "number" and . > 0 and . <= $consumed)
    ' "$directory/gate.json" >/dev/null || return 1
  fi
  [[ $(file_sha256 "$marker") == "$digest" ]] || return 1
  printf '%s\t%s\n' "$epoch" "$digest"
}

recovered_archive_receipt() {
  local candidate_release=$1 size=$2 cutoff_epoch=$3
  local parent="$release_root/$1" directory="$release_root/$1/.recovered"
  local state="$state_root/$1"
  local gate="$directory/gate.json" signature="$directory/gate.sig"
  local marker="$directory/marker" cleaned="$directory/plaintext-cleaned"
  local claim="$directory/CLAIM_SHA256SUMS" trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
  local metadata file archive_sha image recovered_at recovered_epoch containers candidate_checksum_count
  local gate_sha signature_sha claim_sha marker_sha cleaned_sha
  [[ $candidate_release =~ ^[1-9][0-9]{0,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]] || return 1
  [[ $candidate_release != "$protected_recovery_release" ]] || return 1
  for file in "$release_root" "$parent" "$directory"; do
    [[ -d $file && ! -L $file ]] || return 1
    metadata=$(stat -c '%u:%g:%a' -- "$file") || return 1
    case "$metadata" in 0:0:700|0:0:750|0:0:755) ;; *) return 1 ;; esac
  done
  [[ ! -e $parent/.consumed && ! -L $parent/.consumed &&
     ! -e $parent/.reconciliation && ! -L $parent/.reconciliation &&
     ! -L $state ]] || return 1
  if [[ -e $state ]]; then
    [[ -d $state ]] || return 1
    local state_entries
    state_entries=$(find "$state" -mindepth 1 -maxdepth 1 \
      ! \( -type f \( -name recovery-point.age -o -name recovery-point.age.sha256 -o -name pre-image-id \
        -o -name backup-result -o -name backup-result.sha256 -o -name backup-failure \) \) -print -quit) || return 1
    [[ -z $state_entries ]] || return 1
  fi
  for file in "$gate" "$signature" "$claim" "$marker" "$cleaned" "$directory/release_id"; do
    [[ -f $file && ! -L $file && -s $file ]] || return 1
    metadata=$(stat -c '%u:%g:%a:%h' -- "$file") || return 1
    [[ $metadata =~ ^0:0:[46]00:1$ ]] || return 1
  done
  if [[ -e $parent/recovery-checkpoints || -L $parent/recovery-checkpoints ]]; then
    file="$parent/recovery-checkpoints/claim_reconciled.done"
    [[ -d $parent/recovery-checkpoints && ! -L $parent/recovery-checkpoints &&
       -f $file && ! -L $file && -s $file ]] || return 1
  fi
  grep -Fxq "release_id=$candidate_release" "$marker" || return 1
  grep -Fxq "release_id=$candidate_release" "$directory/release_id" || return 1
  recovered_at=$(sed -n 's/^recovered_at=//p' "$marker") || return 1
  [[ $recovered_at =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || return 1
  recovered_epoch=$(date -u -d "$recovered_at" +%s) || return 1
  (( recovered_epoch < cutoff_epoch )) || return 1
  [[ -f $trust && ! -L $trust ]] || return 1
  openssl pkeyutl -verify -pubin -inkey "$trust" -rawin -in "$gate" -sigfile "$signature" >/dev/null 2>&1 || return 1
  archive_sha=$(jq -er --arg release "$candidate_release" --arg size "$size" '
    select(.manifest.release_id == $release)
    | select(.manifest.schema == 1 or
        (.manifest.schema == 2 and (.evidence.candidate_size | tostring) == $size))
    | .evidence.candidate_archive_sha256 | select(type == "string" and test("^[0-9a-f]{64}$"))
  ' "$gate") || return 1
  image=$(jq -er '.evidence.candidate_image_id | select(type == "string" and test("^sha256:[0-9a-f]{64}$"))' "$gate") || return 1
  [[ $image != "$expected_current_image" && $image != "$pre_switch_image" ]] || return 1
  containers=$(docker ps -a --format '{{.Names}}') || return 1
  [[ $'\n'"$containers"$'\n' != *$'\n'"sub2api-candidate-$candidate_release"$'\n'* &&
     $'\n'"$containers"$'\n' != *$'\n'"sub2api-migrate-$candidate_release"$'\n'* ]] || return 1
  candidate_checksum_count=$(grep -Fxc "$archive_sha  candidate.tar.gz" "$claim") || return 1
  [[ $candidate_checksum_count == 1 ]] || return 1
  gate_sha=$(file_sha256 "$gate") || return 1
  signature_sha=$(file_sha256 "$signature") || return 1
  claim_sha=$(file_sha256 "$claim") || return 1
  marker_sha=$(file_sha256 "$marker") || return 1
  cleaned_sha=$(file_sha256 "$cleaned") || return 1
  jq -cnS --arg release_id "$candidate_release" --arg candidate_archive_sha256 "$archive_sha" \
    --arg gate_sha256 "$gate_sha" --arg gate_signature_sha256 "$signature_sha" \
    --arg claim_sha256 "$claim_sha" --arg recovery_marker_sha256 "$marker_sha" \
    --arg plaintext_cleaned_sha256 "$cleaned_sha" \
    '$ARGS.named + {schema:1}'
}

verify_recovered_archive_claim() {
  local directory=$1 line relative
  local entry_pattern='^[0-9a-f]{64}  (candidate\.tar\.gz|gate\.(json|sig)|profile-contract\.json|assets/[A-Za-z0-9_.-]+)$'
  [[ -d $directory/assets && ! -L $directory/assets ]] || return 1
  while IFS= read -r line; do
    [[ $line =~ $entry_pattern ]] || return 1
    relative=${BASH_REMATCH[1]}
    [[ -f $directory/$relative && ! -L $directory/$relative ]] || return 1
  done < "$directory/CLAIM_SHA256SUMS"
  (cd -- "$directory" && sha256sum --strict -c CLAIM_SHA256SUMS >/dev/null)
}

publish_recovered_archive_receipt() {
  local directory=$1 contents=$2 temp path="$1/candidate-archive-retired.json"
  if [[ ! -e $path && ! -L $path ]]; then
    temp=$(mktemp -- "$directory/.candidate-archive-retired.XXXXXXXX") || return 1
    # The release lock serializes publication. Sync the receipt before the archive can be removed.
    if ! (printf '%s\n' "$contents" > "$temp" && chmod 400 -- "$temp" &&
          sync -- "$temp" && mv -T -- "$temp" "$path"); then
      rm -f -- "$temp"
      return 1
    fi
  fi
  [[ -f $path && ! -L $path && $(stat -c '%u:%g:%a:%h' -- "$path") == 0:0:400:1 ]] || return 1
  cmp -s -- "$path" <(printf '%s\n' "$contents") || return 1
  sync -- "$directory"
}

select_candidate_archive_sets() {
  local cutoff_epoch=$1
  local rank=0 keep_since=0 mtime size links relative identity consumed_epoch marker_sha candidate_release receipt proof
  : > "$candidate_archive_candidates" || return 1
  LC_ALL=C sort -t $'\t' -k6,6nr -k4,4r "$candidate_archive_records" > "$candidate_archive_sorted" || return 1
  while IFS=$'\t' read -r mtime size links relative identity consumed_epoch marker_sha; do
    candidate_release=${relative%%/*}
    proof=-
    case "$relative" in
      "$candidate_release/.consumed/candidate.tar.gz")
        # Unknown consumption times protect the archive without displacing a known recent release.
        (( consumed_epoch > 0 )) || continue
        rank=$((rank + 1))
        if (( rank <= candidate_archive_min_count )); then
          keep_since=$consumed_epoch
          continue
        fi
        (( consumed_epoch < keep_since && consumed_epoch < cutoff_epoch )) || continue
        [[ ! -e $release_root/$candidate_release/.recovered && ! -L $release_root/$candidate_release/.recovered &&
           ! -e $release_root/$candidate_release/.reconciliation && ! -L $release_root/$candidate_release/.reconciliation ]] || continue
        ;;
      "$candidate_release/.recovered/candidate.tar.gz")
        if [[ $links != 1 || $candidate_release == "$release_id" ]] || (( mtime >= cutoff_epoch )); then
          continue
        fi
        receipt=$(recovered_archive_receipt "$candidate_release" "$size" "$cutoff_epoch") || continue
        verify_recovered_archive_claim "$release_root/$candidate_release/.recovered" || continue
        proof=$(sha256sum <<<"$receipt") || return 1
        proof=${proof%% *}
        ;;
      *) continue ;;
    esac
    if [[ $links != 1 || $candidate_release == "$release_id" || $candidate_release == "$protected_recovery_release" ]] || (( mtime >= cutoff_epoch )); then
      continue
    fi
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$mtime" "$size" "$links" "$relative" "$identity" "$proof" "$consumed_epoch" "$marker_sha" >> "$candidate_archive_candidates" || return 1
  done < "$candidate_archive_sorted"
}

build_candidate_archive_plan() {
  current_epoch=$(date +%s)
  [[ $current_epoch =~ ^[0-9]+$ ]]
  candidate_archive_cutoff_epoch=$(( current_epoch - candidate_archive_retention_days * 86400 ))
  write_candidate_archive_records
  select_candidate_archive_sets "$candidate_archive_cutoff_epoch"
  candidate_archive_count_before=$(awk 'NF {count++} END {print count+0}' "$candidate_archive_records")
  candidate_archive_bytes_before=$(awk -F '\t' '{total += $2} END {printf "%.0f\n", total+0}' "$candidate_archive_records")
  candidate_archive_candidate_count=$(awk 'NF {count++} END {print count+0}' "$candidate_archive_candidates")
  candidate_archive_candidate_bytes=$(awk -F '\t' '{total += $2} END {printf "%.0f\n", total+0}' "$candidate_archive_candidates")
}

remove_candidate_archives() {
  local mtime size links relative identity proof consumed_epoch marker_sha consumed
  local receipt receipt_sha candidate_release path removed=0 removed_bytes=0
  while IFS=$'\t' read -r mtime size links relative identity proof consumed_epoch marker_sha; do
    candidate_release=${relative%%/*}
    [[ $links == 1 && $candidate_release != "$release_id" && $candidate_release != "$protected_recovery_release" ]] || return 1
    assert_release_idle
    assert_release_marker
    assert_services
    path="$release_root/$relative"
    [[ -f $path && ! -L $path ]] || return 1
    case "$relative" in
      "$candidate_release/.consumed/candidate.tar.gz")
        [[ $proof == - ]] || return 1
        [[ ! -e $release_root/$candidate_release/.recovered && ! -L $release_root/$candidate_release/.recovered &&
           ! -e $release_root/$candidate_release/.reconciliation && ! -L $release_root/$candidate_release/.reconciliation ]] || return 1
        consumed=$(consumed_archive_time "$candidate_release") || return 1
        [[ $consumed == "$consumed_epoch"$'\t'"$marker_sha" ]] || return 1
        ;;
      "$candidate_release/.recovered/candidate.tar.gz")
        receipt=$(recovered_archive_receipt "$candidate_release" "$size" "$candidate_archive_cutoff_epoch") || return 1
        receipt_sha=$(sha256sum <<<"$receipt") || return 1
        [[ ${receipt_sha%% *} == "$proof" ]] || return 1
        verify_recovered_archive_claim "${path%/*}" || return 1
        publish_recovered_archive_receipt "${path%/*}" "$receipt" || return 1
        ;;
      *) return 1 ;;
    esac
    required_value=$(TZ=UTC0 stat --printf '%Y\t%s\t%h\t%d:%i:%z' -- "$path") || return 1
    [[ $required_value == "$mtime"$'\t'"$size"$'\t'"$links"$'\t'"$identity" ]] || return 1
    rm -f -- "$path" || return 1
    [[ ! -e $path && ! -L $path ]] || return 1
    removed=$((removed + 1))
    removed_bytes=$((removed_bytes + size))
  done < "$candidate_archive_candidates"
  printf '%s\t%s\n' "$removed" "$removed_bytes"
}

write_container_images() {
  local container_ids
  container_ids=$(docker ps -aq --no-trunc) || return 1
  if [[ -n $container_ids ]]; then
    docker inspect -f '{{.Image}}' $container_ids || return 1
  fi
}

write_protected_images() {
  printf '%s\n%s\n' "$expected_current_image" "$pre_switch_image" || return 1
  write_container_images || return 1
  local release_state path image_id
  [[ -d $state_root && ! -L $state_root ]] || return 1
  for release_state in "$state_root"/*; do
    [[ ! -L $release_state ]] || return 1
    [[ -d $release_state && ! -L $release_state ]] || continue
    path="$release_state/pre-image-id"
    if [[ ! -e $path && ! -L $path ]]; then
      continue
    fi
    [[ -f $path && ! -L $path ]] || return 1
    image_id=$(tr -d '\r\n' < "$path") || return 1
    [[ $image_id =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    printf '%s\n' "$image_id" || return 1
  done
}

read_image_tags() {
  local tags tag
  tags=$(docker image inspect -f '{{range .RepoTags}}{{println .}}{{end}}' "$1") || return 2
  if [[ -z $tags ]]; then
    printf '%s\n' -
    return
  fi
  while IFS= read -r tag; do
    [[ $tag =~ ^sub2api:[A-Za-z0-9_.-]+-[0-9a-f]{40}$ ]] || return 1
  done <<<"$tags"
  LC_ALL=C sort -u <<<"$tags" | tr '\n' ',' || return 2
}

list_image_candidates() {
  local image_id image_size tags tag_status protected_match
  write_protected_images | LC_ALL=C sort -u > "$work_dir/protected-images" || return 1
  {
    docker image ls --no-trunc --filter 'reference=sub2api:*' --format '{{.ID}}' || return 1
    # Failed candidate imports may leave untagged layers. They are considered
    # only after protected-container and release-image checks below.
    docker image ls --no-trunc --filter dangling=true --format '{{.ID}}' || return 1
  } | LC_ALL=C sort -u > "$work_dir/sub2api-images" || return 1
  : > "$work_dir/image-candidates"
  while IFS= read -r image_id; do
    [[ $image_id =~ ^sha256:[0-9a-f]{64}$ ]] || continue
    protected_match=0
    grep -Fxq "$image_id" "$work_dir/protected-images" || protected_match=$?
    case $protected_match in
      0) continue ;;
      1) ;;
      *) return "$protected_match" ;;
    esac
    tag_status=0
    tags=$(read_image_tags "$image_id") || tag_status=$?
    case $tag_status in
      0) ;;
      1) continue ;;
      *) return 1 ;;
    esac
    image_size=$(docker image inspect -f '{{.Size}}' "$image_id") || return 1
    [[ $image_size =~ ^[0-9]+$ ]] || return 1
    printf '%s\t%s\t%s\n' "$image_id" "$image_size" "$tags" >> "$work_dir/image-candidates" || return 1
  done < "$work_dir/sub2api-images"
  cut -f1 "$work_dir/image-candidates"
}

remove_image_candidates() {
  local image_id image_size planned_tags tags_output removed=0 remaining_image_ids remaining_id protected_match
  local -a tags
  while IFS=$'\t' read -r image_id image_size planned_tags; do
    [[ -n $image_id ]] || continue
    assert_release_idle
    assert_release_marker
    assert_services
    write_protected_images | LC_ALL=C sort -u > "$work_dir/protected-images-now" || return 1
    protected_match=0
    grep -Fxq "$image_id" "$work_dir/protected-images-now" || protected_match=$?
    case $protected_match in
      0) return 1 ;;
      1) ;;
      *) return "$protected_match" ;;
    esac
    tags_output=$(read_image_tags "$image_id") || return 1
    [[ $tags_output == "$planned_tags" ]] || return 1
    if [[ $planned_tags != - ]]; then
      IFS=, read -r -a tags <<<"$planned_tags" || return 1
      docker image rm --no-prune "${tags[@]}" >/dev/null 2>&1 || return 1
    else
      docker image rm --no-prune "$image_id" >/dev/null 2>&1 || return 1
    fi
    remaining_image_ids=$(docker image ls -a --no-trunc --format '{{.ID}}') || return 1
    while IFS= read -r remaining_id; do
      [[ $remaining_id != "$image_id" ]] || return 1
    done <<<"$remaining_image_ids"
    removed=$((removed + 1))
  done < "$work_dir/planned-images"
  printf '%s\n' "$removed"
}

snapshot_build_cache() {
  docker buildx du --format '{{json .}}' 2>/dev/null | jq -ces '
    map(.ID | if type == "string" and test("^[a-z0-9]{1,128}$") then . else error("invalid cache ID") end)
    | if length != (unique | length) then error("duplicate cache ID") else sort end
  '
}

write_cleanup_details() {
  local mtime bytes links relative identity proof consumed_epoch marker_sha identity_sha
  while IFS=$'\t' read -r mtime bytes links relative identity proof consumed_epoch marker_sha; do
    identity_sha=$(printf '%s' "$identity" | sha256sum) || return 1
    jq -ecn --arg release "${relative%%/*}" --arg kind "$([[ $proof == - ]] && printf consumed || printf recovered)" \
      --arg identity "${identity_sha%% *}" --arg bytes "$bytes" --arg epoch "$consumed_epoch" '
      {release_id:$release, kind:$kind, identity_sha256:$identity, bytes:($bytes | tonumber),
       consumed_at_epoch:(if $epoch == "0" then null else ($epoch | tonumber) end)}
    ' || return 1
  done < "$candidate_archive_candidates" > "$work_dir/archive-details.jsonl"
  jq -ecn --arg digest "$plan_sha256" --arg policy "$build_cache_policy" \
    --argjson records "$build_cache_records_before" --arg cache_sha "$build_cache_snapshot_sha256" \
    --slurpfile captures "$work_dir/capture-details.jsonl" --slurpfile archives "$work_dir/archive-details.jsonl" \
    --rawfile images "$work_dir/image-candidate-ids" '
    {plan_sha256:$digest, captures:$captures, archives:$archives, images:($images | split("\n") | map(select(length > 0))),
     buildx:{policy:$policy, records:$records, inventory_sha256:$cache_sha, prune_if_nonempty:($records > 0)}}
  '
}

assert_release_idle
assert_release_identity
assert_services
root_free_before_bytes=$(df -PB1 / | awk 'NR==2{print $4}')
containerd_free_before_bytes=$(df -PB1 /var/lib/containerd | awk 'NR==2{print $4}')
migration_evidence_containers=$(docker ps -a --format '{{.Names}}' | awk '$0 ~ /^sub2api-migrate-/ {count++} END {print count+0}')
list_image_candidates > "$work_dir/image-candidate-ids"
cp -- "$work_dir/image-candidates" "$work_dir/planned-images"
image_candidates=$(awk 'NF {count++} END {print count+0}' "$work_dir/image-candidate-ids")
image_candidate_logical_bytes=$(awk -F '\t' '{total += $2} END {printf "%.0f\n", total+0}' "$work_dir/image-candidates")
build_candidate_archive_plan
cleaner_dir=$(dirname -- "$0")
[[ $capture_input == "$cleaner_dir/capture-input.jsonl" ]]
capture_helper="$cleaner_dir/production-capture-clean.py"
capture_input_sha256=$(sha256sum "$capture_input" | awk '{print $1}')
[[ $capture_input_sha256 =~ ^[0-9a-f]{64}$ ]]
capture_options=(--inventory "$capture_inventory")
[[ -z $details ]] || capture_options+=(--details "$work_dir/capture-details.jsonl")
python3 -I -S -B "$capture_helper" plan "$capture_input" "${capture_options[@]}" > "$capture_plan"
capture_count_before=$(jq -er '.count' "$capture_inventory")
capture_bytes_before=$(jq -er '.bytes' "$capture_inventory")
capture_candidate_count=$(wc -l < "$capture_plan" | tr -d ' ')
capture_candidate_bytes=$(jq -s 'map(.bytes) | add // 0' "$capture_plan")
[[ $capture_count_before =~ ^[0-9]+$ && $capture_bytes_before =~ ^[0-9]+$ ]]
[[ $capture_candidate_count =~ ^[0-9]+$ && $capture_candidate_bytes =~ ^[0-9]+$ ]]
(( capture_candidate_count <= capture_count_before && capture_candidate_bytes <= capture_bytes_before ))
snapshot_build_cache > "$work_dir/build-cache-plan.json"
build_cache_records_before=$(jq -er 'length' "$work_dir/build-cache-plan.json")
build_cache_snapshot_sha256=$(file_sha256 "$work_dir/build-cache-plan.json")
{
  printf 'release_id=%s\n' "$release_id"
  printf 'current_image_id=%s\n' "$expected_current_image"
  printf 'pre_switch_image_id=%s\n' "$pre_switch_image"
  printf 'candidate_archive_retention_days=%s\n' "$candidate_archive_retention_days"
  printf 'candidate_archive_min_count=%s\n' "$candidate_archive_min_count"
  printf 'protected_recovery_release=%s\n' "$protected_recovery_release"
  printf 'candidate_archive_records\n'
  cat "$candidate_archive_sorted"
  printf 'candidate_archive_candidates\n'
  cat "$candidate_archive_candidates"
  printf '%s\n' image_candidates
  cat "$work_dir/planned-images"
  printf 'build_cache_policy=%s\nbuild_cache_snapshot_sha256=%s\n' "$build_cache_policy" "$build_cache_snapshot_sha256"
  printf 'capture_input_sha256=%s\n' "$capture_input_sha256"
  printf '%s\n' capture_candidates
  cat "$capture_plan"
} > "$work_dir/cleanup-plan"
plan_sha256=$(sha256sum "$work_dir/cleanup-plan" | awk '{print $1}')
[[ $plan_sha256 =~ ^[0-9a-f]{64}$ ]]
removed_images=0
build_cache_gc_attempted=false

if [[ $mode == apply ]]; then
  [[ $plan_sha256 == "$expected_plan_sha256" ]]
  snapshot_build_cache > "$work_dir/build-cache-before-apply.json"
  cmp -s -- "$work_dir/build-cache-plan.json" "$work_dir/build-cache-before-apply.json"
  if (( capture_candidate_count > 0 )); then
    assert_release_idle
    assert_release_marker
    assert_services
    python3 -I -S -B "$capture_helper" apply "$capture_plan" > "$work_dir/removed-captures"
    read -r capture_removed capture_removed_bytes < "$work_dir/removed-captures"
    [[ $capture_removed == "$capture_candidate_count" && $capture_removed_bytes == "$capture_candidate_bytes" ]]
  fi
  # Keep mutating functions in this strict shell: command/process substitutions
  # can disable errexit or hide the producer status before the next deletion.
  remove_candidate_archives > "$work_dir/removed-archives"
  read -r candidate_archive_removed candidate_archive_removed_bytes < "$work_dir/removed-archives"
  remove_image_candidates > "$work_dir/removed-images"
  read -r removed_images < "$work_dir/removed-images"
  [[ $removed_images == "$image_candidates" ]]
  assert_release_idle
  assert_release_marker
  assert_services
  snapshot_build_cache > "$work_dir/build-cache-before-prune.json"
  if (( removed_images > 0 )); then
    jq -es '(.[1] - .[0] | length) == 0' \
      "$work_dir/build-cache-plan.json" "$work_dir/build-cache-before-prune.json" >/dev/null
  else
    cmp -s -- "$work_dir/build-cache-plan.json" "$work_dir/build-cache-before-prune.json"
  fi
  build_cache_records_before_prune=$(jq -er 'length' "$work_dir/build-cache-before-prune.json")
  if (( build_cache_records_before_prune > 0 )); then
    docker buildx prune --all --force \
      --max-used-space "$build_cache_max_used_space" \
      --reserved-space "$build_cache_reserved_space" >/dev/null 2>&1
    build_cache_gc_attempted=true
  fi
  assert_release_idle
  assert_release_identity
  assert_services
  cleanup_status=completed
else
  if [[ -n $details ]]; then
    plan_details=$(write_cleanup_details)
  fi
  cleanup_status=ready
fi

if [[ $mode == apply ]]; then
  write_candidate_archive_records
  select_candidate_archive_sets "$candidate_archive_cutoff_epoch"
  candidate_archive_count_after=$(awk 'NF {count++} END {print count+0}' "$candidate_archive_records")
  candidate_archive_candidate_count_after=$(awk 'NF {count++} END {print count+0}' "$candidate_archive_candidates")
else
  candidate_archive_count_after=$candidate_archive_count_before
  candidate_archive_candidate_count_after=$candidate_archive_candidate_count
fi
[[ $candidate_archive_removed =~ ^[0-9]+$ ]]
[[ $candidate_archive_removed_bytes =~ ^[0-9]+$ ]]
[[ $candidate_archive_count_after =~ ^[0-9]+$ ]]
[[ $candidate_archive_candidate_count_after =~ ^[0-9]+$ ]]
[[ $candidate_archive_removed -le $candidate_archive_candidate_count ]]
[[ $candidate_archive_count_after -eq $((candidate_archive_count_before - candidate_archive_removed)) ]]
if [[ $mode == dry-run ]]; then
  [[ $candidate_archive_removed == 0 && $candidate_archive_removed_bytes == 0 ]]
else
  [[ $candidate_archive_removed == $candidate_archive_candidate_count ]]
  [[ $candidate_archive_candidate_count_after == 0 ]]
fi

list_image_candidates > "$work_dir/image-candidate-ids-after"
image_candidates_after=$(awk 'NF {count++} END {print count+0}' "$work_dir/image-candidate-ids-after")
if [[ $mode == apply ]]; then
  docker image ls -a --no-trunc --format '{{.ID}}' > "$work_dir/image-ids-after"
  remaining_planned=0
  grep -Fxq -f "$work_dir/image-candidate-ids" "$work_dir/image-ids-after" || remaining_planned=$?
  [[ $remaining_planned == 1 ]]
else
  cmp -s -- "$work_dir/planned-images" "$work_dir/image-candidates"
fi
snapshot_build_cache > "$work_dir/build-cache-after.json"
if [[ $mode == dry-run ]]; then
  cmp -s -- "$work_dir/build-cache-plan.json" "$work_dir/build-cache-after.json"
fi
build_cache_records_after=$(jq -er 'length' "$work_dir/build-cache-after.json")
root_free_after_bytes=$(df -PB1 / | awk 'NR==2{print $4}')
containerd_free_after_bytes=$(df -PB1 /var/lib/containerd | awk 'NR==2{print $4}')
root_free_delta_bytes=$((root_free_after_bytes - root_free_before_bytes))
containerd_free_delta_bytes=$((containerd_free_after_bytes - containerd_free_before_bytes))
printf 'cleanup_mode=%s\n' "$mode"
printf 'cleanup_status=%s\n' "$cleanup_status"
printf 'plan_sha256=%s\n' "$plan_sha256"
printf 'release_id=%s\n' "$release_id"
printf 'current_image_id=%s\n' "$expected_current_image"
printf 'pre_switch_image_id=%s\n' "$pre_switch_image"
printf 'candidate_archive_retention_days=%s\n' "$candidate_archive_retention_days"
printf 'candidate_archive_min_count=%s\n' "$candidate_archive_min_count"
printf 'candidate_archive_cutoff_epoch=%s\n' "$candidate_archive_cutoff_epoch"
printf 'candidate_archive_count_before=%s\n' "$candidate_archive_count_before"
printf 'candidate_archive_bytes_before=%s\n' "$candidate_archive_bytes_before"
printf 'candidate_archive_count_after=%s\n' "$candidate_archive_count_after"
printf 'candidate_archive_candidate_count=%s\n' "$candidate_archive_candidate_count"
printf 'candidate_archive_candidate_count_after=%s\n' "$candidate_archive_candidate_count_after"
printf 'candidate_archive_candidate_bytes=%s\n' "$candidate_archive_candidate_bytes"
printf 'candidate_archive_removed=%s\n' "$candidate_archive_removed"
printf 'candidate_archive_removed_bytes=%s\n' "$candidate_archive_removed_bytes"
printf 'capture_count_before=%s\n' "$capture_count_before"
printf 'capture_bytes_before=%s\n' "$capture_bytes_before"
printf 'capture_candidate_count=%s\n' "$capture_candidate_count"
printf 'capture_candidate_bytes=%s\n' "$capture_candidate_bytes"
printf 'capture_removed=%s\n' "$capture_removed"
printf 'capture_removed_bytes=%s\n' "$capture_removed_bytes"
printf 'root_free_before_bytes=%s\n' "$root_free_before_bytes"
printf 'root_free_after_bytes=%s\n' "$root_free_after_bytes"
printf 'root_free_delta_bytes=%s\n' "$root_free_delta_bytes"
printf 'containerd_free_before_bytes=%s\n' "$containerd_free_before_bytes"
printf 'containerd_free_after_bytes=%s\n' "$containerd_free_after_bytes"
printf 'containerd_free_delta_bytes=%s\n' "$containerd_free_delta_bytes"
printf 'migration_evidence_containers=%s\n' "$migration_evidence_containers"
printf 'image_candidates=%s\n' "$image_candidates"
printf 'image_candidates_after=%s\n' "$image_candidates_after"
printf 'image_candidate_logical_bytes=%s\n' "$image_candidate_logical_bytes"
printf 'removed_images=%s\n' "$removed_images"
printf 'build_cache_records_before=%s\n' "$build_cache_records_before"
printf 'build_cache_records_after=%s\n' "$build_cache_records_after"
printf 'build_cache_policy=%s\n' "$build_cache_policy"
printf 'build_cache_gc_attempted=%s\n' "$build_cache_gc_attempted"
if [[ -n $details ]]; then
  printf 'plan_details=%s\n' "$plan_details"
fi

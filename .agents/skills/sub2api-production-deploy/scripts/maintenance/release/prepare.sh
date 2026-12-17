#!/usr/bin/env bash
set -Eeuo pipefail
# Release profile allowlist: (182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286)
# $profile == 182 || $profile == 187 || $profile == 191 || $profile == 192 || $profile == 194 || $profile == 195 || $profile == 197 || $profile == 198 || $profile == 199 || $profile == 202 || $profile == 206 || $profile == 207 || $profile == 208 || $profile == 209 || $profile == 210 || $profile == 212 || $profile == 213 || $profile == 215 || $profile == 232 || $profile == 233 || $profile == 234 || $profile == 235 || $profile == 236 || $profile == 237 || $profile == 238 || $profile == 239 || $profile == 240 || $profile == 241 || $profile == 242

release_id=${RELEASE_ID:?RELEASE_ID is required}
release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
minimum_free_bytes=${MINIMUM_FREE_BYTES:-10737418240}
trust_key=${TRUST_KEY:-/opt/sub2api-release-trust/vm-gate-ed25519.pub}
[[ $minimum_free_bytes =~ ^[1-9][0-9]{0,17}$ ]]
[[ $release_id =~ ^([1-9][0-9]{2,8})-([0-9a-f]{12})-[0-9]+-[0-9a-f]{8}$ ]]
release_profile=${BASH_REMATCH[1]}
release_commit_prefix=${BASH_REMATCH[2]}
[[ $release_dir == "/opt/sub2api/releases/$release_id" ]]
[[ -d $release_dir && ! -L $release_dir ]]

# Keep import behind a conservative reservation; candidate.tar.gz is restored
# to the release directory by the claim trap if the capacity check fails.
load_candidate_with_capacity_guard() {
  local archive=${1:?candidate archive is required}
  local minimum=${2:?minimum free bytes are required}
  local docker_root candidate_import_bytes free_bytes required_free_bytes
  [[ $minimum =~ ^[1-9][0-9]{0,17}$ ]]
  docker_root=$(docker info --format '{{.DockerRootDir}}')
  [[ -n $docker_root && $docker_root == /* ]]
  free_bytes=$(df -PB1 "$docker_root" | awk 'NR==2 {print $4}')
  candidate_import_bytes=$(gzip -dc "$archive" | wc -c | tr -d '[:space:]')
  [[ $free_bytes =~ ^[0-9]{1,18}$ && $candidate_import_bytes =~ ^[0-9]{1,18}$ ]]
  required_free_bytes=$((candidate_import_bytes + minimum))
  if (( free_bytes < required_free_bytes )); then
    printf 'candidate import capacity is insufficient; archive retained for retry\n' >&2
    false
  fi
  gzip -dc "$archive" | docker load >/dev/null
}

exec 9>/run/lock/sub2api-production-release.lock
flock -n 9
claim_path=/opt/sub2api/releases/.active-release
[[ ! -e $claim_path && ! -L $claim_path ]]
active_claim=$(mktemp -d /opt/sub2api/releases/.prepare.XXXXXXXX)
preserve_candidate_archive=false
cleanup_claim() {
  local status=$?
  trap - ERR INT TERM
  if [[ $preserve_candidate_archive == true && -f $active_claim/candidate.tar.gz ]]; then
    if [[ -e $release_dir/candidate.tar.gz || -L $release_dir/candidate.tar.gz ]]; then
      return 1
    fi
    mv -Tn -- "$active_claim/candidate.tar.gz" "$release_dir/candidate.tar.gz" || return 1
    [[ ! -e $active_claim/candidate.tar.gz && -f $release_dir/candidate.tar.gz && ! -L $release_dir/candidate.tar.gz ]] || return 1
  fi
  rm -rf "$active_claim"
  return "$status"
}
trap cleanup_claim ERR INT TERM
printf 'release_id=%s\n' "$release_id" > "$active_claim/release_id"
chmod 400 "$active_claim/release_id"
[[ -f $trust_key && ! -L $trust_key ]]
[[ -f $release_dir/gate.json && ! -L $release_dir/gate.json ]]
[[ -f $release_dir/gate.sig && ! -L $release_dir/gate.sig ]]
[[ -f $release_dir/candidate.tar.gz && ! -L $release_dir/candidate.tar.gz ]]
_required_1=$(stat -c '%h' "$release_dir/candidate.tar.gz")
[[ ${_required_1} == 1 ]]
[[ -f $release_dir/ASSET_SHA256SUMS ]]
(cd "$release_dir" && sha256sum -c ASSET_SHA256SUMS >/dev/null)
install -m 400 "$release_dir/gate.json" "$active_claim/gate.json"
install -m 400 "$release_dir/gate.sig" "$active_claim/gate.sig"
install -d -m 700 "$active_claim/assets"
for path in "$release_dir"/assets/*; do
  [[ -f $path && ! -L $path ]]
  _required_arg_1=$(basename -- "$path")
  install -m 500 "$path" "$active_claim/assets/${_required_arg_1}"
done
openssl pkeyutl -verify -pubin -inkey "$trust_key" -rawin \
  -in "$active_claim/gate.json" -sigfile "$active_claim/gate.sig" >/dev/null
gate="$active_claim/gate.json"
_required_2=$(jq -er '.manifest.release_id' "$gate")
[[ ${_required_2} == "$release_id" ]]
profile=$(jq -er '.manifest.profile' "$gate")
[[ $profile == "$release_profile" ]]
_required_3=$(jq -er '.manifest.origin' "$gate")
[[ ${_required_3} == https://github.com/baiyucraft/sub2api.git ]]
_required_4=$(jq -er '.manifest.vm_identity' "$gate")
[[ ${_required_4} == sub2api-dev ]]
# Match the signed Gate policy used by release/gate.py. Fast validates an
# isolated development fixture; only specialized/full prove production restore.
# Compare JSON booleans directly: jq -r would also accept the string "true".
jq -e '
  .evidence.integration_verified == true and
  (if .manifest.schema == 1 and (has("gate_version") | not) then
    .evidence.vm_restore_verified == true
  elif .manifest.schema == 2 and .gate_version == 2 and
       .profile_id == (.manifest.profile | tonumber) then
    (if (.manifest | has("recovery_gate")) then
      .manifest.recovery_gate.mode
    else "specialized" end) as $mode |
    if $mode == "fast" then
      .evidence.vm_restore_verified == false and
      .evidence.release_policy.restore_points_verified == false
    elif $mode == "specialized" or $mode == "full" then
      .evidence.vm_restore_verified == true and
      .evidence.release_policy.restore_points_verified == true
    else false end
  else false end)
' "$gate" >/dev/null
_required_8=$(jq -er '.manifest.expires_at' "$gate")
_required_7=$(date +%s)
[[ ${_required_8} -gt ${_required_7} ]]
layout_field=$(jq -er 'if (.manifest | has("release_asset_layout")) then .manifest.release_asset_layout else "__missing__" end' "$gate")
case "$layout_field" in
  __missing__)
    release_asset_layout=deploy-v1
    maintenance_asset_prefix=deploy/maintenance/release
    unit_asset_prefix=deploy/maintenance/181
    release_asset_prefix=deploy/release
    ;;
  skill-v1)
    release_asset_layout=skill-v1
    maintenance_asset_prefix=.agents/skills/sub2api-production-deploy/scripts/maintenance/release
    unit_asset_prefix=.agents/skills/sub2api-production-deploy/scripts/maintenance/181
    release_asset_prefix=.agents/skills/sub2api-production-deploy/scripts/release
    ;;
  *)
    exit 1
    ;;
esac
for path in "$active_claim"/assets/*; do
  [[ -f $path && ! -L $path ]]
  name=$(basename -- "$path")
  [[ $name =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]
  case "$name" in
    mask-backup-units.sh|restore-backup-units.sh) source="$unit_asset_prefix/$name" ;;
    backfill-activity-reward-costs.sh) source="$release_asset_prefix/$name" ;;
    *) source="$maintenance_asset_prefix/$name" ;;
  esac
  expected=$(jq -er --arg source "$source" '.manifest.release_asset_sha256[$source]' "$gate")
  _required_9=$(sha256sum "$path" | awk '{print $1}')
  [[ ${_required_9} == "$expected" ]]
done
_required_inventory_1=$(jq -r '.manifest.release_asset_sha256 | to_entries[] | [.key,.value] | @tsv' "$gate")
while IFS=$'\t' read -r source expected; do
  [[ -n $source ]] || continue
  case "$source" in
    "$unit_asset_prefix"/mask-backup-units.sh) name=mask-backup-units.sh ;;
    "$unit_asset_prefix"/restore-backup-units.sh) name=restore-backup-units.sh ;;
    "$release_asset_prefix"/backfill-activity-reward-costs.sh) name=backfill-activity-reward-costs.sh ;;
    "$maintenance_asset_prefix"/*)
      name=${source#"$maintenance_asset_prefix"/}
      [[ -n $name && $name != */* && $name =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]
      ;;
    *)
      continue
      ;;
  esac
  [[ -f $active_claim/assets/$name && ! -L $active_claim/assets/$name ]]
  _required_10=$(sha256sum "$active_claim/assets/$name" | awk '{print $1}')
  [[ ${_required_10} == "$expected" ]]
done <<<"$_required_inventory_1"
claim_files=(gate.json gate.sig candidate.tar.gz assets)
if [[ $profile == 286 ]]; then
  jq -e '.manifest | has("profile_contract_sha256") | not' "$gate" >/dev/null
else
  [[ -f $active_claim/assets/profile-contract.sh && ! -L $active_claim/assets/profile-contract.sh ]]
  source "$active_claim/assets/profile-contract.sh"
  [[ -f $release_dir/profile-contract.json && ! -L $release_dir/profile-contract.json ]]
  install -m 400 "$release_dir/profile-contract.json" "$active_claim/profile-contract.json"
  validate_release_profile_contract "$gate" "$active_claim/profile-contract.json" "$profile"
  claim_files+=(profile-contract.json)
fi
candidate_image_id=$(jq -er '.evidence.candidate_image_id' "$gate")
candidate_sha=$(jq -er '.evidence.candidate_archive_sha256' "$gate")
commit=$(jq -er '.manifest.commit_sha' "$gate")
version=$(jq -er '.manifest.version' "$gate")
candidate_tag="sub2api:baiyu-$version-$commit"
[[ $candidate_image_id =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $candidate_sha =~ ^[0-9a-f]{64}$ ]]
[[ $commit =~ ^[0-9a-f]{40}$ && $commit == "$release_commit_prefix"* ]]
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+-baiyu$ ]]
if jq -e '.manifest | has("online_migration")' "$gate" >/dev/null; then
  source "$active_claim/assets/rollback-input.sh"
  slot_owner=$(sed -n 's/^release_id=//p' /opt/sub2api/active-app)
  [[ $slot_owner =~ ^[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
  bg_restart_target "/opt/sub2api/releases/$slot_owner/restart-input" "$release_id"
fi
[[ ! -e $release_dir/.prepared && ! -L $release_dir/.prepared ]]
[[ ! -e $release_dir/.consumed && ! -L $release_dir/.consumed ]]
[[ ! -e $release_dir/.recovered && ! -L $release_dir/.recovered ]]
mv -Tn -- "$active_claim" "$claim_path"
[[ ! -e $active_claim && -d $claim_path && ! -L $claim_path ]]
active_claim=$claim_path
chmod 400 "$release_dir/candidate.tar.gz"
mv -T -- "$release_dir/candidate.tar.gz" "$active_claim/candidate.tar.gz"
preserve_candidate_archive=true
(cd "$active_claim" && find "${claim_files[@]}" -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > CLAIM_SHA256SUMS && sha256sum -c CLAIM_SHA256SUMS >/dev/null)
chmod 400 "$active_claim/CLAIM_SHA256SUMS"
_required_11=$(sha256sum "$active_claim/candidate.tar.gz" | awk '{print $1}')
[[ ${_required_11} == "$candidate_sha" ]]
gzip -t "$active_claim/candidate.tar.gz"
load_candidate_with_capacity_guard "$active_claim/candidate.tar.gz" "$minimum_free_bytes"
preserve_candidate_archive=false
_required_12=$(docker image inspect -f '{{.Id}}' "$candidate_image_id")
[[ ${_required_12} == "$candidate_image_id" ]]
docker tag "$candidate_image_id" "$candidate_tag"
_required_13=$(docker image inspect -f '{{.Id}}' "$candidate_tag")
[[ ${_required_13} == "$candidate_image_id" ]]
marker="$release_dir/.prepared"
[[ ! -e $marker ]]
[[ ! -e $release_dir/.consumed && ! -e $release_dir/.recovered ]]
printf 'release_id=%s\ncandidate_image_id=%s\n' "$release_id" "$candidate_image_id" > "$marker.tmp"
mv -T -- "$marker.tmp" "$marker"
chmod 400 "$marker"
trap - ERR INT TERM
printf 'prepared=true\n'
printf 'candidate_image_id=%s\n' "$candidate_image_id"
printf 'candidate_archive_sha256=%s\n' "$candidate_sha"
_required_arg_2=$(sha256sum "$trust_key" | awk '{print $1}')
printf 'trust_key_sha256=%s\n' "${_required_arg_2}"

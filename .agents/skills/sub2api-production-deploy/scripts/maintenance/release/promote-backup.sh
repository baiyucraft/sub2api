#!/usr/bin/env bash
set -Eeuo pipefail

backup_root=${BACKUP_ROOT:-/srv/sub2api-backups}
release_id=${RELEASE_ID:?RELEASE_ID is required}
transport_name=${TRANSPORT_ARTIFACT_NAME:?TRANSPORT_ARTIFACT_NAME is required}
artifact_sha=${ARTIFACT_SHA256:?ARTIFACT_SHA256 is required}
minimum_free_bytes=${MINIMUM_FREE_BYTES:-5368709120}
next_daily_bytes=${NEXT_DAILY_BYTES:-0}
[[ $minimum_free_bytes =~ ^[1-9][0-9]{0,17}$ ]]
[[ $next_daily_bytes =~ ^(0|[1-9][0-9]{0,17})$ ]]
[[ $release_id =~ ^([1-9][0-9]{0,8})-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
if (( ${release_id%%-*} <= 286 )); then
  [[ $release_id =~ ^(182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286)-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ ]]
fi
[[ $transport_name =~ ^sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age$ ]]
[[ $artifact_sha =~ ^[0-9a-f]{64}$ ]]
if [[ ${RELEASE_TRANSPORT_V2+x} || ${ARTIFACT_SIZE+x} ]]; then
  # A V2 upload is never looked up under daily, even when a legacy name matches.
  [[ ${RELEASE_TRANSPORT_V2:-} == 1 && ${ARTIFACT_SIZE:-} =~ ^[1-9][0-9]{0,17}$ ]]
  [[ ${MINIMUM_FREE_BYTES:-} == 1073741824 && ${NEXT_DAILY_BYTES:-} =~ ^[1-9][0-9]{0,17}$ ]]
  [[ $backup_root == /srv/sub2api-backups && $EUID == 0 ]]
  helper=/usr/local/libexec/sub2api-release-transport-capacity-v1
  helper_sha256=aec8e27d2f739f17dfb53011fb1c276f2eb1448da004bd01f31f848a4b164773
  [[ -f $helper && ! -L $helper && $(realpath -e -- "$helper") == "$helper" ]]
  [[ $(stat -c '%u:%g:%a:%h' -- "$helper") == 0:0:755:1 ]]
  for dir in /usr /usr/local /usr/local/libexec; do
    [[ $(stat -c '%u' -- "$dir") == 0 ]]
    permissions=$(stat -c '%a' -- "$dir")
    (( (8#$permissions & 022) == 0 ))
  done
  printf '%s  %s\n' "$helper_sha256" "$helper" | sha256sum -c --status -
  exec "$helper" --promote "$release_id" "$transport_name" "$artifact_sha" "$ARTIFACT_SIZE" \
    "$minimum_free_bytes" "$next_daily_bytes" </dev/null
fi
[[ -d $backup_root && ! -L $backup_root ]]
_required_1=$(realpath -e -- "$backup_root")
[[ ${_required_1} == "$backup_root" ]]
lock_file="$backup_root/.release-promotion.lock"
[[ ! -L $lock_file ]]
exec 9>"$lock_file"
[[ -f $lock_file && ! -L $lock_file ]]
flock -n 9
# Legacy replay must never bypass a pending release-v2 claim.
[[ ! -e "$backup_root/releases/.upload-$release_id" && ! -L "$backup_root/releases/.upload-$release_id" ]]
source_inventory=$(find "$backup_root" -path "$backup_root/releases" -prune -o -type f -name "$transport_name" -print)
sources=()
if [[ -n $source_inventory ]]; then mapfile -t sources <<<"$source_inventory"; fi
[[ ${#sources[@]} == 1 ]]
source_artifact=${sources[0]}
source_checksum="$source_artifact.sha256"
[[ -f $source_checksum && ! -L $source_checksum ]]
grep -Eq "^${artifact_sha}[[:space:]]+\*?${transport_name}$" "$source_checksum"
_required_2=$(sha256sum "$source_artifact" | awk '{print $1}')
[[ ${_required_2} == "$artifact_sha" ]]
read_free_bytes() {
  local observed
  observed=$(df -PB1 "$1" | awk 'NR==2{print $4}') || return $?
  [[ $observed =~ ^(0|[1-9][0-9]{0,17})$ ]] || return 1
  printf '%s\n' "$observed"
}
profile=${release_id%%-*}
release_root="$backup_root/releases/$profile"
for dir in "$backup_root/releases" "$release_root"; do
  if [[ -e $dir || -L $dir ]]; then
    [[ -d $dir && ! -L $dir ]]
  else
    install -d -m 700 "$dir"
  fi
  _required_3=$(realpath -e -- "$dir")
  [[ ${_required_3} == "$dir" ]]
done
release_device=$(stat -Lc %d -- "$release_root")
if (( next_daily_bytes > 0 )); then
  daily="$backup_root/daily"
  [[ -d $daily && ! -L $daily && $source_artifact == "$daily/$transport_name" ]]
  daily_device=$(stat -Lc %d -- "$daily")
  daily_minimum=$((minimum_free_bytes + next_daily_bytes))
  if [[ $daily_device == "$release_device" ]]; then
    minimum_free_bytes=$daily_minimum
  fi
fi
check_space() {
  local current_device daily_free
  current_device=$(stat -Lc %d -- "$release_root")
  [[ $current_device == "$release_device" ]]
  free_bytes=$(read_free_bytes "$release_root")
  (( free_bytes >= minimum_free_bytes ))
  if (( next_daily_bytes > 0 )); then
    current_device=$(stat -Lc %d -- "$daily")
    [[ $current_device == "$daily_device" ]]
    if [[ $daily_device != "$release_device" ]]; then
      daily_free=$(read_free_bytes "$daily")
      (( daily_free >= daily_minimum ))
    fi
  fi
}
check_space
target="$release_root/$release_id"
staging="$release_root/.$release_id.staging.$$"

verify_bundle() {
  local bundle=$1 expected_manifest expected_bundle_checksum entry_count
  [[ -d $bundle && ! -L $bundle ]] || return 1
  _required_4=$(realpath -e -- "$bundle") || return 1
  [[ ${_required_4} == "$bundle" ]] || return 1
  entry_count=$(find "$bundle" -mindepth 1 -maxdepth 1 -print | wc -l) || return 1
  [[ $entry_count == 4 ]] || return 1
  for name in artifact.tar.age artifact.tar.age.sha256 manifest bundle.sha256; do
    [[ -f $bundle/$name && ! -L $bundle/$name ]] || return 1
    _required_5=$(stat -c '%h' "$bundle/$name") || return 1
    [[ ${_required_5} == 1 ]] || return 1
  done
  expected_manifest=$(printf 'release_id=%s\ntransport_artifact=%s\nsha256=%s' \
    "$release_id" "$transport_name" "$artifact_sha") || return 1
  [[ $(<"$bundle/manifest") == "$expected_manifest" ]] || return 1
  [[ $(<"$bundle/artifact.tar.age.sha256") == "$artifact_sha  artifact.tar.age" ]] || return 1
  expected_bundle_checksum=$(cd "$bundle" && sha256sum artifact.tar.age artifact.tar.age.sha256 manifest) || return 1
  [[ $(<"$bundle/bundle.sha256") == "$expected_bundle_checksum" ]] || return 1
  (cd "$bundle" && sha256sum -c bundle.sha256 >/dev/null) || return 1
  _required_6=$(sha256sum "$bundle/artifact.tar.age" | awk '{print $1}') || return 1
  [[ ${_required_6} == "$artifact_sha" ]] || return 1
}

if [[ -d $target && ! -L $target ]]; then
  verify_bundle "$target"
  check_space
  printf 'backup_promotion=verified\n'
  printf 'release_artifact=%s\n' "$release_id"
  printf 'release_sha256=%s\n' "$artifact_sha"
  printf 'release_free_bytes=%s\n' "$free_bytes"
  exit 0
fi
[[ ! -e $target && ! -L $target && ! -e $staging && ! -L $staging ]]
artifact_size=$(stat -c '%s' "$source_artifact")
[[ $artifact_size =~ ^[1-9][0-9]{0,17}$ ]]
# The transport file remains present while its release copy is installed.
(( free_bytes >= minimum_free_bytes + artifact_size ))
install -d -m 700 "$staging"
cleanup() { rm -rf "$staging"; }
trap cleanup EXIT
install -m 600 "$source_artifact" "$staging/artifact.tar.age"
printf '%s  artifact.tar.age\n' "$artifact_sha" > "$staging/artifact.tar.age.sha256"
printf 'release_id=%s\ntransport_artifact=%s\nsha256=%s\n' "$release_id" "$transport_name" "$artifact_sha" > "$staging/manifest"
(cd "$staging" && sha256sum artifact.tar.age artifact.tar.age.sha256 manifest > bundle.sha256)
verify_bundle "$staging"
check_space
mv -T -- "$staging" "$target"
trap - EXIT
printf 'backup_promotion=verified\n'
printf 'release_artifact=%s\n' "$release_id"
printf 'release_sha256=%s\n' "$artifact_sha"
printf 'release_free_bytes=%s\n' "$free_bytes"

#!/usr/bin/env bash

bg_restart_script() {
  cat <<'SH'
set -eu
root=/run/sub2api-rollback
test "$(cat "$root/instance")" = "$SUB2API_INSTANCE_ID"
if [ -e "$root/active" ]; then
  {
    read -r instance
    read -r SUB2API_OLD_IMAGE_ID
    read -r SUB2API_CANDIDATE_IMAGE_ID
    read -r SUB2API_RELEASE_ID
  } < "$root/active/identity"
  test "$instance" = "$SUB2API_INSTANCE_ID"
  test "$SUB2API_OLD_IMAGE_ID" = "$(cat "$root/image")"
  export SUB2API_OLD_IMAGE_ID SUB2API_CANDIDATE_IMAGE_ID SUB2API_RELEASE_ID
  export SUB2API_ROLLBACK_GATE="$root/active/gate.json" SUB2API_MIGRATION_MODE=verify-only
fi
if [ "${1:-}" = --check ]; then
  test -n "${SUB2API_ROLLBACK_GATE:-}"
  printf '%s\n' "$SUB2API_INSTANCE_ID" "$SUB2API_OLD_IMAGE_ID" "$SUB2API_CANDIDATE_IMAGE_ID" "$SUB2API_RELEASE_ID"
  cd "$root/active"
  sha256sum gate.json gate.sig gate.pub
  exit 0
fi
exec /app/sub2api
SH
}

bg_restart_files() {
  local directory=$1 instance=$2 image=$3 file
  [[ -d $directory && ! -L $directory && $(realpath -e "$directory") == "$directory" &&
     $(stat -c '%u:%a' "$directory") == "$(id -u):755" ]] || return 1
  for file in start.sh instance image; do
    [[ -f $directory/$file && ! -L $directory/$file && $(stat -c '%u:%a:%h' "$directory/$file") == "$(id -u):444:1" ]] || return 1
  done
  bg_restart_script | cmp -s - "$directory/start.sh" && printf '%s\n' "$instance" | cmp -s - "$directory/instance" &&
    printf '%s\n' "$image" | cmp -s - "$directory/image"
}

bg_prepare_restart_dir() {
  local directory=$1 instance=$2 image=$3 temporary
  [[ $instance =~ ^[A-Za-z0-9_.-]{1,128}$ && $image =~ ^sha256:[a-f0-9]{64}$ && ! -L $directory ]] || return 1
  if [[ ! -e $directory ]]; then
    temporary=$(mktemp -d "$directory.XXXXXX") || return 1
    bg_restart_script > "$temporary/start.sh" || return 1
    printf '%s\n' "$instance" > "$temporary/instance" || return 1
    printf '%s\n' "$image" > "$temporary/image" || return 1
    chmod 444 "$temporary"/* && chmod 755 "$temporary" && sync -f "$temporary" &&
      mv -T -- "$temporary" "$directory" && sync -f "$directory" || return 1
  fi
  bg_restart_files "$directory" "$instance" "$image"
}

bg_immutable_receipt() {
  local path=$1 action=$2 temporary
  shift 2
  [[ ! -L $path ]] || return 1
  if [[ $action == publish && ! -e $path ]]; then
    temporary=$(mktemp "$path.XXXXXX") || return 1
    printf '%s\n' "$@" > "$temporary" && chmod 444 "$temporary" && sync -f "$temporary" &&
      mv -Tn -- "$temporary" "$path" && [[ ! -e $temporary ]] && sync -f "$path" || return 1
  fi
  [[ -f $path && $(stat -c '%u:%a:%h' "$path") == "$(id -u):444:1" ]] || return 1
  printf '%s\n' "$@" | cmp -s - "$path"
}

bg_restart_target() {
  local directory=$1 identifier=$2
  [[ ! -L $directory/successor ]] || return 1
  if [[ -e $directory/successor ]]; then
    [[ -n $identifier && -f $directory/successor && $(sed -n '2p' "$directory/successor") == "$identifier" ]] || return 1
  fi
}

bg_gate_sha256() {
  local line
  line=$(sha256sum -b < "$1") || return 1
  [[ $line =~ ^[0-9a-f]{64}" *-"$ ]] || return 1
  printf '%s\n' "${line%% *}"
}

bg_authorize_successor() {
  local directory=$1 instance=$2 old=$3 candidate=$4 previous=$5 successor=$6 digest=$7 count=$8
  local input="$directory/active" timestamp actual
  [[ $previous =~ ^([1-9][0-9]{2,8}-[0-9a-f]{12})-[0-9]+-[0-9a-f]{8}$ && $successor == "${BASH_REMATCH[1]}-"* &&
     $successor =~ ^[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ && $previous != "$successor" &&
     $digest =~ ^[0-9a-f]{64}$ && $count =~ ^[1-9][0-9]{0,8}$ && ! -L $directory/successor ]] || return 1
  actual=$(bg_gate_sha256 "$input/gate.json") || return 1
  [[ $actual == "$digest" ]] || return 1
  bg_restart_binding "$directory" "$instance" "$old" "$candidate" "$previous" "$input" || return 1
  timestamp=$(date +%s) || return 1
  jq -e --argjson now "$timestamp" --argjson count "$count" '
    (.manifest.expires_at | type == "number" and . <= $now) and
    (.manifest.online_migration.steps | length) >= $count and
    (.evidence.online_migration.completed_prefix // [] | length) <= $count' "$input/gate.json" >/dev/null || return 1
  if [[ -e $directory/active/progress ]]; then
    local prior
    prior=$(<"$directory/active/progress") || return 1
    [[ $prior =~ ^[1-9][0-9]{0,8}$ ]] && (( prior <= count )) || return 1
  fi
  bg_immutable_receipt "$directory/successor" publish "$previous" "$successor" "$digest" "$count" "$instance" "$old" "$candidate" || return 1
  bg_advance_restart "$directory" "$count"
}

bg_restart_binding() {
  local directory=$1 instance=$2 old=$3 candidate=$4 identifier=$5 input=$6 file
  bg_restart_files "$directory" "$instance" "$old" || return 1
  [[ -d $directory/active && ! -L $directory/active && $(stat -c '%u:%a' "$directory/active") == "$(id -u):755" ]] || return 1
  for file in identity gate.json gate.sig gate.pub; do
    [[ -f $directory/active/$file && ! -L $directory/active/$file &&
       $(stat -c '%u:%a:%h' "$directory/active/$file") == "$(id -u):444:1" ]] || return 1
  done
  cmp -s "$input/gate.pub" "$directory/active/gate.pub" || return 1
  openssl pkeyutl -verify -pubin -inkey "$input/gate.pub" -rawin -in "$directory/active/gate.json" -sigfile "$directory/active/gate.sig" >/dev/null 2>&1 || return 1
  openssl pkeyutl -verify -pubin -inkey "$input/gate.pub" -rawin -in "$input/gate.json" -sigfile "$input/gate.sig" >/dev/null 2>&1 || return 1
  local previous lower digest next_digest
  previous=$(jq -er '.manifest.release_id' "$directory/active/gate.json") || return 1
  jq -es --arg id "$identifier" --arg old "$old" --arg new "$candidate" 'length == 2 and .[1].manifest.release_id == $id and all(.[];
    .manifest.production_current_image_id == $old and
    .evidence.production_current_image_id == $old and .evidence.candidate_image_id == $new and
    .manifest.deployment_mode == "blue-green" and (.manifest.online_migration.steps | type == "array") and
    (.evidence.online_migration | (has("completed_prefix") | not) or (.completed_prefix | type == "array" and length > 0)) and
    ((.evidence.online_migration.completed_prefix // []) + .evidence.migration_evidence.pending ==
      (.manifest.online_migration.steps | map({filename,checksum})))) and
    (.[0].manifest | [.profile,.commit_sha,.catalog_sha256,.checksum_policy_sha256,.online_migration]) ==
    (.[1].manifest | [.profile,.commit_sha,.catalog_sha256,.checksum_policy_sha256,.online_migration]) and
    (.[0].evidence.online_migration.completed_prefix // [] | length) <= (.[1].evidence.online_migration.completed_prefix // [] | length)' \
    "$directory/active/gate.json" "$input/gate.json" >/dev/null || return 1
  printf '%s\n' "$instance" "$old" "$candidate" "$previous" | cmp -s - "$directory/active/identity" || return 1
  if [[ $previous == "$identifier" ]]; then
    cmp -s "$directory/active/gate.json" "$input/gate.json" && cmp -s "$directory/active/gate.sig" "$input/gate.sig" || return 1
  else
    lower=$(jq -er '.evidence.online_migration.completed_prefix | arrays | length | select(. > 0)' "$input/gate.json") || return 1
    digest=$(bg_gate_sha256 "$directory/active/gate.json") || return 1
    next_digest=$(bg_gate_sha256 "$input/gate.json") || return 1
    bg_immutable_receipt "$directory/successor" check "$previous" "$identifier" "$digest" "$lower" "$instance" "$old" "$candidate" || return 1
    [[ ! -L $directory/active/progress && -f $directory/active/progress ]] || return 1
    local progress
    progress=$(<"$directory/active/progress") || return 1
    [[ $progress =~ ^[1-9][0-9]{0,8}$ ]] && (( progress >= lower )) || return 1
    jq -es '.[0].manifest.expires_at <= .[1].manifest.created_at and .[1].manifest.created_at < .[1].manifest.expires_at' \
      "$directory/active/gate.json" "$input/gate.json" >/dev/null || return 1
    bg_immutable_receipt "$directory/accepted" "${7:-check}" "$identifier" "$next_digest" || return 1
  fi
}

bg_arm_restart() {
  local directory=$1 instance=$2 old=$3 candidate=$4 identifier=$5 input=$6 temporary
  bg_restart_files "$directory" "$instance" "$old" || return 1
  [[ $old != "$candidate" && $candidate =~ ^sha256:[0-9a-f]{64}$ && $identifier =~ ^[a-zA-Z0-9_.-]{1,128}$ && ! -L $directory/active ]] || return 1
  openssl pkeyutl -verify -pubin -inkey "$input/gate.pub" -rawin -in "$input/gate.json" -sigfile "$input/gate.sig" >/dev/null 2>&1 || return 1
  jq -e --arg id "$identifier" --arg old "$old" --arg new "$candidate" --argjson now "$(date +%s)" '.manifest.release_id == $id and
    (.manifest.expires_at | type == "number" and . > $now) and
    .manifest.production_current_image_id == $old and .evidence.production_current_image_id == $old and
    .evidence.candidate_image_id == $new and .manifest.deployment_mode == "blue-green"' "$input/gate.json" >/dev/null || return 1
  if [[ ! -e $directory/active ]]; then
    temporary=$(mktemp -d "$directory/.input.XXXXXX") || return 1
    install -m 444 "$input/gate.json" "$input/gate.sig" "$input/gate.pub" "$temporary/" || return 1
    printf '%s\n' "$instance" "$old" "$candidate" "$identifier" > "$temporary/identity" || return 1
    chmod 444 "$temporary/identity" && chmod 755 "$temporary" && sync -f "$temporary" &&
      mv -T -- "$temporary" "$directory/active" && sync -f "$directory" || return 1
  fi
  bg_restart_target "$directory" "$identifier" || return 1
  bg_restart_binding "$@" publish || return 1
  local lower
  lower=$(jq -er '.evidence.online_migration.completed_prefix // [] | length' "$input/gate.json") || return 1
  if (( lower > 0 )); then bg_advance_restart "$directory" "$lower"; fi
}

bg_advance_restart() {
  local directory=$1 count=$2 temporary prior=0
  [[ $count =~ ^[1-9][0-9]*$ && ! -L $directory/active/progress ]] || return 1
  if [[ -e $directory/active/progress ]]; then
    [[ -f $directory/active/progress && $(stat -c '%u:%a:%h' "$directory/active/progress") == "$(id -u):444:1" ]] || return 1
    prior=$(<"$directory/active/progress") || return 1
    [[ $prior =~ ^[1-9][0-9]*$ ]] && printf '%s\n' "$prior" | cmp -s - "$directory/active/progress" || return 1
  fi
  jq -e --argjson prior "$prior" --argjson count "$count" '(.manifest.online_migration.steps | length) >= ([$prior,$count] | max)' "$directory/active/gate.json" >/dev/null || return 1
  if (( prior < count )); then
    temporary=$(mktemp "$directory/active/.progress.XXXXXX") || return 1
    printf '%s\n' "$count" > "$temporary" && chmod 444 "$temporary" && sync -f "$temporary" &&
      mv -T -- "$temporary" "$directory/active/progress" && sync -f "$directory" || return 1
    printf '%s\n' "$count" | cmp -s - "$directory/active/progress" || return 1
  fi
}

bg_confirm_restart() {
  [[ $(jq -er '.manifest.online_migration.steps | length' "$1/active/gate.json") == "$2" ]] || return 1
  bg_advance_restart "$@"
}

bg_restart_mount() {
  local container=$1 directory=$2 instance=$3 old=$4 status=${5:-running}
  bg_restart_files "$directory" "$instance" "$old" || return 1
  [[ $status == running || $status == exited ]] || return 1
  docker inspect "$container" | jq -e --arg root "$directory" --arg image "$old" --arg instance "$instance" --arg status "$status" '.[0] |
    .Config.Entrypoint == ["/app/docker-entrypoint.sh"] and
    .Image == $image and .State.Status == $status and .State.Running == ($status == "running") and .Config.Cmd == ["/bin/sh","/run/sub2api-rollback/start.sh"] and
    ([.Config.Env[] | select(startswith("SUB2API_INSTANCE_ID="))] == ["SUB2API_INSTANCE_ID=" + $instance]) and
    ([.Mounts[] | select(.Destination == "/run/sub2api-rollback" or (.Destination | startswith("/run/sub2api-rollback/")))] |
      length == 1 and .[0].Source == $root and .[0].Destination == "/run/sub2api-rollback" and .[0].RW == false)' >/dev/null || return 1
  [[ $status == exited ]] || timeout 10 docker exec -u sub2api "$container" cat /run/sub2api-rollback/start.sh | cmp -s - "$directory/start.sh"
}

bg_check_restart() {
  local container=$1 directory=$2 actual expected
  shift
  bg_restart_binding "$@" || return 1
  bg_restart_mount "$container" "$1" "$2" "$3" || return 1
  actual=$(timeout 10 docker exec -u sub2api "$container" /bin/sh /run/sub2api-rollback/start.sh --check) || return 1
  expected=$(cd "$directory/active" && cat identity && sha256sum gate.json gate.sig gate.pub) || return 1
  [[ $actual == "$expected" ]] || return 1
  if [[ -e $directory/active/progress || -L $directory/active/progress ]]; then
    [[ -f $directory/active/progress && ! -L $directory/active/progress && $(stat -c '%u:%a:%h' "$directory/active/progress") == "$(id -u):444:1" ]] || return 1
    timeout 10 docker exec -u sub2api "$container" cat /run/sub2api-rollback/active/progress | cmp -s - "$directory/active/progress" || return 1
  fi
}

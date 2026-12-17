#!/usr/bin/env bash

bg_downtime_slot() {
  local container=$1 instance=$2 prefix=${3:-sub2api}
  [[ $prefix =~ ^[A-Za-z0-9_.-]+$ ]] || return 1
  if [[ $container == "$prefix" ]]; then
    [[ -z $instance || $instance =~ ^[A-Za-z0-9_.-]+-active$ ]]
  else
    [[ $instance =~ ^([1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8})-candidate$ && $container == "$prefix-candidate-${instance%-candidate}" ]]
  fi
}

bg_assert_slot_runtime() {
  local container=$1 instance=$2 identifier=$3 image=$4 status=$5
  bg_downtime_slot "$container" "$instance" "${6:-sub2api}" || return 1
  [[ $identifier =~ ^[0-9a-f]{64}$ && $image =~ ^sha256:[0-9a-f]{64}$ && $status =~ ^(running|exited)$ ]] || return 1
  timeout 5 docker inspect "$container" | jq -e --arg id "$identifier" --arg image "$image" --arg status "$status" --arg instance "$instance" '.[0] |
    .Id == $id and .Image == $image and .State.Status == $status and
    ([.Config.Env[] | select(startswith("SUB2API_INSTANCE_ID="))] == (if $instance == "" then [] else ["SUB2API_INSTANCE_ID=" + $instance] end))' >/dev/null
}

bg_data_dir() {
  local directory
  directory=$(timeout 5 docker inspect "$1" | jq -er '.[0] | select(
    [.Config.Env[] | select(startswith("SUB2API_BACKGROUND_ACTIVATION_FILE="))] ==
      ["SUB2API_BACKGROUND_ACTIVATION_FILE=/app/data/.sub2api-active-instance"]) |
    [.Mounts[] | select(.Destination == "/app/data" or (.Destination | startswith("/app/data/")))] |
    select(length == 1 and .[0].Destination == "/app/data" and .[0].RW == true) | .[0].Source') || return 1
  [[ $directory == /* && -d $directory && ! -L $directory && $(realpath -e "$directory") == "$directory" ]] || return 1
  printf '%s\n' "$directory"
}

bg_slot_identity() {
  local container=$1 port=$2 image=$3 trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
  local identity instance identifier directory claim commit version runtime network internal=18081 marker
  identity=$(timeout 5 docker inspect "$container" | jq -er --arg image "$image" '.[0] |
    select(.Image == $image and .State.Health.Status == "healthy") |
    [.Config.Env[] | select(startswith("SUB2API_INSTANCE_ID="))] | select(length == 1) | .[0]') || return 1
  instance=${identity#*=}
  [[ $instance =~ ^(([1-9][0-9]{2,8})-([0-9a-f]{12})-[0-9]+-[0-9a-f]{8})-(active|candidate)$ ]] || return 1
  identifier=${BASH_REMATCH[1]}
  claim="/opt/sub2api/releases/$identifier/.consumed"
  [[ -d $claim && ! -L $claim && ! -L ${claim%/*} && -f $trust && ! -L $trust &&
     -f $claim/gate.json && ! -L $claim/gate.json && -f $claim/gate.sig && ! -L $claim/gate.sig ]] || return 1
  openssl pkeyutl -verify -pubin -inkey "$trust" -rawin -in "$claim/gate.json" -sigfile "$claim/gate.sig" >/dev/null 2>&1 || return 1
  grep -Fxq "release_id=$identifier" "$claim/release_id" || return 1
  commit=$(jq -er --arg id "$identifier" --arg image "$image" --arg instance "$instance" --arg container "$container" '
    select(.gate_version == 2 and .manifest.release_id == $id and .evidence.candidate_image_id == $image and
     ((.manifest.deployment_mode == "downtime" and $container == "sub2api" and $instance == ($id + "-active")) or
      (.manifest.deployment_mode == "blue-green" and $container == ("sub2api-candidate-" + $id) and $instance == ($id + "-candidate")))) |
    .manifest.commit_sha | select(test("^[0-9a-f]{40}$"))' "$claim/gate.json") || return 1
  version=$(jq -er '.manifest.version' "$claim/gate.json") || return 1
  runtime=$(timeout 6 docker exec "$container" /app/sub2api --version 2>&1) || return 1
  [[ $runtime == *"Sub2API $version (commit: $commit, built: "* && $identifier == *"-${commit:0:12}-"* ]] || return 1
  directory=$(bg_data_dir "$container") || return 1
  marker="$directory/.sub2api-active-instance"
  [[ -f $marker && ! -L $marker && $(<"$marker") == "$instance" ]] || return 1
  network=$(timeout 5 docker inspect -f '{{.HostConfig.NetworkMode}}' "$container") || return 1
  [[ -n $network && $port =~ ^1808[01]$ ]] || return 1
  if [[ $network == host ]]; then internal=$((port+1000)); fi
  timeout 6 docker exec "$container" wget -q -T 3 -O - "http://127.0.0.1:$internal/internal/release" |
    jq -es --arg id "$instance" 'length == 1 and (.[0] | .schema == 1 and .instance_id == $id and
      .ready == true and .billing_managed == true and .background_ready == true and .background_failed == false and .draining == false and
      (.boot_id | type == "string" and length > 0) and (.pending_settlements | type == "number"))' >/dev/null || return 1
  printf 'container=%s\nport=%s\nimage_id=%s\nrelease_id=%s\ninstance_id=%s\n' "$container" "$port" "$image" "$identifier" "$instance"
}

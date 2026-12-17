#!/usr/bin/env bash

bg_record() {
  local target="$state_dir/bg-$1" temporary
  shift
  [[ -d $state_dir && ! -L $state_dir && ! -L $target ]] || return 1
  temporary=$(mktemp "$target.XXXXXX") || return 1
  printf '%s\n' "$@" > "$temporary" && chmod 600 "$temporary" && sync -f "$temporary" &&
    mv -T -- "$temporary" "$target" && sync -f "$target"
}

bg_same_record() {
  local target="$state_dir/bg-$1"
  shift
  [[ -f $target && ! -L $target && $(stat -c '%u:%a' "$target") == 0:600 ]] || return 1
  printf '%s\n' "$@" | cmp -s - "$target"
}

bg_pending_matches() {
  [[ $1 == "$2" ]] && return 0
  [[ ${bg_retry:-false} == true ]] || return 1
  jq -en --argjson expected "$1" --argjson pending "$2" '
    ($expected | length) as $total | ($pending | length) as $remaining |
    $remaining <= $total and $expected[($total-$remaining):] == $pending' >/dev/null
}

bg_signed_inputs() {
  local input=$1 trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
  [[ ! -L $input && -f $trust && ! -L $trust ]] || return 1
  if [[ ! -e $input ]]; then
    local temporary
    temporary=$(mktemp -d "$input.XXXXXX") || return 1
    install -m 444 "$active_claim/gate.json" "$active_claim/gate.sig" "$temporary/" || return 1
    install -m 444 "$trust" "$temporary/gate.pub" || return 1
    mv -T -- "$temporary" "$input" || return 1
  fi
  [[ -d $input && $(stat -c '%u:%a' "$input") == 0:700 ]] || return 1
  local name
  for name in gate.json gate.sig gate.pub; do
    [[ -f $input/$name && ! -L $input/$name && $(stat -c '%u:%a:%h' "$input/$name") == 0:444:1 ]] || return 1
  done
  cmp -s "$input/gate.json" "$active_claim/gate.json" && cmp -s "$input/gate.sig" "$active_claim/gate.sig" &&
    cmp -s "$input/gate.pub" "$trust" || return 1
  openssl pkeyutl -verify -pubin -inkey "$input/gate.pub" -rawin -in "$input/gate.json" -sigfile "$input/gate.sig" >/dev/null 2>&1
}

bg_restart_proof() {
  local phase=$1 container=$2 instance=$3 owner=$4 image=$5 count directory input digest
  count=$(jq -er '.manifest.online_migration.steps | arrays | length' "$active_claim/gate.json") || return 1
  [[ $count != 0 ]] || return 0
  [[ $owner =~ ^[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ && ( $instance == "$owner-active" || $instance == "$owner-candidate" ) ]] || return 1
  directory="/opt/sub2api/releases/$owner/restart-input"
  input="$release_dir/rollback-input"
  digest=$(sha256sum "$active_claim/gate.json" | awk '{print $1}') || return 1
  local -a binding=("$directory" "$instance" "$image" "$candidate_image_id" "$release_id" "$input")
  if [[ $phase == arm ]]; then
    bg_record arm-intent "$release_id" "$instance" "$digest" || return 1
    bg_signed_inputs "$input" || return 1
    bg_restart_mount "$container" "$directory" "$instance" "$image" || return 1
    bg_arm_restart "${binding[@]}" || return 1
    bg_check_restart "$container" "${binding[@]}" || return 1
    bg_record armed "$release_id" "$instance" "$digest" || return 1
    return 0
  fi
  [[ -d $input ]] && bg_signed_inputs "$input" || return 1
  bg_same_record armed "$release_id" "$instance" "$digest" || return 1
  if [[ $phase == confirm ]]; then
    bg_confirm_restart "$directory" "$count" || return 1
    bg_record confirmed "$release_id" "$instance" "$digest" "$count" || return 1
  fi
  bg_same_record confirmed "$release_id" "$instance" "$digest" "$count" || return 1
  printf '%s\n' "$count" | cmp -s - "$directory/active/progress" || return 1
  if [[ $phase == stopped ]]; then
    bg_restart_binding "${binding[@]}"
    return $?
  fi
  bg_check_restart "$container" "${binding[@]}"
}

bg_internal() {
  local container=$1 endpoint=$2 boot=${3:-} mode port=18081
  local args=(-q -T 3 -O -)
  mode=$(timeout 5 docker inspect -f '{{.HostConfig.NetworkMode}}' "$container") || return 1
  [[ -n $mode ]] || return 1
  if [[ $mode == host ]]; then
    port=$(timeout 5 docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$container" | sed -n 's/^SERVER_PORT=//p') || return 1
    [[ $port == 18080 || $port == 18081 ]] || return 1
    port=$((port + 1000))
  fi
  case $endpoint in
    release) ;;
    drain|resume) [[ $boot =~ ^[a-zA-Z0-9_.-]{1,128}$ ]] || return 1; args+=("--post-data=$boot") ;;
    *) return 1 ;;
  esac
  timeout 5 docker exec "$container" wget "${args[@]}" "http://127.0.0.1:$port/internal/$endpoint"
}

bg_probe() {
  local sample
  sample=$(bg_internal "$1" release) || return 1
  jq -ces --arg instance "$2" --arg boot "${3:-}" '
    select(length == 1) | .[0] | select(.schema == 1 and .billing_managed == true and .instance_id == $instance and
      (.boot_id | type == "string" and test("^[a-zA-Z0-9_.-]{1,128}$")) and
      ($boot == "" or .boot_id == $boot) and
      ([.ready,.draining,.background_ready,.background_failed,.settlement_verified] | all(type == "boolean")) and
      ([.inflight_http,.inflight_sse,.inflight_ws,.pending_settlements,.pending_usage_tasks,.pending_cache_writes,
        .pending_reservations,.pending_durable,.requests_total,.errors_5xx_total,
        .rolling_requests_600s,.rolling_errors_5xx_600s,.uptime_seconds] |
        all(type == "number" and . >= 0 and . == floor and . < 9007199254740992)) and
      .pending_settlements == (.pending_usage_tasks + .pending_cache_writes + .pending_reservations + .pending_durable) and
      .errors_5xx_total <= .requests_total and .rolling_errors_5xx_600s <= .rolling_requests_600s)
  ' <<<"$sample"
}

bg_http() {
  local url=$1 instance=$2 background=$3 headers code
  shift 3
  headers=$(mktemp) || return 1
  if code=$(curl -fsS --max-time 4 -H 'Connection: close' -H 'Cache-Control: no-cache' "$@" -D "$headers" -o /dev/null -w '%{http_code}' "$url/health") &&
     [[ $code == 200 ]] && assert_http_header_equals "$headers" X-Sub2API-Instance "$instance" &&
     assert_http_header_equals "$headers" X-Sub2API-Background-Ready "$background"; then
    rm -f -- "$headers"
    return 0
  fi
  rm -f -- "$headers"
  return 1
}

bg_assets() {
  local url=$1 page asset paths result
  page=$(curl -fsS --max-time 4 --max-filesize 4194304 "$url/") || return 1
  paths=$(grep -Eo '(src|href)="/assets/[a-zA-Z0-9_./-]+\.(css|js)"' <<<"$page" | cut -d '"' -f2 | sort -u) || return 1
  [[ $paths == *.js* && -n $paths ]] || return 1
  while IFS= read -r asset; do
    [[ $asset != *..* ]] || return 1
    result=$(curl -fsS --max-time 4 -o /dev/null -w '%{http_code} %{size_download} %{content_type}' "$url$asset") || return 1
    [[ $result =~ ^200\ [1-9][0-9]*\ (application/javascript|text/javascript|text/css)(\;|$) ]] || return 1
    (( SECONDS < deadline )) || return 1
  done <<<"$paths"
}

bg_launch_intent() {
  local action=$1 digest now
  digest=$(sha256sum "$active_claim/gate.json" | awk '{print $1}') || return 1
  now=$(date +%s) || return 1
  if [[ $action == create && ! -e $state_dir/bg-launch && ! -L $state_dir/bg-launch ]]; then
    bg_launch_nonce=$(</proc/sys/kernel/random/uuid) || return 1
    bg_record launch "$release_id" "$digest" "$bg_launch_nonce" "$now" || return 1
  fi
  bg_launch_nonce=$(sed -n '3p' "$state_dir/bg-launch") || return 1
  bg_launch_time=$(sed -n '4p' "$state_dir/bg-launch") || return 1
  [[ $bg_launch_nonce =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ && $bg_launch_time =~ ^[0-9]{10}$ ]] || return 1
  bg_same_record launch "$release_id" "$digest" "$bg_launch_nonce" "$bg_launch_time" || return 1
  bg_same_record start-intent "$release_id" "$candidate_image_id" "$candidate_container" "$candidate_port" || return 1
  (( now >= bg_launch_time )) || return 1
  if [[ -e $state_dir/bg-candidate-boot || -L $state_dir/bg-candidate-boot ]]; then
    local boot
    boot=$(<"$state_dir/bg-candidate-boot") || return 1
    [[ $action == check && $boot =~ ^[a-zA-Z0-9_.-]{1,128}$ && -f $state_dir/bg-started ]] || return 1
    bg_same_record candidate-boot "$boot" || return 1
  else
    (( now - bg_launch_time < 180 )) || return 1
  fi
}

bg_attest_launch() {
  local identifier=$1 timestamps created started now
  [[ $identifier =~ ^[0-9a-f]{64}$ ]] || return 1
  bg_launch_intent check || return 1
  if [[ -e $state_dir/bg-started || -L $state_dir/bg-started ]]; then
    bg_same_record started "$release_id" "$candidate_container" "$identifier" || return 1
  fi
  timestamps=$(timeout 5 docker inspect "$candidate_container" | jq -er --arg id "$identifier" --arg nonce "$bg_launch_nonce" --arg image "$candidate_image_id" '
    select(length == 1) | .[0] | select(.Id == $id and .Image == $image and .State.Status == "running" and .RestartCount == 0 and
      .State.FinishedAt == "0001-01-01T00:00:00Z" and .Config.Labels["sub2api.launch"] == $nonce) | [.Created,.State.StartedAt] | @tsv') || return 1
  created=$(date -d "${timestamps%%$'\t'*}" +%s) || return 1
  started=$(date -d "${timestamps#*$'\t'}" +%s) || return 1
  now=$(date +%s) || return 1
  (( created >= bg_launch_time && created <= started && started <= now && started < bg_launch_time+180 )) || return 1
  bg_shared_directory "$active_container" "$candidate_container" "$active_instance_id" || return 1
  bg_restart_mount "$candidate_container" "$release_dir/restart-input" "$candidate_instance_id" "$candidate_image_id" || return 1
  [[ $(docker inspect -f '{{.Id}}' "$candidate_container") == "$identifier" ]]
}

bg_ready() {
  local container=$1 instance=$2 port=$3 image=$4 deadline=$((SECONDS+180)) streak=0 boot=${6:-} sample identity now
  if [[ -n ${5:-} && -z $boot ]]; then
    now=$(date +%s) || return 1
    (( now >= $5 && now < $5+180 )) || return 1
    deadline=$((SECONDS+180+$5-now))
  fi
  while (( SECONDS < deadline )); do
    identity=$(timeout 5 docker inspect -f '{{.Image}} {{.State.Health.Status}}' "$container") || return 1
    [[ $identity == "$image "* ]] || return 1
    if [[ $identity == "$image healthy" ]] && sample=$(bg_probe "$container" "$instance" "$boot") &&
       jq -e '.ready and (.background_ready or .background_failed or .draining | not)' <<<"$sample" >/dev/null &&
       bg_http "http://127.0.0.1:$port" "$instance" false && bg_assets "http://127.0.0.1:$port"; then
      boot=$(jq -er '.boot_id' <<<"$sample") || return 1
      streak=$((streak+1))
      if (( streak == 3 && SECONDS < deadline )); then printf '%s\n' "$boot"; return 0; fi
    else
      streak=0
    fi
    sleep 2 || return 1
  done
  return 1
}

bg_verify_backup() {
  local checksum
  checksum=$(sha256sum "$state_dir/backup-result" | awk '{print $1}') || return 1
  bg_same_record backup-verified "$release_id" "$checksum" || return 1
  source "$assets_dir/downtime.sh" || return 1
  assert_online_backup_receipt "$checksum"
}

bg_shared_directory() {
  local old candidate
  old=$(bg_data_dir "$1") || return 1
  candidate=$(bg_data_dir "$2") || return 1
  [[ $old == "$candidate" && -f $old/.sub2api-active-instance && ! -L $old/.sub2api-active-instance &&
     $(<"$old/.sub2api-active-instance") == "$3" ]]
}

bg_baseline() {
  local old sample image
  [[ $(docker inspect -f '{{.Id}}' "$active_container") == "$(<"$state_dir/old-container-id")" ]] || return 1
  old=$(bg_probe "$active_container" "$active_instance_id") || return 1
  bg_same_record eligible "$active_instance_id" "$(jq -er '.boot_id' <<<"$old")" || return 1
  image=$(docker inspect -f '{{.Image}}' "$active_container") || return 1
  [[ $image == "$(<"$state_dir/pre-image-id")" ]] || return 1
  jq -e --arg image "$image" '.manifest.production_current_image_id == $image and
    .evidence.production_current_image_id == $image' "$active_claim/gate.json" >/dev/null || return 1
  sample=$(jq -ce 'select(.ready and .background_ready and (.background_failed or .draining | not)) |
    {boot_id,rolling_requests_600s,rolling_errors_5xx_600s,uptime_seconds}' <<<"$old") || return 1
  bg_record baseline "$sample"
}

bg_bad_window() {
  jq -en --argjson baseline "$1" --argjson count "$2" --argjson errors "$3" '
    $count >= 50 and $baseline.uptime_seconds >= 600 and $baseline.rolling_requests_600s > 0 and
    (100 * $errors > 2 * $count) and
    (100 * $errors * $baseline.rolling_requests_600s >
       $count * ($baseline.rolling_requests_600s + 100 * $baseline.rolling_errors_5xx_600s))
  ' >/dev/null
}

bg_observe() {
  local boot baseline start window sample bad=0 failures=0 windows=0 previous now requests errors reason=pass
  local -a measurements=()
  boot=$(<"$state_dir/bg-candidate-boot") || return 1
  baseline=$(<"$state_dir/bg-baseline") || return 1
  previous=$(bg_probe "$candidate_container" "$candidate_instance_id" "$boot") || { previous=; failures=1; }
  bg_record observe-intent "$release_id" "$boot" || return 1
  start=$SECONDS
  window=$start
  while (( windows < 4 )); do
    sleep 2 || return 1
    if ! sample=$(bg_probe "$candidate_container" "$candidate_instance_id" "$boot") ||
       ! jq -e '.ready and (.background_failed or .background_ready or .draining | not)' <<<"$sample" >/dev/null ||
       ! bg_http "http://127.0.0.1:$candidate_port" "$candidate_instance_id" false; then
      failures=$((failures+1))
      if (( failures >= 3 )); then reason=readiness; break; fi
      continue
    fi
    failures=0
    now=$SECONDS
    if [[ -z $previous ]]; then previous=$sample; window=$now; continue; fi
    (( now-window >= 30 )) || continue
    requests=$(jq -er --argjson prev "$previous" '.requests_total - $prev.requests_total' <<<"$sample") || return 1
    errors=$(jq -er --argjson prev "$previous" '.errors_5xx_total - $prev.errors_5xx_total' <<<"$sample") || return 1
    (( requests >= errors && errors >= 0 )) || return 1
    if bg_bad_window "$baseline" "$requests" "$errors"; then bad=$((bad+1)); else
      [[ $? == 1 ]] || return 1
      bad=0
    fi
    windows=$((windows+1))
    measurements+=("window_${windows}_requests=$requests" "window_${windows}_errors=$errors" "window_${windows}_seconds=$((now-window))")
    bg_record "window-$windows" "requests=$requests" "errors=$errors" "seconds=$((now-window))" || return 1
    if (( bad >= 2 )); then reason=own_5xx; break; fi
    previous=$sample
    window=$now
  done
  bg_record observation "observation=$reason" "observation_seconds=$((SECONDS-start))" "observation_windows=$windows" \
    "candidate_boot=$boot" "candidate_port=$candidate_port" \
    "baseline_requests=$(jq -er '.rolling_requests_600s' <<<"$baseline")" "baseline_errors=$(jq -er '.rolling_errors_5xx_600s' <<<"$baseline")" \
    "baseline_uptime=$(jq -er '.uptime_seconds' <<<"$baseline")" "${measurements[@]}" || return 1
  cat "$state_dir/bg-observation"
}

bg_lock() {
  exec 8>/run/lock/sub2api-production-release.lock || return 1
  flock -n 8 || return 1
  [[ -d $active_claim && ! -L $active_claim && ! -e $release_dir/.consumed ]] || return 1
  [[ -d $state_dir && ! -L $state_dir && -f $state_dir/pre-active-app && ! -L $state_dir/pre-active-app ]] || return 1
  (cd "$state_dir" && sha256sum --status -c SHA256SUMS) || return 1
  old_container=$(sed -n 's/^container=//p' "$state_dir/pre-active-app") || return 1
  old_port=$(sed -n 's/^port=//p' "$state_dir/pre-active-app") || return 1
  old_instance_id=$(sed -n 's/^instance_id=//p' "$state_dir/pre-active-app") || return 1
  old_release_id=$(sed -n 's/^release_id=//p' "$state_dir/pre-active-app") || return 1
  old_image=$(<"$state_dir/pre-image-id") || return 1
  [[ $old_container =~ ^[a-zA-Z0-9_.-]{1,100}$ && $old_port =~ ^1808[01]$ && $old_port != "$candidate_port" &&
     $old_container != "$candidate_container" && $old_image =~ ^sha256:[0-9a-f]{64}$ && -n $old_release_id &&
     ( $old_instance_id == "$old_release_id-active" || $old_instance_id == "$old_release_id-candidate" ) &&
     $candidate_instance_id == "$release_id-candidate" && $candidate_container == "sub2api-candidate-$release_id" ]] || return 1
  old_boot=$(jq -er '.boot_id' "$state_dir/bg-baseline") || return 1
  candidate_boot=$(<"$state_dir/bg-candidate-boot") || return 1
  [[ -n $candidate_boot && -n $old_boot && $candidate_boot != "$old_boot" && $old_image != "$candidate_image_id" ]] || return 1
  bg_same_record eligible "$old_instance_id" "$old_boot" || return 1
  bg_verify_backup || return 1
  jq -e --arg old "$old_image" --arg new "$candidate_image_id" '
    .manifest.production_current_image_id == $old and .evidence.production_current_image_id == $old and
    .evidence.candidate_image_id == $new and .evidence.online_migration.rollback_read_write_verified == true' \
    "$active_claim/gate.json" >/dev/null || return 1
  bg_same_record migration-verified "$release_id" "$(jq -er '.manifest.catalog_sha256' "$active_claim/gate.json")" \
    "$(sha256sum "$active_claim/gate.json" | awk '{print $1}')" || return 1
}

bg_nginx_workers() {
  local master processes
  master=$(timeout 5 systemctl show --property=MainPID --value nginx) || return 1
  [[ $master =~ ^[1-9][0-9]*$ && $master != 1 ]] || return 1
  processes=$(LC_ALL=C timeout 5 ps -ww -p "$master" --ppid "$master" -o pid,ppid,args) || return 1
  awk -v master="$master" '
    NR==1 {if (NF!=3 || $1!="PID" || $2!="PPID" || $3!="COMMAND") exit 1; next}
    $1 !~ /^[1-9][0-9]*$/ || $2 !~ /^[1-9][0-9]*$/ || $1==$2 || seen[$1]++ || $3!="nginx:" {bad=1; exit 1}
    $1==master && $4=="master" && $5=="process" && NF>=6 {masters++; next}
    $2==master && $4=="worker" && $5=="process" {
      if (NF==5) active=active " " $1
      else if (NF==8 && $6=="is" && $7=="shutting" && $8=="down") draining++
      else {bad=1; exit 1}
      next
    }
    $2==master && NF==6 && $4=="cache" && ($5=="manager" || $5=="loader") && $6=="process" {next}
    {bad=1; exit 1}
    END {
      if (bad || masters!=1 || (!active && !draining)) exit 1
      printf "%s %d%s\n", master, draining, active
    }' <<<"$processes"
}

bg_wait_route() {
  local before=$1 instance=$2 background=$3 master old snapshot current active pid
  local deadline=$((SECONDS+30)) streak=0
  read -r master _ old <<<"$before" || return 1
  [[ -n $old ]] || return 1
  while (( SECONDS < deadline )); do
    snapshot=$(bg_nginx_workers) || return 1
    read -r current _ active <<<"$snapshot" || return 1
    [[ $current == "$master" ]] || return 1
    for pid in $old; do
      if [[ " $active " == *" $pid "* ]]; then active=; break; fi
    done
    if [[ -n $active ]] && bg_http "https://$domain" "$instance" "$background" --resolve "$domain:443:$direct_ip" --noproxy "$domain"; then
      streak=$((streak+1))
      if (( streak >= 2 && SECONDS < deadline )); then return 0; fi
    else
      streak=0
    fi
    sleep 1 || return 1
  done
  return 1
}

bg_route() {
  local direction=$1 port previous instance background slot_image slot_container slot_release temporary current identity
  case $direction in
    candidate)
      port=$candidate_port previous=$old_port instance=$candidate_instance_id background=false
      slot_image=$candidate_image_id slot_container=$candidate_container slot_release=$release_id ;;
    rollback)
      port=$old_port previous=$candidate_port instance=$old_instance_id background=true
      slot_image=$old_image slot_container=$old_container slot_release=$old_release_id ;;
    *) return 1 ;;
  esac
  [[ -f $managed_upstream && ! -L $managed_upstream && -f $active_slot_file && ! -L $active_slot_file ]] || return 1
  current=$(awk '$1=="server" {print $2}' "$managed_upstream") || return 1
  [[ $current == "127.0.0.1:$previous;" || $current == "127.0.0.1:$port;" ]] || return 1
  identity=$(docker inspect -f '{{.Image}} {{.State.Health.Status}}' "$slot_container") || return 1
  [[ $identity == "$slot_image healthy" ]] || return 1
  bg_http "http://127.0.0.1:$port" "$instance" "$background" || return 1
  if [[ -e $state_dir/bg-$direction-intent ]]; then
    bg_same_record "$direction-intent" "$release_id" "$slot_container" "$port" "$slot_image" || return 1
  else
    bg_record "$direction-intent" "$release_id" "$slot_container" "$port" "$slot_image" || return 1
  fi
  temporary=$(mktemp "$state_dir/intent.XXXXXX") || return 1
  printf 'phase=%s\nroute_port=%s\nprevious_port=%s\n' "$direction" "$port" "$previous" > "$temporary" || return 1
  touch -r "$state_dir/bg-$direction-intent" "$temporary" || return 1
  mv -T -- "$temporary" "$state_dir/route-switch-intent" || return 1
  local saved_upstream before
  saved_upstream=$(mktemp "$managed_upstream.previous.XXXXXX") || return 1
  cp -p -- "$managed_upstream" "$saved_upstream" || return 1
  temporary=$(mktemp "$managed_upstream.XXXXXX") || return 1
  printf 'upstream sub2api_release_backend {\n    server 127.0.0.1:%s;\n    keepalive 128;\n}\n' "$port" > "$temporary" || return 1
  mv -T -- "$temporary" "$managed_upstream" || return 1
  if ! nginx -t >/dev/null 2>&1 || ! before=$(bg_nginx_workers) || [[ ! $before =~ ^[0-9]+\ [0-9]+\ [0-9]+ ]]; then
    mv -T -- "$saved_upstream" "$managed_upstream" || return 1
    return 1
  fi
  bg_record "$direction-validated" "$release_id" || return 1
  rm -f -- "$saved_upstream" || return 1
  systemctl reload nginx >/dev/null 2>&1 || return 1
  bg_record "$direction-reload" "$release_id" || return 1
  bg_wait_route "$before" "$instance" "$background" || return 1
  temporary=$(mktemp "$active_slot_file.XXXXXX") || return 1
  printf 'container=%s\nport=%s\nimage_id=%s\nrelease_id=%s\ninstance_id=%s\n' \
    "$slot_container" "$port" "$slot_image" "$slot_release" "$instance" > "$temporary" || return 1
  mv -T -- "$temporary" "$active_slot_file" || return 1
  bg_record "$direction-routed" "$release_id" || return 1
  mv -T -- "$state_dir/route-switch-intent" "$state_dir/route-switched"
}

bg_connections() {
  local mode container=$1 active_container=$1 active_port
  mode=$(timeout 5 docker inspect -f '{{.HostConfig.NetworkMode}}' "$container") || return 1
  if [[ $mode == host ]]; then
    active_port=$(timeout 5 docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$container" | sed -n 's/^SERVER_PORT=//p') || return 1
    [[ $active_port =~ ^1808[01]$ ]] || return 1
  fi
  application_connection_count "$container" timeout 5
}

bg_quiescent() {
  jq -e '.draining == true and .inflight_http == 0 and .inflight_sse == 0 and .inflight_ws == 0 and
    .pending_settlements == 0 and .pending_usage_tasks == 0 and .pending_cache_writes == 0 and .pending_reservations == 0 and
    .pending_durable == 0 and .settlement_verified == true and (.settlement_receipt_sha256 | test("^[0-9a-f]{64}$"))' >/dev/null
}

bg_settlement_receipt() {
  local container=$1 instance=$2 boot=$3 sample=$4 directory path digest
  [[ $instance =~ ^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$ ]] || return 1
  directory=$(bg_data_dir "$container") || return 1
  path="$directory/.sub2api-settlements/$instance/receipt.json"
  [[ -f $path && ! -L $path && $(realpath -e "$path") == "$path" && $(stat -c '%h' "$path") == 1 ]] || return 1
  digest=$(jq -er --arg id "$instance" --arg boot "$boot" 'select(.instance_id == $id and .boot_id == $boot) |
    .settlement_receipt_sha256 | select(test("^[0-9a-f]{64}$"))' <<<"$sample") || return 1
  [[ $(sha256sum "$path" | awk '{print $1}') == "$digest" ]] || return 1
  jq -es --arg id "$instance" --arg boot "$boot" 'length == 1 and (.[0] | .schema == 1 and .instance_id == $id and
    .boot_id == $boot and .pending_durable == 0 and .jobs == {} and .accepted == .completed and
    (.accepted | type == "number" and . >= 0 and . == floor and . < 9007199254740992))' "$path" >/dev/null || return 1
  [[ $(sha256sum "$path" | awk '{print $1}') == "$digest" ]]
}

bg_receiving_live() {
  local draining=$1 original identifier boot sample
  [[ -n ${old_container:-} && -n ${candidate_container:-} && $old_container != "$candidate_container" ]] || return 1
  if [[ $draining == "$old_container" ]]; then
    bg_candidate_live false
    return
  fi
  [[ $draining == "$candidate_container" ]] || return 1
  original=$(<"$state_dir/old-container-id") || return 1
  identifier=$original
  boot=$old_boot
  if [[ -e $state_dir/bg-restart-intent ]]; then
    identifier=$(sed -n '2p' "$state_dir/bg-restarted") || return 1
    boot=$(sed -n '3p' "$state_dir/bg-restarted") || return 1
    bg_same_record restarted "$original" "$identifier" "$boot" || return 1
  fi
  [[ $identifier =~ ^[a-f0-9]{64}$ && -n $boot && $boot != "$candidate_boot" &&
     $(timeout 5 docker inspect -f '{{.Id}} {{.Image}} {{.State.Health.Status}}' "$old_container") == "$identifier $old_image healthy" ]] || return 1
  sample=$(bg_probe "$old_container" "$old_instance_id" "$boot") || return 1
  bg_shared_directory "$old_container" "$candidate_container" "$old_instance_id" || return 1
  jq -e '.ready and .background_ready and (.background_failed or .draining | not)' <<<"$sample" >/dev/null || return 1
  printf 'container=%s\nport=%s\nimage_id=%s\nrelease_id=%s\ninstance_id=%s\n' "$old_container" "$old_port" "$old_image" "$old_release_id" "$old_instance_id" | cmp -s - "$active_slot_file" || return 1
  [[ $(awk '$1=="server" {print $2}' "$managed_upstream") == "127.0.0.1:$old_port;" ]] || return 1
  bg_http "https://$domain" "$old_instance_id" true --resolve "$domain:443:$direct_ip"
}

bg_drain() {
  local container=$1 instance=$2 boot=$3 start=$SECONDS sample count workers streak=0 draining=false epoch elapsed
  [[ ! -e $state_dir/bg-drain-$instance-timeout ]] || return 1
  if [[ -e $state_dir/bg-drain-$instance-intent ]]; then
    epoch=$(sed -n '3p' "$state_dir/bg-drain-$instance-intent") || return 1
    [[ $epoch =~ ^[0-9]{10}$ ]] || return 1
    bg_same_record "drain-$instance-intent" "$release_id" "$boot" "$epoch" || return 1
    elapsed=$(( $(date +%s) - epoch ))
    (( elapsed >= 0 )) || return 1
    start=$((SECONDS-elapsed))
  else
    bg_record "drain-$instance-intent" "$release_id" "$boot" "$(date +%s)" || return 1
  fi
  while (( SECONDS-start < 3600 )); do
    bg_receiving_live "$container" || return 1
    sample=$(bg_probe "$container" "$instance" "$boot") || return 1
    count=$(bg_connections "$container") || return 1
    workers=$(nginx_draining_worker_count timeout 5) || return 1
    [[ $count =~ ^[0-9]+$ && $workers =~ ^[0-9]+$ ]] || return 1
    if [[ $draining == false && $count == 0 && $workers == 0 ]]; then
      if ! jq -e '.draining' <<<"$sample" >/dev/null; then
        bg_internal "$container" drain "$boot" >/dev/null || return 1
        sample=$(bg_probe "$container" "$instance" "$boot") || return 1
      fi
      jq -e '.draining' <<<"$sample" >/dev/null || return 1
      draining=true
    fi
    if [[ $draining == true && $count == 0 && $workers == 0 ]] && bg_quiescent <<<"$sample"; then
      bg_settlement_receipt "$container" "$instance" "$boot" "$sample" || return 1
      streak=$((streak+1))
      bg_record "settlements-$instance-$streak" "$release_id" "$boot" "$sample" || return 1
      if (( streak == 3 && SECONDS-start < 3600 )); then
        bg_record "drained-$instance" "$boot" "$((SECONDS-start))" || return 1
        return 0
      fi
    else
      streak=0
    fi
    sleep 5 || return 1
  done
  bg_record "drain-$instance-timeout" "$release_id" "$boot" || return 1
  return 1
}

bg_generation() {
  local generation expected
  generation=$(timeout 5 docker inspect -f '{{.Image}} {{.Id}} {{.State.StartedAt}} {{.RestartCount}}' "$1") || return 1
  if [[ $1 == "${old_container:-}" ]]; then
    expected=$(<"$state_dir/old-container-id") || return 1
  elif [[ $1 == "$candidate_container" ]]; then
    expected=$(sed -n '3p' "$state_dir/bg-started") || return 1
    bg_same_record started "$release_id" "$candidate_container" "$expected" || return 1
  else
    return 1
  fi
  [[ $expected =~ ^[a-f0-9]{64}$ && $generation == "$2 $expected "* &&
     ${generation#"$2 $expected "} =~ ^[0-9T:.Z+-]+\ [0-9]+$ ]] || return 1
  printf '%s\n' "$generation"
}

bg_stopped() {
  local container=$1 instance=$2 boot=$3 image=$4 generation status sample index
  generation=$(bg_generation "$container" "$image") || return 1
  bg_same_record "stop-$instance-intent" "$generation" "$boot" || return 1
  for index in 1 2 3; do
    sample=$(sed -n '3p' "$state_dir/bg-settlements-$instance-$index") || return 1
    bg_same_record "settlements-$instance-$index" "$release_id" "$boot" "$sample" || return 1
    jq -e --arg id "$instance" --arg boot "$boot" '.instance_id == $id and .boot_id == $boot' <<<"$sample" >/dev/null || return 1
    bg_quiescent <<<"$sample" || return 1
    if [[ $index == 3 ]]; then bg_settlement_receipt "$container" "$instance" "$boot" "$sample" || return 1; fi
  done
  status=$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}' "$container") || return 1
  [[ $status == 'exited 0 false' && $(bg_generation "$container" "$image") == "$generation" ]] || return 1
  bg_record "stopped-$instance" "$generation" "$boot"
}

bg_drain_result() {
  local instance=$1 boot=$2 digest
  digest=$(sed -n '3p' "$state_dir/bg-settlements-$instance-3" | jq -er '.settlement_receipt_sha256 | select(test("^[0-9a-f]{64}$"))') || return 1
  printf 'drained_instance=%s\ndrained_boot=%s\ndrain_zero_samples=3\nsettlement_receipt_sha256=%s\n' "$instance" "$boot" "$digest"
}

bg_stop() {
  local container=$1 instance=$2 boot=$3 image=$4 generation id status
  generation=$(bg_generation "$container" "$image") || return 1
  id=${generation#* }
  id=${id%% *}
  if [[ -e $state_dir/bg-stop-$instance-intent ]]; then
    bg_same_record "stop-$instance-intent" "$generation" "$boot" || return 1
    status=$(timeout 5 docker inspect -f '{{.State.Status}}' "$id") || return 1
    if [[ $status == exited ]]; then
      bg_stopped "$container" "$instance" "$boot" "$image"
      return
    fi
    [[ $status == running && ! -e $state_dir/bg-stopped-$instance ]] || return 1
  fi
  bg_drain "$container" "$instance" "$boot" || return 1
  bg_record "stop-$instance-intent" "$generation" "$boot" || return 1
  local last
  last=$(bg_probe "$container" "$instance" "$boot") || return 1
  bg_quiescent <<<"$last" || return 1
  bg_settlement_receipt "$container" "$instance" "$boot" "$last" || return 1
  [[ $(jq -er '.settlement_receipt_sha256' <<<"$last") == $(sed -n '3p' "$state_dir/bg-settlements-$instance-3" | jq -er '.settlement_receipt_sha256') ]] || return 1
  bg_receiving_live "$container" || return 1
  [[ $(bg_connections "$container") == 0 && $(nginx_draining_worker_count timeout 5) == 0 &&
     $(bg_generation "$container" "$image") == "$generation" ]] || return 1
  docker stop --time -1 "$id" >/dev/null || return 1
  bg_stopped "$container" "$instance" "$boot" "$image"
}

bg_restart_old() {
  local original=$1 directory="/opt/sub2api/releases/$old_release_id/restart-input"
  local generation status now started sample boot running timestamp
  generation=$(head -n 1 "$state_dir/bg-stop-$old_instance_id-intent") || return 1
  bg_same_record "stop-$old_instance_id-intent" "$generation" "$old_boot" || return 1
  [[ $generation == "$old_image $original "* && $(head -n 1 "$state_dir/bg-drained-$old_instance_id") == "$old_boot" ]] || return 1
  status=$(docker inspect -f '{{.State.Status}}' "$original") || return 1
  bg_assert_slot_runtime "$old_container" "$old_instance_id" "$original" "$old_image" "$status" || return 1
  bg_shared_directory "$original" "$candidate_container" "$old_instance_id" || return 1
  bg_restart_mount "$original" "$directory" "$old_instance_id" "$old_image" "$status" || return 1
  if [[ $status == exited ]]; then
    [[ ! -e $state_dir/bg-restarted && ! -L $state_dir/bg-restarted ]] || return 1
    bg_stopped "$old_container" "$old_instance_id" "$old_boot" "$old_image" || return 1
    bg_restart_proof stopped "$original" "$old_instance_id" "$old_release_id" "$old_image" || return 1
  fi
  bg_same_record "stopped-$old_instance_id" "$generation" "$old_boot" || return 1
  now=$(date +%s) || return 1
  if [[ ! -e $state_dir/bg-restart-intent ]]; then
    [[ $status == exited ]] || return 1
    bg_record restart-intent "$release_id" "$original" "$old_image" "$candidate_image_id" "$now" || return 1
  fi
  started=$(sed -n '5p' "$state_dir/bg-restart-intent") || return 1
  [[ $started =~ ^[0-9]{10}$ ]] || return 1
  bg_same_record restart-intent "$release_id" "$original" "$old_image" "$candidate_image_id" "$started" || return 1
  [[ -e $state_dir/bg-restarted ]] || (( now >= started && now-started < 180 )) || return 1
  if [[ $status == exited ]]; then
    [[ $(bg_generation "$old_container" "$old_image") == "$generation" ]] || return 1
    docker start "$original" >/dev/null || return 1
  fi
  running=$(bg_generation "$old_container" "$old_image") || return 1
  [[ $running != "$generation" ]] || return 1
  timestamp=$(awk '{print $3}' <<<"$running") || return 1
  timestamp=$(date -d "$timestamp" +%s) || return 1
  (( timestamp >= started && timestamp-started < 180 )) || return 1
  while [[ -e $state_dir/bg-restarted ]] || (( now >= started && now-started < 180 )); do
    if sample=$(bg_probe "$old_container" "$old_instance_id") && jq -e '.ready and .background_ready and (.draining or .background_failed | not)' <<<"$sample" >/dev/null; then
      boot=$(jq -er '.boot_id' <<<"$sample") || return 1
      [[ $boot != "$old_boot" && $boot != "$candidate_boot" ]] || return 1
      bg_restart_proof check "$original" "$old_instance_id" "$old_release_id" "$old_image" || return 1
      bg_slot_identity "$old_container" "$old_port" "$old_image" >/dev/null || return 1
      bg_shared_directory "$old_container" "$candidate_container" "$old_instance_id" || return 1
      [[ $(bg_generation "$old_container" "$old_image") == "$running" ]] || return 1
      now=$(date +%s) || return 1
      if [[ -e $state_dir/bg-restarted ]]; then
        bg_same_record restarted "$original" "$original" "$boot" || return 1
      else
        (( now >= started && now-started < 180 )) || return 1
        bg_record restarted "$original" "$original" "$boot" || return 1
      fi
      old_boot=$boot
      return 0
    fi
    [[ ! -e $state_dir/bg-restarted ]] || return 1
    sleep 2 || return 1
    now=$(date +%s) || return 1
  done
  return 1
}

bg_rollback() {
  local sample original
  [[ ! -e $state_dir/bg-promote-intent && ! -e $state_dir/bg-activation-intent ]] || return 1
  original=$(<"$state_dir/old-container-id") || return 1
  [[ $original =~ ^[a-f0-9]{64}$ ]] || return 1
  if [[ -e $state_dir/bg-restart-intent || ( -e $state_dir/bg-stop-$old_instance_id-intent && $(docker inspect -f '{{.State.Status}}' "$original") == exited ) ]]; then
    bg_restart_old "$original" || return 1
  else
    if [[ -e $state_dir/bg-stop-$old_instance_id-intent ]]; then
      bg_same_record "stop-$old_instance_id-intent" "$(bg_generation "$old_container" "$old_image")" "$old_boot" || return 1
    fi
    bg_restart_proof check "$old_container" "$old_instance_id" "$old_release_id" "$old_image" || return 1
    [[ $(docker inspect -f '{{.Id}} {{.Image}}' "$old_container") == "$original $old_image" ]] || return 1
  fi
  bg_shared_directory "$old_container" "$candidate_container" "$old_instance_id" || return 1
  sample=$(bg_probe "$old_container" "$old_instance_id" "$old_boot") || return 1
  if jq -e '.draining' <<<"$sample" >/dev/null; then
    bg_record resume-intent "$old_boot" || return 1
    bg_internal "$old_container" resume "$old_boot" >/dev/null || return 1
    sample=$(bg_probe "$old_container" "$old_instance_id" "$old_boot") || return 1
  fi
  jq -e '.ready and .background_ready and (.draining or .background_failed | not)' <<<"$sample" >/dev/null || return 1
  bg_slot_identity "$old_container" "$old_port" "$old_image" >/dev/null || return 1
  bg_route rollback || return 1
  bg_receiving_live "$candidate_container" || return 1
  printf 'route_rollback=true\nnginx_reload=pass\nactive_container=%s\nactive_port=%s\ncandidate_preserved=true\n' "$old_container" "$old_port"
  printf 'rollback_instance=%s\n' "$old_instance_id"
}

bg_candidate_live() {
  local background=$1 sample image upstream
  bg_generation "$candidate_container" "$candidate_image_id" >/dev/null || return 1
  bg_restart_mount "$candidate_container" "$release_dir/restart-input" "$candidate_instance_id" "$candidate_image_id" || return 1
  local owner=$old_instance_id
  if [[ $background == true ]]; then owner=$candidate_instance_id; fi
  bg_shared_directory "$old_container" "$candidate_container" "$owner" || return 1
  image=$(docker inspect -f '{{.Image}} {{.State.Health.Status}}' "$candidate_container") || return 1
  [[ $image == "$candidate_image_id healthy" ]] || return 1
  upstream=$(awk '$1=="server" {print $2}' "$managed_upstream") || return 1
  [[ $upstream == "127.0.0.1:$candidate_port;" ]] || return 1
  printf 'container=%s\nport=%s\nimage_id=%s\nrelease_id=%s\ninstance_id=%s\n' "$candidate_container" "$candidate_port" "$candidate_image_id" "$release_id" "$candidate_instance_id" | cmp -s - "$active_slot_file" || return 1
  sample=$(bg_probe "$candidate_container" "$candidate_instance_id" "$candidate_boot") || return 1
  jq -e --argjson expected "$background" '.ready and .background_ready == $expected and (.draining or .background_failed | not)' <<<"$sample" >/dev/null || return 1
  bg_http "https://$domain" "$candidate_instance_id" "$background" --resolve "$domain:443:$direct_ip"
}

bg_promote() {
  local mode env_tmp override_tmp files critical old_identity stopped start
  grep -Fxq 'observation=pass' "$state_dir/bg-observation" || return 1
  grep -Fxq 'observation_windows=4' "$state_dir/bg-observation" || return 1
  grep -Fxq "$release_id" "$state_dir/bg-candidate-routed" || return 1
  [[ ! -e $state_dir/bg-rollback-intent ]] || return 1
  bg_stop "$old_container" "$old_instance_id" "$old_boot" "$old_image" || return 1
  grep -Fxq "$old_boot" "$state_dir/bg-drained-$old_instance_id" || return 1
  if [[ -e $state_dir/bg-activation-intent ]]; then
    bg_same_record activation-intent "$candidate_boot" || return 1
  else
    bg_candidate_live false || return 1
  fi
  finalize_phase=compose_prepare
  mode=$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$candidate_container") || return 1
  [[ -n $mode ]] || return 1
  [[ $mode == host ]] || mode=bridge
  assert_sub2api_runtime_contract "$candidate_container" "$candidate_image_id" "$mode" "$candidate_port" || return 1
  bg_record promote-intent "$release_id" "$candidate_boot" || return 1
  override_tmp=$(mktemp "$deploy_dir/.active.XXXXXX") || return 1
  env_tmp=$(mktemp "$deploy_dir/.env.active.XXXXXX") || return 1
  write_release_active_override "$override_tmp" "$candidate_image_id" "$candidate_instance_id" "$candidate_port" "$mode" false "$candidate_container" || return 1
  files=$(release_compose_value_with_active_override) || return 1
  awk '!/^(COMPOSE_FILE|SUB2API_RELEASE_IMAGE|BIND_HOST|SERVER_PORT)=/' "$deploy_dir/.env" > "$env_tmp" || return 1
  printf 'COMPOSE_FILE=%s\nSUB2API_RELEASE_IMAGE=%s\nBIND_HOST=127.0.0.1\nSERVER_PORT=%s\n' "$files" "$candidate_image_id" "$candidate_port" >> "$env_tmp" || return 1
  chmod --reference="$deploy_dir/.env" "$env_tmp" || return 1
  mv -T -- "$override_tmp" "$deploy_dir/docker-compose.release-active.yml" || return 1
  mv -T -- "$env_tmp" "$deploy_dir/.env" || return 1
  assert_final_compose_closure "$deploy_dir" "$candidate_port" || return 1
  docker update --restart unless-stopped "$candidate_container" >/dev/null || return 1
  docker inspect "$candidate_container" | jq -e '.[0] | .HostConfig.RestartPolicy.Name == "unless-stopped" and
    (.Config.Env | index("UPSTREAM_SYNC_AUTO_ENABLED=true") != null)' >/dev/null || return 1
  finalize_phase=background_activation
  if [[ ! -e $state_dir/bg-activation-intent ]]; then
    bg_record activation-intent "$candidate_boot" || return 1
  fi
  write_release_activation_marker "$candidate_container" "$candidate_instance_id" || return 1
  write_release_activation_marker "$candidate_container" "$candidate_instance_id" .sub2api-channel-monitor-public-ready || return 1
  start=$SECONDS
  until bg_candidate_live true; do
    (( SECONDS-start < 120 )) || return 1
    sleep 2 || return 1
  done
  critical=$(critical_startup_log_count "$candidate_container" 5m) || return 1
  [[ $critical == 0 ]] || return 1
  assert_prompt_audit_disabled || return 1
  bg_record promoted "$release_id" "$candidate_boot" || return 1
  if grep -Fxq 'phase=final' "$state_dir/route-switched"; then
    printf '%s\n' phase=final "route_port=$candidate_port" "previous_port=$old_port" | cmp -s - "$state_dir/route-switched" || return 1
  else
    bg_record final-route phase=final "route_port=$candidate_port" "previous_port=$old_port" || return 1
    touch -r "$state_dir/bg-activation-intent" "$state_dir/bg-final-route" || return 1
    mv -T -- "$state_dir/bg-final-route" "$state_dir/route-switched" || return 1
  fi
  printf 'auto_sync_enabled=true\nrunning_image_id=%s\nfinal_health=pass\nfinal_logs=pass\nbackground_activation=pass\ncompose_managed=pass\n' "$candidate_image_id"
  printf 'old_container=%s\nold_port=%s\ndrain_status=drained\ndrain_connections=0\ncandidate_drain_connections=not_applicable\n' "$old_container" "$old_port"
  printf 'drain_seconds=%s\n' "$(sed -n '2p' "$state_dir/bg-drained-$old_instance_id")"
  bg_drain_result "$old_instance_id" "$old_boot"
}

bg_expired_prefix() {
  local actual
  actual=$(timeout 20 docker exec sub2api-postgres psql -X -A -t -v ON_ERROR_STOP=1 -U sub2api -d sub2api \
    -c "SELECT COALESCE(json_agg(json_build_object('filename',filename,'checksum',checksum) ORDER BY filename),'[]'::json) FROM schema_migrations") || return 1
  jq -er --rawfile snapshot "$state_dir/pre-migrations.tsv" --argjson actual "$actual" '
    ($snapshot | split("\n") | map(select(length>0) | split("|") | if length == 2 then {filename:.[0],checksum:.[1]} else error("ledger") end)) as $base |
    (.evidence.online_migration.completed_prefix // []) as $prefix |
    .evidence.migration_evidence.pending as $pending |
    (($actual | length) - ($base | length)) as $completed |
    select($completed > 0 and $completed <= ($pending | length) and
      ($base + $pending[:$completed] | sort_by(.filename)) == ($actual | sort_by(.filename)) and
      ($prefix + $pending) == (.manifest.online_migration.steps | map({filename,checksum}))) |
    ($prefix | length) + $completed' "$active_claim/gate.json"
}

bg_expired_eligible() {
  local original=$1 old=$2 sample boot
  bg_assert_slot_runtime "$active_container" "$active_instance_id" "$original" "$old" running || return 1
  sample=$(bg_probe "$active_container" "$active_instance_id") || return 1
  boot=$(jq -er 'select(.ready and .background_ready and (.draining or .background_failed | not)) | .boot_id' <<<"$sample") || return 1
  bg_same_record eligible "$active_instance_id" "$boot"
}

bg_release_expired() {
  local successor=$1 digest=$2 directory old migration count verified original
  [[ $blue_green_v1 == true && $active_claim == /opt/sub2api/releases/.active-release && ! -e $release_dir/.expired &&
     ! -L $release_dir/.expired && ! -e $release_dir/.consumed && ! -e $release_dir/.recovered &&
     ! -e $state_dir/bg-start-intent && ! -e $state_dir/bg-candidate-intent && ! -e $state_dir/bg-rollback-intent &&
     ! -e $state_dir/route-switch-intent && ! -e $state_dir/route-switched && ! -e $state_dir/bg-candidate-boot ]] || return 1
  (cd "$state_dir" && sha256sum --status -c SHA256SUMS && sha256sum --status -c recovery-point.age.sha256) || return 1
  bg_verify_backup || return 1
  old=$(<"$state_dir/pre-image-id") || return 1
  original=$(<"$state_dir/old-container-id") || return 1
  bg_same_record migration-intent "$release_id" "$old" "$candidate_image_id" "$digest" || return 1
  bg_same_record armed "$release_id" "$active_instance_id" "$digest" || return 1
  migration=$(<"$state_dir/bg-migration-container") || return 1
  [[ $migration == "sub2api-migrate-$release_id" || $migration =~ ^sub2api-migrate-$release_id-retry-[0-9]+$ ]] || return 1
  [[ $(docker inspect -f '{{.Image}} {{.State.Status}}' "$migration") == "$candidate_image_id exited" ]] || return 1
  local candidates
  candidates=$(docker ps -aq --no-trunc -f "name=^${candidate_container}$") || return 1
  [[ -z $candidates ]] || return 1
  cmp -s "$active_slot_file" "$state_dir/old-slot" && cmp -s "$state_dir/nginx-upstream.conf" /etc/nginx/conf.d/sub2api-release-upstream.conf || return 1
  bg_expired_eligible "$original" "$old" || return 1
  verified=$(bg_slot_identity "$active_container" "$active_port" "$old") || return 1
  diff -q <(sort "$active_slot_file") <(sort <<<"$verified") >/dev/null || return 1
  directory="/opt/sub2api/releases/$active_release_id/restart-input"
  [[ -d $release_dir/rollback-input ]] && bg_signed_inputs "$release_dir/rollback-input" || return 1
  bg_check_restart "$active_container" "$directory" "$active_instance_id" "$old" "$candidate_image_id" "$release_id" "$release_dir/rollback-input" || return 1
  count=$(bg_expired_prefix) || return 1
  bg_authorize_successor "$directory" "$active_instance_id" "$old" "$candidate_image_id" "$release_id" "$successor" "$digest" "$count" || return 1
  if [[ ! -f $state_dir/nginx-ingress-transaction/rollback-complete ]]; then
    RELEASE_LOCK_HELD=true RELEASE_DIR="$release_dir" "$assets_dir/rollback-nginx-ingress.sh" >/dev/null || return 1
  fi
  [[ -f $state_dir/nginx-ingress-transaction/rollback-complete && ! -e $state_dir/nginx-ingress-transaction/applied ]] || return 1
  STATE_ROOT=/opt/sub2api/backups/release-state STATE_DIR="$state_dir" "$assets_dir/restore-backup-units.sh" >/dev/null || return 1
  [[ $(bg_expired_prefix) == "$count" && $(docker inspect -f '{{.Id}}' "$active_container") == "$original" ]] || return 1
  bg_expired_eligible "$original" "$old" || return 1
  bg_immutable_receipt "$active_claim/successor" publish "$release_id" "$successor" "$digest" "$count" || return 1
  mv -Tn -- "$active_claim" "$release_dir/.expired" && [[ ! -e $active_claim ]] && sync -f "$release_dir/.expired"
}

bg_action() {
  local action=$1 sample old_identity stopped
  [[ ${blue_green_v1:-false} == true ]] || return 1
  managed_upstream=/etc/nginx/conf.d/sub2api-release-upstream.conf
  case $action in
    resume-phase)
      exec 8>/run/lock/sub2api-production-release.lock || return 1
      flock -n 8 || return 1
      [[ ! -e $release_dir/.consumed && ! -e $release_dir/.recovered ]] || return 1
      (cd "$state_dir" && sha256sum --status -c SHA256SUMS && sha256sum --status -c recovery-point.age.sha256 &&
        sha256sum --status -c backup-result.sha256) || return 1
      bg_verify_backup || return 1
      if [[ -e $state_dir/bg-rollback-intent || -e $state_dir/bg-restart-intent ]]; then
        printf 'resume_phase=reverse\n'
      elif [[ -e $state_dir/bg-promote-intent || -e $state_dir/bg-activation-intent ]]; then
        printf 'resume_phase=promote\n'
      elif [[ -e $state_dir/bg-candidate-intent ]]; then
        bg_same_record candidate-intent "$release_id" "$candidate_container" "$candidate_port" "$candidate_image_id" || return 1
        if [[ -e $state_dir/bg-candidate-routed ]]; then
          bg_same_record candidate-routed "$release_id" || return 1
          printf 'resume_phase=observe\n'
        else
          printf 'resume_phase=route\n'
        fi
      else
        [[ -f $state_dir/nginx-ingress-transaction/applied && ! -L $state_dir/nginx-ingress-transaction/applied ]] || return 1
        printf 'resume_phase=switch\n'
      fi ;;
    resume-state)
      bg_lock || return 1
      [[ ! -e $state_dir/bg-rollback-intent && ! -e $state_dir/bg-restart-intent ]] || return 1
      bg_generation "$candidate_container" "$candidate_image_id" >/dev/null || return 1
      bg_restart_mount "$candidate_container" "$release_dir/restart-input" "$candidate_instance_id" "$candidate_image_id" || return 1
      sample=$(bg_probe "$candidate_container" "$candidate_instance_id" "$candidate_boot") || return 1
      jq -e '.ready and (.background_failed or .draining | not)' <<<"$sample" >/dev/null || return 1
      local background=false owner=$old_instance_id
      if jq -e '.background_ready' <<<"$sample" >/dev/null; then
        bg_same_record activation-intent "$candidate_boot" || return 1
        background=true
        owner=$candidate_instance_id
      fi
      bg_shared_directory "$old_container" "$candidate_container" "$owner" || return 1
      bg_http "http://127.0.0.1:$candidate_port" "$candidate_instance_id" "$background" || return 1
      printf 'candidate_state=running\ncandidate_port=%s\ncandidate_boot=%s\ncapacity_at=%s\n' "$candidate_port" "$candidate_boot" "$(date +%s)" ;;
    start-state)
      local ids status=absent
      ids=$(docker ps -aq --no-trunc -f "name=^${candidate_container}$") || return 1
      if [[ -n $ids ]]; then
        bg_attest_launch "$ids" || return 1
        if [[ -e $state_dir/bg-candidate-boot ]]; then
          bg_probe "$candidate_container" "$candidate_instance_id" "$(<"$state_dir/bg-candidate-boot")" |
            jq -e '.ready and (.draining or .background_ready or .background_failed | not)' >/dev/null || return 1
        fi
        status=running
      else
        [[ ! -e $state_dir/bg-started && ! -L $state_dir/bg-started && ! -e $state_dir/bg-candidate-boot && ! -L $state_dir/bg-candidate-boot ]] || return 1
        if [[ -e $state_dir/bg-launch || -L $state_dir/bg-launch ]]; then bg_launch_intent check || return 1; fi
      fi
      printf 'candidate_state=%s\ncandidate_port=%s\ncapacity_at=%s\n' "$status" "$candidate_port" "$(date +%s)" ;;
    eligible)
      local image verified boot
      image=$(jq -er '.evidence.production_current_image_id' "$active_claim/gate.json") || return 1
      [[ $image != "$candidate_image_id" ]] || return 1
      verified=$(bg_slot_identity "$active_container" "$active_port" "$image") || return 1
      bg_restart_mount "$active_container" "/opt/sub2api/releases/$active_release_id/restart-input" "$active_instance_id" "$image" || return 1
      diff -q <(sort "$active_slot_file") <(sort <<<"$verified") >/dev/null || return 1
      sample=$(bg_probe "$active_container" "$active_instance_id") || return 1
      jq -e '.ready and .background_ready and (.draining or .background_failed | not)' <<<"$sample" >/dev/null || return 1
      bg_http "http://127.0.0.1:$active_port" "$active_instance_id" true || return 1
      boot=$(jq -er '.boot_id' <<<"$sample") || return 1
      [[ $(docker inspect -f '{{.Id}}' "$active_container") == "$(<"$state_dir/old-container-id")" ]] || return 1
      if [[ -e $state_dir/bg-eligible || -L $state_dir/bg-eligible ]]; then
        bg_same_record eligible "$active_instance_id" "$boot" || return 1
      else
        bg_record eligible "$active_instance_id" "$boot" || return 1
      fi
      printf 'active_instance=%s\nold_boot=%s\nrunning_image_id=%s\n' "$active_instance_id" "$boot" "$image" ;;
    backup-verified)
      local digest
      digest=$(sha256sum "$state_dir/backup-result" | awk '{print $1}') || return 1
      source "$assets_dir/downtime.sh" || return 1
      assert_online_backup_receipt "$digest" || return 1
      bg_record backup-verified "$release_id" "$digest" || return 1
      printf 'online_backup=pass\npromoted_receipt_sha256=%s\n' "$digest" ;;
    observe)
      bg_lock || return 1
      [[ ! -e $state_dir/bg-rollback-intent && ! -e $state_dir/bg-promote-intent ]] || return 1
      bg_candidate_live false || return 1
      if [[ -f $state_dir/bg-observation ]]; then
        bg_same_record observe-intent "$release_id" "$candidate_boot" || return 1
        cat "$state_dir/bg-observation"
      else
        bg_observe
      fi ;;
    final-verified)
      bg_lock || return 1
      bg_same_record promoted "$release_id" "$candidate_boot" || return 1
      bg_candidate_live true || return 1
      bg_stopped "$old_container" "$old_instance_id" "$old_boot" "$old_image" || return 1
      bg_record final-verified "$release_id" || return 1
      bg_drain_result "$old_instance_id" "$old_boot" || return 1
      printf 'candidate_boot=%s\ncandidate_port=%s\nold_port=%s\n' "$candidate_boot" "$candidate_port" "$old_port"
      printf 'version_verified=pass\n' ;;
    retire)
      bg_lock || return 1
      bg_same_record reverse-drained "$release_id" || return 1
      local candidate_id names
      candidate_id=$(sed -n '3p' "$state_dir/bg-started") || return 1
      [[ $candidate_id =~ ^[a-f0-9]{64}$ ]] || return 1
      bg_same_record started "$release_id" "$candidate_container" "$candidate_id" || return 1
      old_identity="$candidate_image_id $candidate_id"
      names=$(docker ps -aq --no-trunc -f "name=^${candidate_container}$") || return 1
      if [[ -n $names ]]; then
        [[ $names == "$candidate_id" && ! -e $state_dir/bg-retired ]] || return 1
        bg_stopped "$candidate_container" "$candidate_instance_id" "$candidate_boot" "$candidate_image_id" || return 1
        bg_record retire-intent "$old_identity" || return 1
        docker rm "$candidate_id" >/dev/null || return 1
      fi
      bg_same_record retire-intent "$old_identity" || return 1
      names=$(docker ps -aq --no-trunc -f "id=$candidate_id") || return 1
      [[ -z $names ]] || return 1
      bg_record retired "$old_identity" || return 1
      printf 'candidate_retired=true\n' ;;
    reverse-drain)
      bg_lock || return 1
      grep -Fxq "$release_id" "$state_dir/bg-rollback-routed" || return 1
      bg_http "https://$domain" "$old_instance_id" true --resolve "$domain:443:$direct_ip" || return 1
      bg_receiving_live "$candidate_container" || return 1
      bg_stop "$candidate_container" "$candidate_instance_id" "$candidate_boot" "$candidate_image_id" || return 1
      bg_receiving_live "$candidate_container" || return 1
      bg_record reverse-drained "$release_id" || return 1
      bg_drain_result "$candidate_instance_id" "$candidate_boot" || return 1
      printf 'reverse_drain=drained\n' ;;
    *) return 1 ;;
  esac
}

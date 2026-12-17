#!/usr/bin/env bash

# Pure Compose/runtime contract helpers shared by preflight, switch, finalize,
# rollback, and coordinated recovery.  Keep network-mode decisions here so a
# host published port is never confused with the port used inside a bridge
# container.

# systemctl uses nonzero exit statuses for legitimate inactive/masked states.
# Preserve only documented value/status pairs; transport or query errors must
# never be accepted merely because they printed a familiar state first.
sub2api_required_systemctl() {
  local value code=0
  if [[ $1 == --downtime-probe ]]; then
    shift
    value=$(downtime_probe systemctl "$@" 2>/dev/null) || code=$?
    case $code in 70|79) return "$code" ;; esac
  else
    value=$(systemctl "$@" 2>/dev/null) || code=$?
  fi
  case "$1:$value:$code" in
    is-active:deactivating:3) [[ ${2:-} == nginx ]] || return 1 ;;
    is-active:active:0|is-active:inactive:3|is-active:failed:3|is-enabled:enabled:0|is-enabled:enabled-runtime:0|is-enabled:static:0|is-enabled:indirect:0|is-enabled:generated:0|is-enabled:alias:0|is-enabled:masked:1|is-enabled:masked-runtime:1|is-enabled:disabled:1) ;;
    *) return 1 ;;
  esac
  printf '%s\n' "$value"
}

# Keep NUL-delimited inventories without hiding a producer's exit status in
# process substitution. Publish the array only after the producer/read pass.
sub2api_capture_nul() {
  local __sub2api_nul_name=${1:?array name is required} __sub2api_nul_file
  shift
  [[ $__sub2api_nul_name =~ ^[A-Za-z_][A-Za-z0-9_]*$ && $__sub2api_nul_name != __sub2api_nul_* ]] || return 1
  local -n __sub2api_nul_target=$__sub2api_nul_name
  local -a __sub2api_nul_values=()
  __sub2api_nul_file=$(mktemp) || return 1
  if ! "$@" > "$__sub2api_nul_file"; then rm -f -- "$__sub2api_nul_file"; return 1; fi
  if ! mapfile -d '' -t __sub2api_nul_values < "$__sub2api_nul_file"; then rm -f -- "$__sub2api_nul_file"; return 1; fi
  rm -f -- "$__sub2api_nul_file" || return 1
  __sub2api_nul_target=("${__sub2api_nul_values[@]}")
}

# Resolve the exact Compose closure declared by the deployment .env.  Release
# scripts must not silently fall back to docker-compose.yml because production
# commonly adds docker-compose.local.yml for the real /app/data bind mount.
load_release_compose_files() {
  local root=${1:?compose root is required}
  local env_file="$root/.env"
  [[ -f $env_file && ! -L $env_file ]] || return 1
  local count raw item
  count=$(awk '/^COMPOSE_FILE=/ {count++} END {print count+0}' "$env_file") || return 1
  [[ $count == 0 || $count == 1 ]] || return 1
  if [[ $count == 1 ]]; then
    raw=$(sed -n 's/^COMPOSE_FILE=//p' "$env_file") || return 1
    [[ -n $raw && $raw != *[[:space:]]* ]] || return 1
  else
    raw=docker-compose.yml
  fi
  [[ $raw =~ ^[A-Za-z0-9_.-]+\.ya?ml(:[A-Za-z0-9_.-]+\.ya?ml)*$ ]] || return 1
  IFS=':' read -r -a release_compose_files <<<"$raw" || return 1
  [[ ${#release_compose_files[@]} -gt 0 ]] || return 1
  release_compose_args=()
  local seen=':'
  for item in "${release_compose_files[@]}"; do
    [[ $item =~ ^[A-Za-z0-9_.-]+\.ya?ml$ && $item != *..* ]] || return 1
    [[ $seen != *":$item:"* ]] || return 1
    [[ -f $root/$item && ! -L $root/$item ]] || return 1
    seen+="$item:"
    release_compose_args+=(-f "$root/$item")
  done
  [[ $seen == *':docker-compose.yml:'* ]] || return 1
}

# The runtime image starts as root only long enough to repair /app/data and
# then execs the application as the non-root sub2api user. Release scripts run
# as host root, so a plain `printf > marker && chmod 600` creates a root-owned
# file that PID 1 cannot read. Resolve the actual PID 1 identity and publish
# the marker atomically with matching ownership.
RELEASE_ACTIVATION_MARKER_FAILURE_REASON=unknown
observer_mount_target=/app/.tmp/maibon-probe-observation
write_release_activation_marker() {
  local container=${1:?container is required}
  local instance_id=${2:?instance ID is required}
  local marker_name=${3:-.sub2api-active-instance}
  RELEASE_ACTIVATION_MARKER_FAILURE_REASON=unknown
  case $marker_name in
    .sub2api-active-instance|.sub2api-channel-monitor-public-ready) ;;
    *) RELEASE_ACTIVATION_MARKER_FAILURE_REASON=invalid_marker_name; return 1 ;;
  esac
  if ! [[ $container =~ ^[a-zA-Z0-9_.-]{1,100}$ ]]; then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=invalid_container; return 1; fi
  if ! [[ $instance_id =~ ^[a-zA-Z0-9_.-]{1,128}$ ]]; then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=invalid_instance; return 1; fi
  docker inspect "$container" >/dev/null 2>&1 || { RELEASE_ACTIVATION_MARKER_FAILURE_REASON=container_inspect; return 1; }
  local security_options
  if ! security_options=$(docker info --format '{{json .SecurityOptions}}'); then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=docker_security_info; return 1; fi
  if [[ $security_options == *'name=userns'* || $security_options == *'name=rootless'* ]]; then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=unsupported_user_namespace; return 1; fi

  local activation_host_dir runtime_uid runtime_gid marker_tmp marker_path
  if ! activation_host_dir=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Source}}{{end}}{{end}}' "$container"); then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=data_mount_inspect; return 1; fi
  if ! [[ -n $activation_host_dir && -d $activation_host_dir && ! -L $activation_host_dir ]]; then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=data_mount_invalid; return 1; fi
  if ! runtime_uid=$(docker exec "$container" sh -c 'row=$(grep "^Uid:" /proc/1/status) || exit 1; set -- $row; printf "%s\n" "$5"'); then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=runtime_uid_read; return 1; fi
  if ! runtime_gid=$(docker exec "$container" sh -c 'row=$(grep "^Gid:" /proc/1/status) || exit 1; set -- $row; printf "%s\n" "$5"'); then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=runtime_gid_read; return 1; fi
  if ! [[ $runtime_uid =~ ^[0-9]+$ && $runtime_gid =~ ^[0-9]+$ ]]; then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=runtime_identity_invalid; return 1; fi

  marker_path="$activation_host_dir/$marker_name"
  if ! marker_tmp=$(mktemp "$marker_path.XXXXXXXX"); then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=marker_temp_create; return 1; fi
  if ! printf '%s\n' "$instance_id" > "$marker_tmp" ||
     ! chown "$runtime_uid:$runtime_gid" "$marker_tmp" ||
     ! chmod 600 "$marker_tmp" ||
     ! _required_1=$(stat -c '%u:%g:%a:%h' "$marker_tmp") ||
     [[ ${_required_1} != "$runtime_uid:$runtime_gid:600:1" ]] ||
     ! mv -T -- "$marker_tmp" "$marker_path"; then
    rm -f -- "$marker_tmp"
    RELEASE_ACTIVATION_MARKER_FAILURE_REASON=marker_publish
    return 1
  fi
  if ! [[ ! -L $marker_path ]]; then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=marker_symlink; return 1; fi
  if ! _required_1=$(stat -c '%u:%g:%a:%h' "$marker_path") || ! [[ $_required_1 == "$runtime_uid:$runtime_gid:600:1" ]]; then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=marker_metadata; return 1; fi
  if ! [[ $(<"$marker_path") == "$instance_id" ]]; then RELEASE_ACTIVATION_MARKER_FAILURE_REASON=marker_content; return 1; fi
}

# Keep human-oriented Docker/Compose progress out of the structured stdout
# contract while retaining the complete original output in the release's
# root-only production log. Non-production integration tests may omit the raw
# log and receive the same quiet command behavior.
run_release_logged_command() {
  if [[ -n ${SUB2API_RELEASE_RAW_LOG:-} ]]; then
    [[ $SUB2API_RELEASE_RAW_LOG == /opt/sub2api/releases/*/logs/production.raw.log ]] || return 1
    [[ -f $SUB2API_RELEASE_RAW_LOG && ! -L $SUB2API_RELEASE_RAW_LOG ]] || return 1
    _required_2=$(stat -c '%U:%G:%a:%h' "$SUB2API_RELEASE_RAW_LOG") || return 1
    [[ ${_required_2} == root:root:600:1 ]] || return 1
    "$@" >> "$SUB2API_RELEASE_RAW_LOG" 2>&1
  else
    "$@" >/dev/null 2>&1
  fi
}

# curl writes response headers with CRLF line endings.  Normalize line endings,
# header-name casing, and optional value whitespace before comparing the single
# expected health header.  This helper is also consumed directly by the VM
# validator, which sources this contract without loading the production context.
assert_http_header_equals() {
  local headers=${1:?headers file is required}
  local name=${2:?header name is required}
  local expected=${3:?expected header value is required}
  [[ -f $headers && ! -L $headers ]] || return 1
  [[ $name =~ ^[A-Za-z0-9-]+$ ]] || return 1
  [[ $expected =~ ^[A-Za-z0-9_.-]{1,128}$ ]] || return 1
  local actual
  actual=$(set -o pipefail; tr -d '\r' < "$headers" | awk -F: -v name="$name" '
    tolower($1) == tolower(name) {
      count++
      sub(/^[^:]*:[[:space:]]*/, "")
      gsub(/^[[:space:]]+|[[:space:]]+$/, "")
      value=$0
    }
    END { if (count != 1) exit 1; print value }
  ') || return 1
  [[ -n $actual && $actual != *$'\n'* ]] || return 1
  [[ $actual == "$expected" ]] || return 1
}

sub2api_compose_network_mode() {
  local compose_json=${1:?compose json is required}
  local host_port=${2:?host port is required}
  [[ $host_port == 18080 || $host_port == 18081 ]] || return 1
  jq -er --arg port "$host_port" '
    .services.sub2api as $service |
    if (
      $service.network_mode == "host" and
      $service.environment.SERVER_HOST == "127.0.0.1" and
      ($service.environment.SERVER_PORT | tostring) == $port
    ) then
      "host"
    elif (
      ($service.network_mode // "") != "host" and
      $service.environment.SERVER_HOST == "0.0.0.0" and
      ($service.environment.SERVER_PORT | tostring) == "8080" and
      (($service.ports // []) | [
        .[] |
        select(
          (.target | tostring) == "8080" and
          (.published | tostring) == $port and
          .host_ip == "127.0.0.1"
        )
      ] | length) == 1 and
      (($service.ports // []) | [ .[] | select((.target | tostring) == "8080") ] | length) == 1
    ) then
      "bridge"
    else
      error("unsupported sub2api network contract")
    end
  ' <<<"$compose_json"
}

sub2api_healthcheck_url() {
  local network_mode=${1:?network mode is required}
  local host_port=${2:?host port is required}
  [[ $host_port == 18080 || $host_port == 18081 ]] || return 1
  case "$network_mode" in
    host) printf 'http://127.0.0.1:%s/health\n' "$host_port" ;;
    bridge) printf 'http://127.0.0.1:8080/health\n' ;;
    *) return 1 ;;
  esac
}

assert_sub2api_healthcheck_contract() {
  local compose_json=${1:?compose json is required}
  local network_mode=${2:?network mode is required}
  local host_port=${3:?host port is required}
  local policy=${4:-strict}
  [[ $policy == strict || $policy == active_compat ]] || return 1
  local expected_url
  expected_url=$(sub2api_healthcheck_url "$network_mode" "$host_port") || return 1
  if [[ $network_mode == bridge ]]; then
    jq -e --arg expected "$expected_url" --arg policy "$policy" '
      .services.sub2api.healthcheck.test == ["CMD", "wget", "-q", "-T", "5", "-O", "/dev/null", $expected] or
      .services.sub2api.healthcheck.test == ["CMD", "wget", "-q", "-T", "5", "-O", "/dev/null", "http://localhost:8080/health"] or
      (
        $policy == "active_compat" and
        (
          .services.sub2api.healthcheck.test == ["CMD", "wget", "-q", "--spider", $expected] or
          .services.sub2api.healthcheck.test == ["CMD", "wget", "-q", "--spider", "http://localhost:8080/health"]
        )
      )
    ' <<<"$compose_json" >/dev/null
  else
    jq -e --arg expected "$expected_url" --arg policy "$policy" '
      .services.sub2api.healthcheck.test == ["CMD", "wget", "-q", "-T", "5", "-O", "/dev/null", $expected] or
      ($policy == "active_compat" and .services.sub2api.healthcheck.test == ["CMD", "wget", "-q", "--spider", $expected])
    ' <<<"$compose_json" >/dev/null
  fi
}

assert_sub2api_observer_storage_contract() {
  local compose_json=${1:?compose json is required}
  jq -e --arg target "$observer_mount_target" '
    [
      (.services.sub2api.volumes // [])[] |
      select(
        .type == "volume" and
        .source == "sub2api_observer" and
        .target == $target and
        (.read_only // false) == false
      )
    ] | length == 1
  ' <<<"$compose_json" >/dev/null
}

assert_sub2api_runtime_contract() {
  local container=${1:?container is required}
  local expected_image=${2:?expected image is required}
  local network_mode=${3:?network mode is required}
  local host_port=${4:?host port is required}
  local policy=${5:-strict}
  [[ $policy == strict || $policy == active_compat ]] || return 1
  local expected_host expected_internal_port expected_health_url inspect_json
  case "$network_mode" in
    host)
      expected_host=127.0.0.1
      expected_internal_port=$host_port
      ;;
    bridge)
      expected_host=0.0.0.0
      expected_internal_port=8080
      ;;
    *) return 1 ;;
  esac
  expected_health_url=$(sub2api_healthcheck_url "$network_mode" "$host_port") || return 1
  inspect_json=$(docker inspect "$container") || return 1
  jq -e \
    --arg image "$expected_image" \
    --arg mode "$network_mode" \
    --arg host "$expected_host" \
    --arg internal_port "$expected_internal_port" \
    --arg host_port "$host_port" \
    --arg health_url "$expected_health_url" \
    --arg policy "$policy" '
      .[0] as $container |
      ($container.Image == $image) and
      ([ $container.Config.Env[] | select(startswith("SERVER_HOST=")) ] == [("SERVER_HOST=" + $host)]) and
      ([ $container.Config.Env[] | select(startswith("SERVER_PORT=")) ] == [("SERVER_PORT=" + $internal_port)]) and
      (
        $container.Config.Healthcheck.Test == ["CMD", "wget", "-q", "-T", "5", "-O", "/dev/null", $health_url] or
        (
          $mode == "bridge" and
          $container.Config.Healthcheck.Test == ["CMD", "wget", "-q", "-T", "5", "-O", "/dev/null", "http://localhost:8080/health"]
        ) or
        (
          $policy == "active_compat" and
          (
            $container.Config.Healthcheck.Test == ["CMD", "wget", "-q", "--spider", $health_url] or
            (
              $mode == "bridge" and
              $container.Config.Healthcheck.Test == ["CMD", "wget", "-q", "--spider", "http://localhost:8080/health"]
            )
          )
        )
      ) and
      if $mode == "host" then
        $container.HostConfig.NetworkMode == "host"
      else
        $container.HostConfig.NetworkMode != "host" and
        (($container.NetworkSettings.Ports["8080/tcp"] // []) | length) == 1 and
        $container.NetworkSettings.Ports["8080/tcp"][0].HostIp == "127.0.0.1" and
        $container.NetworkSettings.Ports["8080/tcp"][0].HostPort == $host_port
      end and
      (
        $policy == "active_compat" or
        ([
          ($container.Mounts // [])[] |
          select(.Destination == "/app/.tmp/maibon-probe-observation" and .RW == true)
        ] | length) == 1
      )
    ' <<<"$inspect_json" >/dev/null
}

write_release_active_override() {
  local output=${1:?output path is required}
  local image=${2:?image is required}
  local instance_id=${3-}
  local host_port=${4:?host port is required}
  local network_mode=${5:?network mode is required}
  local gate_channel_monitor=${6:-false}
  case $gate_channel_monitor in
    true) [[ -n $instance_id ]] || return 1 ;;
    false) ;;
    *) return 1 ;;
  esac
  local health_url
  health_url=$(sub2api_healthcheck_url "$network_mode" "$host_port") || return 1
  {
    printf 'services:\n  sub2api:\n    image: %s\n' "$image" || return 1
    if [[ ${7:-sub2api} == sub2api ]]; then
      printf '    container_name: sub2api\n' || return 1
    else
      [[ $7 =~ ^sub2api-candidate-[a-zA-Z0-9_.-]+$ ]] || return 1
      printf '    container_name: %s\n' "$7" || return 1
    fi
    if [[ $network_mode == host || -n $instance_id ]]; then
      printf '    environment:\n' || return 1
      if [[ $network_mode == host ]]; then
        printf '      SERVER_HOST: 127.0.0.1\n      SERVER_PORT: "%s"\n' "$host_port" || return 1
      fi
      if [[ -n $instance_id ]]; then
        printf '      SUB2API_INSTANCE_ID: %s\n' "$instance_id" || return 1
        if [[ ${7:-sub2api} != sub2api ]]; then printf '      SUB2API_RELEASE_MODE: blue_green\n' || return 1; fi
        printf '      SUB2API_BACKGROUND_ACTIVATION_FILE: /app/data/.sub2api-active-instance\n' || return 1
        if [[ $gate_channel_monitor == true ]]; then
          printf '      SUB2API_CHANNEL_MONITOR_PUBLIC_READY_FILE: /app/data/.sub2api-channel-monitor-public-ready\n' || return 1
        fi
      fi
    fi
    local restart_id=${instance_id%-*}
    if [[ $restart_id =~ ^[0-9]{3,9}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$ && ${restart_id%%-*} -ge 297 ]]; then
      printf '    command: ["/bin/sh", "/run/sub2api-rollback/start.sh"]\n' || return 1
    else
      restart_id=
    fi
    printf '    healthcheck:\n' || return 1
    printf '      test: ["CMD", "wget", "-q", "-T", "5", "-O", "/dev/null", "%s"]\n' "$health_url" || return 1
    printf '    volumes:\n' || return 1
    if [[ -n $restart_id ]]; then
      printf '      - type: bind\n        source: /opt/sub2api/releases/%s/restart-input\n        target: /run/sub2api-rollback\n        read_only: true\n        bind:\n          create_host_path: false\n' "$restart_id" || return 1
    fi
    printf '      - type: volume\n        source: sub2api_observer\n        target: /app/.tmp/maibon-probe-observation\n' || return 1
    printf 'volumes:\n  sub2api_observer:\n    driver: local\n' || return 1
  } > "$output"
}

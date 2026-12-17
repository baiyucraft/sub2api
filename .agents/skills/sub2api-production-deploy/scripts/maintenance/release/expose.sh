#!/usr/bin/env bash
set -Eeuo pipefail

release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
source /opt/sub2api/releases/.active-release/assets/context.sh
domain=${PUBLIC_DOMAIN:?PUBLIC_DOMAIN is required}
direct_ip=${DIRECT_IP:?DIRECT_IP is required}
managed_upstream=/etc/nginx/conf.d/sub2api-release-upstream.conf
if [[ ${blue_green_v1:-false} == true ]]; then
  bg_lock
  bg_shared_directory "$old_container" "$candidate_container" "$old_instance_id"
  [[ ! -e $state_dir/bg-rollback-intent && ! -e $state_dir/bg-promote-intent ]]
  if [[ ${BG_RESUME:-false} == true && -e $state_dir/bg-candidate-intent ]]; then
    bg_same_record candidate-intent "$release_id" "$candidate_container" "$candidate_port" "$candidate_image_id"
    [[ ! -e $state_dir/bg-candidate-routed ]]
    [[ ( $active_container == "$old_container" && $active_port == "$old_port" && $active_instance_id == "$old_instance_id" ) ||
       ( $active_container == "$candidate_container" && $active_port == "$candidate_port" && $active_instance_id == "$candidate_instance_id" ) ]]
  else
    [[ ! -e $state_dir/bg-candidate-intent && ! -L $state_dir/bg-candidate-intent ]]
    [[ $active_container == "$old_container" && $active_port == "$old_port" && $active_instance_id == "$old_instance_id" ]]
    cmp -s "$managed_upstream" "$state_dir/nginx-upstream.conf"
    bg_baseline
  fi
  bg_probe "$candidate_container" "$candidate_instance_id" "$candidate_boot" | jq -e '.ready and (.background_ready or .background_failed or .draining | not)' >/dev/null
  bg_probe "$old_container" "$old_instance_id" "$old_boot" | jq -e '.ready and .background_ready and (.background_failed or .draining | not)' >/dev/null
  bg_generation "$old_container" "$old_image" >/dev/null
  bg_generation "$candidate_container" "$candidate_image_id" >/dev/null
  bg_route candidate
  printf 'public_traffic_enabled=true\nnginx_reload=pass\nnew_active_container=%s\nnew_active_port=%s\nprevious_container=%s\nprevious_port=%s\n' \
    "$candidate_container" "$candidate_port" "$old_container" "$old_port"
  exit 0
fi
_required_1=$(docker inspect -f '{{.Image}}' "$candidate_container")
[[ ${_required_1} == "$candidate_image_id" ]]
_required_2=$(docker inspect -f '{{.State.Health.Status}}' "$candidate_container")
[[ ${_required_2} == healthy ]]
if [[ $deployment_mode == blue-green ]]; then
  _required_3=$(systemctl is-active nginx)
  [[ ${_required_3} == active ]]
else
  _required_4=$(sub2api_required_systemctl is-active nginx 2>/dev/null)
  [[ ${_required_4} == inactive ]]
fi
health_headers=$(mktemp /tmp/sub2api-candidate-expose.XXXXXX)
previous_upstream=$(mktemp /tmp/sub2api-expose-previous.XXXXXX)
public_headers=
cp -p "$managed_upstream" "$previous_upstream"
switched=false
cleanup() {
  code=$?
  if [[ $code -ne 0 && $switched == true ]]; then
    [[ $deployment_mode == blue-green ]] || systemctl stop nginx >/dev/null 2>&1 || true
    restore_tmp="$managed_upstream.restore.$$"
    if install -m 600 "$previous_upstream" "$restore_tmp"; then
      mv -T -- "$restore_tmp" "$managed_upstream" || true
    fi
    if [[ $deployment_mode == blue-green ]]; then
      nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1 || true
    fi
  fi
  rm -f "$health_headers" ${public_headers:+"$public_headers"} "$previous_upstream"
  exit "$code"
}
trap cleanup EXIT
_required_5=$(curl -sS -D "$health_headers" -o /dev/null -w '%{http_code}' "http://127.0.0.1:${candidate_port}/health")
[[ ${_required_5} == 200 ]]
assert_http_header_equals "$health_headers" X-Sub2API-Instance "$candidate_instance_id"
if [[ $deployment_mode == blue-green ]]; then
  assert_http_header_equals "$health_headers" X-Sub2API-Background-Ready false
else
  assert_http_header_equals "$health_headers" X-Sub2API-Background-Ready true
fi
[[ -f $managed_upstream && ! -L $managed_upstream ]]
if [[ $deployment_mode == downtime ]]; then
  [[ $candidate_container == sub2api ]]
  [[ $candidate_port == "$active_port" ]]
  _required_6=$(sed -n 's/^container=//p' "$active_slot_file")
  [[ ${_required_6} == sub2api ]]
  _required_7=$(sed -n 's/^port=//p' "$active_slot_file")
  [[ ${_required_7} == "$candidate_port" ]]
  _required_8=$(sed -n 's/^image_id=//p' "$active_slot_file")
  [[ ${_required_8} == "$candidate_image_id" ]]
  _required_9=$(sed -n 's/^release_id=//p' "$active_slot_file")
  [[ ${_required_9} == "$release_id" ]]
  _required_10=$(sed -n 's/^instance_id=//p' "$active_slot_file")
  [[ ${_required_10} == "$candidate_instance_id" ]]
  grep -Fq "server 127.0.0.1:$candidate_port;" "$managed_upstream"
  printf 'phase=downtime\nroute_port=%s\nprevious_port=%s\n' "$candidate_port" "$active_port" > "$state_dir/route-switch-intent.tmp"
  chmod 600 "$state_dir/route-switch-intent.tmp"
  mv -T -- "$state_dir/route-switch-intent.tmp" "$state_dir/route-switch-intent"
  switched=true
  systemctl start nginx >/dev/null 2>&1
  _required_11=$(systemctl is-active nginx)
  [[ ${_required_11} == active ]]
  public_headers=$(mktemp /tmp/sub2api-public-expose.XXXXXX)
  public_verified=false
  for _ in {1..30}; do
    : > "$public_headers"
    if public_http_code=$(curl -sS --resolve "$domain:443:$direct_ip" -D "$public_headers" -o /dev/null -w '%{http_code}' -H 'Connection: close' "https://$domain/health" 2>/dev/null) && [[ $public_http_code == 200 ]] &&
       assert_http_header_equals "$public_headers" X-Sub2API-Instance "$candidate_instance_id"; then
      public_verified=true
      break
    fi
    sleep 1
  done
  [[ $public_verified == true ]]
  if ! write_release_activation_marker "$candidate_container" "$candidate_instance_id" .sub2api-channel-monitor-public-ready; then
    printf 'channel_monitor_public_ready_marker_failed=%s\n' "$RELEASE_ACTIVATION_MARKER_FAILURE_REASON" >&2
    exit 1
  fi
  printf 'public_traffic_enabled=true\n'
  printf 'nginx_reload=pass\n'
  printf 'new_active_container=%s\n' "$candidate_container"
  printf 'new_active_port=%s\n' "$candidate_port"
  printf 'previous_container=%s\n' "$active_container"
  printf 'previous_port=%s\n' "$active_port"
  exit 0
fi
printf 'phase=candidate\nroute_port=%s\nprevious_port=%s\n' "$candidate_port" "$active_port" > "$state_dir/route-switch-intent.tmp"
chmod 600 "$state_dir/route-switch-intent.tmp"
mv -T -- "$state_dir/route-switch-intent.tmp" "$state_dir/route-switch-intent"
upstream_tmp="$managed_upstream.tmp.$$"
printf 'upstream sub2api_release_backend {\n    server 127.0.0.1:%s;\n    keepalive 128;\n}\n' "$candidate_port" > "$upstream_tmp"
chmod 600 "$upstream_tmp"
mv -T -- "$upstream_tmp" "$managed_upstream"
switched=true
nginx -t >/dev/null 2>&1
if [[ $deployment_mode == blue-green ]]; then
  systemctl reload nginx >/dev/null 2>&1
else
  systemctl start nginx >/dev/null 2>&1
fi
_required_12=$(systemctl is-active nginx)
[[ ${_required_12} == active ]]
grep -Fq "server 127.0.0.1:$candidate_port;" "$managed_upstream"
public_headers=$(mktemp /tmp/sub2api-public-expose.XXXXXX)
public_verified=false
for _ in {1..30}; do
  : > "$public_headers"
  if public_http_code=$(curl -sS --resolve "$domain:443:$direct_ip" -D "$public_headers" -o /dev/null -w '%{http_code}' -H 'Connection: close' "https://$domain/health" 2>/dev/null) && [[ $public_http_code == 200 ]] && assert_http_header_equals "$public_headers" X-Sub2API-Instance "$candidate_instance_id"; then
    public_verified=true
    break
  fi
  sleep 1
done
[[ $public_verified == true ]]
slot_tmp="$active_slot_file.tmp.$$"
printf 'container=%s\nport=%s\nimage_id=%s\nrelease_id=%s\n' "$candidate_container" "$candidate_port" "$candidate_image_id" "$release_id" > "$slot_tmp"
chmod 600 "$slot_tmp"
mv -T -- "$slot_tmp" "$active_slot_file"
printf 'phase=candidate\nroute_port=%s\nprevious_port=%s\n' "$candidate_port" "$active_port" > "$state_dir/route-switched.tmp"
chmod 600 "$state_dir/route-switched.tmp"
mv -T -- "$state_dir/route-switched.tmp" "$state_dir/route-switched"
printf 'public_traffic_enabled=true\n'
printf 'nginx_reload=pass\n'
printf 'new_active_container=%s\n' "$candidate_container"
printf 'new_active_port=%s\n' "$candidate_port"
printf 'previous_container=%s\n' "$active_container"
printf 'previous_port=%s\n' "$active_port"

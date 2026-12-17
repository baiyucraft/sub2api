#!/usr/bin/env bash
set -Eeuo pipefail

release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
source /opt/sub2api/releases/.active-release/assets/context.sh
source "$assets_dir/nginx-ingress-contract.sh"
exec 8>/run/lock/sub2api-production-release.lock
flock -n 8
deploy_dir=${DEPLOY_DIR:-/opt/sub2api}
managed_upstream=${NGINX_MANAGED_UPSTREAM:-/etc/nginx/conf.d/sub2api-release-upstream.conf}
[[ ! -e $release_dir/.consumed ]]
[[ -f /opt/sub2api/active-app && ! -L /opt/sub2api/active-app ]]
active_container=$(sed -n 's/^container=//p' /opt/sub2api/active-app)
active_port=$(sed -n 's/^port=//p' /opt/sub2api/active-app)
active_instance_id=$(sed -n 's/^instance_id=//p' /opt/sub2api/active-app)
active_release_id=$(sed -n 's/^release_id=//p' /opt/sub2api/active-app)
if [[ ${blue_green_v1:-false} == true ]]; then
  [[ $active_container == "$candidate_container" && $active_port == "$candidate_port" ]]
  bg_same_record promoted "$release_id" "$(<"$state_dir/bg-candidate-boot")"
  bg_same_record final-verified "$release_id"
  bg_generation "$candidate_container" "$candidate_image_id" >/dev/null
  bg_probe "$candidate_container" "$candidate_instance_id" "$(<"$state_dir/bg-candidate-boot")" | jq -e '.ready and .background_ready and (.draining or .background_failed | not)' >/dev/null
else
  [[ $active_container == sub2api ]]
fi
[[ $active_port == 18080 || $active_port == 18081 ]]
[[ $active_instance_id == "$final_instance_id" ]]
[[ $active_release_id == "$release_id" ]]
_required_1=$(docker inspect -f '{{.Image}}' "$active_container")
[[ ${_required_1} == "$candidate_image_id" ]]
_required_2=$(docker inspect -f '{{.State.Health.Status}}' "$active_container")
[[ ${_required_2} == healthy ]]
health_headers=$(mktemp /tmp/sub2api-consume-health.XXXXXX)
trap 'rm -f "$health_headers"' EXIT
_required_3=$(curl -sS --max-time 15 -D "$health_headers" -o /dev/null -w '%{http_code}' "http://127.0.0.1:${active_port}/health")
[[ ${_required_3} == 200 ]]
assert_http_header_equals "$health_headers" X-Sub2API-Instance "$final_instance_id"
assert_http_header_equals "$health_headers" X-Sub2API-Background-Ready true
grep -Fq "server 127.0.0.1:$active_port;" "$managed_upstream"
_required_4=$(systemctl is-active nginx)
[[ ${_required_4} == active ]]
assert_nginx_ingress_policy
assert_final_compose_closure "$deploy_dir" "$active_port"
if [[ -f $state_dir/route-switched && ! -L $state_dir/route-switched ]]; then
  grep -Fxq "phase=final" "$state_dir/route-switched"
  grep -Fxq "route_port=$active_port" "$state_dir/route-switched"
fi
_required_arg_1=$(date -u +%Y-%m-%dT%H:%M:%SZ)
printf 'release_id=%s\ncandidate_image_id=%s\nconsumed_at=%s\n' "$release_id" "$candidate_image_id" "${_required_arg_1}" > "$active_claim/marker"
chmod 400 "$active_claim/marker"
mv -T -- "$active_claim" "$release_dir/.consumed"
[[ -d $release_dir/.consumed && ! -L $release_dir/.consumed && ! -e $active_claim ]]
printf 'gate_consumed=true\n'
printf 'nginx_ingress_policy=pass\n'

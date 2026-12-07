#!/usr/bin/env bash
set -Eeuo pipefail

release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
source /opt/sub2api/releases/.active-release/assets/context.sh
source "$assets_dir/nginx-ingress-contract.sh"
domain=${PUBLIC_DOMAIN:?PUBLIC_DOMAIN is required}
direct_ip=${DIRECT_IP:?DIRECT_IP is required}
_required_1001=$(docker inspect -f '{{.Image}}' "$candidate_container")
[[ ${_required_1001} == "$candidate_image_id" ]]
_required_1002=$(docker inspect -f '{{.State.Health.Status}}' "$candidate_container")
[[ ${_required_1002} == healthy ]]
_required_1003=$(systemctl is-active nginx)
[[ ${_required_1003} == active ]]
health_headers=$(mktemp /tmp/sub2api-release-health.XXXXXX)
_required_1004=$(curl -sS --resolve "$domain:443:$direct_ip" --max-time 15 -D "$health_headers" -o /dev/null -w '%{http_code}' "https://$domain/health")
[[ ${_required_1004} == 200 ]]
assert_http_header_equals "$health_headers" X-Sub2API-Instance "$candidate_instance_id"
tmp=$(mktemp -d /tmp/sub2api-release-verify.XXXXXX)
chmod 700 "$tmp"
cleanup() { rm -rf "$tmp"; }
trap cleanup EXIT
request_time=$(date +%s)
request_marker="release-$request_time-$RANDOM-$RANDOM"
printf '{"email":"' > "$tmp/body.bin"
dd if=/dev/zero bs=65536 count=33 status=none | tr '\0' 'a' >> "$tmp/body.bin"
printf '%s"BROKEN' "$request_marker" >> "$tmp/body.bin"
_required_1005=$(stat -c %s "$tmp/body.bin")
[[ ${_required_1005} -gt 2097152 ]]
internal_large_code=$(curl -sS --max-time 30 -D "$tmp/large.internal.headers" -o "$tmp/large.internal.body" -w '%{http_code}' -H 'Content-Type: application/json' -H "x_release_probe: $request_marker" --data-binary @"$tmp/body.bin" "http://127.0.0.1:${candidate_port}/api/v1/auth/login" )
[[ $internal_large_code != 000 && $internal_large_code != 413 ]]
grep -Eiq '^x-request-id:' "$tmp/large.internal.headers"
internal_body_sha=$(sha256sum "$tmp/large.internal.body" | awk '{print $1}')
large_code=$(curl -sS --resolve "$domain:443:$direct_ip" --max-time 30 -D "$tmp/large.headers" -o "$tmp/large.body" -w '%{http_code}' -H 'Content-Type: application/json' -H "x_release_probe: $request_marker" --data-binary @"$tmp/body.bin" "https://$domain/api/v1/auth/login" )
[[ $large_code == "$internal_large_code" ]]
grep -Eiq '^x-request-id:' "$tmp/large.headers"
_required_1006=$(sha256sum "$tmp/large.body" | awk '{print $1}')
[[ ${_required_1006} == "$internal_body_sha" ]]
nginx_dump=$(nginx -T 2>&1)
grep -Eq '^[[:space:]]*underscores_in_headers[[:space:]]+on;' <<<"$nginx_dump"
assert_nginx_ingress_policy
critical=$(critical_startup_log_count "$candidate_container" 15m)
[[ $critical == 0 ]]
assert_prompt_audit_disabled
printf 'direct_health=pass\n'
printf 'underscore_header_path=pass\n'
printf 'nginx_ingress_policy=pass\n'
printf 'two_mib_reached_app=pass\n'
printf 'startup_logs=pass\n'

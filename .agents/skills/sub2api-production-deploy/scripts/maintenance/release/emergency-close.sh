#!/usr/bin/env bash
set -Eeuo pipefail

release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
source /opt/sub2api/releases/.active-release/assets/context.sh
if [[ $deployment_mode == downtime ]]; then
  exec 8>/run/lock/sub2api-production-release.lock
  flock -n 8
  [[ ! -e $release_dir/.consumed && ! -L $release_dir/.consumed ]]
  [[ ! -e $release_dir/.recovered && ! -L $release_dir/.recovered ]]
  grep -Fxq "release_id=$release_id" "$active_claim/release_id"
  systemctl stop nginx
  nginx_state=$(sub2api_required_systemctl is-active nginx)
  [[ $nginx_state == inactive ]]
  source "$assets_dir/downtime.sh"
  image=$(docker inspect -f '{{.Image}}' "$candidate_container")
  [[ $image == "$candidate_image_id" ]]
  docker stop -t 60 "$candidate_container" >/dev/null
  assert_no_application_writers
  printf 'ingress_closed=true\n'
  exit 0
fi
domain=${PUBLIC_DOMAIN:?PUBLIC_DOMAIN is required}
direct_ip=${DIRECT_IP:?DIRECT_IP is required}
exec "$assets_dir/rollback-route.sh"

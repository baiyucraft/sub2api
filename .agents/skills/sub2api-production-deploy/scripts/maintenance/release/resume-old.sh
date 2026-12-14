#!/usr/bin/env bash
set -Eeuo pipefail

deploy_dir=${DEPLOY_DIR:-/opt/sub2api}
release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
source /opt/sub2api/releases/.active-release/assets/context.sh
exec 9>/run/lock/sub2api-backup-global.lock
flock -n 9
[[ -d $state_dir && ! -L $state_dir ]]
if [[ $deployment_mode == downtime ]]; then
  source "$assets_dir/freeze-recovery.sh"
  verify_published_freeze
else
  [[ -f $state_dir/SHA256SUMS && ! -L $state_dir/SHA256SUMS ]]
  (cd "$state_dir" && sha256sum --strict -c SHA256SUMS >/dev/null)
fi
old_port=$(sed -n 's/^port=//p' "$state_dir/pre-active-app")
old_instance_id=$(sed -n 's/^instance_id=//p' "$state_dir/pre-active-app")
old_release_id=$(sed -n 's/^release_id=//p' "$state_dir/pre-active-app")
[[ $old_port == 18080 || $old_port == 18081 ]]
[[ -z $old_instance_id || $old_instance_id =~ ^[A-Za-z0-9_.-]{1,128}$ ]]
[[ -z $old_release_id || $old_release_id =~ ^[A-Za-z0-9_.-]{1,128}$ ]]
if [[ $deployment_mode == downtime ]]; then
  source "$assets_dir/downtime.sh"
  cd "$deploy_dir"
  old_image=$(<"$state_dir/pre-image-id")
  empty_plan=false
  if [[ -e $state_dir/migration-committed || -L $state_dir/migration-committed ]]; then
    empty_plan=true
    resume_empty_plan_application
  else
    assert_downtime_unmigrated
  fi
  old_mode=$(assert_sub2api_compose_closure "$deploy_dir" "$old_port" "$old_image" "$old_instance_id")
  nginx -t >/dev/null 2>&1
  nginx_state=$(sub2api_required_systemctl is-active nginx)
  if [[ -e $state_dir/downtime-resume-intent || -L $state_dir/downtime-resume-intent ]]; then
    [[ -f $state_dir/downtime-resume-intent && ! -L $state_dir/downtime-resume-intent ]]
    [[ $(<"$state_dir/downtime-resume-intent") == "$release_id" ]]
    [[ $nginx_state == active || $nginx_state == inactive ]]
  elif [[ -e $state_dir/downtime-drain-intent || -L $state_dir/downtime-drain-intent ]]; then
    # An active master after QUIT may still be draining. It cannot attest
    # that a listener is available, and it must not be forcibly stopped.
    [[ $nginx_state == inactive ]]
  else
    assert_downtime_online
  fi
  old_state=$(docker inspect -f '{{.State.Status}}' "$active_container")
  if [[ $old_state == exited ]]; then
    [[ $nginx_state == inactive ]]
    assert_no_application_writers
    docker start "$active_container" >/dev/null
  else
    [[ $old_state == running ]]
  fi
  for _ in {1..90}; do
    health=$(docker inspect -f '{{.State.Health.Status}}' "$active_container")
    [[ $health == healthy ]] && break
    sleep 2
  done
  [[ $health == healthy ]]
  assert_sub2api_runtime_contract "$active_container" "$old_image" "$old_mode" "$old_port" active_compat
  if [[ $empty_plan == true ]]; then
    assert_empty_plan_rollback
    cmp -s "$state_dir/old-slot" "$active_slot_file"
    if [[ -n $old_instance_id ]]; then
      write_release_activation_marker sub2api "$old_instance_id"
      headers=$(mktemp "$state_dir/.old-health.XXXXXXXX")
      ready=false
      for _ in {1..60}; do
        if curl -fsS --max-time 3 -D "$headers" -o /dev/null "http://127.0.0.1:$old_port/health" &&
           assert_http_header_equals "$headers" X-Sub2API-Instance "$old_instance_id" &&
           assert_http_header_equals "$headers" X-Sub2API-Background-Ready true; then
          ready=true
          break
        fi
        sleep 1
      done
      rm -f -- "$headers"
      [[ $ready == true ]]
    fi
    wait_for_outbox_checkpoint
  else
    assert_downtime_unmigrated
  fi
  printf '%s\n' "$release_id" > "$state_dir/downtime-resume-intent.tmp"
  mv -T -- "$state_dir/downtime-resume-intent.tmp" "$state_dir/downtime-resume-intent"
  if [[ $nginx_state == inactive ]]; then systemctl start nginx; fi
  nginx_state=$(systemctl is-active nginx)
  [[ $nginx_state == active ]]
  printf '%s %s\n' "$release_id" "$old_image" > "$active_claim/downtime-resumed.tmp"
  chmod 400 "$active_claim/downtime-resumed.tmp"
  mv -T -- "$active_claim/downtime-resumed.tmp" "$active_claim/downtime-resumed"
  printf 'old_application_resumed=true\nrunning_image_id=%s\n' "$old_image"
  exit 0
fi
load_release_compose_files "$state_dir"
systemctl stop nginx >/dev/null 2>&1 || true
cd "$deploy_dir"
docker rm -f "$active_container" >/dev/null 2>&1 || true
[[ "$active_container" == sub2api ]] || docker rm -f sub2api >/dev/null 2>&1 || true
install -m 600 "$state_dir/.env" "$deploy_dir/.env"
for compose_file in "${release_compose_files[@]}"; do
  install -m 600 "$state_dir/$compose_file" "$deploy_dir/$compose_file"
done
if [[ " ${release_compose_files[*]} " != *" docker-compose.release-active.yml "* ]]; then
  [[ -f $state_dir/no-release-active-override && ! -L $state_dir/no-release-active-override ]]
  rm -f "$deploy_dir/docker-compose.release-active.yml"
fi
load_release_compose_files "$deploy_dir"
resume_base_compose_json=$(docker compose "${release_compose_args[@]}" config --format json)
resume_network_mode=$(sub2api_compose_network_mode "$resume_base_compose_json" "$old_port")
resume_override_tmp="$deploy_dir/docker-compose.release-active.yml.resume.$$"
write_release_active_override "$resume_override_tmp" "$(<"$state_dir/pre-image-id")" "$old_instance_id" "$old_port" "$resume_network_mode"
chmod 600 "$resume_override_tmp"
mv -T -- "$resume_override_tmp" "$deploy_dir/docker-compose.release-active.yml"
env_tmp="$deploy_dir/.env.resume.$$"
awk '!/^(COMPOSE_FILE|SUB2API_RELEASE_IMAGE|BIND_HOST|SERVER_PORT)=/' "$deploy_dir/.env" > "$env_tmp"
_required_arg_1=$(release_compose_value_with_active_override)
printf 'COMPOSE_FILE=%s\n' "${_required_arg_1}" >> "$env_tmp"
printf 'SUB2API_RELEASE_IMAGE=%s\nBIND_HOST=127.0.0.1\nSERVER_PORT=%s\n' "$(<"$state_dir/pre-image-id")" "$old_port" >> "$env_tmp"
chmod --reference="$deploy_dir/.env" "$env_tmp"
mv -T -- "$env_tmp" "$deploy_dir/.env"
load_release_compose_files "$deploy_dir"
compose_image=$(docker compose "${release_compose_args[@]}" config --format json | jq -r '.services.sub2api.image // empty')
[[ -n $compose_image ]]
_required_1=$(docker image inspect -f '{{.Id}}' "$compose_image")
[[ ${_required_1} == "$(<"$state_dir/pre-image-id")" ]]
_required_2=$(assert_sub2api_compose_closure "$deploy_dir" "$old_port" "$(<"$state_dir/pre-image-id")" "$old_instance_id")
[[ ${_required_2} == "$resume_network_mode" ]]
docker compose "${release_compose_args[@]}" up -d --no-deps --force-recreate sub2api >/dev/null 2>&1
for _ in {1..90}; do
  _required_3=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' sub2api)
  [[ ${_required_3} == healthy ]] && break
  sleep 2
done
assert_sub2api_runtime_contract sub2api "$(<"$state_dir/pre-image-id")" "$resume_network_mode" "$old_port"
_required_4=$(docker inspect -f '{{.State.Health.Status}}' sub2api)
[[ ${_required_4} == healthy ]]
systemctl start nginx
slot_tmp="$active_slot_file.tmp.$$"
_required_arg_2=$(docker inspect -f '{{.Image}}' sub2api)
printf 'container=sub2api\nport=%s\nimage_id=%s\nrelease_id=%s\ninstance_id=%s\n' "$old_port" "${_required_arg_2}" "$old_release_id" "$old_instance_id" > "$slot_tmp"
chmod 600 "$slot_tmp"
mv -T -- "$slot_tmp" "$active_slot_file"
printf 'old_application_resumed=true\n'
_required_arg_3=$(docker inspect -f '{{.Image}}' sub2api)
printf 'running_image_id=%s\n' "${_required_arg_3}"

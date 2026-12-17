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
  billing_restore_sha256=${1:-}
  [[ $# == 0 || ( $# == 1 && $billing_restore_sha256 =~ ^[a-f0-9]{64}$ && $context_profile -ge 297 ) ]]
  if [[ -n $billing_restore_sha256 ]]; then
    billing_private_file "$state_dir/billing-review-required"
    [[ -f $state_dir/downtime-stop-intent && ! -L $state_dir/downtime-stop-intent &&
       ! -e $state_dir/billing-ordinary-to-managed-intent && ! -L $state_dir/billing-ordinary-to-managed-intent ]]
  fi
  domain=${PUBLIC_DOMAIN:?PUBLIC_DOMAIN is required}
  direct_ip=${DIRECT_IP:?DIRECT_IP is required}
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
  nginx -t >/dev/null 2>&1 || downtime_failure 78 nginx_config_failed
  ingress_check=verify
  if [[ -e $state_dir/downtime-resume-intent || -L $state_dir/downtime-resume-intent ]]; then
    [[ -f $state_dir/downtime-resume-intent && ! -L $state_dir/downtime-resume-intent ]]
    [[ $(<"$state_dir/downtime-resume-intent") == "$release_id" ]]
    nginx_state=$(downtime_nginx_state) || downtime_probe_failure "$?" 71 nginx_unknown
    [[ $nginx_state == active || $nginx_state == inactive ]] || downtime_failure 71 nginx_unknown
    ingress_check=reopen
    if [[ $nginx_state == inactive ]]; then assert_downtime_drain_intent reopen; fi
  elif [[ -e $state_dir/downtime-drain-intent || -L $state_dir/downtime-drain-intent ]]; then
    wait_for_downtime_ingress resume
    nginx_state=inactive
    verify_published_freeze
    if [[ $empty_plan == false ]]; then assert_downtime_unmigrated; else assert_empty_plan_rollback; fi
  else
    assert_downtime_online
    nginx_state=active
  fi
  running_runtime=$(downtime_runtime) || downtime_probe_failure "$?" 72 application_unknown
  assert_downtime_generation "$running_runtime" || downtime_failure 73 generation_changed
  running_id=${running_runtime%% *}
  if [[ $running_runtime == *' exited' ]]; then
    [[ $nginx_state == inactive ]] || downtime_failure 73 nginx_state_changed
    assert_no_application_writers || downtime_probe_failure "$?" 76 application_writers_unproven
    current_nginx=$(downtime_nginx_state) || downtime_probe_failure "$?" 71 nginx_unknown
    [[ $current_nginx == inactive ]] || downtime_failure 73 nginx_state_changed
    assert_downtime_drain_intent "$ingress_check" || downtime_failure 73 drain_intent_changed
    if [[ $empty_plan == false ]]; then
      assert_downtime_unmigrated
      if [[ -e $state_dir/downtime-stop-intent || -L $state_dir/downtime-stop-intent ]]; then
        downtime_stop_identity >/dev/null || downtime_failure 75 application_stop_unconfirmed
      fi
    else
      assert_empty_plan_rollback
    fi
    exited_runtime=$running_runtime
    current=$(downtime_runtime) || downtime_probe_failure "$?" 72 application_unknown
    [[ $current == "$exited_runtime" ]] || downtime_failure 73 generation_changed
    assert_legacy_handoff managed-to-ordinary || downtime_failure 76 application_writers_unproven
    printf '%s %s\n' "$release_id" "${exited_runtime% *}" > "$state_dir/downtime-restart-intent.tmp"
    mv -T -- "$state_dir/downtime-restart-intent.tmp" "$state_dir/downtime-restart-intent"
    docker start "$running_id" >/dev/null || downtime_failure 77 application_unhealthy
    running_runtime=$(downtime_runtime) || downtime_probe_failure "$?" 72 application_unknown
    [[ $running_runtime == "$running_id "*' running' && ${running_runtime% *} != "${exited_runtime% *}" ]] &&
      assert_downtime_generation "$running_runtime" started || downtime_failure 73 generation_changed
  fi
  printf '%s %s\n' "$release_id" "${running_runtime% *}" > "$state_dir/downtime-resume-generation.tmp"
  mv -T -- "$state_dir/downtime-resume-generation.tmp" "$state_dir/downtime-resume-generation"
  health_deadline=$((SECONDS + 180))
  while :; do
    health=$(downtime_probe docker inspect -f '{{.State.Health.Status}}' "$running_id") || downtime_probe_failure "$?" 72 application_unknown
    [[ $health == healthy ]] && break
    (( SECONDS < health_deadline )) || downtime_failure 77 application_unhealthy
    sleep 2
  done
  assert_sub2api_runtime_contract "$active_container" "$old_image" "$old_mode" "$old_port" active_compat
  if [[ $empty_plan == true ]]; then
    assert_empty_plan_rollback
    cmp -s "$state_dir/old-slot" "$active_slot_file"
    if [[ -n $old_instance_id ]]; then write_release_activation_marker "$active_container" "$old_instance_id"; fi
  fi
  headers=$(mktemp "$state_dir/.old-health.XXXXXXXX")
  trap 'rm -f -- "$headers"' EXIT
  check_resume_readiness
  restore_billing_restart "$running_id" || downtime_failure 76 application_writers_unproven
  if [[ $empty_plan == false ]]; then assert_downtime_unmigrated; else assert_empty_plan_rollback; fi
  assert_no_application_writers "$running_id" || downtime_probe_failure "$?" 76 application_writers_unproven
  if [[ $nginx_state == inactive || -e $state_dir/downtime-drain-intent || -L $state_dir/downtime-drain-intent ]]; then
    assert_downtime_drain_intent "$ingress_check" || downtime_failure 73 drain_intent_changed
    if [[ $nginx_state == inactive ]]; then wait_for_downtime_ingress "$ingress_check"; fi
  fi
  nginx -t >/dev/null 2>&1 || downtime_failure 78 nginx_config_failed
  current_nginx=$(downtime_nginx_state) || downtime_probe_failure "$?" 71 nginx_unknown
  [[ $current_nginx == "$nginx_state" ]] || downtime_failure 73 nginx_state_changed
  downtime_old_http_ready "$headers" "http://127.0.0.1:$old_port/health" || downtime_failure 80 background_not_ready
  assert_resume_runtime
  printf '%s\n' "$release_id" > "$state_dir/downtime-resume-intent.tmp"
  mv -T -- "$state_dir/downtime-resume-intent.tmp" "$state_dir/downtime-resume-intent"
  if [[ $nginx_state == inactive ]]; then systemctl start nginx || downtime_failure 78 nginx_start_failed; fi
  nginx_state=$(downtime_nginx_state) || downtime_probe_failure "$?" 78 nginx_start_failed
  [[ $nginx_state == active ]] || downtime_failure 78 nginx_start_failed
  downtime_old_http_ready "$headers" "https://$domain/health" --resolve "$domain:443:$direct_ip" || downtime_failure 82 ingress_unconfirmed
  assert_resume_runtime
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

#!/usr/bin/env bash
set -Eeuo pipefail
# Release profile allowlist: (182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286)

release_dir=${RELEASE_DIR:?RELEASE_DIR is required}
[[ $release_dir =~ ^/opt/sub2api/releases/(([1-9][0-9]{2,8})-([0-9a-f]{12})-[0-9]+-[0-9a-f]{8})$ ]] || return 1
release_id=${BASH_REMATCH[1]}
context_profile=${BASH_REMATCH[2]}
context_commit_prefix=${BASH_REMATCH[3]}
if (( context_profile <= 286 )); then
  case "$context_profile" in
    182|187|191|192|194|195|197|198|199|202|206|207|208|209|210|212|213|215|232|233|234|235|236|237|238|239|240|241|242|243|244|245|246|247|248|249|250|251|252|253|254|255|256|257|258|259|260|261|262|263|264|265|266|267|268|269|270|271|272|273|274|275|276|277|278|279|280|281|282|283|284|285|286) ;;
    *) return 1 ;;
  esac
fi
[[ -d $release_dir && ! -L $release_dir ]] || return 1
[[ -f $release_dir/.prepared && ! -L $release_dir/.prepared ]] || return 1
active_claim=${ACTIVE_CLAIM:-/opt/sub2api/releases/.active-release}
[[ $active_claim == /opt/sub2api/releases/.active-release || $active_claim == "$release_dir/.consumed" ||
   ($active_claim == "$release_dir/.recovered" && -n ${RECOVERY_ASSETS_DIR:-}) ]] || return 1
[[ -d $active_claim && ! -L $active_claim ]] || return 1
grep -Fxq "release_id=$release_id" "$active_claim/release_id" || return 1
unset recovery_drill_context_verified release_profile_contract_verified
if [[ -n ${RECOVERY_DRILL_AUTHORIZATION:-} ]]; then
  [[ -n ${RECOVERY_ASSETS_DIR:-} && ${RECOVERY_DRILL_MODE:-} == 1 ]] || return 1
  [[ ! -e $active_claim/gate.json && ! -L $active_claim/gate.json ]] || return 1
  _required_1001=$(stat -c '%u:%g:%a:%h' "$active_claim/drill-metadata.json") || return 1
  [[ -f $active_claim/drill-metadata.json && ! -L $active_claim/drill-metadata.json && ${_required_1001} == 0:0:400:1 ]] || return 1
else
  [[ -f $active_claim/gate.json && ! -L $active_claim/gate.json ]] || return 1
fi
(cd "$active_claim" && sha256sum -c CLAIM_SHA256SUMS >/dev/null) || return 1
assets_dir="$active_claim/assets"
if [[ -n ${RECOVERY_ASSETS_DIR:-} ]]; then
  [[ -n ${RECOVERY_HELPER_BUNDLE_SHA256:-} && $RECOVERY_HELPER_BUNDLE_SHA256 =~ ^[0-9a-f]{64}$ ]] || return 1
  recovery_assets=$RECOVERY_ASSETS_DIR
  _required_1002=$(realpath -e -- "$recovery_assets") || return 1
  [[ -d $recovery_assets && ! -L $recovery_assets && ${_required_1002} == "$recovery_assets" ]] || return 1
  _required_1003=$(stat -c '%u:%g:%a' "$recovery_assets") || return 1
  [[ ${_required_1003} == 0:0:700 ]] || return 1
  recovery_authorization=${RECOVERY_HELPER_GATE:-$active_claim/gate.json}
  recovery_signature=${RECOVERY_HELPER_SIGNATURE:-$active_claim/gate.sig}
  if [[ -n ${RECOVERY_DRILL_AUTHORIZATION:-} ]]; then
    # This distinct domain only permits executing the reviewed helper closure
    # inside a proven offline private-user Guest. It asserts no VM Gate pass.
    [[ ${RECOVERY_DRILL_MODE:-} == 1 && ${RECOVERY_FULL_DRILL_ID:-} =~ ^full-dr-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$ ]] || return 1
    recovery_authorization=$RECOVERY_DRILL_AUTHORIZATION
    _required_1004=$(stat -c '%u:%g:%a:%h' "$recovery_authorization") || return 1
    [[ -f $recovery_authorization && ! -L $recovery_authorization && ${_required_1004} == 0:0:400:1 ]] || return 1
    recovery_trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
    [[ -f $recovery_trust && ! -L $recovery_trust ]] || return 1
    # Authenticate the separate envelope before sourcing either shell guard
    # or Python verifier. No Gate signer or fake evidence is involved.
    /usr/bin/python3 -B -I - "$recovery_authorization" "$recovery_trust" "$recovery_assets" <<'PY'
import base64, hashlib, json, pathlib, sys
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
def unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out: raise SystemExit('duplicate authorization field')
        out[key] = value
    return out
root = pathlib.Path(sys.argv[3])
envelope = json.loads(pathlib.Path(sys.argv[1]).read_bytes(), object_pairs_hook=unique)
assert set(envelope) == {'payload', 'signature'}
payload, signature = envelope['payload'], envelope['signature']
assert payload['type'] == 'sub2api-isolated-recovery-authorization'
assert payload['intended_use'] == 'offline-full-dr-only'
assert set(signature) == {'algorithm', 'key_sha256', 'value'} and signature['algorithm'] == 'Ed25519'
trust = pathlib.Path(sys.argv[2]).read_bytes()
assert hashlib.sha256(trust).hexdigest() == signature['key_sha256'] == payload['trusted_public_key_sha256']
key = serialization.load_pem_public_key(trust)
assert isinstance(key, Ed25519PublicKey)
raw = base64.b64decode(signature['value'], validate=True)
assert len(raw) == 64 and base64.b64encode(raw).decode() == signature['value']
key.verify(raw, json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode())
for name, field in (('recovery-isolation.sh', 'isolation_guard_sha256'), ('full_recovery_drill_authorization.py', 'verifier_sha256')):
    file = root / name
    assert file.is_file() and not file.is_symlink() and file.stat().st_nlink == 1
    assert hashlib.sha256(file.read_bytes()).hexdigest() == payload[field]
PY
    [[ $? == 0 ]] || return 1
    source "$recovery_assets/recovery-isolation.sh" || return 1
    recovery_drill_assert_isolated "$RECOVERY_HELPER_BUNDLE_SHA256" || return 1
    /usr/bin/python3 -B -I "$recovery_assets/full_recovery_drill_authorization.py" \
      --authorization "$recovery_authorization" --trust "$recovery_trust" \
      --bundle "$recovery_assets" --drill-id "$RECOVERY_FULL_DRILL_ID" \
      --release-id "$release_id" --expected-bundle "$RECOVERY_HELPER_BUNDLE_SHA256" \
      --context "$active_claim/drill-metadata.json" || return 1
    recovery_drill_context_verified=1
  else
  for recovery_file in "$recovery_authorization" "$recovery_signature"; do
    _required_1005=$(stat -c '%u:%g:%a:%h' "$recovery_file") || return 1
    [[ -f $recovery_file && ! -L $recovery_file && ${_required_1005} == 0:0:400:1 ]] || return 1
  done
  recovery_trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
  [[ -f $recovery_trust && ! -L $recovery_trust ]] || return 1
  openssl pkeyutl -verify -pubin -inkey "$recovery_trust" -rawin \
    -in "$recovery_authorization" -sigfile "$recovery_signature" >/dev/null 2>&1 || return 1
  _required_1006=$(jq -er '.manifest.recovery_helper_bundle_sha256' "$recovery_authorization") || return 1
  [[ ${_required_1006} == "$RECOVERY_HELPER_BUNDLE_SHA256" ]] || return 1
  recovery_verifier_sha=$(jq -er '.manifest.release_asset_sha256[".agents/skills/sub2api-production-deploy/scripts/release/recovery_bundle.py"]' "$recovery_authorization") || return 1
  [[ $recovery_verifier_sha =~ ^[0-9a-f]{64}$ && -f $recovery_assets/recovery_bundle.py && ! -L $recovery_assets/recovery_bundle.py ]] || return 1
  _required_1007=$(sha256sum "$recovery_assets/recovery_bundle.py" | awk '{print $1}') || return 1
  [[ ${_required_1007} == "$recovery_verifier_sha" ]] || return 1
  python3 "$recovery_assets/recovery_bundle.py" --verify "$recovery_assets" \
    --expected "$RECOVERY_HELPER_BUNDLE_SHA256" --gate "$recovery_authorization" >/dev/null || return 1
  fi
  if [[ $active_claim == "$release_dir/.recovered" ]]; then
    [[ ! -e /opt/sub2api/releases/.active-release && ! -L /opt/sub2api/releases/.active-release ]] || return 1
    [[ -f $active_claim/marker && ! -L $active_claim/marker ]] || return 1
    grep -Fxq "release_id=$release_id" "$active_claim/marker" || return 1
  fi
  assets_dir=$recovery_assets
fi
source "$assets_dir/compose-contract.sh" || return 1
if [[ -n ${RECOVERY_DRILL_AUTHORIZATION:-} ]]; then
  [[ ${recovery_drill_context_verified:-} == 1 ]] || return 1
  # These are explicitly authorized offline source metadata, never a Gate or
  # a candidate archive. The formal restore path only uses the old image.
  candidate_image_id=$(jq -er '.candidate_image_id' "$active_claim/drill-metadata.json") || return 1
  candidate_archive_sha=$(jq -er '.archive_sha256' "$active_claim/drill-metadata.json") || return 1
  commit=$(jq -er '.commit_sha' "$active_claim/drill-metadata.json") || return 1
  profile=$(jq -er '.profile' "$active_claim/drill-metadata.json") || return 1
  version=$(jq -er '.version' "$active_claim/drill-metadata.json") || return 1
  [[ -z ${DEPLOYMENT_MODE:-} || $DEPLOYMENT_MODE == downtime ]] || return 1
  deployment_mode=downtime
  manifest_schema=2
  migrations=()
else
candidate_image_id=$(jq -er '.evidence.candidate_image_id' "$active_claim/gate.json") || return 1
candidate_archive_sha=$(jq -er '.evidence.candidate_archive_sha256' "$active_claim/gate.json") || return 1
commit=$(jq -er '.manifest.commit_sha' "$active_claim/gate.json") || return 1
profile=$(jq -er '.manifest.profile' "$active_claim/gate.json") || return 1
version=$(jq -er '.manifest.version' "$active_claim/gate.json") || return 1
deployment_mode=$(jq -er '.manifest.deployment_mode' "$active_claim/gate.json") || return 1
[[ -z ${DEPLOYMENT_MODE:-} || $DEPLOYMENT_MODE == "$deployment_mode" ]] || return 1
[[ $deployment_mode == blue-green || $deployment_mode == downtime ]] || return 1
manifest_schema=$(jq -er '.manifest.schema' "$active_claim/gate.json") || return 1
if (( context_profile > 286 )); then
  [[ $profile == "$context_profile" && $commit == "$context_commit_prefix"* ]] || return 1
  [[ $deployment_mode == downtime || ( $context_profile -ge 297 && $deployment_mode == blue-green ) ]] || return 1
  jq -e --arg id "$release_id" '.manifest.release_id == $id' "$active_claim/gate.json" >/dev/null || return 1
  source "$active_claim/assets/profile-contract.sh" || return 1
  validate_release_profile_contract "$active_claim/gate.json" "$active_claim/profile-contract.json" "$profile" || return 1
  release_profile_contract_verified=1
fi
if [[ $manifest_schema == 2 ]]; then
  migration_inventory=$(jq -r '.evidence.migration_evidence.pending[]?.filename' "$active_claim/gate.json") || return 1
  migrations=()
  if [[ -n $migration_inventory ]]; then mapfile -t migrations <<<"$migration_inventory" || return 1; fi
else
  migration_inventory=$(jq -r '.manifest.migrations[]' "$active_claim/gate.json") || return 1
  migrations=()
  if [[ -n $migration_inventory ]]; then mapfile -t migrations <<<"$migration_inventory" || return 1; fi
fi
fi
candidate_tag="sub2api:baiyu-$version-$commit"
[[ $candidate_image_id =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
[[ $candidate_archive_sha =~ ^[0-9a-f]{64}$ ]] || return 1
[[ $commit =~ ^[0-9a-f]{40}$ ]] || return 1
if [[ $manifest_schema != 2 ]]; then [[ ${#migrations[@]} -gt 0 ]] || return 1; fi
grep -Fxq "release_id=$release_id" "$release_dir/.prepared" || return 1
grep -Fxq "candidate_image_id=$candidate_image_id" "$release_dir/.prepared" || return 1
_required_1008=$(docker image inspect -f '{{.Id}}' "$candidate_image_id") || return 1
[[ ${_required_1008} == "$candidate_image_id" ]] || return 1
state_dir="/opt/sub2api/backups/release-state/$release_id"

# Production is allowed to have two application slots during a graceful
# release.  The active slot is recorded outside the release claim so a
# subsequent release can select the opposite loopback port without relying on
# a floating Docker tag or a hard-coded container name.
active_slot_file=${ACTIVE_SLOT_FILE:-/opt/sub2api/active-app}
active_container=sub2api
active_port=18080
active_instance_id=
active_release_id=
if [[ -f $active_slot_file && ! -L $active_slot_file ]]; then
  _required_1009=$(grep -c '^container=' "$active_slot_file") || return 1
  [[ ${_required_1009} == 1 ]] || return 1
  _required_1010=$(grep -c '^port=' "$active_slot_file") || return 1
  [[ ${_required_1010} == 1 ]] || return 1
  parsed_container=
  parsed_port=
  while IFS='=' read -r key value; do
    case "$key" in
      container) [[ $value =~ ^[a-zA-Z0-9_.-]{1,80}$ ]] || return 1; parsed_container=$value ;;
      port) [[ $value == 18080 || $value == 18081 ]] || return 1; parsed_port=$value ;;
      instance_id) [[ -z $value || $value =~ ^[a-zA-Z0-9_.-]{1,128}$ ]] || return 1; active_instance_id=$value ;;
      release_id) [[ -z $value || $value =~ ^[a-zA-Z0-9_.-]{1,128}$ ]] || return 1; active_release_id=$value ;;
    esac
  done < "$active_slot_file"
  [[ -n $parsed_container && -n $parsed_port ]] || return 1
  if (( ${context_profile:-0} >= 297 )); then
    [[ $(grep -c '^release_id=' "$active_slot_file") -le 1 && $(grep -c '^instance_id=' "$active_slot_file") -le 1 ]] || return 1
    if [[ -n $active_release_id || -n $active_instance_id ]]; then
      [[ -n $active_release_id && ( $active_instance_id == "$active_release_id-active" || $active_instance_id == "$active_release_id-candidate" ) ]] || return 1
    fi
  fi
  active_container=$parsed_container
  active_port=$parsed_port
elif [[ -e $active_slot_file || -L $active_slot_file ]]; then
  exit 1
fi
final_instance_id="$release_id-active"
if [[ $deployment_mode == downtime ]]; then
  candidate_port=$active_port
  candidate_container=sub2api
  candidate_instance_id=$final_instance_id
else
  candidate_port=18081
  [[ $active_port == 18081 ]] && candidate_port=18080
  candidate_container="sub2api-candidate-$release_id"
  candidate_instance_id="$release_id-candidate"
  if [[ -f $state_dir/candidate-app && ! -L $state_dir/candidate-app ]]; then
    while IFS='=' read -r key value; do
      case "$key" in
        container) [[ $value =~ ^sub2api-candidate-[a-zA-Z0-9_.-]+$ ]] && candidate_container=$value ;;
        port) [[ $value == 18080 || $value == 18081 ]] && candidate_port=$value ;;
        instance_id) [[ $value =~ ^[a-zA-Z0-9_.-]{1,128}$ ]] && candidate_instance_id=$value ;;
      esac
    done < "$state_dir/candidate-app"
  fi
fi
[[ $candidate_container =~ ^[a-zA-Z0-9_.-]{1,100}$ ]] || return 1
[[ $candidate_instance_id =~ ^[a-zA-Z0-9_.-]{1,128}$ ]] || return 1
[[ $final_instance_id =~ ^[a-zA-Z0-9_.-]{1,128}$ ]] || return 1
blue_green_v1=false
if (( context_profile >= 297 )); then
  source "$assets_dir/slot-identity.sh" || return 1
  source "$assets_dir/rollback-input.sh" || return 1
  bg_downtime_slot "$active_container" "$active_instance_id" || return 1
fi
if [[ $deployment_mode == blue-green && $context_profile -ge 297 ]]; then
  [[ $candidate_container == "sub2api-candidate-$release_id" && $candidate_instance_id == "$release_id-candidate" ]] || return 1
  [[ -n $active_instance_id && -f $active_slot_file && ! -L $active_slot_file ]] || return 1
  [[ -f $assets_dir/blue-green.sh && ! -L $assets_dir/blue-green.sh ]] || return 1
  source "$assets_dir/blue-green.sh" || return 1
  blue_green_v1=true
  final_instance_id=$candidate_instance_id
  if [[ -d $release_dir/.consumed && $active_claim == "$release_dir/.consumed" && $active_container == "$candidate_container" ]]; then
    candidate_port=$active_port
  fi
fi

release_redis_password() {
  release_redis_argument requirepass
}

release_redis_argument() {
  local option=$1
  [[ $option == requirepass || $option == appendonly ]] || return 1
  docker inspect sub2api-redis | jq -er --arg option "$option" '
    def argv: if . == null then [] elif type == "array" and all(.[]; type == "string") then . else error("invalid Redis argv") end;
    select(type == "array" and length == 1) | .[0].Config
    | ((.Entrypoint | argv) + (.Cmd | argv)) as $args
    | def argument($name):
        [range(0; $args|length) as $i | $args[$i] as $arg
         | if ($arg|ascii_downcase) == $name then $args[$i+1]
           elif ($arg|ascii_downcase|startswith($name+"=")) then $arg[($name|length)+1:]
           else empty end
         | if type == "string" and length > 0 and (startswith("--")|not) and
              (test("[\r\n\u0000]")|not) then . else error("invalid Redis option") end]
        | if $name == "--appendonly" then map(ascii_downcase) else . end
        | unique | if length == 1 then .[0] elif length == 0 and $name == "--appendonly" then "no"
                   else error("missing or conflicting Redis option") end;
    argument("--requirepass") as $password | argument("--appendonly") as $aof
    | select($aof == "yes" or $aof == "no")
    | if $option == "requirepass" then $password else $aof end
  ' 2>/dev/null
}

application_connection_count() {
  local container=${1:?container is required}
  shift
  local mode port=8080 hex
  mode=$("$@" docker inspect -f '{{.HostConfig.NetworkMode}}' "$container") || return $?
  [[ -n $mode ]] || return 1
  if [[ $mode == host ]]; then
    if [[ $container == "$active_container" ]]; then port=$active_port; else port=$candidate_port; fi
    [[ $port == 18080 || $port == 18081 ]] || return 1
  fi
  printf -v hex '%04X' "$port" || return 1
  "$@" docker exec "$container" awk -v port=":$hex" 'FNR==1 {if ($2!="local_address") exit 1; headers++; next} $2 ~ (port "$") && $4=="01" {count++} END {if (headers!=2) exit 1; print count+0}' /proc/net/tcp /proc/net/tcp6
}

critical_startup_log_count() {
  local container=${1:?container is required}
  local since=${2:?log interval is required}
  local startup_logs
  startup_logs=$(docker logs --since "$since" "$container" 2>&1) || return 1
  awk 'tolower($0) ~ /panic|fatal|migration.*(failed|error)|database.*(failed|error)|redis.*(failed|error)/ {count++} END {print count+0}' <<<"$startup_logs"
}

nginx_draining_worker_count() {
  local processes master draining active
  if [[ ${blue_green_v1:-false} == true ]]; then
    processes=$(bg_nginx_workers) || return 1
    read -r master draining active <<<"$processes" || return 1
    [[ -n $active ]] || return 1
    printf '%s\n' "$draining"
    return
  fi
  processes=$("$@" ps -eo args=) || return $?
  awk '$0 == "nginx: worker process is shutting down" {count++} END {print count+0}' <<<"$processes"
}

wait_for_application_drain() {
  local container=${1:?container is required}
  local timeout=${2:?timeout is required}
  local deadline=$((SECONDS + timeout))
  local connections=unknown
  local draining_workers=unknown
  while docker inspect "$container" >/dev/null 2>&1; do
    connections=$(application_connection_count "$container") || { printf 'unknown\n'; return 0; }
    draining_workers=$(nginx_draining_worker_count) || { printf 'unknown\n'; return 0; }
    if [[ $connections == 0 && $draining_workers == 0 ]]; then
      printf '0\n'
      return 0
    fi
    if [[ ! $connections =~ ^[0-9]+$ || ! $draining_workers =~ ^[0-9]+$ ]]; then
      printf 'unknown\n'
      return 0
    fi
    if (( SECONDS >= deadline )); then
      # A zero application connection count is not sufficient while an old
      # Nginx worker is still shutting down.  Returning a distinct timeout
      # keeps callers fail-closed instead of reporting the slot as drained.
      printf 'timeout\n'
      return 0
    fi
    sleep 2
  done
  # A container disappearing before both counters reached zero is an
  # unproven drain, not a successful one.
  printf 'unknown\n'
}

# curl writes response headers with CRLF line endings.  GNU grep -E does not
# interpret \r as a carriage return, so patterns ending in \r? silently reject
# valid headers.  Normalize the file first, then compare the complete value.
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
      # Header names are case-insensitive and proxies may leave optional
      # whitespace around the field value.  Normalize both sides before the
      # single-value assertion so curl/HTTP/1.1 formatting cannot make a
      # valid health response fail closed.
      sub(/^[^:]*:[[:space:]]*/, "")
      gsub(/^[[:space:]]+|[[:space:]]+$/, "")
      value=$0
    }
    END { if (count != 1) exit 1; print value }
  ') || return 1
  [[ -n $actual && $actual != *$'\n'* ]] || return 1
  [[ $actual == "$expected" ]] || return 1
}

release_compose_value_with_active_override() {
  local result= item
  for item in "${release_compose_files[@]}"; do
    [[ $item == docker-compose.release-active.yml ]] && continue
    [[ -z $result ]] && result=$item || result+=":$item"
  done
  [[ -n $result ]] || return 1
  printf '%s:docker-compose.release-active.yml\n' "$result"
}

assert_sub2api_compose_closure() {
  local root=${1:?compose root is required}
  local expected_port=${2:?published port is required}
  local expected_image=${3:?expected image is required}
  local expected_instance=${4-}
  [[ $expected_port == 18080 || $expected_port == 18081 ]] || return 1
  load_release_compose_files "$root" || return 1
  local compose_json compose_image network_mode
  compose_json=$(docker compose "${release_compose_args[@]}" config --format json) || return 1
  compose_image=$(jq -r '.services.sub2api.image // empty' <<<"$compose_json") || return 1
  [[ -n $compose_image ]] || return 1
  local actual_image
  actual_image=$(docker image inspect -f '{{.Id}}' "$compose_image") || return 1
  [[ $actual_image == "$expected_image" ]] || return 1
  network_mode=$(sub2api_compose_network_mode "$compose_json" "$expected_port") || return 1
  assert_sub2api_healthcheck_contract "$compose_json" "$network_mode" "$expected_port" || return 1
  assert_sub2api_observer_storage_contract "$compose_json" || return 1
  local expected_container=sub2api
  if [[ ${context_profile:-0} -ge 297 && $expected_instance == *-candidate ]]; then
    expected_container="sub2api-candidate-${expected_instance%-candidate}"
    bg_downtime_slot "$expected_container" "$expected_instance" || return 1
  fi
  if [[ ${blue_green_v1:-false} == true && $expected_instance == "$candidate_instance_id" ]]; then expected_container=$candidate_container; fi
  jq -e --arg instance "$expected_instance" --arg container "$expected_container" '
    .services.sub2api.container_name == $container and
    (
      $instance == "" or
      (
        .services.sub2api.environment.SUB2API_INSTANCE_ID == $instance and
        .services.sub2api.environment.SUB2API_BACKGROUND_ACTIVATION_FILE == "/app/data/.sub2api-active-instance"
      )
    )
  ' <<<"$compose_json" >/dev/null || return 1
  printf '%s\n' "$network_mode"
}

assert_final_compose_closure() {
  local root=${1:?compose root is required}
  local expected_port=${2:?published port is required}
  assert_sub2api_compose_closure "$root" "$expected_port" "$candidate_image_id" "$final_instance_id" >/dev/null
}

assert_prompt_audit_disabled() {
  if [[ $profile != 194 && $profile != 195 && $profile != 197 && $profile != 198 && $profile != 199 && $profile != 202 && $profile != 206 && $profile != 207 && $profile != 208 && $profile != 209 && $profile != 210 && $profile != 212 && $profile != 213 && $profile != 215 && $profile != 232 && $profile != 233 && $profile != 234 && $profile != 235 && $profile != 236 ]]; then
    printf 'prompt_audit_disabled=not_applicable\n'
    printf 'prompt_audit_jobs=not_applicable\n'
    printf 'prompt_audit_events=not_applicable\n'
    return 0
  fi
  local row
  row=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "
WITH config AS (
  SELECT COALESCE(NULLIF((SELECT value FROM settings WHERE key='prompt_audit_config'), ''), '{}')::jsonb AS value
)
SELECT
  NOT COALESCE((value->>'enabled')::boolean, false)
    AND NOT COALESCE((value->>'blocking_enabled')::boolean, false)
    AND NOT COALESCE((value->>'store_pass_events')::boolean, false)
    AND jsonb_typeof(COALESCE(value->'endpoints', '[]'::jsonb)) = 'array'
    AND jsonb_array_length(COALESCE(value->'endpoints', '[]'::jsonb)) = 0,
  (SELECT COUNT(*) FROM prompt_audit_jobs),
  (SELECT COUNT(*) FROM prompt_audit_events)
FROM config") || return 1
  [[ $row == 't|0|0' ]] || return 1
  printf 'prompt_audit_disabled=true\n' || return 1
  printf 'prompt_audit_jobs=0\n' || return 1
  printf 'prompt_audit_events=0\n'
}

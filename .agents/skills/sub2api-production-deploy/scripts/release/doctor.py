from __future__ import annotations

import hashlib
import pathlib
import os
import shlex
import subprocess
import time
from functools import cached_property
from pathlib import Path

import paramiko
import yaml

from .atomic import read_replaceable_bytes
from .capacity import check_peak_capacity
from .capacity_policy import backup_free_bytes, commit_capacity_v1, rack_free_bytes
from .manifest import RELEASE_ID, _git_output, migration_checksums, sha256_file, validate_commit, validate_image_id
from .migration_planner import discover_migration_catalog
from .environment import DeploymentEnvironment, load_deployment_environment
from .paths import RELEASE_PACKAGE_ROOT, SSH_CONFIG, TRUSTED_VM_PUBLIC_KEY, WORKSPACE
from .profiles import get_profile, requires_profile
from .production_snapshot import runtime_commit_script
from .ssh import KNOWN_HOSTS, SSHRunner
from .worker_errors import DoctorFailure


ROOT = WORKSPACE
TRUSTED_KEY = TRUSTED_VM_PUBLIC_KEY
VALIDATOR = RELEASE_PACKAGE_ROOT / "vm-validate.sh"
GATE_SIGNER = RELEASE_PACKAGE_ROOT / "sign-gate.sh"
DR_SIGNER = RELEASE_PACKAGE_ROOT / "sign-dr-evidence.sh"
NODES = ("local", "vm", "racknerd", "dmit", "backup")
RACKNERD_READONLY_RETRY_DELAYS = (0, 2, 5)


def ensure_version_watchdog(runner: SSHRunner, profile: str | dict, deployment_mode: str) -> None:
    name = profile.get('name') if isinstance(profile, dict) else profile
    if deployment_mode != 'downtime' or not requires_profile(name, 297):
        return
    script = '''set -Eeuo pipefail
timer=sub2api-version-watchdog.timer
enabled=$(systemctl is-enabled "$timer") || [[ $? == 1 && $enabled == disabled ]]
active=$(systemctl is-active "$timer") || [[ $? == 3 && $active == inactive ]]
[[ $enabled == enabled || $enabled == disabled ]]
[[ $active == active || $active == inactive ]]
if [[ $enabled != enabled || $active != active ]]; then
  systemctl start sub2api-version-watchdog.service
  systemctl --quiet enable --now "$timer"
  enabled=$(systemctl is-enabled "$timer")
  active=$(systemctl is-active "$timer")
  [[ $enabled == enabled && $active == active ]]
fi
printf 'version_watchdog_timer=active\\n'
'''
    try:
        target = runner.deployment_environment.direct_route['target_node']
        result = runner.run(target, script, {'version_watchdog_timer'}, timeout=210)
        if result.values != {'version_watchdog_timer': 'active'}:
            raise DoctorFailure('doctor_racknerd_failed')
    except Exception as error:
        raise DoctorFailure('doctor_racknerd_failed', 'version watchdog activation failed') from error


def version_probe_script(profile: dict, trust_sha: str) -> str:
    if not requires_profile(profile.get('name'), 297):
        return ''
    planner = (RELEASE_PACKAGE_ROOT / 'migration_planner.py').read_text(encoding='utf-8')
    watchdog = (RELEASE_PACKAGE_ROOT / 'version_watchdog.py').read_text(encoding='utf-8')
    routes = (profile['public_domain'], profile['direct_public_ip'], profile['relay_public_ip'], trust_sha)
    return f'''for unit in sub2api-version-watchdog.service sub2api-version-watchdog.timer; do
  load_state=$(systemctl show -p LoadState --value "$unit")
  [[ $load_state == loaded ]]
done
slot_release=$(sed -n 's/^release_id=//p' "$active_slot")
if [[ -z $slot_release ]]; then
  [[ $active_container == sub2api && $active_port == 18080 ]]
  printf 'container=sub2api\\nport=18080\\nimage_id=%s\\n' "$active_image" | cmp -s - "$active_slot"
  legacy_mode=$(docker inspect -f '{{{{range .Config.Env}}}}{{{{println .}}}}{{{{end}}}}' "$active_container" | sed -n 's/^SUB2API_RELEASE_MODE=//p')
  [[ -z $legacy_mode ]]
else
  [[ $slot_release =~ ^([1-9][0-9]*)-[0-9a-f]{{12}}-[0-9]+-[0-9a-f]{{8}}$ ]]
  if (( 10#${{BASH_REMATCH[1]}} >= 297 )) || [[ $active_container != sub2api ]]; then
    timer_enabled=$(systemctl is-enabled sub2api-version-watchdog.timer)
    timer_active=$(systemctl is-active sub2api-version-watchdog.timer)
    [[ $timer_enabled == enabled && $timer_active == active ]]
python3 -I -B - <<'SUB2API_VERSION_PROBE'
{planner}
__name__ = 'release_doctor'
{watchdog}
try:
    require(verify(*{routes!r}, plan_migrations) == 'verified', 'release_in_progress')
except Exception:
    raise SystemExit(1) from None
SUB2API_VERSION_PROBE
  fi
fi'''


def import_trusted_host_keys(servers: dict | None = None) -> None:
    if servers is None:
        document = yaml.safe_load(SSH_CONFIG.read_text(encoding="utf-8"))
        servers = document["servers"]
    private_hosts = paramiko.HostKeys()
    if KNOWN_HOSTS.exists():
        private_hosts.load(str(KNOWN_HOSTS))

    missing = []
    for config in servers.values():
        host = str(config["host"])
        port = int(config.get("port", 22))
        candidates = [host] if port == 22 else [f"[{host}]:{port}", host]
        if not private_hosts.lookup(candidates[0]):
            missing.append(candidates)

    if not missing:
        return

    user_hosts = paramiko.HostKeys()
    user_hosts.load(str(pathlib.Path.home() / ".ssh" / "known_hosts"))
    for candidates in missing:
        trusted = next((user_hosts.lookup(candidate) for candidate in candidates if user_hosts.lookup(candidate)), None)
        if not trusted:
            raise RuntimeError("an SSH host key is not present in the trusted user known_hosts file")
        for key_type, key in trusted.items():
            private_hosts.add(candidates[0], key_type, key)
    KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
    private_hosts.save(str(KNOWN_HOSTS))


class ReleaseDoctor:
    def __init__(
        self,
        profile_name: str,
        commit: str | None = None,
        runner: SSHRunner | None = None,
        environment: DeploymentEnvironment | None = None,
    ) -> None:
        self.profile = get_profile(profile_name)
        self.commit = validate_commit(commit) if commit else None
        self.runner = runner
        self.environment = environment or (runner.deployment_environment if runner else None)
        if self.environment is None and os.environ.get("SUB2API_DEPLOYMENT_CONFIG_SHA256"):
            self.environment = load_deployment_environment(SSH_CONFIG)
        elif self.environment is None and SSH_CONFIG.is_file():
            _, self.environment = DeploymentEnvironment.from_file(SSH_CONFIG, required=False)
        if self.environment is not None:
            self.environment.assert_current()
            self.profile.update(self.environment.profile_values())

    def check_local(self) -> dict[str, str]:
        if self.environment is None or not SSH_CONFIG.is_file() or not TRUSTED_KEY.is_file():
            raise RuntimeError("release SSH config or VM trust key is missing")
        self.environment.assert_current()
        import_trusted_host_keys(self.environment.servers)
        status = _git_output(["git", "status", "--porcelain"], cwd=ROOT, text=True)
        if status.strip():
            raise RuntimeError("tracked workspace changes must be committed before deployment")
        origin = _git_output(["git", "remote", "get-url", "origin"], cwd=ROOT, text=True).strip()
        if origin != self.profile["origin"]:
            raise RuntimeError("local origin does not match the release profile")
        if self.commit:
            head = _git_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
            if head != self.commit:
                raise RuntimeError("deployment commit must be the checked-out HEAD")
            _git_output(["git", "merge-base", "--is-ancestor", self.commit, "origin/main"], cwd=ROOT)
        return {"local_ready": "true", "host_keys_ready": "true"}

    def _ssh(self) -> SSHRunner:
        if self.runner is None:
            self.runner = SSHRunner(require_environment=self.environment is not None)
        self.runner.assert_configuration_current()
        return self.runner

    def _run_racknerd_readonly(self, script: str, allowed: set[str], timeout: int) -> dict[str, str]:
        """Retry only the idempotent production-node probe after transport loss."""

        last_error: BaseException | None = None
        for delay in RACKNERD_READONLY_RETRY_DELAYS:
            if delay:
                time.sleep(delay)
            try:
                if self.environment is None:
                    raise RuntimeError("local deployment configuration is required")
                return self._ssh().run(self.environment.direct_route["target_node"], script, allowed, timeout=timeout).values
            except (EOFError, OSError, paramiko.SSHException) as error:
                last_error = error
            except RuntimeError as error:
                # Paramiko reports a channel that vanished before an exit status
                # as -1. Do not retry ordinary non-zero remote command failures.
                if "exit code -1" not in str(error):
                    raise
                last_error = error
        assert last_error is not None
        raise last_error

    def check_peak_capacity(self, run_dir: Path, identifier: str, mode: str) -> dict:
        if self.environment is None:
            raise RuntimeError("local deployment configuration is required")
        return check_peak_capacity(self._ssh(), self.environment, self.profile, run_dir, identifier, mode)

    @cached_property
    def fixed_capacity_reserve(self) -> bool:
        return commit_capacity_v1(self.commit)

    def check_vm(self) -> dict[str, str]:
        if self.environment is None:
            raise RuntimeError("local deployment configuration is required")
        profile = self.profile
        vm_health = self.environment.deployment["vm_health"]
        vm_health_url = shlex.quote(f"http://{vm_health['address']}:{vm_health['port']}/health")
        trust_sha = sha256_file(TRUSTED_KEY)
        validator_sha = sha256_file(VALIDATOR)
        gate_signer_sha = sha256_file(GATE_SIGNER)
        dr_signer_sha = sha256_file(DR_SIGNER)
        script = f"""
set -Eeuo pipefail
for command in docker git jq df openssl sha256sum stat cmp flock python3; do command -v "$command" >/dev/null; done
python3 -c 'import yaml' >/dev/null 2>&1
unit_lock=/usr/local/libexec/.sub2api-release-unit.lock
test -f "$unit_lock"
test ! -L "$unit_lock"
required_value=$(stat -c '%U:%G:%a:%h' "$unit_lock")
test "$required_value" = root:root:600:1
exec 8<>"$unit_lock"
required_value=$(stat -Lc '%U:%G:%a:%h' /proc/self/fd/8)
test "$required_value" = root:root:600:1
flock -s 8
test -d {profile['vm_source']}
test -d {profile['vm_deploy']}
test -d {profile['vm_data']}
test ! -L {profile['vm_source']}
test ! -L {profile['vm_deploy']}
test ! -L {profile['vm_data']}
required_value=$(stat -c '%U:%G:%a' /opt/sub2api-release-signer/vm-gate-ed25519.pem)
test "$required_value" = root:root:600
required_value=$(stat -c '%U:%G:%a' /opt/sub2api-release-signer/vm-gate-ed25519.pub)
test "$required_value" = root:root:644
for asset in /usr/local/libexec/sub2api-vm-validate /usr/local/libexec/sub2api-sign-gate /usr/local/libexec/sub2api-sign-dr-evidence; do
  test -f "$asset"
  test ! -L "$asset"
  required_value=$(stat -c '%U:%G:%a' "$asset")
  test "$required_value" = root:root:700
done
for asset in /opt/sub2api-release-signer/vm-gate-ed25519.pem /opt/sub2api-release-signer/vm-gate-ed25519.pub; do
  test -f "$asset"
  test ! -L "$asset"
done
required_value=$(sha256sum /opt/sub2api-release-signer/vm-gate-ed25519.pub | awk '{{print $1}}')
test "$required_value" = {trust_sha}
required_value=$(sha256sum /usr/local/libexec/sub2api-vm-validate | awk '{{print $1}}')
test "$required_value" = {validator_sha}
required_value=$(sha256sum /usr/local/libexec/sub2api-sign-gate | awk '{{print $1}}')
test "$required_value" = {gate_signer_sha}
required_value=$(sha256sum /usr/local/libexec/sub2api-sign-dr-evidence | awk '{{print $1}}')
test "$required_value" = {dr_signer_sha}
derived_public=$(mktemp)
trap 'rm -f -- "$derived_public"' EXIT
openssl pkey -in /opt/sub2api-release-signer/vm-gate-ed25519.pem -pubout -out "$derived_public"
cmp -s "$derived_public" /opt/sub2api-release-signer/vm-gate-ed25519.pub
required_value=$(docker inspect -f '{{{{.State.Health.Status}}}}' sub2api-dev)
test "$required_value" = healthy
free_bytes=$(df -PB1 /var/lib/docker 2>/dev/null | awk 'NR==2{{print $4}}' || df -PB1 / | awk 'NR==2{{print $4}}')
vm_pg_user=$(docker inspect sub2api-postgres | jq -r '.[0].Config.Env[]? | select(startswith("POSTGRES_USER=")) | ltrimstr("POSTGRES_USER=")' | head -n1)
if [[ ! $vm_pg_user =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then vm_pg_user=sub2api; fi
db_bytes=$(docker exec sub2api-postgres psql -X -A -t -U "$vm_pg_user" -d postgres -c "SELECT pg_database_size('sub2api_dev')" | tr -d '[:space:]')
vm_health_code=$(curl -sS --max-time 10 -o /dev/null -w '%{{http_code}}' {vm_health_url})
test "$vm_health_code" = 200
printf 'vm_ready=true\nvm_free_bytes=%s\nvm_database_bytes=%s\nvm_release_unit_status=verified\n' "$free_bytes" "$db_bytes"
"""
        return self._ssh().run("local_vm", script, {"vm_ready", "vm_free_bytes", "vm_database_bytes", "vm_release_unit_status"}).values

    def _recovery_claim_checks(self, identifier: str) -> tuple[str, str]:
        from .supervisor import _inspect_reconciliation, _json_snapshot, _run_dir

        if not RELEASE_ID.fullmatch(identifier):
            raise ValueError("invalid recovery release ID")
        gate_dir = _run_dir(identifier) / "gate"
        document, gate_bytes = _json_snapshot(gate_dir / "gate.json", required=True)
        signature = read_replaceable_bytes(gate_dir / "gate.sig", max_bytes=64)
        if document is None or len(signature) != 64 or document["manifest"]["release_id"] != identifier:
            raise RuntimeError("recovery doctor original Gate is unproven")
        original_image = document["evidence"]["production_current_image_id"]
        validate_image_id(original_image)

        inspection = _inspect_reconciliation(identifier)
        expected = {
            "release_id": identifier, "decision": "coordinated_restore_required",
            "active_claim": "matching", "runner_exit_proven": True, "runner_alive": False,
            "candidate_exists": "false", "ingress_transaction": "recovery_restored",
            "running_image_id": original_image,
        }
        if any(inspection.get(field) != value for field, value in expected.items()):
            raise RuntimeError("recovery doctor production claim is unproven")
        if (
            _json_snapshot(gate_dir / "gate.json", required=True)[1] != gate_bytes
            or read_replaceable_bytes(gate_dir / "gate.sig", max_bytes=64) != signature
        ):
            raise RuntimeError("recovery doctor original Gate changed")

        return f"""
production_lock=/run/lock/sub2api-production-release.lock
test -f "$production_lock"
test ! -L "$production_lock"
lock_metadata=$(stat -c '%d:%i:%u:%g:%a:%h' "$production_lock")
case "$lock_metadata" in *:0:0:600:1|*:0:0:644:1) ;; *) exit 1 ;; esac
exec 8<"$production_lock"
opened_lock_metadata=$(stat -Lc '%d:%i:%u:%g:%a:%h' /proc/self/fd/8)
test "$opened_lock_metadata" = "$lock_metadata"
flock -sn 8
active_claim=/opt/sub2api/releases/.active-release
test -d "$active_claim"
test ! -L "$active_claim"
test "$(stat -c '%u:%g:%a' "$active_claim")" = 0:0:700
for asset in release_id gate.json gate.sig CLAIM_SHA256SUMS; do
  test -f "$active_claim/$asset"
  test ! -L "$active_claim/$asset"
  test "$(stat -c '%u:%g:%a:%h' "$active_claim/$asset")" = 0:0:400:1
done
printf '%s\\n' {shlex.quote(f'release_id={identifier}')} | cmp -s - "$active_claim/release_id"
gate_checksum=$(sha256sum <"$active_claim/gate.json")
signature_checksum=$(sha256sum <"$active_claim/gate.sig")
test "${{gate_checksum%% *}}" = {hashlib.sha256(gate_bytes).hexdigest()}
test "${{signature_checksum%% *}}" = {hashlib.sha256(signature).hexdigest()}
test ! -L /opt/sub2api-release-trust/vm-gate-ed25519.pub
openssl pkeyutl -verify -pubin -inkey /opt/sub2api-release-trust/vm-gate-ed25519.pub -rawin \\
  -in "$active_claim/gate.json" -sigfile "$active_claim/gate.sig" >/dev/null 2>&1
""", original_image

    def check_racknerd(
        self, require_ingress_policy: bool = True, *, recovery_release_id: str | None = None,
    ) -> dict[str, str]:
        if self.environment is None:
            raise RuntimeError("local deployment configuration is required")
        upload = self.environment.deployment["backup_upload"]
        upload_target = shlex.quote(upload["user"] + "@" + self.environment.servers[upload["node"]]["host"])
        upload_key = shlex.quote(upload["key_path"])
        profile = self.profile
        trust_sha = sha256_file(TRUSTED_KEY)
        claim_checks = "test ! -e /opt/sub2api/releases/.active-release\ntest ! -L /opt/sub2api/releases/.active-release"
        image_check = ""
        version_check = version_probe_script(profile, trust_sha) if recovery_release_id is None else ''
        if recovery_release_id is not None:
            claim_checks, original_image = self._recovery_claim_checks(recovery_release_id)
            image_check = f'test "$active_image" = {shlex.quote(original_image)}'
        snapshot_query = r'''snapshot_rows=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT COALESCE(json_agg(json_build_object('filename',filename,'checksum',checksum) ORDER BY filename),'[]'::json) FROM schema_migrations" | tr -d '\r\n')
printf '%s' "$snapshot_rows" | jq -e 'type == "array" and all(.[]; (type == "object" and (.filename|type)=="string" and (.checksum|type)=="string"))' >/dev/null
snapshot_payload=$(jq -cn --arg image "$active_image" --arg commit "$production_current_commit_sha" --argjson rows "$snapshot_rows" '{current_image_id:$image,production_current_commit_sha:$commit,schema_migrations:$rows}')
snapshot_b64=$(printf '%s' "$snapshot_payload" | base64 -w0)
'''
        if profile.get("gate_schema") == 2:
            migration_checks = ""
        else:
            migration_sha_by_name = migration_checksums(profile, self.commit)
            migration_checks = "\n".join(
                f'''migration_row=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT filename,checksum FROM schema_migrations WHERE filename='{name}'")
if [[ -z $migration_row ]]; then production_migration_status=absent; else [[ $migration_row == '{name}|{migration_sha_by_name[name]}' ]]; fi'''
                for name in profile["migrations"]
            )
        script = f"""
set -Eeuo pipefail
for command in docker jq age flock nginx curl ssh python3; do command -v "$command" >/dev/null; done
python3 -c 'import yaml' >/dev/null 2>&1
test -d /opt/sub2api/releases
test ! -L /opt/sub2api/releases
test -d /opt/sub2api/backups/release-state
test ! -L /opt/sub2api/backups/release-state
test -f /opt/sub2api-release-trust/vm-gate-ed25519.pub
required_value=$(sha256sum /opt/sub2api-release-trust/vm-gate-ed25519.pub | awk '{{print $1}}')
test "$required_value" = {trust_sha}
{claim_checks}
active_slot=/opt/sub2api/active-app
test -f "$active_slot"
test ! -L "$active_slot"
required_value=$(grep -c '^container=' "$active_slot")
test "$required_value" = 1
required_value=$(grep -c '^port=' "$active_slot")
test "$required_value" = 1
required_value=$(grep -c '^image_id=' "$active_slot")
test "$required_value" = 1
active_container=$(sed -n 's/^container=//p' "$active_slot")
active_port=$(sed -n 's/^port=//p' "$active_slot")
active_image=$(sed -n 's/^image_id=//p' "$active_slot")
[[ $active_container =~ ^[A-Za-z0-9_.-]{{1,80}}$ ]]
[[ $active_port == 18080 || $active_port == 18081 ]]
[[ $active_image =~ ^sha256:[0-9a-f]{{64}}$ ]]
for container in "$active_container" sub2api-postgres sub2api-redis; do
  required_value=$(docker inspect -f '{{{{.State.Health.Status}}}}' "$container")
  test "$required_value" = healthy
done
required_value=$(docker inspect -f '{{{{.Image}}}}' "$active_container")
test "$required_value" = "$active_image"
{image_check}
active_image_ref=$(docker inspect -f '{{{{.Config.Image}}}}' "$active_container")
{runtime_commit_script()}
resolve_production_commit "$active_image" "$active_image_ref"
grep -Fq "server 127.0.0.1:$active_port;" /etc/nginx/conf.d/sub2api-release-upstream.conf
{version_check}
require_ingress_policy={str(require_ingress_policy).lower()}
assert_ingress_policy() {{
  local candidate site dump field previous current inventory observed grep_code
  local -a sites=()
  inventory=$(find /etc/nginx/sites-enabled -maxdepth 1 -type f ! -name '*.sub2api-release-backup' -print) || return 1
  while IFS= read -r candidate; do
    [[ -n $candidate ]] || continue
    if grep -Eq '^[[:space:]]*proxy_pass[[:space:]]+http://sub2api_release_backend;[[:space:]]*$' "$candidate"; then
      sites+=("$candidate")
    else
      grep_code=$?
      [[ $grep_code == 1 ]] || return 1
    fi
  done <<<"$inventory"
  [[ ${{#sites[@]}} == 1 ]] || return 1
  site=${{sites[0]}}
  [[ $site =~ ^/etc/nginx/sites-enabled/[A-Za-z0-9._-]{{1,160}}$ ]] || return 1
  awk '
    function normalized(value) {{ sub(/^[[:space:]]+/, "", value); sub(/[[:space:]]+$/, "", value); return value }}
    /^[[:space:]]*proxy_pass[[:space:]]+http:\\/\\/sub2api_release_backend;[[:space:]]*$/ {{
      if (previous != "include /etc/nginx/snippets/sub2api-release-ingress.conf;") exit 1
      count++
    }}
    {{ current = normalized($0); if (current != "" && current !~ /^#/) previous = current }}
    END {{ if (count < 1) exit 1 }}
  ' "$site" || return 1
  observed=$(find /etc/nginx/sites-enabled -maxdepth 1 -name '*.sub2api-release-backup' -print -quit) || return 1
  [[ -z $observed ]] || return 1
  [[ -f /etc/nginx/snippets/sub2api-release-ingress.conf && ! -L /etc/nginx/snippets/sub2api-release-ingress.conf ]] || return 1
  observed=$(stat -c '%U:%G:%a:%h' /etc/nginx/snippets/sub2api-release-ingress.conf) || return 1
  [[ $observed == root:root:600:1 ]] || return 1
  observed=$(grep -Fxc 'proxy_request_buffering on;' /etc/nginx/snippets/sub2api-release-ingress.conf) || return 1
  [[ $observed == 1 ]] || return 1
  observed=$(grep -Fxc 'proxy_buffering off;' /etc/nginx/snippets/sub2api-release-ingress.conf) || return 1
  [[ $observed == 1 ]] || return 1
  observed=$(grep -Fxc 'access_log /var/log/nginx/sub2api-upstream-access.log sub2api_upstream;' /etc/nginx/snippets/sub2api-release-ingress.conf) || return 1
  [[ $observed == 1 ]] || return 1
  [[ -f /etc/nginx/conf.d/sub2api-release-observability.conf && ! -L /etc/nginx/conf.d/sub2api-release-observability.conf ]] || return 1
  observed=$(stat -c '%U:%G:%a:%h' /etc/nginx/conf.d/sub2api-release-observability.conf) || return 1
  [[ $observed == root:root:600:1 ]] || return 1
  grep -Eq '^[[:space:]]*log_format[[:space:]]+sub2api_upstream([[:space:]]|$)' /etc/nginx/conf.d/sub2api-release-observability.conf || return 1
  for field in request_time upstream_status upstream_connect_time upstream_header_time upstream_response_time; do grep -Fq "\$$field" /etc/nginx/conf.d/sub2api-release-observability.conf || return 1; done
  [[ -f /etc/logrotate.d/sub2api-upstream-access && ! -L /etc/logrotate.d/sub2api-upstream-access ]] || return 1
  observed=$(stat -c '%U:%G:%a:%h' /etc/logrotate.d/sub2api-upstream-access) || return 1
  [[ $observed == root:root:644:1 ]] || return 1
  [[ -d /etc/nginx/sub2api-release-backups && ! -L /etc/nginx/sub2api-release-backups ]] || return 1
  observed=$(stat -c '%U:%G:%a' /etc/nginx/sub2api-release-backups) || return 1
  [[ $observed == root:root:700 ]] || return 1
  dump=$(nginx -T 2>&1) || return 1
  if grep -Eqi 'conflicting server name' <<<"$dump"; then return 1; else grep_code=$?; [[ $grep_code == 1 ]] || return 1; fi
  grep -Fq "# configuration file $site:" <<<"$dump" || return 1
  grep -Fq '# configuration file /etc/nginx/snippets/sub2api-release-ingress.conf:' <<<"$dump" || return 1
  grep -Fq '# configuration file /etc/nginx/conf.d/sub2api-release-observability.conf:' <<<"$dump" || return 1
  return 0
}}
nginx_ingress_policy=needs_update
if assert_ingress_policy; then nginx_ingress_policy=ready; fi
if [[ $require_ingress_policy == true ]]; then [[ $nginx_ingress_policy == ready ]]; fi
nginx -t >/dev/null 2>&1
required_value=$(systemctl is-active nginx)
test "$required_value" = active
backup_service_code=0
backup_service_state=$(systemctl is-active sub2api-backup.service 2>/dev/null) || backup_service_code=$?
case "$backup_service_state:$backup_service_code" in inactive:3|failed:3) ;; *) exit 1 ;; esac
required_value=$(systemctl is-enabled sub2api-backup.timer)
test "$required_value" = enabled
required_value=$(systemctl is-active sub2api-backup.timer)
test "$required_value" = active
backup_exec=$(systemctl show sub2api-backup.service -p ExecStart --value)
backup_path=$(awk 'match($0,/path=[^ ;}}]+/) {{ print substr($0,RSTART+5,RLENGTH-5); exit }}' <<<"$backup_exec")
test -f "$backup_path"
test ! -L "$backup_path"
grep -Fq '/run/lock/sub2api-backup-global.lock' "$backup_path"
redis_password=$(docker inspect sub2api-redis | jq -er '((.[0].Config.Entrypoint // []) + (.[0].Config.Cmd // [])) as $a | ($a | index("--requirepass")) as $i | if $i != null and ($i + 1) < ($a | length) then $a[$i + 1] else ([ $a[] | select(startswith("--requirepass=")) | ltrimstr("--requirepass=") ] | first) end')
test -n "$redis_password"
printf '%s\n' "$redis_password" | docker exec -i sub2api-redis sh -c 'IFS= read -r REDISCLI_AUTH; export REDISCLI_AUTH; redis-cli --no-auth-warning PING' | grep -Fxq PONG
docker exec sub2api-postgres pg_dump -U sub2api -d sub2api -Fc --schema-only >/dev/null
production_current_image_id="$active_image"
{snapshot_query}
production_migration_status=verified
{migration_checks}
test -r /etc/nginx/nginx.conf
test -r /etc/letsencrypt/live/{profile['public_domain']}/fullchain.pem
test -f {upload_key}
test ! -L {upload_key}
if ssh -i {upload_key} -p {upload['port']} -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -o LogLevel=ERROR {upload_target} doctor-probe </dev/null >/dev/null 2>&1; then
  backup_ssh_code=0
else
  backup_ssh_code=$?
fi
[[ $backup_ssh_code != 255 ]]
free_bytes=$(df -PB1 /var/lib/docker 2>/dev/null | awk 'NR==2{{print $4}}' || df -PB1 / | awk 'NR==2{{print $4}}')
test "$free_bytes" -ge {rack_free_bytes(profile, self.fixed_capacity_reserve)}
printf 'racknerd_ready=true\nracknerd_free_bytes=%s\nbackup_protocol_ready=true\nnginx_ingress_policy=%s\nproduction_migration_status=%s\nproduction_current_image_id=%s\nproduction_current_commit_sha=%s\nproduction_snapshot_b64=%s\n' "$free_bytes" "$nginx_ingress_policy" "$production_migration_status" "$active_image" "$production_current_commit_sha" "$snapshot_b64"
"""
        return self._run_racknerd_readonly(
            script,
            {"racknerd_ready", "racknerd_free_bytes", "backup_protocol_ready", "nginx_ingress_policy", "production_migration_status", "production_current_image_id", "production_current_commit_sha", "production_snapshot_b64"},
            timeout=300,
        )

    def check_dmit(self) -> dict[str, str]:
        if self.environment is None:
            raise RuntimeError("local deployment configuration is required")
        probe = self.environment.deployment["relay_probe"]
        allowed_sources = " ".join(probe["allowed_sources"])
        script = f"""RELAY_SERVICE={shlex.quote(probe['service'])} RELAY_LISTEN_ADDRESS={shlex.quote(probe['listen_address'])} RELAY_ALLOWED_SOURCES={shlex.quote(allowed_sources)} RELAY_LISTEN_PORT={probe['listen_port']} RELAY_LEGACY_PORT={probe['legacy_port']} RELAY_CONNECT_PORT={probe['connect_port']} bash -s <<'SUB2API_DOCTOR'
set -Eeuo pipefail
command -v haproxy >/dev/null
required_value=$(systemctl is-active haproxy)
test "$required_value" = active
haproxy -c -f /etc/haproxy/haproxy.cfg >/dev/null
ss -H -ltn sport = :443 | grep -q .
grep -Eq 'send-proxy-v2|send-proxy' /etc/haproxy/haproxy.cfg
required_value=$(systemctl is-active "$RELAY_SERVICE")
test "$required_value" = active
required_value=$(systemctl is-enabled "$RELAY_SERVICE")
test "$required_value" = enabled
tinyproxy_code=0
tinyproxy_state=$(systemctl is-active tinyproxy.service) || tinyproxy_code=$?
test "$tinyproxy_state:$tinyproxy_code" = inactive:3
tinyproxy_code=0
tinyproxy_state=$(systemctl is-enabled tinyproxy.service) || tinyproxy_code=$?
test "$tinyproxy_state:$tinyproxy_code" = disabled:1
ss -H -ltn sport = :"$RELAY_LISTEN_PORT" | grep -q .
required_value=$(ss -H -ltn sport = :"$RELAY_LEGACY_PORT")
test -z "$required_value"
proxy_pid=$(systemctl show -p MainPID --value "$RELAY_SERVICE")
test "$proxy_pid" -gt 1
proxy_config=''
want_proxy_config=false
while IFS= read -r arg; do
  if [ "$want_proxy_config" = true ]; then proxy_config=$arg; want_proxy_config=false; continue; fi
  case "$arg" in -c) want_proxy_config=true;; -c*) proxy_config=${{arg#-c}};; esac
done < <(tr '\\0' '\\n' < "/proc/$proxy_pid/cmdline")
test -n "$proxy_config"
test -f "$proxy_config"
test ! -L "$proxy_config"
grep -Fqx "Listen $RELAY_LISTEN_ADDRESS" "$proxy_config"
for allowed_source in $RELAY_ALLOWED_SOURCES; do grep -Fqx "Allow $allowed_source" "$proxy_config"; done
grep -Fqx "ConnectPort $RELAY_CONNECT_PORT" "$proxy_config"
printf 'dmit_ready=true\\nproxy_v2_ready=true\\nrelease_proxy_ready=true\\nlegacy_proxy_disabled=true\\n'
SUB2API_DOCTOR
"""
        return self._ssh().run(
            probe["node"],
            script,
            {"dmit_ready", "proxy_v2_ready", "release_proxy_ready", "legacy_proxy_disabled"},
        ).values

    def check_backup(self) -> dict[str, str]:
        if self.environment is None:
            raise RuntimeError("local deployment configuration is required")
        profile = self.profile
        route = self.environment.relay_route
        upload = self.environment.deployment["backup_upload"]
        script = f"""
set -Eeuo pipefail
test -d /srv/sub2api-backups
test ! -L /srv/sub2api-backups
test -w /srv/sub2api-backups
free_bytes=$(df -PB1 /srv/sub2api-backups | awk 'NR==2{{print $4}}')
test "$free_bytes" -ge {backup_free_bytes(profile, self.fixed_capacity_reserve, reserve=False)}
printf 'backup_ready=true\\nbackup_free_bytes=%s\\n' "$free_bytes"
"""
        values = self._ssh().run(
            upload["node"],
            script,
            {"backup_ready", "backup_free_bytes"},
        ).values
        domain = shlex.quote(self.environment.public_domain)
        address = shlex.quote(route["address"])
        health_script = f"""
set -Eeuo pipefail
health=fail
for attempt in 1 2 3; do
  curl_exit=0
  required_value=$(curl -sS --resolve {domain}:443:{address} --max-time 15 -o /dev/null -w '%{{http_code}}' https://{domain}/health 2>/dev/null) || curl_exit=$?
  if [ "$curl_exit" -eq 0 ]; then
    if [ "$required_value" = 200 ]; then health=pass; fi
    break
  fi
  if [ "$required_value" != 000 ] && [ "$required_value" != 200 ]; then break; fi
  case "$curl_exit" in
    28|35) if [ "$attempt" -lt 3 ]; then sleep "$attempt"; else break; fi ;;
    *) break ;;
  esac
done
printf 'relay_external_health=%s\\nrelay_health_curl_exit=%s\\nrelay_health_http_code=%s\\nrelay_health_attempts=%s\\n' "$health" "$curl_exit" "$required_value" "$attempt"
"""
        health = self._ssh().run(route["observer"], health_script, {
            "relay_external_health", "relay_health_curl_exit", "relay_health_http_code", "relay_health_attempts",
        }).values
        curl_exit = health.get("relay_health_curl_exit", "")
        http_code = health.get("relay_health_http_code", "")
        if (health.get("relay_health_attempts") not in {"1", "2", "3"}
                or not curl_exit.isascii() or not curl_exit.isdecimal()
                or not http_code.isascii() or not http_code.isdecimal() or len(http_code) != 3):
            raise DoctorFailure("doctor_backup_health_probe_failed")
        if curl_exit != "0":
            category = "transport" if curl_exit in {"28", "35"} else "tls" if curl_exit in {"51", "58", "59", "60", "77", "82", "83", "90", "91"} else "probe"
            raise DoctorFailure(f"doctor_backup_health_{category}_failed")
        if http_code != "200":
            raise DoctorFailure("doctor_backup_health_http_failed")
        if health.get("relay_external_health") != "pass":
            raise DoctorFailure("doctor_backup_health_probe_failed")
        return {**values, "relay_external_health": "pass"}
    def run(
        self, nodes: tuple[str, ...] = NODES, *, require_ingress_policy: bool = True,
        recovery_release_id: str | None = None,
    ) -> dict[str, str]:
        evidence: dict[str, str] = {}
        for node in nodes:
            if node not in NODES:
                raise DoctorFailure("doctor_unknown_failed")
            method = getattr(self, f"check_{node}")
            try:
                if node == "racknerd":
                    recovery = {} if recovery_release_id is None else {"recovery_release_id": recovery_release_id}
                    evidence.update(method(require_ingress_policy=require_ingress_policy, **recovery))
                else:
                    evidence.update(method())
            except BaseException as error:
                if isinstance(error, DoctorFailure):
                    raise
                raise DoctorFailure(f"doctor_{node}_failed", f"doctor.{node} failed") from error
        return evidence

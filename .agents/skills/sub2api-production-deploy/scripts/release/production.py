from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shlex
import secrets
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import billing_baseline
from .atomic import atomic_write, canonical_json
from .backup_maintenance import ensure_backup_capacity
from .capacity import (MIGRATION_319_329_BUDGET_BYTES, SIGNED_MIGRATION_CAPACITY,
                       allocated, allocation_units, backup_estimates, check_peak_capacity, dual_instance_budget,
                       filesystem_peaks, measure, measure_live_capacity, migration_capacity_covers_production,
                       promotion_reserve, release_backup_phases, release_store_phases, release_transport_v2,
                       signed_migration_capacity_record)
from .capacity_policy import (CAPACITY_POLICY, FIXED_FREE_BYTES, backup_free_bytes, capacity_v1, rack_free_bytes,
                              verify_managed_backup_capacity)
from .environment import DeploymentEnvironment, deployment_role_nodes, load_deployment_environment
from .gate import verify_gate
from .manifest import committed_profile_contract, sha256_file, validate_image_id
from .migration_planner import HOOK_REGISTRY, plan_migrations
from .production_snapshot import decode_snapshot, snapshot_script, snapshot_sha256
from .paths import MAINTENANCE_ROOT, RELEASE_PACKAGE_ROOT, SSH_CONFIG, TRUSTED_VM_PUBLIC_KEY, UNIT_ROOT, WORKSPACE
from .recovery_bundle import stage_recovery_bundle, recovery_command, RECOVERY_RESULT_FIELDS
from .profiles import get_profile, get_release_profile
from .recovery_gate import assert_release_allowed
from .ssh import SSH_TRANSPORT_ERRORS, RemoteCommandFailed, SSHRunner, UnexpectedRemoteStderr
from .worker_errors import ReleaseChildFailure, diagnostic


TRUSTED_KEY = TRUSTED_VM_PUBLIC_KEY
# The backup upload endpoint acknowledges receipt before the artifact is
# guaranteed to be visible to the restricted promotion account.  Keep the
# retry window bounded, but long enough to cover that eventual-consistency
# window without retrying the whole release.
BACKUP_PROMOTION_RETRY_DELAYS = (5, 15, 30, 60, 120)
BACKUP_PROMOTION_STAGING_RETRY_DELAYS = (5, 15, 30)
BACKUP_RESULT_RECONCILE_RETRY_DELAYS = (2, 5, 10, 20)
BACKUP_GENERATION_UPLOAD_RETRY_DELAYS = (5, 15)
STAGE_BUNDLE_UPLOAD_RETRY_DELAYS = (5, 15, 30)
STAGE_BUNDLE_NAME = "stage-assets.tar"
# Signed downtime.sh owns the inner waits. Reserve time for receipt checks,
# outbox, graceful container stop or health checks after the ingress wait.
DOWNTIME_COMMAND_TIMEOUT = 600 + 600
BILLING_COMMAND_TIMEOUT = DOWNTIME_COMMAND_TIMEOUT + 600
DOWNTIME_RECONCILE_TIMEOUT = DOWNTIME_COMMAND_TIMEOUT + 600
DOWNTIME_FAILURE_CODES = {
    70: 'ingress_timeout', 71: 'nginx_unknown', 72: 'application_drain_unknown',
    73: 'drain_state_changed', 74: 'nginx_quit_failed', 75: 'application_stop_unconfirmed',
    76: 'application_writers_unproven', 77: 'application_unhealthy', 78: 'nginx_start_failed',
    79: 'sample_timeout', 80: 'background_not_ready', 81: 'outbox_unconfirmed', 82: 'ingress_unconfirmed',
    -1: 'ssh_disconnected',
}
BLUE_GREEN_DRAIN_FIELDS = {"drained_instance", "drained_boot", "drain_zero_samples", "settlement_receipt_sha256"}
BLUE_GREEN_WINDOWS = {f"window_{index}_{key}" for index in range(1, 5) for key in ("requests", "errors", "seconds")}
RECOVERED_CLAIM_FIELDS = {
    "recovery_marker_verified", "release_claim_reconciled", "plaintext_state_removed",
    "active_slot_verified", "application_health", "nginx_active", "backup_timer_enabled",
    "nginx_route_verified", "backup_service_inactive", "backup_timer_active",
    "candidate_absent", "running_image_id",
}


def verify_recovered_archive_script(
    release_id: str, archive_sha256: str, gate_sha256: str, gate_signature_sha256: str,
    *, strict_claim: bool = False, require_retirement: bool = False,
) -> str:
    """Verify a recovered claim after terminal recovery, including retired archives."""
    if any(not re.fullmatch(r"[0-9a-f]{64}", digest) for digest in (archive_sha256, gate_sha256, gate_signature_sha256)):
        raise ValueError("recovered claim digest is invalid")
    check_option = "--strict -c" if strict_claim else "-c"
    require_missing = 'test ! -e candidate.tar.gz' if require_retirement else ':'
    return rf'''
(
  cd "$recovered"
  test ! -L candidate.tar.gz
  {require_missing}
  if test -e candidate.tar.gz; then
    test -f candidate.tar.gz
    archive_sha=$(sha256sum -- candidate.tar.gz)
    test "${{archive_sha%% *}}" = {archive_sha256}
    sha256sum {check_option} CLAIM_SHA256SUMS >/dev/null
  else
    receipt=candidate-archive-retired.json
    test -f "$receipt"; test ! -L "$receipt"
    receipt_metadata=$(stat -c '%u:%g:%a:%h' -- "$receipt")
    test "$receipt_metadata" = 0:0:400:1
    claim_sha=$(sha256sum -- CLAIM_SHA256SUMS); claim_sha=${{claim_sha%% *}}
    marker_sha=$(sha256sum -- marker); marker_sha=${{marker_sha%% *}}
    plaintext_sha=$(sha256sum -- plaintext-cleaned); plaintext_sha=${{plaintext_sha%% *}}
    receipt_format='{{"candidate_archive_sha256":"%s","claim_sha256":"%s",'
    receipt_format+='"gate_sha256":"%s","gate_signature_sha256":"%s","plaintext_cleaned_sha256":"%s",'
    receipt_format+='"recovery_marker_sha256":"%s","release_id":%s,"schema":1}}\n'
    printf "$receipt_format" {archive_sha256} "$claim_sha" {gate_sha256} {gate_signature_sha256} \
      "$plaintext_sha" "$marker_sha" {shlex.quote(json.dumps(release_id))} | cmp -s -- "$receipt" -
    awk -v expected='{archive_sha256}  candidate.tar.gz' '
      $0 == expected {{ matches++; next }}
      {{ print }}
      END {{ if (matches != 1) exit 1 }}
    ' CLAIM_SHA256SUMS | sha256sum --strict -c - >/dev/null
  fi
)
'''


def recovered_claim_probe_script(
    release_id: str, candidate_image_id: str, gate_sha256: str, gate_signature_sha256: str,
    *, retired_archive_sha256: str | None = None,
) -> str:
    validate_image_id(candidate_image_id)
    if not re.fullmatch(r"[0-9a-f]{64}", gate_sha256) or not re.fullmatch(r"[0-9a-f]{64}", gate_signature_sha256):
        raise ValueError("signed Gate digest is invalid")
    release_dir = f"/opt/sub2api/releases/{release_id}"
    candidate_name = f"sub2api-candidate-{release_id}"
    archive_check = (
        verify_recovered_archive_script(release_id, retired_archive_sha256, gate_sha256, gate_signature_sha256)
        if retired_archive_sha256 is not None
        else '(cd "$recovered" && sha256sum -c CLAIM_SHA256SUMS >/dev/null)'
    )
    return f"""set -Eeuo pipefail
recovered={shlex.quote(release_dir + '/.recovered')}
test -d "$recovered"
test ! -L "$recovered"
for file in marker plaintext-cleaned release_id gate.json gate.sig CLAIM_SHA256SUMS; do
  test -f "$recovered/$file"
  test ! -L "$recovered/$file"
done
grep -Fxq {shlex.quote(f'release_id={release_id}')} "$recovered/release_id"
grep -Fxq {shlex.quote(f'release_id={release_id}')} "$recovered/marker"
recovered_gate_sha256=$(sha256sum "$recovered/gate.json" | awk '{{print $1}}')
test "$recovered_gate_sha256" = {shlex.quote(gate_sha256)}
recovered_gate_signature_sha256=$(sha256sum "$recovered/gate.sig" | awk '{{print $1}}')
test "$recovered_gate_signature_sha256" = {shlex.quote(gate_signature_sha256)}
required_gate_release=$(jq -er '.manifest.release_id' "$recovered/gate.json") || exit $?
test "$required_gate_release" = {shlex.quote(release_id)}
required_gate_candidate=$(jq -er '.evidence.candidate_image_id' "$recovered/gate.json") || exit $?
test "$required_gate_candidate" = {shlex.quote(candidate_image_id)}
{archive_check}
test ! -e /opt/sub2api/releases/.active-release
test ! -L /opt/sub2api/releases/.active-release
container_names=$(docker ps -a --format '{{{{.Names}}}}')
if grep -Fxq -- {shlex.quote(candidate_name)} <<<"$container_names"; then
  exit 1
else
  grep_code=$?
  test "$grep_code" = 1 || exit "$grep_code"
fi
test -f /opt/sub2api/active-app
test ! -L /opt/sub2api/active-app
active_container=$(sed -n 's/^container=//p' /opt/sub2api/active-app)
active_port=$(sed -n 's/^port=//p' /opt/sub2api/active-app)
active_slot_image_id=$(sed -n 's/^image_id=//p' /opt/sub2api/active-app)
test -n "$active_container"
test -n "$active_port"
test -n "$active_slot_image_id"
if grep -Fxq -- "$active_container" <<<"$container_names"; then
  :
else
  grep_code=$?
  exit "$grep_code"
fi
required_health=$(docker inspect -f '{{{{.State.Health.Status}}}}' "$active_container") || exit $?
test "$required_health" = healthy
required_running=$(docker inspect -f '{{{{.State.Running}}}}' "$active_container") || exit $?
test "$required_running" = true
running_image_id=$(docker inspect -f '{{{{.Image}}}}' "$active_container") || exit $?
test "$active_slot_image_id" = "$running_image_id"
test "$running_image_id" != {shlex.quote(candidate_image_id)}
required_nginx=$(systemctl is-active nginx) || exit $?
test "$required_nginx" = active
managed_upstream=${{NGINX_MANAGED_UPSTREAM:-/etc/nginx/conf.d/sub2api-release-upstream.conf}}
test -f "$managed_upstream"
test ! -L "$managed_upstream"
grep -Fq "server 127.0.0.1:$active_port;" "$managed_upstream"
backup_service_exit=0
backup_service_state=$(systemctl is-active sub2api-backup.service 2>/dev/null) || backup_service_exit=$?
test "$backup_service_state" = inactive
test "$backup_service_exit" = 3
required_timer_enabled=$(systemctl is-enabled sub2api-backup.timer) || exit $?
test "$required_timer_enabled" = enabled
required_timer_active=$(systemctl is-active sub2api-backup.timer) || exit $?
test "$required_timer_active" = active
printf 'recovery_marker_verified=true\\nrelease_claim_reconciled=true\\nplaintext_state_removed=true\\nactive_slot_verified=true\\napplication_health=pass\\nnginx_active=true\\nnginx_route_verified=true\\nbackup_service_inactive=true\\nbackup_timer_enabled=true\\nbackup_timer_active=true\\ncandidate_absent=true\\nrunning_image_id=%s\\n' "$running_image_id"
"""


def validate_recovered_claim_evidence(
    values: dict[str, str], candidate_image_id: str, restored_image_id: str | None = None,
) -> dict[str, str]:
    expected = {
        "recovery_marker_verified": "true",
        "release_claim_reconciled": "true",
        "plaintext_state_removed": "true",
        "active_slot_verified": "true",
        "application_health": "pass",
        "nginx_active": "true",
        "nginx_route_verified": "true",
        "backup_service_inactive": "true",
        "backup_timer_enabled": "true",
        "backup_timer_active": "true",
        "candidate_absent": "true",
    }
    missing = [key for key, value in expected.items() if values.get(key) != value]
    running = values.get("running_image_id")
    try:
        validate_image_id(running)
    except (TypeError, ValueError):
        missing.append("running_image_id")
    if running == candidate_image_id or (restored_image_id is not None and running != restored_image_id):
        missing.append("running_image_id")
    if missing:
        raise RuntimeError(f"remote recovery evidence is incomplete:{','.join(sorted(set(missing)))}")
    return values


class BackupGenerationFailure(RuntimeError):
    def __init__(self, message: str, failure: dict[str, str]) -> None:
        super().__init__(message)
        self.failure = failure


def write_stage_bundle(destination: Path, files: dict[str, Path]) -> str:
    """Build one deterministic local staging archive and return its SHA-256.

    The archive lives in the release's local .tmp directory.  Combining the
    immutable candidate, Gate and maintenance assets into one SFTP payload
    avoids opening a new proxied SSH connection for every small file.
    """
    checksum_lines: list[str] = []
    temporary = destination.with_name(f".{destination.name}.{secrets.token_hex(8)}")
    try:
        with tarfile.open(temporary, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for relative, path in sorted(files.items()):
                if relative.startswith("/") or ".." in Path(relative).parts or not path.is_file() or path.is_symlink():
                    raise RuntimeError("release stage asset is unsafe")
                mode = 0o700 if path.suffix == ".sh" else 0o400
                info = archive.gettarinfo(str(path), arcname=relative)
                if not info.isfile():
                    raise RuntimeError("release stage asset is not a regular file")
                info.uid = 0
                info.gid = 0
                info.uname = "root"
                info.gname = "root"
                info.mode = mode
                info.mtime = 0
                with path.open("rb") as stream:
                    archive.addfile(info, stream)
                checksum_lines.append(f"{sha256_file(path)}  {relative}")
            checksum_document = ("\n".join(checksum_lines) + "\n").encode()
            info = tarfile.TarInfo("ASSET_SHA256SUMS")
            info.size = len(checksum_document)
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mode = 0o400
            info.mtime = 0
            archive.addfile(info, io.BytesIO(checksum_document))
        temporary.replace(destination)
        return sha256_file(destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


TRANSFER_FIELDS = {"backup_transfer_attempt", "recovery_tar_size", "recovery_extract_bytes"}
TRANSFER_RECONCILE = r'''(cd "$state" &&
  test ! -e backup-failure && test ! -L backup-failure &&
  for file in backup-result backup-transfer recovery-point.age recovery-point.tar; do
    for path in "$file" "$file.sha256"; do
      test -f "$path" && test ! -L "$path" || exit 1
      info=$(stat -c '%u:%g:%a:%h' "$path") || exit 1
      case "$path:$info" in backup-*:0:0:400:1|recovery-point*:0:0:600:1) ;; *) exit 1 ;; esac
    done
    digest=$(sha256sum < "$file") || exit 1
    printf '%s  %s\n' "${digest%% *}" "$file" | cmp -s - "$file.sha256" || exit 1
  done &&
  digest=$(sha256sum < recovery-point.age) &&
  grep -Fxq "artifact_sha256=${digest%% *}" backup-result &&
  size=$(stat -c %s recovery-point.age) && grep -Fxq "artifact_size=$size" backup-result &&
  size=$(stat -c %s recovery-point.tar) && grep -Fxq "recovery_tar_size=$size" backup-transfer &&
  cat backup-transfer)'''


BACKUP_FIELDS = {
    "artifact", "transport_artifact", "artifact_size", "artifact_sha256", "traffic_preserved",
    "redis_backup_mode", "no_restart_path_proven", "local_restore_point_ready",
}


ONLINE_METADATA = {
    'backup_capture': 'online', 'cross_store_writes_frozen': 'false',
    'postgres_consistency': 'single_export_snapshot', 'postgres_globals_consistency': 'independent_catalog_read',
    'redis_consistency': 'single_rdb_snapshot', 'files_consistency': 'online_copy',
}
ONLINE_TIMES = ('redis_started_at', 'postgres_snapshot_at', 'files_copied_at', 'backup_completed_at')
ONLINE_FIELDS = (*ONLINE_METADATA, *ONLINE_TIMES, 'backup_attempt_id')


def online_backup_contract(manifest: dict) -> bool:
    asset = '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/stop-downtime.sh'
    return manifest.get('deployment_mode') == 'downtime' and asset in manifest.get('release_asset_sha256', {})


def online_receipt(identifier: str, values: dict, stopped: dict | None = None) -> dict[str, str]:
    required = {'traffic_preserved': 'true', 'redis_backup_mode': 'rdb', 'no_restart_path_proven': 'true',
                'local_restore_point_ready': 'true', **ONLINE_METADATA}
    if (any(values.get(k) != v for k, v in required.items())
            or values.get('backup_attempt_id') not in {f'{identifier}-{i}' for i in (1, 2, 3)}
            or not re.fullmatch(r'[0-9a-f]{64}', values.get('artifact_sha256', ''))
            or not re.fullmatch(r'[1-9][0-9]{0,18}', values.get('artifact_size', ''))
            or any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,200}\.tar\.age', values.get(k, ''))
                   for k in ('artifact', 'transport_artifact'))):
        raise RuntimeError('downtime online recovery point evidence is incomplete')
    times = [values.get(k, '') for k in ONLINE_TIMES]
    if stopped is not None:
        times += [stopped.get('drain_started_at', ''), stopped.get('stopped_at', '')]
    try:
        if any(time.strftime('%Y%m%dT%H%M%SZ', time.strptime(t, '%Y%m%dT%H%M%SZ')) != t for t in times) or times != sorted(times):
            raise ValueError
    except (TypeError, ValueError) as error:
        raise RuntimeError('downtime snapshot timing is invalid') from error
    return {key: values[key] for key in ('artifact', 'transport_artifact', 'artifact_size', 'artifact_sha256',
            'traffic_preserved', 'redis_backup_mode', 'no_restart_path_proven', 'local_restore_point_ready', *ONLINE_FIELDS)}


def promoted_receipt_sha(identifier: str, values: dict, stopped: dict | None = None) -> str:
    receipt = online_receipt(identifier, values, stopped)
    if (values.get('backup_promotion') != 'verified' or values.get('release_artifact') != identifier
            or values.get('release_sha256') != receipt['artifact_sha256'] or 'writes_frozen' in values):
        raise RuntimeError('online backup promotion is unproven')
    digest = hashlib.sha256(''.join(f'{k}={v}\n' for k, v in receipt.items()).encode()).hexdigest()
    if stopped is not None and (stopped.get('writes_frozen') != 'true' or stopped.get('outbox_checkpoint') != 'true'
                                or stopped.get('promoted_receipt_sha256') != digest):
        raise RuntimeError('downtime stop evidence is incomplete')
    return digest


def frozen_backup_contract(manifest: dict) -> bool:
    # Historical signed closures predate the downtime receipt format.
    asset = '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/downtime.sh'
    return manifest.get('deployment_mode') == 'downtime' and asset in manifest.get('release_asset_sha256', {})


def downtime_observer_available(manifest: dict) -> bool:
    asset = '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/downtime.sh'
    digest = manifest.get('release_asset_sha256', {}).get(asset)
    if digest is None:
        return False
    script = (MAINTENANCE_ROOT / 'downtime.sh').read_bytes()
    if hashlib.sha256(script).hexdigest() != digest:
        raise RuntimeError('downtime asset differs from signed Gate')
    return re.search(rb'^observe_downtime_requests\(\)\s*\{', script, re.MULTILINE) is not None


def freeze_recovery_contract(manifest: dict) -> bool:
    asset = '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/freeze-recovery.sh'
    return (manifest.get('schema') == 2 and frozen_backup_contract(manifest)
            and asset in manifest['release_asset_sha256'])


def downtime_claim_guard(manifest: dict, gate_sha: str, signature_sha: str) -> str:
    checksums = [f"{gate_sha}  gate.json", f"{signature_sha}  gate.sig"]
    assets = []
    if "profile_contract_sha256" in manifest:
        checksums.append(f"{manifest['profile_contract_sha256']}  profile-contract.json")
    for name, digest in manifest["release_asset_sha256"].items():
        if "/maintenance/release/" in name or name.endswith(("/maintenance/181/restore-backup-units.sh",
                "/maintenance/181/mask-backup-units.sh", "/release/backfill-activity-reward-costs.sh")):
            assets.append(Path(name).name)
            checksums.append(f"{digest}  assets/{assets[-1]}")
    expected_names = shlex.quote("\n".join(sorted(assets)))
    expected = shlex.quote("\n".join(checksums))
    return f'''set -Eeuo pipefail
export RELEASE_DIR={shlex.quote('/opt/sub2api/releases/' + manifest['release_id'])}
exec 8>/run/lock/sub2api-production-release.lock
flock -n 8
test ! -L /opt/sub2api/releases/.active-release
cd /opt/sub2api/releases/.active-release
for marker in .consumed .recovered recovery-checkpoints; do test ! -e "$RELEASE_DIR/$marker"; test ! -L "$RELEASE_DIR/$marker"; done
test -d assets && test ! -L assets || exit 1
unsafe=$(find assets -mindepth 1 \\( ! -type f -o -links +1 \\) -print -quit)
test -z "$unsafe"
asset_names=$(find assets -mindepth 1 -maxdepth 1 -printf '%f\\n' | LC_ALL=C sort)
test "$asset_names" = {expected_names}
printf '%s\\n' {expected} | sha256sum --strict -c - >/dev/null
'''


def quoted_env(values: dict[str, str | int]) -> str:
    return " ".join(f"{key}={shlex.quote(str(value))}" for key, value in values.items())


def observation_shell_helpers() -> str:
    """Read failures must not become an affirmative recovery observation."""
    return r'''
observed_grep() {
  local code=0
  grep "$@" || code=$?
  case "$code" in 0) return 0;; 1) return 1;; *) exit 125;; esac
}
observed_systemctl() {
  local value code=0
  value=$(systemctl "$@" 2>/dev/null) || code=$?
  case "$1:$value:$code" in
    is-active:deactivating:3) [[ ${2:-} == nginx ]] || return 1 ;;
    is-active:active:0|is-active:inactive:3|is-active:failed:3|is-enabled:enabled:0|is-enabled:enabled-runtime:0|is-enabled:static:0|is-enabled:indirect:0|is-enabled:alias:0|is-enabled:masked:1|is-enabled:masked-runtime:1|is-enabled:disabled:1) ;;
    *) return 1;;
  esac
  printf '%s\n' "$value"
}
'''


def pre_state_claim_probe_script(
    document: dict, gate_dir: Path, trusted_key: Path, *, recovered: bool = False, allow_retired_archive: bool = False,
) -> str:
    """Prove an untouched production baseline without executing claim helpers.

    This is only for a verified schema-2 Gate whose freeze failed before its
    state directory existed.  Absence alone is insufficient: the caller must
    compare the returned live snapshot with the signed snapshot digest.
    """
    manifest, evidence = document["manifest"], document["evidence"]
    if allow_retired_archive and not recovered:
        raise ValueError("archive retirement requires a recovered claim")
    identifier = manifest.get("release_id", "")
    if manifest.get("schema") != 2 or not re.fullmatch(r"[0-9]+-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}", identifier):
        raise RuntimeError("pre-state claim Gate identity is invalid")
    for field in ("production_current_image_id", "candidate_image_id"):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(evidence.get(field, ""))):
            raise RuntimeError("pre-state claim image identity is invalid")
    if (evidence["production_current_image_id"] == evidence["candidate_image_id"]
            or any(not re.fullmatch(r"[0-9a-f]{64}", str(evidence.get(field, "")))
                   for field in ("production_snapshot_sha256", "candidate_archive_sha256"))):
        raise RuntimeError("pre-state claim baseline is invalid")
    assets = {}
    prefix = ".agents/skills/sub2api-production-deploy/scripts/"
    for name, digest in manifest.get("release_asset_sha256", {}).items():
        relative = name.removeprefix(prefix)
        if relative.startswith("maintenance/release/") or relative in {
            "maintenance/181/mask-backup-units.sh", "maintenance/181/restore-backup-units.sh",
            "release/backfill-activity-reward-costs.sh",
        }:
            basename = relative.rsplit("/", 1)[-1]
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", basename) or not re.fullmatch(r"[0-9a-f]{64}", str(digest)) or basename in assets:
                raise RuntimeError("pre-state claim asset identity is invalid")
            assets[basename] = digest
    if not {"context.sh", "cleanup-state.sh", "reconcile.sh"}.issubset(assets):
        raise RuntimeError("pre-state claim helper closure is incomplete")
    claim_checksums = {f"assets/{name}": digest for name, digest in assets.items()}
    if "profile_contract_sha256" in manifest:
        contract_digest = manifest["profile_contract_sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", str(contract_digest)):
            raise RuntimeError("pre-state claim profile contract digest is invalid")
        claim_checksums["profile-contract.json"] = contract_digest
    checks = "\n".join(f"{digest}  {name}" for name, digest in sorted(claim_checksums.items()))
    expected_names = "\n".join(sorted(assets))
    release_dir = f"/opt/sub2api/releases/{identifier}"
    state_dir = f"/opt/sub2api/backups/release-state/{identifier}"
    terminal_checks = f'''test ! -e {release_dir}/.consumed
test ! -L {release_dir}/.consumed
test ! -e /opt/sub2api/releases/.active-release
test ! -L /opt/sub2api/releases/.active-release
active={release_dir}/.recovered
test -f "$active/marker"; test ! -L "$active/marker"
grep -Fxq {shlex.quote('release_id=' + identifier)} "$active/marker"
test -f "$active/plaintext-cleaned"; test ! -L "$active/plaintext-cleaned"
''' if recovered else f'''for terminal in .consumed .recovered; do
  test ! -e {release_dir}/"$terminal"
  test ! -L {release_dir}/"$terminal"
done
active=/opt/sub2api/releases/.active-release
'''
    gate_sha256 = sha256_file(gate_dir / "gate.json")
    gate_signature_sha256 = sha256_file(gate_dir / "gate.sig")
    if allow_retired_archive:
        archive_check = 'recovered="$active"\n' + verify_recovered_archive_script(
            identifier, evidence["candidate_archive_sha256"], gate_sha256, gate_signature_sha256, strict_claim=True,
        )
    else:
        archive_check = f'''
test -f "$active/candidate.tar.gz"; test ! -L "$active/candidate.tar.gz"
archive_sha=$(sha256sum "$active/candidate.tar.gz"); archive_sha=${{archive_sha%% *}}
test "$archive_sha" = {evidence['candidate_archive_sha256']}
(cd "$active"; sha256sum --strict -c CLAIM_SHA256SUMS >/dev/null)
'''
    return f'''set -Eeuo pipefail
{observation_shell_helpers()}
for parent in /opt /opt/sub2api /opt/sub2api/releases /opt/sub2api/backups /opt/sub2api/backups/release-state; do
  test -d "$parent"
  test ! -L "$parent"
done
test ! -e {state_dir}
test ! -L {state_dir}
staging=$(find /opt/sub2api/backups/release-state -mindepth 1 -maxdepth 1 -name {shlex.quote('.' + identifier + '.staging.*')} -print -quit)
test -z "$staging"
test -d {release_dir}
test ! -L {release_dir}
{terminal_checks}
test -d "$active"
test ! -L "$active"
metadata=$(stat -c '%u:%g:%a' "$active"); test "$metadata" = 0:0:700
test -d "$active/assets"; test ! -L "$active/assets"
metadata=$(stat -c '%u:%g:%a' "$active/assets"); test "$metadata" = 0:0:700
unsafe=$(find "$active" \\( -type l -o \\( ! -type d -a ! -type f \\) -o -type f -links +1 \\) -print -quit)
test -z "$unsafe"
asset_names=$(find "$active/assets" -mindepth 1 -maxdepth 1 -printf '%f\\n' | LC_ALL=C sort)
test "$asset_names" = {shlex.quote(expected_names)}
for file in "$active/assets/"*; do
  test -f "$file"; test ! -L "$file"
  metadata=$(stat -c '%u:%g:%a:%h' "$file"); test "$metadata" = 0:0:500:1
done
for file in release_id gate.json gate.sig CLAIM_SHA256SUMS{' profile-contract.json' if 'profile-contract.json' in claim_checksums else ''}; do
  test -f "$active/$file"
  test ! -L "$active/$file"
  metadata=$(stat -c '%u:%g:%a:%h' "$active/$file")
  test "$metadata" = 0:0:400:1
done
grep -Fxq {shlex.quote('release_id=' + identifier)} "$active/release_id"
gate_sha=$(sha256sum "$active/gate.json"); gate_sha=${{gate_sha%% *}}
test "$gate_sha" = {gate_sha256}
signature_sha=$(sha256sum "$active/gate.sig"); signature_sha=${{signature_sha%% *}}
test "$signature_sha" = {gate_signature_sha256}
trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
test -f "$trust"
test ! -L "$trust"
trust_sha=$(sha256sum "$trust"); trust_sha=${{trust_sha%% *}}
test "$trust_sha" = {sha256_file(trusted_key)}
openssl pkeyutl -verify -pubin -inkey "$trust" -rawin -in "$active/gate.json" -sigfile "$active/gate.sig" >/dev/null 2>&1
{archive_check}
(cd "$active"; printf '%s\\n' {shlex.quote(checks)} | sha256sum --strict -c - >/dev/null)
containers=$(docker ps -a --format '{{{{.Names}}}}')
for container in sub2api-candidate-{identifier} sub2api-migrate-{identifier}; do
  if observed_grep -Fxq "$container" <<<"$containers"; then exit 1; fi
done
markers=$(find {release_dir} -maxdepth 2 \\( -name '*migration*committed*' -o -name 'route-switch*' -o -name 'route-switched' -o -name 'nginx-ingress-transaction' \\) -print -quit)
test -z "$markers"
slot=/opt/sub2api/active-app
upstream=/etc/nginx/conf.d/sub2api-release-upstream.conf
test -f "$slot"; test ! -L "$slot"
test -f "$upstream"; test ! -L "$upstream"
active_container=$(sed -n 's/^container=//p' "$slot")
active_port=$(sed -n 's/^port=//p' "$slot")
slot_image=$(sed -n 's/^image_id=//p' "$slot")
[[ "$active_container" =~ ^[A-Za-z0-9_.-]{{1,100}}$ ]]
[[ "$active_port" == 18080 || "$active_port" == 18081 ]]
test "$slot_image" = {shlex.quote(evidence['production_current_image_id'])}
health=$(docker inspect -f '{{{{.State.Health.Status}}}}' "$active_container")
test "$health" = healthy
status=$(docker inspect -f '{{{{.State.Status}}}}' "$active_container")
test "$status" = running
upstream_port=$(sed -nE 's/^[[:space:]]*server[[:space:]]+127[.]0[.]0[.]1:(18080|18081);[[:space:]]*$/\\1/p' "$upstream")
test "$upstream_port" = "$active_port"
expected_upstream=$(printf 'upstream sub2api_release_backend {{\\n    server 127.0.0.1:%s;\\n    keepalive 128;\\n}}\\n' "$active_port")
actual_upstream=$(cat "$upstream")
test "$actual_upstream" = "$expected_upstream"
nginx -t >/dev/null 2>&1
nginx_state=$(observed_systemctl is-active nginx); test "$nginx_state" = active
timer_enabled=$(observed_systemctl is-enabled sub2api-backup.timer); test "$timer_enabled" = enabled
timer_active=$(observed_systemctl is-active sub2api-backup.timer); test "$timer_active" = active
service_enabled=$(observed_systemctl is-enabled sub2api-backup.service)
case "$service_enabled" in disabled|static|indirect|enabled) ;; *) exit 1;; esac
service_active=$(observed_systemctl is-active sub2api-backup.service)
case "$service_active" in inactive|failed) ;; *) exit 1;; esac
{snapshot_script()}
printf 'pre_state_claim=verified\\n'
'''


def gate_consumption_probe_script(
    release_dir: str,
    release_id: str,
    image_id: str,
    active_claim: str = "/opt/sub2api/releases/.active-release",
    active_slot: str = "/opt/sub2api/active-app",
    *, blue_green: bool = False,
) -> str:
    consumed = f"{release_dir}/.consumed"
    expected_container = f"sub2api-candidate-{release_id}" if blue_green else "sub2api"
    recovered = f"{release_dir}/.recovered"
    compose_probe = '''
export ACTIVE_CLAIM=$1 RELEASE_DIR=$2
source "$ACTIVE_CLAIM/assets/context.sh"
source "$ACTIVE_CLAIM/assets/nginx-ingress-contract.sh"
assert_final_compose_closure "${DEPLOY_DIR:-/opt/sub2api}" "$3"
assert_nginx_ingress_policy
'''
    return f"""active={shlex.quote(active_claim)}
consumed={shlex.quote(consumed)}
recovered={shlex.quote(recovered)}
slot={shlex.quote(active_slot)}
probe_equals() {{
  local expected=$1 observed
  shift
  observed=$(\"$@\") || return 1
  [[ $observed == \"$expected\" ]]
}}
read_slot_fields() {{
  slot_container=$(sed -n 's/^container=//p' \"$slot\") || return 1
  slot_image=$(sed -n 's/^image_id=//p' \"$slot\") || return 1
  slot_release=$(sed -n 's/^release_id=//p' \"$slot\") || return 1
  slot_port=$(sed -n 's/^port=//p' \"$slot\") || return 1
  slot_instance=$(sed -n 's/^instance_id=//p' \"$slot\") || return 1
}}
slot_container= slot_image= slot_release= slot_port= slot_instance=
slot_readable=false
if test -f \"$slot\" && test ! -L \"$slot\" && read_slot_fields 2>/dev/null; then slot_readable=true; fi
expected_instance={shlex.quote(release_id + ('-candidate' if blue_green else '-active'))}
health_headers=$(mktemp /tmp/sub2api-consumed-probe.XXXXXX)
trap 'rm -f \"$health_headers\"' EXIT
managed_upstream=${{NGINX_MANAGED_UPSTREAM:-/etc/nginx/conf.d/sub2api-release-upstream.conf}}
slot_valid=false
if test \"$slot_readable\" = true && test \"$slot_container\" = {shlex.quote(expected_container)} && {{ test \"$slot_port\" = 18080 || test \"$slot_port\" = 18081; }} && test \"$slot_instance\" = \"$expected_instance\" && test \"$slot_image\" = {shlex.quote(image_id)} && test \"$slot_release\" = {shlex.quote(release_id)} && probe_equals {shlex.quote(image_id)} docker inspect -f '{{{{.Image}}}}' \"$slot_container\" 2>/dev/null && probe_equals healthy docker inspect -f '{{{{.State.Health.Status}}}}' \"$slot_container\" 2>/dev/null && curl -fsS --max-time 5 -D \"$health_headers\" -o /dev/null \"http://127.0.0.1:$slot_port/health\" && grep -Eiq \"^x-sub2api-instance:[[:space:]]*$expected_instance[[:space:]]*$\" \"$health_headers\" && grep -Eiq '^x-sub2api-background-ready:[[:space:]]*true[[:space:]]*$' \"$health_headers\" && grep -Fq \"server 127.0.0.1:$slot_port;\" \"$managed_upstream\" && probe_equals active systemctl is-active nginx 2>/dev/null; then
  slot_valid=true
fi
compose_valid=false
if test -d \"$consumed\" && test ! -L \"$consumed\" && bash -Eeuo pipefail -c {shlex.quote(compose_probe)} -- \"$consumed\" {shlex.quote(release_dir)} \"$slot_port\" >/dev/null 2>&1; then
  compose_valid=true
fi
if test -d \"$consumed\" && test ! -L \"$consumed\" && test -f \"$consumed/marker\" && test ! -L \"$consumed/marker\" && test ! -e \"$recovered\" && test ! -L \"$recovered\" && test ! -e \"$active\" && test ! -L \"$active\" && grep -Fxq {shlex.quote(f'release_id={release_id}')} \"$consumed/marker\" && grep -Fxq {shlex.quote(f'candidate_image_id={image_id}')} \"$consumed/marker\" && test \"$slot_valid\" = true && test \"$compose_valid\" = true && probe_equals enabled systemctl is-enabled sub2api-backup.timer 2>/dev/null; then
  printf 'gate_consumed=true\\n'
elif test ! -e \"$consumed\" && test ! -L \"$consumed\" && test ! -e \"$recovered\" && test ! -L \"$recovered\" && test -d \"$active\" && test ! -L \"$active\" && test -f \"$active/release_id\" && test ! -L \"$active/release_id\" && test -f \"$active/gate.json\" && test ! -L \"$active/gate.json\" && test -f \"$active/CLAIM_SHA256SUMS\" && test ! -L \"$active/CLAIM_SHA256SUMS\" && grep -Fxq {shlex.quote(f'release_id={release_id}')} \"$active/release_id\" && (cd \"$active\" && sha256sum -c CLAIM_SHA256SUMS >/dev/null 2>&1) && probe_equals {shlex.quote(release_id)} jq -er '.manifest.release_id' \"$active/gate.json\" 2>/dev/null && probe_equals {shlex.quote(image_id)} jq -er '.evidence.candidate_image_id' \"$active/gate.json\" 2>/dev/null; then
  printf 'gate_consumed=false\\n'
else
  printf 'gate_consumed=unknown\\n'
fi"""


def emit_progress(message: str) -> None:
    try:
        print(message, flush=True)
    except BrokenPipeError:
        pass


class ProductionRelease:
    def _backup_recipient_asset(self) -> Path | None:
        """Stage only the public recipient bound by the verified full review.

        The identity remains in persistent private storage. Daily backup
        recipients and every historical release contract stay unchanged.
        """
        report = self.manifest.get("recovery_gate", {})
        if not isinstance(report, dict) or report.get("schema") != 2:
            return None
        from .backup_keys import reviewed_recipient
        recipient = reviewed_recipient(report)
        path = self.gate_dir / "backup-recipient.txt"
        atomic_write(path, (recipient + "\n").encode("ascii"), mode=0o400)
        return path

    def __init__(self, gate_dir: Path, profile_name: str, environment: DeploymentEnvironment | None = None,
                 *, before_claim_guard=None, resume_result: dict | None = None) -> None:
        self.gate_dir = gate_dir
        self.profile = get_release_profile(profile_name)
        self.document = verify_gate(gate_dir, TRUSTED_KEY, profile_name, accepted_schemas=frozenset({2}))
        self.manifest = self.document["manifest"]
        root = gate_dir.parent.parent if gate_dir.parent.name == "before-claim-resume" else gate_dir.parent
        self.billing_report = billing_baseline.pinned_report(root, self.manifest)
        assert_release_allowed(self.manifest.get("recovery_gate"))
        if (self.manifest.get("recovery_gate") or {}).get("schema") == 2:
            from .backup_keys import reviewed_recipient
            reviewed_recipient(self.manifest["recovery_gate"])
        self.environment = environment or load_deployment_environment(SSH_CONFIG)
        self.environment.assert_current()
        expected_config_sha = os.environ.get("SUB2API_DEPLOYMENT_CONFIG_SHA256")
        if expected_config_sha is not None and expected_config_sha != self.environment.sha256:
            raise RuntimeError("local deployment configuration drifted during the release")
        os.environ["SUB2API_DEPLOYMENT_CONFIG_SHA256"] = self.environment.sha256
        self.profile.update(self.environment.profile_values())
        self.evidence = self.document["evidence"]
        self.migration_plan: dict[str, object] | None = None
        self.deployment_mode = str(self.manifest.get("deployment_mode", ""))
        if self.deployment_mode not in {"blue-green", "downtime"}:
            raise RuntimeError("signed Gate deployment mode is invalid")
        self.release_id = self.manifest["release_id"]
        self.image_id = self.evidence["candidate_image_id"]
        self.commit = self.manifest["commit_sha"]
        self.tag = f"sub2api:baiyu-{self.profile['version']}-{self.commit}"
        self.release_dir = f"/opt/sub2api/releases/{self.release_id}"
        self.active_assets = "/opt/sub2api/releases/.active-release/assets"
        self.state_dir = f"/opt/sub2api/backups/release-state/{self.release_id}"
        self.runner = SSHRunner(require_environment=True)
        self.migration_started = False
        self.frozen = False
        self.units_masked = False
        self.claimed = False
        self.public_exposed = False
        self.route_switched = False
        self.route_switch_attempted = False
        self.mask_intent = False
        self.nginx_ingress_attempted = False
        self.nginx_ingress_applied = False
        self.backup_values: dict[str, str] | None = None
        self._remote_raw_logging_ready = False
        self._remote_log_sequence = 0
        self.migration_status: str | None = None
        self.migration_195_status: str | None = None
        self.migration_196_status: str | None = None
        self.migration_197_status: str | None = None
        self.migration_198_status: str | None = None
        self.migration_199_status: str | None = None
        self.migration_200_status: str | None = None
        self.migration_201_status: str | None = None
        self.migration_202_status: str | None = None
        self.migration_203_status: str | None = None
        self.migration_204_status: str | None = None
        self.migration_205_status: str | None = None
        self.migration_206_status: str | None = None
        self.migration_208_status: str | None = None
        self.migration_209_status: str | None = None
        self.migration_211_status: str | None = None
        self.migration_212_status: str | None = None
        self.migration_214_status: str | None = None
        self.migration_215_status: str | None = None
        self.migration_216_status: str | None = None
        self.migration_217_status: str | None = None
        self.migration_218_status: str | None = None
        self.migration_219_status: str | None = None
        self.migration_220_status: str | None = None
        self.migration_221_status: str | None = None
        self.migration_222_status: str | None = None
        self.migration_223_status: str | None = None
        self.migration_224_status: str | None = None
        self.migration_225_status: str | None = None
        self.migration_226_status: str | None = None
        self.migration_227_status: str | None = None
        self.migration_228_status: str | None = None
        self.migration_229_status: str | None = None
        self.migration_230_status: str | None = None
        self.migration_231_status: str | None = None
        self.migration_232_status: str | None = None
        self.migration_233_status: str | None = None
        self.migration_234_status: str | None = None
        self.migration_235_status: str | None = None
        self.migration_236_status: str | None = None
        self.migration_237_status: str | None = None
        self.migration_238_status: str | None = None
        self.migration_239_status: str | None = None
        self.migration_240_status: str | None = None
        self.migration_241_status: str | None = None
        self.migration_242_status: str | None = None
        self.migration_243_status: str | None = None
        self.migration_244_status: str | None = None
        self.migration_245_status: str | None = None
        self.result_path = gate_dir / "production-result.json"
        self.before_claim_guard = before_claim_guard
        if (gate_dir.parent.name == "before-claim-resume") != callable(before_claim_guard):
            raise RuntimeError("before-claim resume requires the supervised reconciliation path")
        self.result: dict[str, object] = {
            "release_id": self.release_id,
            "deployment_mode": self.deployment_mode,
            "status": "running",
            "stage": "init",
            "history": [],
        }
        if resume_result is not None:
            if (not self.blue_green or resume_result.get("release_id") != self.release_id
                    or resume_result.get("deployment_mode") != "blue-green"
                    or resume_result.get("status") not in {"running", "failed", "blocked_reconciliation", "verified"}
                    or not isinstance(resume_result.get("history"), list)):
                raise RuntimeError("invalid interrupted blue-green release")
            self.result = resume_result
            return
        with self.result_path.open("xb") as result_file:
            result_file.write(canonical_json(self.result) + b"\n")
            result_file.flush()
            os.fsync(result_file.fileno())

    def _save_result(self) -> None:
        atomic_write(self.result_path, canonical_json(self.result) + b"\n", 0o600)

    def stage(self, name: str, evidence: dict[str, str] | None = None, timeout: int | None = None) -> None:
        now = int(time.time())
        self.result["stage"] = name
        event: dict[str, object] = {"stage": name, "at": now}
        if timeout is not None:
            event["deadline_at"] = now + timeout
        if evidence:
            event["evidence"] = evidence
        history = self.result["history"]
        assert isinstance(history, list)
        history.append(event)
        self._save_result()
        emit_progress(f"release_id={self.release_id} stage={name} status={self.result['status']}")

    def run_remote(self, host: str, script: str, allowed: set[str], timeout: int = 300) -> dict[str, str]:
        self.environment.assert_current()
        self.runner.assert_configuration_current()
        if host == "racknerd" and self._remote_raw_logging_ready:
            script = self._wrap_remote_logging(script)
        return self.runner.run(self._resolve_host(host), script, allowed, timeout=timeout).values

    def _resolve_host(self, host: str) -> str:
        return deployment_role_nodes(self.environment.deployment).get(host, host)

    def restore_backup_units(self, restore_env: str) -> dict[str, str]:
        """Restore backup units while retaining benign stderr in root-only logs."""

        stderr_file = f"{self.release_dir}/restore-backup-units.stderr"
        script = f"""set -Eeuo pipefail
err_file={shlex.quote(stderr_file)}
if test -e "$err_file" || test -L "$err_file"; then
  test -f "$err_file"
  test ! -L "$err_file"
else
  install -m 600 /dev/null "$err_file"
fi
chmod 600 "$err_file"
{restore_env} {shlex.quote(self.active_assets)}/restore-backup-units.sh 2>>"$err_file"
printf 'backup_units_restored=true\\n'
"""
        return self.run_remote("racknerd", script, {"backup_units_restored"})

    def run_remote_with_input(self, host: str, script: str, allowed: set[str], data: bytes, timeout: int = 300) -> dict[str, str]:
        self.environment.assert_current()
        self.runner.assert_configuration_current()
        if host == "racknerd" and self._remote_raw_logging_ready:
            script = self._wrap_remote_logging(script)
        return self.runner.run_with_input(self._resolve_host(host), script, allowed, data, timeout=timeout).values

    def _wrap_remote_logging(self, script: str) -> str:
        self._remote_log_sequence += 1
        stage = str(self.result.get("stage", "unknown"))
        if not stage or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789_" for character in stage):
            raise RuntimeError("release stage is not safe for remote log metadata")
        log_dir = f"{self.release_dir}/logs"
        log_file = f"{log_dir}/production.raw.log"
        sequence = self._remote_log_sequence
        return f"""set -Eeuo pipefail
umask 077
test -d {shlex.quote(self.release_dir)}
test ! -L {shlex.quote(self.release_dir)}
if test -e {shlex.quote(log_dir)} || test -L {shlex.quote(log_dir)}; then
  test -d {shlex.quote(log_dir)}
  test ! -L {shlex.quote(log_dir)}
else
  install -d -m 700 {shlex.quote(log_dir)}
fi
required_log_metadata=$(stat -c '%U:%G:%a' {shlex.quote(log_dir)})
test "$required_log_metadata" = root:root:700
if test -e {shlex.quote(log_file)} || test -L {shlex.quote(log_file)}; then
  test -f {shlex.quote(log_file)}
  test ! -L {shlex.quote(log_file)}
else
  install -m 600 /dev/null {shlex.quote(log_file)}
fi
chmod 600 {shlex.quote(log_file)}
required_log_metadata=$(stat -c '%U:%G:%a:%h' {shlex.quote(log_file)})
test "$required_log_metadata" = root:root:600:1
stdout_tmp=$(mktemp {shlex.quote(log_dir + '/.stdout.XXXXXX')})
stderr_tmp=$(mktemp {shlex.quote(log_dir + '/.stderr.XXXXXX')})
cleanup_remote_log_capture() {{ rm -f "$stdout_tmp" "$stderr_tmp"; }}
trap cleanup_remote_log_capture EXIT
set +e
SUB2API_RELEASE_RAW_LOG={shlex.quote(log_file)} bash -lc {shlex.quote(script)} >"$stdout_tmp" 2>"$stderr_tmp"
code=$?
set -e
# stderr is diagnostic output, not part of the structured machine protocol.
# Keep it in the root-only raw log below, but never turn an otherwise
# successful command into a synthetic failure (for example Docker/Compose may
# emit harmless warnings while still completing successfully).  A real
# non-zero exit code remains authoritative and is returned unchanged.
{{
  printf '\n[%s] sequence={sequence} stage={stage} stream=stdout\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  cat "$stdout_tmp"
  printf '\n[%s] sequence={sequence} stage={stage} stream=stderr exit=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$code"
  cat "$stderr_tmp"
}} >> {shlex.quote(log_file)}
cat "$stdout_tmp"
exit "$code"
"""

    def upload_assets(self) -> None:
        recipient_asset = self._backup_recipient_asset()
        self.stage("stage_assets")
        trust_sha = sha256_file(TRUSTED_KEY)
        trust = self.run_remote(
            "racknerd",
            f"test -f /opt/sub2api-release-trust/vm-gate-ed25519.pub && {{ required_observed=$(sha256sum /opt/sub2api-release-trust/vm-gate-ed25519.pub | awk '{{print $1}}') || exit 125; }} && test \"$required_observed\" = {trust_sha} && printf 'trust_key_verified=true\\n'",
            {"trust_key_verified"},
        )
        stage_dir = self.runner.create_temp_dir("racknerd", "/opt/sub2api/releases", "release-stage")
        files: dict[str, Path] = {
            "gate.json": self.gate_dir / "gate.json",
            "gate.sig": self.gate_dir / "gate.sig",
            "candidate.tar.gz": self.gate_dir / "candidate.tar.gz",
        }
        if "profile_contract_sha256" in self.manifest:
            contract = committed_profile_contract(self.manifest["commit_sha"])
            if hashlib.sha256(contract).hexdigest() != self.manifest["profile_contract_sha256"]:
                raise RuntimeError("production profile contract differs from signed Gate")
            contract_path = self.gate_dir.parent / "profile-contract.json"
            atomic_write(contract_path, contract, 0o400)
            files[contract_path.name] = contract_path
        if recipient_asset is not None:
            files["backup-recipient.txt"] = recipient_asset
        for path in sorted(MAINTENANCE_ROOT.glob("*")):
            if path.is_file():
                files[f"assets/{path.name}"] = path
        for name in ("mask-backup-units.sh", "restore-backup-units.sh"):
            files[f"assets/{name}"] = UNIT_ROOT / name
        files["assets/backfill-activity-reward-costs.sh"] = RELEASE_PACKAGE_ROOT / "backfill-activity-reward-costs.sh"
        local_bundle = self.gate_dir.parent / STAGE_BUNDLE_NAME
        bundle_sha256 = write_stage_bundle(local_bundle, files)
        remote_bundle = f"{stage_dir}/{STAGE_BUNDLE_NAME}"
        upload_error: BaseException | None = None
        for delay in (0, *STAGE_BUNDLE_UPLOAD_RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                # The destination is still inside the uncommitted temporary
                # stage directory.  Retrying the same path is safe: the
                # following remote checksum and atomic rename are the commit
                # boundary for the release directory.
                self.runner.upload_file("racknerd", local_bundle, remote_bundle, 0o400)
                upload_error = None
                break
            except BaseException as error:
                upload_error = error
        if upload_error is not None:
            raise upload_error
        self.run_remote(
            "racknerd",
            f"test ! -e {shlex.quote(self.release_dir)} && {{ required_observed=$(sha256sum {shlex.quote(remote_bundle)} | awk '{{print $1}}') || exit 125; }} && test \"$required_observed\" = {bundle_sha256} && tar --extract --file {shlex.quote(remote_bundle)} --directory {shlex.quote(stage_dir)} --no-same-owner --no-same-permissions && rm -f -- {shlex.quote(remote_bundle)} && (cd {shlex.quote(stage_dir)} && {{ required_observed=$(find . -type l -print -quit) || exit 125; }} && test \"$required_observed\" = '' && sha256sum -c ASSET_SHA256SUMS >/dev/null) && chmod 700 {shlex.quote(stage_dir + '/assets')} && find {shlex.quote(stage_dir + '/assets')} -maxdepth 1 -type f -name '*.sh' -exec chmod 700 {{}} + && find {shlex.quote(stage_dir)} -maxdepth 1 -type f -exec chmod 400 {{}} + && mv -T -- {shlex.quote(stage_dir)} {shlex.quote(self.release_dir)} && printf 'release_directory_created=true\\n'",
            {"release_directory_created"},
        )
        self._remote_raw_logging_ready = True
        env = quoted_env({
            "RELEASE_ID": self.release_id,
            "RELEASE_DIR": self.release_dir,
            "MINIMUM_FREE_BYTES": self._rack_free_bytes(),
        })
        prepared = self.run_remote(
            "racknerd",
            f"{env} {self.release_dir}/assets/prepare.sh",
            {"prepared", "candidate_image_id", "candidate_archive_sha256", "trust_key_sha256"},
            timeout=1800,
        )
        if prepared["candidate_image_id"] != self.image_id or prepared["candidate_archive_sha256"] != self.evidence["candidate_archive_sha256"]:
            raise RuntimeError("RackNerd loaded candidate identity differs from signed Gate")
        self.claimed = True
        self.stage("stage_assets_verified", {"candidate_image_id": self.image_id, **trust})

    def preflight(self) -> None:
        if self.manifest.get("schema") == 2:
            self.preflight_v2()
            return
        self.stage("production_preflight")
        env = quoted_env(
            {
                "RELEASE_DIR": self.release_dir,
                "MINIMUM_FREE_BYTES": self._rack_free_bytes(),
            }
        )
        allowed = {
                "preflight",
                "pre_switch_image_id",
                "active_container",
                "active_port",
                "free_bytes",
                "migration_status",
                "migration_195_status",
                "migration_196_status",
                "migration_197_status",
                "migration_198_status",
                "migration_199_status",
                "migration_200_status",
                "migration_201_status",
                "migration_202_status",
                "migration_203_status",
                "migration_204_status",
                "migration_205_status",
                "migration_206_status",
                "migration_208_status",
                "migration_209_status",
                "migration_211_status",
                "migration_212_status",
                "migration_214_status",
                "migration_215_status",
                "migration_216_status",
                "migration_217_status",
                "migration_218_status",
                "migration_219_status",
                "migration_220_status",
                "migration_221_status",
                "migration_222_status",
                "migration_223_status",
                "migration_224_status",
                "migration_225_status",
                "migration_226_status",
                "migration_227_status",
                "migration_228_status",
                "migration_229_status",
                "migration_230_status",
                "migration_231_status",
                "migration_232_status",
                "migration_233_status",
                "migration_234_status",
                "migration_235_status",
                "migration_236_status",
                "migration_237_status",
                "migration_238_status",
                "migration_239_status",
                "migration_240_status",
                "migration_241_status",
                "migration_242_status",
                "migration_243_status",
                "migration_244_status",
                "migration_245_status",
            }
        try:
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/preflight.sh",
                allowed,
            )
        except BaseException:
            try:
                failure = self.run_remote(
                    "racknerd",
                    f"test -f {self.release_dir}/preflight-failure && test ! -L {self.release_dir}/preflight-failure && "
                    f"{{ required_observed=$(stat -c '%U:%G:%a:%h' {self.release_dir}/preflight-failure) || exit 125; }} && test \"$required_observed\" = root:root:600:1 && "
                    f"phase=$(sed -n 's/^preflight_failure_phase=//p' {self.release_dir}/preflight-failure); "
                    f"line=$(sed -n 's/^preflight_failure_line=//p' {self.release_dir}/preflight-failure); "
                    "case \"$phase\" in identity|active_runtime|backup_contract|migration_contract|capacity|compose_contract|completed) ;; *) exit 1 ;; esac; "
                    "case \"$line\" in ''|*[!0-9]*) exit 1 ;; esac; "
                    "printf 'preflight_failure_phase=%s\\npreflight_failure_line=%s\\n' \"$phase\" \"$line\"",
                    {"preflight_failure_phase", "preflight_failure_line"},
                )
            except BaseException:
                failure = {"preflight_failure_phase": "unknown", "preflight_failure_line": "0"}
            self.stage("production_preflight_failed", failure)
            raise
        self.migration_status = values["migration_status"]
        self.migration_195_status = values["migration_195_status"]
        self.migration_196_status = values["migration_196_status"]
        self.migration_197_status = values["migration_197_status"]
        self.migration_198_status = values["migration_198_status"]
        self.migration_199_status = values["migration_199_status"]
        self.migration_200_status = values["migration_200_status"]
        self.migration_201_status = values["migration_201_status"]
        self.migration_202_status = values["migration_202_status"]
        self.migration_203_status = values["migration_203_status"]
        self.migration_204_status = values["migration_204_status"]
        self.migration_205_status = values["migration_205_status"]
        self.migration_206_status = values["migration_206_status"]
        self.migration_208_status = values["migration_208_status"]
        self.migration_209_status = values["migration_209_status"]
        self.migration_211_status = values["migration_211_status"]
        self.migration_212_status = values["migration_212_status"]
        self.migration_214_status = values["migration_214_status"]
        self.migration_215_status = values["migration_215_status"]
        self.migration_216_status = values["migration_216_status"]
        self.migration_217_status = values["migration_217_status"]
        self.migration_218_status = values["migration_218_status"]
        self.migration_219_status = values["migration_219_status"]
        self.migration_220_status = values["migration_220_status"]
        self.migration_221_status = values["migration_221_status"]
        self.migration_222_status = values["migration_222_status"]
        self.migration_223_status = values["migration_223_status"]
        self.migration_224_status = values["migration_224_status"]
        self.migration_225_status = values["migration_225_status"]
        self.migration_226_status = values["migration_226_status"]
        self.migration_227_status = values["migration_227_status"]
        self.migration_228_status = values["migration_228_status"]
        self.migration_229_status = values["migration_229_status"]
        self.migration_230_status = values["migration_230_status"]
        self.migration_231_status = values["migration_231_status"]
        self.migration_232_status = values["migration_232_status"]
        self.migration_233_status = values["migration_233_status"]
        self.migration_234_status = values["migration_234_status"]
        self.migration_235_status = values["migration_235_status"]
        self.migration_236_status = values["migration_236_status"]
        self.migration_237_status = values["migration_237_status"]
        self.migration_238_status = values["migration_238_status"]
        self.migration_239_status = values["migration_239_status"]
        self.migration_240_status = values["migration_240_status"]
        self.migration_241_status = values["migration_241_status"]
        self.migration_242_status = values["migration_242_status"]
        self.migration_243_status = values["migration_243_status"]
        self.migration_244_status = values["migration_244_status"]
        self.migration_245_status = values["migration_245_status"]
        self.stage("production_preflight_verified", values)

    def preflight_v2(self) -> None:
        self.stage("production_preflight_v2")
        remote_env = quoted_env(
            {
                "RELEASE_DIR": self.release_dir,
                "MINIMUM_FREE_BYTES": self._rack_free_bytes(),
            }
        )
        remote_values = self.run_remote(
            "racknerd",
            f"{remote_env} {self.active_assets}/preflight.sh",
            {
                "snapshot_b64",
                "preflight",
                "active_container",
                "active_port",
                "pre_switch_image_id",
                "free_bytes",
                "migration_status",
                "migration_pending_count",
                "candidate_pending_names",
                "candidate_pending_checksums",
                "candidate_catalog_sha256",
                "candidate_checksum_policy_sha256",
                "candidate_plan_pending_count",
            },
        )
        if remote_values.get("preflight") != "pass":
            raise RuntimeError("production v2 preflight failed")
        snapshot = decode_snapshot(remote_values["snapshot_b64"])
        if snapshot.get("current_image_id") != self.evidence["production_current_image_id"]:
            raise RuntimeError("production current image differs from signed Gate")
        if snapshot_sha256(snapshot) != self.evidence.get("production_snapshot_sha256"):
            raise RuntimeError("production snapshot differs from signed Gate")
        plan = plan_migrations(self.manifest["migration_catalog"], snapshot["schema_migrations"])
        if plan["conflicts"]:
            raise RuntimeError("production migration checksum conflict")
        if not plan["existing_checksums_verified"]:
            raise RuntimeError("production existing migration checksums are not verified")
        signed = self.evidence["migration_evidence"]["pending"]
        actual = [{"filename": item["filename"], "checksum": item["checksum"]} for item in plan["pending"]]
        expected = [{"filename": item.get("filename"), "checksum": item.get("checksum")} for item in signed]
        if actual != expected:
            raise RuntimeError("production pending migration plan differs from signed Gate")
        if billing_baseline.selection(self.manifest) and (
                actual or snapshot["production_current_commit_sha"] != self.manifest["recovery_gate"]["base_commit"]):
            raise RuntimeError("billing database baseline source or migration plan changed")
        if remote_values.get("pre_switch_image_id") != snapshot.get("current_image_id"):
            raise RuntimeError("production current image changed during preflight")
        if remote_values.get("migration_pending_count") != str(len(actual)):
            raise RuntimeError("production pending count differs from signed Gate")
        if remote_values.get("migration_status") != ("verified" if not actual else "absent"):
            raise RuntimeError("production migration status differs from signed Gate")
        expected_names = ",".join(sorted(item["filename"] for item in actual))
        expected_checksums = ",".join(item["checksum"] for item in sorted(actual, key=lambda item: (item["filename"], item["checksum"])))
        if remote_values.get("candidate_pending_names") != expected_names:
            raise RuntimeError("candidate pending migration names differ from signed Gate")
        if remote_values.get("candidate_pending_checksums") != expected_checksums:
            raise RuntimeError("candidate pending migration checksums differ from signed Gate")
        if remote_values.get("candidate_catalog_sha256") != plan["catalog_sha256"]:
            raise RuntimeError("candidate migration catalog differs from signed Gate")
        if remote_values.get("candidate_checksum_policy_sha256") != plan["checksum_policy_sha256"]:
            raise RuntimeError("candidate migration checksum policy differs from signed Gate")
        if remote_values.get("candidate_plan_pending_count") != str(len(actual)):
            raise RuntimeError("candidate pending migration count differs from signed Gate")
        self.production_snapshot = snapshot
        self.migration_plan = plan
        self.migration_status = "pending" if actual else "verified"
        self.stage("production_preflight_v2_verified", {
            "production_current_image_id": snapshot.get("current_image_id", ""),
            "pending_count": str(len(actual)),
            "existing_count": str(len(plan["existing"])),
            "catalog_sha256": plan["catalog_sha256"],
        })

    @property
    def blue_green(self) -> bool:
        return "online_migration" in getattr(self, "manifest", {}) and self.deployment_mode == "blue-green"

    def blue_green_action(self, action: str, fields: set[str], timeout: int = 300) -> dict[str, str]:
        if not self.blue_green:
            raise RuntimeError("missing signed blue-green policy")
        script = f'''set -Eeuo pipefail
export RELEASE_DIR={shlex.quote(self.release_dir)}
domain={shlex.quote(self.profile["public_domain"])}
direct_ip={shlex.quote(self.profile["direct_public_ip"])}
claim=/opt/sub2api/releases/.active-release
[[ -d $claim && ! -L $claim ]]
printf '%s  %s\\n' {sha256_file(self.gate_dir / 'gate.json')} "$claim/gate.json" {sha256_file(self.gate_dir / 'gate.sig')} "$claim/gate.sig" | sha256sum --status -c -
source {self.active_assets}/context.sh
bg_action {shlex.quote(action)}
'''
        return self.run_remote("racknerd", script, fields, timeout=timeout)

    def verify_blue_green_routes(self, instance: str, background: bool, phase: str, *, identity: dict | None = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", instance):
            raise RuntimeError("invalid public instance identity")
        domain = self.environment.public_domain
        evidence = {**(identity or {}), "instance_id": instance, "background_ready": str(background).lower()}
        for name, route in (("direct", self.environment.direct_route), ("relay", self.environment.relay_route)):
            script = f'''set -Eeuo pipefail
headers=$(mktemp)
trap 'rm -f -- "$headers"' EXIT
code=$(curl -fsS -H 'Connection: close' -H 'Cache-Control: no-cache' -D "$headers" -o /dev/null -w '%{{http_code}}' --connect-timeout 3 --max-time 5 --resolve {shlex.quote(domain + ':443:' + route['address'])} {shlex.quote('https://' + domain + '/health')})
[[ $code == 200 ]]
awk -v instance={shlex.quote(instance)} -v background={str(background).lower()} '
  {{sub(/\\r$/, "")}}
  tolower($1)=="x-sub2api-instance:" {{if (++ids!=1 || NF!=2 || $2!=instance) exit 1}}
  tolower($1)=="x-sub2api-background-ready:" {{if (++roles!=1 || NF!=2 || $2!=background) exit 1}}
  END {{if (ids!=1 || roles!=1) exit 1}}' "$headers"
printf 'version_verified=pass\\n'
'''
            values = self.run_remote(route["observer"], script, {"version_verified"}, timeout=30)
            if values.get("version_verified") != "pass":
                raise RuntimeError("public version could not be confirmed")
            evidence[name] = "pass"
        self.record_blue_green(phase, evidence)

    def record_blue_green(self, phase: str, evidence: dict[str, str]) -> None:
        matching = [event for event in self.result["history"] if event.get("stage") == phase]
        if not matching:
            self.stage(phase, evidence)
        elif len(matching) != 1 or matching[0].get("evidence") != evidence:
            raise RuntimeError("inconsistent blue-green receipt: " + phase)

    def resume_blue_green(self, action: str) -> None:
        history = {event["stage"]: event.get("evidence", {}) for event in self.result["history"]}
        if (not self.blue_green or history.get("blue_green_backup_verified", {}).get("online_backup") != "pass"
                or "nginx_ingress_applied" not in history or "blue_green_baseline_verified" not in history):
            raise RuntimeError("blue-green backup or ingress receipt is unavailable")
        self.backup_values = history.get('backup_verified', {})
        if history['blue_green_backup_verified'].get('promoted_receipt_sha256') != promoted_receipt_sha(self.release_id, self.backup_values):
            raise RuntimeError('interrupted release backup receipt differs')
        if 'blue_green_reverse_drained' in history:
            if action != 'rollback':
                raise RuntimeError('drained rollback cannot resume forward')
            self.validate_reverse_drain(history['blue_green_reverse_drained'])
            return
        consumed = self.remote_gate_consumed()
        if consumed is None:
            raise RuntimeError("cannot determine remote Gate state")
        if self.result.get('status') == 'verified' and not consumed:
            raise RuntimeError('verified release cannot replay production steps')
        if consumed:
            if action != "continue" or "blue_green_consume_ready" not in history:
                raise RuntimeError("consumed Gate cannot be rolled back or replayed")
            self.verify_blue_green_routes(f"{self.release_id}-candidate", True, "blue_green_promoted")
            cleanup = self.finish_consumed_cleanup()
            self.result["status"] = "verified"
            self.stage("production_verified_after_reconciliation", {**history['blue_green_consume_ready'], "gate_consumed": "true", **cleanup})
            return
        phase = self.blue_green_action("resume-phase", {"resume_phase"})["resume_phase"]
        self.stage("blue_green_resuming", {"resume_phase": phase, "action": action})
        if action == "rollback" and phase in {"route", "observe", "reverse"}:
            self.reverse_blue_green()
            return
        if action != "continue" or phase not in {"switch", "route", "observe", "promote"}:
            raise RuntimeError("unsafe blue-green resume direction")
        self.resume_phase = phase
        if 'candidate_healthy' in history:
            self.check_blue_green_start_capacity(candidate=history['candidate_healthy'])
        if phase == "switch":
            if "candidate_healthy" not in history:
                self.bind_migration_plan()
                self.switch()
            pending = {step['filename'] for step in self.evidence['migration_evidence']['pending']}
            self.migration_plan = {'existing': [item for item in self.manifest['migration_catalog'] if item['filename'] not in pending]}
            self.postflight_migration_hooks_v2()
        elif "candidate_healthy" not in history:
            raise RuntimeError("candidate readiness was not recorded")
        if phase == "promote" or (phase == "observe" and "blue_green_promotion_ready" in history):
            ready = history["blue_green_promotion_ready"]
            if not all(isinstance(ready.get(key), dict) for key in ("direct", "relay", "verified", "attribution")):
                raise RuntimeError("public verification receipts are missing")
            self.complete_switch("blue-green", ready["direct"], ready["relay"], ready["verified"], ready["attribution"])
        else:
            self.verify_and_finalize()

    def reverse_blue_green(self) -> None:
        self.stage("blue_green_rollback_intent")
        values = self.rollback_route()
        self.verify_blue_green_routes(values["rollback_instance"], True, "blue_green_rollback_verified")
        self.stage("blue_green_reverse_draining", timeout=3900)
        drained = self.blue_green_action("reverse-drain", {"reverse_drain"} | BLUE_GREEN_DRAIN_FIELDS, timeout=3900)
        self.validate_reverse_drain(drained)
        restored = self.restore_backup_units(quoted_env({"STATE_ROOT": "/opt/sub2api/backups/release-state", "STATE_DIR": self.state_dir}))
        self.stage("blue_green_reverse_drained", {**drained, **restored})

    def validate_reverse_drain(self, drained: dict) -> None:
        candidate = next(event['evidence'] for event in self.result['history'] if event['stage'] == 'candidate_healthy')
        if (drained.get("reverse_drain") != "drained" or drained.get("drain_zero_samples") != "3"
                or drained.get('drained_instance') != f'{self.release_id}-candidate'
                or drained.get('drained_boot') != candidate['candidate_boot']
                or not re.fullmatch('[a-f0-9]{64}', drained.get('settlement_receipt_sha256', ''))):
            raise RuntimeError("candidate drain unconfirmed")

    def finish_blue_green_rollback(self) -> dict[str, str]:
        history = {event['stage']: event.get('evidence', {}) for event in self.result['history']}
        if not self.blue_green or 'blue_green_reverse_drained' not in history:
            raise RuntimeError("rollback requires confirmed reverse drain")
        self.validate_reverse_drain(history['blue_green_reverse_drained'])
        prior = history['blue_green_rollback_verified']
        if prior['instance_id'] != history['blue_green_baseline_verified']['instance_id']:
            raise RuntimeError('rollback instance differs from original slot')
        status_script = f'''set -Eeuo pipefail
claim=/opt/sub2api/releases/.active-release
release={shlex.quote(self.release_dir)}
[[ ! -e $release/.consumed && ! -L $release/.consumed && ! -L $release/.recovered && ! -L $claim ]]
if [[ -d $release/.recovered ]]; then
  [[ ! -e $claim ]]
  claim=$release/.recovered
  phase=recovered
elif [[ -f $claim/plaintext-cleaned && ! -L $claim/plaintext-cleaned ]]; then
  phase=cleaned
else
  phase=retire
fi
[[ -d $claim && ! -L $claim/gate.json && ! -L $claim/gate.sig ]]
printf '%s  %s\\n' {sha256_file(self.gate_dir / 'gate.json')} "$claim/gate.json" {sha256_file(self.gate_dir / 'gate.sig')} "$claim/gate.sig" | sha256sum --status -c -
printf 'phase=%s\\n' "$phase"
'''
        phase = self.run_remote('racknerd', status_script, {'phase'})['phase']
        if phase not in {'retire', 'cleaned', 'recovered'}:
            raise RuntimeError('rollback claim state is unconfirmed')
        if phase == 'retire':
            self.rollback_nginx_ingress()
        self.verify_blue_green_routes(prior["instance_id"], True, "blue_green_rollback_verified")
        env = quoted_env({"RELEASE_DIR": self.release_dir})
        if phase == 'retire':
            if self.blue_green_action("retire", {"candidate_retired"}).get('candidate_retired') != 'true':
                raise RuntimeError('rollback candidate retirement unconfirmed')
            cleaned = self.run_remote("racknerd", f"{env} {self.active_assets}/cleanup-state.sh", {"plaintext_state_removed", "state_cleanup"})
            if cleaned.get("plaintext_state_removed") != "true":
                raise RuntimeError("blue-green rollback cleanup is incomplete")
        if phase != 'recovered':
            self.run_remote("racknerd", f"{env} {self.active_assets}/reconcile.sh", {"release_claim_reconciled"})
        script = recovered_claim_probe_script(self.release_id, self.image_id, sha256_file(self.gate_dir / "gate.json"), sha256_file(self.gate_dir / "gate.sig"))
        recovered = self.run_remote("racknerd", script, RECOVERED_CLAIM_FIELDS)
        validate_recovered_claim_evidence(recovered, self.image_id, self.manifest["production_current_image_id"])
        return recovered

    def verify_public_health_routes(self, phase: str) -> tuple[dict[str, str], dict[str, str]]:
        """Verify both public HTTPS health routes without issuing a model request.

        Production canary credentials and upstream model availability are not a
        reliable deployment gate. Keep the route/HTTPS health assertion here,
        and explicitly record streaming as not checked so the final report does
        not overstate coverage.
        """
        self.stage(f"{phase}_public_health_preflight", timeout=1500)
        direct_route = self.environment.direct_route
        relay_route = self.environment.relay_route
        def health_script(route_ip: str) -> str:
            domain = shlex.quote(self.profile["public_domain"])
            ip = shlex.quote(route_ip)
            return (
                "set -Eeuo pipefail; "
                "route_health=fail; http_code=000; curl_exit=0; attempts=0; "
                "for attempt in $(seq 1 30); do "
                "attempts=$attempt; set +e; "
                f"code=$(curl -sS --connect-timeout 3 --max-time 5 --resolve {domain}:443:{ip} "
                f"-o /dev/null -w '%{{http_code}}' https://{domain}/health 2>/dev/null); "
                "curl_exit=$?; set -e; "
                "[[ $code =~ ^[0-9]{3}$ ]] || code=000; http_code=$code; "
                "if [[ $curl_exit == 0 && $http_code == 200 ]]; then route_health=pass; break; fi; "
                "[[ $attempt == 30 ]] || sleep 1; "
                "done; "
                "printf 'route_health=%s\\nhttp_code=%s\\ncurl_exit=%s\\nattempts=%s\\nstreaming=not_checked\\n' "
                "\"$route_health\" \"$http_code\" \"$curl_exit\" \"$attempts\""
            )

        direct = self.run_remote(
            direct_route["observer"],
            health_script(direct_route["address"]),
            {"route_health", "http_code", "curl_exit", "attempts", "streaming"},
        )
        dmit = self.run_remote(
            relay_route["observer"],
            health_script(relay_route["address"]),
            {"route_health", "http_code", "curl_exit", "attempts", "streaming"},
        )
        route_evidence = {
            "direct_route_health": direct["route_health"],
            "direct_http_code": direct["http_code"],
            "direct_curl_exit": direct["curl_exit"],
            "direct_attempts": direct["attempts"],
            "dmit_route_health": dmit["route_health"],
            "dmit_http_code": dmit["http_code"],
            "dmit_curl_exit": dmit["curl_exit"],
            "dmit_attempts": dmit["attempts"],
        }
        if direct["route_health"] != "pass" or dmit["route_health"] != "pass":
            self.stage(f"{phase}_public_health_failed", route_evidence)
            raise RuntimeError(f"{phase} public health route verification failed")
        direct.update({"user_agent": "", "attempt_user_agents": ""})
        dmit.update({"user_agent": "", "attempt_user_agents": ""})
        self.stage(
            f"{phase}_public_health_verified",
            {
                "direct_attempt": "not_checked",
                "dmit_attempt": "not_checked",
                "direct_streaming": "not_checked",
                "dmit_streaming": "not_checked",
                **route_evidence,
            },
        )
        return direct, dmit

    def freeze(self) -> None:
        self.stage("freeze", timeout=2400)
        self.mask_intent = True
        freeze_env = quoted_env({"RELEASE_DIR": self.release_dir})
        downtime = getattr(self, "deployment_mode", None) == "downtime"
        checks = {'backup_units_masked', 'traffic_preserved', 'release_state_captured'}
        if not downtime:
            checks.add("outbox_checkpoint")
        values = self.run_remote(
            "racknerd",
            f"{freeze_env} {self.active_assets}/freeze-backup.sh",
            checks | {"state_dir", "pre_switch_image_id", "compose_sha256"},
            timeout=2400,
        )
        self.frozen = True
        self.units_masked = True
        if values["state_dir"] != self.state_dir:
            raise RuntimeError("freeze state directory differs from release state")
        if any(values.get(field) != "true" for field in checks):
            raise RuntimeError("release freeze evidence is incomplete")
        if (downtime or self.blue_green) and values.get("pre_switch_image_id") != self.evidence["production_current_image_id"]:
            raise RuntimeError("frozen application differs from signed baseline")
        self.stage("release_state_captured", values)

    def _rack_free_bytes(self) -> int:
        return rack_free_bytes(self.profile, capacity_v1(getattr(self, 'manifest', {})))

    def _transport_budget(self) -> tuple[int, int]:
        report = getattr(self, 'capacity_report', None)
        estimates = report.get('estimates') if isinstance(report, dict) else None
        fixed_reserve = capacity_v1(self.manifest)
        if (not isinstance(estimates, dict) or report.get('status') != 'verified'
                or report.get('release_id') != self.release_id or self.manifest.get('release_id') != self.release_id
                or estimates.get('release_transport') != 'release-v2'
                or estimates.get('capacity_policy') != (CAPACITY_POLICY if fixed_reserve else None)
                or self.manifest.get('deployment_mode') != self.deployment_mode
                or (self.deployment_mode != 'downtime' and not self.blue_green)):
            raise RuntimeError('unproven release-v2 capacity report')
        daily = estimates.get('next_daily_bytes')
        floor = backup_free_bytes(self.profile, fixed_reserve, reserve=True)
        rack_floor = self._rack_free_bytes()
        if (type(daily) is not int or not 0 < daily < 10 ** 18 or
                not (FIXED_FREE_BYTES if fixed_reserve else 10 * 1024 ** 3) <= rack_floor < 10 ** 18 or
                not (FIXED_FREE_BYTES if fixed_reserve else 5905580032) <= floor < 10 ** 18):
            raise RuntimeError('invalid release-v2 daily reserve')
        candidate = report.get('candidate')
        kind = estimates.get('migration_kind')
        if (not isinstance(candidate, dict)
                or any(type(candidate.get(key)) is not int or candidate[key] <= 0
                       for key in ('candidate_size', 'unpacked_bytes'))
                or type(estimates.get('encrypted_bytes')) is not int or not 0 < estimates['encrypted_bytes'] <= daily
                or type(estimates.get('migration_bytes')) is not int or estimates['migration_bytes'] < 0
                or kind not in ('none', 'empty_table', 'unknown', SIGNED_MIGRATION_CAPACITY)):
            raise RuntimeError('invalid release-v2 production estimates')
        if kind == SIGNED_MIGRATION_CAPACITY and (
                report.get('mode') != 'full' or candidate['candidate_size'] != self.evidence.get('candidate_size')
                or self.manifest.get('expires_at', 0) <= int(time.time())
                or estimates['migration_bytes'] != MIGRATION_319_329_BUDGET_BYTES
                or report.get('migration_capacity') != signed_migration_capacity_record(self.manifest, self.evidence)):
            raise RuntimeError('release migration capacity does not match the signed VM Gate')
        for role in ('racknerd', 'backup'):
            node = report.get('nodes', {}).get(role, {})
            measurements = node.get('measurements', {})
            allocation_units(role, measurements)
            filesystems = node.get('filesystems', [])
            if (node.get('sufficient') is not True or fixed_reserve and (
                    not filesystems or any(device.get('reserve_bytes') != FIXED_FREE_BYTES for device in filesystems))):
                raise RuntimeError('unproven release-v2 storage identity')
        return floor, daily

    def _check_release_storage(self, *, sealed: bool, actual: int = 0, plain: int = 0,
                               capture_daily: int = 0, extract: int = 0) -> tuple[int, int]:
        """Recheck both devices without cleanup. Installed images are already on disk."""
        floor, daily = self._transport_budget()
        report = self.capacity_report
        estimates = report['estimates']
        previous = report['nodes']
        current = {}
        for role, node in (('racknerd', self.environment.direct_route['target_node']),
                           ('backup', self.environment.deployment['backup_upload']['node'])):
            self.environment.assert_current()
            self.runner.assert_configuration_current()
            observed = measure(self.runner, node, role, release_id=self.release_id)
            if any(observed[key] != value for key, value in previous[role]['measurements'].items()
                   if key.endswith(('_device', '_allocation_unit'))):
                raise RuntimeError('release-v2 storage identity changed')
            current[role] = observed
        rack = current['racknerd']
        encrypted = max(estimates['encrypted_bytes'], actual, plain)
        daily = max(daily, actual, capture_daily)
        if not sealed:
            # A growing log can change the estimate between preflight and capture.
            # Raise both budgets without mutating the original report.
            fresh = backup_estimates(rack, current['backup'])
            encrypted = max(encrypted, fresh['encrypted_bytes'])
            daily = max(daily, fresh['next_daily_bytes'])
        migration = estimates['migration_bytes']
        kind = estimates['migration_kind']
        if kind == SIGNED_MIGRATION_CAPACITY:
            snapshot = self.production_snapshot
            if snapshot_sha256(snapshot) != self.manifest.get('production_snapshot_sha256'):
                raise RuntimeError('live production snapshot differs from the migration capacity binding')
            self.environment.assert_current()
            self.runner.assert_configuration_current()
            if not migration_capacity_covers_production(self.runner, self.environment.direct_route['target_node'],
                                                        rack['database_device'], snapshot, self.manifest,
                                                        self.evidence['migration_capacity']):
                kind = 'unknown'
        if kind == 'unknown':
            migration = max(migration, rack['database_bytes'])
        costs = release_backup_phases(rack, encrypted, daily, migration, sealed=sealed, extract=extract)
        dual = report.get('dual_instance', {})
        for phase in costs.values():
            for name, amount in dual.get('additional_disk_bytes', {}).items():
                phase[name] = phase.get(name, 0) + allocated(amount, rack[name + '_allocation_unit'])
        production = filesystem_peaks('racknerd', rack, costs, self._rack_free_bytes(),
                                      inode_costs=dual.get('additional_disk_inodes'))
        pending = release_store_phases(current['backup'], encrypted, daily, sealed=sealed,
                                       fixed_reserve=capacity_v1(self.manifest))
        backup = filesystem_peaks('backup', current['backup'], pending, floor)
        if not all(device['sufficient'] for device in production + backup):
            raise RuntimeError('insufficient release-v2 capture or promotion capacity')
        if not sealed:
            return next(device['peak_write_bytes'] for device in production if 'state' in device['paths']), daily
        # After promotion the profile directory also exists. Do not charge it twice.
        releases = next(device for device in backup if 'releases' in device['paths'])
        return releases['required_bytes'] - pending['promotion']['releases'], daily

    def _generate_backup(self, attempt: int, *, capture_daily: int = 0, capture_bytes: int = 0) -> dict[str, str]:
        attempt_id = f"{self.release_id}-{attempt}"
        backup_values = {"RELEASE_DIR": self.release_dir, "BACKUP_ATTEMPT_ID": attempt_id}
        upload = self.environment.deployment["backup_upload"]
        backup_values.update({
            "BACKUP_UPLOAD_HOST": self.environment.servers[upload["node"]]["host"],
            "BACKUP_UPLOAD_USER": upload["user"],
            "BACKUP_UPLOAD_KEY": upload["key_path"],
            "BACKUP_UPLOAD_PORT": upload["port"],
        })
        if self.manifest.get("recovery_gate", {}).get("schema") == 2:
            backup_values["AGE_RECIPIENT_FILE"] = f"{self.release_dir}/backup-recipient.txt"
        v2 = release_transport_v2(self.manifest)
        if v2:
            if attempt != 1:
                raise RuntimeError('release-v2 must not recapture')
            minimum, daily = self._transport_budget()
            if (type(capture_daily) is not int or not daily <= capture_daily < 10 ** 18
                    or type(capture_bytes) is not int or not 0 < capture_bytes < 10 ** 18):
                raise RuntimeError('unverified release-v2 capture reserve')
            rack = self.capacity_report['nodes']['racknerd']['measurements']
            backup_values.update(RELEASE_TRANSPORT_V2=1, RELEASE_MINIMUM_FREE_BYTES=minimum,
                                 RELEASE_NEXT_DAILY_BYTES=capture_daily,
                                 RELEASE_PRODUCTION_FLOOR=self._rack_free_bytes(),
                                 RELEASE_CAPTURE_BYTES=capture_bytes, RELEASE_STATE_DEVICE=rack['state_device'],
                                 RELEASE_STATE_UNIT=rack['state_allocation_unit'])
        backup_env = quoted_env(backup_values)
        fields = BACKUP_FIELDS
        if getattr(self, "deployment_mode", None) == "downtime" or self.blue_green:
            fields = fields.union(ONLINE_FIELDS)
        try:
            return self.run_remote(
                "racknerd",
                f"RELEASE_LOCK_HELD=false {backup_env} {self.active_assets}/backup.sh",
                fields.union(TRANSFER_FIELDS) if v2 else fields,
                timeout=2400,
            )
        except BaseException as backup_error:
            reconciled = False
            for delay in (0, *BACKUP_RESULT_RECONCILE_RETRY_DELAYS):
                if delay:
                    time.sleep(delay)
                try:
                    values = self.run_remote(
                        "racknerd",
                        f"set -Eeuo pipefail; state={shlex.quote(self.state_dir)}; "
                        "test -f \"$state/backup-result\" && test ! -L \"$state/backup-result\" && "
                        "test -f \"$state/backup-result.sha256\" && test ! -L \"$state/backup-result.sha256\" && "
                        "{ required_observed=$(stat -c '%U:%G:%a' \"$state/backup-result\") || exit 125; } && test \"$required_observed\" = root:root:400 && "
                        "{ required_observed=$(stat -c '%U:%G:%a' \"$state/backup-result.sha256\") || exit 125; } && test \"$required_observed\" = root:root:400 && "
                        "(cd \"$state\" && sha256sum -c backup-result.sha256 >/dev/null) && "
                        "{ required_observed=$(grep -c '^[a-z_][a-z0-9_]*=' \"$state/backup-result\") || exit 125; } && "
                        f"test \"$required_observed\" = {len(fields)} && "
                        "cat \"$state/backup-result\"",
                        fields,
                    )
                    if v2:
                        # Bind the second read to the exact result bytes already received.
                        ordered = online_receipt(self.release_id, values)
                        raw = ''.join(f'{k}={v}\n' for k, v in ordered.items()).encode()
                        digest = hashlib.sha256(raw).hexdigest()
                        values.update(self.run_remote(
                            "racknerd",
                            f"set -Eeuo pipefail; state={shlex.quote(self.state_dir)}; "
                            f"cd \"$state\" && printf '%s  backup-result\\n' {digest} | sha256sum -c --status - && "
                            + TRANSFER_RECONCILE,
                            TRANSFER_FIELDS,
                        ))
                    self.stage("backup_result_reconciled", {"backup_result_reconciled": "true"})
                    reconciled = True
                    break
                except BaseException:
                    try:
                        failure = self.run_remote(
                            "racknerd",
                            f"set -Eeuo pipefail; state={shlex.quote(self.state_dir)}; "
                            "if test -f \"$state/backup-failure\" && test ! -L \"$state/backup-failure\" && "
                            f"{{ required_observed=$(sed -n 's/^attempt_id=//p' \"$state/backup-failure\") || exit 125; }} && test \"$required_observed\" = {shlex.quote(attempt_id)}; then "
                            "stage=$(sed -n 's/^stage=//p' \"$state/backup-failure\"); "
                            "code=$(sed -n 's/^exit_code=//p' \"$state/backup-failure\"); "
                            "printf 'backup_failure_stage=%s\\nbackup_failure_exit_code=%s\\n' \"$stage\" \"$code\"; "
                            "else printf 'backup_failure_stage=absent\\nbackup_failure_exit_code=absent\\n'; fi",
                            {"backup_failure_stage", "backup_failure_exit_code"},
                        )
                    except BaseException:
                        continue
                    if failure["backup_failure_stage"] != "absent":
                        raise BackupGenerationFailure(
                            f"production backup failed at stage={failure['backup_failure_stage']} "
                            f"exit_code={failure['backup_failure_exit_code']}",
                            failure,
                        ) from backup_error
            if not reconciled:
                raise backup_error
        return values

    def backup(self) -> None:
        manifest = getattr(self, 'manifest', {})
        v2 = release_transport_v2(manifest)
        capacity = getattr(self, 'capacity_report', None)
        if v2:
            capture_bytes, capture_daily = self._check_release_storage(sealed=False)
        elif ((capacity or {}).get('estimates', {}).get('release_transport') == 'release-v2'
              or manifest.get('schema') == 2 and manifest.get('release_asset_sha256', {}).get(
                  '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/backup.sh')):
            # Never execute a signed historical backup with different local assets.
            raise RuntimeError('release backup assets do not match the signed contract')
        # The 600s history entry is a progress hint. The SSH command and
        # the non-renewable clock in backup.sh both have a 2400s ceiling.
        self.stage("backup", timeout=600)
        values: dict[str, str] | None = None
        generation_delays = (0,) if v2 else (0, *BACKUP_GENERATION_UPLOAD_RETRY_DELAYS)
        for attempt, delay in enumerate(generation_delays, start=1):
            if delay:
                time.sleep(delay)
            try:
                if v2:
                    values = self._generate_backup(attempt, capture_daily=capture_daily, capture_bytes=capture_bytes)
                else:
                    values = self._generate_backup(attempt)
                break
            except BackupGenerationFailure as error:
                failure = error.failure
                evidence = {
                    "backup_failure_stage": str(failure.get("backup_failure_stage", "unknown")),
                    "backup_failure_exit_code": str(failure.get("backup_failure_exit_code", "unknown")),
                    "backup_generation_attempt": str(attempt),
                }
                self.stage("backup_generation_failed", evidence)
                if evidence["backup_failure_stage"] != "upload" or attempt == len(generation_delays):
                    raise
        if values is None:
            raise RuntimeError("production backup did not produce a result")
        if v2:
            values = dict(values)
            transfers = values.pop('backup_transfer_attempt', '')
            tar_size = values.pop('recovery_tar_size', '')
            extract = values.pop('recovery_extract_bytes', '')
            name = re.fullmatch(r'sub2api-([0-9]{8}T[0-9]{6}Z)\.tar\.age', values.get('transport_artifact', ''))
            if (transfers not in ('1', '2', '3') or not re.fullmatch(r'[1-9][0-9]{0,17}', tar_size)
                    or not re.fullmatch(r'[1-9][0-9]{0,17}', extract)
                    or not name or values.get('artifact') != f'sub2api-{self.release_id}-{name[1]}.tar.age'
                    or name[1] > values.get('redis_started_at', '')):
                raise RuntimeError('release-v2 transfer evidence is invalid')
        self.backup_values = values
        if values.get("local_restore_point_ready") != "true":
            raise RuntimeError("local coordinated restore point is not ready")
        if getattr(self, 'deployment_mode', None) == 'downtime' or self.blue_green:
            if online_receipt(self.release_id, values)['backup_attempt_id'] != f'{self.release_id}-{attempt}':
                raise RuntimeError('downtime backup attempt differs')
        artifact_size = values.get("artifact_size", "")
        if not isinstance(artifact_size, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", artifact_size):
            raise RuntimeError("backup artifact size is invalid")
        # Legacy transports copy at promotion. V2 has already charged the one
        # payload to releases, including on an idempotent promotion retry.
        if not v2:
            daily_reserve = promotion_reserve(capacity, int(artifact_size)) if capacity is not None else 0
        minimum_free = backup_free_bytes(self.profile, capacity_v1(manifest), reserve=capacity is not None)
        if v2:
            if int(artifact_size) >= 10 ** 18:
                raise RuntimeError('release-v2 backup artifact size is invalid')
            minimum_after_copy, daily_reserve = self._check_release_storage(
                sealed=True, actual=int(artifact_size), plain=int(tar_size), capture_daily=capture_daily, extract=int(extract),
            )
            self.stage("backup_transfer_verified", {"backup_transfer_attempt": transfers,
                                                    "backup_attempt_id": values["backup_attempt_id"],
                                                    "recovery_tar_size": tar_size, "recovery_extract_bytes": extract})
        elif getattr(self, 'before_claim_guard', None) is not None:
            from .capacity import filesystem_peaks, measure

            if capacity is None:
                raise RuntimeError('before-claim backup estimate unavailable')
            self.environment.assert_current()
            self.runner.assert_configuration_current()
            storage = measure(self.runner, self.environment.deployment['backup_upload']['node'], 'backup')
            phases = {'promotion': {'releases': int(artifact_size), 'daily': daily_reserve}}
            devices = filesystem_peaks('backup', storage, phases, minimum_free)
            if not all(device['sufficient'] for device in devices):
                raise RuntimeError('insufficient before-claim backup promotion capacity')
            storage_check = {'last_required_free_bytes': next(device['required_bytes'] for device in devices
                                                              if 'releases' in device['paths'])}
        else:
            storage_check = ensure_backup_capacity(
                self.runner, self.environment, self.profile["minimum_backup_free_bytes"],
                self.gate_dir.parent, self.release_id, pending_write_bytes=int(artifact_size), next_daily_bytes=daily_reserve,
            )
        if not v2:
            minimum_after_copy = minimum_free
            if capacity is not None:
                minimum_after_copy = max(minimum_free, storage_check['last_required_free_bytes'] - int(artifact_size))
        promotion_script = MAINTENANCE_ROOT / "promote-backup.sh"
        temp_dir: str | None = None
        staging_error: BaseException | None = None
        for delay in (0, *BACKUP_PROMOTION_STAGING_RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                if temp_dir is None:
                    temp_dir = self.runner.create_temp_dir("backup", "/srv/sub2api-backups", "release-promote")
                self.runner.upload_file("backup", promotion_script, f"{temp_dir}/promote-backup.sh", 0o700)
                staging_error = None
                break
            except BaseException as error:
                staging_error = error
        if staging_error is not None or temp_dir is None:
            assert staging_error is not None
            raise staging_error
        remote = f"{temp_dir}/promote-backup.sh"
        try:
            promote_env = quoted_env(
                {
                    "RELEASE_ID": self.release_id,
                    "TRANSPORT_ARTIFACT_NAME": values["transport_artifact"],
                    "ARTIFACT_SHA256": values["artifact_sha256"],
                    "MINIMUM_FREE_BYTES": minimum_free,
                    "NEXT_DAILY_BYTES": daily_reserve,
                    **({"ARTIFACT_SIZE": artifact_size, "RELEASE_TRANSPORT_V2": 1} if v2 else {}),
                }
            )
            promoted = None
            last_error: BaseException | None = None
            for attempt, delay in enumerate((0, *BACKUP_PROMOTION_RETRY_DELAYS), start=1):
                if delay:
                    time.sleep(delay)
                try:
                    promoted = self.run_remote(
                        "backup",
                        f"{promote_env} {remote}",
                        {"backup_promotion", "release_artifact", "release_sha256", "release_free_bytes"},
                        timeout=600,
                    )
                    break
                except BaseException as error:
                    last_error = error
            if promoted is None:
                assert last_error is not None
                raise last_error
        finally:
            self.run_remote("backup", f"rm -rf {temp_dir} && printf 'cleanup=true\\n'", {"cleanup"})
        if promoted["release_sha256"] != values["artifact_sha256"]:
            raise RuntimeError("promoted recovery point checksum differs from RackNerd")
        free_bytes = promoted.get("release_free_bytes", "")
        if (not isinstance(free_bytes, str) or not re.fullmatch(r"0|[1-9][0-9]{0,18}", free_bytes)
                or int(free_bytes) < minimum_after_copy):
            raise RuntimeError("promoted recovery point has insufficient backup capacity")
        self.backup_values = {**values, **promoted}
        if getattr(self, 'deployment_mode', None) == 'downtime' or self.blue_green:
            promoted_receipt_sha(self.release_id, self.backup_values)
        self.stage("backup_verified", self.backup_values)

    def _downtime_command(self, phase: str, script: str, fields: set[str], *,
                          report: bytes | None = None) -> dict[str, str]:
        try:
            if report is not None:
                # Keep the report out of process arguments and structured logs.
                command = "IFS= read -r BILLING_DATABASE_BASELINE_B64 && export BILLING_DATABASE_BASELINE_B64 && " + script
                return self.run_remote_with_input("racknerd", command, fields, base64.b64encode(report) + b"\n",
                                                  timeout=BILLING_COMMAND_TIMEOUT)
            return self.run_remote('racknerd', script, fields, timeout=DOWNTIME_COMMAND_TIMEOUT)
        except (RemoteCommandFailed, *SSH_TRANSPORT_ERRORS) as error:
            if isinstance(error, RemoteCommandFailed):
                reason = DOWNTIME_FAILURE_CODES.get(error.exit_code, 'unknown')
            else:
                reason = 'ssh_timeout' if isinstance(error, TimeoutError) else 'ssh_disconnected'
            if reason in {'sample_timeout', 'ssh_timeout', 'ssh_disconnected'}:
                self.result['status'] = 'blocked_reconciliation'
            self.stage('downtime_command_failed', {'operation': phase, 'downtime_failure_code': reason})
            if reason in {'ssh_timeout', 'ssh_disconnected'}:
                raise RuntimeError(f'downtime command unconfirmed: {reason}') from None
            raise

    def observe_downtime_requests(self, ready: threading.Event) -> dict[str, str]:
        command = f'''set -Eeuo pipefail
deploy_dir=/opt/sub2api
export RELEASE_DIR={shlex.quote(self.release_dir)}
source {shlex.quote(self.active_assets)}/context.sh
source "$assets_dir/downtime.sh"
observe_downtime_requests
'''
        fields = {'active_connections', 'persistent_connections'}
        samples = peak = 0
        while True:
            self.environment.assert_current()
            self.runner.assert_configuration_current()
            values = self.runner.run(self._resolve_host('racknerd'), command, fields, timeout=60).values
            if (set(values) != fields or any(not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,4}', value)
                                             for value in values.values()) or
                    not 0 <= int(values['persistent_connections']) <= int(values['active_connections']) <= 65536):
                raise RuntimeError('invalid downtime request observation')
            samples += 1
            persistent = int(values['persistent_connections'])
            peak = max(peak, persistent)
            if ready.is_set():
                return {**values, 'samples': str(samples), 'peak_persistent_connections': str(peak), 'window_seconds': '10'}

    def prepare_downtime(self) -> None:
        if not downtime_observer_available(self.manifest):
            self.migration_preflight_v2(online=True)
            self.backup()
            return
        ready = threading.Event()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='downtime-observation') as executor:
            observation = executor.submit(self.observe_downtime_requests, ready)
            try:
                self.migration_preflight_v2(online=True)
                self.backup()
            finally:
                ready.set()
            values = observation.result()
        deadline = time.monotonic() + 120
        while values['persistent_connections'] != '0':
            if time.monotonic() >= deadline:
                break
            self.stage('downtime_waiting_for_requests', values)
            current = self.observe_downtime_requests(ready)
            current['samples'] = str(int(values['samples']) + 1)
            current['peak_persistent_connections'] = str(max(int(values['peak_persistent_connections']),
                                                             int(current['persistent_connections'])))
            values = current
        self.stage('downtime_requests_checked', {
            **values, 'wait_result': 'quiet' if values['persistent_connections'] == '0' else 'graceful_drain_required',
        })

    def stop_downtime(self) -> None:
        digest = promoted_receipt_sha(self.release_id, self.backup_values)
        env = {'RELEASE_DIR': self.release_dir, 'PROMOTED_RECEIPT_SHA256': digest}
        fields = {
            'writes_frozen', 'outbox_checkpoint', 'drain_started_at', 'stopped_at', 'promoted_receipt_sha256',
        }
        report = getattr(self, "billing_report", None)
        selected = billing_baseline.selection(getattr(self, "manifest", {}))
        if selected != (hashlib.sha256(report).hexdigest() if report is not None else None):
            raise RuntimeError("billing database baseline selection changed before stop")
        if selected:
            if (self.release_id != self.manifest["release_id"] or self.image_id != self.evidence["candidate_image_id"]
                    or self.production_snapshot["current_image_id"] != self.evidence["production_current_image_id"]
                    or self.production_snapshot["production_current_commit_sha"] != self.manifest["recovery_gate"]["base_commit"]
                    or self.migration_plan.get("pending") != [] or self.deployment_mode != "downtime"):
                raise RuntimeError("billing database baseline identity differs before stop")
            env["BILLING_DATABASE_BASELINE_SHA256"] = selected
            fields.add(billing_baseline.FIELD)
        self.stage('downtime_draining', timeout=BILLING_COMMAND_TIMEOUT if selected else DOWNTIME_COMMAND_TIMEOUT)
        values = self._downtime_command('stop', f'{quoted_env(env)} {self.active_assets}/stop-downtime.sh',
                                        fields, report=report)
        promoted_receipt_sha(self.release_id, self.backup_values, values)
        billing_baseline.check_ack(values, selected)
        if selected:
            values.update(billing_baseline.binding(self.manifest, self.evidence, digest))
        self.stage('downtime_stopped', values)

    def apply_nginx_ingress(self) -> None:
        self.stage("nginx_ingress_apply")
        self.nginx_ingress_attempted = True
        env = quoted_env({"RELEASE_DIR": self.release_dir})
        values = self.run_remote(
            "racknerd",
            f"{env} {self.active_assets}/apply-nginx-ingress.sh",
            {
                "nginx_ingress_applied",
                "nginx_request_buffering",
                "nginx_response_buffering",
                "nginx_upstream_logging",
            },
            timeout=300,
        )
        if values["nginx_ingress_applied"] not in {"true", "already_applied"}:
            raise RuntimeError("Nginx ingress policy was not applied")
        self.nginx_ingress_applied = True
        self.stage("nginx_ingress_applied", values)

    def rollback_nginx_ingress(self) -> dict[str, str]:
        env = quoted_env({"RELEASE_DIR": self.release_dir})
        values = self.run_remote(
            "racknerd",
            f"{env} {self.active_assets}/rollback-nginx-ingress.sh",
            {"nginx_ingress_rollback"},
            timeout=300,
        )
        if values["nginx_ingress_rollback"] not in {"restored", "not_applicable"}:
            raise RuntimeError("Nginx ingress rollback returned an invalid state")
        self.nginx_ingress_applied = False
        return values

    def migration_preflight(self) -> None:
        if self.manifest.get("schema") == 2:
            self.migration_preflight_v2()
            return
        if self.profile["name"] not in {"195", "197", "198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            return
        assertion_context = f"{self.state_dir}/migration-preflight-context.sh"
        profile_name = self.profile["name"]
        context_values = self.run_remote(
            "racknerd",
            f"set -Eeuo pipefail; state={shlex.quote(self.state_dir)}; "
            "test -d \"$state\"; test ! -L \"$state\"; "
            f"tmp=\"$state/.migration-preflight-context.tmp.$$\"; "
            f"printf 'profile=%q\\nrelease_profile=%q\\nstate_dir=%q\\n' "
            f"{shlex.quote(profile_name)} {shlex.quote(profile_name)} \"$state\" >\"$tmp\"; "
            "chmod 600 \"$tmp\"; mv -T -- \"$tmp\" \"$state/migration-preflight-context.sh\"; "
            "{ required_observed=$(stat -c '%U:%G:%a:%h' \"$state/migration-preflight-context.sh\") || exit 125; } && test \"$required_observed\" = root:root:600:1; "
            "printf 'migration_preflight_context=verified\\n'",
            {"migration_preflight_context"},
        )
        self.stage("migration_preflight_context_verified", context_values)

        def assertion_env(status: str) -> str:
            return quoted_env(
                {
                    "RELEASE_DIR": self.release_dir,
                    "MIGRATION_STATUS": status,
                    "ASSERT_CONTEXT_FILE": assertion_context,
                }
            )

        self.stage("migration_195_preflight")
        if self.migration_195_status not in {"absent", "verified"}:
            raise RuntimeError("migration 195 preflight status is unknown")
        env = assertion_env(self.migration_195_status)
        try:
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/migration-195-assert.sh preflight",
                {
                    "migration_195_affected", "migration_195_recomputed", "migration_195_preserved",
                    "migration_195_skipped", "migration_195_unproven", "migration_195_conflict",
                    "migration_195_unexpected", "migration_195_data_plan_sha256",
                },
            )
        except BaseException:
            try:
                failure = self.run_remote(
                    "racknerd",
                    f"file={shlex.quote(self.state_dir + '/migration-195-failure')}; "
                    "if test -f \"$file\" && test ! -L \"$file\" && "
                    "{ required_observed=$(stat -c '%U:%G:%a:%h' \"$file\") || exit 125; } && test \"$required_observed\" = root:root:600:1; then "
                    "phase=$(sed -n 's/^migration_195_failure_phase=//p' \"$file\"); "
                    "code=$(sed -n 's/^migration_195_failure_code=//p' \"$file\"); "
                    "else phase=preflight; code=context_or_state; fi; "
                    "case \"$phase\" in preflight|bind|postflight_db|postflight_runtime) ;; *) exit 1 ;; esac; "
                    "case \"$code\" in config_file|timezone_value|unproven_rate|account_binding_mismatch|outbox_query|outbox_value|outbox_watermark|data_plan_query|account_ids_query|data_plan_hash|account_binding_conflict|unexpected_data|recovery_point|data_plan_missing|plan_write|plan_missing|affected_missing|timezone_file|data_plan_mismatch|account_ids_file|account_ids_hash|status_file|status_value|outbox_baseline_file|source_rate_state|postflight_shape|context_or_state) ;; *) exit 1 ;; esac; "
                    "printf 'migration_195_failure_phase=%s\\nmigration_195_failure_code=%s\\n' \"$phase\" \"$code\"",
                    {"migration_195_failure_phase", "migration_195_failure_code"},
                )
            except BaseException:
                failure = {
                    "migration_195_failure_phase": "preflight",
                    "migration_195_failure_code": "unknown",
                }
            self.stage("migration_195_preflight_failed", failure)
            raise
        self.stage("migration_195_preflight_verified", values)
        if self.profile["name"] in {"232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            if self.migration_232_status not in {"absent", "verified"}:
                raise RuntimeError("migration 232 preflight status is unknown")
            self.stage("migration_232_preflight")
            env = assertion_env(self.migration_232_status)
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/migration-232-assert.sh preflight",
                {
                    "migration_232_affected",
                    "migration_232_upstream_bound",
                    "migration_232_lcodex_bound",
                    "migration_232_data_plan_sha256",
                },
            )
            self.stage("migration_232_preflight_verified", values)
        if self.profile["name"] in {"233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            if self.migration_233_status not in {"absent", "verified"}:
                raise RuntimeError("migration 233 preflight status is unknown")
            self.stage("migration_233_preflight")
            env = assertion_env(self.migration_233_status)
            try:
                values = self.run_remote(
                    "racknerd",
                    f"{env} {self.active_assets}/migration-233-assert.sh preflight",
                    {
                        "migration_233_duplicate_keys",
                        "migration_233_index_verified",
                        "migration_233_table_state",
                        "migration_233_columns_verified",
                        "migration_233_health_index_verified",
                        "migration_233_privileges_verified",
                        "migration_233_trigger_verified",
                        "migration_233_preflight",
                    },
                )
            except BaseException:
                try:
                    failure = self.run_remote(
                        "racknerd",
                        f"test -f {self.release_dir}/migration-233-failure && test ! -L {self.release_dir}/migration-233-failure && "
                        f"{{ required_observed=$(stat -c '%U:%G:%a:%h' {self.release_dir}/migration-233-failure) || exit 125; }} && test \"$required_observed\" = root:root:600:1 && "
                        f"code=$(sed -n 's/^migration_233_failure_code=//p' {self.release_dir}/migration-233-failure); "
                        "case \"$code\" in duplicate_keys|table_or_columns|index|privilege|trigger|context_or_state|permission|unknown) ;; *) exit 1 ;; esac; "
                        "printf 'migration_233_failure_code=%s\\n' \"$code\"",
                        {"migration_233_failure_code"},
                    )
                except BaseException:
                    failure = {"migration_233_failure_code": "unknown"}
                self.stage("migration_233_preflight_failed", failure)
                raise
            self.stage("migration_233_preflight_verified", values)
        if self.profile["name"] in {"235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"} and self.migration_234_status not in {"absent", "verified"}:
            raise RuntimeError("migration 234 preflight status is unknown")
        if self.profile["name"] in {"235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            self.stage("migration_234_preflight")
            env = assertion_env(self.migration_234_status)
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/migration-234-assert.sh preflight",
                {"migration_234_schema_state", "migration_234_schema_verified", "migration_234_preflight"},
            )
            self.stage("migration_234_preflight_verified", values)
        if self.profile["name"] in {"237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            for number, status, script_name, fields in (
                (235, self.migration_235_status, "migration-235-assert.sh", {"migration_235_schema_state", "migration_235_preflight"}),
                (236, self.migration_236_status, "migration-236-assert.sh", {"migration_236_schema_state", "migration_236_preflight"}),
            ):
                if status not in {"absent", "verified"}:
                    raise RuntimeError(f"migration {number} preflight status is unknown")
                self.stage(f"migration_{number}_preflight")
                env = assertion_env(status)
                values = self.run_remote("racknerd", f"{env} {self.active_assets}/{script_name} preflight", fields)
                self.stage(f"migration_{number}_preflight_verified", values)
        if self.profile["name"] in {"238", "239", "240", "241", "242", "243", "244", "245"}:
            if self.migration_237_status not in {"absent", "verified"}:
                raise RuntimeError("migration 237 preflight status is unknown")
            self.stage("migration_237_preflight")
            env = assertion_env(self.migration_237_status)
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/migration-237-assert.sh preflight",
                {"migration_237_schema_state", "migration_237_preflight", "migration_237_postflight"},
            )
            self.stage("migration_237_preflight_verified", values)
        if self.profile["name"] in {"239", "240", "241", "242", "243", "244", "245"}:
            if self.migration_238_status not in {"absent", "verified"}:
                raise RuntimeError("migration 238 preflight status is unknown")
            self.stage("migration_238_preflight")
            env = assertion_env(self.migration_238_status)
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/migration-238-assert.sh preflight",
                {"migration_238_schema_state", "migration_238_preflight", "migration_238_postflight"},
            )
            self.stage("migration_238_preflight_verified", values)
            if self.migration_239_status not in {"absent", "verified"}:
                raise RuntimeError("migration 239 preflight status is unknown")
            self.stage("migration_239_preflight")
            env = assertion_env(self.migration_239_status)
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/migration-239-assert.sh preflight",
                {"migration_239_affected", "migration_239_data_plan_sha256", "migration_239_preflight"},
            )
            self.stage("migration_239_preflight_verified", values)
            for number, status, script_name, fields in (
                (240, self.migration_240_status, "migration-240-assert.sh", {"migration_240_schema_state", "migration_240_preflight", "migration_240_postflight"}),
                (241, self.migration_241_status, "migration-241-assert.sh", {"migration_241_schema_state", "migration_241_preflight", "migration_241_postflight"}),
                (242, self.migration_242_status, "migration-242-assert.sh", {"migration_242_schema_state", "migration_242_preflight", "migration_242_postflight"}),
                (243, self.migration_243_status, "migration-243-assert.sh", {"migration_243_schema_state", "migration_243_preflight", "migration_243_postflight"}),
                (244, self.migration_244_status, "migration-244-assert.sh", {"migration_244_schema_state", "migration_244_preflight", "migration_244_postflight"}),
                (245, self.migration_245_status, "migration-245-assert.sh", {"migration_245_schema_state", "migration_245_preflight", "migration_245_postflight"}),
            ):
                if status not in {"absent", "verified"}:
                    raise RuntimeError(f"migration {number} preflight status is unknown")
                self.stage(f"migration_{number}_preflight")
                env = assertion_env(status)
                values = self.run_remote("racknerd", f"{env} {self.active_assets}/{script_name} preflight", fields)
                self.stage(f"migration_{number}_preflight_verified", values)

    def migration_hook_items_v2(self) -> list[dict[str, Any]]:
        if self.migration_plan is None:
            raise RuntimeError("production migration plan is missing")
        pending = self.evidence.get("migration_evidence", {}).get("pending", [])
        replay = [
            item for item in self.migration_plan["existing"]
            if HOOK_REGISTRY.get(str(item["filename"]), {}).get("replay")
        ]
        return [*pending, *replay]

    def migration_preflight_v2(self, *, online: bool = False) -> None:
        for item in self.migration_hook_items_v2():
            hook = HOOK_REGISTRY.get(str(item["filename"]))
            if not hook:
                continue
            replay = (getattr(self, 'deployment_mode', None) == 'downtime' and hook.get('replay') is True
                      and item.get('status') == 'verified' and item in self.migration_plan['existing'])
            if online != replay:
                continue
            self.stage(f"migration_hook_preflight_{item['filename'].split('.')[0]}")
            status = item.get("status", "absent")
            if status not in {"absent", "verified"}:
                raise RuntimeError("migration semantic hook status is unknown")
            env = quoted_env({"RELEASE_DIR": self.release_dir, "MIGRATION_STATUS": status, "ASSERT_MANIFEST_FILE": f"{self.release_dir}/gate.json"})
            phases = hook.get("preflight", ("preflight",))
            for phase in phases:
                self.run_remote("racknerd", f"{env} {self.active_assets}/{hook['script']} {phase} >/dev/null && printf 'hook_verified=true\\n'", {"hook_verified"})

    def bind_migration_plan(self) -> None:
        if self.manifest.get("schema") == 2:
            self.bind_migration_plan_v2()
            return
        if self.profile["name"] not in {"195", "197", "198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            return
        self.stage("migration_195_bind_recovery_point")
        env = quoted_env({"RELEASE_DIR": self.release_dir, "DEPLOYMENT_MODE": self.deployment_mode})
        values = self.run_remote(
            "racknerd",
            f"{env} {self.active_assets}/migration-195-assert.sh bind",
            {"migration_195_plan_sha256", "migration_195_recovery_sha256"},
        )
        self.stage("migration_195_plan_bound", values)
        if self.profile["name"] in {"232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            self.stage("migration_232_bind_recovery_point")
            env = quoted_env({"RELEASE_DIR": self.release_dir, "MIGRATION_STATUS": self.migration_232_status})
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/migration-232-assert.sh bind",
                {"migration_232_plan_sha256", "migration_232_recovery_sha256"},
            )
            self.stage("migration_232_plan_bound", values)
        if self.profile["name"] in {"239", "240", "241", "242", "243", "244", "245"}:
            self.stage("migration_239_bind_recovery_point")
            env = quoted_env({"RELEASE_DIR": self.release_dir, "MIGRATION_STATUS": self.migration_239_status})
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/migration-239-assert.sh bind",
                {"migration_239_plan_sha256", "migration_239_recovery_sha256"},
            )
            self.stage("migration_239_plan_bound", values)

    def bind_migration_plan_v2(self) -> None:
        pending = self.evidence.get("migration_evidence", {}).get("pending", [])
        for item in pending:
            hook = HOOK_REGISTRY.get(str(item["filename"]))
            if not hook:
                continue
            self.stage(f"migration_hook_bind_{item['filename'].split('.')[0]}")
            env = quoted_env({"RELEASE_DIR": self.release_dir, "MIGRATION_STATUS": "absent", "DEPLOYMENT_MODE": self.deployment_mode})
            for phase in hook.get("bind", ("bind",)):
                self.run_remote("racknerd", f"{env} {self.active_assets}/{hook['script']} {phase} >/dev/null && printf 'hook_bound=true\\n'", {"hook_bound"})

    def postflight_migration_hooks_v2(self) -> None:
        for item in self.migration_hook_items_v2():
            hook = HOOK_REGISTRY.get(str(item["filename"]))
            if not hook:
                continue
            self.stage(f"migration_hook_postflight_{item['filename'].split('.')[0]}")
            env = quoted_env({"RELEASE_DIR": self.release_dir, "MIGRATION_STATUS": "verified", "ASSERT_MANIFEST_FILE": f"{self.release_dir}/gate.json"})
            for phase in hook.get("postflight", ("postflight",)):
                self.run_remote("racknerd", f"{env} {self.active_assets}/{hook['script']} {phase} >/dev/null && printf 'hook_verified=true\\n'", {"hook_verified"})

    def check_blue_green_start_capacity(self, *, candidate: dict | None = None) -> str:
        node = self.environment.direct_route['target_node']
        self.environment.assert_current()
        self.runner.assert_configuration_current()
        fields = {'candidate_state', 'candidate_port', 'capacity_at'}
        if candidate is not None:
            state = self.blue_green_action('resume-state', fields | {'candidate_boot'})
            if (state.get('candidate_state') != 'running' or state.get('candidate_port') not in {'18080', '18081'}
                    or state['candidate_port'] != candidate.get('candidate_port') or not state.get('candidate_boot')
                    or state['candidate_boot'] != candidate.get('candidate_boot')):
                raise RuntimeError('blue-green resumed candidate identity is unconfirmed')
        else:
            state = self.blue_green_action('start-state', fields)
        observed = measure(self.runner, node, 'racknerd')
        live = (measure_live_capacity(self.runner, node, candidate_port=int(state['candidate_port']))
                if candidate is not None else measure_live_capacity(self.runner, node))
        budget = dual_instance_budget(self.evidence['dual_instance_peak'], live)
        running = state.get('candidate_state') == 'running'
        if (state.get('candidate_port') != str(live['candidate_port']) or state.get('candidate_state') not in {'absent', 'running'}
                or running and ((candidate is None and getattr(self, 'resume_phase', '') != 'switch') or live['port_available'] != 0)):
            raise RuntimeError('blue-green candidate capacity identity is unconfirmed')
        disk = budget['additional_disk_bytes']
        inodes = budget['additional_disk_inodes']
        required = budget['required']
        if running:
            required = {**required, 'port': 0}
        filesystems = filesystem_peaks('racknerd', observed, {'candidate': disk}, self._rack_free_bytes(),
                                       inode_costs=inodes)
        enough = (all(item['sufficient'] for item in filesystems) and
                  all(budget['available'][name] >= amount for name, amount in required.items()))
        self.stage('blue_green_start_capacity', {**state, 'sufficient': enough, 'required': required,
                                                'available': budget['available'], 'filesystems': filesystems})
        if not enough:
            raise RuntimeError('blue-green candidate start capacity is insufficient')
        if not re.fullmatch(r'[0-9]{10}', state.get('capacity_at', '')):
            raise RuntimeError('blue-green capacity measurement time is unconfirmed')
        if candidate is not None:
            confirmed = self.blue_green_action('resume-state', fields | {'candidate_boot'})
            if (any(confirmed.get(name) != state[name] for name in ('candidate_port', 'candidate_state', 'candidate_boot'))
                    or not 0 <= int(confirmed['capacity_at']) - int(state['capacity_at']) < 60):
                raise RuntimeError('blue-green capacity sample is stale')
        return state['capacity_at']

    def switch(self) -> None:
        selected = billing_baseline.selection(self.manifest)
        if selected or getattr(self, "billing_report", None) is not None:
            stopped = [e["evidence"] for e in self.result["history"] if e["stage"] == "downtime_stopped"]
            if not selected or len(stopped) != 1 or self.deployment_mode != "downtime":
                raise RuntimeError("billing database baseline stop is unproven")
            receipt = promoted_receipt_sha(self.release_id, self.backup_values, stopped[0])
            expected = billing_baseline.binding(self.manifest, self.evidence, receipt)
            if any(stopped[0].get(k) != v for k, v in expected.items()):
                raise RuntimeError("billing database baseline stop binding differs")
        timeout = BILLING_COMMAND_TIMEOUT if selected else 1200
        if self.blue_green:
            self.check_blue_green_start_capacity()
        if (getattr(self, 'capacity_report', None) or {}).get('estimates', {}).get('migration_kind') == SIGNED_MIGRATION_CAPACITY:
            # The application has drained. Check migration load and free blocks
            # again before allowing the candidate to run any SQL.
            self._check_release_storage(sealed=True)
        self.stage("migration_and_switch", timeout=timeout)
        self.migration_started = True
        env = quoted_env({"RELEASE_DIR": self.release_dir, "DEPLOYMENT_MODE": self.deployment_mode})
        if getattr(self, "resume_phase", "") == "switch" and self.blue_green:
            env += " BG_RESUME=true"
        if self.blue_green:
            migrated = self.run_remote('racknerd', f'{env} BG_PHASE=migrate {self.active_assets}/switch.sh',
                                       {'migration_checked'}, timeout=1200)
            if migrated.get('migration_checked') != 'true':
                raise RuntimeError('online migration completion is unconfirmed')
            self.stage('blue_green_migration_checked', migrated)
            measured_at = self.check_blue_green_start_capacity()
            env += f' BG_PHASE=start BG_CAPACITY_AT={measured_at}'
            self.stage('migration_and_switch', timeout=1200)
        allowed = {
            "migration_verified", "running_image_id", "internal_health", "public_traffic_enabled",
            "candidate_container", "candidate_port", "active_container", "active_port",
            "background_activation",
            "prompt_audit_disabled", "prompt_audit_jobs", "prompt_audit_events",
        }
        if getattr(self, "profile", {}).get("name") in {"195", "197", "198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "migration_195_affected", "migration_195_unproven",
                "migration_195_plan_sha256", "migration_195_database_postflight", "migration_195_postflight",
                "migration_195_recompute_mismatch", "migration_195_outbox_consumed",
                "migration_195_account_mismatch", "migration_195_snapshot_missing", "migration_195_outbox_missing",
                "migration_195_constraint_missing", "migration_195_trigger_missing",
            })
        if getattr(self, "profile", {}).get("name") in {"198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.add("managed_monitor_key_names_verified")
        if getattr(self, "profile", {}).get("name") in {"199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.add("reasoning_effort_policy_verified")
        if getattr(self, "profile", {}).get("name") in {"202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "alipay_mobile_precreate_migration_verified",
                "group_auth_cache_image_generation_verified",
                "composite_model_routes_verified",
            })
        if getattr(self, "profile", {}).get("name") in {"206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "session_id_columns_verified",
                "live_request_type_verified",
                "group_allow_live_verified",
                "email_alias_index_verified",
            })
        if getattr(self, "profile", {}).get("name") in {"208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.add("passkey_schema_verified")
        if getattr(self, "profile", {}).get("name") in {"209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.add("user_usage_aggregation_schema_verified")
        if getattr(self, "profile", {}).get("name") in {"212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.add("group_profit_control_schema_verified")
            allowed.add("group_profit_auth_cache_trigger_verified")
        if getattr(self, "profile", {}).get("name") in {"215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.add("usage_log_upstream_model_columns_verified")
            allowed.add("usage_log_upstream_model_mismatch_index_verified")
        if getattr(self, "profile", {}).get("name") in {"232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "migration_232_backup_rows",
                "migration_232_remaining_rows",
                "migration_232_bound_sha256",
                "migration_232_postflight",
                "channel_monitor_v2_schema_verified",
                "channel_monitor_v2_defaults_verified",
                "group_media_pricing_schema_verified",
                "group_media_auth_cache_trigger_verified",
            })
        if getattr(self, "profile", {}).get("name") in {"233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "migration_233_duplicate_keys",
                "migration_233_index_verified",
                "migration_233_table_state",
                "migration_233_columns_verified",
                "migration_233_health_index_verified",
                "migration_233_privileges_verified",
                "migration_233_trigger_verified",
                "migration_233_postflight",
            })
        if getattr(self, "profile", {}).get("name") in {"235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({"migration_234_schema_state", "migration_234_schema_verified", "migration_234_postflight"})
        if getattr(self, "profile", {}).get("name") in {"237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "migration_235_schema_state", "migration_235_schema_verified", "migration_235_postflight",
                "migration_236_schema_state", "migration_236_schema_verified", "migration_236_postflight",
            })
        if getattr(self, "profile", {}).get("name") in {"238", "239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "migration_237_schema_state",
                "migration_237_schema_verified",
                "migration_237_preflight",
                "migration_237_postflight",
            })
        if getattr(self, "profile", {}).get("name") in {"239", "240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "migration_238_schema_state",
                "migration_238_schema_verified",
                "migration_238_preflight",
                "migration_238_postflight",
                "migration_239_backup_rows",
                "migration_239_remaining_rows",
                "migration_239_constraint_verified",
                "migration_239_postflight",
            })
        if getattr(self, "profile", {}).get("name") in {"240", "241", "242", "243", "244", "245"}:
            allowed.update({
                "migration_240_schema_state",
                "migration_240_schema_verified",
                "migration_240_preflight",
                "migration_240_postflight",
                "migration_241_schema_state",
                "migration_241_schema_verified",
                "migration_241_preflight",
                "migration_241_postflight",
            })
        # Gate v2 profiles use a compact switch contract.  The legacy 242-245
        # migration fields belong exclusively to historical profile 241;
        # requiring them for a Gate v2 release turns a successful runtime
        # switch into a false missing-field failure.
        if getattr(self, "profile", {}).get("name") in {"241"}:
            for number in (242, 243, 244, 245):
                allowed.update({
                    f"migration_{number}_schema_state",
                    f"migration_{number}_schema_verified",
                    f"migration_{number}_preflight",
                    f"migration_{number}_postflight",
                })
        if self.manifest.get("schema") == 2:
            # Gate v2 has a deliberately smaller switch contract.  Do not
            # inherit any of the legacy migration/schema evidence fields above:
            # switch.sh for Gate v2 emits only these core runtime fields plus
            # the prompt-audit not-applicable triplet.
            allowed = {
                "migration_verified", "running_image_id", "internal_health", "public_traffic_enabled",
                "candidate_container", "candidate_port", "active_container", "active_port",
                "background_activation",
                "prompt_audit_disabled",
                "prompt_audit_jobs",
                "prompt_audit_events",
            }
        if self.blue_green:
            allowed.update({"catalog_sha256", "plan_sha256", "production_snapshot_sha256", "candidate_boot", "old_boot"})
        if selected:
            env += " " + quoted_env({"BILLING_DATABASE_BASELINE_SHA256": selected})
            allowed.add(billing_baseline.FIELD)
        try:
            values = self.run_remote(
                "racknerd",
                f"{env} {self.active_assets}/switch.sh",
                allowed,
                timeout=timeout,
            )
        except BaseException as error:
            if selected and (isinstance(error, SSH_TRANSPORT_ERRORS)
                             or isinstance(error, RemoteCommandFailed) and error.exit_code == -1):
                self.result["status"] = "blocked_reconciliation"
                reason = "ssh_timeout" if isinstance(error, TimeoutError) else "ssh_disconnected"
                self.stage("downtime_command_failed", {"operation": "switch", "downtime_failure_code": reason})
                raise RuntimeError(f"downtime command unconfirmed: {reason}") from None
            message = str(error)
            failure_reason = "unknown"
            if "returned an undeclared field:" in message:
                failure_reason = "undeclared_field"
            elif "omitted required fields:" in message:
                failure_reason = "missing_field"
            elif "returned unexpected stderr" in message:
                failure_reason = "unexpected_stderr"
            elif "stage failed with exit code" in message:
                failure_reason = "remote_exit"
            try:
                failure = self.run_remote(
                    "racknerd",
                    f"set -Eeuo pipefail; marker={shlex.quote(self.state_dir + '/switch-stage')}; "
                    "test -f \"$marker\" && test ! -L \"$marker\" && "
                    "stage=$(cat \"$marker\"); "
                    "[[ $stage =~ ^(initialized|downtime_stopped|migration_started|migration_completed|schema_verified|migration_committed|downtime_compose_prepared|candidate_started|candidate_healthy|candidate_network_verified|candidate_port_verified|candidate_probe_started|candidate_http_verified|candidate_headers_verified|background_activated|active_health_verified|prompt_audit_verified|runtime_verified)$ ]]; "
                    "http_code=unknown; curl_exit=unknown; "
                    f"code_file={shlex.quote(self.state_dir + '/candidate-http.code')}; "
                    f"exit_file={shlex.quote(self.state_dir + '/candidate-curl.exit')}; "
                    f"failure_file={shlex.quote(self.state_dir + '/candidate-failure')}; "
                    f"init_failure_file={shlex.quote(self.state_dir + '/switch-init-failure')}; "
                    "if test -f \"$code_file\" && test ! -L \"$code_file\"; then value=$(cat \"$code_file\"); [[ $value =~ ^[0-9]{3}$ ]]; http_code=$value; fi; "
                    "if test -f \"$exit_file\" && test ! -L \"$exit_file\"; then value=$(cat \"$exit_file\"); [[ $value =~ ^[0-9]{1,3}$ ]]; curl_exit=$value; fi; "
                    "candidate_failure_kind=unknown; candidate_state=unknown; candidate_health=unknown; candidate_exit_code=unknown; candidate_original_exit_code=unknown; "
                    "candidate_oom_killed=unknown; candidate_restart_count=unknown; candidate_health_log_entries=unknown; "
                    "candidate_log_capture=unknown; candidate_failure_line=unknown; "
                    "if test -f \"$failure_file\" && test ! -L \"$failure_file\"; then "
                    "{ required_observed=$(stat -c '%U:%G:%a:%h' \"$failure_file\") || exit 125; } && test \"$required_observed\" = root:root:600:1; "
                    "{ required_observed=$(grep -c '^candidate_' \"$failure_file\") || exit 125; } && test \"$required_observed\" = 10; "
                    "candidate_failure_kind=$(sed -n 's/^candidate_failure_kind=//p' \"$failure_file\"); "
                    "candidate_state=$(sed -n 's/^candidate_state=//p' \"$failure_file\"); "
                    "candidate_health=$(sed -n 's/^candidate_health=//p' \"$failure_file\"); "
                    "candidate_exit_code=$(sed -n 's/^candidate_exit_code=//p' \"$failure_file\"); "
                    "candidate_original_exit_code=$(sed -n 's/^candidate_original_exit_code=//p' \"$failure_file\"); "
                    "candidate_oom_killed=$(sed -n 's/^candidate_oom_killed=//p' \"$failure_file\"); "
                    "candidate_restart_count=$(sed -n 's/^candidate_restart_count=//p' \"$failure_file\"); "
                    "candidate_health_log_entries=$(sed -n 's/^candidate_health_log_entries=//p' \"$failure_file\"); "
                    "candidate_log_capture=$(sed -n 's/^candidate_log_capture=//p' \"$failure_file\"); "
                    "candidate_failure_line=$(sed -n 's/^candidate_failure_line=//p' \"$failure_file\"); "
                    "case \"$candidate_failure_kind\" in container_missing|container_exited|inspect_failed|health_unhealthy|health_timeout|runtime_contract_mismatch|post_start_contract_failure|activation_marker_write_failed|background_activation_timeout) ;; *) exit 1 ;; esac; "
                    "case \"$candidate_state\" in created|running|paused|restarting|removing|exited|dead|missing|unknown) ;; *) exit 1 ;; esac; "
                    "case \"$candidate_health\" in starting|healthy|unhealthy|none|missing|unknown) ;; *) exit 1 ;; esac; "
                    "[[ $candidate_exit_code == unknown || $candidate_exit_code =~ ^[0-9]+$ ]]; "
                    "[[ $candidate_original_exit_code == unknown || $candidate_original_exit_code =~ ^[0-9]+$ ]]; "
                    "[[ $candidate_oom_killed == true || $candidate_oom_killed == false || $candidate_oom_killed == unknown ]]; "
                    "[[ $candidate_restart_count == unknown || $candidate_restart_count =~ ^[0-9]+$ ]]; "
                    "[[ $candidate_health_log_entries == unknown || $candidate_health_log_entries =~ ^[0-9]+$ ]]; "
                    "case \"$candidate_log_capture\" in saved|unavailable|not_configured|unknown) ;; *) exit 1 ;; esac; "
                    "[[ $candidate_failure_line == unknown || $candidate_failure_line =~ ^[0-9]+$ ]]; fi; "
                    "init_failure_stage=absent; init_failure_substage=absent; init_failure_code=absent; init_failure_line=absent; "
                    "if test -f \"$init_failure_file\" && test ! -L \"$init_failure_file\"; then "
                    "{ required_observed=$(stat -c '%U:%G:%a:%h' \"$init_failure_file\") || exit 125; } && test \"$required_observed\" = root:root:600:1; "
                    "{ required_observed=$(grep -c '^switch_failure_' \"$init_failure_file\") || exit 125; } && test \"$required_observed\" = 4; "
                    "init_failure_stage=$(sed -n 's/^switch_failure_stage=//p' \"$init_failure_file\"); "
                    "init_failure_substage=$(sed -n 's/^switch_failure_substage=//p' \"$init_failure_file\"); "
                    "init_failure_code=$(sed -n 's/^switch_failure_code=//p' \"$init_failure_file\"); "
                    "init_failure_line=$(sed -n 's/^switch_failure_line=//p' \"$init_failure_file\"); "
                    "case \"$init_failure_stage\" in initialized|unknown) ;; *) exit 1 ;; esac; "
                    "case \"$init_failure_substage\" in initial_contract|context_source|unknown) ;; *) exit 1 ;; esac; "
                    "case \"$init_failure_code\" in context_source|initial_contract|unknown) ;; *) exit 1 ;; esac; "
                    "[[ $init_failure_line == unknown || $init_failure_line =~ ^[0-9]+$ ]]; fi; "
                    "printf 'switch_failure_stage=%s\ncandidate_http_code=%s\ncandidate_curl_exit=%s\ncandidate_failure_kind=%s\ncandidate_state=%s\ncandidate_health=%s\ncandidate_exit_code=%s\ncandidate_original_exit_code=%s\ncandidate_oom_killed=%s\ncandidate_restart_count=%s\ncandidate_health_log_entries=%s\ncandidate_log_capture=%s\ncandidate_failure_line=%s\ninit_failure_stage=%s\ninit_failure_substage=%s\ninit_failure_code=%s\ninit_failure_line=%s\n' "
                    "\"$stage\" \"$http_code\" \"$curl_exit\" \"$candidate_failure_kind\" \"$candidate_state\" \"$candidate_health\" \"$candidate_exit_code\" \"$candidate_original_exit_code\" \"$candidate_oom_killed\" \"$candidate_restart_count\" \"$candidate_health_log_entries\" \"$candidate_log_capture\" \"$candidate_failure_line\" \"$init_failure_stage\" \"$init_failure_substage\" \"$init_failure_code\" \"$init_failure_line\"",
                        {
                        "switch_failure_stage", "candidate_http_code", "candidate_curl_exit",
                        "candidate_failure_kind", "candidate_state", "candidate_health", "candidate_exit_code", "candidate_original_exit_code",
                        "candidate_oom_killed", "candidate_restart_count", "candidate_health_log_entries",
                        "candidate_log_capture", "candidate_failure_line", "init_failure_stage", "init_failure_substage",
                        "init_failure_code", "init_failure_line",
                    },
                )
            except BaseException:
                self.stage("migration_switch_failed", {
                    "switch_failure_stage": "unknown", "switch_failure_reason": failure_reason,
                    "candidate_failure_kind": "unknown", "candidate_state": "unknown", "candidate_health": "unknown",
                    "candidate_exit_code": "unknown", "candidate_original_exit_code": "unknown", "candidate_oom_killed": "unknown",
                    "candidate_restart_count": "unknown", "candidate_health_log_entries": "unknown",
                    "candidate_log_capture": "unknown", "candidate_failure_line": "unknown",
                    "switch_failure_substage": "unknown", "switch_failure_code": "unknown", "switch_failure_line": "unknown",
                    "migration_195_failure_phase": "unknown", "migration_195_failure_code": "none",
                })
            else:
                failure["switch_failure_reason"] = failure_reason
                try:
                    migration_failure = self.run_remote(
                        "racknerd",
                        f"""set -Eeuo pipefail
state={shlex.quote(self.state_dir)}
switch_substage=unknown
switch_code=unknown
switch_line=unknown
m195_phase=unknown
m195_code=none
switch_file=\"$state/migration-switch-failure\"
m195_file=\"$state/migration-195-failure\"
if test -f \"$switch_file\" && test ! -L \"$switch_file\"; then
  {{ required_observed=$(stat -c '%U:%G:%a:%h' \"$switch_file\") || exit 125; }} && test \"$required_observed\" = root:root:600:1
  {{ required_observed=$(grep -c '^switch_failure_' \"$switch_file\") || exit 125; }} && test \"$required_observed\" = 4
  switch_stage=$(sed -n 's/^switch_failure_stage=//p' \"$switch_file\")
  switch_substage=$(sed -n 's/^switch_failure_substage=//p' \"$switch_file\")
  switch_code=$(sed -n 's/^switch_failure_code=//p' \"$switch_file\")
  switch_line=$(sed -n 's/^switch_failure_line=//p' \"$switch_file\")
  case \"$switch_stage\" in migration_completed|schema_verified) ;; *) exit 1 ;; esac
  case \"$switch_substage:$switch_code\" in
    migration_record_verification:migration_record_checksum|schema_contract_assertion:schema_assertion|schema_stage_marker:schema_stage_marker|migration_container_identity:migration_container|migration_container_exit:migration_container|migration_marker_prepare:migration_marker|migration_marker_manifest:migration_marker|migration_marker_publish:migration_marker|migration_195_postflight:migration_195_postflight) ;;
    *) exit 1 ;;
  esac
  [[ $switch_line =~ ^[0-9]+$ ]]
fi
if test -f \"$m195_file\" && test ! -L \"$m195_file\"; then
  {{ required_observed=$(stat -c '%U:%G:%a:%h' \"$m195_file\") || exit 125; }} && test \"$required_observed\" = root:root:600:1
  {{ required_observed=$(grep -c '^migration_195_failure_' \"$m195_file\") || exit 125; }} && test \"$required_observed\" = 2
  m195_phase=$(sed -n 's/^migration_195_failure_phase=//p' \"$m195_file\")
  m195_code=$(sed -n 's/^migration_195_failure_code=//p' \"$m195_file\")
  case \"$m195_phase\" in preflight|bind|postflight_db|postflight_runtime) ;; *) exit 1 ;; esac
  case \"$m195_code\" in config_file|timezone_value|unproven_rate|account_binding_mismatch|outbox_query|outbox_value|outbox_watermark|data_plan_query|account_ids_query|data_plan_hash|account_binding_conflict|unexpected_data|recovery_point|data_plan_missing|plan_write|plan_missing|affected_missing|timezone_file|data_plan_mismatch|account_ids_file|account_ids_hash|status_file|status_value|outbox_baseline_file|source_rate_state|postflight_shape) ;; *) exit 1 ;; esac
fi
printf 'switch_failure_substage=%s\\nswitch_failure_code=%s\\nswitch_failure_line=%s\\nmigration_195_failure_phase=%s\\nmigration_195_failure_code=%s\\n' \"$switch_substage\" \"$switch_code\" \"$switch_line\" \"$m195_phase\" \"$m195_code\"
""",
                        {"switch_failure_substage", "switch_failure_code", "switch_failure_line", "migration_195_failure_phase", "migration_195_failure_code"},
                    )
                    failure.update(migration_failure)
                except BaseException:
                    failure.update({
                        "switch_failure_substage": "unknown", "switch_failure_code": "unknown", "switch_failure_line": "unknown",
                        "migration_195_failure_phase": "unknown", "migration_195_failure_code": "none",
                    })
                self.stage("migration_switch_failed", failure)
            raise
        billing_baseline.check_ack(values, selected)
        if selected and values.get("running_image_id") != self.image_id:
            raise RuntimeError("billing database baseline candidate differs")
        self.stage("candidate_started", {
            "candidate_container": values["candidate_container"],
            "candidate_port": values["candidate_port"],
            "active_container": values["active_container"],
            "active_port": values["active_port"],
        })
        self.stage("candidate_healthy", values)

    def verify_and_finalize(self) -> None:
        resume_phase = getattr(self, "resume_phase", "")
        deployment_mode = getattr(self, "deployment_mode", "blue-green")
        self.stage("public_route_verification", timeout=3300)
        expose_env = quoted_env({
            "RELEASE_DIR": self.release_dir,
            "DEPLOYMENT_MODE": deployment_mode,
            "PUBLIC_DOMAIN": self.profile["public_domain"],
            "DIRECT_IP": self.profile["direct_public_ip"],
        })
        self.route_switch_attempted = True
        if resume_phase != "observe":
            if resume_phase == "route":
                expose_env += " BG_RESUME=true"
            exposed = self.run_remote(
                "racknerd",
                f"{expose_env} {self.active_assets}/expose.sh",
                {"public_traffic_enabled", "nginx_reload", "new_active_container", "new_active_port", "previous_container", "previous_port"},
            )
            self.stage("nginx_reloaded", exposed)
        self.public_exposed = True
        self.route_switched = True
        if self.blue_green:
            self.verify_blue_green_routes(f"{self.release_id}-candidate", False, "blue_green_routed")
        verify_env = quoted_env(
            {
                "RELEASE_DIR": self.release_dir,
                "PUBLIC_DOMAIN": self.profile["public_domain"],
                "DIRECT_IP": self.profile["direct_public_ip"],
            }
        )
        verified = self.run_remote(
            "racknerd",
            f"{verify_env} {self.active_assets}/verify.sh",
            {
                "direct_health", "underscore_header_path", "nginx_ingress_policy", "two_mib_reached_app", "startup_logs",
                "prompt_audit_disabled", "prompt_audit_jobs", "prompt_audit_events",
            },
            timeout=600,
        )
        direct, dmit = self.verify_public_health_routes("post_switch")
        attribution = {
            "canary_usage_recorded": "not_checked",
            "real_client_ip": "not_checked",
            "canary_usage_records": "0",
        }
        self.stage("split_route_verified", {"direct_path": direct["route_health"], "dmit_path": dmit["route_health"], **attribution})
        if self.blue_green:
            self.stage("blue_green_observing", timeout=300)
            observed = self.blue_green_action("observe", {"observation", "observation_seconds", "observation_windows", "candidate_boot", "candidate_port",
                                                         "baseline_requests", "baseline_errors", "baseline_uptime"} | BLUE_GREEN_WINDOWS)
            self.record_blue_green("blue_green_observed", observed)
            if (observed.get("observation") != "pass" or observed.get("observation_windows") != "4"
                    or int(observed.get("observation_seconds", "0")) < 120):
                raise RuntimeError("blue-green observation failed")
            self.verify_blue_green_routes(f"{self.release_id}-candidate", False, "blue_green_observation_verified")
            self.stage("blue_green_promotion_ready", {"direct": direct, "relay": dmit, "verified": verified, "attribution": attribution})
        self.complete_switch(deployment_mode, direct, dmit, verified, attribution)

    def complete_switch(self, deployment_mode, direct, dmit, verified, attribution) -> None:
        finalize_env = quoted_env(
            {
                "RELEASE_DIR": self.release_dir,
                "PUBLIC_DOMAIN": self.profile["public_domain"],
                "DIRECT_IP": self.profile["direct_public_ip"],
            }
        )
        finalize_stage = "downtime_finalizing" if deployment_mode == "downtime" else "old_slot_draining"
        self.stage(finalize_stage, timeout=7500 if not self.blue_green else 3900)
        try:
            final = self.run_remote(
                "racknerd",
                f"{finalize_env} {self.active_assets}/finalize.sh",
                {
                    "auto_sync_enabled", "running_image_id", "final_health", "final_logs",
                    "background_activation", "compose_managed", "old_container", "old_port",
                    "drain_status", "drain_connections", "candidate_drain_connections",
                    "prompt_audit_disabled", "prompt_audit_jobs", "prompt_audit_events",
                } | (BLUE_GREEN_DRAIN_FIELDS | {"drain_seconds"} if self.blue_green else set()),
                timeout=3900 if self.blue_green else 7500,
            )
        except BaseException:
            try:
                failure = self.run_remote(
                    "racknerd",
                    f"set -Eeuo pipefail; state={shlex.quote(self.state_dir)}; "
                    "test -f \"$state/finalize-failure\" && test ! -L \"$state/finalize-failure\" && "
                    "{ required_observed=$(stat -c '%U:%G:%a' \"$state/finalize-failure\") || exit 125; } && test \"$required_observed\" = root:root:600 && "
                    "phase=$(sed -n 's/^finalize_failure_phase=//p' \"$state/finalize-failure\"); "
                    "line=$(sed -n 's/^finalize_failure_line=//p' \"$state/finalize-failure\"); "
                    "{ required_observed=$(grep -c '^finalize_failure_' \"$state/finalize-failure\") || exit 125; } && test \"$required_observed\" = 2 && "
                    "case \"$phase\" in preflight|downtime_preflight|downtime_log_gate|old_slot_drain|old_slot_remove|compose_prepare|final_container_start|final_instance_readiness|background_activation|final_route|candidate_drain|final_log_gate) ;; *) exit 1 ;; esac; "
                    "case \"$line\" in ''|*[!0-9]*) exit 1 ;; esac; "
                    "printf 'finalize_failure_phase=%s\\nfinalize_failure_line=%s\\n' \"$phase\" \"$line\"",
                    {"finalize_failure_phase", "finalize_failure_line"},
                )
            except BaseException:
                failure = {"finalize_failure_phase": "unknown", "finalize_failure_line": "0"}
            self.stage("finalize_failed", failure)
            raise
        if final["drain_status"] not in {"drained", "not_applicable"}:
            raise RuntimeError(f"old application slot did not drain: {final['drain_status']}")
        completed_stage = "downtime_finalized" if deployment_mode == "downtime" else "old_slot_drained"
        if self.blue_green:
            self.record_blue_green(completed_stage, final)
        else:
            self.stage(completed_stage, final)
        if self.blue_green:
            self.verify_blue_green_routes(f"{self.release_id}-candidate", True, "blue_green_promoted")
            proof = self.blue_green_action("final-verified", BLUE_GREEN_DRAIN_FIELDS | {
                "version_verified", "candidate_boot", "candidate_port", "old_port"})
            if proof.get("version_verified") != "pass":
                raise RuntimeError("promoted candidate identity unconfirmed")
            self.record_blue_green('blue_green_final_verified', proof)
        relay_route = self.environment.relay_route
        relay_health = (
            f"{{ required_observed=$(curl -sS --resolve {shlex.quote(self.environment.public_domain)}:443:"
            f"{shlex.quote(relay_route['address'])} --max-time 15 -o /dev/null -w '%{{http_code}}' "
            f"https://{shlex.quote(self.environment.public_domain)}/health) || exit 125; }} && "
            "test \"$required_observed\" = 200 && printf 'dmit_final_health=pass\\n'"
        )
        external_final = self.run_remote(relay_route["observer"], relay_health, {"dmit_final_health"})
        restore_env = quoted_env({"STATE_ROOT": "/opt/sub2api/backups/release-state", "STATE_DIR": self.state_dir})
        backup_units = self.restore_backup_units(restore_env)
        self.units_masked = False
        self.stage("post_switch_services_restored", {**external_final, **backup_units})
        ready = {**verified, 'direct_route_health': direct['route_health'], 'direct_streaming': direct['streaming'],
                 'dmit_route_health': dmit['route_health'], 'dmit_streaming': dmit['streaming'], **attribution,
                 **final, **external_final, **backup_units}
        if self.blue_green:
            from .supervisor import verify_blue_green_history

            verify_blue_green_history(self.result, self.release_id, self.manifest, self.evidence)
            self.record_blue_green('blue_green_consume_ready', ready)
        elif int(self.manifest.get('profile', 0)) >= 297:
            self.stage('downtime_consume_ready', ready)
        consume_env = quoted_env({"RELEASE_DIR": self.release_dir})
        consumed = self.run_remote(
            "racknerd",
            f"{consume_env} {self.active_assets}/consume.sh",
            {"gate_consumed", "nginx_ingress_policy"},
        )
        consumed_assets = f"{self.release_dir}/.consumed/assets"
        cleaned = self.run_remote(
            "racknerd",
            f"{consume_env} ACTIVE_CLAIM={self.release_dir}/.consumed {consumed_assets}/cleanup-state.sh",
            {"plaintext_state_removed", "state_cleanup"},
        )
        slot_cleanup = self.run_remote(
            "racknerd",
            f"{consume_env} ACTIVE_CLAIM={self.release_dir}/.consumed {consumed_assets}/cleanup-slots.sh",
            {"candidate_removed", "previous_removed"},
        )
        self.result["status"] = "verified"
        self.stage('production_verified', {**ready, **consumed, **slot_cleanup, **cleaned})

    def recover(self) -> None:
        downtime = getattr(self, 'deployment_mode', None) == 'downtime'
        self.stage("recovery_started", timeout=DOWNTIME_RECONCILE_TIMEOUT if downtime else None)
        if downtime and (getattr(self, 'route_switch_attempted', False) or getattr(self, 'public_exposed', False)):
            raise RuntimeError('public writes must be preserved')
        # A failed Compose recreation can leave the slot temporarily absent.
        # The signed resume helper checks the actual slot under the backup lock.
        recovery_needed = True if downtime and self.mask_intent else self.remote_pre_switch_recovery_needed()
        if recovery_needed is None:
            raise RuntimeError("old application slot state is unknown")
        migration_committed = self.migration_started
        if self.migration_started and (
            getattr(self, "manifest", {}).get("schema") == 2
            or getattr(self, "profile", {}).get("name") in {"195", "197", "198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}
        ):
            migration_committed = self.remote_migration_committed()
            if migration_committed is None:
                raise RuntimeError("migration committed state is unknown")
        if migration_committed and downtime:
            if not (online_backup_contract(self.manifest) and self.manifest.get('schema') == 2
                    and self.evidence.get('migration_evidence', {}).get('pending') == []):
                raise RuntimeError('live database compatibility is unproven; preserve data for repair')
        if recovery_needed and migration_committed and not downtime:
            assets, bundle_sha = stage_recovery_bundle(
                self.runner, self.manifest, self.release_dir,
                self.gate_dir.parent / 'recovery-helper-bundles', WORKSPACE, self.gate_dir,
            )
            values = self.run_remote(
                'racknerd', recovery_command(assets, bundle_sha, self.release_dir), set(RECOVERY_RESULT_FIELDS), timeout=3300,
            )
            self.units_masked = False
            self.result['status'] = 'recovered'
            self.stage('recovered', values)
            return
        if (downtime and self.mask_intent and not self.migration_started and not getattr(self, 'frozen', False)
                and freeze_recovery_contract(self.manifest)):
            guard = downtime_claim_guard(self.manifest, sha256_file(self.gate_dir / 'gate.json'),
                                         sha256_file(self.gate_dir / 'gate.sig'))
            published = dict(freeze_published='true', running_image_id='unverified', backup_units_restored='false',
                             plaintext_state_removed='false', state_cleanup='pending', release_claim_reconciled='false')
            values = self.run_remote('racknerd', guard + '''
if test -f freeze-published && test ! -L freeze-published; then
  printf '%s\\n' freeze_published=true running_image_id=unverified backup_units_restored=false \\
    plaintext_state_removed=false state_cleanup=pending release_claim_reconciled=false
else
  FREEZE_RECOVERY_ONLY=true assets/cleanup-state.sh
  assets/reconcile.sh
  printf 'freeze_published=false\\n'
fi
''', set(published), timeout=600)
            if values != published:
                if values != {'freeze_published': 'false', 'running_image_id': self.evidence['production_current_image_id'], 'backup_units_restored': 'true',
                              'plaintext_state_removed': 'true', 'state_cleanup': 'removed', 'release_claim_reconciled': 'true'}:
                    raise RuntimeError('incomplete freeze recovery is unproven')
                self.units_masked = False
                self._verify_recovery(values, downtime)
                return
        if recovery_needed or (downtime and self.mask_intent):
            env = quoted_env({"RELEASE_DIR": self.release_dir})
            if downtime:
                env += ' ' + quoted_env({'PUBLIC_DOMAIN': self.profile['public_domain'], 'DIRECT_IP': self.profile['direct_public_ip']})
            script = f"{env} {self.active_assets}/resume-old.sh"
            fields = {"old_application_resumed", "running_image_id"}
            values = (self._downtime_command('resume', script, fields) if downtime
                      else self.run_remote('racknerd', script, fields, timeout=600))
            if downtime and (values.get("old_application_resumed") != "true" or
                             values.get("running_image_id") != self.evidence["production_current_image_id"]):
                raise RuntimeError("resumed application differs from signed baseline")
        else:
            values = {}
        if self.mask_intent:
            masked = self.remote_units_masked()
            if masked is None:
                raise RuntimeError("backup unit mask state is unknown")
            self.units_masked = masked
        if self.units_masked:
            restore_env = quoted_env({"STATE_ROOT": "/opt/sub2api/backups/release-state", "STATE_DIR": self.state_dir})
            unit_values = self.restore_backup_units(restore_env)
            values.update(unit_values)
            self.units_masked = False
        try:
            cleaned = self.run_remote(
                "racknerd",
                f"{quoted_env({'RELEASE_DIR': self.release_dir})} {self.active_assets}/cleanup-state.sh",
                {"plaintext_state_removed", "state_cleanup"},
            )
        except UnexpectedRemoteStderr as error:
            if (
                error.values.get("plaintext_state_removed") != "true"
                or error.values.get("state_cleanup") not in {"removed", "recovery_point_preserved"}
            ):
                raise
            cleaned = error.values
        values.update(cleaned)
        try:
            self.run_remote(
                "racknerd",
                f"{quoted_env({'RELEASE_DIR': self.release_dir})} {self.active_assets}/reconcile.sh",
                {"release_claim_reconciled"},
            )
        except UnexpectedRemoteStderr:
            pass
        self._verify_recovery(values, downtime)

    def _verify_recovery(self, values: dict, downtime: bool) -> None:
        proof = self.run_remote(
            "racknerd",
            recovered_claim_probe_script(
                self.release_id,
                self.image_id,
                sha256_file(self.gate_dir / "gate.json"),
                sha256_file(self.gate_dir / "gate.sig"),
            ),
            RECOVERED_CLAIM_FIELDS,
        )
        baseline = self.evidence["production_current_image_id"] if downtime and self.mask_intent else None
        values.update(validate_recovered_claim_evidence(proof, self.image_id, baseline))
        self.result["status"] = "recovered"
        self.stage("recovered", values)

    def remote_migration_committed(self) -> bool | None:
        if self.manifest.get("schema") == 2:
            pending = self.evidence.get("migration_evidence", {}).get("pending", [])
            checks = " ".join(shlex.quote(str(item["filename"]) + "|" + str(item["checksum"])) for item in pending)
            # switch.sh binds the signed pending array itself; recompute the
            # same canonical digest during reconciliation before trusting the
            # committed marker.
            pending_digest = hashlib.sha256(canonical_json(pending)).hexdigest()
            marker_lines = "\n".join(
                f"observed_grep -Fxq {shlex.quote('migration=' + str(item['filename']) + ' checksum=' + str(item['checksum']))} \"$marker\""
                for item in pending
            ) or ":"
            script = f'''set -Eeuo pipefail
{observation_shell_helpers()}
marker={shlex.quote(self.state_dir + "/migration-committed")}
stage_file={shlex.quote(self.state_dir + "/switch-stage")}
unstarted=false
if test ! -e "$stage_file" && test ! -L "$stage_file"; then
  unstarted=true
elif test -f "$stage_file" && test ! -L "$stage_file"; then
  stage=$(cat "$stage_file")
  case "$stage" in initialized|downtime_stopped) unstarted=true ;; esac
fi
all_verified=true
pending_recorded=false
for item in {checks}; do
  filename=${{item%%|*}}; checksum=${{item#*|}}
  row=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT checksum FROM schema_migrations WHERE filename='$filename'")
  test -z "$row" || pending_recorded=true
  test "$row" = "$checksum" || all_verified=false
done
marker_verified=false
if test -e "$marker" || test -L "$marker"; then
  test -f "$marker"
  test ! -L "$marker"
  marker_metadata=$(stat -c '%U:%G:%a:%h' "$marker")
  test "$marker_metadata" = root:root:600:1
  if observed_grep -Fxq {shlex.quote('plan_sha256=' + pending_digest)} "$marker" && \
     observed_grep -Fxq {shlex.quote('catalog_sha256=' + str(self.manifest['catalog_sha256']))} "$marker" && \
     observed_grep -Fxq {shlex.quote('production_snapshot_sha256=' + str(self.evidence['production_snapshot_sha256']))} "$marker"; then
    {marker_lines}
    marker_verified=true
  fi
fi
  migration_containers=$(docker ps -aq -f name=^sub2api-migrate-{self.release_id}$)
  if test "$all_verified" = true && test "$marker_verified" = true; then printf 'migration_committed=true\\n'; elif test "$unstarted" = true && test "$pending_recorded" = false && test ! -e "$marker" && test ! -L "$marker" && test -z "$migration_containers"; then printf 'migration_committed=false\\n'; else printf 'migration_committed=unknown\\n'; fi'''
            try:
                value = self.run_remote("racknerd", script, {"migration_committed"})["migration_committed"]
            except BaseException:
                return None
            return {"true": True, "false": False}.get(value)
        if self.profile["name"] not in {"195", "197", "198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241", "242", "243", "244", "245"}:
            return self.migration_started
        status_by_migration = {
            "195_upstream_scheduling_monitor_rates.sql": self.migration_195_status,
            "196_ops_ingress_reject_aggregates.sql": self.migration_196_status,
            "197_auth_cache_invalidation_outbox.sql": self.migration_197_status,
            "198_normalize_managed_monitor_key_names.sql": self.migration_198_status,
            "199_group_reasoning_effort_policy.sql": self.migration_199_status,
            "200_alipay_mobile_precreate_deep_link.sql": self.migration_200_status,
            "201_group_auth_cache_image_generation.sql": self.migration_201_status,
            "202_composite_model_routes.sql": self.migration_202_status,
            "203_add_usage_log_session_id.sql": self.migration_203_status,
            "204_allow_live_usage_request_type.sql": self.migration_204_status,
            "205_add_group_allow_live.sql": self.migration_205_status,
            "206_add_users_email_alias_dedup_index_notx.sql": self.migration_206_status,
            "208_passkey_credentials.sql": self.migration_208_status,
            "209_user_usage_aggregation.sql": self.migration_209_status,
            "211_group_profit_control.sql": self.migration_211_status,
            "212_group_profit_control_auth_cache_invalidation.sql": self.migration_212_status,
            "214_add_usage_log_upstream_response_model.sql": self.migration_214_status,
            "215_add_usage_log_upstream_model_mismatch_index_notx.sql": self.migration_215_status,
            "216_channel_monitor_v2.sql": self.migration_216_status,
            "217_channel_monitor_mode.sql": self.migration_217_status,
            "218_channel_monitor_v2_ignored_error_categories.sql": self.migration_218_status,
            "219_channel_monitor_v2_seed_popular_models.sql": self.migration_219_status,
            "220_channel_monitor_v2_health_thresholds.sql": self.migration_220_status,
            "221_channel_monitor_v2_fixed_rollups.sql": self.migration_221_status,
            "222_channel_monitor_v2_rollup_permissions.sql": self.migration_222_status,
            "223_channel_monitor_v2_refresh_5m.sql": self.migration_223_status,
            "224_channel_monitor_v2_full_table_permissions.sql": self.migration_224_status,
            "225_channel_monitor_v2_default_ignore_and_cache.sql": self.migration_225_status,
            "226_channel_monitor_hide_throughput.sql": self.migration_226_status,
            "227_channel_monitor_v2_reset_factory_cache_thresholds.sql": self.migration_227_status,
            "228_channel_monitor_v2_privacy_defaults.sql": self.migration_228_status,
            "229_group_video_model_prices.sql": self.migration_229_status,
            "230_group_audio_voice_pricing.sql": self.migration_230_status,
            "231_group_search_price_per_1k.sql": self.migration_231_status,
            "232_clear_non_grok_video_generation_config.sql": self.migration_232_status,
            "233_upstream_management.sql": self.migration_233_status,
            "234_group_model_pricing.sql": self.migration_234_status,
            "235_group_usage_daily_rollups.sql": self.migration_235_status,
            "236_group_usage_rollup_timezone.sql": self.migration_236_status,
            "237_image_cost_routing.sql": self.migration_237_status,
            "238_upstream_account_lifecycle.sql": self.migration_238_status,
            "239_reconcile_non_grok_video_pricing.sql": self.migration_239_status,
            "240_upstream_observation_preference.sql": self.migration_240_status,
            "241_precise_upstream_effective_rate.sql": self.migration_241_status,
            "242_user_platform_quotas_add_cn_providers.sql": self.migration_242_status,
            "243_backfill_codex_fingerprint_seed.sql": self.migration_243_status,
            "244_channel_model_time_pricing.sql": self.migration_244_status,
            "245_channel_monitor_quota_mode.sql": self.migration_245_status,
        }
        pending = [migration for migration in self.manifest["migrations"] if status_by_migration.get(migration) == "absent"]
        pending_words = " ".join(shlex.quote(migration) for migration in pending)
        script = f"""
set -Eeuo pipefail
{observation_shell_helpers()}
marker={self.state_dir}/migration-committed
plan=
if test -e {self.state_dir}/migration-195-plan.sha256 || test -L {self.state_dir}/migration-195-plan.sha256; then
  test -f {self.state_dir}/migration-195-plan.sha256
  test ! -L {self.state_dir}/migration-195-plan.sha256
  plan=$(cat {self.state_dir}/migration-195-plan.sha256)
fi
gate={self.release_dir}/gate.json
container=sub2api-migrate-{self.release_id}
pending_migrations=({pending_words})
expected_manifest=$(jq -cS '.manifest.migration_sha256' "$gate" | sha256sum | awk '{{print $1}}')
marker_manifest=
if test -e "$marker" || test -L "$marker"; then
  test -f "$marker"
  test ! -L "$marker"
  marker_metadata=$(stat -c '%U:%G:%a:%h' "$marker")
  test "$marker_metadata" = root:root:600:1
  marker_manifest=$(sed -n 's/^migration_manifest_sha256=//p' "$marker")
fi
migration_inventory=$(jq -r '.manifest.migration_sha256 | to_entries[] | [.key,.value] | @tsv' "$gate")
all_verified=true
while IFS=$'\t' read -r migration checksum; do
  test -n "$migration" || continue
  row=$(docker exec sub2api-postgres psql -X -A -t -F '|' -U sub2api -d sub2api -c "SELECT filename,checksum FROM schema_migrations WHERE filename='$migration'")
  if test "$row" != "$migration|$checksum" || ! observed_grep -Fxq "migration=$migration checksum=$checksum" "$marker" 2>/dev/null; then
    all_verified=false
  fi
done <<<"$migration_inventory"
pending_recorded=false
for migration in "${{pending_migrations[@]}}"; do
  row=$(docker exec sub2api-postgres psql -X -A -t -U sub2api -d sub2api -c "SELECT checksum FROM schema_migrations WHERE filename='$migration'")
  if test -n "$row"; then
    pending_recorded=true
  fi
done
migration_containers=$(docker ps -aq -f name=^${{container}}$)
if test -f "$marker" && test ! -L "$marker" && test -n "$plan" && observed_grep -Fxq "plan_sha256=$plan" "$marker" && test "$marker_manifest" = "$expected_manifest" && test "$all_verified" = true; then
  printf 'migration_committed=true\n'
elif test ! -e "$marker" && test ! -L "$marker" && test "$pending_recorded" = false && test -z "$migration_containers"; then
  printf 'migration_committed=false\n'
else
  printf 'migration_committed=unknown\n'
fi
"""
        try:
            value = self.run_remote("racknerd", script, {"migration_committed"})["migration_committed"]
        except BaseException:
            return None
        if value == "true":
            return True
        if value == "false":
            return False
        return None

    def remote_pre_switch_recovery_needed(self) -> bool | None:
        managed_upstream = "/etc/nginx/conf.d/sub2api-release-upstream.conf"
        route_intent = f"{self.state_dir}/route-switch-intent"
        route_switched = f"{self.state_dir}/route-switched"
        script = f"""
set -Eeuo pipefail
{observation_shell_helpers()}
slot=/opt/sub2api/active-app
managed_upstream={managed_upstream}
active_container=$(sed -n 's/^container=//p' "$slot")
active_port=$(sed -n 's/^port=//p' "$slot")
slot_container_count=$(grep -c '^container=' "$slot")
slot_port_count=$(grep -c '^port=' "$slot")
slot_valid=false
if test -f "$slot" && test ! -L "$slot" && test "$slot_container_count" = 1 && test "$slot_port_count" = 1 && test -n "$active_container" && {{ test "$active_port" = 18080 || test "$active_port" = 18081; }}; then
  slot_valid=true
fi
app_status=$(docker inspect -f '{{{{.State.Status}}}}' "$active_container")
active_image=$(docker inspect -f '{{{{.Image}}}}' "$active_container")
pre_image=$(cat {self.state_dir}/pre-image-id)
nginx_status=$(observed_systemctl is-active nginx)
upstream_port=$(sed -nE 's/^[[:space:]]*server[[:space:]]+127[.]0[.]0[.]1:(18080|18081);[[:space:]]*$/\\1/p' "$managed_upstream")
upstream_count=$(printf '%s\n' "$upstream_port" | grep -c .)
upstream_valid=false
if test -f "$managed_upstream" && test ! -L "$managed_upstream" && test "$upstream_count" = 1 && test "$upstream_port" = "$active_port"; then
  upstream_valid=true
fi
route_marker_valid=true
if test -e {route_intent} || test -L {route_intent}; then
  route_marker_valid=false
  if test -f {route_intent} && test ! -L {route_intent} && test -f {route_switched} && test ! -L {route_switched}; then
    switched_port=$(sed -n 's/^route_port=//p' {route_switched})
    switched_count=$(grep -c '^route_port=' {route_switched})
    if test "$switched_count" = 1 && test "$switched_port" = "$active_port"; then
      route_marker_valid=true
    fi
  fi
elif test -e {route_switched} || test -L {route_switched}; then
  route_marker_valid=false
fi
if test -f {self.state_dir}/pre-image-id && test -f {self.state_dir}/SHA256SUMS && {{ test "$slot_valid" != true || test "$app_status" != running || test "$active_image" != "$pre_image" || test "$nginx_status" != active || test "$upstream_valid" != true || test "$route_marker_valid" != true; }}; then
  printf 'recovery_needed=true\n'
else
  printf 'recovery_needed=false\n'
fi
"""
        try:
            values = self.run_remote(
                "racknerd",
                script,
                {"recovery_needed"},
            )
        except BaseException:
            return None
        return {"true": True, "false": False}.get(values.get("recovery_needed"))

    def remote_units_masked(self) -> bool | None:
        try:
            values = self.run_remote(
                "racknerd",
                f"""set -Eeuo pipefail
{observation_shell_helpers()}
service_state=$(observed_systemctl is-enabled sub2api-backup.service)
timer_state=$(observed_systemctl is-enabled sub2api-backup.timer)
if test -f {self.state_dir}/masked.committed && test ! -L {self.state_dir}/masked.committed && test "$service_state" = masked && test "$timer_state" = masked; then printf 'units_masked=true\\n'; else printf 'units_masked=false\\n'; fi""",
                {"units_masked"},
            )
        except BaseException:
            return None
        return {"true": True, "false": False}.get(values.get("units_masked"))

    def rollback_route(self) -> dict[str, str]:
        claim = "/opt/sub2api/releases/.active-release"
        consumed = f"{self.release_dir}/.consumed"
        values = self.run_remote(
            "racknerd",
            f"claim={claim}; if test ! -d \"$claim\" && test -d {consumed}; then claim={consumed}; fi; {quoted_env({'RELEASE_DIR': self.release_dir, 'PUBLIC_DOMAIN': self.profile['public_domain'], 'DIRECT_IP': self.profile['direct_public_ip']})} ACTIVE_CLAIM=\"$claim\" \"$claim/assets/rollback-route.sh\"",
            {"route_rollback", "nginx_reload", "active_container", "active_port", "candidate_preserved"}
            | ({"rollback_instance"} if self.blue_green else set()),
        )
        self.route_switched = False
        self.public_exposed = False
        return values

    def emergency_close(self) -> None:
        if self.deployment_mode == "downtime":
            values = self.run_remote(
                "racknerd", f"{quoted_env({'RELEASE_DIR': self.release_dir})} {self.active_assets}/emergency-close.sh",
                {"ingress_closed"}, timeout=300,
            )
            if values.get("ingress_closed") != "true":
                raise RuntimeError("downtime ingress closure is unproven")
            return
        # Backward-compatible method name: blue/green recovery restores the
        # old route and keeps Nginx serving instead of closing public traffic.
        self.rollback_route()

    def remote_gate_consumed(self) -> bool | None:
        try:
            values = self.run_remote(
                "racknerd",
                gate_consumption_probe_script(self.release_dir, self.release_id, self.image_id, blue_green=self.blue_green),
                {"gate_consumed"},
            )
        except BaseException:
            return None
        consumed = values.get("gate_consumed")
        if consumed == "true":
            return True
        if consumed == "false":
            return False
        return None

    def finish_consumed_cleanup(self) -> dict[str, str]:
        consume_env = quoted_env({"RELEASE_DIR": self.release_dir})
        consumed = f"{self.release_dir}/.consumed"
        assets = f"{consumed}/assets"
        cleaned = self.run_remote(
            "racknerd",
            f"{consume_env} ACTIVE_CLAIM={consumed} {assets}/cleanup-state.sh",
            {"plaintext_state_removed", "state_cleanup"},
        )
        slots = self.run_remote(
            "racknerd",
            f"{consume_env} ACTIVE_CLAIM={consumed} {assets}/cleanup-slots.sh",
            {"candidate_removed", "previous_removed"},
        )
        return {**cleaned, **slots}

    def remote_gate_claimed(self) -> bool | None:
        try:
            values = self.run_remote(
                "racknerd",
                f"if test -d /opt/sub2api/releases/.active-release && test ! -L /opt/sub2api/releases/.active-release && test -f /opt/sub2api/releases/.active-release/release_id && test -f /opt/sub2api/releases/.active-release/gate.json && grep -Fxq 'release_id={self.release_id}' /opt/sub2api/releases/.active-release/release_id; then printf 'gate_claimed=true\\n'; else printf 'gate_claimed=false\\n'; fi",
                {"gate_claimed"},
            )
        except BaseException:
            return None
        return values.get("gate_claimed") == "true"

    def remote_active_claim_exists(self) -> bool | None:
        try:
            values = self.run_remote(
                "racknerd",
                "if test -e /opt/sub2api/releases/.active-release || test -L /opt/sub2api/releases/.active-release; then printf 'active_claim=true\\n'; else printf 'active_claim=false\\n'; fi",
                {"active_claim"},
            )
        except BaseException:
            return None
        return values.get("active_claim") == "true"

    def execute(self) -> None:
        resume_preflight = getattr(self, "before_claim_guard", None) is not None
        try:
            fixed_reserve = capacity_v1(getattr(self, 'manifest', {}))
            if fixed_reserve:
                verify_managed_backup_capacity(self.runner, self.environment)
            if resume_preflight:
                self.before_claim_guard()
                if self.manifest.get('schema') != 2:
                    raise RuntimeError('before-claim resume requires Gate v2')
            else:
                ensure_backup_capacity(
                    self.runner, self.environment, self.profile["minimum_backup_free_bytes"],
                    self.gate_dir.parent, self.release_id,
                    **({"fixed_reserve": True} if fixed_reserve else {}),
                )
            if getattr(self, 'manifest', {}).get('schema') == 2:
                self.capacity_report = check_peak_capacity(
                    self.runner, self.environment, self.profile, self.gate_dir.parent,
                    self.release_id, (self.manifest.get('recovery_gate') or {}).get('mode', 'specialized'),
                    self.evidence['candidate_size'],
                    **({"gate_manifest": self.manifest, "gate_evidence": self.evidence, "signed_gate_dir": self.gate_dir}
                       if int(self.manifest.get("profile", 0)) >= 297 else {}),
                )
            if resume_preflight:
                self.before_claim_guard()
                resume_preflight = False
            self.upload_assets()
            self.preflight()
            self.verify_public_health_routes("pre_switch")
            self.freeze()
            if self.blue_green:
                eligible = self.blue_green_action("eligible", {"active_instance", "old_boot", "running_image_id"})
                self.verify_blue_green_routes(eligible["active_instance"], True, "blue_green_baseline_verified", identity=eligible)
            if getattr(self, 'deployment_mode', None) == 'downtime':
                if getattr(self, 'manifest', {}).get('schema') == 2:
                    self.prepare_downtime()
                else:
                    self.backup()
                self.stop_downtime()
                self.migration_preflight()
            else:
                self.migration_preflight()
                self.backup()
                if self.blue_green:
                    confirmed = self.blue_green_action("backup-verified", {"online_backup", "promoted_receipt_sha256"})
                    if (confirmed.get("online_backup") != "pass" or confirmed.get("promoted_receipt_sha256") !=
                            promoted_receipt_sha(self.release_id, self.backup_values)):
                        raise RuntimeError("online backup receipt unavailable")
                    self.stage("blue_green_backup_verified", confirmed)
            self.apply_nginx_ingress()
            self.bind_migration_plan()
            self.switch()
            if getattr(self, "manifest", {}).get("schema") == 2:
                self.postflight_migration_hooks_v2()
            self.verify_and_finalize()
        except BaseException as error:
            self.failure_diagnostic = diagnostic(self.result.get("stage", "production_release"), error)
            if resume_preflight:
                self.result["status"] = "blocked_reconciliation"
                self.stage("resume_before_claim_blocked")
                raise
            # The stop may still be in flight or its observations incomplete.
            # Preserve the claim for inspection before issuing any more commands.
            if getattr(self, 'deployment_mode', None) == 'downtime' and self.result.get('status') == 'blocked_reconciliation':
                raise
            if not self.claimed:
                claimed = self.remote_gate_claimed()
                if claimed is None:
                    self.result["status"] = "blocked_reconciliation"
                    self.stage("remote_claim_status_unknown")
                    raise
                self.claimed = claimed
                if not self.claimed:
                    active_claim = self.remote_active_claim_exists()
                    if active_claim is None:
                        self.result["status"] = "blocked_reconciliation"
                        self.stage("active_claim_status_unknown")
                        raise
                    if active_claim:
                        self.result["status"] = "blocked_reconciliation"
                        self.stage("incomplete_remote_claim")
                        raise
                    self.result["status"] = "failed"
                    self.stage("failed_before_claim")
                    raise
            gate_consumed = self.remote_gate_consumed()
            if gate_consumed is None:
                self.result["status"] = "blocked_reconciliation"
                # Consumption is the irreversible commit point.  If its
                # outcome cannot be proven, a route rollback could undo a
                # release that has already been committed and leave the
                # database/application pair inconsistent.  Freeze the
                # decision at reconciliation instead; a later status/recovery
                # pass will either finish cleanup or perform the pre-consume
                # rollback once the marker is known to be absent.
                self.stage("gate_consumption_status_unknown", {"route_rollback": "deferred_reconciliation"})
                raise
            if gate_consumed:
                try:
                    ready = {}
                    if self.blue_green or int(self.manifest.get('profile', 0)) >= 297:
                        stage = 'blue_green_consume_ready' if self.blue_green else 'downtime_consume_ready'
                        records = [event['evidence'] for event in self.result['history'] if event['stage'] == stage]
                        if len(records) != 1:
                            raise RuntimeError('missing or ambiguous consumption evidence')
                        ready = records[0]
                    if self.blue_green:
                        self.verify_blue_green_routes(f'{self.release_id}-candidate', True, 'blue_green_promoted')
                    cleanup = self.finish_consumed_cleanup()
                except BaseException:
                    self.result["status"] = "blocked_reconciliation"
                    self.stage("consumed_cleanup_requires_reconciliation", {"gate_consumed": "true"})
                    raise
                self.result["status"] = "verified"
                self.stage("production_verified_after_reconciliation", {**ready, "gate_consumed": "true", **cleanup})
                return
            if self.blue_green and (self.migration_started or self.route_switch_attempted):
                self.result["status"] = "blocked_reconciliation"
                if self.route_switch_attempted and self.result.get("stage") in {
                    "public_route_verification", "nginx_reloaded", "blue_green_routed", "blue_green_observed",
                    "post_switch_public_health_failed", "post_switch_public_health_verified",
                }:
                    try:
                        self.reverse_blue_green()
                    except BaseException:
                        self.stage("route_rollback_requires_reconciliation")
                else:
                    self.stage("blue_green_preserved")
                raise
            if getattr(self, "deployment_mode", None) == "downtime" and (
                getattr(self, "route_switch_attempted", False) or self.public_exposed
            ):
                # The reply to expose may have been lost after accepting writes.
                self.result["status"] = "blocked_reconciliation"
                try:
                    self.emergency_close()
                except BaseException:
                    self.stage("downtime_exposure_requires_reconciliation", {"ingress_closed": "unknown"})
                else:
                    self.stage("downtime_exposure_requires_reconciliation", {"ingress_closed": "true"})
                raise
            ingress_rollback_failed = False
            if getattr(self, "nginx_ingress_attempted", False):
                try:
                    ingress_rollback = self.rollback_nginx_ingress()
                    self.stage("nginx_ingress_rollback_completed", ingress_rollback)
                except BaseException:
                    ingress_rollback_failed = True
                    self.result["status"] = "blocked_reconciliation"
                    self.stage("nginx_ingress_rollback_failed")
            if getattr(self, "deployment_mode", "blue-green") == "downtime" and (self.migration_started or self.frozen):
                try:
                    self.recover()
                except BaseException:
                    self.result["status"] = "blocked_reconciliation"
                    self.stage("blocked_reconciliation")
                else:
                    if ingress_rollback_failed:
                        self.result["status"] = "blocked_reconciliation"
                        self.stage("nginx_ingress_rollback_requires_reconciliation", {"application_recovery": "completed"})
                raise
            if getattr(self, "route_switch_attempted", False) or self.public_exposed:
                rollback: dict[str, str] | None = None
                try:
                    rollback = self.rollback_route()
                    self.stage("route_restored", rollback)
                except BaseException:
                    self.result["status"] = "blocked_reconciliation"
                    self.stage("route_rollback_requires_reconciliation")
                else:
                    self.result["status"] = "blocked_reconciliation"
                raise
            try:
                self.recover()
            except BaseException as recovery_error:
                if isinstance(recovery_error, ReleaseChildFailure):
                    self.failure_diagnostic["recovery_failure"] = recovery_error.diagnostic
                self.result["status"] = "blocked_reconciliation"
                self.stage("blocked_reconciliation")
            else:
                if ingress_rollback_failed:
                    self.result["status"] = "blocked_reconciliation"
                    self.stage("nginx_ingress_rollback_requires_reconciliation", {"application_recovery": "completed"})
            raise
        self.result["status"] = "verified"
        self._save_result()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--gate", required=True)
    parser.add_argument("--profile", required=True)
    args = parser.parse_args()
    release = None
    try:
        release = ProductionRelease(Path(args.gate).resolve(), args.profile)
        release.execute()
    except BaseException as error:
        import sys

        detail = getattr(release, "failure_diagnostic", None) or diagnostic("production_release", error)
        print(json.dumps(detail), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import shlex
import time
from pathlib import Path

from . import billing_baseline
from .gate import verify_gate
from .manifest import manifest_release_asset_layout, release_unit_relative_paths, validate_manifest_profile_contract
from .profiles import get_profile
from .bootstrap import install_vm_validator
from .paths import LAYOUT_SKILL_V1, RELEASE_PACKAGE_ROOT, TRUSTED_VM_PUBLIC_KEY
from .ssh import SSHRunner
from .atomic import atomic_write, canonical_json, read_replaceable_bytes, read_replaceable_text
from .vm_build import (
    BUILD_FAILURE_CODES, BUILD_FAILURE_PHASES, BUILD_FAILURE_ROLES, BUILD_FAILURE_METHODS,
    VMCandidateBuildError, bind_build_dependencies,
    ensure_vm_build_dependencies, validate_build_dependency_binding, validate_build_dependency_report,
)


TRUSTED_KEY = TRUSTED_VM_PUBLIC_KEY
SPACE_CLEANER = RELEASE_PACKAGE_ROOT / "vm-space-clean.sh"


def _validator_assets_script(manifest: dict) -> str:
    """Each installed asset must independently satisfy metadata and bytes."""
    return f'''set -Eeuo pipefail
for asset in /usr/local/libexec/sub2api-vm-validate /usr/local/libexec/sub2api-sign-gate /usr/local/libexec/sub2api-sign-dr-evidence; do
  test -f "$asset"
  test ! -L "$asset"
  required_value=$(stat -c '%U:%G:%a' "$asset")
  test "$required_value" = root:root:700
done
required_value=$(sha256sum /usr/local/libexec/sub2api-vm-validate | awk '{{print $1}}')
test "$required_value" = {shlex.quote(manifest['vm_validator_sha256'])}
required_value=$(sha256sum /usr/local/libexec/sub2api-sign-gate | awk '{{print $1}}')
test "$required_value" = {shlex.quote(manifest['vm_gate_signer_sha256'])}
required_value=$(sha256sum /usr/local/libexec/sub2api-sign-dr-evidence | awk '{{print $1}}')
test "$required_value" = {shlex.quote(manifest['vm_dr_signer_sha256'])}
printf 'validator_assets_verified=true\\n'
'''


SPACE_FIELDS = {
    "cleanup_mode",
    "space_status",
    "free_bytes",
    "required_bytes",
    "container_candidates",
    "container_candidate_logical_bytes",
    "image_candidates",
    "image_candidate_logical_bytes",
    "removed_containers",
    "removed_images",
    "build_cache_policy",
    "build_cache_records",
    "build_cache_gc_attempted",
}

VM_WORKER_FIELDS = {
    "worker_status",
    "worker_pid",
    "worker_token_match",
    "worker_exit_code",
    "gate_stage",
    "gate_failure_category",
    "gate_build_failure_code",
    "gate_build_failure_phase", "gate_build_failure_role", "gate_build_failure_method", "gate_build_retry_count",
    "gate_output_ready",
    "gate_signature_ready",
    "candidate_archive_ready",
    "raw_log_status",
    "raw_log_bytes",
}


class VMWorkerNotStartedError(RuntimeError):
    """The remote host repeatedly proved that no worker handshake exists."""


class VMWorkerStateUnknownError(RuntimeError):
    """The worker may still exist, so its input and evidence must be preserved."""


def _remote_vm_worker_script(
    *,
    remote_root: str,
    remote_manifest: str,
    remote_snapshot: str = "",
    remote_pre_gate_descriptor: str = "",
    remote_output: str,
    remote_space_cleaner: str,
    prebuild_cleanup_applied: bool,
    validator: str,
    release_id: str,
    reuse_image: str = "",
    reuse_sha: str = "",
) -> str:
    """Create a detached VM validator wrapper.

    The wrapper owns its stdout/stderr and writes a small state protocol. This
    keeps a long Docker build independent from the lifetime of the SSH channel.
    Raw output remains on the VM and is never returned through the structured
    stdout interface.
    """

    quoted = {name: shlex.quote(value) for name, value in {
        "remote_root": remote_root,
        "remote_manifest": remote_manifest,
        "remote_output": remote_output,
        "remote_space_cleaner": remote_space_cleaner,
        "validator": validator,
        "release_id": release_id,
    }.items()}
    worker_dir = f"{remote_root}/worker"
    wrapper = f"{worker_dir}/run-validator.sh"
    raw_root = f"/opt/sub2api-deploy/release-logs/{release_id}"
    raw_log = f"{raw_root}/vm-validate.raw.log"
    return f'''set -Eeuo pipefail
remote_root={quoted["remote_root"]}
worker_dir={shlex.quote(worker_dir)}
wrapper={shlex.quote(wrapper)}
raw_root={shlex.quote(raw_root)}
raw_log={shlex.quote(raw_log)}
validator={quoted["validator"]}
manifest={quoted["remote_manifest"]}
snapshot={shlex.quote(remote_snapshot)}
pre_gate_descriptor={shlex.quote(remote_pre_gate_descriptor)}
output={quoted["remote_output"]}
space_cleaner={quoted["remote_space_cleaner"]}
prebuild_cleanup_applied={str(prebuild_cleanup_applied).lower()}
release_id={quoted["release_id"]}
install -d -o 0 -g 0 -m 700 "$worker_dir"
[[ -d "$worker_dir" && ! -L "$worker_dir" ]]
worker_metadata=$(stat -c '%u:%g:%a' "$worker_dir") || exit $?
[[ $worker_metadata == 0:0:700 ]]
command -v nohup >/dev/null
command -v setsid >/dev/null
if [[ -e "$raw_root" ]]; then
  [[ -d "$raw_root" && ! -L "$raw_root" ]]
  raw_root_metadata=$(stat -c '%u:%g:%a' "$raw_root") || exit $?
  [[ $raw_root_metadata == 0:0:700 ]]
else
  install -d -o 0 -g 0 -m 700 "$raw_root"
fi
if [[ -e "$raw_log" ]]; then
  [[ -f "$raw_log" && ! -L "$raw_log" ]]
  raw_log_metadata=$(stat -c '%u:%g:%a:%h' "$raw_log") || exit $?
  [[ $raw_log_metadata == 0:0:600:1 ]]
else
  : >"$raw_log"
  chown 0:0 "$raw_log"
  chmod 600 "$raw_log"
fi
cat >"$wrapper" <<'RUNNER'
#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
worker_dir={shlex.quote(worker_dir)}
raw_log={shlex.quote(raw_log)}
validator={shlex.quote(validator)}
manifest={shlex.quote(remote_manifest)}
snapshot={shlex.quote(remote_snapshot)}
pre_gate_descriptor={shlex.quote(remote_pre_gate_descriptor)}
output={shlex.quote(remote_output)}
space_cleaner={shlex.quote(remote_space_cleaner)}
prebuild_cleanup_applied={str(prebuild_cleanup_applied).lower()}
release_id={shlex.quote(release_id)}
state_write() {{
  local key=$1 value=$2
  local tmp="$worker_dir/$key.tmp"
  printf '%s\n' "$value" >"$tmp"
  chmod 600 "$tmp"
  mv -T -- "$tmp" "$worker_dir/$key"
}}
boot_id=$(tr -d '\r\n' < /proc/sys/kernel/random/boot_id)
start_token=$(awk '{{print $22}}' /proc/$$/stat)
state_write boot_id "$boot_id"
state_write start_token "$start_token"
state_write pid "$$"
state_write status running
set +e
"$validator" "$manifest" "$output" "$snapshot" "$pre_gate_descriptor" "$space_cleaner" "$prebuild_cleanup_applied" {shlex.quote(reuse_image)} {shlex.quote(reuse_sha)} >>"$raw_log" 2>&1
exit_code=$?
set -e
gate_root=${{output%/output}}
if [[ -d "$gate_root" && ! -L "$gate_root" ]]; then
  gate_logs="$gate_root/logs"
  if [[ -e "$gate_logs" ]]; then
    if [[ -d "$gate_logs" && ! -L "$gate_logs" ]] && gate_logs_metadata=$(stat -c '%u:%g:%a' "$gate_logs") && [[ $gate_logs_metadata == 0:0:700 ]]; then
      :
    else
      exit_code=98
    fi
  else
    install -d -o 0 -g 0 -m 700 "$gate_logs" || exit_code=98
  fi
  if [[ "$exit_code" != 98 ]] && ! install -o 0 -g 0 -m 600 "$raw_log" "$gate_logs/vm-validate.raw.log"; then
    [[ "$exit_code" != 0 ]] || exit_code=98
  fi
elif [[ "$exit_code" == 0 ]]; then
  exit_code=98
fi
state_write exit_code "$exit_code"
state_write status exited
exit "$exit_code"
RUNNER
chmod 700 "$wrapper"
wrapper_metadata=$(stat -c '%u:%g:%a:%h' "$wrapper") || exit $?
[[ $wrapper_metadata == 0:0:700:1 ]]
launch_state_tmp="$worker_dir/status.tmp"
printf 'launching\n' >"$launch_state_tmp"
chmod 600 "$launch_state_tmp"
mv -T -- "$launch_state_tmp" "$worker_dir/status"
nohup setsid "$wrapper" >>"$raw_log" 2>&1 </dev/null &
launcher_pid=$!
printf 'worker_started=true\n'
printf 'launcher_pid=%s\n' "$launcher_pid"
printf 'raw_log_ready=true\n'
'''


def _poll_vm_worker_script(
    *,
    remote_root: str,
    remote_output: str,
    release_id: str,
) -> str:
    worker_dir = f"{remote_root}/worker"
    raw_log = f"/opt/sub2api-deploy/release-logs/{release_id}/vm-validate.raw.log"
    return f'''set -Eeuo pipefail
worker_dir={shlex.quote(worker_dir)}
output={shlex.quote(remote_output)}
raw_log={shlex.quote(raw_log)}
state_contract=ok
read_state() {{
  local target=$1 path=$2 default=$3 state_value state_metadata
  if [[ ! -e "$path" && ! -L "$path" ]]; then printf -v "$target" '%s' "$default"; return; fi
  if [[ ! -f "$path" || -L "$path" ]] || ! state_metadata=$(stat -c '%u:%g:%a:%h' "$path") || [[ $state_metadata != 0:0:600:1 ]]; then
    state_contract=invalid
    printf -v "$target" '%s' invalid
    return
  fi
  if ! state_value=$(tr -d '\r\n' <"$path"); then
    state_contract=invalid
    printf -v "$target" '%s' invalid
    return
  fi
  printf -v "$target" '%s' "$state_value"
}}
read_optional() {{
  local path=$1 default=$2
  [[ -f "$path" && ! -L "$path" ]] && tr -d '\r\n' <"$path" || printf '%s' "$default"
}}
read_state pid "$worker_dir/pid" 0
read_state boot_id "$worker_dir/boot_id" absent
read_state start_token "$worker_dir/start_token" absent
read_state worker_status "$worker_dir/status" absent
read_state worker_exit_code "$worker_dir/exit_code" pending
if [[ "$state_contract" != ok ]]; then worker_status=invalid; fi
token_match=no
if [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 1 && -r "/proc/$pid/stat" && -r /proc/sys/kernel/random/boot_id ]]; then
  current_boot_id=$(tr -d '\r\n' < /proc/sys/kernel/random/boot_id)
  current_start_token=$(awk '{{print $22}}' "/proc/$pid/stat")
  if [[ "$current_boot_id" == "$boot_id" && "$current_start_token" == "$start_token" ]]; then token_match=yes; fi
fi
gate_root=${{output%/output}}
gate_build_failure_code=none
build_code_path="$gate_root/build-failure-code"
if [[ -e "$build_code_path" || -L "$build_code_path" ]]; then
  if [[ -f "$build_code_path" && ! -L "$build_code_path" ]] &&
     build_code_metadata=$(stat -c '%u:%g:%a:%h' "$build_code_path") &&
     [[ $build_code_metadata == 0:0:400:1 || $build_code_metadata == 0:0:600:1 ]]; then
    gate_build_failure_code=$(tr -d '\r\n' <"$build_code_path")
  else
    gate_build_failure_code=none
  fi
fi
case "$gate_build_failure_code" in
  {'|'.join(sorted(BUILD_FAILURE_CODES))}) ;;
  *) gate_build_failure_code=none ;;
esac
read_build_detail() {{
  local path=$1 metadata size
  if [[ -f $path && ! -L $path ]] && metadata=$(stat -c '%u:%g:%a:%h' "$path") &&
     [[ $metadata == 0:0:400:1 || $metadata == 0:0:600:1 ]] && size=$(stat -c '%s' "$path") &&
     [[ $size =~ ^[1-9][0-9]{{0,2}}$ && $size -le 128 ]]; then
    tr -d '\\r\\n' < "$path"
  else printf '%s' none; fi
}}
gate_build_failure_phase=$(read_build_detail "$gate_root/build-failure-phase")
gate_build_failure_role=$(read_build_detail "$gate_root/build-failure-role")
gate_build_failure_method=$(read_build_detail "$gate_root/build-failure-method")
gate_build_retry_count=$(read_build_detail "$gate_root/build-retry-count")
case "$gate_build_failure_phase" in {'|'.join(sorted(BUILD_FAILURE_PHASES))}) ;; *) gate_build_failure_phase=none;; esac
case "$gate_build_failure_role" in {'|'.join(sorted(BUILD_FAILURE_ROLES))}) ;; *) gate_build_failure_role=none;; esac
case "$gate_build_failure_method" in {'|'.join(sorted(BUILD_FAILURE_METHODS))}) ;; *) gate_build_failure_method=none;; esac
[[ $gate_build_retry_count == 0 ]] || gate_build_retry_count=0
printf 'worker_status=%s\n' "$worker_status"
printf 'worker_pid=%s\n' "$pid"
printf 'worker_token_match=%s\n' "$token_match"
printf 'worker_exit_code=%s\n' "$worker_exit_code"
printf 'gate_stage=%s\n' "$(read_optional "$gate_root/stage" absent)"
printf 'gate_failure_category=%s\n' "$(read_optional "$gate_root/failure-category" absent)"
printf 'gate_build_failure_code=%s\n' "$gate_build_failure_code"
printf 'gate_build_failure_phase=%s\ngate_build_failure_role=%s\ngate_build_failure_method=%s\ngate_build_retry_count=%s\n' "$gate_build_failure_phase" "$gate_build_failure_role" "$gate_build_failure_method" "$gate_build_retry_count"
printf 'gate_output_ready=%s\n' "$(test -f "$output/gate.json" && test ! -L "$output/gate.json" && echo yes || echo no)"
printf 'gate_signature_ready=%s\n' "$(test -f "$output/gate.sig" && test ! -L "$output/gate.sig" && echo yes || echo no)"
printf 'candidate_archive_ready=%s\n' "$(test -f "$output/candidate.tar.gz" && test ! -L "$output/candidate.tar.gz" && echo yes || echo no)"
raw_root=${{raw_log%/*}}
if [[ -d "$raw_root" && ! -L "$raw_root" && -f "$raw_log" && ! -L "$raw_log" ]] &&
   raw_root_metadata=$(stat -c '%u:%g:%a' "$raw_root") && [[ $raw_root_metadata == 0:0:700 ]] &&
   raw_log_metadata=$(stat -c '%u:%g:%a:%h' "$raw_log") && [[ $raw_log_metadata == 0:0:600:1 ]] &&
   raw_log_bytes=$(stat -c '%s' "$raw_log"); then
  printf 'raw_log_status=ok\n'
  printf 'raw_log_bytes=%s\n' "$raw_log_bytes"
else
  printf 'raw_log_status=invalid\n'
  printf 'raw_log_bytes=0\n'
fi
'''


def _wait_for_vm_worker(
    runner: SSHRunner,
    *,
    remote_root: str,
    remote_output: str,
    release_id: str,
    timeout_seconds: int = 7200,
    poll_seconds: float = 3.0,
    max_stale_polls: int = 3,
    max_absent_polls: int = 20,
) -> dict[str, str]:
    """Poll a detached validator and tolerate transient SSH disconnects."""

    deadline = time.monotonic() + timeout_seconds
    last_error: Exception | None = None
    stale_polls = 0
    absent_polls = 0
    while time.monotonic() < deadline:
        try:
            result = runner.run(
                "local_vm",
                _poll_vm_worker_script(remote_root=remote_root, remote_output=remote_output, release_id=release_id),
                VM_WORKER_FIELDS,
                timeout=120,
            ).values
        except (OSError, RuntimeError, TimeoutError) as error:
            last_error = error
            time.sleep(poll_seconds)
            continue
        last_error = None
        status = result["worker_status"]
        if status == "exited":
            if result["worker_token_match"] == "no":
                if not result["worker_exit_code"].isdigit():
                    raise VMWorkerStateUnknownError("detached VM validator returned an invalid exit code")
                return result
            stale_polls += 1
            if stale_polls >= max_stale_polls:
                raise VMWorkerStateUnknownError("detached VM validator exited without releasing its process identity")
        elif status == "absent":
            absent_polls += 1
            if absent_polls >= max_absent_polls:
                raise VMWorkerNotStartedError("detached VM validator did not complete its startup handshake")
        elif status == "launching":
            absent_polls += 1
            if absent_polls >= max_absent_polls:
                raise VMWorkerStateUnknownError("detached VM validator did not advance beyond its launcher handshake")
        elif status == "running":
            absent_polls = 0
            if result["worker_token_match"] == "yes":
                stale_polls = 0
            else:
                stale_polls += 1
                if stale_polls >= max_stale_polls:
                    raise VMWorkerStateUnknownError("detached VM validator lost its process identity")
        else:
            raise VMWorkerStateUnknownError("remote VM validator returned an invalid worker status")
        time.sleep(poll_seconds)
    if last_error is not None:
        raise VMWorkerStateUnknownError("timed out waiting for detached VM validator") from last_error
    raise VMWorkerStateUnknownError("timed out waiting for detached VM validator")


def _vm_worker_build_failure_code(worker: dict[str, str]) -> str | None:
    code = worker.get("gate_build_failure_code", "none")
    if isinstance(code, str) and code in BUILD_FAILURE_CODES and code != "none":
        return code
    if worker.get("gate_stage") in {"candidate_build", "build_dependencies"}:
        return "build_preflight_unproven"
    return None


def _validate_completed_vm_worker(worker: dict[str, str]) -> None:
    if worker["worker_exit_code"] != "0":
        code = _vm_worker_build_failure_code(worker)
        if code is not None:
            raise RuntimeError(f"remote VM validator failed: {code}")
        raise RuntimeError("remote VM validator failed; inspect structured Gate evidence")
    if worker["raw_log_status"] != "ok":
        raise RuntimeError("detached VM validator raw log contract failed")
    if (
        worker["gate_output_ready"] != "yes"
        or worker["gate_signature_ready"] != "yes"
        or worker["candidate_archive_ready"] != "yes"
    ):
        raise RuntimeError("detached VM validator exited without complete Gate output")


def _persist_vm_build_failure(worker: dict[str, str], manifest: dict, run_dir: Path) -> None:
    if worker["worker_exit_code"] == "0":
        return
    code = _vm_worker_build_failure_code(worker)
    if code is None:
        return
    phase = worker.get("gate_build_failure_phase", "none")
    if not isinstance(phase, str) or phase not in BUILD_FAILURE_PHASES - {"none"}:
        phase = "candidate" if worker.get("gate_stage") == "candidate_build" else "contract"
    role = worker.get("gate_build_failure_role", "none")
    if not isinstance(role, str) or role not in BUILD_FAILURE_ROLES:
        role = "none"
    method = worker.get("gate_build_failure_method", "unknown")
    if not isinstance(method, str) or method not in BUILD_FAILURE_METHODS - {"none"}:
        method = "unknown"
    report = {
        "schema_version": 1, "release_id": manifest["release_id"],
        "commit_sha": manifest["commit_sha"], "status": "failed",
        "build_failure_code": code,
        "build_failure_phase": phase, "build_failure_role": role, "build_failure_method": method, "build_retry_count": "0",
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    atomic_write(run_dir / "vm-build-failure.json", canonical_json(report) + b"\n")


def space_cleaner_checksum(manifest: dict[str, object]) -> str:
    layout = manifest_release_asset_layout(manifest)
    if layout != LAYOUT_SKILL_V1:
        raise RuntimeError("VM validation only accepts new skill-v1 manifests")
    release_assets = manifest.get("release_asset_sha256")
    if not isinstance(release_assets, dict):
        raise RuntimeError("manifest release asset checksums are missing")
    cleaner_key = release_unit_relative_paths(layout)["space_cleaner"]
    checksum = release_assets.get(cleaner_key)
    if not isinstance(checksum, str):
        raise RuntimeError("manifest VM space cleaner checksum is missing")
    return checksum


def ensure_vm_space(runner: SSHRunner, cleaner: str, manifest: dict[str, object]) -> dict[str, str]:
    arguments = [shlex.quote(str(manifest["commit_sha"]))]
    compatibility_fields = ("compatibility_version", "compatibility_commit", "compatibility_image_id")
    if any(field in manifest for field in compatibility_fields):
        if not all(field in manifest for field in compatibility_fields):
            raise RuntimeError("manifest compatibility identity is incomplete")
        arguments.extend(shlex.quote(str(manifest[field])) for field in compatibility_fields)
    argument_text = " ".join(arguments)
    command = f"{shlex.quote(cleaner)} dry-run {argument_text}"
    report = runner.run("local_vm", command, SPACE_FIELDS, timeout=600).values
    if report["space_status"] == "sufficient":
        return {**report, "cleanup_applied": "false"}
    if report["space_status"] != "insufficient":
        raise RuntimeError("VM space cleaner returned an invalid status")
    runner.run(
        "local_vm",
        f"{shlex.quote(cleaner)} apply {argument_text}",
        SPACE_FIELDS,
        timeout=600,
    )
    verified = runner.run("local_vm", command, SPACE_FIELDS, timeout=600).values
    if verified["space_status"] != "sufficient":
        raise RuntimeError("VM disk space remains insufficient after one allowlisted cleanup")
    return {**verified, "cleanup_applied": "true"}


def _ensure_build_dependencies(runner: SSHRunner, manifest: dict, manifest_path: Path) -> dict:
    """Bind a new execution locally; an existing proof is never solved twice."""
    validate_build_dependency_binding(manifest)
    if "build_dependencies" in manifest:
        return manifest
    try:
        verified = ensure_vm_build_dependencies(runner, manifest)
        bound = bind_build_dependencies(manifest, verified)
        atomic_write(manifest_path, canonical_json(bound) + b"\n", 0o400)
        report = verified.report
    except BaseException as error:
        report = getattr(error, "report", {})
        if not validate_build_dependency_report(report) or report.get("build_dependency_status") != "failed":
            report = VMCandidateBuildError({"build_failure_code": "build_preflight_unproven"}).report
        atomic_write(manifest_path.with_name("build-dependencies.json"), canonical_json({"checked_at": int(time.time()), **report}) + b"\n")
        raise
    atomic_write(manifest_path.with_name("build-dependencies.json"), canonical_json({"checked_at": int(time.time()), **report}) + b"\n")
    return bound


def reissue_candidate(run_dir: Path, manifest: dict) -> tuple[Path, str, str] | None:
    receipt = run_dir / "reissue.json"
    if not receipt.exists() and not receipt.is_symlink():
        return None
    if receipt.is_symlink() or not receipt.is_file() or run_dir.resolve(strict=True) != run_dir.absolute():
        raise RuntimeError("unsafe VM reissue directory")
    raw = read_replaceable_bytes(receipt)
    claim = json.loads(raw)
    if (not isinstance(claim, dict) or set(claim) != {"schema", "release_id", "previous_release_id", "gate_sha256", "candidate_image_id"}
            or type(claim["schema"]) is not int or claim["schema"] != 1 or manifest.get("schema") != 2
            or raw != canonical_json(claim) + b"\n" or not manifest.get("online_migration", {}).get("steps")
            or manifest.get("deployment_mode") != "blue-green" or int(manifest["profile"]) < 297):
        raise RuntimeError("invalid VM reissue contract")
    previous = claim["previous_release_id"]
    prefix = f'{manifest["profile"]}-{manifest["commit_sha"][:12]}-'
    if (claim["release_id"] != run_dir.name or run_dir.name != manifest["release_id"] or previous == run_dir.name
            or not all(isinstance(value, str) and re.fullmatch(re.escape(prefix) + r"[0-9]+-[0-9a-f]{8}", value)
                       for value in (previous, run_dir.name))):
        raise RuntimeError("invalid VM reissue identity")
    original = run_dir.parent / previous
    bundle = original / "gate"
    successor = original / "successor.json"
    archive = bundle / "candidate.tar.gz"
    if (not bundle.is_dir() or bundle.resolve(strict=True) != bundle.absolute()
            or any(path.is_symlink() or not path.is_file() for path in (successor, bundle / "gate.json", bundle / "gate.sig", archive))
            or read_replaceable_bytes(successor) != raw):
        raise RuntimeError("invalid VM reissue receipts")
    gate_path = bundle / "gate.json"
    signed = read_replaceable_bytes(gate_path)
    gate = verify_gate(bundle, TRUSTED_KEY, manifest["profile"], allow_expired=True, accepted_schemas=frozenset({2}))
    prior, proof = gate["manifest"], gate["evidence"]
    if (hashlib.sha256(signed).hexdigest() != claim["gate_sha256"] or read_replaceable_bytes(gate_path) != signed
            or json.loads(signed) != gate or prior["release_id"] != previous
            or prior["expires_at"] > min(int(time.time()), manifest["created_at"])
            or any(prior[key] != manifest[key] for key in ("profile", "commit_sha", "deployment_mode", "production_current_image_id",
                    "online_migration", "catalog_sha256", "checksum_policy_sha256", "runner_sha256", "release_asset_sha256"))
            or proof["candidate_image_id"] != claim["candidate_image_id"]):
        raise RuntimeError("VM reissue signed baseline mismatch")
    return archive, proof["candidate_image_id"], proof["candidate_archive_sha256"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    manifest_path = Path(args.manifest)
    production_snapshot_path = manifest_path.with_name("production-snapshot.json")
    pre_gate_descriptor_path = manifest_path.with_name("pre-gate-input.json")
    output = Path(args.output)
    manifest = json.loads(read_replaceable_text(manifest_path))
    validate_manifest_profile_contract(manifest, get_profile(str(manifest.get("profile", ""))))
    billing_baseline.check_manifest(manifest)
    billing_baseline.pinned_report(manifest_path.parent, manifest)
    space_cleaner_checksum(manifest)
    bluegreen = int(manifest["profile"]) >= 297 and manifest.get("deployment_mode") == "blue-green"
    if bluegreen and (manifest.get("recovery_gate") or {}).get("mode") not in {"specialized", "full"}:
        raise RuntimeError("blue-green requires old-image recovery input before VM validation")
    reuse = reissue_candidate(manifest_path.parent, manifest)
    runner = SSHRunner()
    install_vm_validator(runner)
    manifest = _ensure_build_dependencies(runner, manifest, manifest_path)
    manifest_raw = read_replaceable_bytes(manifest_path)
    if json.loads(manifest_raw.decode("utf-8")) != manifest:
        raise RuntimeError("validated VM manifest changed before upload")
    runner.run(
        "local_vm",
        "install -d -m 700 /opt/sub2api-deploy/release-input && input_metadata=$(stat -c '%u:%a' /opt/sub2api-deploy/release-input) && input_uid=$(id -u) && test \"$input_metadata\" = \"$input_uid:700\" && printf 'input_root_ready=true\\n'",
        {"input_root_ready"},
    )
    remote_root = runner.create_temp_dir("local_vm", "/opt/sub2api-deploy/release-input", "validation")
    remote_manifest = f"{remote_root}/manifest.json"
    remote_snapshot = f"{remote_root}/production-snapshot.json"
    remote_pre_gate_descriptor = f"{remote_root}/pre-gate-input.json"
    remote_cleaner = f"{remote_root}/vm-space-clean.sh"
    remote_output = f"/opt/sub2api-deploy/release-gates/{manifest['release_id']}/output"
    runner.upload("local_vm", manifest_raw, remote_manifest, 0o400)
    if manifest.get("schema") == 2:
        if not production_snapshot_path.is_file() or production_snapshot_path.is_symlink():
            raise RuntimeError("Gate v2 immutable production snapshot is missing")
        runner.upload("local_vm", production_snapshot_path.read_bytes(), remote_snapshot, 0o400)
        recovery_mode = (manifest.get("recovery_gate") or {}).get("mode")
        if recovery_mode not in {"fast", "specialized", "full"}:
            raise RuntimeError("Gate v2 recovery classification is missing or invalid")
        if recovery_mode in {"specialized", "full"}:
            if not pre_gate_descriptor_path.is_file() or pre_gate_descriptor_path.is_symlink():
                raise RuntimeError("recovery Gate pre-Gate restore descriptor is missing")
            runner.upload_file("local_vm", pre_gate_descriptor_path, remote_pre_gate_descriptor, 0o400)
        else:
            runner.upload("local_vm", b"{}\n", remote_pre_gate_descriptor, 0o400)
    else:
        runner.upload("local_vm", b"{}\n", remote_snapshot, 0o400)
        runner.upload("local_vm", b"{}\n", remote_pre_gate_descriptor, 0o400)
    runner.upload_file("local_vm", SPACE_CLEANER, remote_cleaner, 0o700)
    cleanup_remote_root = True
    try:
        cleaner_checksum = space_cleaner_checksum(manifest)
        runner.run(
            "local_vm",
            f"set -Eeuo pipefail; cleaner_sha=$(sha256sum {shlex.quote(remote_cleaner)} | awk '{{print $1}}') && test \"$cleaner_sha\" = {shlex.quote(cleaner_checksum)} && printf 'space_cleaner_verified=true\\n'",
            {"space_cleaner_verified"},
        )
        space_report = ensure_vm_space(runner, remote_cleaner, manifest)
        if reuse:
            runner.upload_file("local_vm", reuse[0], f"{remote_root}/reissue.tar.gz", 0o400)
        # From this point onward a transport error cannot prove whether the
        # remote launcher ran. Preserve the input until repeated polls prove
        # that no handshake exists, and never launch a second worker.
        cleanup_remote_root = False
        runner.run(
            "local_vm",
            _validator_assets_script(manifest),
            {"validator_assets_verified"},
            timeout=120,
        )
        launch_error: BaseException | None = None
        try:
            start_result = runner.run(
                "local_vm",
                _remote_vm_worker_script(
                    remote_root=remote_root,
                    remote_manifest=remote_manifest,
                    remote_snapshot=remote_snapshot,
                    remote_pre_gate_descriptor=remote_pre_gate_descriptor,
                    remote_output=remote_output,
                    remote_space_cleaner=remote_cleaner,
                    prebuild_cleanup_applied=space_report["cleanup_applied"] == "true",
                    validator="/usr/local/libexec/sub2api-vm-validate",
                    release_id=str(manifest["release_id"]),
                    reuse_image=reuse[1] if reuse else "",
                    reuse_sha=reuse[2] if reuse else "",
                ),
                {"worker_started", "launcher_pid", "raw_log_ready"},
                timeout=120,
            )
            if (
                start_result.values["worker_started"] != "true"
                or start_result.values["raw_log_ready"] != "true"
                or not start_result.values["launcher_pid"].isdigit()
            ):
                launch_error = RuntimeError("detached VM validator failed its startup contract")
        except (OSError, RuntimeError, TimeoutError) as error:
            launch_error = error
        try:
            worker = _wait_for_vm_worker(
                runner,
                remote_root=remote_root,
                remote_output=remote_output,
                release_id=str(manifest["release_id"]),
                timeout_seconds=14400 if bluegreen else 7200,
            )
        except VMWorkerNotStartedError as error:
            cleanup_remote_root = True
            if launch_error is not None:
                raise VMWorkerNotStartedError(str(error)) from launch_error
            raise
        cleanup_remote_root = True
        _persist_vm_build_failure(worker, manifest, manifest_path.parent)
        _validate_completed_vm_worker(worker)
        download_dir = f"{remote_root}/download"
        runner.run(
            "local_vm",
            f"install -d -m 700 {download_dir} && for name in gate.json gate.sig candidate.tar.gz SHA256SUMS; do ln {remote_output}/$name {download_dir}/$name; done && printf 'download_ready=true\\n'",
            {"download_ready"},
        )
        output.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in ("gate.json", "gate.sig", "candidate.tar.gz", "SHA256SUMS"):
            runner.download_file("local_vm", f"{download_dir}/{name}", output / name)
    finally:
        if cleanup_remote_root:
            runner.run("local_vm", f"rm -rf {remote_root} && printf 'input_removed=true\\n'", {"input_removed"})
    gate = verify_gate(output, TRUSTED_KEY, manifest["profile"], accepted_schemas=frozenset({2}))
    if (billing_baseline.FIELD in manifest or billing_baseline.FIELD in gate["manifest"]) and gate["manifest"] != manifest:
        raise RuntimeError("VM changed billing database baseline manifest")
    if reuse and (gate["manifest"] != manifest or gate["evidence"]["candidate_image_id"] != reuse[1]
                  or gate["evidence"]["candidate_archive_sha256"] != reuse[2]):
        raise RuntimeError("VM reissue changed signed candidate")


if __name__ == "__main__":
    main()

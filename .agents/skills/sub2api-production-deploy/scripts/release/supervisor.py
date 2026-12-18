from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import time
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import billing_baseline
from .atomic import atomic_write, canonical_json, read_replaceable_bytes
from .doctor import ReleaseDoctor
from .gate import verify_gate
from .manifest import create_manifest, runner_checksum, sha256_file, validate_commit, validate_image_id, write_manifest_once
from .paths import ENTRYPOINT, MAINTENANCE_ROOT, RUN_ROOT, SCRIPTS_ROOT, TRUSTED_VM_PUBLIC_KEY, WORKSPACE
from .process import popen_detached_worker, process_identity
from .profiles import get_profile, get_release_profile
from .recovery_bundle import stage_recovery_bundle, recovery_command, RECOVERY_RESULT_FIELDS, bundle_from_manifest
from .recovery_gate import assert_release_allowed
from .release_report import publish_report
from .ssh import SSH_TRANSPORT_ERRORS, RemoteCommandFailed, SSHRunner, UnexpectedRemoteStderr
from .state import RunLock, RunState, TERMINAL_STATES
from .vm_lifecycle import VMLease, lifecycle_view
from .worker_errors import failure_details, preserve_secondary
from .terminal_receipt import publish_terminal_receipt, require_terminal_receipt, terminal_receipt_status


LOGGING_ROOT = SCRIPTS_ROOT / "logging"
if str(LOGGING_ROOT) not in sys.path:
    sys.path.insert(0, str(LOGGING_ROOT))

from release_logging import EventContext, JSONLEventLogger, LogQuery, query_events  # noqa: E402


DEPLOY_ROOT = SCRIPTS_ROOT
RELEASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,127}$")
MAX_JSON_BYTES = 2 * 1024 * 1024
STATUS_FIELDS = (
    "release_id", "profile", "commit", "deployment_mode", "runner_status", "runner_alive", "runner_exit",
    "vm_stage", "vm_status", "production_stage", "production_status",
    "candidate_image_id", "running_image_id", "image_ids_match", "claim_final_state", "updated_at",
    "vm_power_status", "vm_started_by_release", "vm_cleanup_status",
    "finalization_status", "runner_terminal_receipt", "before_claim_status",
)
DANGEROUS_STAGES = {
    "release_state_captured", "downtime_exposure_requires_reconciliation", "downtime_draining", "downtime_stopped", "downtime_command_failed",
    "production_preflight", "pre_switch_streaming_verified", "freeze", "freeze_verified",
    "migration_preflight", "backup", "backup_verified", "nginx_ingress_apply", "nginx_ingress_applied",
    "migration_and_switch",
    "candidate_internal_verified", "candidate_started", "candidate_healthy",
    "candidate_network_verified", "candidate_port_verified", "candidate_probe_started", "candidate_http_verified", "candidate_headers_verified", "active_health_verified",
    "prompt_audit_verified",
    "switch_failure_reason",
    "public_route_verification", "nginx_reloaded", "split_route_verified",
    "old_slot_draining", "old_slot_drained", "downtime_finalizing", "downtime_finalized",
    "production_verified", "production_verified_after_reconciliation",
}


def _run_dir(identifier: str) -> Path:
    if not RELEASE_ID.fullmatch(identifier):
        raise ValueError("invalid release ID")
    root = RUN_ROOT.resolve()
    path = RUN_ROOT / identifier
    if path.is_symlink() or path.resolve(strict=False).parent != root:
        raise RuntimeError("release directory is unsafe")
    return path


def _json_snapshot(path: Path, required: bool = False) -> tuple[dict[str, Any] | None, bytes]:
    root = RUN_ROOT.resolve()
    resolved = path.resolve(strict=False)
    if resolved != root and root not in resolved.parents:
        raise RuntimeError(f"unsafe state path: {path.name}")
    current = path
    unsafe_link = False
    while current != RUN_ROOT and current != current.parent:
        if current.is_symlink():
            unsafe_link = True
            break
        current = current.parent
    if unsafe_link:
        raise RuntimeError(f"unsafe state file: {path.name}")
    if not path.exists():
        if required:
            raise RuntimeError(f"missing state file: {path.name}")
        return None, b""
    if not path.is_file() or path.stat().st_size > MAX_JSON_BYTES:
        raise RuntimeError(f"invalid state file: {path.name}")
    try:
        raw = read_replaceable_bytes(path, max_bytes=MAX_JSON_BYTES)
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise RuntimeError(f"malformed state file: {path.name}") from error
    except ValueError as error:
        raise RuntimeError(f"invalid state file: {path.name}") from error
    if not isinstance(value, dict):
        raise RuntimeError(f"invalid state document: {path.name}")
    return value, raw


def _read_json(path: Path, required: bool = False) -> dict[str, Any] | None:
    return _json_snapshot(path, required=required)[0]


def _write_json(path: Path, value: dict[str, Any]) -> None:
    atomic_write(path, canonical_json(value) + b"\n", 0o600)


def _process_token(pid: int) -> str | None:
    return process_identity(pid)


def _runner_alive(runner: dict[str, Any] | None) -> bool:
    if not runner or runner.get("status") not in {"starting", "waiting_for_lock", "running"}:
        return False
    pid = runner.get("pid")
    token = runner.get("process_token")
    return isinstance(pid, int) and isinstance(token, str) and _process_token(pid) == token


def _runner_exit_proven(runner: dict[str, Any] | None) -> bool:
    if not runner:
        return False
    pid = runner.get("pid")
    token = runner.get("process_token")
    if type(pid) is not int or not isinstance(token, str) or not token:
        return False
    return _process_token(pid) != token


def _deployment_mode(run_dir: Path, fallback: str = "blue-green") -> str:
    for name in ("runner.json", "manifest.json"):
        document = _read_json(run_dir / name) or {}
        value = document.get("deployment_mode") or document.get("mode")
        if value in {"blue-green", "downtime"}:
            return str(value)
    return fallback if fallback in {"blue-green", "downtime"} else "blue-green"


def _event_logger(run_dir: Path, mode: str | None = None) -> JSONLEventLogger:
    identifier = run_dir.name
    return JSONLEventLogger(
        run_dir / "logs" / "events.jsonl",
        EventContext(identifier, mode or _deployment_mode(run_dir), "local"),
    )


def _open_raw_log(path: Path):
    """Open a local runner stream in the protected logs directory."""

    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink() or path.is_symlink():
        raise RuntimeError("raw runner log path is unsafe")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    if os.fstat(descriptor).st_nlink != 1:
        os.close(descriptor)
        raise RuntimeError("raw runner log must have one hard link")
    if os.name != "nt" and hasattr(os, "fchmod"):
        os.fchmod(descriptor, 0o600)
        os.chmod(parent, 0o700)
    return os.fdopen(descriptor, "ab", buffering=0)


def _update_runner(run_dir: Path, **changes: Any) -> dict[str, Any]:
    path = run_dir / "runner.json"
    value = _read_json(path, required=True)
    assert value is not None
    value.update(changes)
    value["updated_at"] = int(time.time())
    _write_json(path, value)
    return value


def _release_expired_claim(previous: Path, handoff: dict[str, Any]) -> None:
    script = f'''set -Eeuo pipefail
previous={shlex.quote(previous.name)}
successor={shlex.quote(handoff['release_id'])}
digest={handoff['gate_sha256']}
signature={sha256_file(previous / 'gate' / 'gate.sig')}
trusted={sha256_file(TRUSTED_VM_PUBLIC_KEY)}
''' + r'''
exec 8>/run/lock/sub2api-production-release.lock
flock -n 8
exec 9>/run/lock/sub2api-backup-global.lock
flock -n 9
export RELEASE_DIR=/opt/sub2api/releases/$previous
[[ $(realpath -e "$RELEASE_DIR") == "$RELEASE_DIR" && ! -e $RELEASE_DIR/.consumed && ! -e $RELEASE_DIR/.recovered ]]
claim=/opt/sub2api/releases/.active-release
archived=$RELEASE_DIR/.expired
[[ ! -L $claim && ! -L $archived ]]
if [[ -d $archived ]]; then
  [[ ! -e $claim ]]
  claim=$archived
fi
trust=/opt/sub2api-release-trust/vm-gate-ed25519.pub
[[ -d $claim && ! -L $claim/gate.json && ! -L $claim/gate.sig && ! -L $trust ]]
printf '%s  %s\n' "$digest" "$claim/gate.json" "$signature" "$claim/gate.sig" "$trusted" "$trust" | sha256sum --status -c -
openssl pkeyutl -verify -pubin -inkey "$trust" -rawin -in "$claim/gate.json" -sigfile "$claim/gate.sig" >/dev/null
jq -e --arg previous "$previous" --argjson now "$(date +%s)" '.manifest | .release_id == $previous and .expires_at <= $now' "$claim/gate.json" >/dev/null
if [[ $claim != "$archived" ]]; then
  [[ -d $claim/assets && ! -L $claim/assets && -f $claim/assets/context.sh ]]
  for path in "$claim"/assets/*; do
    [[ -f $path && ! -L $path ]]
    name=${path##*/}
    case "$name" in
      mask-backup-units.sh|restore-backup-units.sh) source_path=maintenance/181/$name ;;
      backfill-activity-reward-costs.sh) source_path=release/$name ;;
      *) source_path=maintenance/release/$name ;;
    esac
    expected=$(jq -er --arg key ".agents/skills/sub2api-production-deploy/scripts/$source_path" '.manifest.release_asset_sha256[$key]' "$claim/gate.json")
    [[ $(sha256sum "$path" | awk '{print $1}') == "$expected" ]]
  done
  source "$claim/assets/context.sh"
  bg_release_expired "$successor" "$digest"
fi
[[ -f $archived/successor && ! -L $archived/successor && $(stat -c '%u:%a:%h' "$archived/successor") == 0:444:1 ]]
count=$(sed -n '4p' "$archived/successor")
[[ $count =~ ^[1-9][0-9]{0,8}$ ]]
printf '%s\n' "$previous" "$successor" "$digest" "$count" | cmp -s - "$archived/successor"
printf 'expired_claim_released=true\n'
'''
    result = SSHRunner(require_environment=True).run("racknerd", script, {"expired_claim_released"}, timeout=300)
    if result.values.get("expired_claim_released") != "true":
        raise RuntimeError("expired blue-green claim release is unconfirmed")


@contextmanager
def _blue_green_owner(run_dir: Path, manifest: dict, runner: dict, purpose: str):
    from . import vm_lifecycle as lifecycle

    path = run_dir / 'vm-lifecycle.json'
    if manifest.get('vm_lifecycle_mode') == 'unmanaged':
        if manifest.get('launch_mode') not in ('worker', 'foreground') or os.path.lexists(path):
            raise RuntimeError('unmanaged release conflicts with VM lease evidence')
        with lifecycle.vm_guard():
            yield lambda: None
        return
    settings = lifecycle.load_settings()
    if not settings or manifest.get('vm_lifecycle_mode') != 'managed' or manifest.get('launch_mode') != 'worker':
        raise RuntimeError('original managed VM settings missing')
    shared = lifecycle._shared_dir(settings)
    if shared.is_symlink():
        raise RuntimeError('invalid shared VM directory')
    with lifecycle.shared_lock(settings, shared):
        lease, raw = lifecycle._state_snapshot(path)
        owner, prior = lifecycle._state_snapshot(shared / 'owner.json')
        if (lease.get('release_id') != run_dir.name or lease.get('schema') != 1 or lease.get('vm_identity') != settings.identity
                or lease.get('source_commit') != manifest['commit_sha'] or lease.get('pid') != runner.get('pid')
                or lease.get('process_token') != runner.get('process_token') or not _runner_exit_proven(runner)
                or not re.fullmatch('[a-f0-9]{32}', lease.get('lease_token', '')) or not lease.get('vm_boot_id')
                or type(lease.get('initially_running')) is not bool or lease.get('vm_started_by_release') is not (not lease['initially_running'])):
            raise RuntimeError('original blue-green VM owner is unproven')
        if purpose == 'finalize-released':
            expected = ('running', 'preserved') if lease['initially_running'] else ('stopped', 'verified')
            if (owner != lease or lease.get('lease_status') != 'released' or
                    (lease.get('vm_power_status'), lease.get('vm_cleanup_status')) != expected or
                    not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', lease['vm_boot_id'])):
                raise RuntimeError('released VM owner is unproven')
            probe = lifecycle.VMLease(run_dir, run_dir.name)

            def verify_released():
                if (probe.settings != settings or lifecycle.load_settings() != settings or lifecycle._state_snapshot(path)[1] != raw or
                        lifecycle._state_snapshot(shared / 'owner.json')[1] != prior or not _runner_exit_proven(runner)
                        or _read_json(run_dir / 'manifest.json', required=True) != manifest
                        or _read_json(run_dir / 'runner.json', required=True) != runner):
                    raise RuntimeError('released VM owner changed')
                if lease['initially_running']:
                    lifecycle._preserve_running_probe(probe, lease['vm_boot_id'])
                else:
                    probe._assert_powered_off()
                if lifecycle._state_snapshot(path)[1] != raw or lifecycle._state_snapshot(shared / 'owner.json')[1] != prior:
                    raise RuntimeError('released VM owner changed during probe')

            verify_released()
            yield verify_released
            return
        released = {**lease, 'lease_status': 'released', 'vm_cleanup_status': 'preserved', 'blue_green_handoff': purpose}
        if (owner not in (lease, released) or lease.get('vm_power_status') != 'running' or
                (lease.get('lease_status'), lease.get('vm_cleanup_status')) not in (('active', 'pending'), ('retained', 'retained_failure'))):
            raise RuntimeError('shared blue-green owner changed')
        probe = lifecycle.VMLease(run_dir, run_dir.name)
        if probe.settings != settings:
            raise RuntimeError('VM configuration changed')
        lifecycle._preserve_running_probe(probe, lease['vm_boot_id'])

        def complete():
            lifecycle._preserve_running_probe(probe, lease['vm_boot_id'])
            if (lifecycle._state_snapshot(path)[1] != raw or lifecycle._state_snapshot(shared / 'owner.json')[1] != prior
                    or not _runner_exit_proven(runner) or _read_json(run_dir / 'manifest.json', required=True) != manifest
                    or _read_json(run_dir / 'runner.json', required=True) != runner):
                raise RuntimeError('VM owner or original evidence changed during handoff')
            if owner == lease:
                atomic_write(shared / 'owner.json', canonical_json(released) + b'\n')

        yield complete


def _reissue_blue_green(previous_id: str, identifier: str, profile: str, commit: str) -> Path:
    pattern = re.compile(rf"{re.escape(profile)}-{commit[:12]}-[0-9]+-[0-9a-f]{{8}}")
    if not pattern.fullmatch(previous_id) or int(profile) < 297:
        raise RuntimeError("expired release ID differs from target")
    previous = _run_dir(previous_id)
    runner = _read_json(previous / "runner.json", required=True) or {}
    manifest = _read_json(previous / "manifest.json", required=True) or {}
    state = _read_json(previous / "release-state.json", required=True) or {}
    vm = _read_json(previous / "state.json", required=True) or {}
    result = _read_json(previous / "gate" / "production-result.json", required=True) or {}
    stages = {event["stage"] for event in result["history"]}
    if (not _runner_exit_proven(runner) or runner.get("status") not in {"failed", "running", "blocked_reconciliation"}
            or runner.get("runner_sha256") != runner_checksum() or runner.get("commit") != commit or runner.get("profile") != profile
            or any(source.get("release_id") != previous_id for source in (runner, manifest, state, vm, result))
            or any(source.get("deployment_mode") != "blue-green" for source in (runner, manifest, result))
            or manifest.get("commit_sha") != commit or not manifest.get("online_migration", {}).get("steps")
            or vm.get("stage") != "vm_validate" or vm.get("status") != "verified" or state.get("stage") != "production_release"
            or any(source.get("status") not in {"running", "failed", "blocked_reconciliation"} for source in (state, result))
            or not {"backup_verified", "blue_green_backup_verified", "nginx_ingress_applied", "migration_and_switch"} <= stages
            or stages & {"candidate_started", "candidate_healthy", "blue_green_consume_ready", "production_verified"}
            or any(os.path.lexists(previous / name) for name in ("before-claim-resume", "runner-terminal-receipt.json", "finalization-result.json", "reissue.json"))):
        raise RuntimeError("expired blue-green release ownership or migration stage is unproven")
    document = verify_gate(previous / "gate", TRUSTED_VM_PUBLIC_KEY, profile, allow_expired=True, accepted_schemas=frozenset({2}))
    if document["manifest"] != manifest or manifest["expires_at"] > int(time.time()):
        raise RuntimeError("reissue requires the original expired Gate")
    receipt = previous / "successor.json"
    saved, raw = _json_snapshot(receipt)
    if saved is not None:
        identifier = saved["release_id"]
    if not pattern.fullmatch(identifier) or identifier == previous_id:
        raise RuntimeError("invalid blue-green successor ID")
    handoff = {"schema": 1, "previous_release_id": previous_id, "release_id": identifier,
               "gate_sha256": sha256_file(previous / "gate" / "gate.json"),
               "candidate_image_id": validate_image_id(document["evidence"]["candidate_image_id"])}
    encoded = canonical_json(handoff) + b"\n"
    run_dir = _run_dir(identifier)
    if saved is not None and raw != encoded:
        raise RuntimeError("expired release successor receipt changed")
    if run_dir.exists():
        raise RuntimeError(f"successor already exists, inspect release {identifier}")
    if saved is None:
        atomic_write(receipt, encoded, 0o400)
    with _blue_green_owner(previous, manifest, runner, hashlib.sha256(encoded).hexdigest()) as complete:
        _release_expired_claim(previous, handoff)
        if read_replaceable_bytes(receipt) != encoded or sha256_file(previous / 'gate/gate.json') != handoff['gate_sha256']:
            raise RuntimeError('successor handoff changed during claim release')
        complete()
    run_dir.mkdir(mode=0o700)
    atomic_write(run_dir / "reissue.json", encoded, 0o400)
    return run_dir


def start(args: argparse.Namespace, *, announce: bool = True) -> str:
    from .cli import release_id, resolve_deployment_mode

    baseline = billing_baseline.selected_report(args)
    expected = getattr(args, billing_baseline.FIELD, None)
    if expected is not None and (baseline is None or hashlib.sha256(baseline).hexdigest() != expected):
        raise RuntimeError("billing database baseline changed during launch")
    commit = validate_commit(args.commit)
    profile = get_profile(args.profile)
    identifier = release_id(args.profile, commit)
    deployment_mode = resolve_deployment_mode(args, interactive=True)
    if getattr(args, 'reissue_from', None) is not None:
        if deployment_mode != 'blue-green' or args.command != 'deploy-blue-green':
            raise RuntimeError('Gate reissue requires explicit deploy-blue-green')
        with RunLock(RUN_ROOT / '.release.lock'):
            ReleaseDoctor(args.profile, commit).run(('local',))
            run_dir = _reissue_blue_green(args.reissue_from, identifier, args.profile, commit)
            identifier = run_dir.name
    else:
        run_dir = _run_dir(identifier)
        run_dir.mkdir(parents=True, mode=0o700)
    manifest = create_manifest(commit, profile, identifier, deployment_mode)
    if int(args.profile) >= 297:
        from .vm_lifecycle import load_settings
        manifest.update(launch_mode='worker', vm_lifecycle_mode='managed' if load_settings() else 'unmanaged')
    if baseline is not None:
        billing_baseline.stage_report(run_dir, manifest, baseline)
    write_manifest_once(run_dir / "manifest.json", manifest)
    RunState.create(run_dir / "state.json", identifier)
    now = int(time.time())
    runner = {
        "schema": 1, "release_id": identifier, "profile": args.profile, "commit": commit,
        "pid": None, "process_token": None, "status": "starting", "exit_code": None,
        "started_at": now, "updated_at": now, "stdout": "logs/runner.stdout.log",
        "stderr": "logs/runner.stderr.log", "runner_sha256": runner_checksum(),
        "deployment_mode": deployment_mode,
        "terminal_receipt_schema": 1,
    }
    if baseline is not None:
        runner[billing_baseline.FIELD] = billing_baseline.selection(manifest)
    _write_json(run_dir / "runner.json", runner)
    logger = _event_logger(run_dir, deployment_mode)
    logger.emit(
        stage="runner", script="release.supervisor", event="runner_starting",
        message="Detached release worker is starting", details={"profile": args.profile, "commit": commit},
    )
    command = [
        sys.executable, str(ENTRYPOINT), "_deploy-worker",
        "--profile", args.profile, "--commit", commit, "--release-id", identifier, "--mode", deployment_mode,
        "--recovery-gate-mode", getattr(args, "recovery_gate_mode", "auto"),
    ]
    if getattr(args, "full_recovery_evidence", None):
        from .recovery_evidence import load_signed_evidence
        evidence = load_signed_evidence(Path(args.full_recovery_evidence).absolute())
        evidence_path = run_dir / "full-recovery-evidence.json"
        atomic_write(evidence_path, canonical_json(evidence), 0o400)
        command.extend(["--full-recovery-evidence", str(evidence_path)])
    try:
        with _open_raw_log(run_dir / "logs" / "runner.stdout.log") as stdout, _open_raw_log(run_dir / "logs" / "runner.stderr.log") as stderr:
            process = popen_detached_worker(command, cwd=DEPLOY_ROOT, stdout=stdout, stderr=stderr)
    except BaseException as error:
        _update_runner(run_dir, status="failed", exit_code=1, finished_at=int(time.time()))
        publish_report(run_dir, error=error)
        logger.emit(
            stage="runner", script="release.supervisor", event="runner_start_failed",
            message="Detached release worker failed to start", level="error", exit_code=1,
            details={"error_type": type(error).__name__},
        )
        raise
    token = None
    for _ in range(20):
        token = _process_token(process.pid)
        if token:
            break
        time.sleep(0.05)
    _update_runner(run_dir, pid=process.pid, process_token=token)
    logger.emit(
        stage="runner", script="release.supervisor", event="runner_spawned",
        message="Detached release worker was spawned", details={"pid": process.pid, "process_token_present": bool(token)},
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        current = _read_json(run_dir / "runner.json", required=True)
        assert current is not None
        if current.get("status") in {"waiting_for_lock", "running"}:
            logger.emit(stage="runner", script="release.supervisor", event="startup_handshake_verified", message="Release worker startup handshake verified")
            if announce:
                print(f"release_id={identifier} runner=started")
            return identifier
        if current.get("status") in {"failed", "verified", "recovered", "blocked_reconciliation"}:
            logger.emit(
                stage="runner", script="release.supervisor", event="startup_handshake_failed",
                message="Release worker exited during startup handshake", level="error", exit_code=current.get("exit_code"),
                details={"runner_status": current.get("status")},
            )
            raise RuntimeError(f"release worker exited during startup: {current.get('status')}")
        time.sleep(0.1)
    logger.emit(
        stage="runner", script="release.supervisor", event="startup_handshake_timeout",
        message="Release worker startup handshake timed out", level="error", exit_code=1,
    )
    raise RuntimeError(f"release worker did not complete startup handshake; inspect release_id={identifier}")


def worker(args: argparse.Namespace) -> None:
    from .cli import deploy, preflight_recovery
    from .doctor import ReleaseDoctor

    run_dir = _run_dir(args.release_id)
    manifest = _read_json(run_dir / "manifest.json", required=True)
    if manifest is None or manifest.get("release_id") != args.release_id or manifest.get("profile") != args.profile or manifest.get("commit_sha") != args.commit or manifest.get("deployment_mode") != args.deployment_mode:
        raise RuntimeError("worker identity does not match immutable manifest")
    deployment_mode = _deployment_mode(run_dir)
    logger = _event_logger(run_dir, deployment_mode)
    os.environ["SUB2API_RELEASE_ID"] = args.release_id
    os.environ["SUB2API_DEPLOYMENT_MODE"] = deployment_mode
    os.environ["SUB2API_EVENT_LOG"] = str(run_dir / "logs" / "events.jsonl")
    for _ in range(100):
        runner = _read_json(run_dir / "runner.json", required=True)
        if runner and runner.get("pid") == os.getpid() and runner.get("process_token"):
            break
        time.sleep(0.05)
    else:
        logger.emit(
            stage="runner", script="release.supervisor", event="launcher_handshake_failed",
            message="Worker launcher handshake is incomplete", level="error", exit_code=1,
        )
        raise RuntimeError("worker launcher handshake is incomplete")
    exit_code = 1
    terminal = "failed"
    primary_error = None
    try:
        _update_runner(run_dir, status="waiting_for_lock", terminal_receipt_schema=1)
        logger.emit(stage="runner", script="release.supervisor", event="lock_wait_started", message="Release worker is waiting for the release lock")
        with RunLock(RUN_ROOT / ".release.lock"):
            _update_runner(run_dir, status="running")
            billing_baseline.check_selection(manifest, runner.get(billing_baseline.FIELD))
            billing_baseline.pinned_report(run_dir, manifest)
            logger.emit(stage="runner", script="release.supervisor", event="lock_acquired", message="Release worker acquired the release lock")
            local_doctor = None
            if manifest.get("schema") == 2:
                local_doctor = ReleaseDoctor(args.profile, args.commit)
                local_doctor.run(("local",))
                preflight_recovery(args, local_doctor, manifest, run_dir)
            vm = VMLease(run_dir, args.release_id, process_token=runner["process_token"], commit=args.commit)
            if int(args.profile) >= 297 and (manifest.get('launch_mode') != 'worker' or
                    manifest.get('vm_lifecycle_mode') != ('managed' if vm.enabled else 'unmanaged')):
                raise RuntimeError('worker VM lifecycle mode differs from manifest')
            with vm as lease:
                if lease.enabled:
                    if local_doctor is None:
                        local_doctor = ReleaseDoctor(args.profile, args.commit)
                        local_doctor.run(("local",))
                    lease.ensure_ready()
                deploy(
                    argparse.Namespace(
                        profile=args.profile, commit=args.commit, release_id=args.release_id,
                        deployment_mode=deployment_mode,
                        recovery_gate_mode=getattr(args, "recovery_gate_mode", "auto"),
                        full_recovery_evidence=getattr(args, "full_recovery_evidence", None),
                        recovery_evidence_sha256=getattr(args, "recovery_evidence_sha256", None),
                        billing_database_baseline_sha256=runner.get(billing_baseline.FIELD),
                    ),
                    acquire_lock=False, local_doctor=local_doctor,
                )
                if lease.enabled or int(args.profile) >= 297:
                    _verified_evidence_view(args.release_id)
                    logger.emit(stage="postdoctor", script="release.supervisor", event="stage_started", message="Post-release checks started")
                    post_runner = lease.ssh or SSHRunner(require_environment=True)
                    if deployment_mode == 'downtime' and int(args.profile) >= 297:
                        from .doctor import ensure_version_watchdog
                        ensure_version_watchdog(post_runner, args.profile, deployment_mode)
                    ReleaseDoctor(args.profile, args.commit, runner=post_runner).run()
                    logger.emit(stage="postdoctor", script="release.supervisor", event="stage_finished", message="Post-release checks verified", exit_code=0)
                if lease.enabled:
                    logger.emit(stage="vm_shutdown", script="release.supervisor", event="stage_started", message="Owned VM cleanup started")
                    lease.complete()
                    logger.emit(stage="vm_shutdown", script="release.supervisor", event="stage_finished", message="Owned VM cleanup verified", exit_code=0)
        exit_code = 0
        terminal = "verified"
    except BaseException as error:
        primary_error = error
        try:
            release_state = _read_json(run_dir / "release-state.json") or {}
            production = _read_json(run_dir / "gate" / "production-result.json") or {}
            candidate = production.get("status") or release_state.get("status")
            if candidate in {"recovered", "blocked_reconciliation"}:
                terminal = str(candidate)
        except BaseException as secondary:
            preserve_secondary(error, secondary, "read_failure_state")
        try:
            logger.emit(
                stage="runner", script="release.supervisor", event="worker_failed",
                message="Release worker failed", level="error", exit_code=1,
                details={**failure_details(error), "terminal_status": terminal},
            )
        except BaseException as secondary:
            preserve_secondary(error, secondary, "log_worker_failure")
        raise
    finally:
        try:
            terminal_runner = _update_runner(run_dir, status=terminal, exit_code=exit_code, finished_at=int(time.time()))
        except BaseException as secondary:
            if primary_error is None:
                primary_error = secondary
                details = {**failure_details(secondary), "operation": "terminal_runner_commit"}
            else:
                details = preserve_secondary(primary_error, secondary, "terminal_runner_commit")
            try:
                logger.emit(
                    stage="runner", script="release.supervisor", event="worker_terminal_commit_failed",
                    message="Release worker terminal state commit failed", level="error", exit_code=1,
                    details=details,
                )
            except BaseException as log_error:
                preserve_secondary(primary_error, log_error, "log_terminal_commit_failure")
            publish_report(run_dir, error=primary_error, failed_stage="terminal_receipt")
            if primary_error is secondary:
                raise
        else:
            try:
                logger.emit(
                    stage="runner", script="release.supervisor", event="worker_finished",
                    message="Release worker reached a terminal state",
                    level="info" if exit_code == 0 else "error", exit_code=exit_code,
                    details={"terminal_status": terminal},
                )
                sys.stdout.flush()
                sys.stderr.flush()
                publish_terminal_receipt(run_dir, terminal_runner, canonical_json(terminal_runner) + b"\n")
            except BaseException as secondary:
                publish_report(run_dir, error=primary_error or secondary, failed_stage="terminal_receipt")
                if primary_error is None:
                    raise
                preserve_secondary(primary_error, secondary, "log_worker_finished")
            else:
                publish_report(run_dir, verify=verified_result_view, error=primary_error)


def status_view(identifier: str) -> dict[str, Any]:
    run_dir = _run_dir(identifier)
    if not run_dir.is_dir():
        raise RuntimeError("release does not exist")
    manifest = _read_json(run_dir / "manifest.json", required=True) or {}
    runner, runner_raw = _json_snapshot(run_dir / "runner.json")
    runner = runner or {}
    vm = _read_json(run_dir / "state.json") or {}
    release_state = _read_json(run_dir / "release-state.json") or {}
    production = _read_json(run_dir / "gate" / "production-result.json") or {}
    gate = _read_json(run_dir / "gate" / "gate.json") or {}
    evidence = gate.get("evidence") if isinstance(gate.get("evidence"), dict) else {}
    history = production.get("history") if isinstance(production.get("history"), list) else []
    last_evidence = history[-1].get("evidence", {}) if history and isinstance(history[-1], dict) else {}
    if not isinstance(last_evidence, dict):
        last_evidence = {}
    candidate = evidence.get("candidate_image_id")
    try:
        validate_image_id(candidate)
    except (TypeError, ValueError):
        candidate = None
    running = last_evidence.get("running_image_id")
    try:
        validate_image_id(running)
    except (TypeError, ValueError):
        running = None
    claim = "unknown"
    if last_evidence.get("gate_consumed") == "true" and production.get("status") == "verified":
        claim = "consumed"
    elif production.get("status") == "recovered" or production.get("stage") in {"recovered", "recovered_after_interruption"}:
        claim = "recovered"
    elif any(isinstance(item, dict) and item.get("stage") == "stage_assets_verified" for item in history):
        claim = "claimed_or_unproven"
    updated = max(
        (int(path.stat().st_mtime) for path in (run_dir / "runner.json", run_dir / "state.json", run_dir / "release-state.json", run_dir / "gate" / "production-result.json") if path.exists()),
        default=int(run_dir.stat().st_mtime),
    )
    value = {
        "release_id": identifier, "profile": manifest.get("profile"), "commit": manifest.get("commit_sha"),
        "deployment_mode": manifest.get("deployment_mode"),
        "runner_status": runner.get("status", "unknown"), "runner_alive": _runner_alive(runner),
        "runner_exit": runner.get("exit_code"), "vm_stage": vm.get("stage", "not_started"),
        "vm_status": vm.get("status", "not_started"), "production_stage": production.get("stage", release_state.get("stage", "not_started")),
        "production_status": production.get("status", release_state.get("status", "not_started")),
        "candidate_image_id": candidate, "running_image_id": running,
        "image_ids_match": bool(candidate and running and candidate == running), "claim_final_state": claim, "updated_at": updated,
        **lifecycle_view(run_dir),
        "finalization_status": "not_started",
        "runner_terminal_receipt": terminal_receipt_status(run_dir, runner, runner_raw),
    }
    if value["runner_terminal_receipt"] not in {"legacy_schema_1", "not_required", "verified"}:
        pending = (
            value["runner_terminal_receipt"] == "terminal_receipt_missing"
            and type(runner.get("pid")) is int and isinstance(runner.get("process_token"), str)
            and _process_token(runner["pid"]) == runner["process_token"]
        )
        value.update(runner_status="running" if pending else "blocked_reconciliation", runner_alive=pending, runner_exit=None if pending else 1)
    if (run_dir / "finalization-result.json").exists():
        from .finalization import finalized_result_view

        finalized = finalized_result_view(identifier, check_live=False)
        value.update(
            finalization_status=finalized["finalization_status"],
            vm_power_status=finalized["vm_power_status"], vm_cleanup_status=finalized["vm_cleanup_status"],
        )
    value["before_claim_status"] = "not_started"
    if any(os.path.lexists(run_dir / name) for name in ("before-claim-resume", "before-claim-preserve")):
        from .before_claim import terminal_view

        try:
            terminal = terminal_view(run_dir)
        except (RuntimeError, ValueError, OSError, TypeError, KeyError, IndexError):
            value.update(before_claim_status="blocked_reconciliation", claim_final_state="unknown")
        else:
            value.update(before_claim_status=terminal["status"], claim_final_state=terminal["claim_final_state"],
                         vm_cleanup_status="preserved", vm_power_status="running")
            if terminal["status"] == "verified":
                value.update(production_status="verified", production_stage="production_verified",
                             running_image_id=terminal["running_image_id"], image_ids_match=True)
            elif terminal["status"] == "recovered":
                value.update(production_status="recovered", production_stage="recovered_after_interruption")
    return {field: value[field] for field in STATUS_FIELDS}


def print_status(identifier: str) -> None:
    print(canonical_json(status_view(identifier)).decode("ascii"))


def _candidate_build_preserve_checks(identifier: str, manifest_sha256: str) -> str:
    """Read-only proof for a failed build, before any restored probe is created.

    The detached worker's temporary input may already have been removed after
    its terminal reply. The validator's immutable manifest and failure files
    remain in the Gate directory and bind that reply to the failed release.
    """
    return f'''gate_root=/opt/sub2api-deploy/release-gates/{identifier}
test -d "$gate_root"
test ! -L "$gate_root"
required_capture_1=$(realpath -e -- "$gate_root") || exit $?
test "$required_capture_1" = "$gate_root"
required_capture_2=$(stat -c '%U:%G:%a' "$gate_root") || exit $?
test "$required_capture_2" = root:root:700
test -d "$gate_root/output"
test ! -L "$gate_root/output"
required_capture_3=$(stat -c '%U:%G:%a' "$gate_root/output") || exit $?
test "$required_capture_3" = root:root:700
check_file() {{
  local path=$1 mode=$2
  test -f "$path"
  test ! -L "$path"
  required_capture_4=$(stat -c '%U:%G:%a:%h' "$path") || exit $?
  test "$required_capture_4" = "root:root:$mode:1"
}}
check_file "$gate_root/manifest.json" 400
required_capture_5=$(sha256sum "$gate_root/manifest.json" | awk '{{print $1}}') || exit $?
test "$required_capture_5" = {shlex.quote(manifest_sha256)}
check_file "$gate_root/stage" 600
check_file "$gate_root/failure-category" 400
check_file "$gate_root/failure-line" 400
check_file "$gate_root/failure-detail" 400
required_capture_6=$(cat "$gate_root/stage") || exit $?
test "$required_capture_6" = candidate_build
required_capture_7=$(cat "$gate_root/failure-category") || exit $?
test "$required_capture_7" = vm_v2_candidate_build
failure_line=$(cat "$gate_root/failure-line")
[[ $failure_line =~ ^[1-9][0-9]*$ ]]
failure_detail=$(cat "$gate_root/failure-detail")
[[ $failure_detail =~ ^status=([1-9][0-9]{{0,2}})\\ stage=candidate_build$ ]]
failure_status=${{BASH_REMATCH[1]}}
(( 10#$failure_status <= 255 ))
for absent in "$gate_root/output/gate.json" "$gate_root/output/gate.sig" "$gate_root/output/candidate.tar.gz" "$gate_root/output/SHA256SUMS" "$gate_root/candidate.tar.gz" "$gate_root/probe-data" "$gate_root/probe-redis-data" "$gate_root/production-recovery" "$gate_root/plan-before.json"; do
  test ! -e "$absent"
  test ! -L "$absent"
done
test -d "$gate_root/logs"
test ! -L "$gate_root/logs"
required_capture_8=$(stat -c '%U:%G:%a' "$gate_root/logs") || exit $?
test "$required_capture_8" = root:root:700
check_file "$gate_root/logs/vm-validate.raw.log" 600
check_file "$gate_root/validator.stderr" 600
test -d "$raw_root"
test ! -L "$raw_root"
required_capture_9=$(realpath -e -- "$raw_root") || exit $?
test "$required_capture_9" = "$raw_root"
required_capture_10=$(stat -c '%U:%G:%a' "$raw_root") || exit $?
test "$required_capture_10" = root:root:700
check_file "$raw_root/vm-validate.raw.log" 600
required_capture_11=$(sha256sum "$raw_root/vm-validate.raw.log" | awk '{{print $1}}') || exit $?
required_capture_12=$(sha256sum "$gate_root/logs/vm-validate.raw.log" | awk '{{print $1}}') || exit $?
test "$required_capture_11" = "$required_capture_12"
unset -f check_file
'''


def _build_dependency_preserve_checks(identifier: str, manifest_sha256: str) -> str:
    """Accept only validator proof failure before any candidate build attempt.

    Reuse the candidate failure's immutable evidence, raw-log, no-restored-probe
    and no-signed-Gate checks without broadening that historical contract.
    The stage is written before proof validation and candidate_build is written
    before the build helper can create build.log; both must remain unattempted.
    """
    checks = _candidate_build_preserve_checks(identifier, manifest_sha256)
    checks = checks.replace("= candidate_build\n", "= build_dependencies\n")
    checks = checks.replace("= vm_v2_candidate_build\n", "= vm_v2_build_dependencies\n")
    checks = checks.replace("stage=candidate_build$", "stage=build_dependencies$")
    return checks + '''for absent in "$gate_root/build.log" "$gate_root/candidate-identity" "$gate_root/candidate-version.log" "$gate_root/candidate-help.log"; do
  test ! -e "$absent"
  test ! -L "$absent"
done
'''


def reconcile_vm_preserve(args: argparse.Namespace, *, audit_fixture=None, audit_only: bool = False) -> dict[str, Any]:
    """Release an explicitly audited failure lease without changing VM power.

    The default excludes started validators. The candidate-build mode accepts
    only their terminal pre-restore failure evidence. The build-dependencies
    mode accepts validator proof failure before candidate work starts. The
    separately audited migration-preflight incident requires an exited, cleaned
    isolated probe. No mode accepts a completed Gate, a production claim or a
    VM it started.
    """
    from . import vm_lifecycle as lifecycle

    failed_stage = getattr(args, "failed_stage", "pre-validator")
    if failed_stage not in {"pre-validator", "candidate-build", "build-dependencies", "migration-preflight"}:
        raise RuntimeError("vm_preserve_invalid_failed_stage")
    if (
        type(audit_only) is not bool
        or (audit_fixture is not None) != audit_only
        or (audit_only and (failed_stage != "candidate-build" or not callable(audit_fixture)))
    ):
        raise RuntimeError("vm_preserve_invalid_audit_mode")
    identifier = args.release_id
    run_dir = _run_dir(identifier)
    settings = lifecycle.load_settings()
    if settings is None:
        raise RuntimeError("vm_preserve_requires_managed_vm")
    shared = lifecycle._shared_dir(settings)
    if shared.is_symlink() or not shared.is_dir():
        raise RuntimeError("vm_preserve_unsafe_owner")
    with RunLock(RUN_ROOT / ".release.lock"), lifecycle.shared_lock(settings, shared):
        manifest, manifest_raw = _json_snapshot(run_dir / "manifest.json", required=True)
        runner, runner_raw = _json_snapshot(run_dir / "runner.json", required=True)
        state, state_raw = _json_snapshot(run_dir / "state.json", required=True)
        manifest, runner, state = manifest or {}, runner or {}, state or {}
        manifest_sha256 = hashlib.sha256(manifest_raw).hexdigest()
        lease, lease_raw = lifecycle._state_snapshot(run_dir / "vm-lifecycle.json")
        owner, owner_raw = lifecycle._state_snapshot(shared / "owner.json")
        snapshot_fields = ("production_current_image_id", "production_snapshot_sha256")
        snapshot_presence = tuple(field in manifest for field in snapshot_fields)
        pre_snapshot_init_failure = (
            failed_stage == "pre-validator"
            and state.get("stage") == "init"
            and state.get("status") == "not_started"
            and state.get("history") == []
            and snapshot_presence == (False, False)
        )
        if failed_stage == "pre-validator":
            if snapshot_presence == (True, True):
                validate_image_id(manifest.get("production_current_image_id"))
                snapshot_digest = manifest.get("production_snapshot_sha256")
                if not isinstance(snapshot_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_digest):
                    raise RuntimeError("vm_preserve_production_snapshot_unproven")
            elif snapshot_presence != (False, False) or not pre_snapshot_init_failure:
                raise RuntimeError("vm_preserve_production_snapshot_unproven")
        else:
            validate_image_id(manifest.get("production_current_image_id"))
        track_local_evidence = failed_stage != "pre-validator" or pre_snapshot_init_failure
        local_evidence_bytes = dict(zip((
            run_dir / "manifest.json", run_dir / "runner.json", run_dir / "state.json",
            run_dir / "vm-lifecycle.json", shared / "owner.json",
        ), (manifest_raw, runner_raw, state_raw, lease_raw, owner_raw))) if track_local_evidence else {}
        commit = manifest.get("commit_sha")
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise RuntimeError("vm_preserve_identity_mismatch")
        if (
            manifest.get("schema") != 2 or manifest.get("release_id") != identifier
            or runner.get("schema") != 1 or runner.get("release_id") != identifier
            or runner.get("commit") != commit or runner.get("profile") != manifest.get("profile")
            or runner.get("status") != "failed" or type(runner.get("exit_code")) is not int or runner["exit_code"] == 0
            or state.get("schema") != 1 or state.get("release_id") != identifier
            or not (
                (state.get("status") == "failed" and state.get("stage") == "vm_validate")
                or pre_snapshot_init_failure
            )
            or type(runner.get("pid")) is not int or not isinstance(runner.get("process_token"), str)
            or _process_token(runner["pid"]) == runner["process_token"]
        ):
            raise RuntimeError("vm_preserve_failed_runner_unproven")
        history = state.get("history")
        if not isinstance(history, list) or any(not isinstance(item, dict) or item.get("stage") in DANGEROUS_STAGES for item in history):
            raise RuntimeError("vm_preserve_production_state_present")
        for path in (run_dir / "gate", run_dir / "release-state.json"):
            if path.exists() or path.is_symlink():
                raise RuntimeError("vm_preserve_production_state_present")
        identity = ("schema", "vm_identity", "release_id", "source_commit", "pid", "process_token", "lease_token", "initially_running", "vm_started_by_release", "vm_boot_id")
        if (
            not owner or any(owner.get(key) != lease.get(key) for key in identity)
            or lease.get("schema") != 1 or lease.get("release_id") != identifier
            or lease.get("source_commit") != commit or lease.get("vm_identity") != settings.identity
            or lease.get("pid") != runner["pid"] or lease.get("process_token") != runner["process_token"]
            or not isinstance(lease.get("lease_token"), str) or not lease["lease_token"]
            or lease.get("initially_running") is not True or lease.get("vm_started_by_release") is not False
            or not isinstance(lease.get("vm_boot_id"), str) or not re.fullmatch(r"[0-9a-f-]{36}", lease["vm_boot_id"])
            or owner.get("lease_status") != "retained"
        ):
            raise RuntimeError("vm_preserve_owner_unproven")
        vm = lifecycle.VMLease(run_dir, identifier)
        if not vm._running():
            raise RuntimeError("vm_preserve_power_unproven")
        # Remote checks are read-only. Locks prevent compliant consumers from
        # starting work while these facts are being inspected.
        ssh = SSHRunner()
        gate_checks = f'''test ! -e /opt/sub2api-deploy/release-gates/{identifier}
test ! -L /opt/sub2api-deploy/release-gates/{identifier}
'''
        raw_checks = '''test ! -e "$raw_root/vm-validate.raw.log"
test ! -L "$raw_root/vm-validate.raw.log"
'''
        if failed_stage == "candidate-build":
            gate_checks = ""
            raw_checks = _candidate_build_preserve_checks(identifier, manifest_sha256)
        elif failed_stage == "build-dependencies":
            gate_checks = ""
            raw_checks = _build_dependency_preserve_checks(identifier, manifest_sha256)
        elif failed_stage == "migration-preflight":
            from .vm_preflight_preserve import migration_preflight_checks
            gate_checks = ""
            raw_checks = migration_preflight_checks(identifier, manifest_sha256, manifest)
        vm_script = f'''set -Eeuo pipefail
{gate_checks}raw_root=/opt/sub2api-deploy/release-logs/{identifier}
if [[ -e "$raw_root" || -L "$raw_root" ]]; then
  test -d "$raw_root"
  test ! -L "$raw_root"
  required_value=$(stat -c '%U:%G:%a' "$raw_root")
  test "$required_value" = root:root:700
fi
unit_lock=/usr/local/libexec/.sub2api-release-unit.lock
test -f "$unit_lock"
test ! -L "$unit_lock"
required_value=$(stat -c '%U:%G:%a:%h' "$unit_lock")
test "$required_value" = root:root:600:1
exec 8<>"$unit_lock"
required_value=$(stat -Lc '%U:%G:%a:%h' /proc/self/fd/8)
test "$required_value" = root:root:600:1
flock -n 8
test -f /opt/sub2api-deploy/release-gates/release.lock
test ! -L /opt/sub2api-deploy/release-gates/release.lock
exec 9<>/opt/sub2api-deploy/release-gates/release.lock
flock -n 9
{raw_checks}required_value=$(cat /proc/sys/kernel/random/boot_id)
test "$required_value" = {shlex.quote(lease['vm_boot_id'])}
required_value=$(ps -eo args= | awk '/vm-space-clean.sh|sub2api-vm-validate|run-validator.sh|docker (build|buildx)|buildctl|release-input\\/[^ ]+\\/bootstrap|[.]sub2api-release-unit[.][^ ]*\\/sub2api-sign-(gate|dr-evidence)/ && ! /awk/ {{n++}} END {{print n+0}}')
test "$required_value" = 0
required_value=$(docker inspect -f '{{{{.State.Health.Status}}}}' sub2api-dev)
test "$required_value" = healthy
printf 'vm_preserve_preflight=verified\\n'
'''
        production_script = f'''set -Eeuo pipefail
test -f /run/lock/sub2api-production-release.lock
test ! -L /run/lock/sub2api-production-release.lock
exec 9<>/run/lock/sub2api-production-release.lock
flock -n 9
test ! -e /opt/sub2api/releases/{identifier}
test ! -L /opt/sub2api/releases/{identifier}
test ! -e /opt/sub2api/releases/.active-release
test ! -L /opt/sub2api/releases/.active-release
systemctl is-active --quiet nginx
systemctl is-enabled --quiet sub2api-backup.timer
printf 'production_not_started=verified\\n'
'''
        def preflight() -> None:
            if not vm._running():
                raise RuntimeError("vm_preserve_power_unproven")
            if ssh.run("local_vm", vm_script, {"vm_preserve_preflight"}, timeout=60).values != {"vm_preserve_preflight": "verified"}:
                raise RuntimeError("vm_preserve_remote_vm_unproven")
            if ssh.run("racknerd", production_script, {"production_not_started"}, timeout=60).values != {"production_not_started": "verified"}:
                raise RuntimeError("vm_preserve_remote_production_unproven")
            production = ReleaseDoctor(str(manifest["profile"]), commit).run(("racknerd",), require_ingress_policy=False)
            if production.get("racknerd_ready") != "true" or (
                not pre_snapshot_init_failure
                and production.get("production_current_image_id") != manifest["production_current_image_id"]
            ):
                raise RuntimeError("vm_preserve_production_identity_unproven")
            if not vm._running() or lifecycle._read_state(shared / "owner.json") != owner:
                raise RuntimeError("vm_preserve_owner_changed")
            if _process_token(runner["pid"]) == runner["process_token"]:
                raise RuntimeError("vm_preserve_failed_runner_unproven")
            for path in (run_dir / "gate", run_dir / "release-state.json"):
                if path.exists() or path.is_symlink():
                    raise RuntimeError("vm_preserve_production_state_present")
            if track_local_evidence and (
                hashlib.sha256(read_replaceable_bytes(run_dir / "manifest.json", max_bytes=MAX_JSON_BYTES)).hexdigest() != manifest_sha256
                or any(read_replaceable_bytes(path, max_bytes=MAX_JSON_BYTES) != original for path, original in local_evidence_bytes.items())
                or _read_json(run_dir / "manifest.json", required=True) != manifest
                or _read_json(run_dir / "runner.json", required=True) != runner
                or _read_json(run_dir / "state.json", required=True) != state
                or lifecycle._read_state(run_dir / "vm-lifecycle.json") != lease
            ):
                raise RuntimeError("vm_preserve_local_evidence_changed")

        preflight()
        if audit_only:
            result = audit_fixture(ssh, identifier)
            if result != {"vm_preserve_candidate_integration": "pass", "checks": "97", "failure_phase": "none", "fixture_failure_line": "0", "cleanup": "pass"}:
                raise RuntimeError("vm_preserve_audit_fixture_unproven")
            preflight()
            evidence = {"schema": 1, "release_id": identifier, "commit": commit, "status": "audited", "production_not_started": True,
                        "failed_stage": "candidate-build", "manifest_sha256": manifest_sha256}
            print(canonical_json(evidence).decode("ascii"))
            return evidence
        evidence = {"schema": 1, "release_id": identifier, "commit": commit, "status": "preserved", "production_not_started": True, "reconciled_at": int(time.time())}
        if failed_stage != "pre-validator":
            # Recheck immutable local and remote facts before committing the
            # lease release; original failure records remain unchanged.
            if failed_stage == "migration-preflight":
                preflight()
            evidence.update({"failed_stage": failed_stage, "manifest_sha256": manifest_sha256})
        _write_json(run_dir / "vm-preserve-result.json", evidence)
        # Shared ownership is the last commit marker. A failed earlier write
        # leaves the retained owner in place and can be inspected again.
        updated = {**lease, "lease_status": "released", "vm_power_status": "running", "vm_cleanup_status": "preserved", "updated_at": int(time.time())}
        atomic_write(run_dir / "vm-lifecycle.json", canonical_json(updated) + b"\n")
        atomic_write(shared / "owner.json", canonical_json(updated) + b"\n")
        message = f"Failed {failed_stage} lease reconciled; originally running VM preserved"
        _event_logger(run_dir).emit(stage="vm_preserve", script="release.supervisor", event="failed_lease_reconciled", message=message, exit_code=0)
    print(canonical_json(evidence).decode("ascii"))
    return evidence


def _vm_gate_failure_event(ssh: SSHRunner, release_id: str, deployment_mode: str) -> dict[str, Any] | None:
    root = f"/opt/sub2api-deploy/release-gates/{release_id}"
    script = f'''set -Eeuo pipefail
root={shlex.quote(root)}
read_one() {{
  local path=$1 default=$2
  if [[ -f $path && ! -L $path ]]; then tr -d '\r\n' <"$path"; else printf '%s' "$default"; fi
}}
raw_log="$root/logs/vm-validate.raw.log"
stderr_log="$root/validator.stderr"
printf 'gate_stage=%s\n' "$(read_one "$root/stage" absent)"
printf 'gate_failure_category=%s\n' "$(read_one "$root/failure-category" absent)"
printf 'gate_failure_line=%s\n' "$(read_one "$root/failure-line" 0)"
if [[ -f $raw_log && ! -L $raw_log ]]; then raw_log_status=ok; raw_log_bytes=$(stat -c '%s' "$raw_log"); else raw_log_status=absent; raw_log_bytes=0; fi
if [[ -f $stderr_log && ! -L $stderr_log ]]; then validator_stderr_bytes=$(stat -c '%s' "$stderr_log"); else validator_stderr_bytes=0; fi
printf 'raw_log_status=%s\nraw_log_bytes=%s\nvalidator_stderr_bytes=%s\n' "$raw_log_status" "$raw_log_bytes" "$validator_stderr_bytes"
'''
    values = ssh.run(
        "local_vm",
        script,
        {"gate_stage", "gate_failure_category", "gate_failure_line", "raw_log_status", "raw_log_bytes", "validator_stderr_bytes"},
    ).values
    stage = values["gate_stage"]
    category = values["gate_failure_category"]
    line = values["gate_failure_line"]
    if category == "absent":
        return None
    if not re.fullmatch(r"[a-z0-9_]+", stage) or not re.fullmatch(r"[a-z0-9_]+", category):
        raise RuntimeError("invalid VM Gate failure evidence")
    if not line.isdigit() or values["raw_log_status"] not in {"ok", "absent"}:
        raise RuntimeError("invalid VM Gate failure evidence")
    if not values["raw_log_bytes"].isdigit() or not values["validator_stderr_bytes"].isdigit():
        raise RuntimeError("invalid VM Gate failure evidence")
    command_id = hashlib.sha256(f"{release_id}|{stage}|{category}|{line}".encode()).hexdigest()[:16]
    return {
        "schema": 1,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "release_id": release_id,
        "deployment_mode": deployment_mode,
        "node": "vm",
        "stage": stage,
        "script": "vm-validate.sh",
        "command_id": command_id,
        "attempt": 1,
        "stream": "event",
        "level": "error",
        "event": "gate_failure_evidence",
        "message": "VM Gate failure evidence is available on the VM",
        "exit_code": 1,
        "details": {
            "failure_category": category,
            "failure_line": int(line),
            "raw_log_status": values["raw_log_status"],
            "raw_log_bytes": int(values["raw_log_bytes"]),
            "validator_stderr_bytes": int(values["validator_stderr_bytes"]),
        },
    }


def logs_view(args: argparse.Namespace) -> dict[str, Any]:
    run_dir = _run_dir(args.release_id)
    if not run_dir.is_dir():
        raise RuntimeError("release does not exist")
    manifest = _read_json(run_dir / "manifest.json", required=True) or {}
    deployment_mode = str(manifest.get("deployment_mode", "not_applicable"))
    requested = ("local", "vm", "racknerd", "dmit", "backup") if args.node == "all" else (args.node,)
    sources: list[tuple[Path, str]] = []
    failure_events: list[dict[str, Any]] = []
    external_issues: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="sub2api-release-logs-") as temporary:
        temporary_root = Path(temporary)
        local_path = run_dir / "logs" / "events.jsonl"
        if local_path.is_file():
            # The detached orchestrator records its own events and every
            # structured SSH event in this local JSONL. Query it once per
            # requested display node so VM failures remain visible even when
            # the node-local event file was never created.
            sources.extend((local_path, node) for node in requested)
        remote_nodes = [node for node in requested if node != "local"]
        if remote_nodes:
            try:
                ssh = SSHRunner()
            except BaseException as error:
                for node in remote_nodes:
                    external_issues.append({"node": node, "line": 0, "error": f"connection setup failed: {type(error).__name__}"})
            else:
                for node in remote_nodes:
                    try:
                        ssh_node = "local_vm" if node == "vm" else node
                        content = ssh.read_release_events(ssh_node, args.release_id)
                        local_copy = temporary_root / f"{node}.events.jsonl"
                        local_copy.write_bytes(content)
                        if os.name != "nt":
                            os.chmod(local_copy, 0o600)
                        sources.append((local_copy, node))
                    except BaseException as error:
                        external_issues.append({"node": node, "line": 0, "error": f"event log unavailable: {type(error).__name__}"})
                        if node == "vm":
                            try:
                                failure_event = _vm_gate_failure_event(ssh, args.release_id, deployment_mode)
                            except BaseException as evidence_error:
                                external_issues.append({"node": node, "line": 0, "error": f"failure evidence unavailable: {type(evidence_error).__name__}"})
                            else:
                                if failure_event is not None:
                                    failure_events.append(failure_event)

        events: list[dict[str, Any]] = list(failure_events)
        issue_documents = list(external_issues)
        for path, source_node in sources:
            result = query_events(
                [path],
                LogQuery(node=source_node, stage=args.stage, level=args.level, since=args.since, tail=None),
            )
            events.extend(result.events)
            issue_documents.extend(
                {"node": source_node, "line": issue.line, "error": issue.error}
                for issue in result.issues
            )
        unique_events: dict[tuple[Any, ...], dict[str, Any]] = {}
        for event in events:
            key = (
                event.get("timestamp"), event.get("command_id"), event.get("node"),
                event.get("stage"), event.get("script"), event.get("event"),
                event.get("attempt"), event.get("stream"),
            )
            unique_events[key] = event
        events = list(unique_events.values())
        events.sort(key=lambda item: (item["timestamp"], item["command_id"]))
        if args.tail is not None:
            if args.tail < 0:
                raise ValueError("tail must not be negative")
            events = events[-args.tail:] if args.tail else []
        status = "ok" if not issue_documents else "partial" if events else "unknown"
        return {
            "schema": 1,
            "release_id": args.release_id,
            "log_status": status,
            "filters": {
                "node": args.node,
                "stage": args.stage,
                "level": args.level,
                "tail": args.tail,
                "since_seconds": int(args.since.total_seconds()) if isinstance(args.since, timedelta) else None,
            },
            "events": events,
            "issues": issue_documents,
        }


def print_logs(args: argparse.Namespace) -> None:
    print(canonical_json(logs_view(args)).decode("ascii"))


def wait(args: argparse.Namespace) -> None:
    deadline = time.monotonic() + args.timeout if args.timeout > 0 else None
    while True:
        value = status_view(args.release_id)
        if not value["runner_alive"]:
            print(canonical_json(value).decode("ascii"))
            if (value["runner_status"] not in {"verified", "recovered"} and value.get("finalization_status") != "verified"
                    and value.get("before_claim_status") not in {"verified", "recovered"}):
                raise SystemExit(1)
            return
        if deadline is not None and time.monotonic() >= deadline:
            print(canonical_json({"release_id": args.release_id, "status": "still_running", "runner_alive": True}).decode("ascii"))
            return
        time.sleep(2)


def _history_evidence(production: dict[str, Any], *, pending: bool = False) -> dict[str, Any]:
    history = production.get("history")
    if not isinstance(history, list):
        raise RuntimeError("production history is missing")
    verified = False
    merged: dict[str, Any] = {}
    for event in history:
        if not isinstance(event, dict):
            continue
        evidence = event.get("evidence")
        if isinstance(evidence, dict):
            merged.update(evidence)
        if event.get("stage") in {"production_verified", "production_verified_after_reconciliation"}:
            verified = True
    if verified == pending:
        raise RuntimeError("production verification stage is missing")
    return merged


def _final_evidence(production: dict[str, Any]) -> dict[str, Any]:
    return _history_evidence(production)


def _pending_consumption(production: dict, manifest: dict) -> dict:
    from .production import frozen_backup_contract, online_backup_contract

    tail = production.get('stage')
    allowed = {'downtime_consume_ready': 'running', 'consumed_cleanup_requires_reconciliation': 'blocked_reconciliation',
               'gate_consumption_status_unknown': 'blocked_reconciliation'}
    history = production.get('history')
    if (int(manifest['profile']) < 297 or manifest.get('schema') != 2 or 'online_migration' in manifest
            or not frozen_backup_contract(manifest) or not online_backup_contract(manifest)
            or production.get('release_id') != manifest.get('release_id') or production.get('deployment_mode') != 'downtime'
            or tail not in allowed or production.get('status') != allowed[tail] or not isinstance(history, list)
            or any(not isinstance(event, dict) or type(event.get('at')) is not int for event in history)):
        raise RuntimeError('interrupted Gate consumption is unproven')
    stages = [event.get('stage') for event in history]
    suffix = ['post_switch_services_restored', 'downtime_consume_ready']
    if tail != suffix[-1]:
        suffix.append(tail)
    if (stages[-len(suffix):] != suffix or any(stages.count(key) != suffix.count(key) for key in allowed)
            or stages.count('post_switch_services_restored') != 1):
        raise RuntimeError('ambiguous Gate consumption history')
    if tail != 'downtime_consume_ready':
        expected = ({'gate_consumed': 'true'} if tail == 'consumed_cleanup_requires_reconciliation'
                    else {'route_rollback': 'deferred_reconciliation'})
        if history[-1].get('evidence') != expected:
            raise RuntimeError('interrupted Gate consumption evidence differs')
    ready = history[stages.index('downtime_consume_ready')].get('evidence')
    if not isinstance(ready, dict) or {'gate_consumed', 'plaintext_state_removed'} & ready.keys():
        raise RuntimeError('invalid pre-consumption evidence')
    return ready


def verified_result_view(identifier: str) -> dict[str, Any]:
    run_dir = _run_dir(identifier)
    if os.path.lexists(run_dir / "before-claim-resume"):
        from .before_claim import verified_resume

        return verified_resume(run_dir)
    runner, runner_raw = _json_snapshot(run_dir / "runner.json", required=True)
    runner = runner or {}
    if (run_dir / "finalization-result.json").exists():
        from .finalization import finalized_result_view

        return finalized_result_view(identifier)
    if _runner_alive(runner) or runner.get("status") != "verified" or runner.get("exit_code") != 0:
        raise RuntimeError("release runner is not successfully terminal")
    require_terminal_receipt(run_dir, runner, runner_raw)
    return _verified_evidence_view(identifier)


def _verified_evidence_view(identifier: str, *, allow_historical_runner: bool = False, resumed: bool = False,
                            consumed_reconciliation: bool = False) -> dict[str, Any]:
    run_dir = _run_dir(identifier)
    result_dir = run_dir / "before-claim-resume" if resumed else run_dir
    manifest = _read_json(run_dir / "manifest.json", required=True) or {}
    vm = _read_json(run_dir / "state.json", required=True) or {}
    release_state = _read_json(result_dir / "release-state.json", required=True) or {}
    production = _read_json(result_dir / "gate" / "production-result.json", required=True) or {}
    gate_options = {"allow_expired": True}
    if allow_historical_runner:
        gate_options["allow_historical_runner"] = True
    document = verify_gate(run_dir / "gate", TRUSTED_VM_PUBLIC_KEY, str(manifest.get("profile")), **gate_options)
    if document["manifest"] != manifest or manifest.get("release_id") != identifier:
        raise RuntimeError("manifest and signed Gate identity differ")
    if billing_baseline.FIELD in manifest:
        runner = _read_json(run_dir / "runner.json", required=True) or {}
        billing_baseline.check_selection(manifest, runner.get(billing_baseline.FIELD))
    if vm.get("stage") != "vm_validate" or vm.get("status") != "verified":
        raise RuntimeError("VM Gate state is not verified")
    if consumed_reconciliation and release_state.get('status') in ('running', 'blocked_reconciliation'):
        history = release_state.get("history", [])
        statuses = ['running']
        if release_state.get('status') == 'blocked_reconciliation':
            if (resumed or int(manifest['profile']) < 297 or manifest.get('vm_lifecycle_mode') not in ('managed', 'unmanaged')
                    or manifest.get('launch_mode') not in ('worker', 'foreground')):
                raise RuntimeError('unproven blocked orchestration mode')
            statuses.append('blocked_reconciliation')
        if (release_state.get("release_id") != identifier or release_state.get("schema") != 1
                or release_state.get('stage') != 'production_release' or len(history) != len(statuses)
                or any(type(event.get('at')) is not int or event != dict(stage='production_release', status=status, at=event['at'])
                       for event, status in zip(history, statuses))):
            raise RuntimeError("interrupted production orchestration state is unproven")
    elif release_state.get("stage") != "production_release" or release_state.get("status") != "verified":
        raise RuntimeError("production orchestration state is not verified")
    pending = consumed_reconciliation and not resumed and production.get('status') in ('running', 'blocked_reconciliation')
    if pending:
        if release_state.get('status') not in ('running', 'blocked_reconciliation') or vm.get('release_id') != identifier:
            raise RuntimeError('consumption conflicts with orchestration state')
        evidence = _pending_consumption(production, manifest)
        _history_evidence(production, pending=True)
    elif production.get("status") != "verified" or production.get("stage") not in {"production_verified", "production_verified_after_reconciliation"}:
        raise RuntimeError("production result is not verified")
    else:
        evidence = _final_evidence(production)
    from .production import frozen_backup_contract, online_backup_contract, promoted_receipt_sha

    if "online_migration" in manifest:
        verify_blue_green_history(production, identifier, manifest, document['evidence'])

    if frozen_backup_contract(manifest):
        history = production["history"]
        stages = [event.get("stage") for event in history if isinstance(event, dict)]
        required = ("freeze", "release_state_captured", "backup", "backup_verified", "migration_and_switch", "public_route_verification")
        online = online_backup_contract(manifest)
        if online:
            required = (*required[:4], 'downtime_draining', 'downtime_stopped', *required[4:])
        if [stage for stage in stages if stage in required] != list(required):
            raise RuntimeError("downtime recovery point ordering is unproven")
        receipts = {event['stage']: event.get('evidence', {}) for event in history if isinstance(event, dict) and event.get('stage') in required}
        if online:
            captured = receipts['release_state_captured']
            if ('writes_frozen' in captured or captured.get('pre_switch_image_id') != document['evidence']['production_current_image_id']
                    or any(captured.get(k) != 'true' for k in ('backup_units_masked', 'release_state_captured', 'traffic_preserved'))):
                raise RuntimeError('online release baseline evidence is missing')
            digest = promoted_receipt_sha(identifier, receipts['backup_verified'], receipts['downtime_stopped'])
            billing_baseline.verify_history(manifest, document["evidence"], history, digest)
        elif any(receipts[stage].get('writes_frozen') != 'true' for stage in ('release_state_captured', 'backup_verified')):
            raise RuntimeError("downtime write freeze evidence is missing")
    expected = {
        "direct_health": "pass", "direct_route_health": "pass", "direct_streaming": "not_checked",
        "dmit_route_health": "pass", "dmit_streaming": "not_checked",
        "canary_usage_recorded": "not_checked", "real_client_ip": "not_checked", "final_health": "pass",
        "dmit_final_health": "pass", "gate_consumed": "true", "plaintext_state_removed": "true",
        "backup_units_restored": "true", "nginx_ingress_policy": "pass",
    }
    if pending:
        del expected['gate_consumed'], expected['plaintext_state_removed']
    missing = [key for key, value in expected.items() if evidence.get(key) != value]
    candidate = document["evidence"]["candidate_image_id"]
    validate_image_id(candidate)
    running = evidence.get("running_image_id")
    if running != candidate:
        missing.append("running_image_id")
    if missing:
        raise RuntimeError(f"production evidence is incomplete: {','.join(sorted(set(missing)))}")
    if pending:
        return dict(release_id=identifier, status='awaiting_consumed_proof', candidate_image_id=candidate,
                    running_image_id=running, claim_final_state='unknown')
    return {"release_id": identifier, "status": "verified", "candidate_image_id": candidate, "running_image_id": running, "claim_final_state": "consumed"}


def verify_blue_green_history(production: dict, identifier: str, manifest: dict | None = None,
                              signed: dict | None = None) -> None:
    from .production import promoted_receipt_sha

    required = ["blue_green_baseline_verified", "backup_verified", "blue_green_backup_verified", "candidate_healthy",
                "blue_green_routed", "blue_green_observed", "blue_green_observation_verified", "old_slot_drained",
                "blue_green_promoted", "blue_green_final_verified"]
    entries = [event for event in production.get("history", []) if event.get("stage") in required]
    if [event["stage"] for event in entries] != required:
        raise RuntimeError("blue-green evidence sequence is incomplete")
    values = {event["stage"]: event.get("evidence", {}) for event in entries}
    if (not manifest or not signed or manifest.get('release_id') != identifier
            or manifest.get('deployment_mode') != 'blue-green' or production.get('release_id') != identifier
            or production.get('deployment_mode') != 'blue-green' or not all(isinstance(item, dict) for item in values.values())):
        raise RuntimeError('blue-green signed identity is missing')
    previous = signed.get('production_current_image_id', '')
    target = signed.get('candidate_image_id', '')
    baseline = values['blue_green_baseline_verified']
    candidate = values['candidate_healthy']
    final = values['old_slot_drained']
    if (not all(re.fullmatch(r'sha256:[a-f0-9]{64}', image) for image in (previous, target))
            or previous == target or manifest.get('production_current_image_id') != previous
            or baseline.get('running_image_id') != previous or not baseline.get('instance_id')
            or baseline['instance_id'] != baseline.get('active_instance') or baseline['instance_id'] == f'{identifier}-candidate'
            or not baseline.get('old_boot') or baseline['old_boot'] != candidate.get('old_boot')
            or not candidate.get('candidate_boot') or candidate['candidate_boot'] == candidate['old_boot']
            or candidate.get('candidate_container') != f'sub2api-candidate-{identifier}'
            or candidate.get('running_image_id') != target or final.get('running_image_id') != target
            or candidate.get('internal_health') != 'pass' or candidate.get('background_activation') != 'pending'
            or final.get('final_health') != 'pass' or final.get('compose_managed') != 'pass'):
        raise RuntimeError('blue-green runtime identity differs from signed images')
    digest = promoted_receipt_sha(identifier, values['backup_verified'])
    if values['blue_green_backup_verified'].get('promoted_receipt_sha256') != digest:
        raise RuntimeError('blue-green online backup receipt differs')
    pending = signed.get('migration_evidence', {}).get('pending')
    if (not isinstance(pending, list) or candidate.get('plan_sha256') != hashlib.sha256(canonical_json(pending)).hexdigest()
            or not re.fullmatch('[0-9a-f]{64}', manifest.get('catalog_sha256', ''))
            or candidate.get('catalog_sha256') != manifest['catalog_sha256']
            or not re.fullmatch('[0-9a-f]{64}', signed.get('production_snapshot_sha256', ''))
            or candidate.get('production_snapshot_sha256') != signed['production_snapshot_sha256']
            or manifest.get('production_snapshot_sha256') != signed['production_snapshot_sha256']):
        raise RuntimeError('blue-green migration receipt differs from signed plan')
    for stage in ("blue_green_baseline_verified", "blue_green_routed", "blue_green_observation_verified", "blue_green_promoted"):
        route = values[stage]
        if (route.get("direct") != "pass" or route.get("relay") != "pass"
                or route.get("background_ready") != ("true" if stage in ("blue_green_baseline_verified", "blue_green_promoted") else "false")
                or (stage != "blue_green_baseline_verified" and route.get("instance_id") != f"{identifier}-candidate")):
            raise RuntimeError("blue-green route identity is unconfirmed")
    observed = values["blue_green_observed"]
    proof = values['blue_green_final_verified']
    if (proof.get('version_verified') != 'pass' or proof.get('old_port') != final.get('old_port')
            or candidate.get('active_port') != final.get('old_port')
            or candidate.get('active_container') != final.get('old_container') or not final.get('old_container')
            or {candidate.get('candidate_port'), final.get('old_port')} != {'18080', '18081'}
            or any(receipt.get(key) != candidate.get(key) for receipt in (observed, proof) for key in ('candidate_boot', 'candidate_port'))
            or any(proof.get(key) != final.get(key) for key in ('drained_instance', 'drained_boot', 'drain_zero_samples', 'settlement_receipt_sha256'))):
        raise RuntimeError('blue-green promotion and drain receipts disagree')
    def sample_number(field: str) -> int:
        value = observed.get(field)
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,16}', value):
            raise RuntimeError('blue-green observation sample is missing')
        return int(value)

    previous_count = sample_number('baseline_requests')
    previous_errors = sample_number('baseline_errors')
    comparable = sample_number('baseline_uptime') >= 600 and previous_count > 0
    bad_windows = elapsed = 0
    for index in range(1, 5):
        count = sample_number(f'window_{index}_requests')
        errors = sample_number(f'window_{index}_errors')
        duration = sample_number(f'window_{index}_seconds')
        elapsed += duration
        if duration < 30 or errors > count or previous_errors > previous_count:
            raise RuntimeError('blue-green observation sample is inconsistent')
        bad = (comparable and count >= 50 and 100 * errors > 2 * count
               and 100 * errors * previous_count > count * (previous_count + 100 * previous_errors))
        bad_windows = bad_windows + 1 if bad else 0
        if bad_windows >= 2:
            raise RuntimeError('blue-green observation requires rollback')
    if (values["blue_green_backup_verified"].get("online_backup") != "pass" or
            values["candidate_healthy"].get("migration_verified") != "true" or
            observed.get("observation") != "pass" or observed.get("observation_windows") != "4" or
            sample_number("observation_seconds") < elapsed or final.get("drain_status") != "drained" or
            final.get('drained_instance') != baseline['instance_id'] or final.get('drained_boot') != baseline['old_boot'] or
            final.get('drain_zero_samples') != '3' or not re.fullmatch('[0-9a-f]{64}', final.get('settlement_receipt_sha256', '')) or
            final.get("drain_connections") != "0" or final.get("background_activation") != "pass"):
        raise RuntimeError("blue-green migration, observation or drain is unconfirmed")


def verify_result(args: argparse.Namespace) -> None:
    print(canonical_json(verified_result_view(args.release_id)).decode("ascii"))


RECOVERY_STAGES = {
    "recovered",
    "recovered_after_interruption",
    "recovered_after_coordinated_restore",
}


def _recovery_evidence(production: dict[str, Any]) -> dict[str, Any]:
    stage = production.get("stage")
    history = production.get("history")
    if stage not in RECOVERY_STAGES or not isinstance(history, list):
        raise RuntimeError("production recovery history is missing")
    merged: dict[str, Any] = {}
    final_stage_present = False
    for event in history:
        if not isinstance(event, dict) or event.get("stage") not in RECOVERY_STAGES:
            continue
        if event.get("stage") == stage:
            final_stage_present = True
        evidence = event.get("evidence")
        if isinstance(evidence, dict):
            merged.update(evidence)
    if not final_stage_present or not merged:
        raise RuntimeError("production recovery evidence is missing")
    return merged


RECOVERY_FINISH_RESULT = "recovery-finish-result.json"


def _recovery_finish_originals(run_dir: Path) -> dict[str, str]:
    originals = {}
    for name in (
        "manifest.json", "runner.json", "state.json", "release-state.json",
        "vm-lifecycle.json", "gate/gate.json", "gate/production-result.json",
    ):
        _, raw = _json_snapshot(run_dir / name, required=True)
        originals[name] = hashlib.sha256(raw).hexdigest()
    originals["gate/gate.sig"] = sha256_file(run_dir / "gate/gate.sig")
    return originals


def _assert_recovery_finish_source(identifier: str, runner: dict, state: dict, production: dict) -> None:
    if (
        any(record.get("release_id") != identifier for record in (runner, state, production))
        or runner.get("status") != "blocked_reconciliation"
        or type(runner.get("exit_code")) is not int or runner["exit_code"] == 0
        or not _runner_exit_proven(runner)
        or state.get("stage") != "production_release" or state.get("status") != "blocked_reconciliation"
        or production.get("status") != "blocked_reconciliation"
    ):
        raise RuntimeError("recovery finish requires the original blocked release and an exited worker")


def recovered_result_view(
    identifier: str, *, require_coordinated_archive_retirement: bool = False,
    _proposed_finish_result: dict | None = None,
) -> dict[str, Any]:
    from .production import frozen_backup_contract, verify_recovered_archive_script

    run_dir = _run_dir(identifier)
    if os.path.lexists(run_dir / "before-claim-resume"):
        from .before_claim import verified_recovery

        if require_coordinated_archive_retirement or _proposed_finish_result is not None:
            raise RuntimeError("before-claim recovery is not verified for this operation")
        return verified_recovery(run_dir)
    manifest = _read_json(run_dir / "manifest.json", required=True) or {}
    runner, runner_raw = _json_snapshot(run_dir / "runner.json", required=True)
    runner = runner or {}
    vm = _read_json(run_dir / "state.json", required=True) or {}
    release_state = _read_json(run_dir / "release-state.json", required=True) or {}
    production = _read_json(run_dir / "gate" / "production-result.json", required=True) or {}
    finish_result = _read_json(run_dir / RECOVERY_FINISH_RESULT)
    if _proposed_finish_result is not None:
        if finish_result is not None:
            raise RuntimeError("recovery finish result already exists")
        finish_result = _proposed_finish_result
    if finish_result is None:
        if _runner_alive(runner) or runner.get("status") != "recovered":
            raise RuntimeError("release runner is not terminal recovered")
        require_terminal_receipt(run_dir, runner, runner_raw)
    else:
        _assert_recovery_finish_source(identifier, runner, release_state, production)
    document = verify_gate(
        run_dir / "gate",
        TRUSTED_VM_PUBLIC_KEY,
        str(manifest.get("profile")),
        allow_expired=True,
        allow_historical_runner=True,
    )
    if document["manifest"] != manifest or manifest.get("release_id") != identifier:
        raise RuntimeError("manifest and signed Gate identity differ")
    if vm.get("release_id") != identifier or vm.get("stage") != "vm_validate" or vm.get("status") != "verified":
        raise RuntimeError("VM Gate state is not verified")
    if finish_result is None:
        if (
            release_state.get("release_id") != identifier
            or release_state.get("stage") != "production_release"
            or release_state.get("status") != "recovered"
        ):
            raise RuntimeError("production orchestration state is not recovered")
        if production.get("release_id") != identifier or production.get("status") != "recovered" or production.get("stage") not in RECOVERY_STAGES:
            raise RuntimeError("production result is not recovered")
        recovery_stage = production["stage"]
        evidence = _recovery_evidence(production)
    else:
        evidence = finish_result.get("evidence")
        if (
            set(finish_result) != {"schema", "release_id", "status", "original_sha256", "evidence"}
            or type(finish_result["schema"]) is not int or finish_result["schema"] != 1
            or finish_result["release_id"] != identifier or finish_result["status"] != "recovered"
            or finish_result["original_sha256"] != _recovery_finish_originals(run_dir)
            or not isinstance(evidence, dict) or set(evidence) != set(RECOVERY_RESULT_FIELDS)
            or not re.fullmatch(r"[0-9a-f]{64}", str(evidence.get("recovery_helper_bundle_sha256", "")))
            or evidence.get("restored_image_id") != document["evidence"].get("production_current_image_id")
        ):
            raise RuntimeError("independent recovery finish evidence is invalid")
        recovery_stage = "recovered_after_coordinated_restore"
    if require_coordinated_archive_retirement and recovery_stage != "recovered_after_coordinated_restore":
        raise RuntimeError("terminal coordinated recovery result is required for retired candidate archive")

    expected = {
        "release_claim_reconciled": "true",
        "plaintext_state_removed": "true",
    }
    if recovery_stage == "recovered_after_coordinated_restore":
        expected.update({
            "backup_units_restored": "true",
            "application_health": "pass",
        })
    missing = [key for key, value in expected.items() if evidence.get(key) != value]
    if (
        recovery_stage == "recovered_after_coordinated_restore"
        and evidence.get("coordinated_restore") not in {"verified", "already_restored"}
    ):
        missing.append("coordinated_restore")
    if missing:
        raise RuntimeError(f"recovery evidence is incomplete: {','.join(sorted(missing))}")

    candidate = document["evidence"]["candidate_image_id"]
    validate_image_id(candidate)
    restored = evidence.get("restored_image_id")
    if recovery_stage == "recovered_after_coordinated_restore":
        try:
            validate_image_id(restored)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("recovery evidence restored image is invalid") from exc
        if restored == candidate:
            raise RuntimeError("recovery evidence restored the candidate image")
    release_dir = f"/opt/sub2api/releases/{identifier}"
    candidate_name = f"sub2api-candidate-{identifier}"
    gate_sha256 = sha256_file(run_dir / "gate" / "gate.json")
    gate_signature_sha256 = sha256_file(run_dir / "gate" / "gate.sig")
    archive_check = verify_recovered_archive_script(
        identifier, document["evidence"]["candidate_archive_sha256"], gate_sha256, gate_signature_sha256,
        require_retirement=require_coordinated_archive_retirement,
    )
    script = f"""set -Eeuo pipefail
recovered={shlex.quote(release_dir + '/.recovered')}
test -d "$recovered"
test ! -L "$recovered"
for file in marker plaintext-cleaned release_id gate.json gate.sig CLAIM_SHA256SUMS; do
  test -f "$recovered/$file"
  test ! -L "$recovered/$file"
done
grep -Fxq {shlex.quote(f'release_id={identifier}')} "$recovered/release_id"
grep -Fxq {shlex.quote(f'release_id={identifier}')} "$recovered/marker"
test -s "$recovered/plaintext-cleaned"
recovered_gate_sha256=$(sha256sum "$recovered/gate.json" | awk '{{print $1}}')
test "$recovered_gate_sha256" = {shlex.quote(gate_sha256)}
recovered_gate_signature_sha256=$(sha256sum "$recovered/gate.sig" | awk '{{print $1}}')
test "$recovered_gate_signature_sha256" = {shlex.quote(gate_signature_sha256)}
required_capture_13=$(jq -er '.manifest.release_id' "$recovered/gate.json") || exit $?
test "$required_capture_13" = {shlex.quote(identifier)}
required_capture_14=$(jq -er '.evidence.candidate_image_id' "$recovered/gate.json") || exit $?
test "$required_capture_14" = {shlex.quote(candidate)}
{archive_check}
test ! -e /opt/sub2api/releases/.active-release
test ! -L /opt/sub2api/releases/.active-release
if docker inspect {shlex.quote(candidate_name)} >/dev/null 2>&1; then exit 1; fi
test -f /opt/sub2api/active-app
test ! -L /opt/sub2api/active-app
active_container=$(sed -n 's/^container=//p' /opt/sub2api/active-app)
active_slot_image_id=$(sed -n 's/^image_id=//p' /opt/sub2api/active-app)
active_port=$(sed -n 's/^port=//p' /opt/sub2api/active-app)
test -n "$active_container"
test -n "$active_slot_image_id"
test -n "$active_port"
required_capture_15=$(docker inspect -f '{{{{.State.Health.Status}}}}' "$active_container") || exit $?
test "$required_capture_15" = healthy
required_capture_running=$(docker inspect -f '{{{{.State.Running}}}}' "$active_container") || exit $?
test "$required_capture_running" = true
running_image_id=$(docker inspect -f '{{{{.Image}}}}' "$active_container")
test "$active_slot_image_id" = "$running_image_id"
test "$running_image_id" != {shlex.quote(candidate)}
required_capture_16=$(systemctl is-active nginx) || exit $?
test "$required_capture_16" = active
managed_upstream=${{NGINX_MANAGED_UPSTREAM:-/etc/nginx/conf.d/sub2api-release-upstream.conf}}
test -f "$managed_upstream"
test ! -L "$managed_upstream"
grep -Fq "server 127.0.0.1:$active_port;" "$managed_upstream"
backup_service_exit=0
backup_service_state=$(systemctl is-active sub2api-backup.service 2>/dev/null) || backup_service_exit=$?
test "$backup_service_state" = inactive
test "$backup_service_exit" = 3
required_capture_17=$(systemctl is-enabled sub2api-backup.timer) || exit $?
test "$required_capture_17" = enabled
required_capture_18=$(systemctl is-active sub2api-backup.timer) || exit $?
test "$required_capture_18" = active
printf 'plaintext_state_removed=true\n'
printf 'nginx_route_verified=true\nbackup_service_inactive=true\n'
printf 'recovery_marker_verified=true\nrelease_claim_reconciled=true\nactive_slot_verified=true\napplication_health=pass\nnginx_active=true\nbackup_timer_enabled=true\nbackup_timer_active=true\ncandidate_absent=true\nrunning_image_id=%s\n' "$running_image_id"
"""
    remote = SSHRunner().run(
        "racknerd",
        script,
        {
            "recovery_marker_verified",
            "release_claim_reconciled",
            "plaintext_state_removed",
            "active_slot_verified",
            "application_health",
            "nginx_active",
            "nginx_route_verified",
            "backup_service_inactive",
            "backup_timer_enabled",
            "backup_timer_active",
            "candidate_absent",
            "running_image_id",
        },
        timeout=300,
    ).values
    remote_expected = {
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
    remote_missing = [key for key, value in remote_expected.items() if remote.get(key) != value]
    running = remote.get("running_image_id")
    try:
        validate_image_id(running)
    except (TypeError, ValueError):
        remote_missing.append("running_image_id")
    if running == candidate or (frozen_backup_contract(manifest) and running != document["evidence"].get("production_current_image_id")):
        remote_missing.append("running_image_id")
    if isinstance(restored, str) and restored != running:
        remote_missing.append("restored_image_id")
    if remote_missing:
        raise RuntimeError(f"remote recovery evidence is incomplete: {','.join(sorted(set(remote_missing)))}")
    return {
        "release_id": identifier,
        "status": "recovered",
        "recovery_stage": recovery_stage,
        "candidate_image_id": candidate,
        "running_image_id": running,
        "claim_final_state": "recovered",
    }


def verify_recovery_result(args: argparse.Namespace) -> None:
    print(canonical_json(recovered_result_view(args.release_id)).decode("ascii"))


def finalize_recovery_vm(args: argparse.Namespace) -> None:
    from .vm_lifecycle import RetainedVMFinalization, verify_retained_finalization

    identifier = args.release_id
    run_dir = _run_dir(identifier)
    receipt_path = run_dir / RECOVERY_FINISH_RESULT
    with RunLock(RUN_ROOT / ".release.lock"):
        _, receipt_bytes = _json_snapshot(receipt_path, required=True)
        evidence_sha256 = hashlib.sha256(receipt_bytes).hexdigest()
        recovered = recovered_result_view(identifier)
        runner = _read_json(run_dir / "runner.json", required=True) or {}
        manifest = _read_json(run_dir / "manifest.json", required=True) or {}
        commit = validate_commit(manifest.get("commit_sha"))

        def verify_before_owner_release() -> None:
            if (
                recovered_result_view(identifier) != recovered
                or _json_snapshot(receipt_path, required=True)[1] != receipt_bytes
            ):
                raise RuntimeError("production recovery changed before VM owner release")

        with RetainedVMFinalization(
            run_dir, identifier, commit, runner, process_identity=process_identity,
            expected_runner_status="blocked_reconciliation",
            already_stopped=getattr(args, "already_stopped", False),
        ) as lease:
            lease.complete(
                evidence_sha256=evidence_sha256,
                before_owner_commit=verify_before_owner_release,
            )
            record = verify_retained_finalization(
                run_dir, identifier, commit, evidence_sha256=evidence_sha256,
                expected_runner_status="blocked_reconciliation",
            )
    print(canonical_json({
        "release_id": identifier, "vm_power_status": record["vm_power_status"],
        "vm_cleanup_status": record["vm_cleanup_status"], "lease_status": "released",
    }).decode("ascii"))


def _freeze_intent_only(production: dict) -> bool:
    history = production.get("history")
    if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
        return False
    stages = [item.get("stage") for item in history]
    allowed = {"stage_assets", "stage_assets_verified", "production_preflight_v2", "production_preflight_v2_verified",
               "pre_switch_public_health_preflight", "pre_switch_public_health_verified", "freeze", "recovery_started", "blocked_reconciliation"}
    if (any(not isinstance(stage, str) or stage not in allowed for stage in stages)
            or stages.count("freeze") != 1 or stages.count("stage_assets_verified") != 1
            or stages.count("production_preflight_v2_verified") != 1):
        return False
    freeze = stages.index("freeze")
    return (stages.index("stage_assets_verified") < stages.index("production_preflight_v2_verified") < freeze
            and all(stage in {"recovery_started", "blocked_reconciliation"} for stage in stages[freeze + 1:]))


def _pre_state_failure_eligible(identifier: str, manifest: dict, runner: dict, production: dict, document: dict) -> bool:
    """A freeze intent is not a completed state capture, but requires proof."""
    return (
        _freeze_intent_only(production)
        and manifest == document.get("manifest") and manifest.get("schema") == 2 and manifest.get("release_id") == identifier
        and runner.get("release_id") == identifier and runner.get("commit") == manifest.get("commit_sha")
        and runner.get("profile") == manifest.get("profile") and runner.get("status") in {"failed", "blocked_reconciliation"}
        and type(runner.get("exit_code")) is int and runner["exit_code"] != 0
        and type(runner.get("pid")) is int and runner["pid"] > 0
        and isinstance(runner.get("process_token"), str) and bool(runner["process_token"])
        and _process_token(runner["pid"]) != runner["process_token"]
        and production.get("release_id") == identifier
        and ("commit_sha" not in production or production["commit_sha"] == manifest.get("commit_sha"))
        and ("commit" not in production or production["commit"] == manifest.get("commit_sha"))
        and ("profile" not in production or production["profile"] == manifest.get("profile"))
        and production.get("status") in {"failed", "blocked_reconciliation"}
    )


def _prove_pre_state_claim(
    run_dir: Path, document: dict, *, recovered: bool = False, allow_retired_archive: bool = False,
) -> dict:
    from .production import pre_state_claim_probe_script
    from .production_snapshot import decode_snapshot, snapshot_sha256

    script = pre_state_claim_probe_script(
        document, run_dir / "gate", TRUSTED_VM_PUBLIC_KEY,
        recovered=recovered, allow_retired_archive=allow_retired_archive,
    )
    values = SSHRunner().run("racknerd", script, {"pre_state_claim", "snapshot_b64"}, timeout=120).values
    snapshot = decode_snapshot(values.get("snapshot_b64", ""))
    evidence = document["evidence"]
    if (values.get("pre_state_claim") != "verified"
            or snapshot.get("current_image_id") != evidence.get("production_current_image_id")
            or snapshot_sha256(snapshot) != evidence.get("production_snapshot_sha256")):
        raise RuntimeError("pre-state claim production baseline is unproven")
    return {"pre_state_claim": "verified", "production_snapshot_sha256": snapshot_sha256(snapshot),
            "running_image_id": snapshot["current_image_id"]}


def _prove_pre_state_runtime(document: dict) -> dict:
    """Use the formal host checks and both real HTTPS routes before owner release."""
    manifest, evidence = document["manifest"], document["evidence"]
    ssh = SSHRunner(require_environment=True)
    environment = ssh.deployment_environment
    if environment is None:
        raise RuntimeError("local deployment configuration is required for pre-state recovery")
    environment.assert_current()
    doctor = ReleaseDoctor(
        str(manifest["profile"]), manifest["commit_sha"], runner=ssh, environment=environment,
    ).run(("racknerd", "dmit"), require_ingress_policy=False)
    if (doctor.get("racknerd_ready") != "true" or doctor.get("dmit_ready") != "true"
            or doctor.get("production_current_image_id") != evidence["production_current_image_id"]):
        raise RuntimeError("pre-state claim production doctor is unproven")
    for route in (environment.direct_route, environment.relay_route):
        environment.assert_current()
        domain = shlex.quote(environment.public_domain)
        script = f'''set -Eeuo pipefail
http_code=$(curl -fsS --connect-timeout 3 --max-time 15 --resolve {domain}:443:{shlex.quote(route["address"])} -o /dev/null -w '%{{http_code}}' https://{domain}/health)
test "$http_code" = 200
printf 'public_health=pass\\n'
'''
        if ssh.run(route["observer"], script, {"public_health"}, timeout=30).values != {"public_health": "pass"}:
            raise RuntimeError("pre-state claim public route is unproven")
    return {"production_doctor": "verified", "direct_route_health": "pass", "dmit_route_health": "pass"}


def _inspect_reconciliation(identifier: str, *, include_archive_state: bool = False) -> dict[str, Any]:
    from .production import freeze_recovery_contract, frozen_backup_contract, observation_shell_helpers, online_backup_contract

    run_dir = _run_dir(identifier)
    manifest = _read_json(run_dir / "manifest.json", required=True) or {}
    runner_document = _read_json(run_dir / "runner.json")
    runner_metadata_present = runner_document is not None
    runner = runner_document or {}
    attempt = run_dir / "before-claim-resume"
    result_dir = attempt if os.path.lexists(attempt) else run_dir
    if result_dir != run_dir and (attempt.is_symlink() or attempt.resolve().parent != run_dir.resolve()):
        raise RuntimeError("unsafe before-claim resume path")
    production = _read_json(result_dir / "gate" / "production-result.json", required=result_dir == run_dir) or {}
    document = verify_gate(run_dir / "gate", TRUSTED_VM_PUBLIC_KEY, str(manifest.get("profile")), allow_expired=True, allow_historical_runner=True)
    candidate = document["evidence"]["candidate_image_id"]
    release_dir = f"/opt/sub2api/releases/{identifier}"
    state_dir = f"/opt/sub2api/backups/release-state/{identifier}"
    script = rf"""set -Eeuo pipefail
{observation_shell_helpers()}
active=/opt/sub2api/releases/.active-release
claim=absent
if test -L "$active"; then claim=unsafe
elif test -d "$active" && test -f "$active/release_id" && test -f "$active/gate.json" && test -f "$active/CLAIM_SHA256SUMS" && grep -Fxq 'release_id={identifier}' "$active/release_id" && (cd "$active" && sha256sum -c CLAIM_SHA256SUMS >/dev/null 2>&1); then claim=matching
elif test -e "$active"; then claim=other
fi
consumed=false; test -d {release_dir}/.consumed && test ! -L {release_dir}/.consumed && consumed=true
recovered=false; test -d {release_dir}/.recovered && test ! -L {release_dir}/.recovered && recovered=true
recovered_archive=unavailable
if test "$recovered" = true && test -f {release_dir}/.recovered/candidate.tar.gz && test ! -L {release_dir}/.recovered/candidate.tar.gz; then recovered_archive=present; fi
state_present=false
if test -L {state_dir}; then state_present=unsafe
elif test -d {state_dir} && test ! -L {state_dir}; then state_present=true
elif test -e {state_dir}; then state_present=unsafe
fi
ingress_transaction=absent
ingress_txn={state_dir}/nginx-ingress-transaction
if test "$state_present" = unsafe || test -L "$ingress_txn"; then ingress_transaction=unsafe
elif test -d "$ingress_txn" && {{ test ! -d "$ingress_txn/files" || test ! -d "$ingress_txn/stale" ||
    test ! -f "$ingress_txn/SHA256SUMS.files"; }}; then
  # A sealed cleanup can leave a subset of the ingress transaction. Never
  # interpret it as rollback proof or run find/awk on missing entries.
  ingress_transaction=unsafe
elif test -d "$ingress_txn" && test ! -L "$ingress_txn"; then
  transaction_entries=$(find "$ingress_txn" -mindepth 1 -maxdepth 1 -printf '%f\n' | LC_ALL=C sort)
  marker_entries=$(find "$ingress_txn" -mindepth 1 -maxdepth 1 \( -name applied -o -name rollback-complete -o -name rollback-failure \) -printf '%f\n' | LC_ALL=C sort)
  expected_entries=$(printf '%s\n%s\n' 'SHA256SUMS' 'SHA256SUMS.files' 'files' 'identity' 'stale' 'stale.tsv' 'targets.tsv' "$marker_entries" | sed '/^$/d' | LC_ALL=C sort)
  file_entries_ok=true
  test "$transaction_entries" = "$expected_entries" || file_entries_ok=false
  test -d "$ingress_txn/files" && test ! -L "$ingress_txn/files" || file_entries_ok=false
  test -d "$ingress_txn/stale" && test ! -L "$ingress_txn/stale" || file_entries_ok=false
  invalid_file_entries=$(find "$ingress_txn/files" "$ingress_txn/stale" -mindepth 1 ! -type f -print -quit 2>/dev/null) || exit $?
  test -z "$invalid_file_entries" || file_entries_ok=false
  for file in identity targets.tsv stale.tsv SHA256SUMS SHA256SUMS.files; do
    test -f "$ingress_txn/$file" && test ! -L "$ingress_txn/$file" || file_entries_ok=false
  done
  for marker in applied rollback-complete rollback-failure; do
    if test -e "$ingress_txn/$marker" || test -L "$ingress_txn/$marker"; then
      if ! test -f "$ingress_txn/$marker" || test -L "$ingress_txn/$marker"; then file_entries_ok=false; fi
    fi
  done
  case "$marker_entries" in
    ''|applied|rollback-complete|rollback-failure|$'applied\nrollback-failure') ;;
    *) file_entries_ok=false ;;
  esac
  recovery_marker={state_dir}/nginx-recovery-restored
  if test -e "$recovery_marker" || test -L "$recovery_marker"; then
    test -f "$recovery_marker" && test ! -L "$recovery_marker" || file_entries_ok=false
  fi
  expected_files=$(cd "$ingress_txn" && find files stale -type f -print | LC_ALL=C sort)
  actual_files=$(awk 'NF == 2 && length($1) == 64 {{ print $2 }}' "$ingress_txn/SHA256SUMS.files" | LC_ALL=C sort)
  test "$actual_files" = "$expected_files" || file_entries_ok=false
  if ! (cd "$ingress_txn" && sha256sum --strict -c SHA256SUMS >/dev/null 2>&1 && sha256sum --strict -c SHA256SUMS.files >/dev/null 2>&1); then file_entries_ok=false; fi
  if test "$state_present" != true || test "$file_entries_ok" != true; then ingress_transaction=unsafe
  elif test -f "$ingress_txn/rollback-failure" && test ! -L "$ingress_txn/rollback-failure"; then ingress_transaction=rollback_failed
  elif test -f {state_dir}/nginx-recovery-restored && test ! -L {state_dir}/nginx-recovery-restored; then ingress_transaction=recovery_restored
  elif test -f "$ingress_txn/rollback-complete" && test ! -L "$ingress_txn/rollback-complete"; then ingress_transaction=rolled_back
  elif test -f "$ingress_txn/applied" && test ! -L "$ingress_txn/applied"; then ingress_transaction=applied
  else ingress_transaction=pending
  fi
elif test -e "$ingress_txn"; then ingress_transaction=unsafe
fi
plaintext_cleaned=false; test -f /opt/sub2api/releases/.active-release/plaintext-cleaned && test ! -L /opt/sub2api/releases/.active-release/plaintext-cleaned && plaintext_cleaned=true
route_started=false; if test -e {state_dir}/route-switch-intent || test -L {state_dir}/route-switch-intent || test -e {state_dir}/route-switched || test -L {state_dir}/route-switched; then route_started=true; fi
migration_roots=()
if test -L {release_dir}; then exit 1
elif test -d {release_dir}; then migration_roots+=({release_dir})
elif test -e {release_dir}; then exit 1
fi
if test "$state_present" = true; then migration_roots+=({state_dir}); fi
migration_markers=
if (( ${{#migration_roots[@]}} )); then
  migration_markers=$(find "${{migration_roots[@]}}" -maxdepth 2 -type f -name '*migration*committed*' -print -quit 2>/dev/null) || exit $?
fi
migration_started=false
if test -e {state_dir}/migration-committed || test -L {state_dir}/migration-committed || test -n "$migration_markers"; then migration_started=true; fi
if test -e {state_dir}/switch-stage || test -L {state_dir}/switch-stage; then
  test -f {state_dir}/switch-stage && test ! -L {state_dir}/switch-stage || exit 1
  switch_stage=$(cat {state_dir}/switch-stage)
  case "$switch_stage" in initialized|downtime_stopped) ;; *) migration_started=true ;; esac
fi
candidate_container=sub2api-candidate-{identifier}
container_names=$(docker ps -a --format '{{{{.Names}}}}') || exit $?
candidate_exists=false
if grep -Fxq -- "$candidate_container" <<<"$container_names"; then candidate_exists=true; else grep_code=$?; test "$grep_code" = 1 || exit "$grep_code"; fi
candidate_health=absent
if test "$candidate_exists" = true; then
  candidate_health=$(docker inspect -f '{{{{if .State.Health}}}}{{{{.State.Health.Status}}}}{{{{else}}}}none{{{{end}}}}' "$candidate_container" 2>/dev/null) || exit $?
fi
slot=/opt/sub2api/active-app
active_container=$(sed -n 's/^container=//p' "$slot" 2>/dev/null) || exit $?
app_health=unknown
running_image_id=unknown
if test -n "$active_container"; then
  if grep -Fxq -- "$active_container" <<<"$container_names"; then
    app_health=$(docker inspect -f '{{{{.State.Health.Status}}}}' "$active_container" 2>/dev/null) || exit $?
    running_image_id=$(docker inspect -f '{{{{.Image}}}}' "$active_container" 2>/dev/null) || exit $?
  else
    grep_code=$?; test "$grep_code" = 1 || exit "$grep_code"
  fi
fi
nginx_state=$(observed_systemctl is-active nginx) || exit $?
nginx_active=false; if test "$nginx_state" = active; then nginx_active=true; fi
backup_timer_state=$(observed_systemctl is-enabled sub2api-backup.timer) || exit $?
backup_timer_enabled=false; if test "$backup_timer_state" = enabled; then backup_timer_enabled=true; fi
printf 'active_claim=%s\nconsumed=%s\nrecovered=%s\nstate_present=%s\ningress_transaction=%s\nplaintext_cleaned=%s\nroute_started=%s\nmigration_started=%s\ncandidate_exists=%s\ncandidate_health=%s\napp_health=%s\nnginx_active=%s\nbackup_timer_enabled=%s\nrunning_image_id=%s\nrecovered_archive=%s\n' "$claim" "$consumed" "$recovered" "$state_present" "$ingress_transaction" "$plaintext_cleaned" "$route_started" "$migration_started" "$candidate_exists" "$candidate_health" "$app_health" "$nginx_active" "$backup_timer_enabled" "$running_image_id" "$recovered_archive"
"""
    fields = {"active_claim", "consumed", "recovered", "state_present", "ingress_transaction", "plaintext_cleaned", "route_started", "migration_started", "candidate_exists", "candidate_health", "app_health", "nginx_active", "backup_timer_enabled", "running_image_id", "recovered_archive"}
    frozen_contract = frozen_backup_contract(document.get("manifest", {}))
    capture_contract = freeze_recovery_contract(document.get("manifest", {}))
    online = online_backup_contract(document.get('manifest', {}))
    empty_plan = online and manifest.get('schema') == 2 and document['evidence'].get('migration_evidence', {}).get('pending') == []
    if frozen_contract:
        if document["manifest"] != manifest or manifest.get("release_id") != identifier:
            raise RuntimeError("downtime reconciliation Gate identity differs")
        baseline = validate_image_id(document["evidence"]["production_current_image_id"])
        fields.add("downtime_resume_state")
        script += rf'''
resume_root=$active
if test "$recovered" = true; then resume_root={release_dir}/.recovered; fi
resume_state=absent
if test -e {release_dir}/recovery-checkpoints || test -L {release_dir}/recovery-checkpoints; then
  resume_state=coordinated
elif test -f "$resume_root/downtime-resumed" && test ! -L "$resume_root/downtime-resumed" &&
     test -f "$resume_root/plaintext-cleaned" && test ! -L "$resume_root/plaintext-cleaned"; then
  resumed=$(cat "$resume_root/downtime-resumed")
  test "$resumed" = '{identifier} {baseline}'
  resume_state=cleaned
elif test -f {state_dir}/migration-committed && test ! -L {state_dir}/migration-committed; then
  resume_state=committed
fi
'''
        if capture_contract:
            script += r'''
if test -e "$resume_root/freeze-cleanup" || test -L "$resume_root/freeze-cleanup"; then
  if test ! -f "$resume_root/freeze-cleanup" || test -L "$resume_root/freeze-cleanup" ||
     test ! -f "$resume_root/freeze-published" || test -L "$resume_root/freeze-published" ||
     test ! -f "$resume_root/downtime-resumed" || test -L "$resume_root/downtime-resumed" ||
     test -e "$resume_root/freeze-capturing" || test -L "$resume_root/freeze-capturing" ||
     test -e "$resume_root/freeze-restored" || test -L "$resume_root/freeze-restored"; then
    resume_state=unsafe
  elif test "$resume_state" = absent || test "$resume_state" = committed; then
    resume_state=cleaning
  fi
elif test -e "$resume_root/freeze-capturing" || test -L "$resume_root/freeze-capturing" ||
   test -e "$resume_root/freeze-restored" || test -L "$resume_root/freeze-restored"; then
  if test -L "$resume_root/freeze-capturing" || test -L "$resume_root/freeze-restored" ||
     test -e "$resume_root/freeze-published" || test -L "$resume_root/freeze-published" ||
     { test -e "$resume_root/freeze-capturing" && test -e "$resume_root/freeze-restored"; }; then
    resume_state=unsafe
  elif test "$resume_state" = absent; then
    resume_state=capturing
  elif test "$resume_state" != cleaned || test "$state_present" != false || test ! -f "$resume_root/freeze-restored"; then
    resume_state=unsafe
  fi
elif test -L "$resume_root/freeze-published" ||
     { test "$state_present" = true && test "$resume_state" != coordinated && test ! -f "$resume_root/freeze-published"; } ||
     { test "$state_present" = false && test "$resume_state" != cleaned && test -e "$resume_root/freeze-published"; }; then
  resume_state=unsafe
fi
'''
        script += r'''printf 'downtime_resume_state=%s\n' "$resume_state"
'''
    remote = SSHRunner().run("racknerd", script, fields).values
    history = production.get("history") if isinstance(production.get("history"), list) else []
    stages = {item.get("stage") for item in history if isinstance(item, dict)}
    runner_alive = _runner_alive(runner)
    runner_exit_proven = _runner_exit_proven(runner)
    running_image_valid = True
    try:
        validate_image_id(remote["running_image_id"])
    except (TypeError, ValueError):
        running_image_valid = False
    decision = "blocked"
    failure_code = "state_not_proven"
    if runner_alive:
        decision, failure_code = "runner_active", "runner_still_running"
    elif not runner_exit_proven:
        decision, failure_code = "blocked", "runner_exit_unproven"
    elif remote["consumed"] == "true":
        decision, failure_code = "already_consumed", "none"
    elif capture_contract and remote.get('downtime_resume_state') == 'cleaning':
        failure_code = 'cleanup_unproven'
        if (remote['active_claim'] == 'matching' and remote['recovered'] == 'false'
                and remote['state_present'] in {'true', 'false'} and remote.get('plaintext_cleaned') == 'false'
                and remote.get('ingress_transaction') in {'absent', 'rolled_back', 'unsafe', 'pending'}
                and remote.get('route_started') == 'false' and remote.get('candidate_exists') == 'false'
                and (remote.get('migration_started') == 'false' or empty_plan)
                and remote['running_image_id'] == baseline != candidate and remote['app_health'] == 'healthy'
                and remote['nginx_active'] == 'true' and remote['backup_timer_enabled'] == 'true'
                and 'freeze' in stages and 'public_route_verification' not in stages):
            decision, failure_code = 'downtime_finish_old', 'cleanup_interrupted'
    elif capture_contract and remote.get('downtime_resume_state') in {'capturing', 'unsafe'}:
        failure_code = 'incomplete_freeze_unproven'
        if (remote['downtime_resume_state'] == 'capturing' and remote['active_claim'] == 'matching'
                and remote['recovered'] == 'false' and remote['state_present'] in {'true', 'false'}
                and remote.get('ingress_transaction') == 'absent' and remote.get('plaintext_cleaned') == 'false'
                and remote.get('route_started') == 'false' and remote.get('migration_started') == 'false'
                and remote.get('candidate_exists') == 'false' and remote['running_image_id'] == baseline != candidate
                and remote['app_health'] == 'healthy' and remote['nginx_active'] == 'true'
                and _freeze_intent_only(production)):
            decision, failure_code = 'downtime_resume_old', 'incomplete_freeze'
    elif (
        frozen_contract and remote.get("downtime_resume_state") == "cleaned"
        and (remote["active_claim"], remote["recovered"]) in {("matching", "false"), ("absent", "true")}
        and remote["running_image_id"] == baseline and baseline != candidate and remote.get("candidate_exists") == "false"
        and remote["app_health"] == "healthy" and remote["nginx_active"] == "true" and remote["backup_timer_enabled"] == "true"
        and remote.get("route_started") == "false" and remote.get("migration_started") == "false"
        and "freeze" in stages and "public_route_verification" not in stages and runner.get("status") != "recovered"
    ):
        decision, failure_code = "downtime_finish_old", "recovery_reply_lost"
    elif remote["recovered"] == "true":
        decision, failure_code = "already_recovered", "none"
    elif (
        remote["active_claim"] == "matching" and remote["state_present"] == "false"
        and remote["app_health"] == "healthy" and remote["nginx_active"] == "true"
        and remote["backup_timer_enabled"] == "true" and remote["running_image_id"] != candidate
        and running_image_valid
        and "stage_assets_verified" in stages and not stages.intersection(DANGEROUS_STAGES)
        and remote.get("candidate_exists") == "false"
    ):
        decision, failure_code = "claim_only_recover", "caller_interrupted_after_claim"
    elif (
        remote["active_claim"] == "matching" and remote["state_present"] == "true"
        and remote.get("ingress_transaction") in {"absent", "rolled_back", "recovery_restored"}
        and remote.get("plaintext_cleaned", "false") == "true" and remote.get("route_started", "true") == "false"
        and remote.get("migration_started", "true") == "false" and remote["app_health"] == "healthy"
        and remote["nginx_active"] == "true" and remote["backup_timer_enabled"] == "true"
        and remote["running_image_id"] != candidate and running_image_valid
        and remote.get("candidate_exists") == "true"
    ):
        decision, failure_code = "cleanup_completed_recover", "cleanup_reply_rejected"
    elif (
        frozen_contract and remote.get("downtime_resume_state") == "absent"
        and remote["active_claim"] == "matching" and remote["state_present"] == "true"
        and remote.get("ingress_transaction") in {"absent", "rolled_back", "applied"}
        and remote.get("plaintext_cleaned") == "false" and remote.get("route_started") == "false"
        and remote.get("migration_started") == "false" and remote.get("candidate_exists") == "false"
        and running_image_valid and remote["running_image_id"] == document["evidence"].get("production_current_image_id")
        and remote["running_image_id"] != candidate and "freeze" in stages and "public_route_verification" not in stages
    ):
        decision, failure_code = "downtime_resume_old", "before_migration"
    elif (empty_plan and remote.get('downtime_resume_state') == 'committed' and remote['active_claim'] == 'matching'
          and remote['state_present'] == 'true' and remote.get('ingress_transaction') in {'rolled_back', 'applied'}
          and remote.get('plaintext_cleaned') == 'false' and remote.get('route_started') == 'false'
          and remote.get('migration_started') == 'true' and remote.get('candidate_exists') == 'false'
          and remote['running_image_id'] in {baseline, candidate, 'unknown'} and baseline != candidate
          and 'migration_and_switch' in stages and 'public_route_verification' not in stages):
        decision, failure_code = 'downtime_resume_old', 'verify_empty_plan'
    elif online and (remote.get('route_started') == 'true' or 'public_route_verification' in stages):
        decision, failure_code = 'blocked', 'preserve_public_writes'
    elif frozen_contract and remote["active_claim"] == "matching" and remote.get("downtime_resume_state") == "coordinated":
        decision, failure_code = "coordinated_restore_required", "recovery_checkpoint_exists"
    elif frozen_contract and remote["state_present"] == "true" and (
        remote["active_claim"] != "matching" or remote.get("migration_started") != "true"
        or remote.get("plaintext_cleaned") != "false" or remote.get("ingress_transaction") == "unsafe"
    ):
        decision, failure_code = "blocked", "downtime_recovery_state_unproven"
    elif online and remote['state_present'] == 'true':
        decision, failure_code = 'preserve_live_data', 'repair_or_resume_required'
    elif remote["state_present"] == "true":
        decision, failure_code = "coordinated_restore_required", "release_state_exists"
    if not runner_metadata_present and decision not in {"already_consumed", "already_recovered", "coordinated_restore_required"}:
        decision, failure_code = "blocked", "runner_metadata_missing"
    if (decision == "blocked" and failure_code == "state_not_proven"
            and remote["active_claim"] == "matching" and remote["state_present"] == "false"
            and remote.get("ingress_transaction") == "absent" and remote.get("candidate_exists") == "false"
            and remote.get("migration_started") == "false" and remote.get("route_started") == "false"
            and _pre_state_failure_eligible(identifier, manifest, runner, production, document)):
        try:
            _prove_pre_state_claim(run_dir, document)
        except (RuntimeError, ValueError, OSError, KeyError):
            pass
        else:
            decision, failure_code = "claim_only_recover", "freeze_failed_before_state"
    inspection = {
        "release_id": identifier, "decision": decision, "failure_code": failure_code,
        'deployment_mode': document.get('manifest', {}).get('deployment_mode'),
        "runner_alive": runner_alive, "runner_exit_proven": runner_exit_proven,
        "active_claim": remote["active_claim"],
        "state_present": remote["state_present"], "ingress_transaction": remote.get("ingress_transaction", "unsafe"),
        "plaintext_cleaned": remote.get("plaintext_cleaned", "false"),
        "route_started": remote.get("route_started", "true"), "migration_started": remote.get("migration_started", "true"),
        "app_health": remote["app_health"],
        "nginx_active": remote["nginx_active"], "backup_timer_enabled": remote["backup_timer_enabled"],
        "running_image_id": remote["running_image_id"], "candidate_image_id": candidate,
        "candidate_exists": remote.get("candidate_exists", "false"), "candidate_health": remote.get("candidate_health", "absent"),
    }
    if include_archive_state and decision == "already_recovered":
        inspection["candidate_archive_sha256"] = document["evidence"]["candidate_archive_sha256"]
        inspection["recovered_archive"] = remote["recovered_archive"]
    return inspection


def reconcile_inspect(args: argparse.Namespace) -> None:
    print(canonical_json(_inspect_reconciliation(args.release_id)).decode("ascii"))


def finalize_consumed(args: argparse.Namespace) -> None:
    from . import finalization

    root = _run_dir(args.release_id)
    if os.path.lexists(root / "before-claim-resume"):
        if not args.preserve_running_vm:
            raise RuntimeError("before-claim finalization requires --preserve-running-vm")
        before_claim(args, operation="finalize")
        return
    finalization.finalize_consumed(args)


def before_claim(args: argparse.Namespace, *, operation: str | None = None) -> None:
    from .before_claim import reconcile

    operation = operation or args.before_claim_operation
    run_dir = _run_dir(args.release_id)
    with RunLock(RUN_ROOT / ".release.lock", require_existing=True):
        attempt = run_dir / "before-claim-resume"
        starting = operation == "resume" and not os.path.lexists(attempt)
        try:
            result = reconcile(run_dir, operation)
        except BaseException as error:
            if starting and attempt.is_dir() and not attempt.is_symlink() and attempt.resolve().parent == run_dir.resolve():
                publish_report(run_dir, resumed=True, error=error, failed_stage="production_release")
            raise
    if result.get("status") == "verified":
        verify_result(args)
        publish_report(run_dir, resumed=True, verify=verified_result_view)
    else:
        print(canonical_json(result).decode("ascii"))


def _pre_state_recovery_script(run_dir: Path, document: dict) -> str:
    from .production import pre_state_claim_probe_script

    identifier = run_dir.name
    probe = pre_state_claim_probe_script(document, run_dir / "gate", TRUSTED_VM_PUBLIC_KEY)
    return f'''set -Eeuo pipefail
exec 9>/run/lock/sub2api-production-release.lock
flock -n 9
exec 8>/run/lock/sub2api-backup-global.lock
flock -n 8
observations=$(bash -Eeuo pipefail -c {shlex.quote(probe)})
grep -Fxq 'pre_state_claim=verified' <<<"$observations"
snapshot=$(sed -n 's/^snapshot_b64=//p' <<<"$observations")
observed_sha=$(printf '%s' "$snapshot" | base64 -d | jq -cS . | tr -d '\\n' | sha256sum)
observed_sha=${{observed_sha%% *}}
test "$observed_sha" = {document['evidence']['production_snapshot_sha256']}
export RELEASE_DIR=/opt/sub2api/releases/{identifier}
/opt/sub2api/releases/.active-release/assets/cleanup-state.sh >/dev/null
/opt/sub2api/releases/.active-release/assets/reconcile.sh >/dev/null
printf 'release_claim_reconciled=true\\nplaintext_state_removed=true\\n'
'''


def _reconcile_pre_state_claim(identifier: str) -> dict:
    """Close only the claim; preserve every failed runner/production byte."""
    from . import vm_lifecycle as lifecycle

    run_dir = _run_dir(identifier)
    settings = lifecycle.load_settings()
    if settings is None:
        raise RuntimeError("pre-state claim requires managed VM ownership")
    shared = lifecycle._shared_dir(settings)
    with RunLock(RUN_ROOT / ".release.lock"), lifecycle.shared_lock(settings, shared):
        names = ("manifest.json", "runner.json", "state.json", "release-state.json", "vm-lifecycle.json",
                 "gate/gate.json", "gate/gate.sig", "gate/production-result.json")
        originals = {name: read_replaceable_bytes(run_dir / name, max_bytes=MAX_JSON_BYTES) for name in names}
        manifest = _read_json(run_dir / "manifest.json", required=True) or {}
        runner = _read_json(run_dir / "runner.json", required=True) or {}
        production = _read_json(run_dir / "gate/production-result.json", required=True) or {}
        document = verify_gate(run_dir / "gate", TRUSTED_VM_PUBLIC_KEY, str(manifest.get("profile")),
                               allow_expired=True, allow_historical_runner=True)
        if not _pre_state_failure_eligible(identifier, manifest, runner, production, document):
            raise RuntimeError("pre-state claim failed runner is unproven")
        checks_path = run_dir / "pre-state-claim-checks.json"
        result_path = run_dir / "pre-state-claim-result.json"
        prior_checks = _read_json(checks_path)
        prior_result = _read_json(result_path)
        current_owner, owner_raw = lifecycle._state_snapshot(shared / "owner.json")
        owner = prior_checks.get("vm_owner", {}) if prior_checks else current_owner
        lease, _ = lifecycle._state_snapshot(run_dir / "vm-lifecycle.json")
        identity_keys = ("vm_identity", "release_id", "source_commit", "pid", "process_token", "lease_token",
                         "initially_running", "vm_started_by_release", "vm_boot_id")
        if (owner.get("release_id") != identifier or owner.get("source_commit") != manifest.get("commit_sha")
                or owner.get("vm_identity") != settings.identity or owner.get("lease_status") != "retained"
                or owner.get("initially_running") is not True or owner.get("vm_started_by_release") is not False
                or owner.get("vm_power_status") != "running"
                or owner.get("pid") != runner.get("pid") or owner.get("process_token") != runner.get("process_token")
                or any(owner.get(key) != lease.get(key) or owner.get(key) is None for key in identity_keys)):
            raise RuntimeError("pre-state claim VM owner is unproven")
        owner_already_released = current_owner != owner
        if owner_already_released:
            released = {**owner, "lease_status": "released", "vm_power_status": "running", "vm_cleanup_status": "preserved",
                        "updated_at": (prior_result or {}).get("reconciled_at"),
                        "pre_state_claim_result_sha256": hashlib.sha256(canonical_json(prior_result) + b"\n").hexdigest()}
            if current_owner != released:
                raise RuntimeError("pre-state claim VM owner changed")

        def unchanged() -> None:
            if (any(read_replaceable_bytes(run_dir / name, max_bytes=MAX_JSON_BYTES) != raw for name, raw in originals.items())
                    or lifecycle._state_snapshot(shared / "owner.json")[1] != owner_raw
                    or _process_token(runner["pid"]) == runner["process_token"]):
                raise RuntimeError("pre-state claim original evidence changed")

        inspection = _inspect_reconciliation(identifier)
        checks = {
            "schema": 1, "type": "sub2api-pre-state-claim-checks", "release_id": identifier,
            "original_sha256": {name: hashlib.sha256(raw).hexdigest() for name, raw in originals.items()},
            "vm_owner": owner, "vm_owner_sha256": hashlib.sha256(canonical_json(owner) + b"\n").hexdigest(),
            "production_snapshot_sha256": document["evidence"]["production_snapshot_sha256"],
            "application_deployed": False,
        }
        if checks_path.exists() or checks_path.is_symlink():
            if _read_json(checks_path, required=True) != checks:
                raise RuntimeError("pre-state claim checks changed")
        elif inspection.get("failure_code") == "freeze_failed_before_state":
            _prove_pre_state_claim(run_dir, document)
            unchanged()
            _write_json(checks_path, checks)
            if _read_json(checks_path, required=True) != checks:
                raise RuntimeError("pre-state claim checks publication failed")
        else:
            raise RuntimeError("pre-state claim checks are missing")
        checks_sha256 = hashlib.sha256(read_replaceable_bytes(checks_path, max_bytes=MAX_JSON_BYTES)).hexdigest()
        if (result_path.exists() or result_path.is_symlink()) and inspection.get("decision") != "already_recovered":
            raise RuntimeError("pre-state claim result conflicts with active claim")
        if inspection.get("failure_code") == "freeze_failed_before_state":
            unchanged()
            script = _pre_state_recovery_script(run_dir, document)
            values = SSHRunner().run(
                "racknerd", script, {"release_claim_reconciled", "plaintext_state_removed"},
                timeout=600, allow_stderr=True,
            ).values
            if values != {"release_claim_reconciled": "true", "plaintext_state_removed": "true"}:
                raise RuntimeError("pre-state claim cleanup reply is unproven")
        elif inspection.get("decision") != "already_recovered":
            raise RuntimeError("pre-state claim recovery is not allowed")
        claim_proof_options = {"recovered": True, "allow_retired_archive": owner_already_released}
        proof = {**_prove_pre_state_claim(run_dir, document, **claim_proof_options), **_prove_pre_state_runtime(document)}
        unchanged()
        result = {
            "schema": 1, "type": "sub2api-pre-state-claim-result", "release_id": identifier,
            "status": "claim_recovered", "application_deployed": False,
            "original_runner_status": runner["status"], "original_production_status": production["status"],
            "checks_sha256": checks_sha256, "evidence": proof,
            "reconciled_at": (prior_result or {}).get("reconciled_at", int(time.time())),
        }
        if result_path.exists() or result_path.is_symlink():
            if _read_json(result_path, required=True) != result:
                raise RuntimeError("pre-state claim result changed")
        else:
            _write_json(result_path, result)
        if (_read_json(result_path, required=True) != result
                or hashlib.sha256(read_replaceable_bytes(checks_path, max_bytes=MAX_JSON_BYTES)).hexdigest() != checks_sha256):
            raise RuntimeError("pre-state claim result publication failed")
        unchanged()
        def final_proof() -> None:
            _prove_pre_state_claim(run_dir, document, **claim_proof_options)
            _prove_pre_state_runtime(document)
            unchanged()
        lifecycle.release_pre_state_claim_owner(run_dir, settings, shared, final_proof)
        return result


def _resume_interrupted_downtime(identifier: str, *, resumed: bool = False, billing_sha256: str | None = None) -> dict[str, str]:
    from .production import (DOWNTIME_FAILURE_CODES, DOWNTIME_RECONCILE_TIMEOUT, RECOVERED_CLAIM_FIELDS,
                             downtime_claim_guard, freeze_recovery_contract,
                             frozen_backup_contract, quoted_env, recovered_claim_probe_script, validate_recovered_claim_evidence)

    run_dir = _run_dir(identifier)
    gate_dir = (run_dir / "before-claim-resume" if resumed else run_dir) / "gate"
    inspection = _inspect_reconciliation(identifier)
    if inspection["decision"] not in {"downtime_resume_old", "downtime_finish_old"} or not inspection["runner_exit_proven"]:
        raise RuntimeError("interrupted downtime is no longer eligible for application recovery")
    manifest = _read_json(run_dir / "manifest.json", required=True) or {}
    runner = _read_json(run_dir / "runner.json", required=True) or {}
    vm = _read_json(run_dir / "state.json", required=True) or {}
    production = _read_json(gate_dir / "production-result.json", required=True) or {}
    document = verify_gate(gate_dir, TRUSTED_VM_PUBLIC_KEY, manifest["profile"], allow_expired=True, allow_historical_runner=True)
    if (not frozen_backup_contract(manifest) or document["manifest"] != manifest or manifest["release_id"] != identifier
            or any(record.get("release_id") != identifier for record in (runner, vm, production))
            or runner.get("commit") != manifest["commit_sha"] or runner.get("profile") != manifest["profile"]
            or runner.get("runner_sha256") != manifest["runner_sha256"] or runner.get("deployment_mode") != "downtime"
            or runner.get("status") not in {"running", "blocked_reconciliation", "failed"} or not _runner_exit_proven(runner)
            or vm.get("stage") != "vm_validate" or vm.get("status") != "verified"):
        raise RuntimeError("interrupted downtime Gate or runner identity differs")
    assert_release_allowed(manifest.get("recovery_gate"), allow_historical_evidence=True)
    approval = ''
    if billing_sha256 is not None:
        assets = manifest.get('release_asset_sha256', {})
        if (resumed or int(manifest['profile']) < 297 or manifest.get('schema') != 2
                or not re.fullmatch('[0-9a-f]{64}', billing_sha256)
                or inspection['decision'] != 'downtime_resume_old' or inspection['failure_code'] not in ('before_migration', 'verify_empty_plan')
                or any(assets.get('.agents/skills/sub2api-production-deploy/scripts/maintenance/release/' + name)
                       != sha256_file(SCRIPTS_ROOT / 'maintenance/release' / name)
                       for name in ('downtime.sh', 'stop-downtime.sh', 'resume-old.sh'))):
            raise RuntimeError('billing recovery requires the signed pre-migration downtime helpers')
        approval = ' ' + billing_sha256
    gate_sha = sha256_file(gate_dir / "gate.json")
    signature_sha = sha256_file(gate_dir / "gate.sig")
    candidate = document["evidence"]["candidate_image_id"]
    validate_image_id(candidate)
    baseline = validate_image_id(document["evidence"]["production_current_image_id"])
    ssh = SSHRunner()
    probe = recovered_claim_probe_script(identifier, candidate, gate_sha, signature_sha)
    if inspection["decision"] == "downtime_finish_old" and inspection["active_claim"] == "absent":
        proof = ssh.run("racknerd", probe, RECOVERED_CLAIM_FIELDS, timeout=300).values
        return validate_recovered_claim_evidence(proof, candidate, baseline)
    rollback_ingress = ""
    if inspection["ingress_transaction"] == "applied":
        guard = ('assert_empty_plan_rollback' if inspection['failure_code'] == 'verify_empty_plan'
                 else 'assert_before_downtime_migration\n  assert_downtime_frozen')
        rollback_ingress = f'''(
  deploy_dir=/opt/sub2api
  source assets/context.sh
  source assets/downtime.sh
  {guard}
  RELEASE_LOCK_HELD=true assets/rollback-nginx-ingress.sh >/dev/null
)'''
    if inspection['failure_code'] == 'incomplete_freeze':
        if (not freeze_recovery_contract(manifest) or inspection['ingress_transaction'] != 'absent'
                or not _freeze_intent_only(production)):
            raise RuntimeError('interrupted freeze contract differs')
        resume = 'FREEZE_RECOVERY_ONLY=true assets/cleanup-state.sh >/dev/null'
    elif inspection['failure_code'] == 'cleanup_interrupted':
        if not freeze_recovery_contract(manifest):
            raise RuntimeError('published cleanup contract differs')
        resume = 'PUBLISHED_CLEANUP_RETRY=true assets/cleanup-state.sh >/dev/null'
    elif inspection["decision"] == "downtime_finish_old":
        resume = f'''test -f downtime-resumed && test ! -L downtime-resumed || exit 1
grep -Fxq '{identifier} {baseline}' downtime-resumed
test -f plaintext-cleaned && test ! -L plaintext-cleaned || exit 1'''
    else:
        environment = ssh.deployment_environment
        if environment is None:
            raise RuntimeError('downtime recovery route is unproven')
        environment.assert_current()
        route = quoted_env({'PUBLIC_DOMAIN': environment.public_domain, 'DIRECT_IP': environment.direct_route['address']})
        resume = f'''{rollback_ingress}
{route} assets/resume-old.sh{approval} >/dev/null
STATE_ROOT=/opt/sub2api/backups/release-state STATE_DIR=/opt/sub2api/backups/release-state/{identifier} assets/restore-backup-units.sh >/dev/null
assets/cleanup-state.sh >/dev/null'''
    script = downtime_claim_guard(manifest, gate_sha, signature_sha) + f'''
{resume}
assets/reconcile.sh
'''
    try:
        result = ssh.run("racknerd", script, {"release_claim_reconciled"}, timeout=DOWNTIME_RECONCILE_TIMEOUT).values
    except RemoteCommandFailed as error:
        if error.exit_code not in DOWNTIME_FAILURE_CODES:
            raise
        raise RuntimeError(f"downtime recovery failed: {DOWNTIME_FAILURE_CODES[error.exit_code]}") from error
    except SSH_TRANSPORT_ERRORS as error:
        reason = 'ssh_timeout' if isinstance(error, TimeoutError) else 'ssh_disconnected'
        raise RuntimeError(f'downtime recovery unconfirmed: {reason}') from None
    except UnexpectedRemoteStderr as error:
        result = error.values
    if result.get("release_claim_reconciled") != "true":
        raise RuntimeError("interrupted downtime claim reconciliation is unproven")
    proof = ssh.run("racknerd", probe, RECOVERED_CLAIM_FIELDS, timeout=300).values
    return validate_recovered_claim_evidence(proof, candidate, baseline)


def resume_blue_green(args: argparse.Namespace) -> None:
    from .finalization import _independent_finalization, _released_lease
    from .production import ProductionRelease

    identifier = args.release_id
    run_dir = _run_dir(identifier)
    with RunLock(RUN_ROOT / ".release.lock"), ExitStack() as stack:
        runner = _read_json(run_dir / "runner.json", required=True) or {}
        manifest = _read_json(run_dir / "manifest.json", required=True) or {}
        vm = _read_json(run_dir / "state.json", required=True) or {}
        state = RunState.load(run_dir / "release-state.json")
        result = _read_json(run_dir / "gate" / "production-result.json", required=True) or {}
        completed = result.get('status') == 'verified' and result.get('stage') in {'production_verified', 'production_verified_after_reconciliation'}
        if (not _runner_exit_proven(runner) or runner.get("status") not in {"failed", "blocked_reconciliation", "running", "verified"}
                or runner.get('terminal_receipt_schema') != 1 or state.value.get('schema') != 1
                or (runner.get('status') == 'verified' and (not completed or runner.get('exit_code') != 0))
                or (state.value.get('status') == 'verified' and not completed)
                or (completed and args.action != 'continue')
                or any(os.path.lexists(run_dir / name) for name in ("before-claim-resume", "runner-terminal-receipt.json", "finalization-result.json", "successor.json"))
                or any(source.get("release_id") != identifier for source in (runner, manifest, vm, state.value, result))
                or runner.get("deployment_mode") != "blue-green" or runner.get("runner_sha256") != runner_checksum()
                or runner.get("commit") != manifest.get("commit_sha") or runner.get("profile") != manifest.get("profile")
                or "online_migration" not in manifest or vm.get("stage") != "vm_validate" or vm.get("status") != "verified"
                or state.value.get("stage") != "production_release" or state.value.get("status") not in {"running", "failed", "blocked_reconciliation", "verified"}):
            raise RuntimeError("interrupted blue-green runner identity is unproven")
        if _released_lease(run_dir, manifest):
            if not completed:
                raise RuntimeError('released VM cannot resume production operations')
            view = _independent_finalization(run_dir, manifest, write=True, check_live=True)
            publish_report(run_dir, verify=verified_result_view)
            print(canonical_json(view).decode('ascii'), flush=True)
            return
        release = ProductionRelease(run_dir / "gate", runner["profile"], resume_result=result)
        if release.manifest != manifest:
            raise RuntimeError("signed blue-green release differs from interrupted release")
        complete = stack.enter_context(_blue_green_owner(run_dir, manifest, runner, args.action))
        try:
            if completed:
                if release.remote_gate_consumed() is not True:
                    raise RuntimeError('verified production has no confirmed consumed Gate')
                release.verify_blue_green_routes(f'{identifier}-candidate', True, 'blue_green_promoted')
            else:
                release.resume_blue_green(args.action)
            if args.action == "rollback":
                values = release.finish_blue_green_rollback()
                _record_reconciliation(identifier, "blue_green_rollback_completed", values)
                complete()
                return
            verify_blue_green_history(release.result, identifier, manifest, release.evidence)
            if state.value['status'] != 'verified':
                state.transition("production_release", "verified")
            view = _verified_evidence_view(identifier)
            ReleaseDoctor(runner["profile"], runner["commit"], runner=release.runner).run()
            complete()
            if runner.get('status') != 'verified':
                _update_runner(run_dir, status="verified", exit_code=0, exit_code_source="blue_green_resume",
                               interrupted_runner=runner, finished_at=int(time.time()))
            terminal, raw = _json_snapshot(run_dir / 'runner.json', required=True)
            publish_terminal_receipt(run_dir, terminal, raw)
            print(canonical_json(view).decode("ascii"), flush=True)
        except BaseException:
            if release.result["status"] != "verified":
                release.result["status"] = "blocked_reconciliation"
                release.stage("blue_green_resume_failed")
            raise
        finally:
            publish_report(run_dir, verify=verified_result_view if args.action == "continue" else None, error=sys.exc_info()[1])


def reconcile(args: argparse.Namespace) -> None:
    if getattr(args, "finish_only", False):
        with RunLock(RUN_ROOT / ".release.lock"):
            _reconcile(args)
    else:
        _reconcile(args)


def _reconcile(args: argparse.Namespace) -> None:
    target = _read_json(_run_dir(args.release_id) / "manifest.json") or {}
    billing_sha256 = getattr(args, 'billing_reconciliation_sha256', None)
    if billing_sha256 is not None:
        if (not re.fullmatch('[a-f0-9]{64}', billing_sha256) or args.mode != 'recover'
                or target.get('deployment_mode') != 'downtime' or int(target.get('profile', 0)) < 297
                or getattr(args, 'finish_only', False) or getattr(args, 'recovery_helper_gate', None)
                or getattr(args, 'unrecoverable_release', None) or os.path.lexists(_run_dir(args.release_id) / 'before-claim-resume')):
            raise RuntimeError('invalid billing reconciliation request')
        with RunLock(RUN_ROOT / '.release.lock'):
            values = _resume_interrupted_downtime(args.release_id, billing_sha256=billing_sha256)
            _record_reconciliation(args.release_id, 'recovered_after_interruption', values)
        return
    if "online_migration" in target and args.mode == "coordinated-recover" and getattr(args, "unrecoverable_release", None) != args.release_id:
        raise RuntimeError("blue-green public writes require explicit disaster recovery confirmation")
    finish_only = getattr(args, "finish_only", False)
    if finish_only and (args.mode != "coordinated-recover" or not getattr(args, "recovery_helper_gate", None)):
        raise RuntimeError("finish-only requires coordinated recovery and a signed helper Gate")
    identifier = args.release_id
    if os.path.lexists(_run_dir(identifier) / "before-claim-resume") and args.mode == "recover" and not finish_only:
        before_claim(args, operation="recover")
        return
    if any(os.path.lexists(_run_dir(identifier) / name) for name in ("before-claim-resume", "before-claim-preserve")):
        raise RuntimeError("before-claim reconciliation cannot rewrite the original failure")
    if finish_only:
        finish_dir = _run_dir(identifier)
        finish_path = finish_dir / RECOVERY_FINISH_RESULT
        if _read_json(finish_path) is not None:
            print(canonical_json(recovered_result_view(identifier)).decode("ascii"))
            return
        originals = _recovery_finish_originals(finish_dir)
        _assert_recovery_finish_source(
            identifier, _read_json(finish_dir / "runner.json", required=True) or {},
            _read_json(finish_dir / "release-state.json", required=True) or {},
            _read_json(finish_dir / "gate/production-result.json", required=True) or {},
        )
    inspection = _inspect_reconciliation(identifier, include_archive_state=True)
    if args.mode == "recover" and (
        inspection.get("failure_code") == "freeze_failed_before_state"
        or (_run_dir(identifier) / "pre-state-claim-checks.json").exists()
        or (_run_dir(identifier) / "pre-state-claim-checks.json").is_symlink()
    ):
        print(canonical_json(_reconcile_pre_state_claim(identifier)).decode("ascii"))
        return
    release_dir = f"/opt/sub2api/releases/{identifier}"
    if args.mode == "recover" and inspection["decision"] in {"downtime_resume_old", "downtime_finish_old"}:
        with RunLock(RUN_ROOT / ".release.lock"):
            values = _resume_interrupted_downtime(identifier)
            _record_reconciliation(identifier, "recovered_after_interruption", values)
        return
    if args.mode == "coordinated-recover":
        unrecoverable = getattr(args, 'unrecoverable_release', None)
        if (
            inspection["decision"] not in {"coordinated_restore_required", "already_recovered", "preserve_live_data", "downtime_resume_old"}
            or (inspection['decision'] == 'downtime_resume_old' and inspection.get('failure_code') != 'verify_empty_plan')
            or inspection["runner_alive"]
            or inspection.get("runner_exit_proven") is not True
        ):
            raise RuntimeError(f"coordinated recovery is not allowed: {inspection['decision']}")
        if (inspection.get('deployment_mode') == 'downtime' and not finish_only
                and inspection['decision'] != 'already_recovered' and unrecoverable != identifier):
            raise RuntimeError('disaster recovery requires confirmation of an unrecoverable release')
        if inspection["decision"] == "already_recovered" and inspection.get("recovered_archive") == "unavailable":
            recovered_result_view(identifier, require_coordinated_archive_retirement=True)
            print(canonical_json({"release_id": identifier, "status": "recovered", "claim_final_state": "recovered"}).decode("ascii"))
            return
        original_gate = _run_dir(identifier) / "gate"
        helper_gate_arg = getattr(args, "recovery_helper_gate", None)
        helper_gate = Path(helper_gate_arg).resolve() if helper_gate_arg else original_gate
        unsigned = _read_json(helper_gate / "gate.json", required=True) or {}
        helper_profile = str(unsigned.get("manifest", {}).get("profile", ""))
        document = verify_gate(
            helper_gate, TRUSTED_VM_PUBLIC_KEY, helper_profile,
            allow_expired=helper_gate == original_gate,
            allow_historical_runner=helper_gate == original_gate,
        )
        helper_manifest = document["manifest"]
        # A historical Gate without the new complete closure is evidence only.
        # Never mix uploaded current restore code with old active-claim helpers.
        bundle_from_manifest(helper_manifest)
        assert_release_allowed(helper_manifest.get("recovery_gate"), allow_historical_evidence=helper_gate == original_gate)
        if finish_only:
            original_manifest = _read_json(finish_dir / "manifest.json", required=True) or {}
            original_document = verify_gate(
                original_gate, TRUSTED_VM_PUBLIC_KEY, str(original_manifest.get("profile")),
                allow_expired=True, allow_historical_runner=True,
            )
            original_image = original_document["evidence"]["production_current_image_id"]
            if (
                original_document["manifest"] != original_manifest or original_manifest.get("release_id") != identifier
                or helper_manifest.get("release_id") == identifier
                or document["evidence"].get("production_current_image_id") != original_image
                or inspection.get("running_image_id") != original_image
                or _recovery_finish_originals(finish_dir) != originals
            ):
                raise RuntimeError("recovery helper Gate does not match the restored production baseline")
        runner = SSHRunner()
        assets, checksum = stage_recovery_bundle(
            runner, helper_manifest, release_dir,
            _run_dir(identifier) / "recovery-helper-bundles", WORKSPACE, helper_gate,
        )
        values = runner.run(
            "racknerd", recovery_command(assets, checksum, release_dir, finish_only=finish_only, unrecoverable_release=unrecoverable),
            set(RECOVERY_RESULT_FIELDS), timeout=3300,
        ).values
        if finish_only:
            if values.get("recovery_helper_bundle_sha256") != checksum:
                raise RuntimeError("recovery finish used an unexpected helper bundle")
            result = {
                "schema": 1, "release_id": identifier, "status": "recovered",
                "original_sha256": originals, "evidence": values,
            }
            verified = recovered_result_view(identifier, _proposed_finish_result=result)
            _write_json(finish_path, result)
            print(canonical_json(verified).decode("ascii"))
            return
        recovery_stage = "recovered_after_coordinated_restore"
    else:
        if inspection["decision"] not in {"claim_only_recover", "cleanup_completed_recover", "already_recovered"}:
            raise RuntimeError(f"automatic recovery is not allowed: {inspection['decision']}")
        if inspection.get("runner_exit_proven") is not True:
            raise RuntimeError("automatic recovery requires proven runner exit")
        run_dir = _run_dir(identifier)
        production = _read_json(run_dir / "gate" / "production-result.json", required=True) or {}
        history = production.get("history") if isinstance(production.get("history"), list) else []
        stages = {item.get("stage") for item in history if isinstance(item, dict)}
        if "stage_assets_verified" not in stages or stages.intersection(DANGEROUS_STAGES):
            raise RuntimeError("automatic recovery is not allowed after production side effects")
        from .production import (
            RECOVERED_CLAIM_FIELDS,
            recovered_claim_probe_script,
            validate_recovered_claim_evidence,
        )

        candidate = inspection["candidate_image_id"]
        candidate_name = f"sub2api-candidate-{identifier}"
        cleanup_candidate = f"if docker inspect {candidate_name} >/dev/null 2>&1; then docker stop -t 30 {candidate_name} >/dev/null 2>&1 || true; docker rm {candidate_name} >/dev/null 2>&1 || true; fi"
        cleanup_command = f"{cleanup_candidate}\n/opt/sub2api/releases/.active-release/assets/cleanup-state.sh" if inspection["decision"] == "claim_only_recover" else cleanup_candidate
        script = f"""set -Eeuo pipefail
export RELEASE_DIR={release_dir}
{cleanup_command}
/opt/sub2api/releases/.active-release/assets/reconcile.sh
test -f {release_dir}/.recovered/marker
test -f {release_dir}/.recovered/plaintext-cleaned
test ! -e /opt/sub2api/releases/.active-release
active_container=$(sed -n 's/^container=//p' /opt/sub2api/active-app)
test -n "$active_container"
required_capture_19=$(docker inspect -f '{{{{.State.Health.Status}}}}' "$active_container") || exit $?
test "$required_capture_19" = healthy
required_capture_20=$(systemctl is-enabled sub2api-backup.timer) || exit $?
test "$required_capture_20" = enabled
printf 'release_claim_reconciled=true\nplaintext_state_removed=true\n'
"""
        if inspection["decision"] != "already_recovered":
            try:
                SSHRunner().run("racknerd", script, {"release_claim_reconciled", "plaintext_state_removed"}, timeout=600)
            except UnexpectedRemoteStderr:
                pass
        local_gate = run_dir / "gate" / "gate.json"
        local_signature = run_dir / "gate" / "gate.sig"
        if not local_gate.is_file() or local_gate.is_symlink() or not local_signature.is_file() or local_signature.is_symlink():
            raise RuntimeError("signed Gate files are unavailable for recovery reconciliation")
        values = SSHRunner().run(
            "racknerd",
            recovered_claim_probe_script(
                identifier,
                candidate,
                hashlib.sha256(local_gate.read_bytes()).hexdigest(),
                hashlib.sha256(local_signature.read_bytes()).hexdigest(),
                retired_archive_sha256=(
                    inspection["candidate_archive_sha256"] if inspection["decision"] == "already_recovered" else None
                ),
            ),
            RECOVERED_CLAIM_FIELDS,
            timeout=300,
        ).values
        values = validate_recovered_claim_evidence(values, candidate)
        recovery_stage = "recovered_after_interruption"
    _record_reconciliation(identifier, recovery_stage, values)


def _record_reconciliation(identifier: str, recovery_stage: str, values: dict[str, str]) -> None:
    run_dir = _run_dir(identifier)
    runner = _read_json(run_dir / "runner.json")
    terminal = {"status": "recovered"}
    if runner and runner.get("terminal_receipt_schema") == 1 and runner.get("exit_code") is None:
        if runner.get("status") != "running" or not _runner_exit_proven(runner):
            raise RuntimeError("cannot reconcile an unproven runner exit")
        # A killed worker never published an exit code. Keep its original
        # record and identify this non-success code as a reconciliation result.
        terminal.update(exit_code=1, exit_code_source="interrupted_reconciliation", interrupted_runner=runner)
    production_path = run_dir / "gate" / "production-result.json"
    production = _read_json(production_path, required=True) or {}
    production["status"] = "recovered"
    production["stage"] = recovery_stage
    history = production.setdefault("history", [])
    if not isinstance(history, list):
        raise RuntimeError("production history is invalid")
    history.append({"stage": recovery_stage, "at": int(time.time()), "evidence": values})
    _write_json(production_path, production)
    state_path = run_dir / "release-state.json"
    state = RunState.load(state_path) if state_path.exists() else RunState.create(state_path, identifier)
    state.transition("production_release", "recovered", values)
    if runner is not None and runner.get("status") != "verified":
        runner = _update_runner(run_dir, **terminal)
        # The final print can fail (for example a closed output pipe), so the
        # witness is published only after all remaining fallible output.
        print(canonical_json({"release_id": identifier, "status": "recovered", "claim_final_state": "recovered"}).decode("ascii"), flush=True)
        sys.stderr.flush()
        publish_terminal_receipt(run_dir, runner, canonical_json(runner) + b"\n")
        return
    print(canonical_json({"release_id": identifier, "status": "recovered", "claim_final_state": "recovered"}).decode("ascii"))

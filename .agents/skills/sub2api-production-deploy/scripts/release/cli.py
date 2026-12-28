from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import billing_baseline
from .bootstrap import bootstrap_trust, install_vm_validator
from .backup_maintenance import ensure_backup_capacity
from .capacity_policy import capacity_v1, verify_managed_backup_capacity
from .atomic import atomic_write, canonical_json, read_replaceable_text
from .doctor import NODES, ReleaseDoctor
from .environment import pin_deployment_environment
from .gate import verify_gate
from .manifest import _git_output, bind_production_snapshot, create_manifest, sha256_file, validate_commit, write_manifest_once
from .paths import RUN_ROOT, SCRIPTS_ROOT, SSH_CONFIG, TRUSTED_VM_PUBLIC_KEY, WORKSPACE
from .profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile
from .production_bootstrap import blue_green_preflight_script, bootstrap_production
from .migration_planner import plan_migrations
from .production_snapshot import decode_snapshot, snapshot_sha256
from .process import run_hidden
from .recovery_gate import classify as classify_recovery_gate
from .recovery_gate import assert_release_allowed, require_full, require_specialized, unproven_report
from .state import TERMINAL_STATES, RunLock, RunState
from .vm_lifecycle import recovery_vm_guard, vm_guard
from .vm_build import VMCandidateBuildError, bind_build_dependencies, ensure_vm_build_dependencies, validate_build_dependency_report
from .release_report import publish_report
from .worker_errors import failure_details, preserve_secondary, run_release_child


LOGGING_ROOT = SCRIPTS_ROOT / "logging"
if str(LOGGING_ROOT) not in sys.path:
    sys.path.insert(0, str(LOGGING_ROOT))

from release_logging import EventContext, JSONLEventLogger  # noqa: E402
from release_logging.retention import ReleaseLogRecord, build_retention_plan, verify_retention_plan  # noqa: E402


DEPLOYMENT_MODES = ("blue-green", "downtime")


def _bind_preflight_snapshot(manifest: dict, snapshot: dict, image_id: str, recovery_gate: dict, run_dir: Path) -> tuple[dict, dict]:
    snapshot = dict(snapshot)
    snapshot["plan"] = plan_migrations(manifest.get("migration_catalog", []), snapshot.get("schema_migrations", []))
    bound = bind_production_snapshot(manifest, image_id, snapshot_sha256(snapshot), recovery_gate)
    snapshot_path = run_dir / "production-snapshot.json"
    snapshot_bytes = canonical_json(snapshot) + b"\n"
    if snapshot_path.exists() or snapshot_path.is_symlink():
        if snapshot_path.is_symlink() or not snapshot_path.is_file() or snapshot_path.read_bytes() != snapshot_bytes:
            raise RuntimeError("immutable production snapshot differs from release workspace")
    else:
        atomic_write(snapshot_path, snapshot_bytes, 0o400)
    atomic_write(run_dir / "manifest.json", canonical_json(bound) + b"\n", 0o400)
    return bound, snapshot


def _check_build_dependencies(runner, manifest: dict, run_dir: Path, logger) -> dict:
    """Fail before preparing a production recovery package when images cannot resolve."""
    state_path = run_dir / "state.json"
    state = RunState.load(state_path) if state_path.exists() else RunState.create(state_path, run_dir.name)
    state.transition("vm_validate", "running", {"operation": "build_dependencies"})
    logger.emit(stage="build_dependencies", script="release.cli", event="stage_started", message="VM build dependencies check started")
    try:
        verified = ensure_vm_build_dependencies(runner, manifest)
        bound_manifest = bind_build_dependencies(manifest, verified)
        atomic_write(run_dir / "manifest.json", canonical_json(bound_manifest) + b"\n", mode=0o400)
        report = verified.report
    except BaseException as error:
        report = getattr(error, "report", {})
        if not validate_build_dependency_report(report) or report.get("build_dependency_status") != "failed":
            report = VMCandidateBuildError({"build_failure_code": "build_preflight_unproven"}).report
        atomic_write(run_dir / "build-dependencies.json", canonical_json({"checked_at": int(time.time()), **report}) + b"\n")
        state.transition("vm_validate", "failed", report)
        logger.emit(stage="build_dependencies", script="release.cli", event="stage_failed", message="VM build dependencies check failed", level="error", exit_code=1, details=report)
        raise
    atomic_write(run_dir / "build-dependencies.json", canonical_json({"checked_at": int(time.time()), **report}) + b"\n")
    logger.emit(stage="build_dependencies", script="release.cli", event="stage_finished", message="VM build dependencies verified", exit_code=0, details=report)
    return bound_manifest


def _classify_recovery(
    commit: str,
    production_snapshot: dict,
    migration_catalog: list[dict[str, str]],
    requested_mode: str,
) -> dict:
    base_commit = production_snapshot.get("production_current_commit_sha") or None
    report = classify_recovery_gate(WORKSPACE, base_commit, commit)
    plan = plan_migrations(migration_catalog, production_snapshot.get("schema_migrations", []))
    if plan.get("pending"):
        report = require_specialized(report, "pending_migrations")
    if requested_mode == "full":
        report = require_full(report)
    elif requested_mode != "auto":
        raise ValueError("recovery Gate mode must be auto or full")
    return report


def _recovery_gate_report(
    commit: str,
    production_snapshot: dict,
    migration_catalog: list[dict[str, str]],
    requested_mode: str = "auto",
    full_recovery_evidence: str | None = None,
    *, profile: str | None = None, register: bool = True, expected_digest: str | None = None,
    blue_green: bool = False,
) -> dict:
    from .backup_keys import reviewed_recipient
    from .recovery_evidence import EvidenceLedger, select_release_review

    report = _classify_recovery(commit, production_snapshot, migration_catalog, requested_mode)
    if blue_green and report["mode"] == "fast":
        report = require_specialized(report, "blue_green_old_image")
    selection = select_release_review(report, workspace=WORKSPACE, profile=profile,
                                      image_id=production_snapshot.get("current_image_id", ""),
                                      explicit_path=full_recovery_evidence)
    if selection is None:
        assert_release_allowed(report)
        if expected_digest is not None:
            raise RuntimeError("Full DR evidence missing after preflight")
        return report
    report, verified = selection
    if expected_digest is not None and verified.evidence_sha256 != expected_digest:
        raise RuntimeError("Full DR evidence changed after preflight")
    reviewed_recipient(report)
    ledger_path = (RUN_ROOT / ".full-recovery-evidence").absolute()
    if register:
        ledger_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        ledger = EvidenceLedger(ledger_path)
        try:
            ledger.register(verified)
        except RuntimeError:
            ledger.read_registered(verified)
    elif os.path.lexists(ledger_path / (verified.drill_id + ".json")):
        EvidenceLedger(ledger_path).read_registered(verified)
    return report


def preflight_recovery(args: argparse.Namespace, doctor: ReleaseDoctor, manifest: dict, run_dir: Path) -> None:
    from .production_snapshot import snapshot_script

    if 'online_migration' in manifest and not getattr(args, 'recovery_release_id', None):
        eligibility = doctor._run_racknerd_readonly(blue_green_preflight_script(run_dir.name), {'blue_green_ready'}, timeout=90)
        if eligibility.get('blue_green_ready') != 'true':
            raise RuntimeError('蓝绿暂停，活动槽身份、探针或旧镜像重启挂载未通过。请单独评估停机引导。')
    observed = doctor._run_racknerd_readonly(snapshot_script(), {"snapshot_b64"}, timeout=120)
    snapshot = decode_snapshot(observed["snapshot_b64"])
    if billing_baseline.selection(manifest):
        billing_baseline.check_source(snapshot.get("production_current_commit_sha", ""))
        plan = plan_migrations(manifest["migration_catalog"], snapshot["schema_migrations"])
        if plan.get("pending") != [] or plan.get("existing_checksums_verified") is not True:
            raise RuntimeError("billing database baseline requires a verified empty migration plan")
    explicit = getattr(args, "full_recovery_evidence", None)
    report = _recovery_gate_report(args.commit, snapshot, manifest["migration_catalog"],
                                   getattr(args, "recovery_gate_mode", "auto"), explicit,
                                   profile=args.profile, register=False, blue_green="online_migration" in manifest)
    if report.get("schema") == 2:
        if explicit is None:
            path = run_dir / "full-recovery-evidence.json"
            if os.path.lexists(path):
                raise RuntimeError("release Full DR copy already exists")
            atomic_write(path, canonical_json(report["full_recovery_evidence"]), mode=0o400)
            args.full_recovery_evidence = str(path)
        args.recovery_evidence_sha256 = report["evidence_sha256"]


def recovery_review_scope(args: argparse.Namespace) -> None:
    """Derive an external review's scope without preparing or changing production."""
    from .migration_planner import discover_migration_catalog
    from .recovery_evidence import derive_expected_scope
    doctor = ReleaseDoctor(args.profile, args.commit)
    recovery_release_id = getattr(args, "recovery_release_id", None)
    recovery = {} if recovery_release_id is None else {"recovery_release_id": recovery_release_id}
    observed = doctor.run(("racknerd",), require_ingress_policy=False, **recovery)
    snapshot = decode_snapshot(observed["production_snapshot_b64"])
    report = _classify_recovery(args.commit, snapshot, discover_migration_catalog(WORKSPACE, args.commit), args.recovery_gate_mode)
    print(canonical_json({"report": report, "scope": derive_expected_scope(WORKSPACE, report), "production_current_image_id": observed["production_current_image_id"]}).decode("ascii"))


def _deployment_mode(args: argparse.Namespace | None = None, manifest: dict | None = None) -> str:
    for source in (vars(args) if args is not None else {}, manifest or {}):
        value = source.get("deployment_mode") or source.get("mode")
        if value in {"blue-green", "downtime"}:
            return str(value)
    raise RuntimeError("deployment mode is missing")


def resolve_deployment_mode(args: argparse.Namespace, *, interactive: bool) -> str:
    value = getattr(args, "deployment_mode", None)
    if value in DEPLOYMENT_MODES:
        return str(value)
    if value is not None:
        raise RuntimeError("unsupported deployment mode")
    if interactive and sys.stdin.isatty() and sys.stdout.isatty():
        print("请选择生产部署模式：", file=sys.stderr)
        print("1. 蓝绿无感切换", file=sys.stderr)
        print("2. 简单停机更新", file=sys.stderr)
        selected = input("输入 1 或 2: ").strip()
        if selected == "1":
            return "blue-green"
        if selected == "2":
            return "downtime"
        raise RuntimeError("deployment mode selection was cancelled")
    raise RuntimeError("non-interactive production release requires --mode blue-green|downtime")


def _event_logger(run_dir: Path, identifier: str, mode: str) -> JSONLEventLogger:
    return JSONLEventLogger(run_dir / "logs" / "events.jsonl", EventContext(identifier, mode, "local"))


def _parse_since(value: str) -> timedelta:
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if len(value) < 2 or value[-1].lower() not in units:
        raise argparse.ArgumentTypeError("since must use s, m, h or d, for example 30m")
    try:
        amount = int(value[:-1])
    except ValueError as exc:
        raise argparse.ArgumentTypeError("since must be an integer duration") from exc
    if amount < 0:
        raise argparse.ArgumentTypeError("since must not be negative")
    return timedelta(seconds=amount * units[value[-1].lower()])


def emit_progress(message: str) -> None:
    try:
        print(message, flush=True)
    except BrokenPipeError:
        pass


def release_id(profile: str, commit: str) -> str:
    return f"{profile}-{commit[:12]}-{int(time.time())}-{secrets.token_hex(4)}"


def _copy_remote_file_via_local(
    runner,
    *,
    source_name: str,
    source_path: str,
    target_name: str,
    target_path: str,
    expected_sha256: str,
    staging_root: Path,
    label: str,
) -> None:
    """Copy a large remote asset through local disk with independent SFTP legs.

    ``SSHRunner.copy_file_between`` streams one 1 MiB block synchronously from
    one SFTP connection into another.  For large recovery artifacts this makes
    the controller wait on both links for every block.  Large downloads use
    eight independently resumable SFTP parts and large uploads use the same
    part layout, followed by atomic assembly at the destination.  Small
    control assets stay on a single connection.  The plaintext staging file
    is kept under the release workspace only for the duration of the two
    transfers and is removed on every exit path.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise RuntimeError(f"{label} expected checksum is invalid")
    staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if staging_root.is_symlink() or not staging_root.is_dir():
        raise RuntimeError(f"{label} staging root is unsafe")
    staging_root.chmod(0o700)
    with tempfile.TemporaryDirectory(prefix=f".{label}-", dir=staging_root) as temporary:
        local_path = Path(temporary) / Path(source_path).name
        runner.download_file(source_name, source_path, local_path)
        if not local_path.is_file() or local_path.is_symlink():
            raise RuntimeError(f"{label} local staging file is invalid")
        if sha256_file(local_path) != expected_sha256:
            raise RuntimeError(f"{label} local checksum mismatch")
        runner.upload_file(target_name, local_path, target_path, 0o400)
    try:
        staging_root.rmdir()
    except OSError:
        # A concurrent diagnostic must not make a verified transfer fail;
        # the release cleanup path still removes the bounded staging root.
        pass


def prepare_pre_gate_inputs(runner, identifier: str, image_id: str) -> tuple[Path, str, str]:
    """Create a production restore point and transfer it to the VM."""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise RuntimeError("production image ID is invalid")
    rack_dir = runner.create_temp_dir("racknerd", "/opt/sub2api/releases", "pre-gate")
    vm_dir = runner.create_temp_dir("local_vm", "/opt/sub2api-deploy/release-input", "pre-gate")
    script_path = SCRIPTS_ROOT / "maintenance" / "release" / "pre-gate-snapshot.sh"
    remote_script = f"{rack_dir}/pre-gate-snapshot.sh"
    rack_recovery = f"{rack_dir}/production-recovery.tar"
    rack_image = f"{rack_dir}/production-current-image.tar.gz"
    vm_recovery = f"{vm_dir}/production-recovery.tar"
    vm_image = f"{vm_dir}/production-current-image.tar.gz"
    descriptor_path = RUN_ROOT / f".{identifier}.pre-gate-input.json"
    staging_root = RUN_ROOT / f".{identifier}.pre-gate-transfer"
    try:
        runner.upload_file("racknerd", script_path, remote_script, 0o700)
        values = runner.run(
            "racknerd",
            f"OUTPUT_DIR={shlex.quote(rack_dir)} EXPECTED_IMAGE_ID={shlex.quote(image_id)} {shlex.quote(remote_script)}",
            {"production_image_id", "recovery_sha256", "compatibility_sha256", "restore_points_verified"},
            timeout=3600,
        ).values
        if values["production_image_id"] != image_id or values["restore_points_verified"] != "true":
            raise RuntimeError("pre-Gate production restore point identity is invalid")
        _copy_remote_file_via_local(
            runner,
            source_name="racknerd",
            source_path=rack_recovery,
            target_name="local_vm",
            target_path=vm_recovery,
            expected_sha256=values["recovery_sha256"],
            staging_root=staging_root,
            label="production-recovery",
        )
        _copy_remote_file_via_local(
            runner,
            source_name="racknerd",
            source_path=rack_image,
            target_name="local_vm",
            target_path=vm_image,
            expected_sha256=values["compatibility_sha256"],
            staging_root=staging_root,
            label="production-image",
        )
        verified = runner.run(
            "local_vm",
            f"set -Eeuo pipefail; recovery_sha=$(sha256sum {shlex.quote(vm_recovery)} | awk '{{print $1}}') || exit $?; test \"$recovery_sha\" = {shlex.quote(values['recovery_sha256'])}; "
            f"compatibility_sha=$(sha256sum {shlex.quote(vm_image)} | awk '{{print $1}}') || exit $?; test \"$compatibility_sha\" = {shlex.quote(values['compatibility_sha256'])}; "
            "printf 'pre_gate_inputs_verified=true\\n'",
            {"pre_gate_inputs_verified"},
            timeout=600,
        ).values
        if verified["pre_gate_inputs_verified"] != "true":
            raise RuntimeError("pre-Gate VM inputs were not verified")
        descriptor = {
            "schema": 1,
            "production_image_id": image_id,
            "production_recovery_path": vm_recovery,
            "production_recovery_sha256": values["recovery_sha256"],
            "production_image_archive_path": vm_image,
            "production_image_archive_sha256": values["compatibility_sha256"],
            "restore_points_verified": True,
        }
        atomic_write(descriptor_path, canonical_json(descriptor) + b"\n", 0o400)
        return descriptor_path, rack_dir, vm_dir
    except BaseException:
        runner.run("racknerd", f"rm -rf {shlex.quote(rack_dir)} && printf 'pre_gate_input_removed=true\\n'", {"pre_gate_input_removed"})
        runner.run("local_vm", f"rm -rf {shlex.quote(vm_dir)} && printf 'pre_gate_input_removed=true\\n'", {"pre_gate_input_removed"})
        descriptor_path.unlink(missing_ok=True)
        if staging_root.exists() and not staging_root.is_symlink():
            shutil.rmtree(staging_root)
        raise


def create_vm_gate(profile_name: str, commit: str, deployment_mode: str, identifier: str | None = None, acquire_lock: bool = True, production_current_image_id: str | None = None, production_snapshot: dict | None = None, pre_gate_input: Path | None = None, recovery_gate: dict | None = None) -> Path:
    # Historical profiles remain constructible for audit/old-package checks;
    # ProductionRelease rejects their Gate v1 documents for new publishing.
    profile = get_profile(profile_name)
    preallocated = identifier is not None
    identifier = identifier or release_id(profile_name, commit)
    run_dir = RUN_ROOT / identifier
    manifest_path = run_dir / "manifest.json"
    production_snapshot_path = run_dir / "production-snapshot.json"
    pre_gate_input_path = run_dir / "pre-gate-input.json"
    state_path = run_dir / "state.json"
    gate_path = run_dir / "gate"
    if run_dir.exists() or run_dir.is_symlink():
        if not preallocated or not run_dir.is_dir() or run_dir.is_symlink():
            raise RuntimeError("release directory already exists or is unsafe")
        if not manifest_path.is_file() or manifest_path.is_symlink() or not state_path.is_file() or state_path.is_symlink():
            raise RuntimeError("preallocated release state is incomplete or unsafe")
    else:
        run_dir.mkdir(parents=True, mode=0o700)
    if manifest_path.exists():
        manifest = json.loads(read_replaceable_text(manifest_path))
        if manifest.get("release_id") != identifier or manifest.get("commit_sha") != commit or manifest.get("profile") != profile_name:
            raise RuntimeError("release manifest identity does not match worker")
    else:
        manifest = create_manifest(commit, profile, identifier, deployment_mode, production_current_image_id)
        write_manifest_once(manifest_path, manifest)
    if production_current_image_id is not None and manifest.get("schema") == 2:
        if production_snapshot is None:
            raise RuntimeError("Gate v2 production snapshot is missing")
        production_snapshot = dict(production_snapshot)
        production_snapshot["plan"] = plan_migrations(
            manifest.get("migration_catalog", []),
            production_snapshot.get("schema_migrations", []),
        )
        snapshot_digest = snapshot_sha256(production_snapshot)
        snapshot_bytes = canonical_json(production_snapshot) + b"\n"
        if production_snapshot_path.exists() or production_snapshot_path.is_symlink():
            if not production_snapshot_path.is_file() or production_snapshot_path.is_symlink():
                raise RuntimeError("Gate v2 production snapshot path is unsafe")
            if production_snapshot_path.read_bytes() != snapshot_bytes:
                raise RuntimeError("immutable production snapshot differs from release workspace")
        else:
            atomic_write(production_snapshot_path, snapshot_bytes, 0o400)
        recovery_gate = recovery_gate or unproven_report(commit)
        gate_mode = str(recovery_gate.get("mode", ""))
        if gate_mode in {"specialized", "full"}:
            if pre_gate_input is None or not pre_gate_input.is_file() or pre_gate_input.is_symlink():
                raise RuntimeError("recovery Gate pre-Gate restore input is missing")
            if pre_gate_input_path.exists() or pre_gate_input_path.is_symlink():
                raise RuntimeError("recovery Gate pre-Gate restore input path is unsafe")
            shutil.copyfile(pre_gate_input, pre_gate_input_path)
        elif gate_mode != "fast":
            raise RuntimeError("Gate v2 recovery classification is missing or invalid")
        manifest = bind_production_snapshot(manifest, production_current_image_id, snapshot_digest, recovery_gate)
        atomic_write(manifest_path, canonical_json(manifest) + b"\n", 0o600)
    if manifest.get("deployment_mode") != deployment_mode:
        raise RuntimeError("immutable manifest deployment mode does not match")
    logger = _event_logger(run_dir, identifier, _deployment_mode(manifest=manifest))
    if gate_path.exists() or gate_path.is_symlink():
        raise RuntimeError("Gate output path already exists or is unsafe")
    state = RunState.load(state_path) if state_path.exists() else RunState.create(state_path, identifier)
    if state.value.get("schema") != 1 or state.value.get("release_id") != identifier:
        raise RuntimeError("release state identity does not match worker")
    emit_progress(f"release_id={identifier} stage=vm_validate status=running")
    logger.emit(stage="vm_validate", script="release.cli", event="stage_started", message="VM validation started")
    lock = RunLock(RUN_ROOT / ".release.lock") if acquire_lock else None
    if lock:
        lock.__enter__()
    try:
        state.transition("vm_validate", "running")
        command = [sys.executable, "-m", "release.vm_validate", "--manifest", str(manifest_path), "--output", str(gate_path)]
        try:
            child_env = os.environ.copy()
            child_env["PYTHONUNBUFFERED"] = "1"
            child_env["SUB2API_RELEASE_ID"] = identifier
            child_env["SUB2API_DEPLOYMENT_MODE"] = deployment_mode
            child_env["SUB2API_EVENT_LOG"] = str(run_dir / "logs" / "events.jsonl")
            run_release_child("vm_validate", run_hidden, command, cwd=SCRIPTS_ROOT, env=child_env)
            verify_gate(gate_path, TRUSTED_VM_PUBLIC_KEY, profile_name, accepted_schemas=frozenset({2}))
        except BaseException as error:
            try:
                state.transition("vm_validate", "failed")
                logger.emit(
                    stage="vm_validate", script="release.cli", event="stage_failed",
                    message="VM validation failed", level="error", exit_code=getattr(error, "returncode", 1),
                    details=failure_details(error),
                )
            except Exception as secondary:
                preserve_secondary(error, secondary, "record_vm_failure")
            raise
        state.transition("vm_validate", "verified", {"gate_dir": str(gate_path)})
        logger.emit(stage="vm_validate", script="release.cli", event="stage_finished", message="VM validation verified", exit_code=0)
    finally:
        pre_gate_input_path.unlink(missing_ok=True)
        if lock:
            lock.__exit__(None, None, None)
    return gate_path


def vm_validate(args: argparse.Namespace) -> None:
    deployment_mode = resolve_deployment_mode(args, interactive=False)
    profile = get_profile(args.profile)
    if profile.get("gate_schema") != 2:
        raise RuntimeError("new VM Gate generation only accepts Gate v2 profiles")
    recovery_release_id = getattr(args, "recovery_release_id", None)
    boot_stopped_recovery_vm = getattr(args, "boot_stopped_recovery_vm", False)
    if boot_stopped_recovery_vm and recovery_release_id is None:
        raise RuntimeError("stopped recovery VM requires the original release ID")

    identifier = release_id(args.profile, args.commit)
    run_dir = RUN_ROOT / identifier
    if run_dir.exists() or run_dir.is_symlink():
        raise RuntimeError("release directory already exists or is unsafe")
    run_dir.mkdir(parents=True, mode=0o700)
    initial_manifest = create_manifest(args.commit, profile, identifier, deployment_mode)
    write_manifest_once(run_dir / "manifest.json", initial_manifest)
    state = RunState.create(run_dir / "state.json", identifier)
    logger = _event_logger(run_dir, identifier, deployment_mode)
    emit_progress(f"release_id={identifier} stage=vm_preflight status=running")
    logger.emit(stage="vm_preflight", script="release.cli", event="stage_started", message="VM Gate v2 preflight started")

    rack_pre_gate_dir = vm_pre_gate_dir = None
    pre_gate_input = None
    with RunLock(RUN_ROOT / ".release.lock"), ExitStack() as admission:
        try:
            state.transition("vm_preflight", "running")
            doctor = ReleaseDoctor(args.profile, args.commit)
            doctor.run(("local",))
            if initial_manifest.get("schema") == 2:
                preflight_recovery(args, doctor, initial_manifest, run_dir)
            if boot_stopped_recovery_vm:
                admission.enter_context(recovery_vm_guard(recovery_release_id, stopped_helper_dir=run_dir))
            elif recovery_release_id is not None:
                admission.enter_context(recovery_vm_guard(recovery_release_id))
            else:
                admission.enter_context(vm_guard())
            runner = doctor._ssh()
            if capacity_v1(initial_manifest):
                verify_managed_backup_capacity(runner, doctor.environment)
            install_vm_validator(runner)
            ensure_backup_capacity(runner, doctor.environment, profile["minimum_backup_free_bytes"], run_dir, identifier,
                                   **({"fixed_reserve": True} if capacity_v1(initial_manifest) else {}))
            doctor.run(("vm", "dmit", "backup"))
            if recovery_release_id is None:
                bootstrap = bootstrap_production(args.profile, runner)
                if 'online_migration' in initial_manifest and bootstrap.get('blue_green_ready') != 'true':
                    raise RuntimeError('蓝绿暂停，旧槽签名、共享目录或探针未通过。296 缺探针时请单独授权 deploy-downtime 引导。')
            recovery = {}
            if recovery_release_id is not None and not boot_stopped_recovery_vm:
                recovery["recovery_release_id"] = recovery_release_id
            production_doctor = doctor.run(("racknerd",), require_ingress_policy=False, **recovery)
            production_snapshot = decode_snapshot(production_doctor["production_snapshot_b64"])
            production_image_id = str(production_doctor.get("production_current_image_id", ""))
            manifest_path = run_dir / "manifest.json"
            current_manifest = json.loads(read_replaceable_text(manifest_path))
            recovery_gate = _recovery_gate_report(
                args.commit,
                production_snapshot,
                current_manifest.get("migration_catalog", []),
                getattr(args, "recovery_gate_mode", "auto"),
                getattr(args, "full_recovery_evidence", None),
                profile=args.profile, expected_digest=getattr(args, "recovery_evidence_sha256", None),
                blue_green="online_migration" in current_manifest,
            )
            current_manifest, production_snapshot = _bind_preflight_snapshot(current_manifest, production_snapshot, production_image_id, recovery_gate, run_dir)
            doctor.check_peak_capacity(run_dir, identifier, recovery_gate["mode"])
            current_manifest = _check_build_dependencies(runner, current_manifest, run_dir, logger)
            if recovery_gate["mode"] != "fast":
                pre_gate_input, rack_pre_gate_dir, vm_pre_gate_dir = prepare_pre_gate_inputs(
                    runner,
                    identifier,
                    production_image_id,
                )
            logger.emit(stage="vm_preflight", script="release.cli", event="stage_finished", message="VM Gate v2 preflight verified", exit_code=0)
            gate = create_vm_gate(
                args.profile,
                args.commit,
                deployment_mode,
                identifier=identifier,
                acquire_lock=False,
                production_current_image_id=production_image_id,
                production_snapshot=production_snapshot,
                pre_gate_input=pre_gate_input,
                recovery_gate=recovery_gate,
            )
        except BaseException as error:
            latest_state = RunState.load(state.path)
            if latest_state.value.get("status") not in TERMINAL_STATES:
                latest_state.transition("vm_preflight", "failed")
            logger.emit(
                stage="vm_preflight",
                script="release.cli",
                event="stage_failed",
                message="VM Gate v2 preflight failed",
                level="error",
                exit_code=getattr(error, "returncode", 1),
                details={"error_type": type(error).__name__},
            )
            raise
        finally:
            if rack_pre_gate_dir and vm_pre_gate_dir and pre_gate_input:
                runner.run("racknerd", f"rm -rf {shlex.quote(rack_pre_gate_dir)} && printf 'pre_gate_input_removed=true\\n'", {"pre_gate_input_removed"})
                runner.run("local_vm", f"rm -rf {shlex.quote(vm_pre_gate_dir)} && printf 'pre_gate_input_removed=true\\n'", {"pre_gate_input_removed"})
                pre_gate_input.unlink(missing_ok=True)
    print(f"gate={gate}")


def _foreground_release(args, run_dir, manifest):
    from . import supervisor
    from .doctor import ensure_version_watchdog

    identifier = manifest['release_id']
    if (Path(args.gate).resolve() != run_dir / 'gate' or manifest.get('vm_lifecycle_mode') != 'unmanaged'
            or manifest.get('launch_mode') != 'foreground' or supervisor._read_json(run_dir / 'manifest.json', required=True) != manifest
            or any(os.path.lexists(run_dir / name) for name in ('runner.json', 'release-state.json', 'vm-lifecycle.json',
                        'runner-terminal-receipt.json', 'gate/production-result.json', 'finalization-result.json'))):
        raise RuntimeError('foreground release requires an unused standalone Gate and original run directory')
    state = supervisor._read_json(run_dir / 'state.json', required=True) or {}
    token = supervisor.process_identity(os.getpid())
    if not token or state.get('release_id') != identifier or state.get('stage') != 'vm_validate' or state.get('status') != 'verified':
        raise RuntimeError('foreground release VM validation or process identity is missing')
    now = int(time.time())
    supervisor._write_json(run_dir / 'runner.json', dict(schema=1, release_id=identifier, profile=args.profile,
        commit=manifest['commit_sha'], pid=os.getpid(), process_token=token, status='running', exit_code=None,
        started_at=now, updated_at=now, runner_sha256=manifest['runner_sha256'], deployment_mode=manifest['deployment_mode'],
        terminal_receipt_schema=1))
    try:
        release(args, acquire_lock=False, foreground=True)
        supervisor._verified_evidence_view(identifier)
        ssh = supervisor.SSHRunner(require_environment=True)
        ensure_version_watchdog(ssh, args.profile, manifest['deployment_mode'])
        ReleaseDoctor(args.profile, manifest['commit_sha'], runner=ssh).run()
    except BaseException:
        supervisor._update_runner(run_dir, status='failed', exit_code=1)
        raise
    terminal = supervisor._update_runner(run_dir, status='verified', exit_code=0)
    supervisor.publish_terminal_receipt(run_dir, terminal, canonical_json(terminal) + b'\n')


def release(args: argparse.Namespace, acquire_lock: bool = True, *, foreground: bool = False) -> None:
    gate_dir = Path(args.gate).resolve()
    document = verify_gate(gate_dir, TRUSTED_VM_PUBLIC_KEY, args.profile, accepted_schemas=frozenset({2}))
    billing_baseline.check_selection(document["manifest"], getattr(args, billing_baseline.FIELD, None))
    assert_release_allowed(document["manifest"].get("recovery_gate"))
    identifier = document["manifest"]["release_id"]
    run_dir = RUN_ROOT / identifier
    if int(args.profile) >= 297 and not foreground:
        manifest = document['manifest']
        if acquire_lock:
            with RunLock(RUN_ROOT / '.release.lock'), vm_guard():
                try:
                    return _foreground_release(args, run_dir, manifest)
                finally:
                    if (run_dir / 'runner.json').exists() and manifest.get('launch_mode') == 'foreground':
                        publish_report(run_dir, error=sys.exc_info()[1], failed_stage='production_release')
        if manifest.get('launch_mode') == 'foreground':
            return _foreground_release(args, run_dir, manifest)
        if manifest.get('launch_mode') != 'worker' or manifest.get('vm_lifecycle_mode') not in ('managed', 'unmanaged'):
            raise RuntimeError('signed launch mode is missing')
    logger = _event_logger(run_dir, identifier, _deployment_mode(args, document.get("manifest")))
    state_path = run_dir / "release-state.json"
    state = RunState.load(state_path) if state_path.exists() else RunState.create(state_path, identifier)
    lock = RunLock(RUN_ROOT / ".release.lock") if acquire_lock else None
    if lock:
        lock.__enter__()
    try:
        state.transition("production_release", "running")
        logger.emit(stage="production_release", script="release.cli", event="stage_started", message="Production release started")
        command = [sys.executable, "-m", "release.production", "--gate", str(gate_dir), "--profile", args.profile]
        try:
            child_env = os.environ.copy()
            child_env["PYTHONUNBUFFERED"] = "1"
            run_release_child("production_release", run_hidden, command, cwd=SCRIPTS_ROOT, env=child_env)
        except BaseException as error:
            result_path = gate_dir / "production-result.json"
            failure_status = "blocked_reconciliation"
            try:
                result = json.loads(read_replaceable_text(result_path)) if result_path.exists() else {}
                if result.get("release_id") == identifier and result.get("status") in {"failed", "recovered"}:
                    failure_status = result["status"]
            except Exception as secondary:
                preserve_secondary(error, secondary, "read_production_failure")
            try:
                state.transition("production_release", failure_status)
                logger.emit(
                    stage="production_release", script="release.cli", event="stage_failed",
                    message="Production release failed", level="error", exit_code=getattr(error, "returncode", 1),
                    details={**failure_details(error), "failure_status": failure_status},
                )
            except Exception as secondary:
                preserve_secondary(error, secondary, "record_production_failure")
            raise
        state.transition("production_release", "verified")
        logger.emit(stage="production_release", script="release.cli", event="stage_finished", message="Production release verified", exit_code=0)
    finally:
        if acquire_lock and gate_dir == run_dir / "gate":
            publish_report(run_dir, error=sys.exc_info()[1], failed_stage="production_release")
        if lock:
            lock.__exit__(None, None, None)


def deploy_head(args: argparse.Namespace) -> int:
    from .observer import deploy_follow

    get_release_profile(args.profile)
    head = validate_commit(_git_output(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=WORKSPACE, text=True).strip())
    if args.commit is not None and validate_commit(args.commit) != head:
        raise RuntimeError(f"{args.deployment_mode} target must be the checked-out HEAD")
    args.commit = head
    status = deploy_follow(args)
    if status and getattr(args, "command", None) == "deploy-auto":
        print("自动发布暂停。请核对发布状态与蓝绿门禁，未自动切换到停机模式。", flush=True)
    return status


deploy_downtime = deploy_head


def deploy(args: argparse.Namespace, acquire_lock: bool = True, *, local_doctor: ReleaseDoctor | None = None) -> None:
    if acquire_lock:
        with RunLock(RUN_ROOT / ".release.lock"), vm_guard():
            return deploy(args, acquire_lock=False)
    deployment_mode = resolve_deployment_mode(args, interactive=getattr(args, "release_id", None) is None)
    lock = RunLock(RUN_ROOT / ".release.lock") if acquire_lock else None
    if lock:
        lock.__enter__()
    try:
        identifier = getattr(args, "release_id", None) or release_id(args.profile, args.commit)
        logger = _event_logger(RUN_ROOT / identifier, identifier, _deployment_mode(args)) if identifier else None
        emit_progress(f"release_profile={args.profile} release_commit={args.commit} stage=doctor status=running")
        if logger:
            logger.emit(stage="doctor", script="release.cli", event="stage_started", message="Release doctor started")
        # The worker checked this checkout under the same lock before VM startup.
        doctor = local_doctor
        fixed_reserve = False
        if doctor is None:
            doctor = ReleaseDoctor(args.profile, args.commit)
            doctor.run(("local",))
            if get_profile(args.profile).get("gate_schema") == 2:
                run_dir = RUN_ROOT / identifier
                manifest_path = run_dir / "manifest.json"
                if getattr(args, "release_id", None) is None:
                    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    manifest = create_manifest(args.commit, get_profile(args.profile), identifier, deployment_mode)
                    write_manifest_once(manifest_path, manifest)
                    RunState.create(run_dir / "state.json", identifier)
                else:
                    manifest = json.loads(read_replaceable_text(manifest_path))
                preflight_recovery(args, doctor, manifest, run_dir)
                fixed_reserve = capacity_v1(manifest)
        elif doctor.commit != args.commit or doctor.profile["name"] != args.profile:
            raise RuntimeError("local doctor does not match the worker target")
        else:
            fixed_reserve = doctor.fixed_capacity_reserve
        runner = doctor._ssh()
        if fixed_reserve:
            verify_managed_backup_capacity(runner, doctor.environment)
        install_vm_validator(runner)
        if logger:
            logger.emit(
                stage="vm_release_unit", script="release.cli", event="stage_finished",
                message="Existing VM release unit updated atomically", exit_code=0,
            )
        ensure_backup_capacity(runner, doctor.environment, get_profile(args.profile)["minimum_backup_free_bytes"],
                               RUN_ROOT / identifier, identifier, **({"fixed_reserve": True} if fixed_reserve else {}))
        doctor.run(("vm", "dmit", "backup"))
        if logger:
            logger.emit(stage="doctor", script="release.cli", event="nodes_verified", message="Local, VM, DMIT and backup checks verified")
        baseline = getattr(args, billing_baseline.FIELD, None)
        if local_doctor is not None and args.profile == "298" and deployment_mode == "downtime" and baseline is not None:
            # The worker pinned the report and checked the 296 source under the release lock.
            selected = json.loads(read_replaceable_text(RUN_ROOT / identifier / "manifest.json"))
            billing_baseline.check_selection(selected, baseline)
            bootstrap = bootstrap_production(args.profile, runner, billing_downtime=True)
        else:
            bootstrap = bootstrap_production(args.profile, runner)
        if int(args.profile) >= 297 and deployment_mode == 'blue-green' and bootstrap.get('blue_green_ready') != 'true':
            raise RuntimeError('蓝绿暂停，旧槽签名、共享目录或探针未通过。296 缺探针时请单独授权 deploy-downtime 引导。')
        if logger:
            logger.emit(stage="bootstrap_production", script="release.cli", event="stage_finished", message="Production bootstrap verified", exit_code=0)
        production_doctor = doctor.run(("racknerd",), require_ingress_policy=False)
        profile_for_deploy = get_profile(args.profile)
        pre_gate_input = None
        rack_pre_gate_dir = vm_pre_gate_dir = None
        if profile_for_deploy.get("gate_schema") == 2:
            production_snapshot = decode_snapshot(production_doctor["production_snapshot_b64"])
            manifest_path = RUN_ROOT / identifier / "manifest.json"
            current_manifest = json.loads(read_replaceable_text(manifest_path))
            billing_baseline.check_selection(current_manifest, getattr(args, billing_baseline.FIELD, None))
            recovery_gate = _recovery_gate_report(
                args.commit,
                production_snapshot,
                current_manifest.get("migration_catalog", []),
                getattr(args, "recovery_gate_mode", "auto"),
                getattr(args, "full_recovery_evidence", None),
                profile=args.profile, expected_digest=getattr(args, "recovery_evidence_sha256", None),
                blue_green="online_migration" in current_manifest,
            )
            current_manifest, production_snapshot = _bind_preflight_snapshot(current_manifest, production_snapshot, str(production_doctor.get("production_current_image_id", "")), recovery_gate, RUN_ROOT / identifier)
            doctor.check_peak_capacity(RUN_ROOT / identifier, identifier, recovery_gate["mode"])
            current_manifest = _check_build_dependencies(runner, current_manifest, RUN_ROOT / identifier, logger)
            if recovery_gate["mode"] != "fast":
                pre_gate_input, rack_pre_gate_dir, vm_pre_gate_dir = prepare_pre_gate_inputs(
                    runner,
                    identifier,
                    str(production_doctor.get("production_current_image_id", "")),
                )
        else:
            production_snapshot = None
            recovery_gate = None
        if logger:
            logger.emit(stage="doctor", script="release.cli", event="stage_finished", message="Production doctor verified", exit_code=0)
        try:
            gate = create_vm_gate(args.profile, args.commit, deployment_mode, identifier=identifier, acquire_lock=False, production_current_image_id=production_doctor.get("production_current_image_id"), production_snapshot=production_snapshot, pre_gate_input=pre_gate_input, recovery_gate=recovery_gate)
        finally:
            if rack_pre_gate_dir and vm_pre_gate_dir and pre_gate_input:
                runner.run("racknerd", f"rm -rf {shlex.quote(rack_pre_gate_dir)} && printf 'pre_gate_input_removed=true\\n'", {"pre_gate_input_removed"})
                runner.run("local_vm", f"rm -rf {shlex.quote(vm_pre_gate_dir)} && printf 'pre_gate_input_removed=true\\n'", {"pre_gate_input_removed"})
                pre_gate_input.unlink(missing_ok=True)
        release(argparse.Namespace(gate=str(gate), profile=args.profile, deployment_mode=deployment_mode,
                                   billing_database_baseline_sha256=getattr(args, billing_baseline.FIELD, None)),
                acquire_lock=False)
    except BaseException as error:
        if "logger" in locals() and logger:
            try:
                logger.emit(
                    stage="orchestration", script="release.cli", event="deploy_failed", message="Release orchestration failed",
                    level="error", exit_code=getattr(error, "returncode", 1), details=failure_details(error),
                )
            except Exception as secondary:
                preserve_secondary(error, secondary, "log_deploy_failure")
        raise
    finally:
        if not getattr(args, "release_id", None) and "identifier" in locals():
            publish_report(RUN_ROOT / identifier, error=sys.exc_info()[1])
        if lock:
            lock.__exit__(None, None, None)
    emit_progress(f"release=verified gate={gate}")


def status(args: argparse.Namespace) -> None:
    from .supervisor import print_status

    print_status(args.release_id)


def logs(args: argparse.Namespace) -> None:
    from .supervisor import print_logs

    print_logs(args)


def bootstrap(args: argparse.Namespace) -> None:
    bootstrap_trust()
    print("trust_bootstrap=verified")


def doctor(args: argparse.Namespace) -> None:
    nodes = NODES if args.node == "all" else (args.node,)
    evidence = ReleaseDoctor(args.profile, args.commit).run(nodes)
    print(" ".join(f"{key}={value}" for key, value in evidence.items()))


def production_bootstrap(args: argparse.Namespace) -> None:
    evidence = bootstrap_production(args.profile)
    print(" ".join(f"{key}={value}" for key, value in evidence.items()))


def vm_only_validate_command(args: argparse.Namespace) -> None:
    from .vm_only import vm_only_validate

    with RunLock(RUN_ROOT / ".release.lock"), vm_guard():
        gate = vm_only_validate(args)
    print(f"gate={gate}")


def vm_only_switch_command(args: argparse.Namespace) -> None:
    from .vm_only import vm_only_switch

    with RunLock(RUN_ROOT / ".release.lock"), vm_guard():
        vm_only_switch(args)
    print("switch=verified")


def production_cleanup(args: argparse.Namespace) -> None:
    from .production_cleanup import cleanup_production

    evidence = cleanup_production(
        args.release_id, args.mode, args.plan_sha256, capture_sessions=args.capture_session,
        **({"details": True} if args.details else {}),
    )
    print(" ".join(f"{key}={value}" for key, value in sorted(evidence.items())))


def production_duplicate_cleanup(args: argparse.Namespace) -> None:
    from .production_duplicate_cleanup import cleanup_production_duplicates

    evidence = cleanup_production_duplicates(args.mode, args.plan_sha256, args.cutoff_epoch)
    print(" ".join(f"{key}={value}" for key, value in sorted(evidence.items())))


def production_recovery_retention_cleanup(args: argparse.Namespace) -> None:
    from .production_recovery_retention import cleanup_production_recovery_points

    evidence = cleanup_production_recovery_points(
        args.mode,
        args.plan_sha256,
        getattr(args, "cutoff_epoch", None),
    )
    print(" ".join(f"{key}={value}" for key, value in sorted(evidence.items())))


_RETENTION_RELEASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,127}$")


def _retention_read_json(path: Path) -> dict:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return {}
        value = json.loads(read_replaceable_text(path, max_bytes=2 * 1024 * 1024))
    except (OSError, UnicodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _local_retention_records() -> list[ReleaseLogRecord]:
    records: list[ReleaseLogRecord] = []
    if not RUN_ROOT.exists() or RUN_ROOT.is_symlink():
        return records
    for run_dir in sorted(RUN_ROOT.iterdir(), key=lambda item: item.name):
        if not run_dir.is_dir() or run_dir.is_symlink() or not _RETENTION_RELEASE_ID.fullmatch(run_dir.name):
            continue
        logs_dir = run_dir / "logs"
        if logs_dir.is_symlink():
            # An unsafe log path is retained by the unknown status branch.
            logs_path = logs_dir
        else:
            logs_path = logs_dir
        manifest = _retention_read_json(run_dir / "manifest.json")
        runner = _retention_read_json(run_dir / "runner.json")
        state = _retention_read_json(run_dir / "release-state.json")
        production = _retention_read_json(run_dir / "gate" / "production-result.json")
        created_raw = manifest.get("created_at")
        try:
            created = datetime.fromtimestamp(int(created_raw), tz=timezone.utc)
        except (TypeError, ValueError, OSError, OverflowError):
            created = datetime.fromtimestamp(int(run_dir.stat().st_mtime), tz=timezone.utc)
        runner_status = str(runner.get("status") or "unknown").lower()
        status = str(production.get("status") or state.get("status") or runner_status).lower()
        active = runner_status in {"starting", "waiting_for_lock", "running"}
        recovered_marker = run_dir / ".recovered"
        reconciliation = status in {"blocked_reconciliation", "reconciliation"}
        if production.get("stage") in {"recovered", "recovered_after_interruption", "recovered_after_coordinated_restore"}:
            reconciliation = True
        if logs_dir.is_symlink() or (logs_dir.exists() and not logs_dir.is_dir()):
            status = "unknown"
        records.append(
            ReleaseLogRecord(
                release_id=run_dir.name,
                path=logs_path,
                created_at=created,
                status=status,
                active=active,
                has_recovery_point=recovered_marker.exists() or status in {"recovered", "recovery"},
                has_reconciliation_evidence=reconciliation,
            )
        )
    verified = [record for record in records if record.status in {"verified", "success", "completed", "production_verified"}]
    if verified:
        current = max(verified, key=lambda record: (record.created_at, record.release_id))
        records = [replace(record, current_baseline=True) if record.release_id == current.release_id else record for record in records]
    return records


def _retention_plan_from_document(document: dict) -> tuple[dict, datetime]:
    generated_at = document.get("generated_at")
    if not isinstance(generated_at, str):
        raise RuntimeError("retention plan generated_at is missing")
    try:
        generated = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise RuntimeError("retention plan generated_at is invalid") from error
    if generated.tzinfo is None:
        raise RuntimeError("retention plan generated_at has no timezone")
    return document, generated.astimezone(timezone.utc)


def retention(args: argparse.Namespace) -> None:
    plan_path = RUN_ROOT / ".retention-plan.json"
    if args.mode == "dry-run":
        plan = build_retention_plan(
            _local_retention_records(),
            success_retention_days=args.success_retention_days,
            keep_recent=args.keep_recent,
        )
        atomic_write(plan_path, canonical_json(plan.document()) + b"\n", 0o600)
        print(canonical_json(plan.document()).decode("ascii"))
        return
    if args.plan_sha256 is None:
        raise RuntimeError("retention apply requires --plan-sha256 from an unchanged dry-run")
    saved = _retention_read_json(plan_path)
    if not saved or not verify_retention_plan(saved, args.plan_sha256):
        raise RuntimeError("retention plan checksum does not match the saved dry-run plan")
    saved, generated = _retention_plan_from_document(saved)
    try:
        success_days = int(saved["success_retention_days"])
        keep_recent = int(saved["keep_recent"])
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("retention plan parameters are invalid") from error
    current = build_retention_plan(
        _local_retention_records(), now=generated,
        success_retention_days=success_days, keep_recent=keep_recent,
    )
    if current.plan_sha256 != args.plan_sha256:
        raise RuntimeError("retention plan drift detected; run a new dry-run")
    deleted: list[str] = []
    for entry in current.delete:
        release_id = entry["release_id"]
        if not _RETENTION_RELEASE_ID.fullmatch(release_id):
            raise RuntimeError("retention plan contains an invalid release ID")
        candidate_run_dir = RUN_ROOT / release_id
        if candidate_run_dir.is_symlink():
            raise RuntimeError("retention target changed; run a new dry-run")
        run_dir = candidate_run_dir.resolve()
        root = RUN_ROOT.resolve()
        target_path = candidate_run_dir / "logs"
        if target_path.is_symlink():
            raise RuntimeError("retention target changed; run a new dry-run")
        target = target_path.resolve(strict=False)
        planned = Path(entry["path"]).resolve(strict=False)
        if run_dir.parent != root or target.parent != run_dir or target != planned or not target_path.is_dir():
            raise RuntimeError("retention target changed; run a new dry-run")
        shutil.rmtree(target_path)
        deleted.append(release_id)
    print(canonical_json({"schema": 1, "retention_status": "completed", "plan_sha256": args.plan_sha256, "deleted_release_ids": deleted}).decode("ascii"))


def main() -> None:
    parser = argparse.ArgumentParser(description="VM-gated Sub2API release runner")
    subparsers = parser.add_subparsers(required=True)
    bootstrap_parser = subparsers.add_parser("bootstrap-trust")
    bootstrap_parser.set_defaults(requires_deployment_environment=True, handler=bootstrap)
    production_bootstrap_parser = subparsers.add_parser("bootstrap-production")
    production_bootstrap_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    production_bootstrap_parser.set_defaults(requires_deployment_environment=True, handler=production_bootstrap)
    doctor_parser = subparsers.add_parser("doctor")
    doctor_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    doctor_parser.add_argument("--commit")
    doctor_parser.add_argument("--node", choices=("all", *NODES), default="all")
    doctor_parser.set_defaults(requires_deployment_environment=True, handler=doctor)
    review_scope_parser = subparsers.add_parser("recovery-review-scope")
    review_scope_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    review_scope_parser.add_argument("--commit", required=True)
    review_scope_parser.add_argument("--recovery-gate-mode", choices=("auto", "full"), default="auto")
    review_scope_parser.add_argument("--recovery-release-id", help="derive review scope while this verified recovery claim is retained")
    review_scope_parser.set_defaults(requires_deployment_environment=True, handler=recovery_review_scope)
    validate_parser = subparsers.add_parser("vm-validate")
    validate_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    validate_parser.add_argument("--commit", required=True)
    validate_parser.add_argument("--mode", dest="deployment_mode", choices=DEPLOYMENT_MODES, required=True)
    validate_parser.add_argument("--recovery-gate-mode", choices=("auto", "full"), default="auto")
    validate_parser.add_argument("--full-recovery-evidence", help="existing trusted signed full DR review JSON")
    validate_parser.add_argument("--recovery-release-id", help="validate a recovery helper using the idle VM retained by this release")
    validate_parser.add_argument("--boot-stopped-recovery-vm", action="store_true",
                                 help="temporarily boot a verified stopped VM retained by the recovered release")
    validate_parser.set_defaults(requires_deployment_environment=True, handler=vm_validate)
    vm_only_validate_parser = subparsers.add_parser("vm-only-validate")
    vm_only_validate_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    vm_only_validate_parser.add_argument("--commit", required=True)
    vm_only_validate_parser.set_defaults(requires_deployment_environment=True, handler=vm_only_validate_command)
    vm_only_switch_parser = subparsers.add_parser("vm-only-switch")
    vm_only_switch_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    vm_only_switch_parser.add_argument("--gate", required=True)
    vm_only_switch_parser.set_defaults(requires_deployment_environment=True, handler=vm_only_switch_command)
    deploy_parser = subparsers.add_parser("deploy")
    deploy_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    deploy_parser.add_argument("--commit", required=True)
    deploy_parser.add_argument("--mode", dest="deployment_mode", choices=DEPLOYMENT_MODES)
    deploy_parser.add_argument("--recovery-gate-mode", choices=("auto", "full"), default="auto")
    deploy_parser.add_argument("--full-recovery-evidence", help="existing trusted signed full DR review JSON")
    deploy_parser.set_defaults(requires_deployment_environment=True, handler=deploy)
    release_parser = subparsers.add_parser("release")
    release_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    release_parser.add_argument("--gate", required=True)
    release_parser.set_defaults(requires_deployment_environment=True, handler=release)
    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("release_id")
    status_parser.set_defaults(handler=status)
    logs_parser = subparsers.add_parser("logs")
    logs_parser.add_argument("release_id")
    logs_parser.add_argument("--node", choices=("local", "vm", "racknerd", "dmit", "backup", "all"), default="local")
    logs_parser.add_argument("--stage")
    logs_parser.add_argument("--level", choices=("debug", "info", "warn", "error"))
    logs_parser.add_argument("--tail", type=int, default=100)
    logs_parser.add_argument("--since", type=_parse_since)
    logs_parser.set_defaults(handler=logs)
    start_parser = subparsers.add_parser("deploy-start")
    start_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
    start_parser.add_argument("--commit", required=True)
    start_parser.add_argument("--mode", dest="deployment_mode", choices=DEPLOYMENT_MODES)
    start_parser.add_argument("--recovery-gate-mode", choices=("auto", "full"), default="auto")
    start_parser.add_argument("--full-recovery-evidence", help="existing trusted signed full DR review JSON")
    start_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["start"]).start(args))
    from .observer import deploy_follow
    for command in ("deploy-follow", "deploy-downtime", "deploy-blue-green", "deploy-auto"):
        mode = {"deploy-downtime": "downtime", "deploy-blue-green": "blue-green", "deploy-auto": "blue-green"}.get(command)
        follow_start_parser = subparsers.add_parser(command, allow_abbrev=False)
        if command == "deploy-downtime":
            follow_start_parser.add_argument("--billing-database-baseline", metavar="REPORT_JSON", type=Path,
                                              help="仅限 296 至 298 停机升级，脱敏核账报告须含发布备份，日常备份可选")
        if command == "deploy-blue-green":
            follow_start_parser.add_argument("--reissue-from", metavar="EXPIRED_RELEASE_ID", help="resume a signed expansion prefix with a fresh Gate")
        follow_start_parser.add_argument("--profile", default=CURRENT_RELEASE_PROFILE)
        follow_start_parser.add_argument("--commit", required=mode is None, help="full commit SHA (defaults to HEAD for fixed modes)")
        follow_start_parser.add_argument("--mode", dest="deployment_mode", choices=(mode,) if mode else DEPLOYMENT_MODES, default=mode)
        follow_start_parser.add_argument("--recovery-gate-mode", choices=("auto", "full"), default="auto")
        follow_start_parser.add_argument("--full-recovery-evidence", help="existing trusted signed full DR review JSON")
        follow_start_parser.add_argument("--lang", choices=("zh-CN",), default="zh-CN")
        follow_start_parser.add_argument("--heartbeat", type=int, default=60)
        follow_start_parser.set_defaults(command=command, requires_deployment_environment=True, handler=deploy_head if mode else deploy_follow)
    follow_parser = subparsers.add_parser("follow", aliases=["resume"], help="reattach to one release without starting a worker")
    follow_parser.add_argument("release_id")
    follow_parser.add_argument("--lang", choices=("zh-CN",), default="zh-CN")
    follow_parser.add_argument("--heartbeat", type=int, default=60)
    follow_parser.set_defaults(handler=lambda args: __import__("release.observer", fromlist=["follow"]).follow(args))
    wait_parser = subparsers.add_parser("wait")
    wait_parser.add_argument("release_id")
    wait_parser.add_argument("--timeout", type=int, default=0)
    wait_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["wait"]).wait(args))
    verify_parser = subparsers.add_parser("verify-result")
    verify_parser.add_argument("release_id")
    verify_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["verify_result"]).verify_result(args))
    finalization_parser = subparsers.add_parser("finalize-consumed")
    finalization_parser.add_argument("release_id")
    finalization_parser.add_argument("--preserve-running-vm", action="store_true")
    finalization_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["finalize_consumed"]).finalize_consumed(args))
    verify_recovery_parser = subparsers.add_parser("verify-recovery-result")
    verify_recovery_parser.add_argument("release_id")
    verify_recovery_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["verify_recovery_result"]).verify_recovery_result(args))
    cleanup_parser = subparsers.add_parser("cleanup-production")
    cleanup_parser.add_argument("release_id")
    cleanup_parser.add_argument("--mode", choices=("dry-run", "apply"), default="dry-run")
    cleanup_parser.add_argument("--plan-sha256")
    cleanup_parser.add_argument("--capture-session", type=Path, action="append", default=[],
                                help="completed Full DR session with verified local copies (repeatable)")
    cleanup_parser.add_argument("--details", action="store_true", help="show redacted candidate details in dry-run")
    cleanup_parser.set_defaults(requires_deployment_environment=True, handler=production_cleanup)
    duplicate_parser = subparsers.add_parser("cleanup-production-duplicate-backups", allow_abbrev=False)
    duplicate_parser.add_argument("--mode", choices=("dry-run", "apply"), default="dry-run")
    duplicate_parser.add_argument("--plan-sha256")
    duplicate_parser.add_argument("--cutoff-epoch", type=int)
    duplicate_parser.set_defaults(requires_deployment_environment=True, handler=production_duplicate_cleanup)
    recovery_retention_parser = subparsers.add_parser("cleanup-production-recovery-points")
    recovery_retention_parser.add_argument("--mode", choices=("dry-run", "apply"), default="dry-run")
    recovery_retention_parser.add_argument("--plan-sha256")
    recovery_retention_parser.add_argument("--cutoff-epoch", type=int)
    recovery_retention_parser.set_defaults(requires_deployment_environment=True, handler=production_recovery_retention_cleanup)
    retention_parser = subparsers.add_parser("retention")
    retention_parser.add_argument("--mode", choices=("dry-run", "apply"), default="dry-run")
    retention_parser.add_argument("--plan-sha256")
    retention_parser.add_argument("--success-retention-days", type=int, default=90)
    retention_parser.add_argument("--keep-recent", type=int, default=10)
    retention_parser.set_defaults(handler=retention)
    inspect_parser = subparsers.add_parser("reconcile-inspect")
    resume_blue_green_parser = subparsers.add_parser("resume-blue-green", allow_abbrev=False)
    resume_blue_green_parser.add_argument("release_id")
    resume_blue_green_parser.add_argument("--action", choices=("continue", "rollback"), required=True)
    resume_blue_green_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["resume_blue_green"]).resume_blue_green(args))
    inspect_parser.add_argument("release_id")
    inspect_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["reconcile_inspect"]).reconcile_inspect(args))
    for command, operation in (("reconcile-before-claim-preserve", "preserve"),
                               ("verify-before-claim-preserve", "verify"),
                               ("close-before-claim", "close"),
                               ("resume-before-claim", "resume")):
        before_claim = subparsers.add_parser(command, allow_abbrev=False)
        before_claim.add_argument("release_id")
        before_claim.set_defaults(requires_deployment_environment=True, before_claim_operation=operation,
                                  handler=lambda args: __import__("release.supervisor", fromlist=["before_claim"]).before_claim(args))
    preserve_parser = subparsers.add_parser("reconcile-vm-preserve")
    preserve_parser.add_argument("release_id")
    preserve_parser.add_argument("--failed-stage", choices=("pre-validator", "build-dependencies", "candidate-build", "migration-preflight"), default="pre-validator")
    preserve_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["reconcile_vm_preserve"]).reconcile_vm_preserve(args))
    failed_preserve_parser = subparsers.add_parser("reconcile-vm-failed-preserve")
    failed_preserve_parser.add_argument("release_id")
    failed_preserve_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.vm_failed_preserve", fromlist=["reconcile"]).reconcile(args))
    failed_preserve_verify_parser = subparsers.add_parser("verify-vm-failed-preserve")
    failed_preserve_verify_parser.add_argument("release_id")
    failed_preserve_verify_parser.set_defaults(requires_deployment_environment=True, verify_only=True, handler=lambda args: __import__("release.vm_failed_preserve", fromlist=["reconcile"]).reconcile(args))
    pre_gate_preserve_parser = subparsers.add_parser("reconcile-vm-pre-gate-preserve")
    pre_gate_preserve_parser.add_argument("release_id")
    pre_gate_preserve_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.vm_pre_gate_preserve", fromlist=["reconcile"]).reconcile(args))
    pre_gate_preserve_verify_parser = subparsers.add_parser("verify-vm-pre-gate-preserve")
    pre_gate_preserve_verify_parser.add_argument("release_id")
    pre_gate_preserve_verify_parser.set_defaults(requires_deployment_environment=True, verify_only=True, handler=lambda args: __import__("release.vm_pre_gate_preserve", fromlist=["reconcile"]).reconcile(args))
    full_dr_failure_parser = subparsers.add_parser("reconcile-full-dr-failure")
    full_dr_failure_parser.add_argument("--directory", required=True)
    full_dr_failure_parser.add_argument("--plan-sha256")
    full_dr_failure_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.full_recovery_cleanup", fromlist=["command"]).command(args))
    fast_fixture_parser = subparsers.add_parser("reconcile-vm-fast-fixture-preserve")
    fast_fixture_parser.add_argument("release_id")
    fast_fixture_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.vm_fast_fixture_preserve", fromlist=["reconcile"]).reconcile(args))
    fast_fixture_verify_parser = subparsers.add_parser("verify-vm-fast-fixture-preserve")
    fast_fixture_verify_parser.add_argument("release_id")
    fast_fixture_verify_parser.set_defaults(requires_deployment_environment=True, verify_only=True, handler=lambda args: __import__("release.vm_fast_fixture_preserve", fromlist=["reconcile"]).reconcile(args))
    restore_probe_parser = subparsers.add_parser("reconcile-vm-restore-probe-preserve")
    restore_probe_parser.add_argument("release_id")
    restore_probe_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.vm_restore_probe_preserve", fromlist=["reconcile"]).reconcile(args))
    restore_probe_verify_parser = subparsers.add_parser("verify-vm-restore-probe-preserve")
    restore_probe_verify_parser.add_argument("release_id")
    restore_probe_verify_parser.set_defaults(requires_deployment_environment=True, verify_only=True, handler=lambda args: __import__("release.vm_restore_probe_preserve", fromlist=["reconcile"]).reconcile(args))
    rollback_parser = subparsers.add_parser('rollback', help='resume the previous application without restoring data')
    rollback_parser.add_argument('release_id')
    rollback_parser.add_argument('--mode', choices=('recover',), default='recover')
    rollback_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__('release.supervisor', fromlist=['reconcile']).reconcile(args))
    reconcile_parser = subparsers.add_parser("reconcile", help="reconcile an exited release after inspection")
    reconcile_parser.add_argument("release_id")
    reconcile_parser.add_argument("--mode", choices=("recover", "coordinated-recover"), required=True)
    reconcile_parser.add_argument('--billing-reconciliation-sha256', help='approve only an audited return to the original ordinary writer')
    reconcile_parser.add_argument('--unrecoverable-release', help='explicit disaster recovery only: confirm live data is irreparable for this exact release ID')
    reconcile_parser.add_argument("--recovery-helper-gate", help="signed current-helper Gate directory for recovery of an older release")
    reconcile_parser.add_argument("--finish-only", action="store_true", help="complete a verified coordinated restore without replaying restore stages")
    reconcile_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["reconcile"]).reconcile(args))
    finalize_recovery_vm_parser = subparsers.add_parser("finalize-recovery-vm")
    finalize_recovery_vm_parser.add_argument("release_id")
    finalize_recovery_vm_parser.add_argument("--already-stopped", action="store_true",
                                             help="verify a powered-off and unsuspended retained VM without issuing shutdown")
    finalize_recovery_vm_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["finalize_recovery_vm"]).finalize_recovery_vm(args))
    worker_parser = subparsers.add_parser("_deploy-worker", help=argparse.SUPPRESS)
    worker_parser.add_argument("--profile", required=True)
    worker_parser.add_argument("--commit", required=True)
    worker_parser.add_argument("--release-id", required=True)
    worker_parser.add_argument("--mode", dest="deployment_mode", choices=DEPLOYMENT_MODES, required=True)
    worker_parser.add_argument("--recovery-gate-mode", choices=("auto", "full"), default="auto")
    worker_parser.add_argument("--full-recovery-evidence", help="existing trusted signed full DR review JSON")
    worker_parser.set_defaults(requires_deployment_environment=True, handler=lambda args: __import__("release.supervisor", fromlist=["worker"]).worker(args))
    from .plugin_cli import register_commands as register_plugin_commands
    register_plugin_commands(subparsers)
    args = parser.parse_args()
    if getattr(args, "billing_database_baseline", None) is not None:
        if args.profile != "298":
            parser.error("--billing-database-baseline requires profile 298")
        try:
            raw = billing_baseline.selected_report(args)
        except RuntimeError:
            parser.error("计费历史报告无效，请核对 296 发布备份来源、脱敏格式和 40 KiB 大小限制")
        args.billing_database_baseline_sha256 = hashlib.sha256(raw).hexdigest()
    if getattr(args, "requires_deployment_environment", False):
        pin_deployment_environment(SSH_CONFIG)
    result = args.handler(args)
    if isinstance(result, int) and result:
        raise SystemExit(result)

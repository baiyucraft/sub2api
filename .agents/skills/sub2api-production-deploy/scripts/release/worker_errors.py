"""Bounded, content-free diagnostics which never replace a worker failure."""

from __future__ import annotations

import json
import re
import subprocess


_ATOMIC_STAGES = {
    "snapshot", "create_absent", "replace_existing", "verify_target", "verify_backup", "cleanup_backup",
}

DOCTOR_FAILURE_CODES = frozenset({
    "doctor_local_failed", "doctor_vm_failed", "doctor_racknerd_failed",
    "doctor_dmit_failed", "doctor_backup_failed", "doctor_unknown_failed",
    "doctor_backup_health_transport_failed", "doctor_backup_health_tls_failed",
    "doctor_backup_health_http_failed", "doctor_backup_health_probe_failed",
})


class DoctorFailure(RuntimeError):
    """A fixed doctor failure category, without remote diagnostic content."""

    def __init__(self, code: str, message: str | None = None):
        if code not in DOCTOR_FAILURE_CODES:
            raise ValueError("unknown doctor failure code")
        self.doctor_failure_code = code
        super().__init__(message or code)


_STAGES = frozenset("""
    blue_green_baseline_verified blue_green_backup_verified blue_green_routed blue_green_observing
    blue_green_observed blue_green_observation_verified blue_green_promoted blue_green_rollback_intent
    blue_green_rollback_verified blue_green_reverse_draining blue_green_reverse_drained blue_green_preserved
    blue_green_resuming blue_green_promotion_ready blue_green_consume_ready blue_green_resume_failed
    blue_green_start_capacity blue_green_migration_checked
    runner lock_wait doctor build_dependencies vm_validate vm_shutdown postdoctor terminal_receipt
    full_dr_export production_release init stage_assets stage_assets_verified production_preflight
    production_preflight_v2 production_preflight_verified production_preflight_v2_verified
    production_preflight_failed pre_switch_public_health_preflight pre_switch_public_health_failed
    pre_switch_public_health_verified freeze release_state_captured backup backup_result_reconciled
    backup_generation_failed backup_transfer_verified backup_verified downtime_draining downtime_command_failed downtime_stopped
    downtime_waiting_for_requests downtime_requests_checked resume_before_claim_blocked
    migration_preflight_context_verified nginx_ingress_apply nginx_ingress_applied migration_and_switch
    migration_switch_failed candidate_started candidate_healthy public_route_verification nginx_reloaded
    post_switch_public_health_preflight post_switch_public_health_failed post_switch_public_health_verified
    split_route_verified old_slot_draining old_slot_drained downtime_finalizing downtime_finalized
    remote_claim_status_unknown active_claim_status_unknown incomplete_remote_claim gate_consumption_status_unknown
    consumed_cleanup_requires_reconciliation downtime_exposure_requires_reconciliation route_restored
    nginx_ingress_rollback_completed nginx_ingress_rollback_failed nginx_ingress_rollback_requires_reconciliation
    route_rollback_requires_reconciliation migration_hook_preflight migration_hook_bind migration_hook_postflight
    finalize_failed post_switch_services_restored recovery_started production_verified
    production_verified_after_reconciliation failed_before_claim blocked_reconciliation recovered
""".split())
FAILURE_CATEGORIES = frozenset({"timeout", "process_exit", "remote_exit", "io_error", "interrupted", "validation_failed", "stage_failed"})


def safe_stage(value: object, fallback: str = "runner") -> str:
    if isinstance(value, str):
        if value in _STAGES or re.fullmatch(r"migration_[0-9]{3}_(?:preflight(?:_verified|_failed)?|bind_recovery_point|plan_bound)", value):
            return value
        for phase in ("preflight", "bind", "postflight"):
            if value.startswith(f"migration_hook_{phase}_"):
                return f"migration_hook_{phase}"
    return fallback


def _code(value: object) -> int | None:
    return value if type(value) is int and -(2**31) <= value < 2**32 else None


def diagnostic(stage: str, error: BaseException) -> dict:
    if isinstance(error, ReleaseChildFailure):
        return dict(error.diagnostic)
    code = _code(getattr(error, "returncode", None))
    remote = _code(getattr(error, "exit_code", None))
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        category = "timeout"
    elif isinstance(error, (KeyboardInterrupt, SystemExit)):
        category = "interrupted"
    elif code is not None:
        category = "process_exit"
    elif remote is not None:
        category = "remote_exit"
    elif isinstance(error, OSError):
        category = "io_error"
    elif isinstance(error, DoctorFailure):
        category = error.doctor_failure_code
    elif isinstance(error, (ValueError, TypeError)):
        category = "validation_failed"
    else:
        category = "stage_failed"
    return {"stage": safe_stage(stage), "category": category, "exit_code": code if code is not None else remote}


def recovery_hint(stage: str, status: str = "unknown", consumed: bool = False) -> str:
    if stage == "full_dr_export":
        return "保留 Full DR 会话与导出证据，核对目标提交、工具包清单和文件摘要后再决定是否续办。"
    if status == "recovered":
        return "保留旧版本恢复证据，执行 verify-recovery-result 核验恢复结果。"
    if consumed:
        return "先执行 reconcile-inspect 核对已消费的 claim、镜像与后置检查，再评估 finalize-consumed。禁止重发。"
    if stage in ("doctor", "vm_validate", "build_dependencies", "lock_wait"):
        return "先核对 status、VM 所有权与 Gate 证据，保留失败现场，禁止并发启动。"
    return "先执行 reconcile-inspect 核对 claim、入口和备份状态。保留现场，禁止重复发布或直接恢复数据。"


class ReleaseChildFailure(RuntimeError):
    def __init__(self, stage: str, error: BaseException):
        details = diagnostic(stage, error)
        self.returncode = details["exit_code"]
        raw = getattr(error, "stderr", None)
        if stage == "production_release" and isinstance(raw, bytes) and len(raw) <= 512:
            try:
                child = json.loads(raw)
                if isinstance(child, dict) and child.get("category") in FAILURE_CATEGORIES:
                    details.update(stage=safe_stage(child.get("stage"), stage), category=child["category"])
                    if child["category"] in ("remote_exit", "process_exit"):
                        key = "remote_exit_code" if child["category"] == "remote_exit" else "child_exit_code"
                        details[key] = _code(child.get("exit_code"))
                    recovery = child.get("recovery_failure")
                    if (isinstance(recovery, dict) and recovery.get("stage") == "full_dr_export"
                            and recovery.get("category") in FAILURE_CATEGORIES):
                        details["recovery_failure"] = dict(stage="full_dr_export", category=recovery["category"],
                                                           exit_code=_code(recovery.get("exit_code")),
                                                           recovery_hint=recovery_hint("full_dr_export"))
            except (TypeError, ValueError):
                pass
        self.diagnostic = details
        super().__init__(f"stage={details['stage']} category={details['category']} exit_code={self.returncode} "
                         f"{recovery_hint(details['stage'])}")


def run_release_child(stage: str, run, command, **kwargs):
    try:
        stderr = subprocess.PIPE if stage == "production_release" else subprocess.DEVNULL
        return run(command, check=True, stderr=stderr, **kwargs)
    except (subprocess.SubprocessError, OSError) as error:
        raise ReleaseChildFailure(stage, error) from None


def failure_details(error: BaseException) -> dict:
    details = {"error_type": type(error).__name__}
    if isinstance(error, ReleaseChildFailure):
        details["child_failure"] = dict(error.diagnostic)
    code = getattr(error, "doctor_failure_code", None)
    if isinstance(code, str) and code in DOCTOR_FAILURE_CODES:
        details["doctor_failure_code"] = code
    stage = getattr(error, "atomic_write_stage", None)
    if isinstance(stage, str) and stage in _ATOMIC_STAGES:
        details["atomic_write_stage"] = stage
        for name in ("atomic_write_committed", "atomic_write_state_uncertain"):
            value = getattr(error, name, None)
            if value is None or type(value) is bool:
                details[name] = value
        objects = getattr(error, "atomic_write_objects", None)
        if isinstance(objects, dict):
            details["atomic_write_objects"] = {
                name: objects.get(name) if type(objects.get(name)) is bool else None
                for name in ("target", "temporary", "backup")
            }
    return details


def preserve_secondary(primary: BaseException, secondary: BaseException, operation: str) -> dict:
    """Keep only fixed fields; raw exception messages may contain credentials."""
    details = {"operation": operation, **failure_details(secondary)}
    try:
        prior = getattr(primary, "release_secondary_errors", ())
        primary.release_secondary_errors = (*prior[-7:], details)
        if hasattr(primary, "add_note"):
            primary.add_note(f"release secondary failure: {operation} ({type(secondary).__name__})")
    except BaseException:
        pass
    return details

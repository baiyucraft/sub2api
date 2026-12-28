"""Local, non-authoritative release summary. Never read raw logs or change release evidence."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from .atomic import atomic_write
from .manifest import FULL_SHA, IMAGE_ID, RELEASE_ID
from .recovery_evidence import read_regular_bytes, strict_json
from .worker_errors import DOCTOR_FAILURE_CODES, FAILURE_CATEGORIES, diagnostic, preserve_secondary, recovery_hint, safe_stage


REPORT = "release-report.json"
_LOCAL_PHASES = ("doctor", "build_dependencies", "vm_validate", "production_release", "postdoctor", "vm_shutdown")
_DOWNTIME = {
    "request_wait": ("downtime_waiting_for_requests", "downtime_requests_checked"),
    "drain_and_stop": ("downtime_draining", "downtime_stopped"),
    "preflight_and_ingress": ("downtime_stopped", "migration_and_switch"),
    "migration_and_startup": ("migration_and_switch", "candidate_healthy"),
    "checks_before_expose": ("candidate_healthy", "public_route_verification"),
    "expose": ("public_route_verification", "nginx_reloaded"),
    "drain_to_reopen": ("downtime_draining", "nginx_reloaded"),
    "stopped_to_reopen": ("downtime_stopped", "nginx_reloaded"),
    "public_verification": ("nginx_reloaded", "split_route_verified"),
    "drain_to_routes_verified": ("downtime_draining", "split_route_verified"),
    "finalize": ("split_route_verified", "production_verified"),
}


def _object(value):
    return value if isinstance(value, dict) else {}


def _read(path: Path, identifier: str | None = None) -> dict:
    try:
        value = strict_json(read_regular_bytes(path, maximum=16 * 1024 * 1024))
    except RuntimeError:
        return {}
    return value if identifier is None or value.get("release_id") == identifier else {}


def _allowed(value, choices):
    return value if isinstance(value, str) and value in choices else "unknown"


def _match(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _number(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value < 2**63 else None


def _duration(start, end):
    if start is not None and end is not None and start <= end:
        return round(end - start, 3)
    return None


def _utc_stamp(value):
    if not _match(value, r"[0-9]{8}T[0-9]{6}Z"):
        return None
    try:
        return int(datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _downtime(stamps: dict, stopped: dict) -> tuple[dict, str, str]:
    durations = {name: _duration(stamps.get(start), stamps.get(end)) for name, (start, end) in _DOWNTIME.items()}
    source = "stage_estimate" if any(seconds is not None for seconds in durations.values()) else "unknown"
    drain_and_stop_source = "stage_estimate" if durations["drain_and_stop"] is not None else "unknown"
    drain_at = _utc_stamp(stopped.get("drain_started_at"))
    stopped_at = _utc_stamp(stopped.get("stopped_at"))
    if drain_at is not None and stopped_at is not None and 0 <= drain_at <= stopped_at:
        durations["drain_and_stop"] = _duration(drain_at, stopped_at)
        drain_and_stop_source = "utc_receipt"
    return durations, source, drain_and_stop_source


def _events(root: Path) -> tuple[dict, str]:
    starts, durations = {}, dict.fromkeys(_LOCAL_PHASES)
    intervals = {}
    current = "runner"
    try:
        data = read_regular_bytes(root / "logs/events.jsonl", maximum=16 * 1024 * 1024)
    except RuntimeError:
        return durations, current
    for line in data.splitlines():
        if len(line) > 65536:
            continue
        try:
            row = strict_json(line)
            phase = row.get("stage")
            if row.get("release_id") != root.name or phase not in _LOCAL_PHASES:
                continue
            script = "release.supervisor" if phase in ("postdoctor", "vm_shutdown") else "release.cli"
            if row.get("script") != script:
                continue
            stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                continue
            at = stamp.timestamp()
        except (RuntimeError, KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
            continue
        if row.get("event") == "stage_started":
            starts[phase] = at
            current = phase
        elif row.get("event") in ("stage_finished", "stage_failed"):
            start = starts.pop(phase, None)
            if start is not None and start <= at:
                intervals[phase] = start, at
                durations[phase] = _duration(start, at)
            current = phase if row["event"] == "stage_failed" else next(reversed(starts), "runner")
    if "doctor" in intervals:
        start, end = intervals["doctor"]
        for phase in ("build_dependencies", "postdoctor"):
            if phase in intervals:
                other_start, other_end = intervals[phase]
                overlap = max(0, min(end, other_end) - max(start, other_start))
                durations["doctor"] = round(max(0, durations["doctor"] - overlap), 3)
    return durations, current


def _filenames(items):
    if not isinstance(items, list):
        return None
    names = [item.get("filename") if isinstance(item, dict) else item for item in items]
    return names if all(_match(name, r"[0-9]{3,5}_[a-zA-Z0-9_]{1,160}\.sql") for name in names) else None


def summary(root: Path, *, before_claim_status: str = "not_started") -> str:
    resumed = before_claim_status in ("verified", "blocked_reconciliation")
    if before_claim_status in ("released_preserved_running", "recovered"):
        return ""
    relative = f"before-claim-resume/{REPORT}" if resumed else REPORT
    report = _read(root / relative, root.name)
    if not report or report.get("before_claim_resumed") is not resumed:
        return ""
    failure = _object(report.get("failure"))
    if failure:
        stage = safe_stage(failure.get("stage"))
        category = _allowed(failure.get("category"), FAILURE_CATEGORIES | DOCTOR_FAILURE_CODES)
        code = failure.get("exit_code")
        hint = recovery_hint(stage, report.get("production_status"), report.get("claim_consumed") is True)
        return f"阶段 {stage}，类别 {category}，退出码 {code if type(code) is int else '未知'}。{hint}"
    durations = _object(report.get("duration_seconds"))
    downtime = _object(report.get("downtime_seconds"))
    downtime_source = report.get("downtime_timing_source")
    drain_to_reopen_label = "排空至控制端确认入口开放"
    if downtime_source == "utc_receipt":
        drain_to_reopen_label = "排空至控制端确认入口开放（旧报告跨主机时钟估算）"
    fields = (("总计", durations.get("runner_total")), ("备份", durations.get("backup")),
              (drain_to_reopen_label, downtime.get("drain_to_reopen")),
              ("控制端确认入口开放至双路验真", downtime.get("public_verification")))
    parts = [f"{label} {seconds} 秒" for label, seconds in fields if type(seconds) in (int, float) and seconds >= 0]
    if downtime_source == "stage_estimate":
        parts.append("入口开放相关区间为控制端阶段估算")
    return "，".join([*parts, f"详见 {relative}"])


def build_report(root: Path, *, result=None, error=None, resumed=False, failed_stage=None) -> dict:
    identifier = root.name
    if not RELEASE_ID.fullmatch(identifier):
        raise ValueError("invalid release ID")
    directory = root / "before-claim-resume" if resumed else root
    manifest = _read(root / "manifest.json", identifier)
    gate = _read(root / "gate/gate.json")
    signed = _object(gate.get("evidence")) if manifest and gate.get("manifest") == manifest else {}
    runner = _read(root / "runner.json", identifier)
    vm = _read(root / "state.json", identifier)
    lease = _read(root / "vm-lifecycle.json", identifier)
    production = _read(directory / "gate/production-result.json", identifier)
    mode = _allowed(manifest.get("deployment_mode"), ("downtime", "blue-green"))
    status = _allowed(production.get("status"), ("verified", "failed", "recovered", "blocked_reconciliation", "running"))
    timings, current = _events(root) if not resumed else (dict.fromkeys(_LOCAL_PHASES), "production_release")
    timings["runner_total"] = None if resumed else _duration(_number(runner.get("started_at")), _number(runner.get("finished_at")))
    stamps, evidence = {}, {}
    history = production.get("history")
    for entry in history if isinstance(history, list) else ():
        phase = safe_stage(_object(entry).get("stage"), "unknown")
        if phase != "unknown":
            stamps.setdefault(phase, _number(entry.get("at")))
            evidence[phase] = _object(entry.get("evidence"))
    preflight = "production_preflight_v2" if "production_preflight_v2" in stamps else "production_preflight"
    if "production_verified" not in stamps:
        stamps["production_verified"] = stamps.get("production_verified_after_reconciliation")
    intervals = {
        "assets": ("stage_assets", "stage_assets_verified"),
        "preflight": (preflight, preflight + "_verified"),
        "freeze": ("freeze", "release_state_captured"),
        "backup": ("backup", "backup_verified"),
        "switch": ("migration_and_switch", "candidate_healthy"),
        "routes": ("public_route_verification", "split_route_verified"),
        "production_total": ("stage_assets", "production_verified"),
    }
    timings.update({name: _duration(stamps.get(start), stamps.get(end)) for name, (start, end) in intervals.items()})
    downtime, source, drain_and_stop_source = (None, None, None)
    if mode == "downtime":
        downtime, source, drain_and_stop_source = _downtime(stamps, evidence.get("downtime_stopped", {}))
    backup = evidence.get("backup_verified", {})
    blue_green = {}
    if mode == "blue-green" and "online_migration" in manifest:
        observed = evidence.get("blue_green_observed", {})
        drained = evidence.get("old_slot_drained", {})
        promoted = evidence.get("blue_green_promoted", {})
        proof = evidence.get('blue_green_final_verified', {})
        blue_green["blue_green"] = {
            "observation": _allowed(observed.get("observation"), ("pass", "readiness", "own_5xx")),
            "seconds": _number(observed.get("observation_seconds")),
            "windows": _number(observed.get("observation_windows")),
            "samples": [{key: _number(observed.get(f'window_{index}_{key}')) for key in ('requests', 'errors', 'seconds')}
                        for index in range(1, 5)],
            "baseline_requests": _number(observed.get("baseline_requests")),
            "baseline_errors": _number(observed.get("baseline_errors")),
            "baseline_uptime": _number(observed.get("baseline_uptime")),
            "drain_seconds": _number(drained.get("drain_seconds")),
            "drain_zero_samples": _number(drained.get("drain_zero_samples")),
            "settlement_receipt_sha256": _match(drained.get('settlement_receipt_sha256'), r'[a-f0-9]{64}'),
            "migration_verified": _allowed(evidence.get("candidate_healthy", {}).get("migration_verified"), ("true",)),
            "old_drain": _allowed(drained.get("drain_status"), ("drained", "timeout")),
            "reverse_drain": _allowed(evidence.get("blue_green_reverse_drained", {}).get("reverse_drain"), ("drained",)),
            "background_activation": _allowed(drained.get("background_activation"), ("pass",)),
            "direct_version": _allowed(promoted.get("direct"), ("pass",)),
            "relay_version": _allowed(promoted.get("relay"), ("pass",)),
            "final_version": _allowed(proof.get('version_verified'), ('pass',)),
            "candidate_port": _allowed(proof.get('candidate_port'), ('18080', '18081')),
            "candidate_boot": _match(proof.get('candidate_boot'), r'[A-Za-z0-9_.-]{1,128}'),
            "online_backup": _allowed(evidence.get("blue_green_backup_verified", {}).get("online_backup"), ("pass",)),
        }
    final = {**evidence.get("production_verified", {}), **evidence.get("production_verified_after_reconciliation", {})}
    result = _object(result)
    candidate = _match(signed.get("candidate_image_id"), IMAGE_ID)
    running = _match(final.get("running_image_id"), IMAGE_ID)
    consumed = final.get("gate_consumed") == "true"
    verified = bool(not error and candidate and candidate == running and consumed and status == "verified"
                    and result.get("release_id") == identifier and result.get("status") == "verified"
                    and result.get("candidate_image_id") == candidate and result.get("running_image_id") == running
                    and result.get("claim_final_state") == "consumed"
                    and result.get("before_claim_resumed", False) is resumed)
    recovery = _object(manifest.get("recovery_gate"))
    full = _object(_object(recovery.get("full_recovery_evidence")).get("payload"))
    timings["full_dr_review"] = _duration(_number(full.get("created_at")), _number(full.get("completed_at")))
    checks = {name: _allowed(final.get(name), ("pass", "fail", "not_checked", "true", "false")) for name in (
        "direct_health", "direct_route_health", "dmit_route_health", "final_health", "dmit_final_health",
        "nginx_ingress_policy", "plaintext_state_removed", "backup_units_restored", "direct_streaming",
        "dmit_streaming", "canary_usage_recorded", "real_client_ip",
    )}
    pending = [name for name, value in checks.items() if value not in ("pass", "true")]
    pending.append("postrelease_dr_baseline_unproven")
    if not verified:
        pending.append("verify_result")
    cleanup = "preserved" if resumed and verified else lease.get("vm_cleanup_status")
    if cleanup not in ("verified", "preserved", "not_applicable"):
        pending.append("vm_cleanup_unproven")
    failure = None
    if error is not None:
        failure = diagnostic(failed_stage or current, error)
        failure["recovery_hint"] = recovery_hint(failure["stage"], status, consumed)
    return {
        "schema": 1, "release_id": identifier, "before_claim_resumed": resumed, "deployment_mode": mode,
        "before_claim_status": ("verified" if verified else "blocked_reconciliation") if resumed else "not_started",
        "vm_cleanup_status": _allowed(cleanup, ("verified", "preserved", "not_applicable", "retained_failure", "failed", "shutdown_reply_uncertain")),
        "profile": _match(manifest.get("profile"), r"[0-9]{1,5}"),
        "version": _match(manifest.get("version"), r"[0-9]+\.[0-9]+\.[0-9]+(?:-baiyu)?"),
        "commit": _match(manifest.get("commit_sha"), FULL_SHA),
        "runner_status": _allowed(runner.get("status"), ("verified", "failed", "recovered", "blocked_reconciliation")),
        "production_status": status, "production_stage": safe_stage(production.get("stage"), "unknown"),
        "vm_gate_status": _allowed(vm.get("status"), ("verified", "failed", "running")),
        "recovery_mode": _allowed(recovery.get("mode"), ("fast", "specialized", "full")),
        "duration_seconds": timings, "downtime_seconds": downtime, "downtime_timing_source": source,
        "drain_and_stop_timing_source": drain_and_stop_source,
        "images": {"previous": _match(signed.get("production_current_image_id"), IMAGE_ID),
                   "candidate": candidate, "running": running, "match": candidate == running if candidate and running else None},
        "migrations": {"profile_new": _filenames(manifest.get("new_migrations")),
                       "gate_pending": _filenames(_object(signed.get("migration_evidence")).get("pending")),
                       "verified": _allowed(evidence.get("candidate_healthy", {}).get("migration_verified"), ("true", "false"))},
        "backup": {"promotion": _allowed(backup.get("backup_promotion"), ("verified", "failed")),
                   "artifact_sha256": _match(backup.get("artifact_sha256"), r"[0-9a-f]{64}"),
                   "bytes": _number(backup.get("artifact_size", backup.get("artifact_bytes")))},
        "claim_consumed": True if consumed else None, "verification": "verified" if verified else "unproven",
        "checks": checks, "outstanding": pending, "failure": failure,
        **blue_green,
    }


def publish_report(root: Path, *, verify=None, error=None, resumed=False, failed_stage=None) -> None:
    try:
        directory = root / "before-claim-resume" if resumed else root
        if not RELEASE_ID.fullmatch(root.name) or not directory.is_dir() or directory.resolve() != directory.absolute():
            return
        destination = directory / REPORT
        if os.path.lexists(destination) and (destination.is_symlink() or not destination.is_file() or destination.stat().st_nlink != 1):
            return
        result = None
        if verify is not None and error is None:
            try:
                result = verify(root.name)
            except Exception as failure:
                error, failed_stage = failure, "terminal_receipt"
        report = build_report(root, result=result, error=error, resumed=resumed, failed_stage=failed_stage)
        atomic_write(destination, (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except Exception as failure:
        if error is not None:
            preserve_secondary(error, failure, "publish_report")
        try:
            print("release_report=unavailable", file=sys.stderr)
        except Exception:
            pass

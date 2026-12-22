from __future__ import annotations

from pathlib import Path
import re
import shlex
import stat
import subprocess

from . import billing_baseline
from .manifest import profile_contract_digest, sha256_file
from .paths import MAINTENANCE_ROOT, RELEASE_PACKAGE_ROOT, RUN_ROOT, WORKSPACE
from .production_recovery_points import (MANUAL_ROLLBACK_NAME, RID, PLAN_FIELDS, plan_binding, canonical,
                                         digest, document, exists, require)
from .profiles import get_profile
from .recovery_evidence import load_signed_evidence, verify_full_recovery_evidence, verify_reviewed_report
from .ssh import SSHRunner
from .state import RunLock
from .terminal_receipt import RECEIPT_NAME, terminal_receipt_status
from .worker_errors import ReleaseChildFailure


PRODUCTION_RECOVERY_RETENTION_CLEANER = RELEASE_PACKAGE_ROOT / "production-recovery-retention-clean.sh"
SLOT = MAINTENANCE_ROOT / "slot-identity.sh"
HELPER = RELEASE_PACKAGE_ROOT / "production_recovery_points.py"
PLAN_SHA = re.compile(r"[0-9a-f]{64}")
UINT_FIELDS = {
    "retention_days", "minimum_keep", "cutoff_epoch", "valid_count", "protected_count",
    "unlisted_unknown_count", "unknown_count", "candidate_count", "candidate_bytes", "deleted_count", "deleted_bytes",
    "candidate_count_after", "root_free_before_bytes", "root_free_after_bytes",
}
FIELDS = UINT_FIELDS | PLAN_FIELDS | {
    "root_free_delta_bytes", "cleanup_mode", "cleanup_status", "plan_sha256", "candidate_ids", "latest_id",
    "retention_limit", "restore_status", "restore_ids", "exception_ids",
}
BACKUP_KEYS = {
    "artifact", "transport_artifact", "artifact_size", "artifact_sha256", "release_artifact", "release_sha256",
    "backup_promotion", "traffic_preserved", "writes_frozen", "redis_backup_mode", "no_restart_path_proven",
    "local_restore_point_ready", "backup_capture", "cross_store_writes_frozen", "postgres_consistency",
    "postgres_globals_consistency", "redis_consistency", "files_consistency", "redis_started_at",
    "postgres_snapshot_at", "files_copied_at", "backup_completed_at", "backup_attempt_id",
}


def _read_local(path: Path) -> bytes:
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 16 * 1024 * 1024)
    require(path.resolve(strict=True) == path)
    return path.read_bytes()


def _proof(run: Path) -> dict:
    """Only send necessary receipt fields. A local VM success is never production evidence."""
    rid = run.name
    profile = get_profile(RID.fullmatch(rid)[1])
    raw_gate = _read_local(run / "gate/gate.json")
    manifest = document(raw_gate)["manifest"]
    require(manifest["release_id"] == rid and manifest["profile"] == profile["name"])
    require(manifest["schema"] == profile.get("gate_schema", 1))
    require(re.fullmatch(r"[0-9a-f]{40}", manifest["commit_sha"])
            and manifest["commit_sha"].startswith(rid.split("-")[1]))
    contract = profile_contract_digest(manifest["commit_sha"], profile)
    require(contract == manifest.get("profile_contract_sha256"))
    raw = _read_local(run / "gate/production-result.json")
    result = document(raw)
    require(result["release_id"] == rid and result["history"][-1]["stage"] == result["stage"])
    final = result["history"][-1].get("evidence", {})
    history = result["history"]
    require(not exists(run / ".reconciliation"))
    reason = None
    blocked = result["status"] == "blocked_reconciliation"
    if blocked:
        require(result["stage"] in {"downtime_exposure_requires_reconciliation", "blocked_reconciliation",
                                    "public_exposure_requires_reconciliation", "gate_consumption_status_unknown"})
        reason = "blocked_reconciliation"
        terminal = None  # Never synthesize a successful terminal from a remote marker.
    elif result["status"] == "verified":
        require(result["stage"] in ("production_verified", "production_verified_after_reconciliation")
                and final["gate_consumed"] == "true")
        terminal = "consumed"
    else:
        require(result["status"] == "recovered" and result["stage"] in (
            "recovered", "recovered_after_interruption", "recovered_after_coordinated_restore")
            and final["release_claim_reconciled"] == "true")
        terminal = "recovered"
    if not blocked:
        if "plaintext_state_removed" not in final and result["stage"] == "production_verified_after_reconciliation":
            reason = "missing_cleanup_receipt"
        else:
            require(final["plaintext_state_removed"] == "true")
        require("state_cleanup" not in final or final["state_cleanup"] == "recovery_point_preserved")
    events = [item for item in history if item["stage"] == "backup_verified"]
    if not events:
        require(manifest["schema"] == 1 and terminal == "recovered")
        reason = "missing_backup_receipt"
    require(len(events) <= 1)
    closure = {}
    for name in ("release-state.json", "runner.json"):
        if exists(run / name):
            data = _read_local(run / name)
            state = document(data)
            require(state["release_id"] == rid)
            if state["status"] != result["status"]:
                require(reason in {"missing_backup_receipt", "conflicting_closure"}
                        and state["status"] == "blocked_reconciliation")
                reason = "conflicting_closure"
            closure[name] = digest(data)
            if name == "runner.json":
                status = terminal_receipt_status(run, state, data)
                if blocked:
                    require(status in ("legacy_schema_1", "not_required") and state.get("exit_code") != 0)
                else:
                    require(status in ("legacy_schema_1", "verified"))
                if status == "verified":
                    closure[RECEIPT_NAME] = digest(_read_local(run / RECEIPT_NAME))
    require(exists(run / RECEIPT_NAME) == (RECEIPT_NAME in closure))
    if ".agents/skills/sub2api-production-deploy/scripts/release/terminal_receipt.py" in manifest["release_asset_sha256"]:
        require({"release-state.json", "runner.json"} <= closure.keys())
        require(blocked or RECEIPT_NAME in closure)
    event = events[0] if events else {}
    if events and any("at" in item for item in history):
        require(type(event["at"]) is int and type(history[-1]["at"]) is int
                and 0 < event["at"] <= history[-1]["at"])
    images = {item["evidence"]["pre_switch_image_id"] for item in history
              if "pre_switch_image_id" in item.get("evidence", {})}
    require(len(images) == 1 or (not images and not events))
    pre = next(iter(images), None)
    require(pre is None or re.fullmatch(r"sha256:[0-9a-f]{64}", pre))
    values = event.get("evidence", {})
    backup = {k: values[k] for k in BACKUP_KEYS if k in values}
    confirmations = {item["evidence"]["promoted_receipt_sha256"] for item in history
                     if "promoted_receipt_sha256" in item.get("evidence", {})}
    require(len(confirmations) <= 1)
    receipt = next(iter(confirmations), None)
    if receipt is not None or (backup.get("backup_capture") == "online" and terminal != "recovered"):
        require(PLAN_SHA.fullmatch(receipt))
    require(all(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,240}", value)
                for value in backup.values()))
    # The original signed baseline pins the precise release bytes, independent of slot order.
    billing = None
    selected = billing_baseline.selection(manifest)
    if selected:
        raw_report = billing_baseline.pinned_report(run, manifest)
        source, = [s for s in document(raw_report)["sources"] if s["source_kind"] == "release"]
        stopped, = [i["evidence"] for i in history if i["stage"] == "downtime_stopped"]
        require(stopped["billing_release_id"] == rid and stopped["billing_previous_image_id"] == pre
                and stopped["billing_candidate_image_id"] == document(raw_gate)["evidence"]["candidate_image_id"]
                and stopped[billing_baseline.FIELD] == selected
                and stopped["billing_source_commit"] == manifest["recovery_gate"]["base_commit"])
        billing = {"digest": selected, "commit": stopped["billing_source_commit"],
                   "profile": stopped["billing_source_profile"], "sha": source["ciphertext_sha256"],
                   "size": source["ciphertext_bytes"]}
    else:
        require(not any(billing_baseline.FIELD in i.get("evidence", {}) or
                        "billing_source_commit" in i.get("evidence", {}) for i in history))
    proof = {"gate": digest(raw_gate), "contract": contract, "result": digest(raw), "closure": closure,
             "terminal": terminal, "verified_at": event.get("at"), "backup": backup, "pre": pre, "receipt": receipt,
             "billing": billing, "reason": reason, "stage": result["stage"]}
    if (reason is None and terminal == "consumed" and result["stage"] == "production_verified"
            and final.get("state_cleanup") == "recovery_point_preserved"
            and {RECEIPT_NAME, "release-state.json", "runner.json"} <= closure.keys()
            and type(history[-1].get("at")) is int):
        proof["closed_at"] = history[-1]["at"]
    return proof


def _restore_reviews(root: Path, proofs: dict) -> None:
    """Resolve all native copies, including run-local copies without a Gate."""
    envelopes, scopes = {}, {}

    def collect(envelope, report=None, reviewed=False):
        key = digest(canonical(envelope))
        envelopes[key] = envelope
        if report is not None:
            scopes.setdefault(key, {})[digest(canonical(report))] = (report, reviewed)

    # The Full DR writer uses WORKSPACE/.tmp even when the release run root
    # is overridden. Keep sibling sessions too, and verify duplicate evidence once.
    for directory in sorted({root.parent, WORKSPACE / ".tmp"}):
        if not exists(directory):
            continue
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and directory.resolve(strict=True) == directory
                and not getattr(info, "st_file_attributes", 0) & 0x400, "unsafe Full DR discovery directory")
        for session in sorted(directory.iterdir()):
            if not session.name.startswith("full-dr-"):
                continue
            path = session / "full-recovery-evidence.json"
            if not exists(path):
                continue
            require(session.is_dir() and session.resolve() == session, "unsafe Full DR directory")
            scope = session / "classification.json"
            collect(load_signed_evidence(path), document(_read_local(scope)) if exists(scope) else None)
    for run in sorted(root.iterdir()):
        if not RID.fullmatch(run.name) or not run.is_dir():
            continue
        require(run.resolve() == run, "unsafe release directory")
        copies = []
        for name in ("gate/gate.json", "manifest.json"):
            path = run / name
            if not exists(path):
                continue
            data = document(_read_local(path))
            manifest = data["manifest"] if name.startswith("gate/") else data
            report = manifest.get("recovery_gate")
            if isinstance(report, dict) and "full_recovery_evidence" in report:
                collect(report["full_recovery_evidence"], report, True)
                copies.append(report)
        path = run / "full-recovery-evidence.json"
        if exists(path):
            envelope = load_signed_evidence(path)
            collect(envelope)
            for report in copies:
                if report["full_recovery_evidence"] != envelope:
                    # A different signed scope in this same run cannot validate the copy.
                    collect(envelope, report, True)

    for key, envelope in envelopes.items():
        source = envelope["payload"]["source"]
        rid = source.get("release_id")
        inventory = source.get("archive_inventory")
        claims = (source.get("artifact_sha256"), source.get("observed_artifact_sha256"),
                  inventory.get("artifact_sha256") if isinstance(inventory, dict) else None)
        owners = {name for name, info in proofs.items()
                  if info["backup"].get("artifact_sha256") and info["backup"]["artifact_sha256"] in claims}
        affected = owners | ({rid} & proofs.keys())
        if not affected:
            continue
        if (not owners and claims[0] == claims[1] == claims[2]
                and isinstance(claims[0], str) and PLAN_SHA.fullmatch(claims[0])):
            proofs[rid].setdefault("other_sources", []).append(key)
            continue
        try:
            require(owners == {rid} and scopes.get(key))
            proof = proofs[rid]
            backup = proof["backup"]
            require(claims == (backup["artifact_sha256"],) * 3
                    and str(source["artifact_bytes"]) == backup["artifact_size"]
                    and source["pre_image_id"] == proof["pre"])
            for report, reviewed in scopes[key].values():
                if reviewed:
                    require(report["full_recovery_evidence"] == envelope)
                    verified = verify_reviewed_report(report, workspace=WORKSPACE, allow_expired=True)
                else:
                    verified = verify_full_recovery_evidence(
                        envelope, workspace=WORKSPACE, report=report, allow_expired=True)
                require(verified.evidence_sha256 == key
                        and (proof["verified_at"] is None or verified.completed_at >= proof["verified_at"]))
            proof.setdefault("reviews", {})[key] = envelope
        except ReleaseChildFailure:
            raise
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, subprocess.CalledProcessError):
            for name in affected:
                proofs[name].setdefault("review_conflicts", []).append(key)


def _annotate_native_finishes(history, root):
    from .supervisor import _assert_recovery_finish_source, _recovery_finish_originals

    for rid, proof in history.items():
        if proof["reason"] != "blocked_reconciliation":
            continue
        run = root / rid
        receipt = run / "recovery-finish-result.json"
        if not receipt.exists() and not receipt.is_symlink():
            continue
        value = document(_read_local(receipt))
        originals = _recovery_finish_originals(run)
        source = [document(_read_local(run / name)) for name in
                  ("runner.json", "release-state.json", "gate/production-result.json")]
        _assert_recovery_finish_source(rid, *source)
        if value["original_sha256"] != originals:
            raise RuntimeError("original recovery finish evidence changed")
        proof["duplicate_finish"] = value


def _proofs(root: Path) -> bytes:
    result = {}
    for run in root.iterdir():
        if not RID.fullmatch(run.name) or run.is_symlink() or not run.is_dir():
            continue
        if not exists(run / "gate/production-result.json"):
            continue
        try:
            result[run.name] = _proof(run)
        except ReleaseChildFailure:
            raise
        except (FileNotFoundError, TypeError, ValueError, RuntimeError, KeyError, IndexError,
                AttributeError, subprocess.CalledProcessError):
            # No matching proof means protected on the server, never a fallback to mtime.
            continue
    _restore_reviews(root, result)
    return canonical(result)


def _validate(values: dict[str, str], mode: str, expected_plan_sha256: str | None) -> None:
    if (set(values) != FIELDS or values["cleanup_mode"] != mode
            or values["cleanup_status"] != ("ready" if mode == "dry-run" else "completed")):
        raise RuntimeError("production recovery retention returned an invalid status")
    if not PLAN_SHA.fullmatch(values["plan_sha256"]):
        raise RuntimeError("production recovery retention returned an invalid plan checksum")
    if expected_plan_sha256 is not None and values["plan_sha256"] != expected_plan_sha256:
        raise RuntimeError("production recovery retention returned a different plan checksum")
    if (any(not re.fullmatch(r"[0-9]+", values[k]) for k in UINT_FIELDS)
            or not re.fullmatch(r"-?[0-9]+", values["root_free_delta_bytes"])):
        raise RuntimeError("production recovery retention returned an invalid measurement")
    n = {k: int(values[k]) for k in UINT_FIELDS | {"root_free_delta_bytes"}}
    if n["retention_days"] != 0 or n["minimum_keep"] != 1 or n["cutoff_epoch"] <= 0:
        raise RuntimeError("production recovery retention returned an invalid policy")
    latest = values["latest_id"]
    if (values["retention_limit"] not in {"none", "order_unproven", "active_unproven", "no_replacement",
                                          "scope_unproven", "reference_unproven", "restore_conflict"}
            or bool(latest) != (values["retention_limit"] == "none")):
        raise RuntimeError("production recovery retention returned an inconsistent replacement")
    def identifiers(field):
        raw = values[field]
        names = raw.split(",") if raw else []
        if sorted(set(names)) != names or any(not RID.fullmatch(k) for k in names):
            raise RuntimeError("production recovery retention returned an invalid candidate ID or evidence list")
        return set(names)

    planned = identifiers("plan_restore_ids")
    restored = identifiers("restore_ids")
    exceptions = identifiers("exception_ids")
    unknown = identifiers("unknown_ids")
    selected = identifiers("candidate_ids")
    closed = identifiers("closed_checkpoint_ids")
    missing = n["unlisted_unknown_count"]
    retained = exceptions | ({latest} if latest else set())
    status = "same_package_verified" if latest in restored else "integrity_only" if latest else "no_replacement"
    if (values["restore_status"] != status or not planned <= (retained | selected)
            or restored != (planned - selected if mode == "apply" else planned)
            or not unknown <= exceptions or len(unknown) + missing != n["unknown_count"]
            or len(retained) + missing != n["protected_count"] or (missing and (latest or selected))
            or not PLAN_SHA.fullmatch(values["inventory_sha256"])
            or values["isolated_archive"] not in {"", MANUAL_ROLLBACK_NAME}
            or closed & (retained | selected | unknown)):
        raise RuntimeError("production recovery retention returned inconsistent restore evidence")
    ids = sorted(selected)
    for rid in ids + ([latest] if latest else []):
        match = RID.fullmatch(rid)
        try:
            if match is None:
                raise ValueError("release ID format")
            get_profile(match[1])
        except ValueError as error:
            raise RuntimeError("production recovery retention returned an invalid candidate ID") from error
    if (set(exceptions) & set(ids) or latest in exceptions or len(exceptions) + bool(latest) > n["protected_count"]
            or len(ids) != len(set(ids)) or latest in ids or len(ids) != n["candidate_count"]
            or bool(ids) != bool(n["candidate_bytes"]) or (ids and not latest)
            or n["valid_count"] < len(ids) + bool(latest)
            or n["protected_count"] + len(ids) != n["valid_count"] + n["unknown_count"]
            or n["candidate_count_after"] != (len(ids) if mode == "dry-run" else 0)):
        raise RuntimeError("production recovery retention returned an inconsistent candidate count")
    if mode == "dry-run" and (n["deleted_count"] or n["deleted_bytes"]):
        raise RuntimeError("production recovery retention dry-run changed state")
    if mode == "apply" and (n["deleted_count"] != len(ids) or n["deleted_bytes"] != n["candidate_bytes"]):
        raise RuntimeError("production recovery retention did not converge candidates")
    if plan_binding(values) != values["plan_sha256"]:
        raise RuntimeError("production recovery retention report differs from bound plan")
    if n["root_free_after_bytes"] - n["root_free_before_bytes"] != n["root_free_delta_bytes"]:
        raise RuntimeError("production recovery retention returned an inconsistent filesystem delta")


def cleanup_production_recovery_points(
    mode: str,
    plan_sha256: str | None = None,
    cutoff_epoch: int | None = None,
    runner: SSHRunner | None = None,
) -> dict[str, str]:
    if mode not in {"dry-run", "apply"}:
        raise ValueError("cleanup mode is invalid")
    if mode == "apply" and (plan_sha256 is None or not PLAN_SHA.fullmatch(plan_sha256)):
        raise ValueError("apply requires the exact dry-run plan SHA-256")
    if mode == "apply" and (type(cutoff_epoch) is not int or cutoff_epoch <= 0):
        raise ValueError("apply requires the exact dry-run cutoff epoch")
    if mode == "dry-run" and (plan_sha256 is not None or cutoff_epoch is not None):
        raise ValueError("dry-run does not accept a plan SHA-256 or cutoff epoch")
    runner = runner or SSHRunner()
    with RunLock(RUN_ROOT / ".release.lock"):
        environment = runner.deployment_environment
        environment.assert_current()
        endpoint = [environment.public_domain, environment.direct_route["address"]]
        history = document(_proofs(RUN_ROOT))
        _annotate_native_finishes(history, RUN_ROOT)
        inputs = canonical({"endpoint": endpoint, "proofs": history})
        remote_root = runner.create_temp_dir("racknerd", "/tmp", "production-recovery-retention")
        cleaner = PRODUCTION_RECOVERY_RETENTION_CLEANER
        try:
            checks = []
            for asset in (cleaner, HELPER, SLOT):
                remote = f"{remote_root}/{asset.name}"
                runner.upload_file("racknerd", asset, remote, 0o700)
                checks.append(f"{sha256_file(asset)}  {remote}")
            runner.upload("racknerd", inputs, f"{remote_root}/receipts.json")
            hashes = shlex.quote("\n".join(checks) + "\n")
            command = shlex.join([f"{remote_root}/{cleaner.name}", mode, plan_sha256 or "-",
                                  str(cutoff_epoch or "-"), digest(inputs)])
            values = runner.run(
                "racknerd", f"set -Eeuo pipefail; printf %s {hashes} | sha256sum -c --status -; {command}",
                FIELDS, timeout=1200,
            ).values
            _validate(values, mode, plan_sha256)
            if mode == "apply" and values["cutoff_epoch"] != str(cutoff_epoch):
                raise RuntimeError("production recovery retention used a different cutoff epoch")
            return values
        finally:
            runner.run("racknerd", f"rm -rf -- {shlex.quote(remote_root)} && printf 'cleanup=true\\n'", {"cleanup"})

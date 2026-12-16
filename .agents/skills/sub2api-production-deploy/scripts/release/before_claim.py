"""Single-use reconciliation of a failed stage_assets before any production claim."""
from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import shutil
import stat
from pathlib import Path

from . import vm_lifecycle as vm
from .atomic import _create_absent, canonical_json
from .doctor import ReleaseDoctor
from .gate import verify_gate
from .manifest import committed_profile_contract, runner_checksum, sha256_file, validate_commit
from .migration_planner import plan_migrations
from .paths import TRUSTED_VM_PUBLIC_KEY
from .process import process_identity
from .production import (ProductionRelease, RECOVERED_CLAIM_FIELDS, recovered_claim_probe_script,
                         validate_recovered_claim_evidence)
from .production_snapshot import snapshot_script, snapshot_sha256
from .recovery_evidence import read_regular_bytes, strict_json
from .recovery_gate import assert_release_allowed
from .ssh import SSHRunner
from .state import RunState
from .terminal_receipt import RECEIPT_NAME


GATE_FILES = ("gate.json", "gate.sig", "candidate.tar.gz", "SHA256SUMS")
ORIGINALS = (
    "manifest.json", "runner.json", "state.json", "vm-lifecycle.json", "production-snapshot.json",
    "release-state.json", "gate/production-result.json", "logs/events.jsonl", "logs/runner.stderr.log",
    "logs/runner.stdout.log", *(f"gate/{name}" for name in GATE_FILES),
)
OPTIONAL = ("backup-maintenance.json", "build-dependencies.json", "profile-contract.json",
            "full-recovery-evidence.json", "gate/backup-recipient.txt", "capacity-preflight.json",
            "capacity-production.json", "stage-assets.tar")
PROBE = Path(__file__).with_name("before_claim_probe.py")


def _require(condition, reason: str) -> None:
    if not condition:
        raise RuntimeError(f"before_claim_{reason}")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(path: Path) -> dict:
    return strict_json(read_regular_bytes(path, maximum=8 * 1024 * 1024))


def _regular(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    _require(not getattr(info, "st_file_attributes", 0) & 0x400 and path.resolve() == path.absolute()
             and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
             "unsafe_path")


def _hash(path: Path) -> str:
    _regular(path)
    before = path.stat()
    digest = sha256_file(path)
    _regular(path)
    after = path.stat()
    _require(os.path.samestat(before, after) and before.st_size == after.st_size
             and before.st_mtime_ns == after.st_mtime_ns, "file_changed")
    return digest


def _publish(path: Path, value: dict) -> str:
    _regular(path.parent, directory=True)
    data = canonical_json(value) + b"\n"
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(16)}.tmp")
    with temporary.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    _require(_hash(temporary) == _digest(data), "witness_changed")
    if os.name == "nt":
        _create_absent(path, temporary)
    else:
        os.link(temporary, path)
        temporary.unlink()
    _require(_hash(path) == _digest(data), "witness_changed")
    return _digest(data)


def _confirm(path: Path, value: dict) -> str:
    if not os.path.lexists(path):
        return _publish(path, value)
    expected = _digest(canonical_json(value) + b"\n")
    _require(_hash(path) == expected, "witness_changed")
    return expected


def _pins(root: Path) -> dict:
    for directory in (root, root / "gate", root / "logs"):
        _regular(directory, directory=True)
    for name in (RECEIPT_NAME, "finalization-result.json", "reconciliation.json"):
        _require(not os.path.lexists(root / name), "conflicting_result")
    names = (*ORIGINALS, *(name for name in OPTIONAL if os.path.lexists(root / name)))
    return {name: _hash(root / name) for name in names}


def _history(root: Path, *, live_gate: bool) -> tuple[dict, dict, dict]:
    pins = _pins(root)
    identifier = root.name
    profile = identifier.split("-", 1)[0]
    _require(profile in {"295", "296"}, "profile")
    signed = verify_gate(root / "gate", TRUSTED_VM_PUBLIC_KEY, profile, allow_expired=not live_gate,
                         allow_historical_runner=not live_gate, accepted_schemas=frozenset({2}))
    manifest, evidence = signed["manifest"], signed["evidence"]
    target = validate_commit(manifest["commit_sha"])
    mode = manifest["deployment_mode"]
    _require(signed == _read(root / "gate/gate.json") and manifest == _read(root / "manifest.json")
             and manifest["profile"] == profile and manifest["release_id"] == identifier
             and identifier.split("-")[1] == target[:12] and mode in {"downtime", "blue-green"}
             and pins["gate/candidate.tar.gz"] == evidence["candidate_archive_sha256"]
             and evidence["candidate_image_id"] != evidence["production_current_image_id"], "gate_identity")
    report = manifest["recovery_gate"]
    assert_release_allowed(report, allow_historical_evidence=not live_gate)
    if report.get("schema") == 2:
        _require(report["evidence_sha256"] == pins.get("full-recovery-evidence.json")
                 and report["full_recovery_evidence"] == _read(root / "full-recovery-evidence.json"), "full_review")
    contract = _digest(committed_profile_contract(target))
    _require(manifest.get("profile_contract_sha256") == contract
             and pins.get("profile-contract.json", contract) == contract, "profile_contract")
    snapshot = _read(root / "production-snapshot.json")
    _require(snapshot_sha256(snapshot) == evidence["production_snapshot_sha256"]
             and snapshot["current_image_id"] == evidence["production_current_image_id"]
             and snapshot["production_current_commit_sha"] == validate_commit(report["base_commit"])
             and report["target_commit"] == target
             and snapshot["plan"] == plan_migrations(manifest["migration_catalog"], snapshot["schema_migrations"]),
             "baseline")
    runner = _read(root / "runner.json")
    owner = _read(root / "vm-lifecycle.json")
    _require(runner["release_id"] == owner["release_id"] == identifier and runner["profile"] == profile
             and runner["commit"] == owner["source_commit"] == target and runner["deployment_mode"] == mode
             and runner["runner_sha256"] == manifest["runner_sha256"] and runner["status"] == "failed"
             and type(runner["exit_code"]) is int and runner["exit_code"] == 1
             and type(runner["terminal_receipt_schema"]) is int and runner["terminal_receipt_schema"] == 1
             and type(runner["pid"]) is int and runner["pid"] > 0 and runner["pid"] == owner["pid"]
             and runner["process_token"] == owner["process_token"] and runner["process_token"]
             and process_identity(runner["pid"]) != runner["process_token"] and owner["lease_status"] == "retained"
             and owner["initially_running"] is True and owner["vm_started_by_release"] is False
             and owner["vm_cleanup_status"] == "retained_failure" and owner["vm_power_status"] == "running"
             and owner["lease_token"], "worker_or_owner")
    for name, stage, status in (("state.json", "vm_validate", "verified"),
                                ("release-state.json", "production_release", "failed")):
        state = _read(root / name)
        events = state["history"]
        expected = [("running", None), (status, None)]
        if stage == "vm_validate":
            expected = [("running", {"operation": "build_dependencies"}), ("running", None),
                        ("verified", {"gate_dir": str(root / "gate")})]
        _require(state["schema"] == 1 and state["release_id"] == identifier and state["stage"] == stage
                 and state["status"] == status and all(item["stage"] == stage for item in events)
                 and [(item["status"], item.get("evidence")) for item in events] == expected
                 and all(type(item.get("at")) is int for item in events)
                 and [item["at"] for item in events] == sorted(item["at"] for item in events),
                 "orchestration_history")
    failure = _read(root / "gate/production-result.json")
    history = failure.get("history")
    _require(isinstance(history, list) and len(history) == 2 and all(type(item.get("at")) is int for item in history)
             and runner["started_at"] <= history[0]["at"] <= history[1]["at"] <= runner["finished_at"]
             and failure == dict(release_id=identifier, deployment_mode=mode, status="failed", stage="failed_before_claim",
                                 history=[dict(stage="stage_assets", at=history[0]["at"]),
                                          dict(stage="failed_before_claim", at=history[1]["at"])]), "failure_history")
    config = dict(release_id=identifier, target=target, candidate=evidence["candidate_image_id"],
                  base=report["base_commit"], image=snapshot["current_image_id"], snapshot=snapshot_sha256(snapshot),
                  trust=_hash(TRUSTED_VM_PUBLIC_KEY), boot=owner["vm_boot_id"], manifest=pins["manifest.json"],
                  recovery_mode=report["mode"],
                  migration_count=len(snapshot["schema_migrations"]), started_at=history[0]["at"],
                  output={name: pins[f"gate/{name}"] for name in GATE_FILES})
    _require(pins == _pins(root), "original_changed")
    return dict(schema=1, profile=profile, original=pins, config=config), runner, manifest


def _validate_observation(config: dict, node: str, facts: dict) -> None:
    locks = facts.get("locks")
    _require(isinstance(locks, list) and len(locks) == (2 if node == "local_vm" else 1)
             and all(isinstance(pair, list) and len(pair) == 2 and all(type(number) is int and number > 0 for number in pair)
                     for pair in locks), "remote_locks")
    expected = dict(node=node, release_id=config["release_id"], locks=locks, idle=True)
    if node == "local_vm":
        expected.update(boot=config["boot"], manifest=config["manifest"], output=config["output"], task="exited",
                        probe_db="sub2api_v2_" + _digest(config["release_id"].encode())[:24],
                        isolated_resources=False, old_tag=False, dev_healthy=True)
    else:
        stage = facts.get("empty_stage")
        if stage is not None:
            _require(set(stage) == {"name_sha256", "dev", "ino", "mtime_ns", "ctime_ns"}
                     and re.fullmatch("[a-f0-9]{64}", stage["name_sha256"])
                     and all(type(stage[key]) is int and stage[key] > 0 for key in ("dev", "ino", "mtime_ns", "ctime_ns"))
                     and stage["mtime_ns"] // 10**9 >= config["started_at"] - 60, "stage_identity")
        service = facts.get("backup_service", {})
        _require(set(service) == {"enabled", "is_active_exit", "ActiveState", "SubState", "MainPID", "ControlPID",
                                  "ExecMainStatus", "ExecMainExitTimestampMonotonic"}
                 and service["enabled"] in ("enabled", "static", "indirect", "disabled")
                 and service["is_active_exit"] == 3 and service["MainPID"] == service["ControlPID"] == "0"
                 and (service["ActiveState"], service["SubState"]) in (("inactive", "dead"), ("failed", "failed"))
                 and all(re.fullmatch("[0-9]{1,20}", service[key]) for key in ("ExecMainStatus", "ExecMainExitTimestampMonotonic")),
                 "backup_service")
        _require(facts.get("port") in ("18080", "18081")
                 and all(re.fullmatch("[a-f0-9]{64}", facts.get(key, "")) for key in ("slot_sha256", "upstream_sha256")),
                 "production_route")
        expected.update(slot_sha256=facts["slot_sha256"], upstream_sha256=facts["upstream_sha256"], port=facts["port"],
                        image=config["image"], base=config["base"], snapshot=config["snapshot"], trust=config["trust"],
                        migration_count=config["migration_count"], active_claim=False, release_directory=False,
                        consumed=False, state=False, prepared=False, candidate_image=False, candidate_container=False,
                        active_slot_healthy=True, nginx=True, backup_timer=True, backup_service=service, empty_stage=stage)
    _require(canonical_json(expected) == canonical_json(facts), "remote_state")


def _observe(ssh, config: dict, *, vm_only=False) -> dict:
    script = read_regular_bytes(PROBE, maximum=65536)
    observed = {}
    for node in (("local_vm",) if vm_only else ("local_vm", "racknerd")):
        challenge = secrets.token_hex(32)
        params = dict(config, challenge=challenge, snapshot_script=snapshot_script())
        payload = script + b"\nmain(" + repr(params).encode() + b", " + repr(node == "local_vm").encode() + b")\n"
        ssh.assert_configuration_current()
        reply = ssh.run_with_input(node, "exec python3 -I -B -", {"facts"}, payload, timeout=120).values
        _require(set(reply) == {"facts"} and len(reply["facts"]) <= 16384, "remote_response")
        facts = strict_json(base64.b64decode(reply["facts"], validate=True))
        _require(facts.pop("challenge", None) == challenge, "remote_challenge")
        _validate_observation(config, node, facts)
        observed[node] = facts
    return observed


def _verify_copies(attempt: Path, config: dict) -> None:
    _regular(attempt / "gate", directory=True)
    for name, digest in config["output"].items():
        _require(_hash(attempt / "gate" / name) == digest, "gate_copy_changed")


def _resume(root: Path, attempt: Path, intent: dict, ssh, guard) -> dict:
    from .supervisor import _verified_evidence_view

    config = intent["source"]["config"]
    profile = intent["source"]["profile"]
    doctor = ReleaseDoctor(profile, config["target"], runner=ssh)
    before = doctor.run(require_ingress_policy=False)
    _require(before.get("production_current_image_id") == config["image"]
             and before.get("production_current_commit_sha") == config["base"], "doctor_baseline")
    gate = attempt / "gate"
    gate.mkdir(mode=0o700)
    for name in GATE_FILES:
        with (root / "gate" / name).open("rb") as source, (gate / name).open("xb") as destination:
            shutil.copyfileobj(source, destination)
    _verify_copies(attempt, config)

    def before_upload():
        guard()
        _verify_copies(attempt, config)
        _require(_history(root, live_gate=True)[0] == intent["source"], "gate_changed")
        _require(_observe(ssh, config) == intent["observations"], "remote_changed")
        guard()
        _verify_copies(attempt, config)
        verify_gate(gate, TRUSTED_VM_PUBLIC_KEY, profile, accepted_schemas=frozenset({2}))

    release = ProductionRelease(gate, profile, environment=doctor.environment, before_claim_guard=before_upload)
    state = RunState.create(attempt / "release-state.json", root.name)
    state.transition("production_release", "running")
    try:
        release.execute()
    except BaseException:
        state.transition("production_release", "blocked_reconciliation")
        raise
    state.transition("production_release", "verified")
    result = _verified_evidence_view(root.name, resumed=True)
    after = doctor.run()
    _require(after.get("production_current_image_id") == config["candidate"]
             and after.get("production_current_commit_sha") == config["target"], "doctor_candidate")
    return result


def _attempt_files(attempt: Path) -> dict:
    names = ("release-state.json", "gate/production-result.json", "capacity-production.json",
             "profile-contract.json", "gate/backup-recipient.txt", *(f"gate/{name}" for name in GATE_FILES))
    if os.path.lexists(attempt / "gate"):
        _regular(attempt / "gate", directory=True)
    return {name: _hash(attempt / name) for name in names if os.path.lexists(attempt / name)}


def _result_evidence(attempt: Path, source: dict, result: dict) -> dict:
    files = _attempt_files(attempt)
    if not result:
        _require(not os.path.lexists(attempt / "recovery-request.json"), "recovery_pending")
        if "gate/production-result.json" in files:
            production = _read(attempt / "gate/production-result.json")
            stages = [event["stage"] for event in production["history"]]
            _require(production["release_id"] == source["config"]["release_id"]
                     and stages in ([], ["resume_before_claim_blocked"], ["stage_assets"],
                                    ["stage_assets", "failed_before_claim"])
                     and production["stage"] == (stages[-1] if stages else "init") and production["status"] in
                     ("failed", "blocked_reconciliation", "running"), "claim_possible")
        return {"application_deployed": False, "files": files}
    _verify_copies(attempt, source["config"])
    identifier = source["config"]["release_id"]
    production = _read(attempt / "gate/production-result.json")
    state = _read(attempt / "release-state.json")
    if result.get("status") == "recovered":
        request = _read(attempt / "recovery-request.json")
        _require(request["files"] == files and request["intent_sha256"] == _hash(attempt / "intent.json")
                 and request["release_id"] == identifier == production["release_id"] == state["release_id"]
                 and result["release_id"] == identifier and result["claim_final_state"] == "recovered", "recovery_changed")
        validate_recovered_claim_evidence(result["evidence"], source["config"]["candidate"], source["config"]["image"])
        return {"application_deployed": False, "verified_result": result, "files": files,
                "recovery_request_sha256": _hash(attempt / "recovery-request.json")}
    _require(not os.path.lexists(attempt / "recovery-request.json"), "recovery_pending")
    _require(production.get("release_id") == state.get("release_id") == result.get("release_id") == identifier
             and production.get("deployment_mode") == _read(attempt / "gate/gate.json")["manifest"]["deployment_mode"]
             and result.get("running_image_id") == source["config"]["candidate"] and result.get("claim_final_state") == "consumed",
             "resumed_identity")
    return {"application_deployed": True, "doctor": "verified", "verified_result": result, "files": files,
            "orchestration_status": state["status"]}


def _intent(attempt: Path, source: dict) -> dict:
    _regular(attempt, directory=True)
    _require(os.path.lexists(attempt / "intent.json"), "missing_intent")
    intent = _read(attempt / "intent.json")
    _require(intent.get("source") == source and intent.get("operation") == attempt.name.removeprefix("before-claim-")
             and re.fullmatch("[0-9a-f]{64}", intent["executor"]),
             "intent_changed")
    observations = intent["observations"]
    _require(set(observations) == {"local_vm", "racknerd"}, "observation_missing")
    for node, facts in observations.items():
        _validate_observation(source["config"], node, facts)
    return intent


def _commitment(attempt: Path, source: dict, result: dict) -> dict:
    intent = _intent(attempt, source)
    _require(not result or intent["operation"] == "resume", "intent_changed")
    return {"release_id": source["config"]["release_id"], "intent_sha256": _hash(attempt / "intent.json"),
            **_result_evidence(attempt, source, result)}


def _receipt(root: Path, attempt: Path, commitment: dict, record: dict, owner: dict) -> dict:
    _require(_read(attempt / "evidence.json") == commitment and _hash(attempt / "evidence.json") == record["evidence_sha256"]
             and _read(root / "vm-finalization.json") == record and _read(root / "vm-finalization-owner.json") == owner
             and vm.finalization_mode(record) == vm.FINALIZATION_PRESERVE and record["status"] == "verified", "evidence_changed")
    return {"release_id": root.name, "evidence_sha256": record["evidence_sha256"],
            "vm_finalization_sha256": _hash(root / "vm-finalization.json"),
            "released_owner_sha256": _digest(canonical_json(vm._finalization_owner(owner, record)) + b"\n")}


def _check_receipt(root: Path, attempt: Path, source: dict, result: dict, settings) -> dict:
    _regular(attempt, directory=True)
    record, owner = vm._validate_finalization_record(root, settings, root.name, source["config"]["target"])
    receipt = _receipt(root, attempt, _commitment(attempt, source, result), record, owner)
    for name in ("commit-ready.json", "receipt.json"):
        _require(read_regular_bytes(attempt / name, maximum=4096) == canonical_json(receipt) + b"\n", "receipt_changed")
    return receipt


def verified_resume(root: Path) -> dict:
    from .supervisor import _verified_evidence_view

    source, _, _ = _history(root, live_gate=False)
    settings = vm.load_settings()
    _require(settings is not None and not os.path.lexists(root / "before-claim-preserve"), "resume_conflict")
    result = _verified_evidence_view(root.name, resumed=True, allow_historical_runner=True, consumed_reconciliation=True)
    receipt = _check_receipt(root, root / "before-claim-resume", source, result, settings)
    return dict(result, before_claim_resumed=True, before_claim_evidence_sha256=receipt["evidence_sha256"])


def _recover(root: Path, attempt: Path, source: dict, ssh, guard) -> dict:
    from . import supervisor

    config = source["config"]
    _verify_copies(attempt, config)
    production = _read(attempt / "gate/production-result.json")
    state = _read(attempt / "release-state.json")
    _require(production["release_id"] == state["release_id"] == root.name
             and production["deployment_mode"] == _read(root / "manifest.json")["deployment_mode"]
             and state["stage"] == "production_release" and state["status"] in ("running", "blocked_reconciliation")
             and production["status"] != "verified" and production["history"][0]["stage"] == "stage_assets",
             "recovery_source")
    request = dict(release_id=root.name, files=_attempt_files(attempt), intent_sha256=_hash(attempt / "intent.json"))
    request_path = attempt / "recovery-request.json"
    inspection = supervisor._inspect_reconciliation(root.name)
    decision = inspection["decision"]
    _require(inspection["runner_exit_proven"] is True and not inspection["runner_alive"]
             and inspection["candidate_image_id"] == config["candidate"]
             and decision in ("already_recovered", "claim_only_recover", "downtime_resume_old", "downtime_finish_old"),
             "recovery_blocked")
    if decision == "already_recovered" or (decision == "downtime_finish_old" and inspection["active_claim"] == "absent"):
        _confirm(request_path, request)
    else:
        _require(not os.path.lexists(request_path), "recovery_already_requested")
        _require(not os.path.lexists(attempt / "evidence.json"), "evidence_exists")
        document = _read(root / "gate/gate.json")
        if decision == "claim_only_recover":
            supervisor._prove_pre_state_claim(root, document)
            script = supervisor._pre_state_recovery_script(root, document)
        guard()
        _require(_attempt_files(attempt) == request["files"], "recovery_changed")
        _publish(request_path, request)
        if decision == "claim_only_recover":
            ssh.run("racknerd", script, {"release_claim_reconciled", "plaintext_state_removed"}, timeout=600,
                    allow_stderr=True)
        else:
            supervisor._resume_interrupted_downtime(root.name, resumed=True)
    guard()
    evidence = _recovery_proof(ssh, config)
    return dict(release_id=root.name, status="recovered", claim_final_state="recovered", evidence=evidence)


def _recovery_proof(ssh, config: dict) -> dict:
    script = recovered_claim_probe_script(
        config["release_id"], config["candidate"], config["output"]["gate.json"], config["output"]["gate.sig"])
    script += '\ntest -s "$recovered/plaintext-cleaned"\n'
    proof = ssh.run("racknerd", script, RECOVERED_CLAIM_FIELDS, timeout=300).values
    return validate_recovered_claim_evidence(proof, config["candidate"], config["image"])


def verified_recovery(root: Path) -> dict:
    result = terminal_view(root)
    _require(result["status"] == "recovered", "not_recovered")
    attempt = root / "before-claim-resume"
    source, _, _ = _history(root, live_gate=False)
    _intent(attempt, source)
    ssh = SSHRunner(require_environment=True)
    ssh.event_log_path = ssh.release_id = ssh.deployment_mode = None
    proof = _recovery_proof(ssh, source["config"])
    _require(proof == _read(attempt / "evidence.json")["verified_result"]["evidence"]
             and terminal_view(root) == result, "recovery_changed")
    return dict(result, recovery_stage="recovered_after_interruption", candidate_image_id=source["config"]["candidate"],
                running_image_id=proof["running_image_id"])


def _consumed(root: Path, attempt: Path, source: dict, ssh) -> dict:
    from . import supervisor
    from .finalization import _remote_consumed

    config = source["config"]
    _verify_copies(attempt, config)
    result = supervisor._verified_evidence_view(root.name, resumed=True, allow_historical_runner=True,
                                              consumed_reconciliation=True)
    _result_evidence(attempt, source, result)
    production = _read(attempt / "gate/production-result.json")
    _remote_consumed(ssh, _read(root / "manifest.json"), config["candidate"], source["original"],
                     backup_evidence=supervisor._final_evidence(production))
    after = ReleaseDoctor(source["profile"], config["target"], runner=ssh).run()
    _require(after.get("production_current_image_id") == config["candidate"]
             and after.get("production_current_commit_sha") == config["target"], "doctor_candidate")
    return result


def terminal_view(root: Path) -> dict:
    attempt = root / "before-claim-resume"
    if not os.path.lexists(attempt):
        attempt = root / "before-claim-preserve"
    else:
        _require(not os.path.lexists(root / "before-claim-preserve"), "resume_conflict")
    _regular(attempt, directory=True)
    evidence = _read(attempt / "evidence.json")
    if evidence.get("application_deployed") is True:
        return verified_resume(root)
    source, _, _ = _history(root, live_gate=False)
    settings = vm.load_settings()
    _require(settings is not None, "settings_missing")
    result = evidence.get("verified_result", {})
    receipt = _check_receipt(root, attempt, source, result, settings)
    return dict(release_id=root.name, status=result.get("status", "released_preserved_running"),
                application_deployed=False, claim_final_state=result.get("claim_final_state", "unclaimed"),
                evidence_sha256=receipt["evidence_sha256"])


def reconcile(root: Path, operation: str) -> dict:
    _require(operation in ("resume", "preserve", "verify", "close", "finalize", "recover"), "invalid_operation")
    resume = operation == "resume"
    new = operation in ("resume", "preserve")
    attempt = root / "before-claim-resume"
    if new:
        for name in ("before-claim-resume", "before-claim-preserve", "vm-finalization.json"):
            _require(not os.path.lexists(root / name), "attempt_exists")
        if not resume:
            attempt = root / "before-claim-preserve"
    elif not os.path.lexists(attempt):
        _require(operation in ("verify", "close"), "missing_attempt")
        attempt = root / "before-claim-preserve"
    else:
        _require(not os.path.lexists(root / "before-claim-preserve"), "resume_conflict")
    source, runner, _ = _history(root, live_gate=resume)
    config = source["config"]
    if not new:
        intent = _intent(attempt, source)
        intent_hash = _hash(attempt / "intent.json")
        observations = intent["observations"]
    settings = vm.load_settings()
    _require(settings is not None, "settings_missing")
    shared = vm._shared_dir(settings)
    ssh = SSHRunner(require_environment=True)
    ssh.event_log_path = ssh.release_id = ssh.deployment_mode = None
    preserved = dict(release_id=root.name, status="released_preserved_running", application_deployed=False)
    if operation == "verify":
        with vm.shared_lock(settings, shared):
            receipt = _check_receipt(root, attempt, source, {}, settings)
            _require(_hash(shared / "owner.json") == receipt["released_owner_sha256"], "released_owner_changed")
            probe = vm.VMLease(root, root.name, ssh, commit=config["target"])
            _require(probe.settings == settings and probe._running(), "vm_changed")
            _require(_observe(ssh, config) == _read(attempt / "intent.json")["observations"], "remote_changed")
            _require(_pins(root) == source["original"] and probe._running() and settings == vm.load_settings()
                     and _check_receipt(root, attempt, source, {}, settings) == receipt
                     and _hash(shared / "owner.json") == receipt["released_owner_sha256"], "verification_changed")
            return dict(preserved, evidence_sha256=receipt["evidence_sha256"])

    if new:
        _require(_hash(shared / "owner.json") == source["original"]["vm-lifecycle.json"], "retained_owner_changed")
    if os.path.lexists(root / "vm-finalization-owner.json"):
        _require(_hash(root / "vm-finalization-owner.json") == source["original"]["vm-lifecycle.json"], "owner_snapshot_changed")
    with vm.RetainedVMFinalization(root, root.name, config["target"], runner, process_identity=process_identity,
                                   ssh=ssh, preserve_running_vm=True) as lease:
        _require(lease.shared == shared and lease.settings == settings, "lease_changed")
        if new:
            _require(lease.record["status"] == "ready" and not lease.completed, "lease_changed")
            observations = _observe(ssh, config)
            attempt.mkdir(mode=0o700)
            intent = dict(operation=operation, source=source, observations=observations, executor=runner_checksum())
            intent_hash = _publish(attempt / "intent.json", intent)
        elif lease.completed:
            commitment = _read(attempt / "evidence.json")
            result = commitment.get("verified_result", {})
            _require(commitment == _commitment(attempt, source, result), "evidence_changed")
            expected_operation = {"verified": "finalize", "recovered": "recover", None: "close"}[result.get("status")]
            _require(operation == expected_operation or
                     (operation == "close" and not os.path.lexists(attempt / "receipt.json")), "terminal_operation")
            ready = _receipt(root, attempt, commitment, lease.record, lease.original_owner)
            _require(_hash(shared / "owner.json") == ready["released_owner_sha256"]
                     and _hash(attempt / "commit-ready.json") == _digest(canonical_json(ready) + b"\n"), "owner_changed")
            _confirm(attempt / "receipt.json", ready)
            return terminal_view(root)
        executor = runner_checksum()

        def guard():
            lease._assert_unchanged()
            ssh.assert_configuration_current()
            _require(lease.settings == settings == vm.load_settings() and lease._running()
                     and _hash(attempt / "intent.json") == intent_hash and _pins(root) == source["original"]
                     and _hash(TRUSTED_VM_PUBLIC_KEY) == config["trust"] and runner_checksum() == executor
                     and (not new or executor == intent["executor"])
                     and _hash(shared / "owner.json") == source["original"]["vm-lifecycle.json"], "source_changed")

        guard()
        if operation in ("recover", "finalize"):
            _require(_observe(ssh, config, vm_only=True)["local_vm"] == observations["local_vm"], "vm_changed")
            result = (_recover(root, attempt, source, ssh, guard) if operation == "recover"
                      else _consumed(root, attempt, source, ssh))
        elif resume:
            result = _resume(root, attempt, intent, ssh, guard)
        else:
            result = {}
            if not new:
                _require(_observe(ssh, config) == observations, "remote_changed")
        guard()
        commitment = _commitment(attempt, source, result)
        evidence_hash = _confirm(attempt / "evidence.json", commitment)
        ready = None

        def before_owner_commit():
            nonlocal ready
            guard()
            _require(_hash(attempt / "evidence.json") == evidence_hash
                     and _commitment(attempt, source, result) == commitment, "evidence_changed")
            if lease.record["status"] == "finalizing":
                return
            if not result:
                _require(_observe(ssh, config) == observations, "remote_changed")
            ready = _receipt(root, attempt, commitment, lease.record, lease.original_owner)
            _confirm(attempt / "commit-ready.json", ready)
            guard()

        lease.complete(evidence_sha256=evidence_hash, before_owner_commit=before_owner_commit)
        _require(lease.completed and ready and _hash(shared / "owner.json") == ready["released_owner_sha256"]
                 and _read(attempt / "commit-ready.json") == ready, "owner_commit_unconfirmed")
        _publish(attempt / "receipt.json", ready)
        _check_receipt(root, attempt, source, result, settings)
        return result or dict(preserved, evidence_sha256=evidence_hash)

"""Close a retained Full DR lease after a proven failure before capture."""
from __future__ import annotations

import argparse
import contextlib
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import stat
import sys
import tempfile
import time

SCRIPTS = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    runpy.run_path(str(SCRIPTS / "release.py"))["_maintenance_imports"](SCRIPTS)
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import binding as driver_binding
from release import atomic, full_recovery_session as session
from release.process import process_identity, run_hidden
from release.state import RunLock

PURPOSE = "full-dr-precapture-release"
SHA = r"[0-9a-f]{64}"
AUTHORITY = "precapture-authority.json"
JOURNAL = ("start.json", "receipt.json", "post.json", "exit.json")
STREAMS = ("start.json", "exit.json", "stdout", "stderr")
PHASE_CODES = {"hold": 2, "capture": 1, "retain": 0}
ADDITIONAL_ABSENCE = {
    "capture-capacity-preflight.json", "capacity-before_capture.json",
    "capture-meter-intent.json", "archive-capacity-meter.json", "capture-capacity.json",
    "phase-capture-uncertain.json", ".dispatching", "terminal-request.pending",
    "locks-abort.json", "locks-release.json", "locks-release-reconciliation.json",
    "guest-manifest.json", "signed-verification.json",
}
RECORD_FILES = {
    "intent": "drill-intent.json", "start": "phase-capture-start.json",
    "exit": "phase-capture-exit.json", "holder": "hold-locks.py",
    "active": "locks-active-lease.json", "retain": "locks-retain.json",
    "request": "locks-release-intent.json", "fact": "locks-release-fact.json",
    "lifecycle": "vm-lifecycle.json", "terminal": "locks-status.json",
    "local_locks": "locks-local-identity.json",
}
FROZEN_OUTPUTS = {
    "classification.json", "closure-receipt.json", "episode-pins.json", "helper", "helper.tar",
    "phase-sources.json", "review-objects.idx", "review-objects.pack", "user-authorization.txt",
}
OWNER_FIELDS = set(
    "schema initially_running lease_status lease_token pid process_token release_id source_commit "
    "updated_at vm_boot_id vm_cleanup_status vm_identity vm_power_status vm_started_by_release".split()
)


def need(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def wire(value):
    return atomic.canonical_json(value) + b"\n"


def same(observed, expected, reason):
    need(wire(observed) == wire(expected), reason)


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def read(path, expected=None, limit=2 * 1024 * 1024):
    data = session._read(path, limit)
    need(expected is None or digest(data) == expected, "evidence_digest_changed")
    return data


def absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise RuntimeError("unexpected_path:" + path.name)


def directory_identity(path):
    session._directory(path)
    info = path.lstat()
    return info.st_dev, info.st_ino


def inventory(base):
    """Fingerprint complete evidence trees, including empty directories."""
    entries = {}
    session._directory(base)
    pending = [base]
    while pending:
        parent = pending.pop()
        for path in parent.iterdir():
            info = path.lstat()
            name = path.relative_to(base).as_posix()
            need(not getattr(info, "st_file_attributes", 0) & 0x400, "evidence_reparse_point")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                entries[name] = None
            else:
                need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_evidence_file")
                entries[name] = atomic.hash_replaceable_file(path)
    return entries


def terminal_chain(doc, hashes, review):
    active, lifecycle, status = (doc[key] for key in ("active", "lifecycle", "terminal"))
    intent, start, end = (doc[key] for key in ("intent", "start", "exit"))
    request, fact = doc["request"], doc["fact"]
    need(set(active) == OWNER_FIELDS and type(active["schema"]) is int and active["schema"] == 1
         and active["initially_running"] is True and active["vm_started_by_release"] is False
         and active["lease_status"] == "active" and active["vm_cleanup_status"] == "pending"
         and active["vm_power_status"] == "running" and matches(active["process_token"], r"win:[1-9][0-9]*")
         and matches(active["lease_token"], r"[0-9a-f]{32}") and type(active["pid"]) is int and active["pid"] > 0
         and matches(active["vm_boot_id"], session._UUID) and matches(active["vm_identity"], SHA)
         and active["source_commit"] == intent["target_commit"] and active["release_id"] == intent["source_release_id"],
         "active_owner_unproven")
    same(lifecycle, dict(active, lease_status="retained", vm_cleanup_status="retained_failure",
                         updated_at=lifecycle["updated_at"]), "retained_owner_changed")
    identity = {key: intent[key] for key in ("drill_id", "target_commit", "source_release_id")}
    need(matches(identity["drill_id"], session._DRILL) and matches(identity["source_release_id"], session._RELEASE),
         "drill_identity_unproven")
    run_binding = " ".join((*identity.values(), hashes["intent"]))
    same(start, dict(phase="capture", drill_id=intent["drill_id"], intent_sha256=hashes["intent"]),
         "capture_start_unproven")
    same(end, dict(phase="capture", start_sha256=hashes["start"], returncode=1, exited_at=end["exited_at"]),
         "capture_exit_unproven")
    reason = {"failed_phase": "capture", "failure_sha256": hashes["exit"]}
    same(doc["retain"], dict(intent_sha256=hashes["intent"], binding=run_binding, reason=reason),
         "retain_control_unproven")
    remote = status["remote"]
    session._validate_remote(remote, active["vm_boot_id"])
    holder = dict(schema=1, **identity, pid=active["pid"], process_token=active["process_token"],
                  holder_sha256=hashes["holder"], owner_sha256=hashes["active"], remote=remote,
                  vm_boot_id=active["vm_boot_id"], review_sha256=review, started_at=status["started_at"],
                  requested="retain")
    release = dict(holder, binding=run_binding, drill_intent_sha256=hashes["intent"],
                   control_sha256=hashes["retain"], read_only_after_request=True)
    same(request, dict(release, status="release_requested", requested_at=request["requested_at"]),
         "release_intent_unproven")
    exit_fact = dict(release_intent_sha256=hashes["request"], remote_exit_proven=True,
                     remote_released_at=fact["remote_released_at"])
    same(fact, dict(release, status="remote_released", **exit_fact), "remote_exit_unproven")
    same(status, dict(holder, **exit_fact, status="failed_retained", completed_at=status["completed_at"],
                      heartbeat_at=status["heartbeat_at"], remote_fact_sha256=hashes["fact"],
                      global_release_lock=True, canonical_vm_guard=True, remote_vm_gate_lock=True,
                      remote_unit_lock=True, remote_vm_gate_mode="WRITE", remote_unit_mode="READ",
                      vm_cleanup_status="retained_failure", vm_power_status="running", run_binding=run_binding),
         "holder_terminal_unproven")
    stamps = [active["updated_at"], status["started_at"], end["exited_at"], request["requested_at"],
              fact["remote_released_at"], lifecycle["updated_at"], status["completed_at"]]
    need(all(type(stamp) is int and stamp > 0 for stamp in stamps) and stamps == sorted(stamps)
         and stamps[-1] <= time.time() and type(status["heartbeat_at"]) is int
         and stamps[1] <= status["heartbeat_at"] <= stamps[3], "inner_chronology_unproven")
    return reason


def capacity_output(row, doc, intent_sha256, admission_sha256):
    intent = doc["intent"]
    need(all(row.get(key) == intent[key] for key in ("drill_id", "target_commit", "source_release_id"))
         and row.get("intent_sha256") == intent_sha256
         and row.get("capacity_admission_sha256") == admission_sha256
         and row.get("production_app_postgres_redis_health") == "healthy"
         and row.get("capacity_ready") == "true", "pre_capture_capacity_output_unproven")


def receipt_set(base, expected_start, doc, admission_sha256, expected_digest):
    hashes, times, processes, logs = {}, {}, [], {}
    for phase, code in PHASE_CODES.items():
        folder = base / phase
        session._directory(folder)
        need({entry.name for entry in folder.iterdir()} == set(STREAMS), "outer_receipt_inventory_changed")
        data = {name: read(folder / name) for name in STREAMS}
        for name, raw in data.items():
            hashes[phase + "/" + name] = digest(raw)
        start, end = (session._object(data[name]) for name in STREAMS[:2])
        same(start, dict(expected_start, phase=phase, started_at=start["started_at"]),
             "outer_receipt_start_changed")
        # A wrapper may miss the start token for a short-lived child. Its
        # recorded PID must still be wholly absent at execution time.
        process = {"pid": end["pid"]}
        if "process_token" in end:
            token = end["process_token"]
            need(token is None or matches(token, r"win:[1-9][0-9]*"), "outer_process_identity_invalid")
            process["process_token"] = token
        same(end, dict(schema=1, phase=phase, start_sha256=digest(data["start.json"]), returncode=code,
                       stdout_sha256=digest(data["stdout"]), stderr_sha256=digest(data["stderr"]),
                       exited_at=end["exited_at"], **process), "outer_exit_unproven")
        need(type(end["pid"]) is int and end["pid"] > 0 and not data["stderr"], "outer_process_or_stderr_unproven")
        need(type(start["started_at"]) is int and type(end["exited_at"]) is int
             and 0 < start["started_at"] <= end["exited_at"] <= time.time(), "outer_time_unproven")
        processes.append(end["pid"])
        times[phase] = start["started_at"], end["exited_at"]
        logs[phase] = [session._object(line) for line in data["stdout"].splitlines()]

    terminal = doc["terminal"]
    hold_start, hold_end = times["hold"]
    capture_start, capture_end = times["capture"]
    retain_start, retain_end = times["retain"]
    pids = (*processes, terminal["pid"])
    need(len(set(pids)) == len(pids) and hold_start <= terminal["started_at"] <= capture_start
         <= doc["exit"]["exited_at"] <= capture_end <= retain_start <= retain_end <= hold_end
         and retain_start <= doc["request"]["requested_at"] <= terminal["remote_released_at"]
         and terminal["completed_at"] <= hold_end, "outer_chronology_unproven")

    def blocked(phase, code):
        return dict(status="blocked", phase=phase, exit_code=code, inspect_before_any_further_action=True)

    drill = doc["intent"]["drill_id"]
    hold = logs["hold"]
    need(len(hold) == 5, "native_preflight_stream_unproven")
    capacity, vm = hold[:2]
    intent_sha = expected_start["intent_sha256"]
    capacity_output(capacity, doc, intent_sha, admission_sha256)
    need(vm.get("phase") == "preflight" and vm.get("drill_id") == drill and vm.get("intent_sha256") == intent_sha
         and vm.get("capacity_admission_sha256") == admission_sha256
         and vm.get("budget_sha256") == digest(atomic.canonical_json(capacity))
         and vm.get("archive_meter_sha256") is None
         and vm.get("vm_boot_id") == terminal["vm_boot_id"]
         and all(vm.get(key) is True for key in ("production_ready", "local_ready", "vm_ready", "ready"))
         and type(vm.get("observed_at")) is int and hold_start <= vm["observed_at"] <= terminal["started_at"],
         "native_preflight_stream_unproven")
    same(hold[2:], [dict(status="held", drill_id=drill),
                        dict(status="failed_retained", drill_id=drill, vm_cleanup_status="retained_failure"),
                        blocked("hold", 2)], "hold_stream_changed")
    capture = logs["capture"]
    if len(capture) == 3:
        capacity_output(capture[0], doc, intent_sha, admission_sha256)
        capture = capture[1:]
    need(len(capture) == 2 and matches(capture[0].get("error_type"), r"[A-Za-z][A-Za-z0-9_]*"),
         "capture_stream_unproven")
    same(capture, [dict(stage="capture_blocked", evidence_preserved=True,
                        error_type=capture[0]["error_type"]), blocked("capture", 1)],
         "capture_stream_changed")
    same(logs["retain"], [dict(status="request_submitted_check_holder_exit", action="retain")],
         "retain_stream_changed")
    fingerprint = digest(wire(hashes))
    need(expected_digest is None or fingerprint == expected_digest, "outer_receipt_digest_changed")
    return fingerprint, pids


def local_locks(row, doc, hashes):
    life = doc["lifecycle"]
    same(row, dict(schema=1, drill_id=doc["intent"]["drill_id"], intent_sha256=hashes["intent"],
                   pid=life["pid"], process_token=life["process_token"], locks=row["locks"]),
         "local_locks_scope_changed")
    locks = row["locks"]
    need(set(locks) == {"local_global", "local_vm"}, "local_locks_unproven")
    for pair in locks.values():
        need(isinstance(pair, list) and len(pair) == 2 and all(type(value) is int for value in pair)
             and pair[0] >= 0 and pair[1] > 0, "local_lock_identity_unproven")
    need(locks["local_global"] != locks["local_vm"], "local_locks_coincide")
    return locks


@dataclass(frozen=True)
class Case:
    run: Path
    work: Path
    observation: Path
    plan: dict
    documents: dict
    owner: bytes
    evidence: dict
    absent_names: frozenset
    holder: dict
    authority: dict

    @property
    def journal(self):
        return self.run.parent / ("precapture-" + self.run.name.removeprefix("run-"))

    def verify_evidence(self):
        self.check_absence()
        for label, path in (("run", self.run), ("work", self.work), ("observation", self.observation)):
            same(inventory(path), self.evidence[label], "evidence_tree_changed:" + label)
        driver_binding.verify_run(self.run, self.plan["source_manifest_sha256"])
        need(digest(read(Path(__file__).resolve())) == self.plan["tool_sha256"], "precapture_source_changed")

    def check_absence(self):
        for name in self.absent_names:
            absent(self.run / name)


def authority_spec(path):
    raw = read(path)
    spec = session._object(raw)
    need(set(spec) == {"schema", "orca_exe", "orca_exe_sha256", "orca_run", "review_task", "execute_task",
                       "ssh_config_sha256"} and type(spec["schema"]) is int and spec["schema"] == 1
         and matches(spec["orca_exe_sha256"], SHA) and matches(spec["ssh_config_sha256"], SHA)
         and matches(spec["orca_run"], r"run_[a-f0-9]+")
         and all(matches(spec[name], r"task_[a-f0-9]+") for name in ("review_task", "execute_task"))
         and spec["review_task"] != spec["execute_task"]
         and isinstance(spec["orca_exe"], str) and Path(spec["orca_exe"]).is_absolute(),
         "authority_registration_unproven")
    return spec, digest(raw)


def read_case(run, manifest_sha256, receipts_sha256=None):
    from release.backup_keys import default_root
    from release.recovery_bundle import recovery_bundle_sha256, verify_recovery_bundle

    need(matches(manifest_sha256, SHA), "invalid_manifest_digest")
    manifest = driver_binding.verify_run(run, manifest_sha256)
    observation, work = driver_binding.run_paths(run)
    absent(work / "offline-only.json")
    frozen_intent = driver_binding.verify_frozen(run, manifest, manifest_sha256)
    source = manifest["files"]
    need(len(source) == 19 and manifest["mode"] == "downtime", "driver_manifest_unproven")
    evidence = {name: inventory(path) for name, path in (("run", run), ("work", work), ("observation", observation))}
    originals = {name: read(run / file, evidence["run"][file]) for name, file in RECORD_FILES.items()}
    hashes = {name: digest(raw) for name, raw in originals.items()}
    doc = {name: session._object(raw) for name, raw in originals.items() if name != "holder"}
    same(doc["intent"], frozen_intent, "frozen_intent_changed")
    completed = session._object(read(work / "freeze-completed.json", evidence["work"]["freeze-completed.json"]))
    same(completed, {"intent_sha256": hashes["intent"],
                     "review_material_sha256": evidence["work"]["review-material.json"]}, "freeze_completion_changed")
    for name in ("active", "lifecycle", "terminal", "request", "fact"):
        need(wire(doc[name]) == originals[name], "native_lease_bytes_changed")
    # Execute only a driver matched to the repository source by verify_run.
    need(hashes["holder"] == source["hold-locks.py"], "holder_source_changed")
    holder = runpy.run_path(str(run / "hold-locks.py"))
    driver = holder["DRIVER"]
    driver["clean"](manifest["target_commit"], pushed=True)
    review = driver["reviewed_driver"](doc["intent"])
    need(matches(review, SHA), "driver_review_unproven")
    _, admission = driver["capacity_admission"](doc["intent"])
    need(matches(admission["capacity_source_sha256"], SHA), "capacity_review_unproven")
    reason = terminal_chain(doc, hashes, review)
    need(holder["run_binding"](doc["intent"]) == doc["terminal"]["run_binding"]
         and holder["control"](doc["intent"], doc["terminal"]["run_binding"]) == "retain"
         and driver["phase_state"](doc["intent"]) == ("capture", doc["exit"])
         and driver["retention_reason"](doc["intent"]) == reason, "native_phase_not_retained_before_capture")
    names = holder["SIDE_EFFECTS"]
    need(len(names) == len(set(names)) == 19 and all(Path(name).name == name for name in names),
         "native_effects_inventory_changed")
    missing = frozenset(names) | ADDITIONAL_ABSENCE
    for name in missing:
        absent(run / name)
    permitted = (set(source) | set(RECORD_FILES.values()) | FROZEN_OUTPUTS | driver_binding.EPISODE_FILES.keys()
                 | driver_binding.OWNER_FILES.keys() | {driver["DRIVER_REVIEW"], driver["TRANSFER_REVIEW"]})
    if manifest.get("guest_storage_report_sha256") is not None:
        permitted |= {driver[key] for key in ("GUEST_STORAGE_TEST_REPORT", "GUEST_STORAGE_TEST_OUTPUT",
                                              "GUEST_STORAGE_ASSET_PROOF")}
    for name, fingerprint in evidence["run"].items():
        if "/" not in name:
            need(name in permitted and (fingerprint is None) == (name == "helper"),
                 "pre_capture_inventory_unrecognized")
    if "helper" in evidence["run"]:
        helper = run / "helper"
        bundle = session._object(read(helper / "recovery-helper-bundle.json"))
        need(recovery_bundle_sha256(bundle) == doc["intent"]["bundle_sha256"], "helper_bundle_differs")
        verify_recovery_bundle(helper, bundle)
    key_root = default_root()
    need(key_root.is_absolute(), "key_storage_scope_unproven")
    relative = run.relative_to(driver_binding.ROOT).as_posix()
    receipt_digest, pids = receipt_set(
        work / "receipts", dict(schema=1, run=relative, intent_sha256=hashes["intent"], review_sha256=review,
                               source_manifest_sha256=manifest_sha256), doc, admission["capacity_source_sha256"],
        receipts_sha256)
    config, config_hash = authority_spec(work / AUTHORITY)
    plan = dict(schema=1, purpose=PURPOSE, run=relative, target_commit=manifest["target_commit"],
                profile=manifest["profile"], drill_id=doc["intent"]["drill_id"],
                source_release_id=doc["intent"]["source_release_id"], source_manifest_sha256=manifest_sha256,
                review_sha256=review, originals=hashes, receipts_sha256=receipt_digest,
                evidence_sha256=digest(wire(evidence)), authority_sha256=config_hash,
                vm_identity=doc["lifecycle"]["vm_identity"], local_locks=local_locks(doc["local_locks"], doc, hashes),
                remote=doc["terminal"]["remote"], pids=list(pids), key_root_sha256=digest(os.fsencode(key_root)),
                tool_sha256=digest(read(Path(__file__).resolve())),
                action={"lease_status": "released", "vm_power_status": "running", "vm_cleanup_status": "preserved"})
    case = Case(run, work, observation, plan, doc, originals["lifecycle"], evidence,
                missing, holder, config)
    case.verify_evidence()
    return case


def plan_binding(case):
    plan = case.plan
    return dict(plan_sha256=digest(wire(plan)), **{key: plan[key] for key in (
        "purpose", "run", "target_commit", "drill_id", "source_release_id", "source_manifest_sha256",
        "tool_sha256", "vm_identity", "action", "authority_sha256", "receipts_sha256")},
        retained_owner_sha256=plan["originals"]["lifecycle"], failure_sha256=plan["originals"]["exit"],
        remote_exit_sha256=plan["originals"]["fact"], terminal_sha256=plan["originals"]["terminal"])

MAIL_FIELDS = {"id", "run_id", "from_handle", "to_handle", "created_at", "type", "body"}
DISPATCH_FIELDS = set(
    "id run_id task_id assignee_orca_session_id creator_orca_session_id creator_handle dispatched_at "
    "origin_ref host_scope assignee_handle process_incarnation status completed_at capability_revoked_at".split()
)


def project(row, fields):
    need(type(row) is dict and fields <= row.keys(), "orca_original_incomplete")
    return {name: row[name] for name in fields}


def stamp_ns(value, *, dispatch=False):
    if dispatch and matches(value, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"):
        value += "+00:00"
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    need(date.utcoffset() is not None, "authority_timestamp_unproven")
    delta = date - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000


def validate_grant(case, grant, at_ns, *, caller=None):
    spec = case.authority
    need(set(grant) == {"review", "authorization", "review_dispatch", "execute_dispatch"},
         "approval_evidence_unproven")
    execute, review = (grant[name + "_dispatch"] for name in ("execute", "review"))
    for row, task in ((execute, spec["execute_task"]), (review, spec["review_task"])):
        need(row.keys() == DISPATCH_FIELDS and row["task_id"] == task and row["run_id"] == spec["orca_run"]
             and matches(row["id"], r"ctx_[a-f0-9]+") and row["status"] == "dispatched"
             and row["completed_at"] is None and row["capability_revoked_at"] is None
             and all(isinstance(row[name], str) and row[name] for name in (
                 "assignee_handle", "assignee_orca_session_id", "creator_orca_session_id"))
             and (row["creator_handle"] is None or isinstance(row["creator_handle"], str) and row["creator_handle"])
             and row["process_incarnation"] == "structured:" + row["assignee_orca_session_id"]
             and session._object(row["host_scope"].encode()) == {"kind": "local", "hostId": "local"},
             "authority_dispatch_unproven")
    coordinator_handle = execute["creator_handle"] or "orca_session_id:" + execute["creator_orca_session_id"]
    need(execute["creator_orca_session_id"] == review["creator_orca_session_id"]
         and execute["creator_handle"] == review["creator_handle"] and execute["origin_ref"] == review["origin_ref"]
         and bool(execute["origin_ref"])
         and len({execute["id"], review["id"]}) == 2
         and len({execute["assignee_handle"], review["assignee_handle"], coordinator_handle}) == 3
         and len({execute["assignee_orca_session_id"], review["assignee_orca_session_id"],
                  execute["creator_orca_session_id"]}) == 3, "authority_parties_not_independent")
    if caller is not None:
        need(caller == (execute["assignee_handle"], execute["assignee_orca_session_id"]),
             "executor_incarnation_unproven")

    def reviewed_message(kind, sender, receiver):
        row = grant[kind]
        need(row.keys() == MAIL_FIELDS and matches(row["id"], r"msg_[a-f0-9]+")
             and row["type"] == "handoff" and row["run_id"] == spec["orca_run"]
             and row["from_handle"] == sender and row["to_handle"] == receiver, "approval_message_unproven")
        raw = row["body"].encode()
        message = session._object(raw)
        need(raw == atomic.canonical_json(message) and set(message) == {"record_kind", "claims"}
             and message["record_kind"] == kind, "approval_message_scope_unproven")
        return row, message["claims"]

    review_mail, review_claims = reviewed_message("review", review["assignee_handle"], "run:" + spec["orca_run"])
    action_mail, claims = reviewed_message("authorization", coordinator_handle, "dispatch:" + execute["id"])
    same(review_claims, claims, "approval_claims_differ")
    need(review_mail["id"] != action_mail["id"]
         and set(claims) == {"purpose", "approval_id", "reviewer", "executor", "issued_ns",
                             "not_before_ns", "expires_ns", "binding", "decision"}
         and claims["purpose"] == PURPOSE and claims["decision"] == "approve"
         and matches(claims["approval_id"], r"[A-Za-z0-9_.-]{12,96}")
         and claims["reviewer"] == "orca-" + review["assignee_orca_session_id"]
         and claims["executor"] == "orca-" + execute["assignee_orca_session_id"], "approval_scope_unproven")
    same(claims["binding"], plan_binding(case), "approval_plan_binding_changed")
    issued, starts, expires = (claims[name] for name in ("issued_ns", "not_before_ns", "expires_ns"))
    need(all(type(stamp) is int for stamp in (issued, starts, expires, at_ns))
         and 0 < max(stamp_ns(row["dispatched_at"], dispatch=True) for row in (execute, review)) <= issued
         <= stamp_ns(review_mail["created_at"]) < stamp_ns(action_mail["created_at"])
         <= starts <= at_ns < expires <= issued + 900 * 10**9, "approval_time_unproven")
    return expires


class OrcaApproval:
    """Read the live local Orca dispatches and two original mail records."""
    def __init__(self, case, review_id, action_id):
        self.case = case
        self.ids = {"review": review_id, "authorization": action_id}
        need(review_id != action_id and all(matches(value, r"msg_[a-f0-9]+") for value in self.ids.values()),
             "independent_message_ids_required")

    def lookup(self, *args):
        spec = self.case.authority
        exe = Path(spec["orca_exe"])
        need(exe.name.casefold() == "orca.exe" and exe == Path(os.environ.get("ORCA_CLI_COMMAND", "")),
             "native_orca_cli_changed")
        session._directory(exe.parent)
        read(exe, spec["orca_exe_sha256"], 64 * 1024 * 1024)
        result = run_hidden([str(exe), "orchestration", *args, "--environment", "local", "--json", "--full"],
                            capture_output=True, timeout=10)
        need(result.returncode == 0 and not result.stderr and len(result.stdout) <= 2 * 1024 * 1024,
             "orca_audit_unavailable")
        data = session._object(result.stdout)
        need(data["ok"] is True and type(data["result"]) is dict, "orca_audit_unproven")
        return data["result"]

    def __call__(self):
        started = time.perf_counter_ns()
        spec = self.case.authority
        caller = os.environ.get("ORCA_TERMINAL_HANDLE"), os.environ.get("ORCA_AGENT_SESSION_ID")
        need(all(caller) and not any(os.environ.get(key) for key in ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE")),
             "local_orca_executor_required")

        def dispatch(key):
            row = self.lookup("dispatch-show", "--task", spec[key + "_task"], "--from", caller[0])["dispatch"]
            return project(row, DISPATCH_FIELDS)

        execute = dispatch("execute")
        review = dispatch("review")
        inbox = self.lookup("inbox", "--run", spec["orca_run"], "--limit", "128")["messages"]
        same(review, dispatch("review"), "reviewer_changed_during_audit")
        same(execute, dispatch("execute"), "executor_changed_during_audit")
        grant = {"review_dispatch": review, "execute_dispatch": execute}
        for kind, identifier in self.ids.items():
            found = [row for row in inbox if row.get("id") == identifier]
            need(len(found) == 1, "orca_original_message_unavailable")
            grant[kind] = project(found[0], MAIL_FIELDS)
        validate_grant(self.case, grant, time.time_ns(), caller=caller)
        need(0 <= time.perf_counter_ns() - started < 30 * 10**9, "approval_audit_stale")
        return grant


REMOTE_IDLE = r"""
def no_drill_effects(data):
    import subprocess
    old = data['old']
    drill = data['drill_id']
    short = drill.removeprefix('full-dr-').replace('-', '')

    def missing(path):
        try:
            path.lstat()
        except FileNotFoundError:
            return
        raise RuntimeError('drill_residue')

    def safe_parent(path):
        for parent in (*reversed(path.parents), path):
            try:
                info = parent.lstat()
            except FileNotFoundError:
                return False
            need(stat.S_ISDIR(info.st_mode) and parent.resolve(strict=True) == parent, 'unsafe_remote_parent')
        return True

    def holder_exited():
        missing(Path('/proc') / str(old['pid']))
        current = observation()
        need(current['locks'] == old['locks'] and current['boot_id'] == old['boot_id'], 'remote_fence_drift')
        for fd, path in paths.items():
            info = path.lstat()
            modes = (0o600, 0o644) if fd == 9 else (0o600,)
            need(stat.S_ISREG(info.st_mode) and path.resolve() == path
                 and stat.S_IMODE(info.st_mode) in modes, 'remote_lock_drift')

    holder_exited()
    drills = Path('/var/lib/sub2api-full-recovery-drills')
    if safe_parent(drills):
        missing(drills / drill)
    if safe_parent(VM_INPUT):
        for path in VM_INPUT.iterdir():
            need(drill not in path.name and short not in path.name, 'staged_helper_present')
            if path.name.startswith('full-dr-stage.'):
                need(safe_parent(path), 'unstable_stage_directory')
                missing(path / drill)

    tokens = (drill.encode(), short.encode())

    def no_refs(raw):
        need(not any(token in raw for token in tokens), 'drill_reference_present')

    no_refs(Path('/proc/self/mountinfo').read_bytes())
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            no_refs((proc / 'cmdline').read_bytes())
            for link in (proc / 'root', proc / 'cwd', proc / 'exe', *(proc / 'fd').iterdir()):
                try:
                    no_refs(os.fsencode(os.readlink(link)))
                except FileNotFoundError:
                    continue
        except (FileNotFoundError, ProcessLookupError):
            missing(proc)

    result = subprocess.run(
        ['systemctl', 'show', 'sub2api-' + drill + '.service',
         '--property=LoadState,ActiveState,MainPID,ControlPID,ControlGroup'],
        capture_output=True, text=True, timeout=10,
    )
    lines = result.stdout.splitlines()
    need(result.returncode in (0, 1) and not result.stderr and len(lines) == 5
         and dict(line.split('=', 1) for line in lines) == dict(
             LoadState='not-found', ActiveState='inactive', MainPID='0', ControlPID='0', ControlGroup=''),
         'guest_not_absent')
    holder_exited()

import signal
signal.signal(signal.SIGALRM, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
signal.alarm(90)
data = json.loads(sys.stdin.buffer.readline(4096))
need(re.fullmatch(DRILL, data['drill_id']), 'invalid_drill')
first = observation()
need(first['boot_id'] == data['old']['boot_id'] and first['locks'] == data['old']['locks'], 'remote_domain_changed')
while True:
    line = sys.stdin.buffer.readline(65)
    if line == b'release-independent-maintenance\n':
        print(json.dumps({'status': 'released'}), flush=True)
        break
    need(re.fullmatch(b'probe:[a-f0-9]{32}\n', line), 'invalid_nonce')
    signal.alarm(90)
    exec(ABORT, {'DATA': dict(drill_id=data['drill_id'], retain=False)})
    no_drill_effects(data)
    need(first == observation(), 'remote_fence_drift')
    print(json.dumps(dict(status='idle', nonce=line[6:-1].decode(), observation=first)), flush=True)
"""


def remote_code(holder):
    source, separator, _ = holder["REMOTE"].partition("def serve(")
    marker = "print('abort_idle=true')"
    abort = holder["ABORT_REMOTE"].rstrip()
    need(separator and abort.endswith(marker), "native_remote_protocol_changed")
    configuration = (f"\nABORT = {abort.removesuffix(marker)!r}\nDRILL = {session._DRILL!r}\n"
                     f"VM_INPUT = Path({holder['VM_INPUT']!r})\n")
    code = source + configuration + REMOTE_IDLE
    compile(code, "<precapture-fence>", "exec")
    return code


class Fence:
    def __init__(self, case, runner):
        self.case = case
        self.runner = runner
        self.current = None

    def __enter__(self):
        self.client = self.runner.connect("local_vm")
        try:
            self.transport = self.client.get_transport()
            need(self.transport is not None and self.transport.is_active(), "remote_transport_unavailable")
            self.transport.set_keepalive(5)
            interpreter = self.case.holder["REMOTE_PYTHON"]
            need(interpreter == "/usr/bin/python3 -X utf8 -I -S -B", "native_remote_interpreter_changed")
            command = interpreter + " -c " + shlex.quote(remote_code(self.case.holder))
            self.stdin, stdout, _ = self.client.exec_command(command, get_pty=False, timeout=15)
            self.channel = stdout.channel
            self.stdin.write(wire(dict(old=self.case.plan["remote"], drill_id=self.case.plan["drill_id"])))
            self.stdin.flush()
            return self
        except BaseException:
            self.client.close()
            raise

    def live(self):
        channel = self.channel
        need(self.transport.is_active() and not channel.closed and not channel.eof_received
             and not channel.exit_status_ready() and not channel.recv_stderr_ready(), "remote_fence_lost")

    def probe(self):
        self.live()
        nonce = secrets.token_hex(16)
        begin, started_ns = time.perf_counter_ns(), time.time_ns()
        self.channel.settimeout(10)
        self.stdin.write("probe:" + nonce + "\n")
        self.stdin.flush()
        reply = self.case.holder["read_frame"](self.channel, time.perf_counter() + 10)
        entry = dict(response=reply, started_ns=started_ns, checked_ns=time.time_ns(), begin=begin)
        validate_probes(self.case, [entry], started_ns)
        same(reply["nonce"], nonce, "remote_reply_nonce_changed")
        same(reply["observation"], self.current or reply["observation"], "remote_fence_process_changed")
        self.current = reply["observation"]
        self.live()
        need(0 <= time.perf_counter_ns() - begin < 10**10, "remote_probe_too_old")
        return entry

    def close(self):
        self.live()
        self.channel.settimeout(10)
        self.stdin.write("release-independent-maintenance\n")
        self.stdin.flush()
        self.channel.shutdown_write()
        self.case.holder["released"](self.channel, time.perf_counter() + 15)

    def __exit__(self, *exc):
        self.client.close()

def check_owner_directory(shared, staged=None):
    session._directory(shared)
    need(not any(path != staged and path.name.casefold().startswith((".owner.json.", "owner.json."))
                 for path in shared.iterdir()), "owner_publication_residue")
    return read(shared / "owner.json")


def local_configuration(case):
    from release import paths, vm_lifecycle

    root = driver_binding.ROOT
    need(paths.APP_ROOT == root and paths.RUN_ROOT == root / ".tmp" / "releases"
         and paths.SSH_CONFIG == root / ".ssh.local"
         and not any(os.environ.get(key) for key in ("SUB2API_RELEASE_ID", "SUB2API_EVENT_LOG",
                                                    "SUB2API_DEPLOYMENT_MODE")), "release_domain_changed")
    config_hash = case.authority["ssh_config_sha256"]
    read(paths.SSH_CONFIG, config_hash)
    settings = vm_lifecycle.load_settings()
    need(settings is not None and settings.shared_dir is not None
         and settings.identity == case.plan["vm_identity"], "shared_domain_changed")
    shared = vm_lifecycle._shared_dir(settings)
    read(paths.SSH_CONFIG, config_hash)
    return paths, vm_lifecycle, settings, shared


class ExistingLock(RunLock):
    """Use the native lock byte and identity checks without rewriting the lock."""
    def __init__(self, path, identity):
        super().__init__(path, require_existing=True)
        self.identity = tuple(identity)

    def verify(self):
        self._verify_existing(self.identity)

    def __enter__(self):
        need(self._identity(self.path.lstat()) == self.identity, "original_lock_identity_changed")
        self.descriptor = os.open(self.path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        try:
            self.verify()
            need(os.fstat(self.descriptor).st_size > 0, "original_lock_byte_missing")
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.verify()
        except BaseException:
            os.close(self.descriptor)
            self.descriptor = None
            raise
        return self


@contextlib.contextmanager
def pin_directories(*paths):
    """Hold verified Windows directory names, including their ancestors."""
    tree = {parent for path in paths for parent in (path, *path.parents)}
    api = atomic._windows_api()
    with contextlib.ExitStack() as stack:
        identities = {}
        for path in sorted(tree, key=lambda value: (len(value.parts), str(value))):
            identity = directory_identity(path)
            handle = api.CreateFileW(str(path), 0x81, 3, None, 3, 0x02200000, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            stack.callback(api.CloseHandle, handle)
            need(directory_identity(path) == identity, "directory_changed_during_pin")
            identities[path] = identity
        yield identities


def volume_identity(path):
    win = ctypes.WinDLL("kernel32", use_last_error=True)
    win.GetVolumePathNameW.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong)
    win.GetDriveTypeW.argtypes = (ctypes.c_wchar_p,)
    win.GetVolumeInformationW.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong,
                                         ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_wchar_p, ctypes.c_ulong)
    root = ctypes.create_unicode_buffer(32768)
    name = ctypes.create_unicode_buffer(32)
    serial = ctypes.c_ulong()
    need(win.GetVolumePathNameW(str(path), root, len(root)) and win.GetDriveTypeW(root.value) == 3
         and win.GetVolumeInformationW(root.value, None, 0, ctypes.byref(serial), None, None, name, len(name))
         and name.value == "NTFS", "local_ntfs_persistence_unproven")
    return directory_identity(path)[0], serial.value


def stage_bytes(path, data):
    session._directory(path.parent)
    descriptor, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return Path(name)


def publish(path, data):
    absent(path)
    staged = stage_bytes(path, data)
    # Write through, without replacing an earlier witness. Preserve residue on failure.
    if not atomic._windows_api().MoveFileExW(str(staged), str(path), 8):
        raise ctypes.WinError(ctypes.get_last_error())
    need(read(path) == data, "receipt_readback_changed")


def replace_owner(path, data, original, before):
    staged = stage_bytes(path, data)
    backup = path.with_name(f".{path.name}.backup.{secrets.token_hex(16)}")
    absent(backup)
    before(staged)
    # The native existing-file primitive cannot create a missing owner.
    atomic._replace_existing(path, staged, backup)
    need(read(path) == data and read(backup) == original, "owner_replacement_readback_unproven")
    backup.unlink()


def old_processes_exited(case):
    for pid in case.plan["pids"]:
        need(process_identity(pid) is None, "original_process_present_or_pid_reused")


def check_key_absence(case):
    from release.backup_keys import default_root, outside_workspace

    root = default_root()
    need(root.is_absolute() and digest(os.fsencode(root)) == case.plan["key_root_sha256"],
         "key_storage_scope_unproven")
    outside_workspace(root)
    for folder in (*reversed(root.parents), root):
        try:
            folder.lstat()
        except FileNotFoundError:
            return
        session._directory(folder)
    absent(root / case.plan["drill_id"])


def validate_probes(case, checks, first_ns, expires_ns=None):
    remote = case.plan["remote"]
    identity, nonces, previous, monotonic = None, set(), first_ns, 0
    for row in checks:
        need(set(row) == {"response", "started_ns", "checked_ns", "begin"}
             and all(type(row[key]) is int for key in ("begin", "started_ns", "checked_ns"))
             and previous <= row["started_ns"] <= row["checked_ns"] < row["started_ns"] + 10**10
             and row["begin"] > monotonic, "probe_history_time_unproven")
        reply = row["response"]
        need(set(reply) == {"nonce", "status", "observation"} and reply["status"] == "idle"
             and matches(reply["nonce"], r"[a-f0-9]{32}") and reply["nonce"] not in nonces,
             "probe_history_nonce_invalid")
        observed = reply["observation"]
        session._validate_remote(observed, remote["boot_id"])
        same(observed["locks"], remote["locks"], "probe_history_locks_changed")
        need(observed["pid"] != remote["pid"] and (identity is None or observed == identity),
             "probe_history_process_changed")
        identity = observed
        nonces.add(reply["nonce"])
        previous, monotonic = row["checked_ns"], row["begin"]
    need(expires_ns is None or previous < expires_ns, "probe_after_authorization_expiry")
    return previous


def journal_snapshot(journal):
    try:
        journal.lstat()
    except FileNotFoundError:
        return {}
    session._directory(journal)
    names = {path.name for path in journal.iterdir()}
    need(names == set(JOURNAL[:len(names)]), "journal_not_prefix")
    files = {name: read(journal / name) for name in JOURNAL if name in names}
    need(names == {path.name for path in journal.iterdir()}
         and all(read(journal / name) == raw for name, raw in files.items()), "journal_changed_during_read")
    return files


def released_owner(case, receipt_raw):
    receipt = session._object(receipt_raw)
    return wire(dict(case.documents["lifecycle"], **case.plan["action"], updated_at=receipt["commit_time"],
                     full_dr_precapture_closure_sha256=digest(receipt_raw)))


def classify(case, owner, files):
    need(set(files) == set(JOURNAL[:len(files)]), "journal_not_prefix")
    rows = {name: session._object(raw) for name, raw in files.items()}
    for name, value in rows.items():
        need(wire(value) == files[name], "journal_encoding_changed")
    if files:
        start = rows["start.json"]
        need(set(start) == {"binding", "authority", "started_ns"} and type(start["started_ns"]) is int
             and 0 < start["started_ns"] <= time.time_ns(), "journal_start_scope_unproven")
        same(start["binding"], plan_binding(case), "journal_plan_binding_changed")
        expires = validate_grant(case, start["authority"], start["started_ns"])
    if "receipt.json" not in files:
        need(owner == case.owner, "owner_unknown_without_receipt")
        return "retained_no_receipt"

    receipt_raw = files["receipt.json"]
    receipt = rows["receipt.json"]
    checks, commit = receipt["checks"], receipt["commit_time"]
    same(receipt, dict(schema=1, state="ready_for_owner_commit", binding=plan_binding(case),
                       start_sha256=digest(files["start.json"]), checks=checks, commit_time=commit),
         "journal_receipt_scope_unproven")
    need(type(checks) is list and len(checks) == 2, "commit_double_probe_missing")
    end = validate_probes(case, checks, start["started_ns"], expires)
    need(type(commit) is int and max(end // 10**9, case.documents["lifecycle"]["updated_at"]) <= commit
         <= int(time.time()) and commit * 10**9 < expires, "journal_commit_time_unproven")
    if owner == case.owner:
        need("post.json" not in files, "owner_regressed_after_commit")
        return "retained_receipt_only"
    need(owner == released_owner(case, receipt_raw), "unrecognized_owner_bytes")
    if "post.json" not in files:
        return "committed_post_unknown"

    post = rows["post.json"]
    same(post, dict(status="committed", receipt_sha256=digest(receipt_raw), owner_sha256=digest(owner),
                    commit_probe=post["commit_probe"], probe=post["probe"]), "journal_post_unproven")
    need(commit <= post["commit_probe"]["started_ns"] // 10**9, "commit_probe_before_receipt")
    validate_probes(case, [*checks, post["commit_probe"]], start["started_ns"], expires)
    end = validate_probes(case, [*checks, post["commit_probe"], post["probe"]], start["started_ns"])
    need(end <= time.time_ns(), "post_probe_time_unproven")
    if "exit.json" not in files:
        return "committed_remote_exit_unknown"

    closed = rows["exit.json"]["closed_ns"]
    same(rows["exit.json"], dict(status="closed", post_sha256=digest(files["post.json"]),
                                 receipt_sha256=digest(receipt_raw), remote_exit=0, eof=True, closed_ns=closed),
         "journal_remote_exit_unproven")
    need(type(closed) is int and end <= closed <= time.time_ns(), "journal_exit_time_unproven")
    return "released_post_and_exit_recorded"


def guarded_commit(case, owner_path, fence, validate, permit, grant):
    files = {}

    def record(name, row):
        data = wire(row)
        publish(case.journal / name, data)
        files[name] = data
        return data

    def verify(owner=None, staged=None):
        need(journal_snapshot(case.journal) == files, "live_journal_changed")
        validate(owner, staged)
        need(journal_snapshot(case.journal) == files, "live_journal_changed")
        fence.live()

    verify()
    start = time.time_ns()
    expires = validate_grant(case, grant, start)
    def check_current():
        need(time.time_ns() < expires, "live_approval_expired")

    initial = record("start.json", dict(binding=plan_binding(case), authority=grant, started_ns=start))
    verify()
    early = fence.probe()
    same(permit(), grant, "live_approval_changed")
    verify()
    late = fence.probe()
    verify()
    check_current()
    probes = [early, late]
    validate_probes(case, probes, start, expires)
    need(0 <= time.perf_counter_ns() - late["begin"] < 10**10, "receipt_probe_stale")
    receipt = record("receipt.json", dict(schema=1, state="ready_for_owner_commit", binding=plan_binding(case),
                                         start_sha256=digest(initial), checks=probes, commit_time=int(time.time())))
    after = released_owner(case, receipt)
    final = None

    def before(staged):
        nonlocal final
        verify(staged=staged)
        same(permit(), grant, "live_approval_changed")
        authorized = time.perf_counter_ns()
        final = fence.probe()
        validate_probes(case, [*probes, final], start, expires)
        verify(staged=staged)
        need(read(staged) == after and read(owner_path) == case.owner, "precommit_owner_bytes_changed")
        fence.live()
        check_current()
        need(final["begin"] >= authorized and 0 <= time.perf_counter_ns() - authorized < 10**10,
             "final_probe_stale")

    verify()
    replace_owner(owner_path, after, case.owner, before)
    verify(after)
    post = fence.probe()
    validate_probes(case, [*probes, final, post], start)
    verify(after)
    post_raw = record("post.json", dict(status="committed", receipt_sha256=digest(receipt),
                                       owner_sha256=digest(after), commit_probe=final, probe=post))
    fence.close()
    validate(after)
    need(journal_snapshot(case.journal) == files, "live_journal_changed")
    record("exit.json", dict(status="closed", post_sha256=digest(post_raw), receipt_sha256=digest(receipt),
                            remote_exit=0, eof=True, closed_ns=time.time_ns()))
    validate(after)
    observed = journal_snapshot(case.journal)
    need(observed == files, "live_journal_changed")
    return classify(case, read(owner_path), observed)


def apply(case, review_id, action_id):
    from release.ssh import SSHRunner

    need(os.name == "nt", "windows_owner_commit_required")
    absent(case.work / "offline-only.json")
    absent(case.journal)
    permit = OrcaApproval(case, review_id, action_id)
    grant = permit()
    paths, vm, settings, shared = local_configuration(case)
    owner_path = shared / "owner.json"
    runner = SSHRunner(require_environment=True)
    need(runner.deployment_environment.sha256 == case.authority["ssh_config_sha256"], "runner_config_changed")
    lock_paths = {"local_global": paths.RUN_ROOT / ".release.lock", "local_vm": shared / "lease.lock"}
    with contextlib.ExitStack() as stack:
        identities = stack.enter_context(pin_directories(case.run, case.work, case.observation, paths.RUN_ROOT, shared))
        volumes = {path: volume_identity(path) for path in (case.journal.parent, shared)}
        locks = [stack.enter_context(ExistingLock(path, case.plan["local_locks"][kind]))
                 for kind, path in lock_paths.items()]
        owner_id = RunLock._identity(owner_path.lstat())

        def validate(committed=None, staged=None):
            for lock in locks:
                lock.verify()
            need(all(directory_identity(path) == identity for path, identity in identities.items()),
                 "pinned_directory_changed")
            need(all(volume_identity(path) == identity for path, identity in volumes.items()),
                 "pinned_volume_changed")
            runner.assert_configuration_current()
            vm._validate_shared_dir(settings, shared)
            case.holder["DRIVER"]["clean"](case.plan["target_commit"], pushed=True)
            case.verify_evidence()
            check_key_absence(case)
            old_processes_exited(case)
            actual = check_owner_directory(shared, staged)
            need(actual == (case.owner if committed is None else committed), "shared_owner_changed")
            if committed is None:
                need(RunLock._identity(owner_path.lstat()) == owner_id, "original_owner_identity_changed")
                frozen = session.inspect_session(case.run, owner_path)
                need(frozen["owner_sha256"] == case.plan["originals"]["lifecycle"]
                     and frozen["holder_sha256"] == case.plan["originals"]["terminal"]
                     and frozen["intent_sha256"] == case.plan["originals"]["intent"]
                     and frozen["identity"]["remote"] == case.plan["remote"], "native_retained_session_changed")
            else:
                vm._assert_free(shared)

        validate()
        absent(case.journal)
        with Fence(case, runner) as fence:
            fence.probe()
            validate()
            same(permit(), grant, "live_approval_changed")
            fence.live()
            case.journal.mkdir()
            identities.update(stack.enter_context(pin_directories(case.journal)))
            return guarded_commit(case, owner_path, fence, validate, permit, grant)


def inspect(case):
    _, _, _, shared = local_configuration(case)
    owner = check_owner_directory(shared)
    files = journal_snapshot(case.journal)
    result = classify(case, owner, files)
    case.verify_evidence()
    need(check_owner_directory(shared) == owner and journal_snapshot(case.journal) == files,
         "inspection_evidence_moved")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("verify", "inspect", "apply"))
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--source-manifest-sha256", required=True)
    parser.add_argument("--receipts-sha256")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--review-id")
    parser.add_argument("--action-id")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "apply":
        if not (args.execute and args.review_id and args.action_id):
            parser.error("apply requires --review-id, --action-id and --execute")
    elif args.execute or args.review_id or args.action_id:
        parser.error("execution arguments are only allowed with apply")
    if args.action != "verify" and not all(matches(value, SHA) for value in (args.receipts_sha256, args.plan_sha256)):
        parser.error("inspect and apply require --receipts-sha256 and --plan-sha256")
    try:
        need(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
             and sys.flags.utf8_mode and not sys.flags.optimize and Path.cwd().resolve() == driver_binding.ROOT,
             "use_project_root_and_python_X_utf8_I_S_B")
        case = read_case(args.run_dir, args.source_manifest_sha256, args.receipts_sha256)
        binding = plan_binding(case)
        need(args.plan_sha256 is None or args.plan_sha256 == binding["plan_sha256"], "plan_digest_changed")
        if args.action == "verify":
            output = binding
        else:
            status = inspect(case) if args.action == "inspect" else apply(case, args.review_id, args.action_id)
            output = dict(status=status, plan_sha256=binding["plan_sha256"])
    except Exception as error:
        # Keep raw credentials, original messages and remote errors out of CLI output.
        reason = str(error) if type(error) is RuntimeError and matches(str(error), r"[a-z0-9_]{1,96}") else "evidence_unproven"
        print(atomic.canonical_json(dict(status="blocked", reason=reason, error_type=type(error).__name__,
                                         read_only_reconciliation_required=True)).decode())
        return 2
    print(atomic.canonical_json(output).decode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

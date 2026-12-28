import copy
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import time

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(SCRIPTS / "full_dr"), str(SCRIPTS)]
import precapture as pre


DRILL = "full-dr-11111111-2222-4333-8444-555555555555"
COMMIT = "a" * 40
RELEASE = "123-" + COMMIT[:12] + "-1234567890-ab12cd34"
BOOT = "bbbbbbbb-1111-2222-3333-444444444444"
MANIFEST = "b" * 64
REVIEW = "c" * 64
ADMISSION = "d" * 64
REMOTE = {"pid": 555, "starttime": "123", "boot_id": BOOT, "locks": {
    "8": {"fd": 8, "mode": "READ", "device": 1, "inode": 8},
    "9": {"fd": 9, "mode": "WRITE", "device": 1, "inode": 9},
}}
EFFECTS = (
    "key-generation-intent.json", "key-public.json", "session.json", "recipient-public.txt",
    "capture-intent.json", "capture-stage.json", "capture-transaction-provenance.json",
    "capture-execution.json", "capture-completed.json", "source-snapshot.json",
    "capture-receipt.json", "helper-stage-intent.json", "source", "helper-stage.json",
    "guest-runtime-result.json", "stage-drill-intent.json", "guest-stage-receipt.json",
    "drill-launch-intent.json", "drill-launch-receipt.json",
)


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = value if isinstance(value, bytes) else pre.wire(value)
    path.write_bytes(data)
    return pre.digest(data)


@pytest.fixture
def failed_run(tmp_path, monkeypatch):
    folder = tmp_path / ".tmp" / "full-dr" / "session"
    stamp = COMMIT[:12] + "-r1"
    run, work, observation = (folder / (name + "-" + stamp) for name in ("run", "work", "observation"))
    for path in (run, work, observation):
        path.mkdir(parents=True)
    monkeypatch.setattr(pre.driver_binding, "ROOT", tmp_path)
    monkeypatch.setattr(pre.driver_binding, "run_paths", lambda _: (observation, work))

    now = int(time.time()) - 30
    intent = dict(schema=1, drill_id=DRILL, target_commit=COMMIT, profile="123", source_release_id=RELEASE,
                  bundle_sha256="d" * 64)
    intent_sha = put(run / "drill-intent.json", intent)
    review_material = put(work / "review-material.json", {"intent_sha256": intent_sha})
    put(work / "freeze-completed.json", dict(intent_sha256=intent_sha, review_material_sha256=review_material))
    run_binding = " ".join((DRILL, COMMIT, RELEASE, intent_sha))
    inner_start = put(run / "phase-capture-start.json", dict(phase="capture", drill_id=DRILL,
                                                            intent_sha256=intent_sha))
    capture_exit = dict(phase="capture", start_sha256=inner_start, returncode=1, exited_at=now + 5)
    failure = put(run / "phase-capture-exit.json", capture_exit)
    reason = {"failed_phase": "capture", "failure_sha256": failure}
    retain = put(run / "locks-retain.json", dict(intent_sha256=intent_sha, binding=run_binding, reason=reason))

    file_names = pre.driver_binding.DRIVER_FILES
    driver_files = {name: put(run / name, b"# frozen offline fixture\n") for name in file_names}
    manifest = dict(mode="downtime", files=driver_files, profile="123", target_commit=COMMIT)

    def verify_run(path, sha):
        assert path == run and sha == MANIFEST
        for name, expected in driver_files.items():
            pre.read(run / name, expected)
        return manifest

    monkeypatch.setattr(pre.driver_binding, "verify_run", verify_run)
    monkeypatch.setattr(pre.driver_binding, "verify_frozen", lambda *_: intent)
    holder = {"DRIVER": {"reviewed_driver": lambda _: REVIEW, "phase_state": lambda _: ("capture", capture_exit),
                         "retention_reason": lambda _: reason, "clean": lambda *_, **__: None,
                         "capacity_admission": lambda _: ({}, {"capacity_source_sha256": ADMISSION}),
                         "DRIVER_REVIEW": "followup-driver-independent-review.json",
                         "TRANSFER_REVIEW": "source-transfer-independent-review.json"},
              "run_binding": lambda _: run_binding, "control": lambda *_: "retain", "SIDE_EFFECTS": EFFECTS}
    monkeypatch.setattr(pre, "runpy", type("Loader", (), {"run_path": lambda path: holder}))

    active = dict(schema=1, release_id=RELEASE, source_commit=COMMIT, pid=456, process_token="win:1",
                  lease_token="d" * 32, vm_identity="e" * 64, vm_boot_id=BOOT, initially_running=True,
                  vm_started_by_release=False, vm_power_status="running", lease_status="active",
                  vm_cleanup_status="pending", updated_at=now + 1)
    active_hash = put(run / "locks-active-lease.json", active)
    put(run / "vm-lifecycle.json", dict(active, lease_status="retained", vm_cleanup_status="retained_failure",
                                       updated_at=now + 9))
    base = dict(schema=1, drill_id=DRILL, target_commit=COMMIT, source_release_id=RELEASE, pid=active["pid"],
                process_token=active["process_token"], holder_sha256=driver_files["hold-locks.py"],
                owner_sha256=active_hash, review_sha256=REVIEW, remote=REMOTE, vm_boot_id=BOOT,
                started_at=now + 2, requested="retain")
    release = dict(base, binding=run_binding, drill_intent_sha256=intent_sha, control_sha256=retain,
                   read_only_after_request=True)
    request = put(run / "locks-release-intent.json", dict(release, status="release_requested", requested_at=now + 7))
    remote_exit = dict(release_intent_sha256=request, remote_exit_proven=True, remote_released_at=now + 8)
    fact = put(run / "locks-release-fact.json", dict(release, status="remote_released", **remote_exit))
    put(run / "locks-status.json", dict(base, **remote_exit, remote_fact_sha256=fact, run_binding=run_binding,
                                       status="failed_retained", completed_at=now + 10, heartbeat_at=now + 6,
                                       global_release_lock=True, canonical_vm_guard=True, remote_vm_gate_lock=True,
                                       remote_unit_lock=True, remote_vm_gate_mode="WRITE", remote_unit_mode="READ",
                                       vm_power_status="running", vm_cleanup_status="retained_failure"))
    put(run / "locks-local-identity.json", dict(schema=1, drill_id=DRILL, intent_sha256=intent_sha,
                                              pid=active["pid"], process_token=active["process_token"],
                                              locks={"local_global": [1, 7], "local_vm": [1, 8]}))
    put(work / pre.AUTHORITY, dict(schema=1, orca_exe=str(tmp_path / "orca.exe"), orca_exe_sha256="1" * 64,
                                   orca_run="run_123", review_task="task_123", execute_task="task_456",
                                   ssh_config_sha256="2" * 64))
    capacity = dict(drill_id=DRILL, target_commit=COMMIT, source_release_id=RELEASE,
                    intent_sha256=intent_sha, capacity_admission_sha256=ADMISSION,
                    production_app_postgres_redis_health="healthy", capacity_ready="true")
    vm_capacity = dict(phase="preflight", drill_id=DRILL, intent_sha256=intent_sha, observed_at=now + 1,
                       capacity_admission_sha256=ADMISSION, vm_boot_id=BOOT,
                       budget_sha256=pre.digest(pre.atomic.canonical_json(capacity)), archive_meter_sha256=None,
                       production_ready=True, local_ready=True, vm_ready=True, ready=True)
    logs = {
        "hold": [capacity, vm_capacity, dict(status="held", drill_id=DRILL),
                 dict(status="failed_retained", drill_id=DRILL, vm_cleanup_status="retained_failure"),
                 dict(status="blocked", phase="hold", exit_code=2, inspect_before_any_further_action=True)],
        "capture": [capacity, dict(stage="capture_blocked", error_type="RemoteCommandFailed", evidence_preserved=True),
                    dict(status="blocked", phase="capture", exit_code=1, inspect_before_any_further_action=True)],
        "retain": [dict(status="request_submitted_check_holder_exit", action="retain")],
    }
    starts = {"hold": now, "capture": now + 4, "retain": now + 7}
    ends = {"hold": now + 11, "capture": now + 6, "retain": now + 7}
    for pid, (phase, code) in enumerate(pre.PHASE_CODES.items(), start=200):
        path = work / "receipts" / phase
        start = put(path / "start.json", dict(schema=1, phase=phase, run=run.relative_to(tmp_path).as_posix(),
                                             source_manifest_sha256=MANIFEST, intent_sha256=intent_sha,
                                             review_sha256=REVIEW, started_at=starts[phase]))
        stdout = put(path / "stdout", b"".join(pre.wire(row) for row in logs[phase]))
        stderr = put(path / "stderr", b"")
        put(path / "exit.json", dict(schema=1, phase=phase, start_sha256=start, stdout_sha256=stdout,
                                    stderr_sha256=stderr, pid=pid, returncode=code, exited_at=ends[phase]))
    return run, work


def test_binds_failed_run_and_receipts(failed_run):
    run, _ = failed_run
    case = pre.read_case(run, MANIFEST)
    assert case.plan["pids"] == [200, 201, 202, 456]
    assert pre.read_case(run, MANIFEST, case.plan["receipts_sha256"]).plan == case.plan
    assert pre.classify(case, case.owner, {}) == "retained_no_receipt"


@pytest.mark.parametrize("name", ["phase-capture-uncertain.json", ".dispatching", "capture-capacity-preflight.json",
                                 "key-generation-intent.json", "guest-runtime-result.json", "source"])
def test_any_capture_effect_blocks(failed_run, name):
    run, _ = failed_run
    put(run / name, {})
    with pytest.raises(RuntimeError, match="unexpected_path"):
        pre.read_case(run, MANIFEST)


@pytest.mark.parametrize("relative, field, value, reason", [
    ("run/locks-release-fact.json", "remote_exit_proven", False, "remote_exit_unproven"),
    ("run/locks-status.json", "process_token", "win:999", "holder_terminal_unproven"),
    ("run/locks-local-identity.json", "pid", 999, "local_locks_scope_changed"),
    ("run/vm-lifecycle.json", "lease_status", "active", "retained_owner_changed"),
    ("work/receipts/capture/exit.json", "pid", 200, "outer_chronology_unproven"),
    ("work/receipts/retain/exit.json", "returncode", 2, "outer_exit_unproven"),
    ("work/receipts/capture/exit.json", "exited_at", 1, "outer_time_unproven"),
])
def test_local_status_or_receipt_drift_blocks(failed_run, relative, field, value, reason):
    run, work = failed_run
    kind, name = relative.split("/", 1)
    path = (run if kind == "run" else work) / name
    row = pre.session._object(path.read_bytes())
    row[field] = value
    put(path, row)
    with pytest.raises(RuntimeError, match=reason):
        pre.read_case(run, MANIFEST)


def test_partial_receipt_and_tree_drift_are_blocked(failed_run):
    run, work = failed_run
    case = pre.read_case(run, MANIFEST)
    (work / "receipts" / "hold" / "exit.json").unlink()
    with pytest.raises(RuntimeError, match="outer_receipt_inventory_changed"):
        pre.read_case(run, MANIFEST)
    with pytest.raises(RuntimeError, match="evidence_tree_changed"):
        case.verify_evidence()


def test_unknown_run_output_and_stale_receipt_digest_block(failed_run):
    run, _ = failed_run
    with pytest.raises(RuntimeError, match="outer_receipt_digest_changed"):
        pre.read_case(run, MANIFEST, "1" * 64)
    put(run / "unknown-output.json", {})
    with pytest.raises(RuntimeError, match="pre_capture_inventory_unrecognized"):
        pre.read_case(run, MANIFEST)


def test_process_existence_and_ambiguity_fails_closed(failed_run, monkeypatch):
    case = pre.read_case(failed_run[0], MANIFEST)
    monkeypatch.setattr(pre, "process_identity", lambda pid: "win:999" if pid == 456 else None)
    with pytest.raises(RuntimeError, match="pid_reused"):
        pre.old_processes_exited(case)


def utc(value):
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def approval(case, *, now=None):
    now = int(time.time()) if now is None else now
    common = dict(run_id=case.authority["orca_run"], creator_orca_session_id="coordinator",
                  creator_handle="coordinator-handle", dispatched_at=utc(now - 30),
                  origin_ref="current-task", host_scope='{"kind":"local","hostId":"local"}',
                  status="dispatched", completed_at=None, capability_revoked_at=None)
    review = dict(common, task_id=case.authority["review_task"], id="ctx_abc", assignee_handle="reviewer-handle",
                  assignee_orca_session_id="reviewer", process_incarnation="structured:reviewer")
    execute = dict(common, task_id=case.authority["execute_task"], id="ctx_def", assignee_handle="executor-handle",
                   assignee_orca_session_id="executor", process_incarnation="structured:executor")
    claims = dict(purpose=pre.PURPOSE, decision="approve", approval_id="approval-current",
                  reviewer="orca-reviewer", executor="orca-executor", binding=pre.plan_binding(case),
                  issued_ns=(now - 20) * 10**9, not_before_ns=(now - 5) * 10**9,
                  expires_ns=(now + 120) * 10**9)
    mail = dict(type="handoff", run_id=case.authority["orca_run"])
    return dict(review_dispatch=review, execute_dispatch=execute,
                review=dict(mail, id="msg_123", from_handle="reviewer-handle",
                            to_handle="run:" + case.authority["orca_run"], created_at=utc(now - 16),
                            body=pre.atomic.canonical_json(dict(record_kind="review", claims=claims)).decode()),
                authorization=dict(mail, id="msg_456", from_handle="coordinator-handle",
                                   to_handle="dispatch:ctx_def", created_at=utc(now - 12),
                                   body=pre.atomic.canonical_json(dict(record_kind="authorization", claims=claims)).decode()))


@pytest.mark.parametrize("kind, field, value, error", [
    ("review_dispatch", "capability_revoked_at", "now", "authority_dispatch_unproven"),
    ("execute_dispatch", "process_incarnation", "structured:other", "authority_dispatch_unproven"),
    ("authorization", "to_handle", "dispatch:ctx_abc", "approval_message_unproven"),
    ("review", "id", "msg_456", "approval_scope_unproven"),
    ("review", "from_handle", "coordinator-handle", "approval_message_unproven"),
    ("review", "created_at", "2020-01-01T00:00:00Z", "approval_time_unproven"),
])
def test_live_approval_requires_two_sources_and_dispatch_incarnations(failed_run, kind, field, value, error):
    case = pre.read_case(failed_run[0], MANIFEST)
    grant = approval(case)
    pre.validate_grant(case, grant, time.time_ns(), caller=("executor-handle", "executor"))
    grant[kind][field] = value
    with pytest.raises(RuntimeError, match=error):
        pre.validate_grant(case, grant, time.time_ns(), caller=("executor-handle", "executor"))


def test_expired_and_mismatched_caller(failed_run):
    case = pre.read_case(failed_run[0], MANIFEST)
    with pytest.raises(RuntimeError, match="approval_time_unproven"):
        pre.validate_grant(case, approval(case, now=int(time.time()) - 1000), time.time_ns())
    with pytest.raises(RuntimeError, match="executor_incarnation_unproven"):
        pre.validate_grant(case, approval(case), time.time_ns(), caller=("executor-handle", "other"))


def test_bot_coordinator_identity_comes_from_original_dispatch(failed_run):
    case = pre.read_case(failed_run[0], MANIFEST)
    grant = approval(case)
    for role in ("review_dispatch", "execute_dispatch"):
        grant[role]["creator_handle"] = None
    grant["authorization"]["from_handle"] = "orca_session_id:coordinator"
    pre.validate_grant(case, grant, time.time_ns(), caller=("executor-handle", "executor"))


def test_hold_requires_the_original_preflight_evidence(failed_run):
    run, work = failed_run
    folder = work / "receipts" / "hold"
    output = folder / "stdout"
    lines = output.read_bytes().splitlines(keepends=True)
    end = folder / "exit.json"
    row = pre.session._object(end.read_bytes())
    row["stdout_sha256"] = put(output, b"".join(lines[2:]))
    put(end, row)
    with pytest.raises(RuntimeError, match="native_preflight_stream_unproven"):
        pre.read_case(run, MANIFEST)


class StubFence:
    def __init__(self, *, close_error=False):
        self.counter = 0
        self.close_error = close_error

    def live(self):
        pass

    def probe(self):
        self.counter += 1
        now = time.time_ns()
        return dict(response=dict(status="idle", nonce=f"{self.counter:032x}",
                                  observation=dict(REMOTE, pid=999, starttime="321")),
                    started_ns=now, checked_ns=now, begin=time.perf_counter_ns())

    def close(self):
        if self.close_error:
            raise RuntimeError("remote_exit_unproven")


@pytest.mark.skipif(os.name != "nt", reason="exercises the native Windows publication primitives")
@pytest.mark.parametrize("failure, expected", [
    (None, "released_post_and_exit_recorded"),
    ("before_owner", "retained_receipt_only"),
    ("before_post", "committed_post_unknown"),
    ("before_exit", "committed_remote_exit_unknown"),
])
def test_one_shot_journal_preserves_interrupted_boundaries(failed_run, failure, expected):
    case = pre.read_case(failed_run[0], MANIFEST)
    case.journal.mkdir()
    owner = case.run.parent / "owner.json"
    put(owner, case.owner)
    grant = approval(case)
    fence = StubFence(close_error=failure == "before_exit")

    def validate(committed=None, staged=None):
        assert pre.read(owner) == (case.owner if committed is None else committed)
        if failure == "before_owner" and staged is not None:
            raise RuntimeError("approval_revoked")
        if failure == "before_post" and committed is not None:
            raise RuntimeError("postcondition_unproven")

    def execute():
        return pre.guarded_commit(case, owner, fence, validate, lambda: grant, grant)

    if failure:
        with pytest.raises(RuntimeError):
            execute()
    else:
        assert execute() == expected
    original_files = pre.journal_snapshot(case.journal)
    assert pre.classify(case, pre.read(owner), original_files) == expected
    with pytest.raises(RuntimeError, match="live_journal_changed"):
        execute()
    assert pre.journal_snapshot(case.journal) == original_files
    if failure == "before_owner":
        with pytest.raises(RuntimeError, match="owner_publication_residue"):
            pre.check_owner_directory(owner.parent)


def test_unknown_owner_and_fake_exit_do_not_classify(failed_run):
    case = pre.read_case(failed_run[0], MANIFEST)
    with pytest.raises(RuntimeError, match="owner_unknown_without_receipt"):
        pre.classify(case, b"{}", {})
    with pytest.raises(RuntimeError, match="journal_not_prefix"):
        pre.classify(case, case.owner, {"exit.json": b"{}"})


def test_probe_replay_and_boot_drift_fail(failed_run):
    case = pre.read_case(failed_run[0], MANIFEST)
    fence = StubFence()
    first, second = fence.probe(), fence.probe()
    mutation = copy.deepcopy(second)
    mutation["response"]["nonce"] = first["response"]["nonce"]
    with pytest.raises(RuntimeError, match="probe_history_nonce_invalid"):
        pre.validate_probes(case, [first, mutation], 0)
    second["response"]["observation"]["boot_id"] = "elsewhere"
    with pytest.raises(RuntimeError, match="holder_remote_identity_invalid"):
        pre.validate_probes(case, [first, second], 0)


def test_reuses_actual_remote_holder_source_without_executing_it():
    import ast

    path = SCRIPTS / "full_dr" / "driver" / "hold-locks.py"
    tree = ast.parse(path.read_bytes())
    requested = {"REMOTE", "ABORT_REMOTE", "VM_INPUT"}
    literals = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Name):
            name = statement.targets[0].id
            if name in requested:
                literals[name] = ast.literal_eval(statement.value)
    script = pre.remote_code(literals)
    assert "fcntl.LOCK_EX" in script and "fcntl.LOCK_SH" in script
    assert "rootfs" in script and "ControlGroup=''" in script
    assert "release-independent-maintenance" in script
    assert "abort_idle=true" not in script


def test_existing_lock_preserves_bytes_and_excludes_the_native_writer(tmp_path):
    path = tmp_path / "lease.lock"
    original = b"\0pid=1234\n"
    put(path, original)
    identity = pre.RunLock._identity(path.lstat())
    with pre.ExistingLock(path, identity) as guard:
        guard.verify()
        with pytest.raises(RuntimeError, match="another release process"):
            with pre.RunLock(path, require_existing=True):
                pytest.fail("native writer obtained a held lock")
    assert path.read_bytes() == original
    with pytest.raises(RuntimeError, match="original_lock_identity_changed"):
        with pre.ExistingLock(path, (identity[0], identity[1] + 1)):
            pytest.fail("obtained an unproven lock")

from __future__ import annotations

import ast
import base64
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from release import before_claim as recovery, before_claim_probe, cli, finalization, production, supervisor, vm_lifecycle as vm
from release.atomic import canonical_json
from release.production_snapshot import snapshot_sha256
from release.process import run_hidden


TARGET = "a" * 40
BASE = "b" * 40
BOOT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
IMAGE = "sha256:" + "1" * 64
CANDIDATE = "sha256:" + "2" * 64


def write(path, value):
    path.write_bytes(canonical_json(value) + b"\n")


def observation(node, config):
    facts = dict(release_id=config["release_id"], node=node, challenge=config["challenge"], idle=True, locks=[[11, 22]])
    if node == "local_vm":
        facts["locks"].append([11, 24])
        return dict(facts, boot=BOOT, manifest=config["manifest"], output=config["output"], task="exited",
                    probe_db="sub2api_v2_" + recovery._digest(config["release_id"].encode())[:24],
                    isolated_resources=False, old_tag=False, dev_healthy=True)
    service = dict(enabled="static", is_active_exit=3, ActiveState="inactive", SubState="dead", MainPID="0",
                   ControlPID="0", ExecMainStatus="0", ExecMainExitTimestampMonotonic="1")
    return dict(facts, slot_sha256="3" * 64, upstream_sha256="4" * 64, port="18080", image=IMAGE,
                base=BASE, snapshot=config["snapshot"], trust=config["trust"], migration_count=0,
                active_claim=False, release_directory=False, consumed=False, state=False, prepared=False,
                candidate_image=False, candidate_container=False, active_slot_healthy=True, nginx=True,
                backup_timer=True, backup_service=service, empty_stage=None)


@pytest.fixture
def case(tmp_path, monkeypatch, request):
    profile = getattr(request, "param", "296")
    identifier = f"{profile}-{TARGET[:12]}-1797434896-bc704af5"
    root = tmp_path / identifier
    shared = tmp_path / "shared"
    shared.mkdir()
    (tmp_path / ".release.lock").write_bytes(b"lock")
    (root / "gate").mkdir(parents=True)
    (root / "logs").mkdir()
    trust = tmp_path / "trust"
    trust.write_bytes(b"public")
    for name in recovery.ORIGINALS:
        (root / name).write_bytes(name.encode())
    snapshot = dict(current_image_id=IMAGE, production_current_commit_sha=BASE, schema_migrations=[], plan={})
    manifest = dict(schema=2, profile=profile, release_id=identifier, commit_sha=TARGET, deployment_mode="downtime",
                    recovery_gate=dict(mode="specialized", base_commit=BASE, target_commit=TARGET),
                    migration_catalog=[], runner_sha256="5" * 64, profile_contract_sha256=recovery._digest(b"contract"))
    evidence = dict(candidate_image_id=CANDIDATE, production_current_image_id=IMAGE,
                    candidate_archive_sha256=recovery._hash(root / "gate/candidate.tar.gz"),
                    production_snapshot_sha256=snapshot_sha256(snapshot))
    signed = dict(manifest=manifest, evidence=evidence)
    write(root / "gate/gate.json", signed)
    write(root / "manifest.json", manifest)
    write(root / "production-snapshot.json", snapshot)
    owner = dict(schema=1, vm_identity="test", release_id=identifier, source_commit=TARGET, pid=42, process_token="dead",
                 lease_token="owner", initially_running=True, vm_started_by_release=False, vm_boot_id=BOOT,
                 lease_status="retained", vm_cleanup_status="retained_failure", vm_power_status="running")
    write(root / "vm-lifecycle.json", owner)
    write(shared / "owner.json", owner)
    write(root / "runner.json", dict(schema=1, release_id=identifier, commit=TARGET, profile=profile, status="failed",
                                     exit_code=1, pid=42, process_token="dead", runner_sha256="5" * 64,
                                     deployment_mode="downtime", started_at=10, finished_at=50, terminal_receipt_schema=1))
    for name, stage, status in (("state.json", "vm_validate", "verified"), ("release-state.json", "production_release", "failed")):
        state = recovery.RunState.create(root / name, identifier)
        if stage == "vm_validate":
            state.transition(stage, "running", {"operation": "build_dependencies"})
        state.transition(stage, "running")
        state.transition(stage, status, {"gate_dir": str(root / "gate")} if stage == "vm_validate" else None)
    write(root / "gate/production-result.json", dict(release_id=identifier, deployment_mode="downtime", status="failed",
          stage="failed_before_claim", history=[dict(at=20, stage="stage_assets"), dict(at=40, stage="failed_before_claim")]))
    calls = []
    settings = SimpleNamespace(identity="test")
    ssh = Mock(spec=recovery.SSHRunner)
    ssh.run.side_effect = lambda node, script, fields, **kwargs: SimpleNamespace(
        values={"vm_boot_id": BOOT} if "vm_boot_id" in fields else {"vm_preserve_verified": "true"})

    def remote(node, script, fields, payload, timeout):
        assert script == "exec python3 -I -B -" and fields == {"facts"} and timeout == 120
        assert ssh.release_id is None and ssh.event_log_path is None
        compile(payload, "probe", "exec")
        config = ast.literal_eval(ast.parse(payload).body[-1].value.args[0])
        facts = observation(node, config)
        calls.append(node)
        change(node, facts)
        return SimpleNamespace(values={"facts": base64.b64encode(canonical_json(facts)).decode()})

    change = Mock()
    ssh.run_with_input.side_effect = remote
    verify = Mock(return_value=signed)
    monkeypatch.setattr(recovery, "verify_gate", verify)
    monkeypatch.setattr(supervisor, "verify_gate", verify)
    monkeypatch.setattr(supervisor, "RUN_ROOT", tmp_path)
    monkeypatch.setattr(supervisor, "_process_token", lambda pid: None)
    monkeypatch.setattr(recovery, "TRUSTED_VM_PUBLIC_KEY", trust)
    monkeypatch.setattr(recovery, "committed_profile_contract", lambda commit: b"contract")
    monkeypatch.setattr(recovery, "runner_checksum", lambda: "5" * 64)
    monkeypatch.setattr(recovery, "process_identity", lambda pid: None)
    monkeypatch.setattr(recovery, "plan_migrations", lambda catalog, migrations: {})
    monkeypatch.setattr(recovery, "SSHRunner", lambda **kwargs: ssh)
    monkeypatch.setattr(vm, "load_settings", lambda: settings)
    monkeypatch.setattr(vm, "_shared_dir", lambda settings: shared)
    monkeypatch.setattr(vm.VMLease, "_running", lambda lease: True)
    monkeypatch.setattr(vm.VMLease, "_vmrun", Mock(side_effect=AssertionError("power change")))
    monkeypatch.setattr(recovery, "ReleaseDoctor", Mock())
    recovery.ReleaseDoctor.return_value.run.side_effect = [
        dict(production_current_image_id=IMAGE, production_current_commit_sha=BASE),
        dict(production_current_image_id=CANDIDATE, production_current_commit_sha=TARGET),
    ]
    monkeypatch.setattr(recovery, "ProductionRelease", Mock())
    return SimpleNamespace(root=root, shared=shared, calls=calls, change=change, owner=owner, verify=verify,
                           original=recovery._pins(root), ssh=ssh)


@pytest.mark.parametrize("case", ["295", "296"], indirect=True)
def test_preserve_revalidates_same_boot_and_remote_without_overwriting(case):
    result = recovery.reconcile(case.root, "preserve")
    assert result["application_deployed"] is False
    assert case.calls == ["local_vm", "racknerd"] * 2
    assert recovery._read(case.shared / "owner.json")["lease_status"] == "released"
    assert recovery._pins(case.root) == case.original
    assert recovery.reconcile(case.root, "verify") == result
    assert case.calls == ["local_vm", "racknerd"] * 3
    assert case.verify.call_args.kwargs["allow_expired"] is True
    with pytest.raises(RuntimeError, match="attempt_exists"):
        recovery.reconcile(case.root, "resume")
    with pytest.raises(RuntimeError, match="not successfully terminal"):
        supervisor.verified_result_view(case.root.name)
    recovery.ProductionRelease.assert_not_called()


@pytest.mark.parametrize("name,changes", [
    ("gate/production-result.json", {"stage": "incomplete_remote_claim"}),
    ("gate/production-result.json", {"history": [{"stage": "stage_assets_verified", "at": 20},
                                                 {"stage": "failed_before_claim", "at": 40}]}),
    ("runner.json", {"process_token": "other"}), ("runner.json", {"exit_code": True}),
    ("runner.json", {"runner_sha256": "6" * 64}), ("manifest.json", {"profile": "294"}),
    ("release-state.json", {"status": "verified"}), ("state.json", {"history": []}),
    ("production-snapshot.json", {"current_image_id": CANDIDATE}),
    ("vm-lifecycle.json", {"vm_started_by_release": True}),
])
def test_mismatched_source_blocks_before_ssh(case, name, changes):
    path = case.root / name
    write(path, {**recovery._read(path), **changes})
    with pytest.raises(RuntimeError):
        recovery.reconcile(case.root, "preserve")
    assert not case.calls and recovery._read(case.shared / "owner.json") == case.owner


@pytest.mark.parametrize("field,value", [("active_claim", True), ("consumed", True), ("prepared", True),
    ("state", True), ("release_directory", True), ("candidate_image", True), ("candidate_container", True),
    ("base", TARGET), ("snapshot", "0" * 64), ("idle", 1), ("challenge", "replayed"), ("empty_stage", {})])
def test_remote_drift_at_commit_keeps_owner(case, field, value):
    def change(node, facts):
        if len(case.calls) == 4:
            facts[field] = value
    case.change.side_effect = change
    with pytest.raises(RuntimeError):
        recovery.reconcile(case.root, "preserve")
    assert recovery._read(case.shared / "owner.json") == case.owner
    assert not (case.root / "before-claim-preserve/receipt.json").exists()
    with pytest.raises(RuntimeError, match="attempt_exists"):
        recovery.reconcile(case.root, "preserve")


def test_live_gate_required_before_resume(case):
    case.verify.side_effect = RuntimeError("gate has expired")
    with pytest.raises(RuntimeError, match="expired"):
        recovery.reconcile(case.root, "resume")
    assert case.verify.call_args.kwargs == dict(allow_historical_runner=False, allow_expired=False, accepted_schemas={2})
    assert not case.calls and not (case.root / "before-claim-resume").exists()


def finish(case):
    recovery.ProductionRelease.call_args.kwargs["before_claim_guard"]()
    evidence = dict(direct_health="pass", direct_route_health="pass", direct_streaming="not_checked",
                    dmit_route_health="pass", dmit_streaming="not_checked", canary_usage_recorded="not_checked",
                    real_client_ip="not_checked", final_health="pass", dmit_final_health="pass", gate_consumed="true",
                    plaintext_state_removed="true", backup_units_restored="true", nginx_ingress_policy="pass",
                    running_image_id=CANDIDATE)
    write(case.root / "before-claim-resume/gate/production-result.json", dict(release_id=case.root.name,
          deployment_mode="downtime", status="verified", stage="production_verified",
          history=[dict(stage="production_verified", evidence=evidence)]))


@pytest.mark.parametrize("case", ["295", "296"], indirect=True)
def test_resume_preserves_failure_and_verifies_independently(case):
    recovery.ProductionRelease.return_value.execute.side_effect = lambda: finish(case)
    recovery.reconcile(case.root, "resume")
    result = supervisor.verified_result_view(case.root.name)
    assert result["before_claim_resumed"] and result["claim_final_state"] == "consumed"
    status = supervisor.status_view(case.root.name)
    assert status["before_claim_status"] == "verified" and status["runner_status"] == "failed"
    assert status["vm_cleanup_status"] == "preserved" and status["image_ids_match"]
    assert recovery._pins(case.root) == case.original
    assert recovery._read(case.shared / "owner.json")["lease_status"] == "released"
    with pytest.raises(RuntimeError, match="attempt_exists"):
        recovery.reconcile(case.root, "resume")
    (case.root / "logs/runner.stderr.log").write_bytes(b"drift")
    with pytest.raises(RuntimeError, match="intent_changed"):
        supervisor.verified_result_view(case.root.name)


def test_failed_resume_blocks_replay_and_retains(case):
    recovery.ProductionRelease.return_value.execute.side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError, match="interrupted"):
        recovery.reconcile(case.root, "resume")
    assert recovery._read(case.shared / "owner.json") == case.owner
    with pytest.raises(RuntimeError, match="attempt_exists"):
        recovery.reconcile(case.root, "resume")
    assert recovery._pins(case.root) == case.original


def test_postdoctor_must_prove_candidate_before_owner_release(case):
    recovery.ProductionRelease.return_value.execute.side_effect = lambda: finish(case)
    recovery.ReleaseDoctor.return_value.run.return_value = dict(production_current_image_id=IMAGE, production_current_commit_sha=BASE)
    recovery.ReleaseDoctor.return_value.run.side_effect = None
    with pytest.raises(RuntimeError, match="doctor_candidate"):
        recovery.reconcile(case.root, "resume")
    assert recovery._read(case.shared / "owner.json") == case.owner
    assert not (case.root / "before-claim-resume/receipt.json").exists()


def test_guard_failure_never_attempts_claim_recovery(monkeypatch):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.result = {}
    release.stage = Mock()
    release.before_claim_guard = Mock(side_effect=RuntimeError("changed"))
    release.profile = {"minimum_backup_free_bytes": 1}
    release.runner = release.environment = release.release_id = None
    release.gate_dir = Path("gate")
    release.upload_assets = Mock()
    release.remote_gate_claimed = Mock()
    monkeypatch.setattr(production, "ensure_backup_capacity", Mock())
    with pytest.raises(RuntimeError, match="changed"):
        release.execute()
    release.upload_assets.assert_not_called()
    release.remote_gate_claimed.assert_not_called()


@pytest.mark.parametrize("command,operation", [("reconcile-before-claim-preserve", "preserve"),
    ("verify-before-claim-preserve", "verify"), ("resume-before-claim", "resume"), ("close-before-claim", "close")])
def test_cli_dispatches_under_environment_pin(command, operation, monkeypatch):
    handler, pin = Mock(), Mock()
    monkeypatch.setattr(cli, "pin_deployment_environment", pin)
    monkeypatch.setattr(supervisor, "before_claim", handler)
    monkeypatch.setattr(sys, "argv", ["release.py", command, "release-id"])
    cli.main()
    pin.assert_called_once()
    assert handler.call_args.args[0].before_claim_operation == operation


def test_missing_release_and_state_skip_find(case, monkeypatch):
    ssh = Mock()
    ssh.run.return_value.values = dict(active_claim="absent", state_present="false", recovered="false", consumed="false",
        app_health="healthy", nginx_active="true", backup_timer_enabled="true", running_image_id=IMAGE,
        candidate_exists="false", migration_started="false", route_started="false", ingress_transaction="absent")
    monkeypatch.setattr(supervisor, "SSHRunner", lambda: ssh)
    monkeypatch.setattr(supervisor, "_process_token", lambda pid: None)
    supervisor._inspect_reconciliation(case.root.name)
    script = ssh.run.call_args.args[1]
    section = script[script.index("migration_roots=()"):script.index("migration_started=false")]
    section = section.replace("/opt/sub2api/releases/" + case.root.name, "missing-release")
    section = section.replace("/opt/sub2api/backups/release-state/" + case.root.name, "missing-state")
    bash = Path("C:/Program Files/Git/bin/bash.exe")
    if not bash.exists() and not shutil.which("bash"):
        pytest.skip("bash unavailable")
    command = [str(bash) if bash.exists() else "bash", "-c", "set -Eeuo pipefail\nstate_present=false\n"
               "find() { exit 73; }\n" + section + 'test -z "$migration_markers"']
    assert run_hidden(command, cwd=case.root, capture_output=True, timeout=10).returncode == 0
    (case.root / "missing-release").mkdir()
    assert run_hidden(command, cwd=case.root, capture_output=True, timeout=10).returncode == 73


@pytest.mark.parametrize("name", ["before-claim-resume", "before-claim-preserve"])
def test_old_reconcile_cannot_overwrite_failure(case, name):
    (case.root / name).mkdir()
    with pytest.raises(RuntimeError, match="original failure|missing_intent"):
        supervisor.reconcile(SimpleNamespace(mode="recover", release_id=case.root.name))
    assert recovery._pins(case.root) == case.original


@pytest.mark.parametrize("name", ["intent.json", "commit-ready.json", "receipt.json", "evidence.json",
                                  "gate/gate.sig", "gate/production-result.json"])
def test_resumed_terminal_witness_tampering_is_blocked(case, name):
    recovery.ProductionRelease.return_value.execute.side_effect = lambda: finish(case)
    recovery.reconcile(case.root, "resume")
    path = case.root / "before-claim-resume" / name
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(RuntimeError):
        supervisor.verified_result_view(case.root.name)


@pytest.mark.parametrize("change", ["two", "order", "operation", "gate", "contract"])
def test_only_producer_vm_history_and_contract_are_accepted(case, change):
    path = case.root / "state.json"
    state = recovery._read(path)
    events = state["history"]
    if change == "two":
        events.pop(0)
    elif change == "order":
        events[0], events[1] = events[1], events[0]
    elif change == "operation":
        events[0]["evidence"]["operation"] = "other"
    elif change == "gate":
        events[2]["evidence"]["gate_dir"] = "other"
    else:
        (case.root / "profile-contract.json").write_bytes(b"wrong")
    write(path, state)
    with pytest.raises(RuntimeError, match="history|profile_contract"):
        recovery.reconcile(case.root, "preserve")
    assert not case.calls


@pytest.mark.parametrize("mode,stage", [("fast", b"candidate_archive\n"), ("specialized", b"old_image_tag_cleanup\n")])
def test_vm_stage_bound_to_signed_mode(monkeypatch, mode, stage):
    monkeypatch.setattr(before_claim_probe, "directory", Mock())
    monkeypatch.setattr(before_claim_probe, "checksum", Mock(side_effect=["manifest", before_claim_probe.digest(stage)]))
    with pytest.raises(KeyError, match="output"):
        before_claim_probe.vm(dict(release_id="test", manifest="manifest", recovery_mode=mode))
    monkeypatch.setattr(before_claim_probe, "checksum", Mock(side_effect=["manifest", before_claim_probe.digest(b"verified\n")]))
    with pytest.raises(RuntimeError, match="unproven"):
        before_claim_probe.vm(dict(release_id="test", manifest="manifest", recovery_mode=mode))


def test_resume_capacity_loss_cannot_repeat_verified_maintenance(case, monkeypatch):
    write(case.root / "backup-maintenance.json", dict(status="verified", release_id=case.root.name))
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.result = {}
    release.stage = Mock()
    release.before_claim_guard = Mock()
    release.manifest = recovery._read(case.root / "manifest.json")
    release.evidence = {"candidate_size": 100}
    release.runner = release.environment = release.profile = None
    release.release_id = case.root.name
    release.gate_dir = case.root / "before-claim-resume/gate"
    release.upload_assets = Mock()
    monkeypatch.setattr(production, "ensure_backup_capacity", Mock())
    monkeypatch.setattr(production, "check_peak_capacity", Mock(side_effect=RuntimeError("insufficient")))
    with pytest.raises(RuntimeError, match="insufficient"):
        release.execute()
    release.before_claim_guard.assert_called_once()
    production.ensure_backup_capacity.assert_not_called()
    release.upload_assets.assert_not_called()


@pytest.mark.parametrize("phase", ["doctor", "capacity"])
def test_pre_upload_failure_closes_without_resending(case, phase, monkeypatch):
    attempt = case.root / "before-claim-resume"
    def blocked():
        write(attempt / "gate/production-result.json", dict(release_id=case.root.name, status="blocked_reconciliation",
              stage="resume_before_claim_blocked", history=[dict(stage="resume_before_claim_blocked")]))
        raise RuntimeError("capacity")
    if phase == "doctor":
        recovery.ReleaseDoctor.return_value.run.side_effect = RuntimeError(phase)
    else:
        recovery.ProductionRelease.return_value.execute.side_effect = blocked
    report = Mock()
    monkeypatch.setattr(supervisor, "publish_report", report)
    with pytest.raises(RuntimeError, match=phase):
        supervisor.before_claim(SimpleNamespace(release_id=case.root.name, before_claim_operation="resume"))
    assert report.call_args.kwargs["resumed"]
    assert supervisor.status_view(case.root.name)["before_claim_status"] == "blocked_reconciliation"
    result = recovery.reconcile(case.root, "close")
    assert result == recovery.reconcile(case.root, "verify")
    assert supervisor.status_view(case.root.name)["before_claim_status"] == "released_preserved_running"
    assert recovery.ProductionRelease.return_value.execute.call_count == int(phase == "capacity")
    assert recovery._pins(case.root) == case.original
    with pytest.raises(RuntimeError, match="attempt_exists"):
        recovery.reconcile(case.root, "resume")


@pytest.mark.parametrize("running", [False, True])
def test_consumed_after_doctor_failure_uses_attempt_for_finalization(case, monkeypatch, running):
    recovery.ProductionRelease.return_value.execute.side_effect = lambda: finish(case)
    recovery.ReleaseDoctor.return_value.run.side_effect = [dict(production_current_image_id=IMAGE, production_current_commit_sha=BASE),
        RuntimeError("postdoctor"), dict(production_current_image_id=CANDIDATE, production_current_commit_sha=TARGET)]
    with pytest.raises(RuntimeError, match="postdoctor"):
        recovery.reconcile(case.root, "resume")
    state_path = case.root / "before-claim-resume/release-state.json"
    if running:
        state = recovery._read(state_path)
        state.update(status="running", history=state["history"][:1])
        write(state_path, state)
        with pytest.raises(RuntimeError, match="orchestration state"):
            supervisor._verified_evidence_view(case.root.name, resumed=True)
    previous = state_path.read_bytes()
    proof = Mock()
    monkeypatch.setattr(finalization, "_remote_consumed", proof)
    monkeypatch.setattr(supervisor, "publish_report", Mock())
    with pytest.raises(RuntimeError, match="preserve-running-vm"):
        supervisor.finalize_consumed(SimpleNamespace(release_id=case.root.name, preserve_running_vm=False))
    supervisor.finalize_consumed(SimpleNamespace(release_id=case.root.name, preserve_running_vm=True))
    assert proof.call_args.kwargs["backup_evidence"]["gate_consumed"] == "true"
    assert state_path.read_bytes() == previous
    assert supervisor.verified_result_view(case.root.name)["before_claim_resumed"]
    assert recovery._pins(case.root) == case.original
    recovery.ProductionRelease.return_value.execute.assert_called_once()


def test_owner_already_released_repairs_only_missing_receipt(case, monkeypatch):
    recovery.ProductionRelease.return_value.execute.side_effect = lambda: finish(case)
    original = Path.open
    def interrupted(path, *args, **kwargs):
        if path.name.startswith(".receipt.json.") and args == ("xb",):
            with original(path, *args, **kwargs) as stream:
                stream.write(b"short")
                raise RuntimeError("disk full")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", interrupted)
    with pytest.raises(RuntimeError, match="disk full"):
        recovery.reconcile(case.root, "resume")
    monkeypatch.setattr(Path, "open", original)
    attempt = case.root / "before-claim-resume"
    assert not (attempt / "receipt.json").exists()
    assert next(attempt.glob(".receipt.json.*.tmp")).read_bytes() == b"short"
    owner = case.shared / "owner.json"
    assert recovery._read(owner)["lease_status"] == "released"
    previous = owner.stat().st_mtime_ns
    assert recovery.reconcile(case.root, "close")["before_claim_resumed"]
    with pytest.raises(RuntimeError, match="terminal_operation"):
        recovery.reconcile(case.root, "recover")
    with pytest.raises(RuntimeError, match="terminal_operation"):
        recovery.reconcile(case.root, "close")
    assert owner.stat().st_mtime_ns == previous
    assert recovery._pins(case.root) == case.original
    recovery.ProductionRelease.return_value.execute.assert_called_once()


@pytest.mark.parametrize("decision", ["claim_only_recover", "downtime_resume_old"])
def test_claim_recovery_lost_response_never_resends_and_preserves_originals(case, monkeypatch, decision):
    attempt = case.root / "before-claim-resume"
    def interrupted():
        write(attempt / "gate/production-result.json", dict(release_id=case.root.name, status="blocked_reconciliation",
              deployment_mode="downtime", stage="stage_assets_verified",
              history=[dict(stage="stage_assets"), dict(stage="stage_assets_verified")]))
        raise RuntimeError("interrupted")
    recovery.ProductionRelease.return_value.execute.side_effect = interrupted
    with pytest.raises(RuntimeError, match="interrupted"):
        recovery.reconcile(case.root, "resume")
    files = recovery._attempt_files(attempt)
    inspection = dict(runner_exit_proven=True, runner_alive=False, decision=decision, candidate_image_id=CANDIDATE)
    monkeypatch.setattr(supervisor, "_inspect_reconciliation", Mock(return_value=inspection))
    monkeypatch.setattr(supervisor, "_prove_pre_state_claim", Mock())
    monkeypatch.setattr(supervisor, "_pre_state_recovery_script", Mock(return_value="cleanup"))
    send = Mock(side_effect=RuntimeError("lost_response"))
    monkeypatch.setattr(supervisor, "_resume_interrupted_downtime", send)
    original = case.ssh.run.side_effect
    def remote(node, script, fields, **kwargs):
        if script == "cleanup":
            return send()
        if fields == production.RECOVERED_CLAIM_FIELDS:
            assert 'test -s "$recovered/plaintext-cleaned"' in script
            proof = dict.fromkeys(fields, "true")
            proof.update(running_image_id=IMAGE, application_health="pass")
            return SimpleNamespace(values=proof)
        return original(node, script, fields, **kwargs)
    case.ssh.run.side_effect = remote
    args = SimpleNamespace(mode="recover", release_id=case.root.name)
    with pytest.raises(RuntimeError, match="lost_response"):
        supervisor.reconcile(args)
    with pytest.raises(RuntimeError, match="already_requested"):
        supervisor.reconcile(args)
    assert recovery._read(case.shared / "owner.json") == case.owner
    inspection.update(decision="already_recovered" if decision == "claim_only_recover" else "downtime_finish_old",
                      active_claim="absent")
    supervisor.reconcile(args)
    result = supervisor.recovered_result_view(case.root.name)
    assert result["claim_final_state"] == "recovered" and result["recovery_stage"] == "recovered_after_interruption"
    assert result["candidate_image_id"] == CANDIDATE and result["running_image_id"] == IMAGE
    case.ssh.run.side_effect = lambda *args, **kwargs: SimpleNamespace(values={"running_image_id": CANDIDATE})
    with pytest.raises(RuntimeError, match="remote recovery evidence"):
        supervisor.recovered_result_view(case.root.name)
    assert recovery._read(case.shared / "owner.json")["lease_status"] == "released"
    assert recovery._pins(case.root) == case.original and recovery._attempt_files(attempt) == files
    send.assert_called_once()
    recovery.ProductionRelease.return_value.execute.assert_called_once()


def test_resume_promotion_capacity_is_read_only_and_accounts_for_daily(case, monkeypatch):
    from release import capacity

    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.stage = Mock()
    release.before_claim_guard = Mock()
    release.runner = Mock(spec=production.SSHRunner)
    release.environment = SimpleNamespace(assert_current=Mock(), deployment={"backup_upload": {"node": "backup"}})
    release.profile = {"minimum_backup_free_bytes": 100}
    release.capacity_report = {"estimates": {"next_daily_bytes": 300}}
    release._generate_backup = Mock(return_value={"local_restore_point_ready": "true", "artifact_size": "200"})
    storage = {}
    for path in ("root", "daily", "releases"):
        storage.update({path + "_free_bytes": production.UPLOAD_RESERVE_BYTES + 599,
                        path + "_device": 1, path + "_free_inodes": 1})
    monkeypatch.setattr(capacity, "measure", Mock(return_value=storage))
    monkeypatch.setattr(production, "ensure_backup_capacity", Mock())
    with pytest.raises(RuntimeError, match="promotion capacity"):
        release.backup()
    production.ensure_backup_capacity.assert_not_called()
    release.runner.create_temp_dir.assert_not_called()

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release import cli, observer, production, recovery_bundle, recovery_evidence, release_report as reports, supervisor
from release.worker_errors import ReleaseChildFailure, diagnostic, run_release_child
from test_recovery_bundle import materialize


IDENTIFIER = "294-aaaaaaaaaaaa-12345-1234abcd"
IMAGE = "sha256:" + "b" * 64
PRIVATE = "sensitive_input_DO_NOT_PRINT"
VALID = dict(release_id=IDENTIFIER, status="verified", candidate_image_id=IMAGE,
             running_image_id=IMAGE, claim_final_state="consumed")


def write(root, filename, value):
    path = root / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def run_dir(tmp_path):
    root = tmp_path / IDENTIFIER
    manifest = dict(release_id=IDENTIFIER, commit_sha="a" * 40, deployment_mode="downtime", profile="294",
                    version="0.2.22-baiyu", new_migrations=[], recovery_gate={"mode": "full"})
    write(root, "manifest.json", manifest)
    write(root, "runner.json", dict(release_id=IDENTIFIER, status="verified", started_at=2, finished_at=90,
                                    exit_code=0, process_token=PRIVATE))
    write(root, "state.json", dict(release_id=IDENTIFIER, status="verified", stage="vm_validate"))
    write(root, "gate/gate.json", dict(manifest=manifest, evidence=dict(
        candidate_image_id=IMAGE, production_current_image_id="sha256:" + "c" * 64,
        migration_evidence={"pending": [{"filename": "314_example.sql", "description": PRIVATE}]})))
    history = [dict(stage=stage, at=at) for stage, at in (
        ("stage_assets", 10), ("backup", 15), ("backup_verified", 28), ("downtime_waiting_for_requests", 30),
        ("downtime_requests_checked", 38), ("downtime_draining", 40), ("downtime_stopped", 46),
        ("migration_and_switch", 52), ("candidate_healthy", 60), ("public_route_verification", 63),
        ("nginx_reloaded", 65), ("split_route_verified", 70), ("production_verified", 80))]
    history[2]["evidence"] = dict(backup_promotion="verified", artifact_sha256="f" * 64, release_artifact=PRIVATE)
    history[8]["evidence"] = dict(migration_verified="true")
    history[-1]["evidence"] = dict(running_image_id=IMAGE, gate_consumed="true", dmit_route_health="pass",
                                    direct_streaming="not_checked", backup_units_restored="true", real_client_ip=PRIVATE)
    write(root, "gate/production-result.json", dict(release_id=IDENTIFIER, status="verified", history=history,
                                                   stage="production_verified"))
    (root / "logs").mkdir()
    events = [dict(script="release.cli", release_id=IDENTIFIER, event=event, stage="vm_validate", message=PRIVATE,
                   timestamp=f"2026-01-01T00:00:{stamp}Z") for event, stamp in (("stage_started", "10"), ("stage_finished", "13.100"))]
    (root / "logs/events.jsonl").write_text("\n".join(map(json.dumps, events)) + "\n{", encoding="utf-8")
    return root


def test_report_uses_signed_pending_not_profile_delta_and_distinguishes_reopen(run_dir):
    report = reports.build_report(run_dir, result=VALID)
    assert report["verification"] == "verified"
    assert report["version"] == "0.2.22-baiyu" and report["images"]["match"]
    assert report["migrations"] == dict(profile_new=[], gate_pending=["314_example.sql"], verified="true")
    assert report["backup"]["artifact_sha256"] == "f" * 64
    assert report["duration_seconds"]["vm_validate"] == 3.1
    assert report["duration_seconds"]["backup"] == 13 and report["duration_seconds"]["runner_total"] == 88
    assert report["downtime_timing_source"] == "stage_estimate"
    assert report["drain_and_stop_timing_source"] == "stage_estimate"
    assert report["downtime_seconds"] == dict(request_wait=8, drain_and_stop=6, preflight_and_ingress=6,
        migration_and_startup=8, checks_before_expose=3, expose=2, drain_to_reopen=25, stopped_to_reopen=19, public_verification=5,
        drain_to_routes_verified=30, finalize=10)
    assert "direct_streaming" in report["outstanding"] and report["checks"]["dmit_route_health"] == "pass"
    assert PRIVATE not in json.dumps(report)


@pytest.mark.parametrize("stage, reported, failed", [
    ("backup_transfer_verified", "backup_transfer_verified", "backup_transfer_verified"),
    ("backup_transfer_verified_" + PRIVATE, "unknown", "runner"),
])
def test_transfer_stage_preserves_failure_without_proving_promotion(run_dir, stage, reported, failed):
    history = [dict(stage="backup", at=15), dict(stage=stage, at=28, evidence=dict(
        backup_transfer_attempt="2", backup_attempt_id=IDENTIFIER + "-1", recovery_tar_size="1024"))]
    write(run_dir, "gate/production-result.json", dict(release_id=IDENTIFIER, status="failed",
                                                       stage=stage, history=history))
    details = diagnostic(stage, production.RemoteCommandFailed(PRIVATE, 41))
    error = ReleaseChildFailure("production_release", subprocess.CalledProcessError(
        1, [PRIVATE], stderr=json.dumps(details).encode()))
    reports.publish_report(run_dir, error=error)
    report = json.loads((run_dir / reports.REPORT).read_bytes())
    assert report["production_stage"] == reported
    assert report["failure"]["stage"] == failed and report["failure"]["remote_exit_code"] == 41
    assert report["backup"] == dict(promotion="unknown", artifact_sha256=None, bytes=None)
    assert report["duration_seconds"]["backup"] is None and report["verification"] == "unproven"
    summary = reports.summary(run_dir)
    assert failed in summary and PRIVATE not in summary and PRIVATE not in json.dumps(report)


def test_downtime_keeps_same_host_receipt_separate_from_controller_estimates(run_dir):
    history = [dict(stage=stage, at=at) for stage, at in (
        ("production_preflight_v2", 1797443926), ("production_preflight_v2_verified", 1797443933),
        ("freeze", 1797443940), ("backup", 1797443947), ("backup_verified", 1797444512),
        ("downtime_draining", 1797444512), ("downtime_stopped", 1797444544),
        ("migration_and_switch", 1797444575), ("nginx_reloaded", 1797444666), ("split_route_verified", 1797444678))]
    history[4]["evidence"] = dict(artifact_size="2011330152")
    stopped = dict(drain_started_at="20261216T181155Z", stopped_at="20261216T181205Z")
    history[6]["evidence"] = stopped
    production_result = dict(release_id=IDENTIFIER, history=history)
    write(run_dir, "gate/production-result.json", production_result)
    report = reports.build_report(run_dir)
    assert report["duration_seconds"]["preflight"] == 7
    assert report["backup"]["bytes"] == 2011330152
    assert report["downtime_timing_source"] == "stage_estimate"
    assert report["drain_and_stop_timing_source"] == "utc_receipt"
    downtime = report["downtime_seconds"]
    assert downtime["drain_and_stop"] == 10 and downtime["preflight_and_ingress"] == 31
    assert downtime["drain_to_reopen"] == 154 and downtime["stopped_to_reopen"] == 122
    assert downtime["drain_to_routes_verified"] == 166 and downtime["public_verification"] == 12
    for invalid in (None, "20261216T181129Z", "20261216T181205+0800", "20261316T181205Z"):
        stopped["stopped_at"] = invalid
        write(run_dir, "gate/production-result.json", production_result)
        reports.publish_report(run_dir)
        report = json.loads((run_dir / reports.REPORT).read_bytes())
        assert report["downtime_timing_source"] == "stage_estimate"
        assert report["drain_and_stop_timing_source"] == "stage_estimate"
        assert report["downtime_seconds"]["drain_and_stop"] == 32
        assert report["downtime_seconds"]["drain_to_reopen"] == 154
        assert "控制端阶段估算" in reports.summary(run_dir)


def test_summary_marks_saved_legacy_report_as_cross_host_estimate(run_dir):
    write(run_dir, reports.REPORT, dict(release_id=IDENTIFIER, before_claim_resumed=False,
        downtime_timing_source="utc_receipt", downtime_seconds={"drain_to_reopen": 219}))
    assert "旧报告跨主机时钟估算" in reports.summary(run_dir)


def test_doctor_excludes_nested_work_and_postdoctor_requires_own_events(run_dir):
    rows = []
    for script, stage, start, end in (("release.cli", "doctor", 1, 41), ("release.cli", "build_dependencies", 3, 7),
                                      ("release.supervisor", "postdoctor", 40, 46)):
        for second, event in ((start, "stage_started"), (end, "stage_finished")):
            rows.append(dict(script=script, stage=stage, event=event, release_id=IDENTIFIER,
                             timestamp=f"2026-12-16T17:22:{second:02d}Z"))
    for count, expected, post in ((4, 36, None), (6, 35, 6)):
        events = sorted(rows[:count], key=lambda row: row["timestamp"])
        (run_dir / "logs/events.jsonl").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
        timings = reports.build_report(run_dir)["duration_seconds"]
        assert timings["doctor"] == expected and timings["build_dependencies"] == 4 and timings["postdoctor"] == post


def test_corrupt_or_foreign_evidence_never_proves_completion(run_dir):
    assert reports.build_report(run_dir)["verification"] == "unproven"
    write(run_dir, "gate/production-result.json", dict(release_id="other", status="verified", history=[]))
    (run_dir / "gate/gate.json").write_bytes(b"{")
    report = reports.build_report(run_dir, result=VALID)
    assert report["verification"] == "unproven" and report["images"]["match"] is None
    assert report["migrations"]["gate_pending"] is None
    assert report["downtime_seconds"]["drain_to_reopen"] is None


def test_summary_and_resume_do_not_rewrite_original(run_dir):
    write(run_dir, "runner.json", dict(release_id=IDENTIFIER, status="failed", started_at=2, finished_at=90))
    write(run_dir, "vm-lifecycle.json", dict(release_id=IDENTIFIER, vm_cleanup_status="retained_failure"))
    reports.publish_report(run_dir, error=RuntimeError(PRIVATE))
    original = (run_dir / reports.REPORT).read_bytes()
    assert PRIVATE not in reports.summary(run_dir)
    resume = run_dir / "before-claim-resume"
    write(resume, "gate/production-result.json", json.loads((run_dir / "gate/production-result.json").read_bytes()))
    reports.publish_report(run_dir, resumed=True, verify=lambda identifier: dict(VALID, before_claim_resumed=True))
    resumed = json.loads((resume / reports.REPORT).read_bytes())
    assert resumed["verification"] == "verified" and resumed["before_claim_resumed"]
    assert resumed["runner_status"] == "failed" and resumed["before_claim_status"] == "verified"
    assert resumed["vm_cleanup_status"] == "preserved" and "vm_cleanup_unproven" not in resumed["outstanding"]
    assert reports.build_report(run_dir, resumed=True, result=VALID)["verification"] == "unproven"
    assert resumed["duration_seconds"]["runner_total"] is None
    assert (run_dir / reports.REPORT).read_bytes() == original
    reports.publish_report(run_dir, verify=lambda identifier: VALID)
    assert "排空至控制端确认入口开放 25 秒" in reports.summary(run_dir)


@pytest.mark.parametrize("status, code", [("verified", 0), ("blocked_reconciliation", 1), ("released_preserved_running", 1)])
def test_follow_prefers_separate_resume_evidence(run_dir, status, code, monkeypatch, capsys):
    reports.publish_report(run_dir, error=RuntimeError(PRIVATE), failed_stage="stage_assets")
    result = dict(VALID, before_claim_resumed=True)
    if status != "released_preserved_running":
        resume = run_dir / "before-claim-resume"
        write(resume, "gate/production-result.json", json.loads((run_dir / "gate/production-result.json").read_bytes()))
        reports.publish_report(run_dir, resumed=True, verify=lambda identifier: result, failed_stage="backup",
                               error=RuntimeError(PRIVATE) if code else None)
    monkeypatch.setattr(observer, "_run_dir", lambda identifier: run_dir)
    monkeypatch.setattr(observer, "status_view", lambda identifier: dict(
        runner_status="failed", runner_alive=False, before_claim_status=status))
    verify = mock.Mock(return_value=result)
    monkeypatch.setattr(observer, "verified_result_view", verify)
    assert observer.follow(argparse.Namespace(release_id=IDENTIFIER, heartbeat=10)) == code
    output = capsys.readouterr().out
    assert "stage_assets" not in output and PRIVATE not in output
    assert verify.call_count == (status == "verified")
    if status == "verified":
        assert "before-claim-resume/release-report.json" in output
        verify.return_value = VALID
        assert observer.follow(argparse.Namespace(release_id=IDENTIFIER, heartbeat=10)) == 1
    elif status == "blocked_reconciliation":
        assert "阶段 backup" in output
    else:
        assert "未发布应用" in output


def test_export_failure_is_sanitized_at_bundle_builder(tmp_path, monkeypatch):
    document = materialize(tmp_path / "fixture")
    child = mock.Mock(side_effect=subprocess.CalledProcessError(128, [PRIVATE], output=b"private", stderr=PRIVATE.encode()))
    monkeypatch.setattr(recovery_bundle.subprocess, "run", child)
    with pytest.raises(ReleaseChildFailure) as caught:
        recovery_bundle.build_recovery_bundle(tmp_path / "new", document, tmp_path)
    assert caught.value.diagnostic == dict(stage="full_dr_export", category="process_exit", exit_code=128)
    assert PRIVATE not in str(caught.value) and "文件摘要" in str(caught.value)
    assert child.call_count == 1 and not (tmp_path / "new" / recovery_bundle.BUNDLE_NAME).exists()


def test_full_dr_blob_export_and_nested_production_failure_are_sanitized(run_dir, monkeypatch):
    failure = subprocess.CalledProcessError(128, [PRIVATE], output=PRIVATE.encode(), stderr=PRIVATE.encode())
    child = mock.Mock(side_effect=failure)
    monkeypatch.setattr(recovery_evidence, "check_output_hidden", child)
    with pytest.raises(ReleaseChildFailure) as caught:
        recovery_evidence._blob_digests(run_dir, {"a" * 40})
    assert child.call_args.kwargs["stderr"] == subprocess.DEVNULL
    assert PRIVATE not in str(caught.value)
    diagnostic = dict(stage="backup", category="remote_exit", exit_code=19,
                      recovery_failure={**caught.value.diagnostic, "raw": PRIVATE})
    error = ReleaseChildFailure("production_release", subprocess.CalledProcessError(
        1, [PRIVATE], stderr=json.dumps(diagnostic).encode()))
    report = reports.build_report(run_dir, error=error)
    primary = report["failure"]
    assert primary["stage"] == "backup" and primary["remote_exit_code"] == 19 and primary["exit_code"] == 1
    recovery = primary["recovery_failure"]
    assert recovery["stage"] == "full_dr_export" and recovery["exit_code"] == 128 and recovery["recovery_hint"]
    assert PRIVATE not in json.dumps(report)


def test_worker_publishes_after_terminal_receipt_and_preserves_primary(monkeypatch, run_dir):
    monkeypatch.setattr(supervisor, "RUN_ROOT", run_dir.parent)
    monkeypatch.setattr(supervisor, "RunLock", mock.MagicMock())
    lease = mock.MagicMock()
    lease.return_value.__enter__.return_value.enabled = False
    monkeypatch.setattr(supervisor, "VMLease", lease)
    monkeypatch.setattr(cli, "deploy", mock.Mock())
    args = argparse.Namespace(profile="294", release_id=IDENTIFIER, commit="a" * 40, deployment_mode="downtime")
    runner = dict(release_id=IDENTIFIER, status="starting", process_token=PRIVATE, pid=os.getpid())
    write(run_dir, "runner.json", runner)
    monkeypatch.setattr(supervisor, "_verified_evidence_view", mock.Mock(return_value=VALID))
    supervisor.worker(args)
    summary = run_dir / reports.REPORT
    assert json.loads(summary.read_bytes())["verification"] == "verified"
    assert PRIVATE not in summary.read_text(encoding="utf-8")
    primary = ReleaseChildFailure("production_release", subprocess.CalledProcessError(17, [PRIVATE]))
    cli.deploy.side_effect = primary
    write(run_dir, "runner.json", runner)
    with pytest.raises(ReleaseChildFailure) as caught:
        supervisor.worker(args)
    assert caught.value is primary
    failure = json.loads(summary.read_bytes())["failure"]
    assert failure["exit_code"] == 17 and "finalize-consumed" in failure["recovery_hint"]
    monkeypatch.setattr(reports, "atomic_write", mock.Mock(side_effect=OSError(PRIVATE)))
    reports.publish_report(run_dir, error=primary)
    assert primary.release_secondary_errors[-1]["operation"] == "publish_report"


def test_production_child_reports_first_failure_without_raw_output(monkeypatch, run_dir, capsys):
    release = object.__new__(production.ProductionRelease)
    release.result = {"stage": "stage_assets", "status": "running"}
    release.claimed = False
    release.runner = release.environment = None
    release.release_id = IDENTIFIER
    release.gate_dir = run_dir / "gate"
    release.profile = {"minimum_backup_free_bytes": 1}
    release.upload_assets = mock.Mock(side_effect=production.RemoteCommandFailed(PRIVATE, 41))
    release.remote_gate_claimed = lambda: False
    release.remote_active_claim_exists = lambda: False
    release.stage = lambda name: release.result.update(stage=name)
    monkeypatch.setattr(production, "ensure_backup_capacity", mock.Mock())
    monkeypatch.setattr(production, "ProductionRelease", lambda *args: release)
    monkeypatch.setattr(sys, "argv", ["production", "--gate", str(run_dir / "gate"), "--profile", "294"])
    with pytest.raises(SystemExit) as stopped:
        production.main()
    output = capsys.readouterr()
    assert stopped.value.code == 1 and PRIVATE not in output.err + output.out
    assert json.loads(output.err) == dict(stage="stage_assets", category="remote_exit", exit_code=41)
    assert release.result["stage"] == "failed_before_claim"
    monkeypatch.setattr(cli, "RUN_ROOT", run_dir.parent)
    monkeypatch.setattr(cli, "verify_gate", lambda *args, **kwargs: {"manifest": {"release_id": IDENTIFIER}})
    monkeypatch.setattr(cli, "assert_release_allowed", mock.Mock())
    monkeypatch.setattr(cli, "run_hidden", mock.Mock(side_effect=subprocess.CalledProcessError(1, [PRIVATE], stderr=output.err.encode())))
    (run_dir / "gate/production-result.json").write_bytes(b"{")
    with pytest.raises(ReleaseChildFailure) as caught:
        cli.release(argparse.Namespace(profile="294", gate=str(run_dir / "gate"), deployment_mode="downtime"), acquire_lock=False)
    assert caught.value.diagnostic == dict(stage="stage_assets", category="remote_exit", exit_code=1, remote_exit_code=41)
    assert PRIVATE not in str(caught.value)
    assert json.loads((run_dir / "release-state.json").read_bytes())["status"] == "blocked_reconciliation"


@pytest.mark.parametrize("stage", ["full_dr_export", "production_release", "vm_validate"])
def test_real_subprocess_failure_never_forwards_argv_or_stderr(run_dir, stage, capsys):
    command = [sys.executable, "-c", "import sys; print(sys.argv[1], file=sys.stderr); sys.exit(42)", PRIVATE]
    with pytest.raises(ReleaseChildFailure) as caught:
        run_release_child(stage, subprocess.run, command)
    report = reports.build_report(run_dir, error=caught.value)
    assert report["failure"]["exit_code"] == 42 and report["failure"]["stage"] == stage
    assert report["failure"]["category"] == "process_exit" and report["failure"]["recovery_hint"]
    assert PRIVATE not in str(caught.value) + json.dumps(report) + capsys.readouterr().err

from __future__ import annotations

from datetime import datetime
import copy
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from unittest.mock import MagicMock, Mock
from zoneinfo import ZoneInfo

import pytest


SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
from release import bluegreen_fixture as fixture
from release import bluegreen_isolated as isolated
from release import bluegreen_traffic as traffic
from release import bluegreen_vm as vm
from release import vm_validate
from release.bluegreen_peak import PEAK_FIELDS


def example(steps=(), completed=0):
    old, candidate = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    baseline = {"production_current_image_id": old, "catalog_sha256": "3" * 64,
                "checksum_policy_sha256": "4" * 64, "production_snapshot_sha256": "5" * 64}
    manifest = {
        **baseline, "profile": "297", "schema": 2, "deployment_mode": "blue-green", "expires_at": 4102444800,
        "created_at": 1899997000,
        "release_id": "297-abcdef123456-1234567890-12345678", "commit_sha": "abcdef123456" + "a" * 28,
        "runner_sha256": "1" * 64, "recovery_gate": {"mode": "specialized"},
        "release_asset_sha256": {vm.SCRIPTS + path: "2" * 64 for path in vm.DRILL_ASSETS},
        "online_migration": {"schema": 1, "steps": list(steps), "limits": {"lock_timeout_ms": 2000}},
    }
    evidence = {
        **baseline, "candidate_image_id": candidate,
        "migration_evidence": {"existing_checksums_verified": True, "pending": []},
        "dual_instance_peak": {key: 1810 for key in PEAK_FIELDS},
    }
    full = [{key: row[key] for key in ("filename", "checksum")} for row in steps]
    pending = evidence["migration_evidence"]["pending"] = full[completed:]
    identity = vm.binding(manifest, evidence)
    evidence["online_migration"] = vm.online_evidence(identity)
    ledger = []
    for index, (phase, start) in enumerate({
        "old": 20, "armed": 80, **({"prefix": 130} if completed else {}), "lock": 200, "concurrent": 550,
        "sse": 2000, "ws": 2010, "http2": 2020, "before_h2": 2500, "candidate": 3600, "after_h2": 3700,
        "hot": 4100, "rollback": 1825000, "rollback_restart": 1830000, "handoff": 1840000, "activated": 2101100,
        "replay": 2102000, "restarted": 2110100, "reverse": 2160000, "reverse_active": 2160400, "downtime": 2280400,
        "forward": 2280500, "forward_active": 2280600,
    }.items()):
        stream = phase in {"sse", "ws", "http2"}
        end = start + (1810000 if stream else 20)
        request = "resp_" + "b" * 32 if phase == "ws" else f"client:00000000-0000-4000-8000-{index:012d}"
        ledger.append({"phase": phase, "request_id": request, "start_ms": start, "end_ms": end, "seen_ms": end + 5,
                       "cost_e8": 1750000, "deltas": 363 if stream else 1, "max_gap_ms": 5100 if stream else 20})
    ids = {role: digit * 64 for role, digit in zip(("candidate", "postgres", "redis"), "678")}
    evidence["dual_instance_peak"].update(
        container_ids=ids, image_ids={"candidate": candidate, "postgres": "sha256:" + "0" * 64,
                                      "redis": "sha256:" + "1" * 64},
        started_ms=990, first_sample_ms=1010, last_sample_ms=2101500, finished_ms=2101510,
        max_gap_ms=5000, duration_seconds=2100, samples=1000,
    )
    restarts = {"armed": full, **({"prefix": []} if completed else {}), "rollback_restart": []}
    boots = [f"00000000-0000-4000-8000-00000000000{number}" for number in range(4, 8)]
    evidence["bluegreen_drill"] = {
        "binding": identity, "scenarios": list(vm.SCENARIOS),
        "ledger": ledger, "lifecycle": {**{role + "_container_id": value for role, value in ids.items()},
            "promoted_stop": {"instance": manifest["release_id"] + "-candidate", "container_id": "a" * 64,
                "stale_generation": "a" * 64 + " " + old + " 2030-03-17T17:48:00.133451887Z", "stale_exit": 73,
                "intent": "a" * 64 + " " + old + " 2030-03-17T17:49:00Z", "interrupted_exit": 75,
                "exit": "a" * 64 + " 2030-03-17T17:49:00Z 2030-03-17T17:50:00Z exited 0"},
            "replay": {"request_id": next(row["request_id"] for row in ledger if row["phase"] == "replay"),
                       "missing_exit": 1, "damaged_exit": 1,
                       "job_sha256": "8" * 64, "receipt_sha256": "5" * 64, "unknown_pending": 1, "replayed_rows": 1},
            "old_restarts": [{"phase": phase, "pending": remaining, "container_id": "d" * 64,
                              "before": boots[index], "after": boots[index + 1], "history_sha256": vm.digest(remaining)}
                             for index, (phase, remaining) in enumerate(restarts.items())],
            "boot_before": "00000000-0000-4000-8000-000000000001", "boot_after": "00000000-0000-4000-8000-000000000002"},
        "images": {name: "sha256:" + digit * 64 for name, digit in zip(("postgres", "redis", "nginx", "python"), "0123")},
        "measurements": {
            "sse_seconds": 1810, "ws_seconds": 1810, "http2_seconds": 1810, "http2_requests": 3, "requests": len(ledger),
            "usage_rows": len(ledger), "dedup_rows": len(ledger), "actual_cost_e8": 1750000*len(ledger), "balance_delta_e8": 1750000*len(ledger),
            "concurrent_writes": 1, "midnight_epoch": 1900000020, "activated_epoch": 1900000022,
            "apply_start_ms": 500, "apply_end_ms": 900, "launch_ms": 1000, "switch_ms": 3000, "switched_ms": 3500,
            "interrupted_ms": 10000, "drained_ms": 1820000, "activated_ms": 2101000, "restarted_ms": 2110000,
            "launch_epoch": 1899997922, "old_exit_epoch": 1899999995, "expiry_epoch": 1900000021, "expiry_updates": 1,
            "rollover_epoch": 1900000022, "rollover_updates": 1,
            "completed_epoch": 1900000202, "completed_ms": 2281000,
        },
    }
    if pending:
        drill = evidence["bluegreen_drill"]
        metrics = drill["measurements"]
        peak = evidence["dual_instance_peak"]
        for row in ledger:
            if row["start_ms"] >= 1000:
                for key in ("start_ms", "end_ms", "seen_ms"):
                    row[key] += 5000
        for values in (metrics, peak):
            for key in values:
                if key.endswith("_ms") and not key.startswith(("apply_", "max_gap")):
                    values[key] += 5000
        for index, start in enumerate((900, 4100)):
            ledger.append({**ledger[0], "phase": "concurrent", "start_ms": start, "end_ms": start+20, "seen_ms": start+25,
                           "request_id": f"client:00000000-0000-4000-8000-00000000009{index}"})
        metrics.update(apply_end_ms=4900, write_start_ms=700, write_end_ms=4500, concurrent_writes=3,
                       requests=len(ledger), usage_rows=len(ledger), dedup_rows=len(ledger),
                       actual_cost_e8=1750000*len(ledger), balance_delta_e8=1750000*len(ledger))
        if completed:
            next(row for row in ledger if row["phase"] == "prefix").update(start_ms=5200, end_ms=5220, seen_ms=5225)
            instance = "bg-" + "f" * 20 + "-blue"
            current = "297-abcdef123456-1899997555-76543210"
            lines = [manifest["release_id"], current, "a" * 64, str(completed), instance, old, candidate]
            drill["lifecycle"]["successor"] = {
                "previous_release_id": manifest["release_id"], "release_id": current, "instance": instance,
                "previous_gate_sha256": "a" * 64, "gate_sha256": "b" * 64, "interruptions": [75, 75],
                "expires_at": 1899997554, "created_at": 1899997555, "rejections": ["expired", "stale_boot", "unrelated", "digest"],
                "eligible_boot": boots[1], "resumed_boot": boots[1],
                "claim_sha256": hashlib.sha256(("\n".join(lines[:4]) + "\n").encode()).hexdigest(),
                "history_sha256": vm.digest(pending), "committed": pending, "final_history_sha256": vm.digest([]),
                "successor_sha256": hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest(),
                "accepted_sha256": hashlib.sha256((current + "\n" + "b" * 64 + "\n").encode()).hexdigest()}
    return manifest, evidence


def test_accepts_complete_binding_and_preserves_historical_modes():
    vm.verify_bluegreen_gate(*example())
    vm.verify_bluegreen_gate({"profile": "254", "deployment_mode": "blue-green"}, {})
    vm.verify_bluegreen_gate({"profile": "297", "deployment_mode": "downtime"}, {})
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate({"profile": "297", "deployment_mode": "downtime"}, example()[1])


@pytest.mark.parametrize("key", ["release_id", "commit_sha", "runner_sha256", "production_snapshot_sha256",
                                 "production_current_image_id", "catalog_sha256", "checksum_policy_sha256"])
def test_changed_identity_rejected(key):
    manifest, evidence = example()
    manifest[key] = "c" * 64
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)


@pytest.mark.parametrize("path,value", [
    ("candidate_image_id", "sha256:" + "a" * 64), ("candidate_image_id", "sha256:" + "f" * 64),
    ("bluegreen_drill.scenarios", ["billing"] * 17), ("bluegreen_drill.binding.schema", True),
    ("bluegreen_drill.images.postgres", "postgres:latest"), ("bluegreen_drill.measurements.ws_seconds", 1799),
    ("bluegreen_drill.measurements.sse_seconds", 1799), ("bluegreen_drill.measurements.dedup_rows", 13),
    ("bluegreen_drill.measurements.balance_delta_e8", 124), ("bluegreen_drill.measurements.actual_cost_e8", True),
    ("bluegreen_drill.measurements.http2_requests", 1), ("bluegreen_drill.measurements.concurrent_writes", 0),
    ("bluegreen_drill.measurements.activated_epoch", 1900000121), ("dual_instance_peak.samples", 1),
    ("dual_instance_peak.duration_seconds", 1799), ("dual_instance_peak.cpu_millicores", True),
    ("dual_instance_peak.samples", 2), ("dual_instance_peak.max_gap_ms", 10001),
    ("dual_instance_peak.started_ms", 1001), ("dual_instance_peak.container_ids.candidate", "f" * 64),
    ("dual_instance_peak.container_ids.postgres", "f" * 64), ("dual_instance_peak.container_ids.redis", "e" * 64),
    ("online_migration.completed_prefix", None), ("online_migration.completed_prefix", False),
    ("online_migration.completed_prefix", []),
    ("dual_instance_peak.image_ids.postgres", "sha256:" + "e" * 64),
    ("dual_instance_peak.image_ids.candidate", "sha256:" + "e" * 64),
    ("bluegreen_drill.measurements.concurrent_writes", 99), ("bluegreen_drill.measurements.expiry_updates", 2),
    ("bluegreen_drill.measurements.rollover_updates", 2), ("bluegreen_drill.measurements.rollover_epoch", 1900000019),
    ("bluegreen_drill.measurements.apply_end_ms", 570), ("bluegreen_drill.measurements.launch_epoch", 1),
    ("bluegreen_drill.measurements.http2_seconds", 1), ("bluegreen_drill.measurements.old_exit_epoch", 1900000021),
    ("bluegreen_drill.lifecycle.boot_after", "00000000-0000-4000-8000-000000000001"),
    ("bluegreen_drill.lifecycle.replay.unknown_pending", 0), ("bluegreen_drill.lifecycle.replay.replayed_rows", 2),
    ("bluegreen_drill.lifecycle.replay.request_id", "other"), ("bluegreen_drill.lifecycle.replay.job_sha256", ""),
    ("bluegreen_drill.lifecycle.promoted_stop.container_id", "c" * 64),
    ("bluegreen_drill.lifecycle.promoted_stop.stale_exit", 0),
    ("bluegreen_drill.lifecycle.promoted_stop.stale_generation", "a" * 64 + " sha256:" + "a" * 64 + " 2030-03-17T17:49:00Z"),
    ("bluegreen_drill.lifecycle.promoted_stop.stale_generation", "a" * 64 + " sha256:" + "b" * 64 + " 2030-03-17T17:48:00Z"),
    ("bluegreen_drill.lifecycle.promoted_stop.stale_generation", "a" * 64 + " sha256:" + "a" * 64 + " 2030-02-31T17:48:00Z"),
    ("bluegreen_drill.lifecycle.promoted_stop.exit", "a" * 64 + " 2030-03-17T17:49:00Z 2030-03-17T17:48:00Z exited 0"),
    ("bluegreen_drill.lifecycle.promoted_stop.exit", "a" * 64 + " 2030-03-17T17:00:01Z 2030-03-17T17:01:00Z exited 0"),
    ("bluegreen_drill.lifecycle.promoted_stop.intent", ""), ("bluegreen_drill.lifecycle.promoted_stop.interrupted_exit", 0),
    ("online_migration.rollback_read_write_verified", 1), ("migration_evidence.pending", [{}]),
    ("bluegreen_drill", None), ("dual_instance_peak", None), ("online_migration", {}),
])
def test_rejects_unproven_observations(path, value):
    manifest, evidence = example()
    *parents, key = path.split(".")
    current = evidence
    for parent in parents:
        current = current[parent]
    current[key] = value
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)


def test_asset_and_exact_migration_plan_and_mode_are_bound():
    manifest, evidence = example()
    manifest["release_asset_sha256"][vm.SCRIPTS + "maintenance/release/blue-green.sh"] = "7" * 64
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)
    step = {"filename": "999_fixture.sql", "checksum": "7" * 64}
    manifest, evidence = example([{**step, "raw_sha256": "8" * 64, "kind": "expand"}])
    vm.verify_bluegreen_gate(manifest, evidence)
    manifest["online_migration"]["steps"][0]["raw_sha256"] = "1" * 64
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)
    manifest["recovery_gate"]["mode"] = "fast"
    with pytest.raises(RuntimeError, match="recovery"):
        vm.binding(manifest, evidence)


@pytest.mark.parametrize("phase,field,value", [
    ("ws", "request_id", "client:00000000-0000-4000-8000-000000000091"),
    ("lock", "request_id", "client:00000000-0000-4000-8000-000000000000"),
    ("sse", "max_gap_ms", 35001), ("sse", "deltas", 1), ("http2", "start_ms", 3600),
    ("concurrent", "seen_ms", 901), ("old", "cost_e8", 100), ("after_h2", "start_ms", 3400),
    ("rollback", "phase", "candidate"), ("restarted", "start_ms", 2102000),
])
def test_rejects_ledger_inconsistencies(phase, field, value):
    manifest, evidence = example()
    next(record for record in evidence["bluegreen_drill"]["ledger"] if record["phase"] == phase)[field] = value
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)


def go_report(package, tests):
    records = [{"Package": package, "Test": name, "Action": "pass"} for name in tests]
    records.append({"Package": package, "Action": "pass"})
    return "\n".join(map(json.dumps, records))


@pytest.mark.parametrize("name,tests", [("repository", fixture.MIGRATION_TESTS), ("service", fixture.SERVICE_TESTS)])
def test_short_receipt_or_missing_linux_test_rejected(name, tests):
    package = "github.com/Wei-Shaw/sub2api/internal/" + name
    passing = go_report(package, tests)
    fixture.verify_suite(passing, package, tests)
    for report in ("", passing.rsplit("\n", 1)[0], go_report(package + "x", tests), go_report(package, tests[:-1]),
                   go_report(package, (*tests, tests[0])), go_report(package, (*tests[:-1], tests[-1] + "Other")),
                   *(passing + "\n" + json.dumps({"Action": action}) for action in ("skip", "fail", "build-fail"))):
        with pytest.raises(RuntimeError, match="Linux Go suite"):
            fixture.verify_suite(report, package, tests)


def test_online_checks_both_suites_offline_with_serial_builds(tmp_path, monkeypatch):
    lab = object.__new__(fixture.Lab)
    lab.root, lab.network, lab.password, lab.gate, lab.scenarios = tmp_path, "lab", "fake", {}, []
    ref = "docker.io/library/golang@sha256:" + "1" * 64
    lab.manifest = {"build_dependencies": {"roles": {"golang": {"pinned_ref": ref}}}}
    assert lab.go_build_cache() == tmp_path / "go-cache"
    monkeypatch.setattr(fixture, "Path", lambda path: tmp_path)
    calls = Mock(side_effect=[go_report("github.com/Wei-Shaw/sub2api/internal/" + name, tests) for name, tests in
                              (("repository", fixture.MIGRATION_TESTS), ("service", fixture.SERVICE_TESTS))])
    monkeypatch.setattr(fixture, "docker", calls)
    lab.test_online()
    first, second = calls.call_args_list
    assert first.args[-3:] == ("-run", "^TestOnlineMigrationPostgres$", "./internal/repository")
    assert second.args[-5:] == ("-tags", "unit", "-run", "^(TestReleaseLockTwoProcesses|TestReleaseBackground|"
                                "TestReleaseSettlement|TestReleaseMidnight)", "./internal/service")
    for call in (first, second):
        assert call.kwargs == {"timeout": 1800}
        assert call.args[:5] == ("run", "--rm", "--pull=never", "--network", "lab")
        assert {ref, f"{tmp_path}:/go/pkg/mod:ro", "GOMAXPROCS=1", "GOMEMLIMIT=1700MiB", "GOGC=50",
                "GOPROXY=off", "GOTOOLCHAIN=local", "CGO_ENABLED=0", "-mod=readonly", "-json", "-count=1",
                "-p=1", "-gcflags=github.com/Wei-Shaw/sub2api/...=-c=1"}.issubset(call.args)
    assert lab.scenarios == ["online_failure_recovery"]


def test_isolated_go_cache_scoped_to_frozen_inventory(tmp_path, monkeypatch):
    directory = tmp_path / ("bg-lab-" + "1" * 16)
    directory.mkdir()
    monkeypatch.setattr(fixture, "HERE", directory / "source/.agents/skills/sub2api-production-deploy/scripts/release")
    lab = object.__new__(fixture.Lab)
    lab.root = directory / "run-a/bg-a"
    lab.gate = {"isolated_only": True, "isolated_inventory_sha256": "a" * 64}
    original = Path.lstat
    def metadata(path):
        info = original(path)
        if path.name.startswith("go-cache-"):
            return Mock(st_mode=0o40700, st_uid=0, st_gid=0)
        return info
    monkeypatch.setattr(Path, "lstat", metadata)
    first = lab.go_build_cache()
    lab.root = directory / "run-b/bg-b"
    assert first == lab.go_build_cache() == directory / ("go-cache-" + "a" * 64)
    lab.gate["isolated_inventory_sha256"] = "b" * 64
    assert first != lab.go_build_cache()
    monkeypatch.setattr(Path, "lstat", lambda path: Mock(st_mode=0o40777, st_uid=0, st_gid=0))
    with pytest.raises(RuntimeError, match="isolated Go cache"):
        lab.go_build_cache()
    for mode, frozen in ((False, "a" * 64), (True, "../other")):
        lab.gate.update(isolated_only=mode, isolated_inventory_sha256=frozen)
        with pytest.raises(RuntimeError, match="cache scope"):
            lab.go_build_cache()


def test_pinned_dependencies_reject_tag_or_role_drift():
    roles = {name: {"manifest_digest": "sha256:" + "0" * 64,
                    "pinned_ref": "docker.io/" + repository + "@sha256:" + "0" * 64}
             for name, repository in isolated.DEPENDENCIES.items()}
    assert set(isolated.pinned({"roles": roles})) == set(roles)
    roles["node"]["pinned_ref"] = "docker.io/library/node:latest"
    with pytest.raises(RuntimeError):
        isolated.pinned({"roles": roles})


@pytest.mark.parametrize("scenario,prefix,pending", [("empty", 0, 0), ("expand", 0, 2), ("prefix", 1, 1), ("complete", 2, 0)])
def test_isolated_prefix_matches_only_the_real_snapshot(tmp_path, scenario, prefix, pending):
    manifest, evidence = example()
    assets = manifest["release_asset_sha256"]
    assets[vm.SCRIPTS + "release/bluegreen_isolated.py"] = "4" * 64
    frozen = {"assets": assets, "candidate": {isolated.OVERLAY: "5" * 64}, "overlay": "6" * 64, "dependencies": {}}
    migrations = tmp_path / "backend/migrations"
    migrations.mkdir(parents=True)
    if scenario != "empty":
        for name, data in isolated.EXPANSIONS.items():
            (migrations / name).write_bytes(data)
    gate = isolated.isolated_gate(tmp_path, frozen, evidence["production_current_image_id"],
                                  evidence["candidate_image_id"], scenario, frozen["candidate"])
    manifest, evidence = gate["manifest"], gate["evidence"]
    identity = vm.binding(manifest, evidence)
    assert len(identity["completed_prefix"]) == prefix
    assert len(evidence["migration_evidence"]["pending"]) == pending
    snapshot = gate["isolated_snapshot"]
    path = tmp_path / "production-snapshot.json"
    path.write_text(json.dumps({**snapshot, "plan": {}}))
    vm.verify_snapshot(path, manifest, identity)
    if prefix:
        snapshot["schema_migrations"].pop()
        path.write_text(json.dumps(snapshot))
        manifest["production_snapshot_sha256"] = evidence["production_snapshot_sha256"] = vm.digest(snapshot)
        with pytest.raises(RuntimeError, match="snapshot prefix"):
            vm.verify_snapshot(path, manifest, identity)
    if prefix and pending:
        evidence["migration_evidence"]["pending"] = identity["completed_prefix"]
        with pytest.raises(RuntimeError, match="pending suffix"):
            vm.binding(manifest, evidence)


def test_original_296_probe_precedes_bootstrap_and_does_not_route(tmp_path, monkeypatch):
    fake = Mock()
    fake.sql.return_value = "296 fixture history"
    fake.root = tmp_path
    fake.ready.side_effect = RuntimeError("explicit downtime bootstrap")
    fake.boot = {"bootstrap": "boot"}
    fake.apps = {}
    fake.empty_billing_proof.return_value = "e" * 64
    fake.redis.side_effect = ["1", "1", "1", "1", "OK", "1", "0"]
    control, transfer = Mock(), Mock()
    monkeypatch.setattr(isolated, "legacy_control", control)
    monkeypatch.setattr(isolated, "legacy_transfer", transfer)
    monkeypatch.setattr(isolated, "legacy_review", Mock(return_value=("e" * 64, {"billing_proof_sha256": "e" * 64})))
    monkeypatch.setattr(isolated, "Lab", Mock(return_value=fake))
    monkeypatch.setattr(isolated, "docker", Mock(side_effect=["healthy", "healthy", "ok", "0: 00000000:1F90 0 0A", "healthy"]))
    result = isolated.legacy_rejection(tmp_path, "compat", "a" * 64)
    assert result["paused_before_migration_and_route"]
    assert [call.args[0] for call in fake.helper.call_args_list] == ["bg_probe", "bg_slot_identity"]
    assert [call.args[0] for call in fake.stop.call_args_list] == ["blue", "bootstrap", "ordinary"]
    assert [call.args for call in fake.rejected_quota_handoff.call_args_list] == [("bootstrap", "e" * 64)] * 2
    assert [call.args[1] for call in control.call_args_list] == ["fence"]
    assert [call.args[1:] for call in transfer.call_args_list] == [
        ("ordinary-to-managed", "e" * 64), ("managed-to-ordinary", "e" * 64)]
    assert [call.args[2:] for call in fake.billing_handoff.call_args_list] == [
        ("managed-to-ordinary", "billing writers still active"),
        ("ordinary-to-managed", "billing writers still active")]
    assert result["ordinary_resumed"] and result["billing_proof_sha256"] == "e" * 64
    fake.online.assert_not_called()
    fake.route.assert_not_called()


@pytest.mark.skipif(not shutil.which("bash"), reason="requires Bash")
def test_isolated_claim_and_downtime_scripts_parse():
    for script in (fixture.PROBE, fixture.SLOT, fixture.CLAIM_ROOT, fixture.CLAIM, isolated.LEGACY):
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
    assert 'bg_release_expired "$successor_id" "$gate_digest"' in fixture.CLAIM
    assert 'bg_authorize_successor' not in fixture.CLAIM
    assert 'bg_action eligible' in fixture.PROBE


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="requires Bash and jq")
def test_legacy_review_checks_precheck_and_final_delta(tmp_path, monkeypatch):
    lab = object.__new__(fixture.Lab)
    lab.root, lab.release = tmp_path, "297-abcdef123456-1899997555-76543210"
    lab.network, lab.data = "bg-" + "b" * 20, tmp_path / "data"
    lab.containers, lab.apps = {"blue": ("a" * 64, isolated.ORIGINAL)}, {"bootstrap": "sha256:" + "b" * 64}
    lab.empty_billing_proof = Mock(return_value="e" * 64)
    state = tmp_path / "legacy"
    mocks = r'''
sync() { :; }
stat() { echo root:root:600:1; }
realpath() { echo /tmp; }
sleep() { (( SECONDS < 60 )) && command sleep 0.2; }
timeout() { shift 2; "$@"; }
fixture_docker() {
  case "$*" in
    'inspect -f {{.Id}} {{.Image}} '* ) echo "$(<old-container-id) $(<pre-image-id) before running" ;;
    'inspect -f {{.Id}} {{.State.StartedAt}} '*) echo "$(<old-container-id) before after exited 0" ;;
    'inspect -f {{.Image}} '*) cat pre-image-id ;;
    'inspect -f {{.HostConfig.RestartPolicy.Name}} '*) echo no ;;
    'inspect '*) echo '[{"Mounts":[{"Source":"/tmp","Destination":"/app/data","RW":true}]}]' ;;
    'exec '*) if [[ $2 == "$network-postgres" ]]; then echo 0; else echo id=1; fi ;;
    'update --restart=no '*|'ps '*) : ;;
    *) return 1 ;;
  esac
}
'''

    def control(shell, flags, options, execute, source, name, assets, directory, *params, timeout, expected):
        wrapper = mocks + source.replace("command docker", "fixture_docker")
        result = subprocess.run([shell, flags, options, execute, wrapper, name, assets.as_posix(), ".", *params],
                                cwd=directory, text=True, capture_output=True, timeout=75)
        assert result.returncode == expected, result.stderr

    monkeypatch.setattr(isolated, "command", control)
    isolated.legacy_control(lab, "fence")
    baseline = isolated.sha((state / "billing-precheck.json").read_bytes())
    assert (state / "billing-baseline").read_bytes() == (baseline + "\n").encode()
    assert not (state / "billing-request").exists()
    empty, review = isolated.legacy_review(lab)
    assert empty == "e" * 64 and lab.empty_billing_proof.call_count == 2
    assert review["billing_proof_sha256"] == isolated.sha((state / "billing-reconciliation").read_bytes())
    assert review["billing_precheck_sha256"] == baseline
    assert review["billing_ledger_sha256"] == isolated.sha((state / "billing-ledger").read_bytes())
    assert (state / "billing-window").is_file()
    isolated.legacy_control(lab, "review", expected=1)
    altered = tmp_path / "altered-audit"
    shutil.copyfile(state / "billing-ledger", altered / "billing-ledger")
    isolated.legacy_control(lab, "verify-audit")
    audit = json.loads((state / "billing-audit.json").read_bytes())
    for key, replacement in (("final_delta", None), ("final_delta", "unknown"), ("precheck_sha256", "9" * 64)):
        changed = dict(audit)
        if replacement is None:
            del changed[key]
        else:
            changed[key] = replacement
        raw = json.dumps(changed).encode()
        (altered / "billing-audit.json").write_bytes(raw)
        (altered / "billing-reconciliation").write_bytes((state / "billing-request").read_bytes() + (isolated.sha(raw) + "\n").encode())
        isolated.legacy_control(lab, "verify-audit", expected=1)
    for name in ("billing-audit.json", "billing-reconciliation"):
        shutil.copyfile(state / name, altered / name)
    (altered / "billing-history").write_bytes(b"changed\n")
    isolated.legacy_control(lab, "verify-audit", expected=1)


def test_partial_claim_requires_archive_and_identical_retry(tmp_path, monkeypatch):
    lab = object.__new__(fixture.Lab)
    lab.root, lab.network, lab.routed = tmp_path, "bg-" + "a" * 20, "blue"
    lab.release = "297-abcdef123456-1899997555-76543210"
    lab.containers = {"blue": ("a" * 64, "old"), "postgres": ("b" * 64, "pg")}
    lab.apps = {"blue": "old", "green": "new"}
    lab.generations = {"blue": "container old network start 0"}
    lab.generation = Mock(return_value=lab.generations["blue"])
    lab.helper = Mock()
    for path in ("input/gate.json", "input/gate.sig", "input/gate.pub", "pre-migrations.tsv", "proxy/nginx.conf"):
        target = tmp_path / path
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"isolated")
    old_sha = isolated.sha(b"isolated")
    successor, unrelated = lab.release[:-8] + "deadbeef", lab.release[:-8] + "12345678"
    raw = f"{lab.release}\n{successor}\n{old_sha}\n1\n".encode()
    for case in ("stale", "live"):
        (tmp_path / "claim-root/case" / case).mkdir(parents=True)
    actions = []

    def simulate(*args, expected, timeout):
        assert args[:4] == ("unshare", "--mount", "--propagation", "private")
        actions.append((args[-7], args[-1], expected))
        if args[-1] == "handoff":
            releases = tmp_path / "claim-root/opt/sub2api/releases"
            archive = releases / lab.release / ".expired"
            (releases / ".active-release").rename(archive)
            (archive / "successor").write_bytes(raw)
            (archive / "successor").chmod(0o444)

    monkeypatch.setattr(fixture, "command", simulate)
    assert lab.release_claim(successor, unrelated, old_sha, "1", "migration") == isolated.sha(raw)
    assert actions == [(successor, "stale", 73), (successor, "handoff", 75), (unrelated, "retry", 1), (successor, "retry", 0)]


@pytest.mark.parametrize("partial", [False, True])
def test_signer_rechecks_canonical_snapshot_without_executing_validator(tmp_path, partial):
    source = (SCRIPTS / "release/sign-gate.sh").read_text()
    script = source.split('python3 -ISB - "$gate" <<\'PY\'\n', 1)[1].split('\nPY\n', 1)[0]
    assert "exec(" not in script and "import release" not in script
    steps = [{"filename": f"99{number}_fixture.sql", "kind": "expand", "raw_sha256": "8"*64,
              "checksum": str(number)*64} for number in (1, 2)]
    manifest, evidence = example(steps, 1) if partial else example()
    snapshot = {"current_image_id": evidence["production_current_image_id"], "production_current_commit_sha": "0" * 40,
                "schema_migrations": evidence["online_migration"].get("completed_prefix", [])}
    manifest["production_snapshot_sha256"] = evidence["production_snapshot_sha256"] = vm.digest(snapshot)
    evidence["bluegreen_drill"]["binding"] = vm.binding(manifest, evidence)
    gate = tmp_path.resolve() / "output/gate.json"
    gate.parent.mkdir()
    def verify(expected):
        gate.write_text(json.dumps({"manifest": manifest, "evidence": evidence}))
        (tmp_path / "production-snapshot.json").write_text(json.dumps(snapshot))
        assert subprocess.run([sys.executable, "-ISB", "-", str(gate)], text=True, input=script).returncode == expected

    verify(0)
    vm.verify_bluegreen_gate(manifest, evidence)
    if partial:
        successor = evidence["bluegreen_drill"]["lifecycle"]["successor"]
        for key in ("accepted_sha256", "successor_sha256", "claim_sha256", "eligible_boot", "resumed_boot"):
            original, successor[key] = successor[key], "0" * 64
            verify(1)
            with pytest.raises(RuntimeError):
                vm.verify_bluegreen_gate(manifest, evidence)
            successor[key] = original
    snapshot["production_current_commit_sha"] = "1" * 40
    verify(1)


@pytest.mark.parametrize("epoch", [1800000030, 1800020000, 1800049999])
def test_midnight_isolated_to_zonefile(epoch):
    zone = ZoneInfo.from_file(io.BytesIO(fixture.fixture_zone(epoch)))
    assert datetime.fromtimestamp(epoch, zone).strftime("%H:%M:%S") == "00:00:00"
    assert datetime.fromtimestamp(epoch - 1, zone).strftime("%H:%M:%S") == "23:59:59"


def test_long_stream_checks_time_continuity_and_terminal_usage(monkeypatch):
    start = b'data: {"type":"response.created","response":{"id":"resp_0123456789abcdef0123456789abcdef"}}'
    delta = b'data: {"type":"response.output_text.delta","delta":"fixture","item_id":"msg_0123456789abcdef0123456789abcdef"}'
    other = delta.replace(b"msg_012345", b"msg_abcdef")
    finish = b'data: {"type":"response.completed","response":{"id":"resp_0123456789abcdef0123456789abcdef","model":"gpt-5.4","status":"completed","usage":{"input_tokens":1000,"output_tokens":1000,"total_tokens":2000}}}'
    lines = [start, *([delta] * 361), finish]
    ticks = [1000, *range(1000, 1801001, 5000), 1801000]
    def tagged(line, identity=b"0123456789abcdef0123456789abcdef"):
        return line[:-1] + b',"response_id":"resp_' + identity + b'"}'

    conflict = tagged(delta, b"f" * 32)
    for valid in (lines, [tagged(line) for line in lines]):
        monkeypatch.setattr(traffic, "clock_ms", Mock(side_effect=ticks))
        assert traffic.completed(traffic.events(valid), True)["end_ms"] == 1801000
    for invalid, times in ((lines, [tick // 2 for tick in ticks]), ([start, delta, finish], ticks),
                           ([start, start.replace(b"012345", b"abcdef"), *lines[1:]], ticks),
                           ([start, *([other] * 361), finish], ticks), ([*lines[:20], other, *lines[21:]], ticks),
                           ([start, *([conflict] * 361), finish], ticks), ([*lines[:20], conflict, *lines[21:]], ticks),
                           ([tagged(start, b"f" * 32), *lines[1:]], ticks), ([*lines[:-1], tagged(finish, b"f" * 32)], ticks),
                           ([*lines[:20], delta.replace(b"item_id", b"extra"), *lines[21:]], ticks),
                           (lines[:-1], ticks), (lines, [*ticks[:-1], 1900000])):
        monkeypatch.setattr(traffic, "clock_ms", Mock(side_effect=times))
        with pytest.raises(RuntimeError):
            traffic.completed(traffic.events(invalid), True)


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="Bash and jq required for the signer filter")
@pytest.mark.parametrize("partial", [False, True])
def test_observation_boundaries_in_all_three_verifiers(tmp_path, partial):
    source = (SCRIPTS / "release/sign-gate.sh").read_text()
    script = source.split('python3 -ISB - "$gate" <<\'PY\'\n', 1)[1].split('\nPY\n', 1)[0]
    expression = source.split("if (( gate_profile >= 297 )); then", 1)[1].split("jq -e '", 1)[1].split("' \"$gate\"", 1)[0]
    for helper in (vm.valid_vm_values, vm.valid_slot_window):
        assert inspect.getsource(helper) in script
    steps = [{"filename": f"99{number}_fixture.sql", "kind": "expand", "raw_sha256": "8"*64,
              "checksum": str(number)*64} for number in (1, 2)]
    manifest, evidence = example(steps, 1) if partial else example()
    snapshot = {"current_image_id": evidence["production_current_image_id"], "production_current_commit_sha": "0" * 40,
                "schema_migrations": evidence["online_migration"].get("completed_prefix", [])}
    manifest["production_snapshot_sha256"] = evidence["production_snapshot_sha256"] = vm.digest(snapshot)
    evidence["bluegreen_drill"]["binding"] = vm.binding(manifest, evidence)
    gate = tmp_path.resolve() / "output/gate.json"
    gate.parent.mkdir()
    (tmp_path / "production-snapshot.json").write_text(json.dumps(snapshot))
    checks = source[source.index("  if (( gate_profile >= 297 )); then"):source.index("\nfi\n{\n  required_query_6=")]
    assert "openssl" not in checks and "-sign " not in checks
    shell = tmp_path / "checks.sh"
    shell.write_bytes(('gate=$1 gate_profile=297 interpreter=$2\npython3() { "$interpreter" "$@"; }\n' + checks + '\n').encode())

    def check(label, proof, valid=False, raw=None):
        content = raw or json.dumps({"manifest": manifest, "evidence": proof})
        gate.write_bytes(content.encode())
        parsed = json.loads(gate.read_bytes())
        if valid:
            vm.verify_bluegreen_gate(parsed["manifest"], parsed["evidence"])
        else:
            with pytest.raises(RuntimeError):
                vm.verify_bluegreen_gate(parsed["manifest"], parsed["evidence"])
        commands = [([sys.executable, "-ISB", "-", str(gate)], script)]
        if raw is None:
            commands.append((["jq", "-e", expression, str(gate)], None))
        if raw is not None or label == "complete":
            commands.append((["bash", "-euo", "pipefail", shell.as_posix(), gate.as_posix(), Path(sys.executable).as_posix()], None))
        for args, data in commands:
            result = subprocess.run(args, input=data, text=True, capture_output=True)
            assert result.returncode == int(not valid) and not result.stderr, (label, args[0], result.stderr)

    check("complete", evidence, True)
    for stamp, valid in (("17:47:11.124999999", False), ("17:47:11.125000000", True),
                         ("17:48:01.999999999", True), ("17:48:02", False),
                         ("17:48:02.425", False), ("17:48:59", False)):
        proof = copy.deepcopy(evidence)
        stop = proof["bluegreen_drill"]["lifecycle"]["promoted_stop"]
        stop["stale_generation"] = stop["stale_generation"].replace("17:48:00.133451887", stamp)
        check(stamp, proof, valid)
    for field, value, valid in (("deltas", 2**53-1, True), ("deltas", 2**53, False),
                                ("memory_bytes", 2**53-1, True), ("memory_bytes", 2**53, False)):
        proof = copy.deepcopy(evidence)
        target = proof["dual_instance_peak"] if field == "memory_bytes" else next(
            row for row in proof["bluegreen_drill"]["ledger"] if row["phase"] == "ws")
        target[field] = value
        check((field, value), proof, valid)
    proof = copy.deepcopy(evidence)
    drill = proof["bluegreen_drill"]
    lifecycle = drill["lifecycle"]
    ws = next(row for row in drill["ledger"] if row["phase"] == "ws")
    for target, fields in ((ws, sorted(set(ws) - {"phase", "request_id"})), (lifecycle["promoted_stop"], ["stale_exit", "interrupted_exit"]),
                           (lifecycle["replay"], ["replayed_rows", "unknown_pending", "missing_exit", "damaged_exit"]),
                           (drill["binding"], ["schema"]), (proof["dual_instance_peak"], ["memory_bytes"]),
                           (drill["measurements"], ["activated_ms"])):
        for field in fields:
            original = target[field]
            target[field] = float(original)
            check(field, proof)
            target[field] = original
    for invalid in ("1", True, None):
        lifecycle["replay"]["replayed_rows"] = invalid
        check("replay count", proof)
    lifecycle["replay"]["replayed_rows"] = 1
    if partial:
        lifecycle["successor"]["interruptions"][0] = 75.0
        check("float interruption", proof)
    for literal in ("1e0", "1.0", "1.00000000000000001"):
        replacement = '"replayed_rows": ' + literal
        raw = json.dumps({"manifest": manifest, "evidence": evidence}).replace('"replayed_rows": 1', replacement)
        assert replacement in raw
        check("raw " + literal, evidence, raw=raw)
    for defect in ("late stop", "late ws", "late forward", "shared boot", "same digest", "lifecycle", "measurements",
                   "promoted_stop", "old_restarts", "replay", "clock drift", "binding", "ledger"):
        proof = copy.deepcopy(evidence)
        drill = proof["bluegreen_drill"]
        lifecycle = drill["lifecycle"]
        rows = {row["phase"]: row for row in drill["ledger"]}
        if defect == "late stop":
            stop = lifecycle["promoted_stop"]
            for key in ("stale_generation", "intent", "exit"):
                stop[key] = stop[key].replace("17:48:00.133451887", "18:47:03").replace("17:49:00", "18:47:04").replace("17:50:00", "18:47:05")
        elif defect == "late ws":
            rows["ws"]["seen_ms"] = 3000000000010
        elif defect == "late forward":
            rows["forward_active"].update(start_ms=3000000000000, end_ms=3000000000005, seen_ms=3000000000010)
        elif defect == "shared boot":
            lifecycle["boot_before"] = lifecycle["old_restarts"][0]["after"]
        elif defect == "same digest":
            lifecycle["replay"]["receipt_sha256"] = lifecycle["replay"]["job_sha256"]
        elif defect == "clock drift":
            drill["measurements"]["completed_ms"] += 3100
        elif defect == "ledger":
            rows["ws"]["extra"] = 1
        elif defect in drill:
            drill[defect]["extra"] = 1
        elif defect == "old_restarts":
            lifecycle[defect][0]["extra"] = 1
        else:
            lifecycle[defect]["extra"] = 1
        check(defect, proof)


def test_interrupted_or_failed_rehearsal_prevents_authorization():
    source = (SCRIPTS / "release/vm-validate.sh").read_text()
    drill = source.index('"$drill_python" -IB "$source_dir/$drill_relative"')
    authorization = source.index('> "$state_dir/gate-contract-authorization"')
    signing = source.index('/usr/local/libexec/sub2api-sign-gate "$output_dir/gate.json"')
    assert drill < authorization < signing
    assert "assert_old_image_protected" in source[drill:authorization]


def test_isolated_rehearsal_cannot_publish_a_gate(tmp_path, monkeypatch, capsys):
    manifest, evidence = example()
    for relative in vm.DRILL_ASSETS:
        manifest["release_asset_sha256"][vm.SCRIPTS + relative] = hashlib.sha256((SCRIPTS / relative).read_bytes()).hexdigest()
    observed = evidence.pop("bluegreen_drill")
    del observed["binding"]
    del evidence["online_migration"]
    peak = evidence.pop("dual_instance_peak")
    fake = Mock(return_value=(observed, peak))
    monkeypatch.setattr(fixture, "rehearse", fake)
    monkeypatch.setattr(vm.os, "geteuid", lambda: 0, raising=False)
    path = tmp_path.resolve() / "isolated-input.json"
    raw = json.dumps({"gate_version": 2, "profile_id": 297, "isolated_only": True,
                      "manifest": manifest, "evidence": evidence})
    path.write_text(raw)
    vm.run(path, isolated=True)
    result = json.loads(capsys.readouterr().out)
    assert result == {"isolated_only": True, "measurements": observed["measurements"]}
    assert path.read_text() == raw and list(tmp_path.iterdir()) == [path]
    assert not fake.call_args.args[0].exists()
    with pytest.raises(RuntimeError, match="output path"):
        vm.run(path)
    fake.assert_called_once()
    manifest["release_asset_sha256"][vm.SCRIPTS + "release/bluegreen_traffic.py"] = "a" * 64
    with pytest.raises(RuntimeError, match="source"):
        vm.exercise(tmp_path, {"gate_version": 2, "profile_id": 297, "manifest": manifest, "evidence": evidence,
                               "isolated_only": True})
    fake.assert_called_once()


def test_failed_fixture_cleans_up_without_following_stages(tmp_path, monkeypatch):
    order = []

    class InterruptedLab:
        def __init__(self, state, gate, stack):
            stack.callback(order.append, "cleaned")

        def prepare(self):
            order.append("prepare")

        def online(self):
            raise RuntimeError("interrupted")

        streams = midnight = transitions = billing = prepare

    monkeypatch.setattr(fixture, "Lab", InterruptedLab)
    with pytest.raises(RuntimeError, match="interrupted"):
        fixture.rehearse(tmp_path, {})
    assert order == ["prepare", "cleaned"]
    assert (tmp_path / "bluegreen-stage").read_text() == "online\n"


def test_fault_injection_rejects_unrelated_exit(monkeypatch):
    monkeypatch.setattr(fixture.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 1, "", "invalid config")))
    with pytest.raises(RuntimeError, match="failure category"):
        fixture.command("docker", "run", expected=1, error_marker="online migration lock:")


@pytest.mark.parametrize("count", [0, 1, 2])
def test_recovery_probe_uses_verified_snapshot_and_exact_suffix(tmp_path, count):
    steps = [{"filename": f"99{index}_fixture.sql", "raw_sha256": "1" * 64, "checksum": str(index) * 64,
              "kind": "expand"} for index in (1, 2)]
    manifest, evidence = example(steps, count)
    vm.verify_bluegreen_gate(manifest, evidence)
    snapshot = {"current_image_id": evidence["production_current_image_id"], "production_current_commit_sha": "a" * 40,
                "schema_migrations": evidence["online_migration"].get("completed_prefix", [])}
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot))
    manifest["production_snapshot_sha256"] = vm.digest(snapshot)
    plan = {**evidence["migration_evidence"], "conflicts": [], "unknown": [], "catalog_sha256": manifest["catalog_sha256"],
            "checksum_policy_sha256": manifest["checksum_policy_sha256"]}
    document = vm.recovery_probe(manifest, evidence["candidate_image_id"], path, plan)
    assert document["isolated_fixture"] == "restored-vm-probe"
    assert document["evidence"]["online_migration"] == evidence["online_migration"]
    for key, value in (("unknown", [{}]), ("conflicts", [{}]), ("catalog_sha256", "0" * 64),
                       ("existing_checksums_verified", False), ("pending", [] if count < 2 else steps)):
        with pytest.raises(RuntimeError):
            vm.recovery_probe(manifest, evidence["candidate_image_id"], path, {**plan, key: value})


@pytest.mark.parametrize("key,value", [("container_id", "b" * 64), ("phase", "armed"), ("before", ""),
                                       ("history_sha256", "e" * 64), ("pending", [{}])])
def test_old_restart_is_same_container_and_read_only(key, value):
    manifest, evidence = example()
    evidence["bluegreen_drill"]["lifecycle"]["old_restarts"][-1][key] = value
    with pytest.raises(RuntimeError, match="old restart"):
        vm.verify_bluegreen_gate(manifest, evidence)


def test_recovery_shell_selects_online_before_legacy_and_mounts_only_old():
    source = (SCRIPTS / "release/vm-validate.sh").read_text()
    apply = source.split("mark_v2_stage migration_apply\n", 1)[1].split("mark_v2_stage migration_plan_after", 1)[0]
    online, traditional = apply.split("\n  else\n")
    assert '--recovery-probe "$manifest" "$candidate_image_id"' in online
    assert online.index("bluegreen_old_protocol") < online.index("explicit downtime bootstrap") < online.index("--migration-online-json")
    assert "SUB2API_ROLLBACK_GATE=/run/sub2api-rollback/active/gate.json" in online
    assert "--migration-online-json" in online and "--migration-apply-plan-json" not in online
    assert "--migration-apply-plan-json" in traditional and "--migration-online-json" not in traditional
    assert 'old_probe_options=("${probe_options[@]}"' in online and "SUB2API_ROLLBACK_GATE=/input/gate.json" in online
    health = source.split("mark_v2_stage old_image_health", 1)[1].split("mark_v2_stage candidate_archive", 1)[0]
    assert '"${old_probe_options[@]}"' in health.split("old_probe_app_id=$(docker create", 1)[1].splitlines()[0]
    assert '"${candidate_probe_options[@]}"' in health.split("\n  probe_app_id=$(docker create", 1)[1].splitlines()[0]


def test_isolated_bundle_exact_check_inputs(tmp_path, monkeypatch, capsys):
    root = tmp_path.resolve() / "source"
    scripts = root / vm.SCRIPTS
    monkeypatch.setattr(isolated, "ROOT", root)
    monkeypatch.setattr(isolated, "SOURCES", (isolated.OVERLAY,))
    legacy = b"historical"
    monkeypatch.setattr(isolated, "OVERLAY_BLOB", hashlib.sha1(b"blob 10\0" + legacy).hexdigest())
    (root / ".tmp").mkdir(parents=True)
    (root / isolated.OVERLAY).parent.mkdir(parents=True)
    (root / isolated.OVERLAY).write_bytes(b"candidate")
    helper = "daily/release_transport.py"
    inputs = {"release.py", "postrelease_business.py", "release/postrelease_business.sql", "release/trust/vm-gate-ed25519.pub",
              "release/sub2api-version-watchdog.service", "release/sub2api-version-watchdog.timer", helper}
    assert set(isolated.CHECK_INPUTS) == inputs
    extras = {"other.py", "release/trust/other.pub", "release/other.sql", "release/trust/key.pem", "release/trust/other.py",
              "release/other.service", "release/other.timer", "release/sub2api-version-watchdog.env",
              "release/deploy.local.json", "release/.env", "release/blind.key",
              "daily/receive.py", "daily/backup.sh", "daily/release_transport.py.bak", "daily/debug.py"}
    required = inputs | set(vm.DRILL_ASSETS) | {"release/bluegreen_isolated.py", "release/migration_planner.py", "release/__init__.py"}
    required.update(case.split("::")[0] for case in (*isolated.LINUX_CASES, *isolated.POSTGRES_CASES))
    for name in required | extras:
        (scripts / name).parent.mkdir(parents=True, exist_ok=True)
        (scripts / name).write_bytes(name.encode())
    proof = tmp_path / "dependencies.json"
    proof.write_text(json.dumps({"roles": {role: {"manifest_digest": "sha256:" + "1" * 64,
        "pinned_ref": "docker.io/" + repo + "@sha256:" + "1" * 64} for role, repo in isolated.DEPENDENCIES.items()}}))
    (tmp_path / "legacy-aggregation.go").write_bytes(legacy)

    def git(command, **kwargs):
        action, *args = command[3:]
        if action == "ls-files":
            roots = args[args.index("--") + 1:]
            names = [isolated.OVERLAY, *(vm.SCRIPTS + name for name in required | extras if (scripts / name).is_file())]
            raw = b"".join(name.encode() + b"\0" for name in names if any(name == path or name.startswith(path.rstrip("/") + "/") for path in roots))
        elif action == "show":
            raw = b"release/trust/vm-gate-ed25519.pub" if args[0].startswith("HEAD:") else legacy
        else:
            raw = {"branch": b"main", "rev-parse": isolated.OVERLAY_BLOB.encode()}[action]
        return Mock(stdout=raw)

    monkeypatch.setattr(isolated.subprocess, "run", git)
    bundle = root / ".tmp/lab.tar"
    isolated.package(proof, bundle)
    summary = json.loads(capsys.readouterr().out)
    with tarfile.open(bundle) as archive:
        assert set(archive.getnames()) == {"source/" + vm.SCRIPTS + name for name in required} | {
            "source/" + isolated.OVERLAY, "dependencies.json", "legacy-aggregation.go"}
    for name in extras:
        (scripts / name).unlink()
    frozen = isolated.inventory(root)
    assert vm.digest(frozen) == summary["inventory_sha256"]
    assert frozen["assets"][vm.SCRIPTS + helper] == isolated.sha(helper.encode())
    (scripts / helper).write_bytes(b"changed")
    assert vm.digest(isolated.inventory(root)) != summary["inventory_sha256"]
    (scripts / helper).write_bytes(helper.encode())
    for name in inputs | {"tests/release/test_release_transport.py"}:
        (scripts / name).unlink()
        with pytest.raises(RuntimeError, match="incomplete script bundle"):
            isolated.package(proof, root / ".tmp" / f"missing-{Path(name).name}.tar")
        with pytest.raises(RuntimeError, match="incomplete script bundle"):
            isolated.inventory(root)
        (scripts / name).write_bytes(name.encode())
    for name in extras:
        (scripts / name).touch()
        with pytest.raises(RuntimeError, match="unexpected script input"):
            isolated.inventory(root)
        (scripts / name).unlink()
    (scripts / "release/trust/vm-gate-ed25519.pub").write_bytes(b"substitute")
    with pytest.raises(RuntimeError, match="uncommitted trust key"):
        isolated.package(proof, root / ".tmp/replaced.tar")


@pytest.mark.parametrize("code,classname,passed", [(0, "test_supervisor.SupervisorTest", True),
    (0, ".SupervisorTest", False), (1, "test_supervisor.SupervisorTest", False)])
def test_linux_checks_preserve_module_and_archive_failures(tmp_path, monkeypatch, capsys, code, classname, passed):
    root = tmp_path / "source"
    tests = root / vm.SCRIPTS / "tests/release"
    tests.mkdir(parents=True)
    (tests / "test_supervisor.py").write_text('assertRaisesRegex(RuntimeError, "unsafe state")')
    monkeypatch.setattr(isolated, "ROOT", root)
    monkeypatch.setattr(isolated, "LINUX_CASES", ("tests/release/test_supervisor.py::SupervisorTest::test_fixture",))
    monkeypatch.setattr(isolated, "inventory", lambda path: {})

    def run(command, **kwargs):
        assert command[command.index("--rootdir") + 1] == str(root)
        Path(command[command.index("--junitxml") + 1]).write_text(f'<testsuite><testcase classname="{classname}" name="test_fixture"/></testsuite>')
        return Mock(returncode=code)

    monkeypatch.setattr(isolated.subprocess, "run", run)
    if passed:
        isolated.linux_checks(vm.digest({}))
    else:
        with pytest.raises(RuntimeError, match="Linux regression"):
            isolated.linux_checks(vm.digest({}))
    report = json.loads((tmp_path / "linux-checks/results.json").read_bytes())
    assert report["exit"] == code and report["all_passed"] is passed
    assert ("linux_report_sha256=" in capsys.readouterr().out) is passed


def test_linux_exact_cases_and_no_skips(tmp_path):
    # Preserve the previously reviewed --case-list order and node IDs (LF).
    def list_digest(cases):
        return hashlib.sha256("".join(vm.SCRIPTS + case + "\n" for case in cases).encode()).hexdigest()

    assert len(set(isolated.LINUX_CASES)) == len(isolated.LINUX_CASES) == 42
    assert list_digest(isolated.LINUX_CASES[:-1]) == "e31e0b3cbce0b6a5a53b7fb95aabf4af79c88570ffc610cca8af679d4187a271"
    assert isolated.LINUX_CASES[-1] == (
        "tests/release/test_release_transport.py::test_linux_kernel_primitives_on_synthetic_files_only"
    )
    assert len(set(isolated.POSTGRES_CASES)) == len(isolated.POSTGRES_CASES) == 3
    assert list_digest(isolated.POSTGRES_CASES) == "740404a341c0210298b25adfd52cc6fbee3cbed84df513173701db04c92a184c"
    assert sum("ReleaseRetentionConcurrencyTest" in case for case in isolated.LINUX_CASES) == 6
    assert not set(isolated.LINUX_CASES).intersection(isolated.POSTGRES_CASES)
    names = [tuple(case.replace(".py::", "::").replace("/", ".").replace("::", ".").rsplit(".", 1))
             for case in isolated.LINUX_CASES]
    path = tmp_path / "result.xml"
    module, name = names[-1]
    for tests, child, ok in ((names, "", True), (names[:3], "", False), (names + names, "", False),
                             (names[:-1], "", False),
                             (names + [("other_module", "extra")], "", False), (names + [names[-1]], "", False),
                             (names[:-1] + [names[0]], "", False), (names[:-1] + [("other_module", name)], "", False),
                             (names[:-1] + [(module, name + "_other")], "", False),
                             (names, "<skipped/>", False), (names, "<failure/>", False), (names, "<error/>", False),
                             ([("other_module", names[0][1]), *names[1:]], "", False)):
        rows = "".join(f'<testcase classname="{m}" name="{n}">{child if (m, n) == names[-1] else ""}</testcase>'
                       for m, n in tests)
        path.write_text("<testsuite>" + rows + "</testsuite>")
        assert isolated.linux_passed(path) == ok, (tests[-1], child, len(tests))


@pytest.mark.skipif(not shutil.which("jq"), reason="jq required for the signer filter")
def test_signer_filter_without_keys_or_signing():
    source = (SCRIPTS / "release/sign-gate.sh").read_text()
    expression = source.split("if (( gate_profile >= 297 )); then", 1)[1].split("jq -e '", 1)[1].split("' \"$gate\"", 1)[0]
    manifest, evidence = example()

    def allowed(**extra):
        result = subprocess.run(["jq", "-e", expression], text=True, capture_output=True,
                                input=json.dumps({"manifest": manifest, "evidence": evidence, **extra}))
        assert result.returncode in (0, 1), result.stderr
        return result.returncode == 0

    assert allowed()
    rows = evidence["bluegreen_drill"]["ledger"]
    replay = evidence["bluegreen_drill"]["lifecycle"]["replay"]
    for key in ("missing_exit", "damaged_exit", "unknown_pending", "replayed_rows"):
        replay[key] = 0
        assert not allowed()
        with pytest.raises(RuntimeError):
            vm.verify_bluegreen_gate(manifest, evidence)
        replay[key] = 1
    rows[0]["cost_e8"] -= 1
    rows[1]["cost_e8"] += 1
    assert not allowed()
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)
    rows[0]["cost_e8"] += 1
    rows[1]["cost_e8"] -= 1
    websocket = next(row for row in rows if row["phase"] == "ws")
    websocket["extra"] = True
    assert not allowed()
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)
    del websocket["extra"]
    steps = [{"filename": f"99{number}_fixture.sql", "kind": "expand", "raw_sha256": "8"*64,
              "checksum": str(number)*64} for number in (1, 2)]
    manifest, evidence = example(steps, 1)
    assert allowed()
    vm.verify_bluegreen_gate(manifest, evidence)
    successor = evidence["bluegreen_drill"]["lifecycle"]["successor"]
    for key, value in (("release_id", manifest["release_id"]), ("interruptions", [75]), ("rejections", []),
                       ("committed", []), ("created_at", 1899997300), ("history_sha256", successor["final_history_sha256"]),
                       ("eligible_boot", "other"), ("resumed_boot", "other"), ("claim_sha256", "bad"),
                       ("gate_sha256", successor["previous_gate_sha256"])):
        previous, successor[key] = successor[key], value
        assert not allowed()
        with pytest.raises(RuntimeError):
            vm.verify_bluegreen_gate(manifest, evidence)
        successor[key] = previous
    evidence["bluegreen_drill"]["measurements"]["write_end_ms"] = 4000
    assert not allowed()
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)
    manifest, evidence = example()
    stop = evidence["bluegreen_drill"]["lifecycle"]["promoted_stop"]
    original = dict(stop)
    stop.update(stale_generation=stop["stale_generation"].replace("17:48:00", "17:47:03"),
                intent=stop["intent"].replace("17:49:00", "17:47:04"),
                exit=stop["exit"].replace("17:49:00", "17:47:04").replace("17:50:00", "17:47:05"))
    assert not allowed()
    with pytest.raises(RuntimeError):
        vm.verify_bluegreen_gate(manifest, evidence)
    stop.update(original)
    for field, value in (
        ("stale_exit", 0), ("interrupted_exit", 0), ("stale_generation", stop["intent"]),
        ("stale_generation", stop["stale_generation"].replace(stop["container_id"], "c" * 64, 1)),
        ("intent", stop["intent"].replace(manifest["production_current_image_id"], evidence["candidate_image_id"])),
        ("exit", stop["exit"].replace("17:49:00Z", "17:49:01Z")), ("exit", stop["exit"][:-1] + "1"),
        ("stale_generation", False), ("intent", None), ("exit", []),
    ):
        previous, stop[field] = stop[field], value
        assert not allowed()
        stop[field] = previous
    assert allowed()
    for marker in ("isolated_only", "isolated_fixture", "isolated_snapshot"):
        assert not allowed(**{marker: False})
    for role in ("candidate", "postgres", "redis"):
        containers = evidence["dual_instance_peak"]["container_ids"]
        previous, containers[role] = containers[role], "f" * 64
        assert not allowed()
        containers[role] = previous
    for invalid in (None, False, [], {}, 0):
        evidence["online_migration"]["completed_prefix"] = invalid
        assert not allowed()
    step = {"filename": "999_fixture.sql", "checksum": "7" * 64}
    manifest, evidence = example([{**step, "kind": "expand", "raw_sha256": "8" * 64}], 1)
    assert allowed()
    vm.verify_bluegreen_gate(manifest, evidence)
    del evidence["online_migration"]["completed_prefix"]
    assert not allowed()
    manifest, evidence = example()
    for key, value in (("samples", 2), ("max_gap_ms", 10001), ("started_ms", 1001), ("data_inodes", 0)):
        peak = evidence["dual_instance_peak"]
        previous, peak[key] = peak[key], value
        assert not allowed()
        peak[key] = previous
    for key, value in (("concurrent_writes", 99), ("requests", 8), ("midnight_epoch", 1), ("activated_epoch", 2),
                       ("expiry_updates", 2), ("switch_ms", 1999), ("http2_seconds", 1)):
        measurements = evidence["bluegreen_drill"]["measurements"]
        previous, measurements[key] = measurements[key], value
        assert not allowed()
        measurements[key] = previous
    evidence["bluegreen_drill"]["scenarios"][0] = "unrelated"
    assert not allowed()
    evidence["bluegreen_drill"]["scenarios"] = list(vm.SCENARIOS)
    evidence["bluegreen_drill"]["measurements"]["sse_seconds"] = 30
    assert not allowed()
    manifest["deployment_mode"] = "downtime"
    assert not allowed()
    del manifest["online_migration"]
    evidence.clear()
    assert allowed()


@pytest.mark.skipif(not shutil.which("bash"), reason="requires Bash")
def test_vm_nginx_worker_probe_requires_complete_docker_top(tmp_path):
    stub = r'''
timeout() {
  [[ $1 == 5 && $2 == docker ]] || return 1
  case "$3" in
    inspect) echo "$inspect_status"; return "$inspect_rc" ;;
    top) [[ "$*" == '5 docker top test-nginx -eo pid,args' ]] || return 1
         printf '%s' "$rows"; return "$top_rc" ;;
    *) return 1 ;;
  esac
}
'''
    script = fixture.PROBE.replace("shift 4", stub + "\nshift 4")
    table = "  PID     COMMAND\n  10    nginx: master process nginx -g daemon off;\n  11 nginx: worker process\n"

    def probe(rows, status="running 10", inspect_rc=0, top_rc=0, action="nginx_draining_worker_count"):
        return subprocess.run(["bash", "-euo", "pipefail", "-c", script, "probe", fixture.RELEASE.as_posix(),
                               ".", "release", "test-nginx", action], cwd=tmp_path,
                              env=dict(os.environ, rows=rows, inspect_status=status,
                                       inspect_rc=str(inspect_rc), top_rc=str(top_rc)),
                              capture_output=True, text=True, timeout=10)

    multiple = table + "12 nginx: worker process\n" + "".join(
        f"{pid} nginx: worker process is shutting down\n" for pid in (13, 14))
    workers = probe(multiple, action="vm_nginx_workers")
    assert workers.returncode == 0 and workers.stdout.strip() == "10 2 11 12"
    for rows, status, expected in [(table, "running 10", "0"), ("", "exited 0", "0"),
                                   (table + "12\tnginx: worker process is shutting down  \n", "running 10", "1")]:
        result = probe(rows, status)
        assert result.returncode == 0 and result.stdout.strip() == expected, result.stderr
    for rows in ("", "PID COMMAND\n", table.replace("COMMAND", "ARGS"), table.replace("PID", "PID USER"),
                 table.replace("10 ", "bad "), table.replace("11 ", "10 "), table + "12\n",
                 table + "13 nginx: master process nginx\n", table + "12 nginx: worker process is shutting\n"):
        assert probe(rows).returncode != 0
    assert probe(table, top_rc=1).returncode != 0
    assert probe(table, "exited 0", inspect_rc=1).returncode != 0
    assert probe(table, "unknown").returncode != 0


def test_route_waits_for_retiring_workers_and_stable_instance(tmp_path, monkeypatch):
    lab = object.__new__(fixture.Lab)
    lab.root, lab.network, lab.generations = tmp_path, "test", {}
    lab.address = Mock(return_value="172.18.0.2")
    lab.generation = Mock(return_value="same")
    lab.helper = Mock(side_effect=["10 0 11", "10 0 11 12", "10 1", *(["10 1 12"] * 4)])
    docker = Mock()
    health = Mock(side_effect=[Mock(returncode=0, stdout="HTTP/1.1 200 OK\r\nX-Sub2API-Instance: test-" + role + "\r\n")
                               for role in ("green", "blue", "green", "green")])
    monkeypatch.setattr(fixture, "docker", docker)
    monkeypatch.setattr(fixture.subprocess, "run", health)
    monkeypatch.setattr(fixture.time, "sleep", lambda seconds: None)
    lab.route("green")
    assert lab.routed == "green" and health.call_count == 4 and lab.helper.call_count == 7
    assert docker.call_count == 2 and all(call.args[0][-1].endswith("/health") for call in health.call_args_list)
    assert docker.call_args.args == ("kill", "--signal=HUP", "test-nginx")
    lab.helper.side_effect = ["10 0 12", "10 0 13", "10 0 13", "10 0 13", "10 0 13"]
    ok = "HTTP/1.1 200 OK\r\nX-Sub2API-Instance: test-blue\r\n"
    health.side_effect = [Mock(returncode=0, stdout=headers) for headers in
                          (ok + "X-Sub2API-Instance: test-blue\r\n", ok.replace("200", "302"), ok, ok)]
    lab.route("blue")
    assert lab.routed == "blue" and health.call_count == 8
    lab.helper.side_effect = ["10 0 13", "99 0 14"]
    with pytest.raises(RuntimeError, match="master"):
        lab.route("green")
    assert lab.routed == "blue"


@pytest.mark.parametrize("target,previous", [("green", "blue"), ("blue", "green")])
@pytest.mark.parametrize("second,verified,restarted", [(29.9, 29.99, False), (30, 30, False), (31, 31, False),
                                                       (29.9, 30, False), (29.9, 29.99, True)])
def test_route_deadline_and_generation(tmp_path, monkeypatch, target, previous, second, verified, restarted):
    lab = object.__new__(fixture.Lab)
    lab.root, lab.network, lab.routed = tmp_path, "test", previous
    lab.generations = {"nginx": "original"}
    lab.address = Mock(return_value="172.18.0.2")
    lab.helper = Mock(side_effect=["10 0 11", "10 1 12", "10 1 12"])
    clock = Mock(now=0)
    clock.monotonic.side_effect = lambda: clock.now
    clock.sleep.side_effect = lambda delay: setattr(clock, "now", clock.now + delay)
    starts = []

    def health(*args, **kwargs):
        starts.append(clock.now)
        clock.now = 28 if len(starts) == 1 else second
        return Mock(returncode=0, stdout=f"HTTP/1.1 200 OK\r\nX-Sub2API-Instance: test-{target}\r\n")

    def generation(role):
        if not starts:
            return "verified"
        clock.now = verified
        return "restarted" if restarted else "verified"

    lab.generation = Mock(side_effect=generation)
    monkeypatch.setattr(fixture, "time", clock)
    monkeypatch.setattr(fixture, "docker", Mock())
    monkeypatch.setattr(fixture.subprocess, "run", health)
    if verified < 30 and not restarted:
        lab.route(target)
        assert lab.routed == target and lab.generations == {"nginx": "verified"}
    else:
        with pytest.raises(RuntimeError, match="generation changed" if restarted else "timeout"):
            lab.route(target)
        assert lab.routed == previous and lab.generations == {"nginx": "original"}
    assert lab.generation.call_count == (1 if second >= 30 else 2)
    assert starts == [0, 29]


@pytest.mark.parametrize("host", ["127.0.0.1", "172.18.0.2"])
def test_vm_websocket_uses_only_direct_fixture_socket(host, monkeypatch):
    connection = MagicMock()
    direct = Mock(return_value=connection)
    client = Mock()
    client.getstatus.return_value = 101
    client.getheaders.return_value = {"x-sub2api-instance": "green"}
    ws = Mock()
    ws.create_connection.return_value = client
    monkeypatch.setitem(sys.modules, "websocket", ws)
    monkeypatch.setattr("socket.create_connection", direct)
    monkeypatch.setattr(traffic, "completed", lambda messages, long_stream: {"ok": long_stream})
    for key in ("HTTP_PROXY", "https_proxy", "ALL_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "http://proxy.invalid:9999")
    environment = os.environ.copy()
    fixture_client = traffic.Traffic(host, "synthetic")
    assert fixture_client.websocket("green") == {"ok": True}
    direct.assert_called_once_with((host, 8080), timeout=35)
    assert ws.create_connection.call_args.kwargs["socket"] is connection.__enter__.return_value
    assert ws.create_connection.call_args.kwargs["redirect_limit"] == 0
    assert os.environ == environment
    client.close.assert_called_once_with(timeout=3)
    client.send.assert_called_once()
    client.getheaders.return_value = {"x-sub2api-instance": "old"}
    with pytest.raises(RuntimeError, match="WebSocket route"):
        fixture_client.websocket("green")
    client.send.assert_called_once()
    ws.create_connection.side_effect = OSError("handshake")
    with pytest.raises(OSError, match="handshake"):
        fixture_client.websocket("green")
    assert connection.__exit__.call_count == 3
    for external in ("8.8.8.8", "0.0.0.0", "169.254.0.1", "example.invalid"):
        with pytest.raises(ValueError):
            traffic.Traffic(external, "synthetic").websocket("green")
    assert direct.call_count == 3


@pytest.mark.skipif(not shutil.which("jq") or not shutil.which("bash"), reason="requires Bash and jq")
def test_real_vm_drain_receiving_identity_and_resume(tmp_path):
    network = "bg-" + "a" * 20
    name, receiver = network + "-blue", network + "-green"
    (tmp_path / ".sub2api-active-instance").write_text(name)
    stub = r'''
if [[ ${OS:-} == Windows_NT ]]; then jq() { command jq -b "$@"; }; fi
stat() { [[ $2 == '%u:%a' ]] && echo 0:600 || command stat "$@"; }
sync() { :; }
sleep() { if [[ $fault == blocked ]]; then command sleep 30; else :; fi; }
timeout() { shift; "$@"; }
docker() {
  case "$3" in
    *StartedAt*) if [[ $4 == *-green && $fault == changed ]]; then echo replacement; else echo "$4-generation"; fi ;;
    *NetworkMode*) echo bridge ;;
    *Health*) echo healthy ;;
    *ExitCode*) echo 'exited 0 0' ;;
    *) return 1 ;;
  esac
}
bg_data_dir() { pwd; }
bg_settlement_receipt() { :; }
application_connection_count() { if [[ $fault == blocked ]]; then echo 1; else echo 0; fi; }
nginx_draining_worker_count() { echo 0; }
curl() {
  while [[ $1 != -D ]]; do shift; done
  printf 'X-Sub2API-Instance: %s\r\nX-Sub2API-Background-Ready: false\r\n' "$route" > "$2"
  echo 200
}
bg_internal() {
  local boot=old ready=false active=true draining=true instance=$source_instance
  if [[ $1 == *-green ]]; then
    instance=$1 boot=new ready=true active=false draining=false
    if [[ $fault == reboot ]]; then boot=wrong; fi
    if [[ $fault == background ]]; then active=true; fi
  fi
  local managed=true
  if [[ $fault == ordinary && $1 == *-green ]]; then managed=false; fi
  printf '{"schema":1,"billing_managed":%s,"instance_id":"%s","boot_id":"%s","ready":%s,"draining":%s,"background_ready":%s,"background_failed":false,"inflight_http":0,"inflight_ws":0,"inflight_sse":0,"pending_settlements":0,"pending_cache_writes":0,"pending_reservations":0,"pending_durable":0,"pending_usage_tasks":0,"settlement_verified":true,"settlement_receipt_sha256":"%064d","requests_total":0,"errors_5xx_total":0,"rolling_requests_600s":0,"rolling_errors_5xx_600s":0,"uptime_seconds":30}\n' "$managed" "$instance" "$boot" "$ready" "$draining" "$active" 1
}
'''
    (tmp_path / "probe").write_bytes(fixture.PROBE.replace("shift 4", stub + "\nshift 4").encode())
    proxy = network + "-nginx"

    def run(fault, expected, state, offline=False):
        directory = tmp_path / state
        directory.mkdir(exist_ok=True)
        source = network + "-candidate-release" if offline else name
        instance = "release-candidate" if offline else source
        (tmp_path / ".sub2api-active-instance").write_text(instance)
        args = ["bash", "-euo", "pipefail", "probe", fixture.RELEASE.as_posix(), state, "release", proxy, "vm_drain",
                source, instance, "old", source + "-generation", proxy + "-generation"]
        args.extend(["offline"] if offline else [receiver, receiver, "new", receiver+"-generation", "http://fixture"])
        result = subprocess.run(["bash", "-c", 'timeout 3s "$@"', "run", *args] if fault == "blocked" else args,
                                cwd=tmp_path, env=dict(os.environ, fault=fault, route=name if fault == "route" else receiver),
                                text=True, capture_output=True, timeout=35)
        assert result.returncode == expected and "unbound variable" not in result.stderr, result.stderr
        assert (directory / f"bg-drained-{instance}").exists() == (expected == 0)
        if not expected:
            assert "drain_zero_samples=3" in result.stdout
            for index in range(1, 4):
                receipt = (directory / f"bg-settlements-{instance}-{index}").read_text().splitlines()
                assert len(receipt) == 3 and receipt[:2] == ["release", "old"]
                assert json.loads(receipt[2])["instance_id"] == instance

    run("blocked", 124, "one")
    intent = tmp_path / "one" / f"bg-drain-{name}-intent"
    before = intent.read_bytes()
    assert len(before.splitlines()) == 3 and before.splitlines()[2].isdigit()
    run("ok", 0, "one")
    assert intent.read_bytes() == before
    run("ok", 0, "two", offline=True)
    for fault in ("changed", "reboot", "background", "route", "ordinary"):
        run(fault, 1, fault)


def test_drain_round_rejects_boot_replacement_before_retry(tmp_path):
    lab = object.__new__(fixture.Lab)
    lab.root, lab.network, lab.release, lab.routed = tmp_path, "fixture", "release", "green"
    lab.boot = {"blue": "old", "green": "new"}
    lab.generations = {role: role + "-generation" for role in ("blue", "green", "nginx")}
    lab.address = Mock(return_value="proxy")
    lab.helper = Mock(side_effect=RuntimeError("disconnected"))
    with pytest.raises(RuntimeError, match="disconnected"):
        lab.drain("blue", "green", "streams")
    lab.boot["blue"] = "replaced"
    with pytest.raises(RuntimeError, match="drain round binding"):
        lab.drain("blue", "green", "streams")
    with pytest.raises(RuntimeError, match="disconnected"):
        lab.drain("blue", "green", "midnight")
    assert lab.helper.call_count == 2


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="Bash and jq required")
def test_expired_prefix_uses_controller_query_on_isolated_database(tmp_path):
    steps = [{"filename": f"99{number}_fixture.sql", "checksum": str(number) * 64} for number in (1, 2)]
    manifest, evidence = example([{**step, "raw_sha256": "8"*64, "kind": "expand"} for step in steps])
    (tmp_path / "gate.json").write_bytes(json.dumps({"manifest": manifest, "evidence": evidence}).encode())
    (tmp_path / "pre-migrations.tsv").write_bytes(b"base|00\n")
    stub = r'''
vm_postgres() {
  [[ $1 == exec && $2 == "$fixture_id" && $9 == -U && ${10} == postgres && ${11} == -d &&
     ${12} == sub2api_bluegreen_test && ${13} == -c && ${14} == *' FROM schema_migrations' ]] || return 1
  printf '%s\n' "$history"
}
'''
    script = fixture.PROBE.replace('command timeout 20 docker exec', 'vm_postgres exec')
    assert 'vm_postgres exec' in script
    (tmp_path / "probe").write_bytes(script.replace("shift 4", stub + "\nshift 4").encode())
    base = [{"filename": "base", "checksum": "00"}]
    identifier = "a" * 64
    for history, expected in ((base + steps[:1], "1"), (base + steps, "2"), (base, ""), (base + steps[1:], ""), (steps, "")):
        result = subprocess.run(["bash", "-euo", "pipefail", "probe", fixture.RELEASE.as_posix(), ".", "release",
                                 "proxy", "vm_expired_prefix", ".", identifier], cwd=tmp_path, text=True,
                                env=dict(os.environ, fixture_id=identifier, history=json.dumps(history)), capture_output=True)
        assert (result.returncode == 0) == bool(expected) and result.stdout.strip() == expected, result.stderr


@pytest.mark.parametrize("direction", ["ordinary-to-managed", "managed-to-ordinary"])
def test_billing_handoff_checks_both_modes_and_exact_receipt(tmp_path, direction):
    lab = object.__new__(fixture.Lab)
    lab.data = tmp_path
    lab.network = "bg-fixture"
    proof = "a" * 64
    expected = direction + ":" + proof
    marker = tmp_path / ".sub2api-billing-mode"
    candidate = tmp_path / ".sub2api-billing-candidate"
    binding = (proof + ":bg-fixture-candidate").encode()
    candidate.write_bytes(binding)
    marker.write_bytes(expected.encode())
    receipt = {"schema": 1, "direction": direction, "reconciliation_sha256": proof, "pending_quota": 0, "cache_cleared": True}
    lab.cli = Mock(return_value=json.dumps(receipt))
    lab.redis = Mock(return_value=expected)
    lab.billing_handoff("candidate", proof, direction)
    lab.cli.assert_called_once_with("candidate", "-billing-handoff-json=" + direction,
        options=["-e", "DATA_DIR=/app/data", "-e", "SUB2API_BILLING_RECONCILIATION_SHA256=" + proof,
                 "-e", "SUB2API_BILLING_CANDIDATE_INSTANCE=bg-fixture-candidate"], expected=0, error_marker=None)
    other = "managed-to-ordinary" if direction == "ordinary-to-managed" else "ordinary-to-managed"
    for change in ({"pending_quota": 1}, {"schema": True}, {"cache_cleared": 1}, {"direction": other}):
        lab.cli.return_value = json.dumps({**receipt, **change})
        with pytest.raises(RuntimeError, match="handoff proof"):
            lab.billing_handoff("candidate", proof, direction)
    lab.cli.return_value = json.dumps(receipt)
    lab.redis.return_value = "other"
    with pytest.raises(RuntimeError, match="handoff proof"):
        lab.billing_handoff("candidate", proof, direction)
    lab.redis.return_value = expected
    for invalid in (binding + b"\n", binding + b"-other", b"0" * 64 + binding[64:]):
        candidate.write_bytes(invalid)
        with pytest.raises(RuntimeError, match="handoff proof"):
            lab.billing_handoff("candidate", proof, direction)
    candidate.write_bytes(binding)
    marker.write_bytes(expected.encode() + b"\n")
    with pytest.raises(RuntimeError, match="handoff proof"):
        lab.billing_handoff("candidate", proof, direction)


def test_quota_failure_uses_fresh_volume_and_verifies_blocker(tmp_path, monkeypatch):
    lab = object.__new__(fixture.Lab)
    lab.root, lab.data, lab.network = tmp_path, tmp_path / "data", "bg-fixture"
    lab.release = "297-abcdef123456-1899997555-76543210"
    lab.data.mkdir()
    (lab.data / "config.yaml").write_bytes(b"{}")
    (lab.data / ".installed").touch()
    lab.apps = {"bootstrap": "candidate"}
    lab.redis = Mock(return_value="")
    proof = "a" * 64
    volumes = set()

    def rejected(*args, **kwargs):
        volume = Path(args[args.index("-v") + 1].removesuffix(":/app/data"))
        assert volume != lab.data and volume not in volumes
        volumes.add(volume)
        assert (volume / "config.yaml").read_bytes() == b"{}" and (volume / ".installed").is_file()
        assert "SUB2API_BILLING_CANDIDATE_INSTANCE=" + lab.release + "-active" in args
        assert kwargs["expected"] == 1 and kwargs["error_marker"] == "quota claims require reconciliation"
        marker = volume / ".sub2api-settlements/.legacy-quota"
        marker.parent.mkdir()
        marker.write_bytes(proof.encode() if len(volumes) <= 2 else b"other")

    monkeypatch.setattr(fixture, "docker", rejected)
    with fixture.ExitStack() as lab.stack:
        lab.rejected_quota_handoff("bootstrap", proof)
        lab.rejected_quota_handoff("bootstrap", proof)
        with pytest.raises(RuntimeError, match="legacy quota barrier"):
            lab.rejected_quota_handoff("bootstrap", proof)
        assert not (lab.data / ".sub2api-settlements").exists()


def test_reissue_only_accepts_bound_predecessor(tmp_path, monkeypatch):
    manifest, evidence = example()
    previous = manifest["release_id"]
    current = "297-abcdef123456-1899997000-deadbeef"
    manifest["online_migration"]["steps"] = [{"filename": "990_test.sql"}]
    proof = {**evidence, "candidate_archive_sha256": "9"*64}
    prior = {**manifest, "expires_at": 1700000000}
    manifest["release_id"] = current
    run = tmp_path / current
    run.mkdir()
    assert vm_validate.reissue_candidate(run, manifest) is None
    bundle = tmp_path / previous / "gate"
    bundle.mkdir(parents=True)
    signed = json.dumps({"manifest": prior, "evidence": proof}).encode()
    (bundle / "gate.json").write_bytes(signed)
    (bundle / "gate.sig").touch()
    (bundle / "candidate.tar.gz").touch()
    receipt = {"schema": 1, "previous_release_id": previous, "release_id": current,
               "gate_sha256": hashlib.sha256(signed).hexdigest(), "candidate_image_id": evidence["candidate_image_id"]}
    verify = Mock(return_value=json.loads(signed))
    monkeypatch.setattr(vm_validate, "verify_gate", verify)
    for change in ({}, {"schema": True}, {"previous_release_id": "../" + previous}, {"release_id": previous},
                   {"gate_sha256": "f"*64}, {"candidate_image_id": "sha256:" + "e"*64}):
        raw = vm_validate.canonical_json({**receipt, **change}) + b"\n"
        (run / "reissue.json").write_bytes(raw)
        (bundle.parent / "successor.json").write_bytes(raw)
        if change:
            with pytest.raises(RuntimeError):
                vm_validate.reissue_candidate(run, manifest)
        else:
            assert vm_validate.reissue_candidate(run, manifest) == (bundle / "candidate.tar.gz", proof["candidate_image_id"], "9"*64)
            verify.assert_called_once_with(bundle, vm_validate.TRUSTED_KEY, "297", allow_expired=True, accepted_schemas=frozenset({2}))
            (bundle.parent / "successor.json").write_bytes(raw + b"\n")
            with pytest.raises(RuntimeError):
                vm_validate.reissue_candidate(run, manifest)
            (run / "reissue.json").write_bytes(raw + b"\n")
            with pytest.raises(RuntimeError, match="contract"):
                vm_validate.reissue_candidate(run, manifest)

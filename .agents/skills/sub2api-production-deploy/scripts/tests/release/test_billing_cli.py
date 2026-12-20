"""Offline 296 -> 298 opt-in, VM signing policy and downtime handoff."""
import argparse
import base64
import hashlib
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
from release import billing_baseline as billing, cli, observer, production, profiles, supervisor, vm_lifecycle

SOURCE = "3aeb71ec44cd0c46775dad095f99ee98598f78b7"
TARGET = "b" * 40
ID = "298-bbbbbbbbbbbb-1797441587-139b4eb5"
OLD = "sha256:" + "c" * 64
NEW = "sha256:" + "d" * 64
OPTION = "--billing-database-baseline"


def report_bytes(*kinds):
    helper = runpy.run_path(str(billing.MAINTENANCE_ROOT / "billing_history.py"))
    sources = []
    for i, (kind, backup) in enumerate(helper["BACKUPS"].items()):
        states = {name: dict(rows=1, max_id=1, immutable_sha256="a"*64, rows_sha256="b"*64,
                            deleted_rows=0, config_sha256={field: "c"*64 for field in helper["CONFIG"][name]},
                            totals={field: "0" for field in fields})
                  for name, fields in helper["AMOUNTS"].items()}
        ledger = dict(usage_min_id=1, usage_max_id=1, usage_rows=1, dedup_rows=1,
                      usage_sha256="a"*64, dedup_sha256="b"*64)
        sources.append(dict(source_kind=kind, **backup, ledger=ledger, states=states, dump_sha256=str(i)*64,
                            recovery_evidence_sha256=helper["RECOVERY_SHA256"], restore_evidence_sha256=str(i+3)*64))
    report = dict(**helper["HEADER"], sources=[s for s in sources if not kinds or s["source_kind"] in kinds])
    report["report_sha256"] = helper["_digest"](report)
    return (json.dumps(report, indent=1) + "\r\n").encode()


def manifest():
    assets = {billing.skill_asset_path("maintenance/release/" + name): "a"*64
              for name in ("billing_history.py", "billing_snapshot.py", "billing_baseline.py", "downtime.sh",
                           "stop-downtime.sh", "switch.sh")}
    return dict(schema=2, profile="298", deployment_mode="downtime", launch_mode="worker", release_id=ID,
                new_migrations=[], commit_sha=TARGET, production_current_image_id=OLD,
                recovery_gate=dict(base_commit=SOURCE, target_commit=TARGET), release_asset_sha256=assets,
                billing_database_baseline_sha256=hashlib.sha256(report_bytes()).hexdigest())


def evidence():
    return dict(production_current_image_id=OLD, candidate_image_id=NEW,
                migration_evidence=dict(pending=[], existing_checksums_verified=True))


@pytest.mark.parametrize("args", [
    ["deploy"], ["deploy-start"], ["deploy-auto"], ["deploy-blue-green"], ["deploy-follow"],
    ["release"], ["vm-validate"], ["reconcile"], ["deploy-downtime", "--profile", "297"],
    ["deploy-downtime", "--profile", "299"], ["deploy-downtime", "--mode", "blue-green"],
])
def test_no_other_public_entry(monkeypatch, args):
    pin = mock.Mock()
    monkeypatch.setattr(cli, "pin_deployment_environment", pin)
    monkeypatch.setattr(sys, "argv", ["release.py", *args, OPTION, "fixture.json"])
    with pytest.raises(SystemExit) as failure:
        cli.main()
    assert failure.value.code == 2
    pin.assert_not_called()


@pytest.fixture
def historical_298(monkeypatch):
    # Exercise the original 296 -> 298 launcher with 298 as its then-current profile.
    monkeypatch.setattr(profiles, "CURRENT_RELEASE_PROFILE", "298")
    monkeypatch.setattr(cli, "CURRENT_RELEASE_PROFILE", "298")


@pytest.mark.parametrize("kinds", [("release",), ("release", "daily")])
def test_launcher_copies_exact_bytes_without_path_or_payload_in_worker(tmp_path, monkeypatch, kinds, historical_298):
    source = tmp_path / "private-file.json"
    raw = report_bytes(*kinds)
    source.write_bytes(raw)
    monkeypatch.setattr(cli, "pin_deployment_environment", mock.Mock())
    monkeypatch.setattr(cli, "_git_output", lambda *a, **k: TARGET)
    monkeypatch.setattr(cli, "release_id", lambda *a: ID)
    monkeypatch.setattr(vm_lifecycle, "load_settings", lambda: None)
    monkeypatch.setattr(supervisor, "RUN_ROOT", tmp_path)
    initial = manifest()
    initial.pop(billing.FIELD)
    digest = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(supervisor, "create_manifest", lambda *a: initial)
    monkeypatch.setattr(supervisor, "runner_checksum", lambda: "c"*64)
    monkeypatch.setattr(supervisor, "_process_token", lambda _: "token")
    monkeypatch.setattr(observer, "follow", lambda args: 0)
    worker = mock.Mock(return_value=mock.Mock(pid=123))
    monkeypatch.setattr(supervisor, "popen_detached_worker", worker)
    update = supervisor._update_runner
    monkeypatch.setattr(supervisor, "_update_runner", lambda root, **kw: update(root, status="running", **kw))
    monkeypatch.setattr(sys, "argv", ["release.py", "deploy-downtime", OPTION, str(source)])
    cli.main()
    worker.assert_called_once()
    source.write_bytes(b"changed")
    root = tmp_path / ID
    for name in ("manifest.json", "runner.json"):
        data = (root / name).read_text()
        assert json.loads(data)[billing.FIELD] == digest
        assert "states" not in data and source.name not in data
    assert source.name not in str(worker.call_args) and "states" not in str(worker.call_args)
    assert billing.pinned_report(root, initial) == raw
    with pytest.raises(RuntimeError):
        billing.pinned_report(root, {**initial, billing.FIELD: "a"*64})
    del initial[billing.FIELD]
    with pytest.raises(RuntimeError):
        billing.pinned_report(root, initial)
    with pytest.raises(RuntimeError):
        billing.check_selection(initial, digest)


def test_fixed_interpreter_validates_without_import_path_or_raw_output(tmp_path):
    path = tmp_path / "fixture.json"
    raw = report_bytes().ljust(billing.LIMIT, b" ")
    path.write_bytes(raw)
    code = """
import sys, runpy, hashlib
from pathlib import Path
scripts = Path(sys.argv[1])
runpy.run_path(str(scripts / 'release.py'))['_maintenance_imports'](scripts)
from release.billing_baseline import read_report
print(hashlib.sha256(read_report(Path(sys.argv[2]))).hexdigest())
"""
    result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-S", "-B", "-c", code,
                             str(SCRIPTS), str(path)], capture_output=True, text=True, timeout=30, check=True)
    assert result.stdout.strip() == hashlib.sha256(raw).hexdigest() and not result.stderr


@pytest.mark.parametrize("change", ["daily_only", "large", "utf8", "duplicate", "nan", "private", "digest", "missing"])
def test_invalid_reports_block_before_creating_run(change, tmp_path, capsys):
    path = tmp_path / "private-file.json"
    raw = report_bytes()
    invalid = {"daily_only": report_bytes("daily"), "large": raw.ljust(billing.LIMIT+1, b" "), "utf8": b"\xff",
               "duplicate": b'{"schema":1,' + raw[1:], "nan": b'{"schema":NaN}',
               "private": b'{"customer":"private-email",' + raw[1:], "digest": raw.replace(b'"0"', b'"1"')}
    if change != "missing":
        path.write_bytes(invalid[change])
    args = argparse.Namespace(billing_database_baseline=path, command="deploy-downtime", profile="298",
                              deployment_mode="downtime", commit=TARGET)
    with mock.patch.object(supervisor, "_run_dir") as directory, pytest.raises(RuntimeError) as error:
        supervisor.start(args)
    directory.assert_not_called()
    assert "private" not in str(error.value) + str(capsys.readouterr())


def test_gate_requires_actual_296_commit_and_distinct_signed_images(monkeypatch):
    calls = mock.Mock(return_value="e"*64)
    monkeypatch.setattr(billing, "profile_contract_digest", calls)
    billing.check_gate(manifest(), evidence())
    assert calls.call_args.args == (SOURCE, billing.get_profile("296"))
    for changes in ({billing.FIELD: None}, {billing.FIELD: "f"*63}, {"profile": "297"}, {"online_migration": {}},
                    {"launch_mode": "foreground"}, {"release_id": ID.replace("298-", "297-")},
                    {"release_asset_sha256": {}}, {"deployment_mode": "blue-green"}, {"new_migrations": ["x"]}):
        with pytest.raises(RuntimeError):
            billing.check_gate({**manifest(), **changes}, evidence())
    for changes in ({"production_current_image_id": NEW}, {"candidate_image_id": OLD},
                    {"migration_evidence": {"pending": [{}]}}):
        with pytest.raises(RuntimeError):
            billing.check_gate(manifest(), {**evidence(), **changes})
    calls.return_value = None
    with pytest.raises(RuntimeError):
        billing.check_gate(manifest(), evidence())


def test_daily_without_release_rejected_before_environment_pin(tmp_path, monkeypatch, capsys):
    source = tmp_path / "private-file.json"
    source.write_bytes(report_bytes("daily"))
    pin = mock.Mock()
    monkeypatch.setattr(cli, "pin_deployment_environment", pin)
    monkeypatch.setattr(sys, "argv", ["release.py", "deploy-downtime", "--profile", "298", OPTION, str(source)])
    with pytest.raises(SystemExit) as failure:
        cli.main()
    assert failure.value.code == 2
    pin.assert_not_called()
    assert "private" not in str(capsys.readouterr())


def test_changed_input_after_argument_parsing_is_not_silently_used(monkeypatch, tmp_path, historical_298):
    path = tmp_path / "fixture.json"
    path.write_bytes(report_bytes())
    monkeypatch.setattr(cli, "_git_output", lambda *a, **k: TARGET)
    monkeypatch.setattr(cli, "pin_deployment_environment", lambda *_: path.write_bytes(report_bytes()+b" "))
    monkeypatch.setattr(sys, "argv", ["release.py", "deploy-downtime", "--profile", "298", OPTION, str(path)])
    with mock.patch.object(supervisor, "_run_dir") as directory, pytest.raises(SystemExit) as failure:
        cli.main()
    assert failure.value.code == 1
    directory.assert_not_called()


def production_fixture():
    obj = production.ProductionRelease.__new__(production.ProductionRelease)
    obj.release_dir, obj.active_assets = "/fixture", "/assets"
    obj.release_id, obj.deployment_mode, obj.profile = ID, "downtime", {"name": "298"}
    obj.manifest, obj.evidence, obj.image_id = manifest(), evidence(), NEW
    obj.migration_plan = {"pending": []}
    obj.production_snapshot = dict(production_current_commit_sha=SOURCE, current_image_id=OLD)
    obj.billing_report = report_bytes()
    obj.result, obj._save_result = {"history": [], "status": "running"}, mock.Mock()
    obj.backup_values = dict(artifact="a.tar.age", transport_artifact="b.tar.age", artifact_size="1",
        artifact_sha256="e"*64, release_sha256="e"*64, backup_promotion="verified", release_artifact=ID,
        traffic_preserved="true", redis_backup_mode="rdb", no_restart_path_proven="true", local_restore_point_ready="true",
        **production.ONLINE_METADATA, redis_started_at="20261214T080000Z", postgres_snapshot_at="20261214T080001Z",
        files_copied_at="20261214T080002Z", backup_completed_at="20261214T080003Z", backup_attempt_id=ID+"-1")
    receipt = production.promoted_receipt_sha(ID, obj.backup_values)
    obj.run_remote_with_input = mock.Mock(return_value=dict(writes_frozen="true", outbox_checkpoint="true",
        promoted_receipt_sha256=receipt, drain_started_at="20261214T080004Z", stopped_at="20261214T080005Z",
        billing_database_baseline_sha256=obj.manifest[billing.FIELD]))
    obj.run_remote = mock.Mock(return_value=dict(candidate_container="candidate", candidate_port="1",
        active_container="old", active_port="2", running_image_id=NEW, billing_database_baseline_sha256=obj.manifest[billing.FIELD]))
    return obj


def test_raw_report_only_in_stop_stdin_and_signed_receipt_checked_again():
    obj = production_fixture()
    digest = obj.manifest[billing.FIELD]
    obj.stop_downtime()
    _, cmd, fields, data = obj.run_remote_with_input.call_args.args
    assert billing.FIELD in fields and data == base64.b64encode(obj.billing_report) + b"\n"
    assert data.strip().decode() not in cmd and "export BILLING_DATABASE_BASELINE_B64" in cmd
    assert f"BILLING_DATABASE_BASELINE_SHA256={digest}" in cmd and cmd.endswith("/stop-downtime.sh")
    assert obj.run_remote_with_input.call_args.kwargs["timeout"] == 1800
    obj.switch()
    _, switch, allowed = obj.run_remote.call_args.args
    assert f"BILLING_DATABASE_BASELINE_SHA256={digest}" in switch and switch.endswith("/switch.sh")
    assert "BILLING_DATABASE_BASELINE_B64" not in switch and billing.FIELD in allowed
    assert obj.run_remote.call_args.kwargs["timeout"] == 1800
    obj.stage("public_route_verification")
    history = obj.result["history"]
    assert "states" not in json.dumps(history)
    receipt = production.promoted_receipt_sha(ID, obj.backup_values)
    billing.verify_history(obj.manifest, obj.evidence, history, receipt)
    del next(e for e in history if e["stage"] == "candidate_healthy")["evidence"][billing.FIELD]
    with pytest.raises(RuntimeError):
        billing.verify_history(obj.manifest, obj.evidence, history, receipt)


@pytest.mark.parametrize("case", ["source", "old", "candidate", "receipt", "pending", "report", "stop", "switch", "drift"])
def test_no_silent_fallback(case):
    obj = production_fixture()
    if case == "source":
        obj.production_snapshot["production_current_commit_sha"] = TARGET
    elif case == "old":
        obj.production_snapshot["current_image_id"] = NEW
    elif case == "candidate":
        obj.image_id = OLD
    elif case == "receipt":
        obj.backup_values["release_artifact"] = ID + "0"
    elif case == "pending":
        obj.migration_plan["pending"] = [{}]
    elif case == "report":
        obj.billing_report = None
    elif case == "stop":
        del obj.run_remote_with_input.return_value[billing.FIELD]
    elif case == "switch":
        obj.run_remote.return_value[billing.FIELD] = "a"*64
    with pytest.raises(RuntimeError):
        obj.stop_downtime()
        if case == "drift":
            obj.backup_values["artifact_size"] = "2"
        obj.switch()
    assert obj.run_remote.call_count == int(case == "switch")
    assert obj.run_remote_with_input.call_count == int(case in ("stop", "switch", "drift"))


@pytest.mark.parametrize("phase", ["stop", "switch"])
def test_unconfirmed_commands_do_not_retry_or_recover(phase):
    obj = production_fixture()
    if phase == "switch":
        obj.stop_downtime()
    command = obj.run_remote if phase == "switch" else obj.run_remote_with_input
    command.side_effect = TimeoutError("private")
    with pytest.raises(RuntimeError, match="ssh_timeout"):
        (obj.switch if phase == "switch" else obj.stop_downtime)()
    command.assert_called_once()
    assert obj.result["status"] == "blocked_reconciliation"
    assert "private" not in json.dumps(obj.result)


def test_vm_signer_policy_checks_mode_images_plan_and_digest():
    source = (SCRIPTS / "release/sign-gate.sh").read_text(encoding="utf8")
    rule = source.split("gate_schema=$(jq -er '.manifest.schema'", 1)[1].split("jq -e '", 1)[1].split("' \"$gate\"", 1)[0]
    jq = shutil.which("jq")
    if not jq:
        pytest.skip("jq is required")
    for changes, proof, ok in [({}, {}, True), ({"profile": "297"}, {}, False), ({billing.FIELD: None}, {}, False),
                               ({"deployment_mode": "blue-green"}, {}, False), ({}, {"candidate_image_id": OLD}, False),
                               ({}, {"migration_evidence": {"pending": [{}]}}, False)]:
        payload = json.dumps(dict(manifest={**manifest(), **changes}, evidence={**evidence(), **proof}))
        result = subprocess.run([jq, "-e", rule], input=payload, capture_output=True, text=True, timeout=10)
        assert result.returncode == (0 if ok else 1), result.stderr


def test_vm_validator_checks_source_profile_and_snapshot(tmp_path):
    bash, jq = shutil.which("bash"), shutil.which("jq")
    if not bash or not jq:
        pytest.skip("Bash and jq are required")
    source = (SCRIPTS / "release/vm-validate.sh").read_text(encoding="utf8")
    select = source[source.index("billing_selected=$("):source.index('if [[ -n $reuse_image || -n $reuse_sha', source.index("billing_selected=$("))]
    match = source[source.index('  if [[ $billing_selected == true ]]; then\n    jq -e --arg source'):].split("  fi\n", 1)[0] + "  fi\n"
    contract = source[source.index("        # The normal candidate fetch"):source.index("      fi\n    else\n      validate_release_profile_contract_file")]
    script = """
set -Eeuo pipefail
manifest=manifest.json production_snapshot=snapshot.json verified_profile_contract=target.json contract_path=.release/contract.json
git() {
  case "$1" in
    cat-file) return 0 ;;
    ls-tree) printf '100644 blob test\\t.release/contract.json\\n' ;;
    show) cat old.json ;;
    *) return 1 ;;
  esac
}
""" + select + match + contract
    (tmp_path / "manifest.json").write_text(json.dumps(manifest()))
    target = dict(schema=1, profiles=[{"profile": p} for p in ("295", "296", "297", "298")])
    (tmp_path / "target.json").write_text(json.dumps(target))
    for base, n, ok in [(SOURCE, 2, True), (TARGET, 2, False), (SOURCE, 3, False)]:
        (tmp_path / "snapshot.json").write_text(json.dumps({"production_current_commit_sha": base}))
        (tmp_path / "old.json").write_text(json.dumps(dict(schema=1, profiles=target["profiles"][:n])))
        result = subprocess.run([bash, "--noprofile", "--norc", "-s"], cwd=tmp_path, input=script,
                                capture_output=True, text=True, timeout=20)
        assert (result.returncode == 0) == ok, result.stderr


def test_stop_transfers_maximum_payload_as_environment_without_command_line(tmp_path):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("Bash required")
    obj = production_fixture()
    raw = obj.billing_report.ljust(billing.LIMIT, b" ")
    obj.billing_report = raw
    digest = hashlib.sha256(raw).hexdigest()
    obj.manifest[billing.FIELD] = obj.run_remote_with_input.return_value[billing.FIELD] = digest
    obj.stop_downtime()
    _, cmd, _, data = obj.run_remote_with_input.call_args.args
    script = cmd.replace("/assets/stop-downtime.sh", 'bash -c \'printf "%s\\n%s" "$BILLING_DATABASE_BASELINE_SHA256" "$BILLING_DATABASE_BASELINE_B64"\'')
    result = subprocess.run([bash, "--noprofile", "--norc", "-c", script], input=data, cwd=tmp_path,
                            capture_output=True, timeout=15, check=True)
    assert result.stdout.splitlines() == [digest.encode(), data.strip()]
    assert not result.stderr


def test_unselected_release_and_recovery_preserve_existing_commands():
    obj = production_fixture()
    obj.billing_report = None
    del obj.manifest[billing.FIELD]
    stopped = obj.run_remote_with_input.return_value
    del stopped[billing.FIELD]
    obj.run_remote.return_value = stopped
    obj.stop_downtime()
    obj.run_remote_with_input.assert_not_called()
    assert "BILLING_DATABASE_BASELINE" not in obj.run_remote.call_args.args[1]
    assert obj.run_remote.call_args.kwargs["timeout"] == 1200
    obj = production_fixture()
    obj._downtime_command("resume", "resume-old.sh", {"old_application_resumed"})
    obj.run_remote_with_input.assert_not_called()
    obj.run_remote.assert_called_once_with("racknerd", "resume-old.sh", {"old_application_resumed"}, timeout=1200)

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from release.backup_maintenance import (
    ACTIVE_FIELDS, ACTIVE_RELEASE_PROBE, APPLY_FIELDS, PLAN_FIELDS, UPLOAD_RESERVE_BYTES, ensure_backup_capacity,
)


CURRENT = "283-aaaaaaaaaaaa-1000-aaaaaaaa"
OLD = "282-bbbbbbbbbbbb-900-bbbbbbbb"
ACTIVE = "294-cccccccccccc-1100-cccccccc"
CONSUMER = "283-dddddddddddd-980-dddddddd"
SOURCE = "b" * 40
BILLING_REPORT = "e" * 64
MINIMUM = 5 * 1024 ** 3
REQUIRED = MINIMUM + UPLOAD_RESERVE_BYTES


def plan():
    return {
        "cleanup_mode": "dry-run", "cleanup_status": "ready", "plan_sha256": "a" * 64,
        "candidate_count": "1", "candidate_bytes": str(2 * 1024 ** 3),
        "candidate_release_ids": OLD, "free_before": str(MINIMUM - 1), "keep_recent": "1",
        "keep_latest_profile_only": "true", "latest_profile": "283", "retention_days": "30",
    }


def applied():
    return {
        "cleanup_mode": "apply", "cleanup_status": "completed", "plan_sha256": "a" * 64,
        "deleted_count": "1", "deleted_bytes": str(2 * 1024 ** 3),
        "free_before": str(MINIMUM - 1), "free_after": str(REQUIRED + 100),
    }


def storage(free, *, daily=None, root=None):
    return SimpleNamespace(values={
        'backup_free_bytes': str(free), 'release_device': '1',
        'daily_free_bytes': str(free if daily is None else daily), 'daily_device': '1' if daily is None else '2',
        'root_free_bytes': str(free if root is None else root), 'root_device': '1' if root is None else '3',
    })


def active_evidence(references=""):
    return SimpleNamespace(values={"active_release_id": ACTIVE, "billing_baseline_references": references})


def context(free=MINIMUM - 1):
    runner = mock.Mock()
    runner.assert_configuration_current = mock.Mock()
    runner.run.side_effect = [storage(free),
                              active_evidence(),
                              storage(REQUIRED + 50)]
    runner.run_with_input.side_effect = [SimpleNamespace(values=plan()), SimpleNamespace(values=applied())]
    environment = SimpleNamespace(assert_current=mock.Mock(), direct_route={"target_node": "synthetic-production"},
                                  deployment={"backup_upload": {"node": "synthetic-backup"}})
    return runner, environment


def call(tmp_path, runner, environment):
    return ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, CURRENT)


def receipt(tmp_path):
    return json.loads((tmp_path / "backup-maintenance.json").read_text())


def test_capacity_above_reserve_skips_all_cleanup(tmp_path):
    runner, environment = context(REQUIRED)
    result = call(tmp_path, runner, environment)
    assert result["status"] == "not_needed"
    assert runner.run.call_count == 1
    runner.run_with_input.assert_not_called()
    assert receipt(tmp_path)["required_free_bytes"] == REQUIRED


@pytest.mark.parametrize("shortfall", [0, 1])
def test_fixed_reserve_includes_upload_margin_on_each_device(tmp_path, shortfall):
    floor, daily_writes = 1073741824, 8192
    runner, environment = context()
    runner.run.side_effect = [storage(floor, daily=floor + daily_writes - shortfall, root=floor)]
    if shortfall:
        with pytest.raises(RuntimeError, match="insufficient separate daily storage"):
            ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, CURRENT,
                                   fixed_reserve=True, next_daily_bytes=daily_writes)
    else:
        result = ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, CURRENT,
                                        fixed_reserve=True, next_daily_bytes=daily_writes)
        assert result["status"] == "not_needed"
        assert result["required_free_bytes"] == floor
    runner.run_with_input.assert_not_called()


def test_low_space_applies_exact_plan_and_checks_capacity(tmp_path):
    runner, environment = context()
    intents = []
    def run(node, command, fields, source, **kwargs):
        intents.append(receipt(tmp_path)["status"] if (tmp_path / "backup-maintenance.json").exists() else "none")
        if "dry-run" in command:
            assert fields == PLAN_FIELDS
            return SimpleNamespace(values=plan())
        assert command == f"bash -s -- apply {'a' * 64} {OLD}"
        assert fields == APPLY_FIELDS
        return SimpleNamespace(values=applied())
    runner.run_with_input.side_effect = run
    result = call(tmp_path, runner, environment)
    assert result["status"] == "verified"
    assert intents == ["none", "applying"]
    assert runner.run.call_count == 3
    assert runner.run.call_args_list[1] == mock.call("synthetic-production", ACTIVE_RELEASE_PROBE, ACTIVE_FIELDS, timeout=30)
    assert environment.assert_current.call_count == 5
    assert runner.assert_configuration_current.call_count == 5
    assert receipt(tmp_path)["active_release_id"] == ACTIVE
    assert receipt(tmp_path)["billing_baseline_references"] == {}
    assert receipt(tmp_path)["apply"]["deleted_count"] == "1"


@pytest.mark.parametrize("candidates", [[ACTIVE], [OLD, ACTIVE], [ACTIVE, OLD]])
def test_recovered_295_does_not_displace_serving_294(tmp_path, candidates):
    runner, environment = context()
    values = dict(plan(), latest_profile="295", candidate_release_ids=",".join(candidates),
                  candidate_count=str(len(candidates)))
    runner.run_with_input.side_effect = [SimpleNamespace(values=values)]
    with pytest.raises(RuntimeError, match="includes the active release"):
        ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, "295-dddddddddddd-1200-dddddddd")
    saved = receipt(tmp_path)
    assert saved["status"] == "blocked" and saved["active_release_id"] == ACTIVE
    assert saved["plan"] == values and "apply" not in saved
    assert runner.run_with_input.call_count == 1


def test_protects_exact_serving_release_not_an_entire_profile(tmp_path):
    runner, environment = context()
    prior = '294-bbbbbbbbbbbb-900-bbbbbbbb'
    values = dict(plan(), latest_profile='295', candidate_release_ids=prior)
    runner.run_with_input.side_effect = [SimpleNamespace(values=values), SimpleNamespace(values=applied())]
    result = ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, '295-dddddddddddd-1200-dddddddd')
    assert result['status'] == 'verified' and result['active_release_id'] == ACTIVE
    assert runner.run_with_input.call_args.args[1].endswith(' ' + prior)


@pytest.mark.parametrize("result", [
    {}, {"active_release_id": ACTIVE}, {"active_release_id": "unknown", "billing_baseline_references": ""},
    dict(active_evidence().values, extra=""), None,
])
def test_unproven_active_release_blocks_entire_plan(tmp_path, result):
    runner, environment = context()
    runner.run.side_effect = [storage(1),
                              SimpleNamespace(values=result) if result is not None else TimeoutError()]
    with pytest.raises((RuntimeError, TimeoutError)):
        call(tmp_path, runner, environment)
    assert receipt(tmp_path)["status"] == "blocked"
    assert runner.run_with_input.call_count == 1


@pytest.mark.parametrize("consumer, candidates, protected", [
    (ACTIVE, [OLD], [OLD]),
    (CONSUMER, [CONSUMER], [CONSUMER]),
    (CONSUMER, [OLD, CONSUMER], [OLD, CONSUMER]),
    (CONSUMER, ["281-bbbbbbbbbbbb-800-eeeeeeee", "282-ffffffffffff-900-bbbbbbbb"], ["281-bbbbbbbbbbbb-800-eeeeeeee"]),
])
def test_signed_billing_baseline_protects_sources_and_consumers(tmp_path, consumer, candidates, protected):
    runner, environment = context()
    runner.run.side_effect = [storage(1), active_evidence(f"{consumer}:{SOURCE}:{BILLING_REPORT}")]
    values = dict(plan(), candidate_release_ids=",".join(candidates), candidate_count=str(len(candidates)))
    runner.run_with_input.side_effect = [SimpleNamespace(values=values)]
    with pytest.raises(RuntimeError, match="includes a signed billing baseline release"):
        call(tmp_path, runner, environment)
    saved = receipt(tmp_path)
    assert saved["status"] == "blocked" and saved["protected_billing_release_ids"] == protected
    assert saved["billing_baseline_references"] == {consumer: {"source_commit": SOURCE, "report_sha256": BILLING_REPORT}}
    assert saved["plan"] == values and "apply" not in saved
    assert runner.run_with_input.call_count == 1


def test_unreferenced_bundle_at_source_profile_can_be_cleaned(tmp_path):
    runner, environment = context()
    runner.run.side_effect = [storage(1), active_evidence(f"{CONSUMER}:{SOURCE}:{BILLING_REPORT}"), storage(REQUIRED + 50)]
    other = "282-ffffffffffff-900-bbbbbbbb"
    runner.run_with_input.side_effect = [SimpleNamespace(values=dict(plan(), candidate_release_ids=other)),
                                         SimpleNamespace(values=applied())]
    assert call(tmp_path, runner, environment)["status"] == "verified"
    assert runner.run_with_input.call_args.args[1].endswith(" " + other)


@pytest.mark.parametrize("references", [
    "missing fields", f"{CONSUMER}:bbbbbbbbbbbb:{BILLING_REPORT}",
    f"{CONSUMER}:{SOURCE}:short", f"{CONSUMER}:{SOURCE}:{BILLING_REPORT},{CONSUMER}:{SOURCE}:{BILLING_REPORT}", None,
])
def test_unproven_billing_references_never_apply(tmp_path, references):
    runner, environment = context()
    runner.run.side_effect = [storage(1), active_evidence(references)]
    with pytest.raises(RuntimeError, match="cannot prove billing baseline references"):
        call(tmp_path, runner, environment)
    assert receipt(tmp_path)["status"] == "blocked"
    assert runner.run_with_input.call_count == 1


@pytest.mark.parametrize("fault", [
    "none", "signature", "recovered", "wrong_image", "wrong_id", "runtime", "changed_slot",
    "candidate", "wrong_mode", "wrong_instance", "wrong_container", "active_baseline",
    "historical_consumed", "historical_recovered", "pending_baseline", "legacy",
    "historical_bad_signature", "historical_no_signature", "historical_no_gate", "historical_no_marker",
    "historical_wrong_target", "historical_null_report", "historical_missing_terminal", "changed_inventory", "changed_trust",
])
def test_active_probe_requires_signed_consumed_slot_and_matching_runtime(tmp_path, fault):
    git_bash = Path('C:/Program Files/Git/bin/bash.exe')
    bash = str(git_bash) if git_bash.is_file() else shutil.which('bash')
    openssl = shutil.which('openssl')
    if not bash or not shutil.which('jq') or not openssl:
        pytest.skip('Bash, jq and OpenSSL required')
    if b'-rawin' not in subprocess.run([openssl, 'pkeyutl', '-help'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout:
        pytest.skip('OpenSSL with pkeyutl -rawin required')
    blue_green = fault in {'candidate', 'wrong_mode', 'wrong_instance', 'wrong_container'}
    identifier = '297' + ACTIVE[3:] if blue_green else ACTIVE
    claim = tmp_path / 'releases' / identifier / '.consumed'
    claim.mkdir(parents=True)
    image = 'sha256:' + 'a' * 64
    container = 'sub2api-candidate-' + identifier if blue_green else 'sub2api'
    instance = identifier + ('-candidate' if blue_green else '-active')
    slot = f'container={container}\nport=18080\nimage_id={image}\nrelease_id={identifier}\ninstance_id={instance}\n'
    if fault == 'wrong_container':
        slot = slot.replace(container, 'sub2api-candidate-' + OLD)
    (tmp_path / 'active-app').write_bytes(slot.encode())
    stamp = '2026-10-17T00:00:00Z'
    (claim / 'marker').write_bytes(f'release_id={identifier}\ncandidate_image_id={image}\nconsumed_at={stamp}\n'.encode())
    if fault == 'recovered':
        (claim.parent / '.recovered').mkdir()
    key = Ed25519PrivateKey.generate()
    (tmp_path / 'trust.pub').write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                                    serialization.PublicFormat.SubjectPublicKeyInfo))
    manifest = {'schema': 2, 'profile': identifier[:3], 'release_id': OLD if fault == 'wrong_id' else identifier}
    if blue_green:
        manifest['deployment_mode'] = 'downtime' if fault == 'wrong_mode' else 'blue-green'

    def billing(rid):
        commit = rid.split('-')[1] + '0' * 28
        return {'commit_sha': commit, 'billing_database_baseline_sha256': BILLING_REPORT,
                'recovery_gate': {'base_commit': SOURCE, 'target_commit': commit}}

    expected_reference = ''
    if fault == 'active_baseline':
        manifest.update(billing(identifier))
        expected_reference = f'{identifier}:{SOURCE}:{BILLING_REPORT}'
    gate = json.dumps({'manifest': manifest,
                       'evidence': {'candidate_image_id': 'other' if fault == 'wrong_image' else image}}).encode()
    (claim / 'gate.json').write_bytes(gate)
    (claim / 'gate.sig').write_bytes(key.sign(gate + b'!' if fault == 'signature' else gate))
    if fault.startswith('historical_') or fault in {'legacy', 'pending_baseline'}:
        parent = tmp_path / 'releases' / CONSUMER
        parent.mkdir()
        (parent / '.prepared').write_bytes(b'prepared\n')
        if fault != 'historical_missing_terminal':
            terminal = 'recovered' if fault == 'historical_recovered' else 'consumed'
            historical = parent / f'.{terminal}' if fault != 'pending_baseline' else parent.parent / '.active-release'
            historical.mkdir()
            historical_manifest = {'schema': 1 if fault == 'legacy' else 2,
                                   'profile': CONSUMER.split('-')[0], 'release_id': CONSUMER}
            if fault != 'legacy':
                historical_manifest.update(billing(CONSUMER))
                expected_reference = f'{CONSUMER}:{SOURCE}:{BILLING_REPORT}'
            if fault == 'historical_wrong_target':
                historical_manifest['recovery_gate']['target_commit'] = SOURCE
            if fault == 'historical_null_report':
                historical_manifest['billing_database_baseline_sha256'] = None
            historical_gate = json.dumps({'manifest': historical_manifest,
                                          'evidence': {'candidate_image_id': image}}).encode()
            if fault != 'historical_no_gate':
                (historical / 'gate.json').write_bytes(historical_gate)
            if fault != 'historical_no_signature':
                signed = historical_gate + (b'!' if fault == 'historical_bad_signature' else b'')
                (historical / 'gate.sig').write_bytes(key.sign(signed))
            if fault == 'pending_baseline':
                (historical / 'release_id').write_bytes(f'release_id={CONSUMER}\n'.encode())
            elif fault != 'historical_no_marker':
                marker = f'release_id={CONSUMER}\n{terminal}_at={stamp}\n'
                if terminal == 'consumed':
                    marker += f'candidate_image_id={image}\n'
                (historical / 'marker').write_bytes(marker.encode())
    script = ACTIVE_RELEASE_PROBE.replace('/opt/sub2api-release-trust/vm-gate-ed25519.pub', 'trust.pub').replace('/opt/sub2api/', './')
    stub = r'''
openssl() { "$FIXTURE_OPENSSL" "$@"; }
docker() {
  [[ ${!#} == "$fixture_container" ]] || return 81
  case "$*" in
    *Health.Status*) printf '%s running healthy\n' "$image"; [[ $fault != runtime ]] ;;
    *Config.Env*)
      if [[ $fault == changed_slot ]]; then echo 'release_id=other' >> active-app; fi
      if [[ $fault == changed_inventory ]]; then mkdir releases/drift; fi
      if [[ $fault == changed_trust ]]; then echo 'unexpected trust change' >> trust.pub; fi
      printf 'SUB2API_INSTANCE_ID=%s\n' "$fixture_instance" ;;
    *) return 81 ;;
  esac
}
'''
    env = {k: v for k, v in os.environ.items() if k not in {'BASH_ENV', 'ENV', 'SHELLOPTS'}}
    env.update(fault=fault, FIXTURE_OPENSSL=Path(openssl).as_posix(), fixture_container=container,
               fixture_instance='wrong' if fault == 'wrong_instance' else instance)
    result = subprocess.run([bash, '--noprofile', '--norc', '-s'], input=stub + script, cwd=tmp_path,
                            capture_output=True, text=True, timeout=30, env=env)
    success = fault in {'none', 'candidate', 'active_baseline', 'historical_consumed', 'historical_recovered',
                        'pending_baseline', 'legacy'}
    assert (result.returncode == 0) == success, result.stderr
    assert result.stdout == (f'active_release_id={identifier}\nbilling_baseline_references={expected_reference}\n' if success else '')


@pytest.mark.parametrize("field,value", [
    ("cleanup_status", "completed"), ("cleanup_mode", "apply"), ("plan_sha256", "z" * 64),
    ("candidate_count", "2"), ("candidate_bytes", "-1"), ("free_before", "nan"),
    ("keep_recent", "0"), ("keep_latest_profile_only", "false"), ("retention_days", "7"),
    ("latest_profile", "281"), ("candidate_release_ids", CURRENT),
    ("candidate_release_ids", OLD + "," + OLD), ("candidate_release_ids", OLD + ";touch /tmp/example"),
])
def test_invalid_plan_never_deletes(tmp_path, field, value):
    runner, environment = context()
    values = plan(); values[field] = value
    runner.run_with_input.side_effect = [SimpleNamespace(values=values)]
    with pytest.raises(RuntimeError):
        call(tmp_path, runner, environment)
    assert runner.run_with_input.call_count == 1
    assert receipt(tmp_path)["status"] == "blocked"


def test_empty_plan_and_insufficient_projected_space_do_not_delete(tmp_path):
    for empty in (True, False):
        runner, environment = context()
        values = plan()
        values.update(candidate_bytes="0" if empty else "1", candidate_count="0" if empty else "1",
                      candidate_release_ids="" if empty else OLD)
        runner.run_with_input.side_effect = [SimpleNamespace(values=values)]
        with pytest.raises(RuntimeError):
            call(tmp_path, runner, environment)
        assert runner.run_with_input.call_count == 1
        (tmp_path / "backup-maintenance.json").unlink()


@pytest.mark.parametrize("field,value", [
    ("cleanup_mode", "dry-run"), ("cleanup_status", "failed"), ("plan_sha256", "b" * 64),
    ("deleted_count", "0"), ("deleted_bytes", "1"), ("free_after", "1"),
])
def test_bad_apply_or_short_capacity_never_retries_or_succeeds(tmp_path, field, value):
    runner, environment = context()
    values = applied(); values[field] = value
    runner.run_with_input.side_effect = [SimpleNamespace(values=plan()), SimpleNamespace(values=values)]
    with pytest.raises(RuntimeError):
        call(tmp_path, runner, environment)
    assert runner.run_with_input.call_count == 2
    assert receipt(tmp_path)["status"] == "blocked"


def test_uncertain_apply_preserves_intent_and_does_not_retry(tmp_path):
    runner, environment = context()
    runner.run_with_input.side_effect = [SimpleNamespace(values=plan()), TimeoutError()]
    with pytest.raises(TimeoutError):
        call(tmp_path, runner, environment)
    result = receipt(tmp_path)
    assert result["status"] == "blocked" and "plan" in result and "apply" not in result
    assert runner.run_with_input.call_count == 2


def test_environment_drift_stops_before_apply(tmp_path):
    runner, environment = context()
    environment.assert_current.side_effect = [None, None, RuntimeError("fixture drift")]
    with pytest.raises(RuntimeError, match="fixture drift"):
        call(tmp_path, runner, environment)
    assert runner.run_with_input.call_count == 1
    assert receipt(tmp_path)["status"] == "blocked"


def test_post_cleanup_drift_blocks_success(tmp_path):
    runner, environment = context()
    runner.run.side_effect = [storage(MINIMUM - 1),
                              active_evidence(),
                              storage(1)]
    with pytest.raises(RuntimeError, match="drifted"):
        call(tmp_path, runner, environment)
    assert receipt(tmp_path)["status"] == "blocked"


def test_undeclared_field_in_plan_is_rejected(tmp_path):
    runner, environment = context()
    values = plan(); values["unexpected"] = "value"
    runner.run_with_input.side_effect = [SimpleNamespace(values=values)]
    with pytest.raises(RuntimeError, match="protocol"):
        call(tmp_path, runner, environment)
    assert runner.run_with_input.call_count == 1


def test_second_entrypoint_preserves_verified_plan_and_only_checks_capacity(tmp_path):
    runner, environment = context()
    first = call(tmp_path, runner, environment)
    runner2, environment2 = context(REQUIRED)
    second = call(tmp_path, runner2, environment2)
    assert second["status"] == "verified"
    assert second["plan"] == first["plan"] and second["apply"] == first["apply"]
    assert second["last_observed_free_bytes"] == REQUIRED
    runner2.run_with_input.assert_not_called()


@pytest.mark.parametrize("status", ["planned", "applying", "blocked"])
def test_prior_incomplete_receipt_blocks_any_second_cleanup(tmp_path, status):
    old = {"schema": 1, "release_id": CURRENT, "required_free_bytes": REQUIRED, "status": status,
           "plan": plan()}
    path = tmp_path / "backup-maintenance.json"
    path.write_text(json.dumps(old))
    runner, environment = context()
    with pytest.raises(RuntimeError, match="reconciliation"):
        call(tmp_path, runner, environment)
    runner.run.assert_not_called()
    runner.run_with_input.assert_not_called()
    assert receipt(tmp_path) == old


def test_not_needed_receipt_can_perform_first_cleanup_after_capacity_drift(tmp_path):
    runner, environment = context(REQUIRED)
    call(tmp_path, runner, environment)
    runner2, environment2 = context()
    assert call(tmp_path, runner2, environment2)["status"] == "verified"
    assert runner2.run_with_input.call_count == 2


def test_verified_cleanup_cannot_clean_more_after_capacity_drift(tmp_path):
    runner, environment = context()
    first = call(tmp_path, runner, environment)
    runner2, environment2 = context(1)
    with pytest.raises(RuntimeError, match="drifted"):
        call(tmp_path, runner2, environment2)
    assert receipt(tmp_path)["status"] == "blocked"
    assert receipt(tmp_path)["plan"] == first["plan"]
    runner2.run_with_input.assert_not_called()


@pytest.mark.parametrize("invalid", ["missing_apply", "wrong_digest", "boolean_schema"])
def test_corrupt_verified_receipt_is_not_reported_as_success(tmp_path, invalid):
    runner, environment = context()
    call(tmp_path, runner, environment)
    old = receipt(tmp_path)
    if invalid == "missing_apply":
        old.pop("apply")
    elif invalid == "wrong_digest":
        old["apply"]["plan_sha256"] = "b" * 64
    else:
        old["schema"] = True
    (tmp_path / "backup-maintenance.json").write_text(json.dumps(old))
    runner2, environment2 = context(REQUIRED)
    with pytest.raises(RuntimeError):
        call(tmp_path, runner2, environment2)
    runner2.run.assert_not_called()
    runner2.run_with_input.assert_not_called()


def test_uploaded_transport_requires_space_for_promotion_copy(tmp_path):
    # This previously skipped cleanup, then consumed the doctor minimum when
    # promotion copied the same encrypted artifact into the release directory.
    artifact_size = 1_500_000_000
    runner, environment = context(REQUIRED + 400_000_000)
    first = call(tmp_path, runner, environment)
    assert first["status"] == "not_needed"
    required = REQUIRED + artifact_size
    runner2, environment2 = context()
    result_values = applied(); result_values["free_after"] = str(required + 100)
    runner2.run.side_effect = [
        storage(MINIMUM - 1),
        active_evidence(),
        storage(required + 50),
    ]
    runner2.run_with_input.side_effect = [SimpleNamespace(values=plan()), SimpleNamespace(values=result_values)]
    result = ensure_backup_capacity(runner2, environment2, MINIMUM, tmp_path, CURRENT,
                                    pending_write_bytes=artifact_size)
    assert result["status"] == "verified"
    assert result["required_free_bytes"] == first["required_free_bytes"] == REQUIRED
    assert result["last_required_free_bytes"] == required
    assert result["pending_write_bytes"] == artifact_size
    assert result["free_after"] - artifact_size >= REQUIRED
    assert runner2.run_with_input.call_count == 2


@pytest.mark.parametrize("invalid", [-1, True, "100", 1.5, 2 ** 63])
def test_invalid_pending_write_size_never_connects_or_writes_receipt(tmp_path, invalid):
    runner, environment = context()
    with pytest.raises(ValueError, match="pending write"):
        ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, CURRENT,
                               pending_write_bytes=invalid)
    runner.run.assert_not_called()
    assert not (tmp_path / "backup-maintenance.json").exists()


def test_larger_promotion_requirement_never_repeats_completed_cleanup(tmp_path):
    runner, environment = context()
    first = call(tmp_path, runner, environment)
    runner2, environment2 = context(REQUIRED + 50)
    with pytest.raises(RuntimeError, match="drifted"):
        ensure_backup_capacity(runner2, environment2, MINIMUM, tmp_path, CURRENT,
                               pending_write_bytes=100)
    result = receipt(tmp_path)
    assert result["status"] == "blocked"
    assert result["plan"] == first["plan"] and result["apply"] == first["apply"]
    runner2.run_with_input.assert_not_called()


def test_successful_promotion_capacity_recheck_preserves_original_cleanup(tmp_path):
    runner, environment = context()
    first = call(tmp_path, runner, environment)
    runner2, environment2 = context(REQUIRED + 500)
    result = ensure_backup_capacity(runner2, environment2, MINIMUM, tmp_path, CURRENT,
                                    pending_write_bytes=100)
    assert result["status"] == "verified"
    assert result["plan"] == first["plan"] and result["apply"] == first["apply"]
    assert result["last_required_free_bytes"] == REQUIRED + 100
    runner2.run_with_input.assert_not_called()


def test_pending_copy_cannot_use_an_insufficient_cleanup_projection(tmp_path):
    runner, environment = context()
    with pytest.raises(RuntimeError, match="eligible backup bundles"):
        ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, CURRENT,
                               pending_write_bytes=2 * 1024 ** 3)
    assert runner.run_with_input.call_count == 1
    assert receipt(tmp_path)["status"] == "blocked"


@pytest.mark.parametrize('separate', [True, False])
def test_charge_daily_write_only_to_its_device(tmp_path, separate):
    required = REQUIRED + 100 + (0 if separate else 200)
    runner, environment = context()
    runner.run.side_effect = [storage(required, daily=REQUIRED + 200 if separate else None, root=REQUIRED)]
    result = ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, CURRENT,
                                    pending_write_bytes=100, next_daily_bytes=200)
    assert result['last_required_free_bytes'] == required
    runner.run_with_input.assert_not_called()


@pytest.mark.parametrize('daily,root', [(REQUIRED + 199, REQUIRED), (REQUIRED + 200, REQUIRED - 1)])
def test_insufficient_separate_device_never_cleans_release_storage(tmp_path, daily, root):
    runner, environment = context()
    runner.run.side_effect = [storage(REQUIRED - 1, daily=daily, root=root)]
    with pytest.raises(RuntimeError, match='insufficient separate'):
        ensure_backup_capacity(runner, environment, MINIMUM, tmp_path, CURRENT,
                               pending_write_bytes=100, next_daily_bytes=200)
    runner.run_with_input.assert_not_called()


def test_retention_measures_release_device_before_and_after_cleanup(tmp_path):
    runner, environment = context()
    runner.run.side_effect = [storage(MINIMUM - 1, daily=REQUIRED, root=REQUIRED),
                              active_evidence(),
                              storage(REQUIRED + 50, daily=REQUIRED, root=REQUIRED)]
    result = call(tmp_path, runner, environment)
    assert result['status'] == 'verified' and result['free_after'] == REQUIRED + 50
    assert runner.run_with_input.call_args.args[3].count(b'df -PB1 "$release_root"') == 2

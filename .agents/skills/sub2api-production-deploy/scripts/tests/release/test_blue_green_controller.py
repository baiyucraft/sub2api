import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from release import cli, observer, production, supervisor
from release.production import ProductionRelease
from release.profiles import get_profile


@pytest.mark.parametrize("command,mode", [("deploy-auto", "blue-green"), ("deploy-blue-green", "blue-green"),
                                          ("deploy-downtime", "downtime")])
def test_explicit_head_mode_never_retries_as_downtime(command, mode, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["release", command])
    monkeypatch.setattr(cli, "pin_deployment_environment", Mock())
    monkeypatch.setattr(cli, "_git_output", Mock(return_value="a" * 40))
    launch = Mock(return_value=1)
    monkeypatch.setattr(observer, "deploy_follow", launch)
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 1 and launch.call_count == 1
    args = launch.call_args.args[0]
    assert args.deployment_mode == mode and args.commit == "a" * 40
    assert get_profile("297")["parent"] == "296" and get_profile("297")["new_migrations"] == []


def test_reverse_requires_both_routes_before_drain():
    release = object.__new__(ProductionRelease)
    release.stage = Mock()
    release.rollback_route = Mock(return_value={"rollback_instance": "old"})
    release.verify_blue_green_routes = Mock(side_effect=RuntimeError("relay"))
    release.blue_green_action = Mock()
    with pytest.raises(RuntimeError, match="relay"):
        release.reverse_blue_green()
    release.blue_green_action.assert_not_called()


def test_missing_observation_is_not_a_verified_release():
    with pytest.raises(RuntimeError, match="sequence"):
        supervisor.verify_blue_green_history({"history": []}, "sample")


@pytest.mark.parametrize('enabled', [True, False])
def test_consumed_bootstrap_timer_failure_preserves_production(tmp_path, monkeypatch, enabled):
    from release import doctor

    identifier = '297-aaaaaaaaaaaa-1-deadbeef'
    directory = tmp_path / identifier
    (directory / 'gate').mkdir(parents=True)
    monkeypatch.setattr(supervisor, 'RUN_ROOT', tmp_path)
    monkeypatch.setattr(supervisor, '_event_logger', Mock())
    monkeypatch.setattr(supervisor, 'publish_report', Mock())
    for name in ('SUB2API_RELEASE_ID', 'SUB2API_DEPLOYMENT_MODE', 'SUB2API_EVENT_LOG'):
        monkeypatch.setenv(name, 'initial')
    args = SimpleNamespace(profile='297', commit='a' * 40, release_id=identifier, deployment_mode='downtime')
    supervisor._write_json(directory / 'manifest.json', dict(schema=2, commit_sha=args.commit, launch_mode='worker',
                           vm_lifecycle_mode='managed' if enabled else 'unmanaged', **vars(args)))
    supervisor._write_json(directory / 'runner.json', dict(schema=1, status='starting', pid=os.getpid(), process_token='test', **vars(args)))
    production_result = {'status': 'verified', 'release_id': identifier}
    supervisor._write_json(directory / 'gate/production-result.json', production_result)
    order = []
    lease = MagicMock()
    lease.__enter__.return_value = lease
    lease.enabled = enabled
    monkeypatch.setattr(supervisor, 'VMLease', Mock(return_value=lease))
    monkeypatch.setattr(cli, 'preflight_recovery', Mock())
    monkeypatch.setattr(cli, 'deploy', Mock(side_effect=lambda *args, **kwargs: order.append('deploy')))
    monkeypatch.setattr(supervisor, '_verified_evidence_view', Mock(side_effect=lambda *args: order.append('verified')))
    monkeypatch.setattr(doctor, 'ReleaseDoctor', Mock())
    def failure(*args):
        order.append('timer')
        raise RuntimeError('watchdog failed')
    monkeypatch.setattr(doctor, 'ensure_version_watchdog', failure)
    with pytest.raises(RuntimeError, match='watchdog failed'):
        supervisor.worker(args)
    assert order == ['deploy', 'verified', 'timer']
    assert supervisor._read_json(directory / 'runner.json')['status'] == 'failed'
    assert supervisor._read_json(directory / 'gate/production-result.json') == production_result
    assert not (directory / 'runner-terminal-receipt.json').exists()
    lease.complete.assert_not_called()


@pytest.mark.parametrize('direct', [True, False])
@pytest.mark.parametrize('failure', ['timer', 'postdoctor', None])
def test_standalone_gate_is_consumed_once_with_foreground_receipt(tmp_path, monkeypatch, direct, failure):
    from contextlib import nullcontext
    from release import doctor

    identifier = '297-aaaaaaaaaaaa-1-deadbeef'
    directory = tmp_path / identifier
    gate = directory / 'gate'
    gate.mkdir(parents=True)
    manifest = dict(profile='297', schema=2, commit_sha='a' * 40, release_id=identifier, deployment_mode='downtime',
                    launch_mode='foreground', vm_lifecycle_mode='unmanaged', runner_sha256='f' * 64)
    monkeypatch.setattr(supervisor, 'RUN_ROOT', tmp_path)
    monkeypatch.setattr(cli, 'RUN_ROOT', tmp_path)
    supervisor._write_json(directory / 'manifest.json', manifest)
    supervisor._write_json(directory / 'state.json', dict(release_id=identifier, stage='vm_validate', status='verified'))
    monkeypatch.setattr(cli, 'verify_gate', Mock(return_value={'manifest': manifest}))
    monkeypatch.setattr(cli, 'assert_release_allowed', Mock())
    monkeypatch.setattr(cli, '_event_logger', Mock())
    monkeypatch.setattr(cli, 'publish_report', Mock())
    monkeypatch.setattr(cli, 'vm_guard', nullcontext)
    monkeypatch.setattr(supervisor, 'SSHRunner', Mock())
    monkeypatch.setattr(supervisor, 'process_identity', lambda pid: 'process')
    order = []
    def record(name):
        order.append(name)
        if failure == name:
            raise RuntimeError(failure)
    monkeypatch.setattr(cli, 'run_release_child', lambda *args, **kwargs: record('consume'))
    monkeypatch.setattr(supervisor, '_verified_evidence_view', lambda *args: record('verified'))
    monkeypatch.setattr(doctor, 'ensure_version_watchdog', lambda *args: record('timer'))
    postdoctor = Mock()
    postdoctor.return_value.run.side_effect = lambda: record('postdoctor')
    monkeypatch.setattr(cli, 'ReleaseDoctor', postdoctor)
    args = SimpleNamespace(gate=gate, profile='297')
    with pytest.raises(RuntimeError, match=failure) if failure else nullcontext():
        cli.release(args, acquire_lock=direct)
    with pytest.raises(RuntimeError, match='unused standalone'):
        cli.release(args, acquire_lock=direct)
    assert order == ['consume', 'verified', 'timer'] + ([] if failure == 'timer' else ['postdoctor'])
    assert supervisor._read_json(directory / 'runner.json')['status'] == ('failed' if failure else 'verified')
    assert (directory / 'runner-terminal-receipt.json').exists() is (failure is None)


@pytest.mark.parametrize('status', ['running', 'verified'])
def test_interrupted_consumed_resume_only_verifies_and_finishes(tmp_path, monkeypatch, status):
    identifier = '297-aaaaaaaaaaaa-1-deadbeef'
    directory = tmp_path / identifier
    (directory / 'gate').mkdir(parents=True)
    monkeypatch.setattr(supervisor, 'RUN_ROOT', tmp_path)
    monkeypatch.setattr(supervisor, 'runner_checksum', lambda: 'signed')
    monkeypatch.setattr(supervisor, '_runner_exit_proven', lambda runner: True)
    monkeypatch.setattr(supervisor, 'publish_report', Mock())
    monkeypatch.setattr(supervisor, '_verified_evidence_view', Mock(return_value={}))
    monkeypatch.setattr(supervisor, 'verify_blue_green_history', Mock())
    postdoctor = Mock()
    postdoctor.return_value.run.side_effect = [RuntimeError('postdoctor'), None]
    monkeypatch.setattr(supervisor, 'ReleaseDoctor', postdoctor)
    monkeypatch.setattr('release.vm_lifecycle.load_settings', lambda: None)
    manifest = dict(release_id=identifier, schema=2, profile='297', commit_sha='a' * 40, deployment_mode='blue-green',
                    vm_lifecycle_mode='unmanaged', launch_mode='worker', online_migration={})
    supervisor._write_json(directory / 'manifest.json', manifest)
    supervisor._write_json(directory / 'runner.json', dict(release_id=identifier, terminal_receipt_schema=1, profile='297',
                           deployment_mode='blue-green', commit='a' * 40, runner_sha256='signed', status=status, exit_code=0))
    for name, stage in [('state', 'vm_validate'), ('release-state', 'production_release'), ('gate/production-result', 'production_verified')]:
        supervisor._write_json(directory / f'{name}.json', dict(release_id=identifier, schema=1, status='verified', stage=stage))
    release = Mock(manifest=manifest, result={'status': 'verified'})
    release.remote_gate_consumed.return_value = True
    monkeypatch.setattr(production, 'ProductionRelease', Mock(return_value=release))
    args = SimpleNamespace(release_id=identifier, action='continue')
    with pytest.raises(RuntimeError, match='postdoctor'):
        supervisor.resume_blue_green(args)
    assert not (directory / 'runner-terminal-receipt.json').exists()
    supervisor.resume_blue_green(args)
    runner, raw = supervisor._json_snapshot(directory / 'runner.json')
    assert supervisor.terminal_receipt_status(directory, runner, raw) == 'verified'
    assert release.verify_blue_green_routes.call_count == 2
    release.resume_blue_green.assert_not_called()


def backup_fixture():
    return {**production.ONLINE_METADATA, **dict.fromkeys(production.ONLINE_TIMES, '20261217T000000Z'),
            'backup_attempt_id': 'sample-1', 'traffic_preserved': 'true', 'artifact': 'one.tar.age',
            'transport_artifact': 'two.tar.age', 'artifact_size': '12', 'artifact_sha256': 'd' * 64,
            'redis_backup_mode': 'rdb', 'no_restart_path_proven': 'true', 'local_restore_point_ready': 'true',
            'backup_promotion': 'verified', 'release_artifact': 'sample', 'release_sha256': 'd' * 64}


def test_history_requires_promoted_backup_distinct_images_and_bound_plan():
    old, new = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
    manifest = dict(release_id='sample', deployment_mode='blue-green', production_current_image_id=old,
                    catalog_sha256='f' * 64, production_snapshot_sha256='c' * 64)
    signed = dict(candidate_image_id=new, production_current_image_id=old, migration_evidence={'pending': []},
                  production_snapshot_sha256='c' * 64)
    route = dict(instance_id='sample-candidate', direct='pass', relay='pass', background_ready='false')
    backup = backup_fixture()
    entries = {
        'blue_green_baseline_verified': {**route, 'background_ready': 'true', 'instance_id': 'old-active',
                                         'active_instance': 'old-active', 'running_image_id': old, 'old_boot': 'A'},
        'backup_verified': backup,
        'blue_green_backup_verified': dict(online_backup='pass', promoted_receipt_sha256=production.promoted_receipt_sha('sample', backup)),
        'candidate_healthy': dict(old_boot='A', candidate_boot='B', candidate_container='sub2api-candidate-sample',
                                  candidate_port='18081', active_port='18080', active_container='sub2api',
                                  running_image_id=new, internal_health='pass', background_activation='pending',
                                  migration_verified='true', plan_sha256=hashlib.sha256(b'[]').hexdigest(),
                                  catalog_sha256='f' * 64, production_snapshot_sha256='c' * 64),
        'blue_green_routed': route,
        'blue_green_observed': dict(observation='pass', observation_windows='4', observation_seconds='120',
                                    candidate_port='18081', candidate_boot='B',
                                    baseline_requests='100', baseline_errors='1', baseline_uptime='600',
                                    **{key: '30' if key.endswith('seconds') else '0' for key in production.BLUE_GREEN_WINDOWS}),
        'blue_green_observation_verified': route,
        'old_slot_drained': dict(running_image_id=new, drain_status='drained', drain_connections='0',
                                 old_container='sub2api', old_port='18080',
                                 drained_instance='old-active', drained_boot='A', drain_zero_samples='3', settlement_receipt_sha256='d' * 64,
                                 background_activation='pass', final_health='pass', compose_managed='pass'),
        'blue_green_promoted': {**route, 'background_ready': 'true'},
        'blue_green_final_verified': dict(version_verified='pass', old_port='18080', candidate_port='18081', candidate_boot='B',
                                          drained_instance='old-active', drained_boot='A', drain_zero_samples='3', settlement_receipt_sha256='d' * 64),
    }
    result = dict(release_id='sample', deployment_mode='blue-green',
                  history=[dict(stage=key, evidence=value) for key, value in entries.items()])
    supervisor.verify_blue_green_history(result, 'sample', manifest, signed)
    for stage, field, replacement in [('candidate_healthy', 'candidate_boot', 'unexpected'),
                                       ('old_slot_drained', 'settlement_receipt_sha256', 'a' * 64),
                                       ('blue_green_final_verified', 'candidate_port', '18080')]:
        original = entries[stage][field]
        entries[stage][field] = replacement
        with pytest.raises(RuntimeError):
            supervisor.verify_blue_green_history(result, 'sample', manifest, signed)
        entries[stage][field] = original
    for stage, field in [('backup_verified', 'release_sha256'), ('blue_green_backup_verified', 'promoted_receipt_sha256'),
                         ('blue_green_baseline_verified', 'old_boot'), ('candidate_healthy', 'plan_sha256'),
                         ('candidate_healthy', 'running_image_id'), ('old_slot_drained', 'running_image_id'),
                         ('old_slot_drained', 'drained_boot'), ('old_slot_drained', 'settlement_receipt_sha256'),
                         ('blue_green_observed', 'window_4_requests')]:
        original = entries[stage].pop(field)
        with pytest.raises(RuntimeError):
            supervisor.verify_blue_green_history(result, 'sample', manifest, signed)
        entries[stage][field] = original
    with pytest.raises(RuntimeError):
        supervisor.verify_blue_green_history(result, 'sample', manifest, {**signed, 'candidate_image_id': old})
    entries['blue_green_observed'].update(window_1_requests='50', window_1_errors='2', window_2_requests='50', window_2_errors='2')
    with pytest.raises(RuntimeError, match='requires rollback'):
        supervisor.verify_blue_green_history(result, 'sample', manifest, signed)


@pytest.mark.parametrize('resuming', [True, False])
def test_switch_checks_current_capacity_before_side_effects(monkeypatch, resuming):
    release = object.__new__(ProductionRelease)
    release.manifest = {'schema': 2, 'online_migration': {}, 'migration_catalog': []}
    release.deployment_mode = 'blue-green'
    release.release_id = 'sample'
    release.runner = Mock(assert_configuration_current=Mock())
    release.environment = Mock(direct_route={'target_node': 'racknerd'}, assert_current=Mock())
    release.evidence = {'dual_instance_peak': {}, 'migration_evidence': {'pending': []}}
    release.profile = {'minimum_rack_free_bytes': 100}
    release.stage = Mock()
    release.run_remote = Mock()
    release.remote_gate_consumed = Mock(return_value=False)
    release.blue_green_action = lambda action, fields: ({'resume_phase': 'switch'} if action == 'resume-phase'
                                                       else {'candidate_port': '18081', 'candidate_state': 'absent'})
    backup = backup_fixture()
    release.result = {'history': [{'stage': 'blue_green_baseline_verified'}, {'stage': 'nginx_ingress_applied'},
                                  {'stage': 'backup_verified', 'evidence': backup},
                                  {'stage': 'blue_green_backup_verified', 'evidence': {
                                      'online_backup': 'pass', 'promoted_receipt_sha256': production.promoted_receipt_sha('sample', backup)}}]}
    monkeypatch.setattr(production, 'measure', Mock(return_value={}))
    monkeypatch.setattr(production, 'measure_live_capacity', Mock(return_value={'candidate_port': 18081, 'port_available': 0}))
    monkeypatch.setattr(production, 'dual_instance_budget', Mock(return_value={'additional_disk_bytes': {'docker': 20},
                        'additional_disk_inodes': {'docker': 1}, 'available': {'port': 0}, 'required': {'port': 1}}))
    filesystems = Mock(return_value=[{'sufficient': True}])
    monkeypatch.setattr(production, 'filesystem_peaks', filesystems)
    with pytest.raises(RuntimeError, match='capacity is insufficient'):
        if resuming:
            release.resume_blue_green('continue')
        else:
            release.switch()
    release.run_remote.assert_not_called()
    assert filesystems.call_args.args[2] == {'candidate': {'docker': 20}}


def test_running_candidate_keeps_unproven_peak_and_disk_budget(monkeypatch):
    release = object.__new__(ProductionRelease)
    release.resume_phase = 'switch'
    release.runner = Mock(assert_configuration_current=Mock())
    release.environment = Mock(direct_route={'target_node': 'racknerd'}, assert_current=Mock())
    release.profile = {'minimum_rack_free_bytes': 100}
    release.evidence = {'dual_instance_peak': {}}
    release.stage = Mock()
    release.blue_green_action = Mock(return_value={'candidate_state': 'running', 'candidate_port': '18081', 'capacity_at': '1790000000'})
    monkeypatch.setattr(production, 'measure', Mock(return_value={}))
    monkeypatch.setattr(production, 'measure_live_capacity', Mock(return_value={'candidate_port': 18081, 'port_available': 0}))
    monkeypatch.setattr(production, 'dual_instance_budget', Mock(return_value={
        'additional_disk_bytes': {'docker': 2**30}, 'additional_disk_inodes': {'docker': 1024},
        'available': {'port': 0, 'memory': 2**28}, 'required': {'port': 1, 'memory': 2**30}}))
    filesystems = Mock(return_value=[{'sufficient': True}])
    monkeypatch.setattr(production, 'filesystem_peaks', filesystems)
    with pytest.raises(RuntimeError, match='capacity is insufficient'):
        release.check_blue_green_start_capacity()
    assert filesystems.call_args.args[2] == {'candidate': {'docker': 2**30}}
    assert filesystems.call_args.kwargs['inode_costs'] == {'docker': 1024}
    assert release.stage.call_args.args[1]['required'] == {'port': 0, 'memory': 2**30}


def test_migration_does_not_authorize_start_without_fresh_capacity():
    release = object.__new__(ProductionRelease)
    release.manifest = {'schema': 2, 'online_migration': {}}
    release.deployment_mode = 'blue-green'
    release.active_assets = '/assets'
    release.release_dir = '/release'
    release.stage = Mock()
    release.run_remote = Mock(return_value={'migration_checked': 'true'})
    release.check_blue_green_start_capacity = Mock(side_effect=['1790000000', RuntimeError('capacity changed')])
    with pytest.raises(RuntimeError, match='capacity changed'):
        release.switch()
    assert release.check_blue_green_start_capacity.call_count == 2
    release.run_remote.assert_called_once()
    assert 'BG_PHASE=migrate' in release.run_remote.call_args.args[1]


def shell(body, tmp_path):
    if not shutil.which("bash") or not shutil.which("jq"):
        pytest.skip("Bash and jq are required for Linux release asset tests")
    script = (ROOT / "maintenance/release/blue-green.sh").read_text(encoding="utf-8")
    result = subprocess.run(["bash", "-seu", "-o", "pipefail"], input=script + "\nsync() { :; }\n" + body, text=True,
                            cwd=tmp_path, capture_output=True, timeout=240, env={**os.environ, "LC_ALL": "C"})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_reissue_expired_prefix_binds_both_gates_and_progress(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    steps = [{'filename': 'A', 'checksum': '1'}, {'filename': 'B', 'checksum': '2'}]
    old_image, candidate = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
    previous, successor, other = [f'297-aaaaaaaaaaaa-{number}-deadbeef' for number in (1, 2, 3)]
    for name, identifier, count, created in [('original', previous, 0, 10), ('next', successor, 1, 20),
                                               ('other', other, 1, 20), ('changed', successor, 1, 21), ('gap', successor, 2, 20)]:
        directory = tmp_path / name
        directory.mkdir()
        manifest = dict(release_id=identifier, profile='297', commit_sha='a' * 40, deployment_mode='blue-green',
                        production_current_image_id=old_image, created_at=created, expires_at=created + 10,
                        catalog_sha256='c' * 64, checksum_policy_sha256='d' * 64, online_migration={'steps': steps})
        evidence = dict(production_current_image_id=old_image, candidate_image_id=candidate,
                        migration_evidence={'pending': steps[count:]}, online_migration={'completed_prefix': steps[:count]} if count else {})
        raw = json.dumps(dict(manifest=manifest, evidence=evidence)).encode()
        (directory / 'gate.json').write_bytes(raw)
        (directory / 'gate.sig').write_bytes(key.sign(raw))
        (directory / 'gate.pub').write_bytes(public)
    body = (ROOT / 'maintenance/release/rollback-input.sh').read_text(encoding='utf-8')
    if os.name == 'nt':
        openssl = shutil.which('openssl')
        if not openssl:
            pytest.skip('OpenSSL with Ed25519 support required')
        body += f'\nopenssl() {{ "{Path(openssl).as_posix()}" "$@"; }}\n'
    body += f'\nprevious={previous} next={successor} other={other} old={old_image} new={candidate}\n'
    body += f'digest={hashlib.sha256((tmp_path / "original/gate.json").read_bytes()).hexdigest()}\n'
    assert shell(body + r'''
awk() { echo 'awk: command not found' >&2; return 127; }
if [[ $OSTYPE == msys* ]]; then
  jq() { command jq -b "$@"; }
  stat() { if [[ $2 == '%u:%a:%h' ]]; then echo "$(id -u):444:1"; else echo "$(id -u):755"; fi; }
fi
date() { echo "$now"; }
now=11 state_dir=. active_claim=original
directory=$(pwd -P)/mounted
bg_prepare_restart_dir "$directory" instance "$old"
bind=("$directory" instance "$old" "$new")
bg_arm_restart "${bind[@]}" "$previous" original
authorize=("${bind[@]}" "$previous" "$next" "$digest" 1)
if bg_authorize_successor "${authorize[@]}"; then exit 2; fi
printf 'base|0\n' > pre-migrations.tsv
timeout() { echo "$ledger"; }
ledger='[{"filename":"base","checksum":"0"},{"filename":"B","checksum":"2"}]'
if bg_expired_prefix; then exit 3; fi
ledger='[{"filename":"base","checksum":"0"},{"filename":"A","checksum":"1"}]'
[[ $(bg_expired_prefix) == 1 ]]
now=20
if bg_arm_restart "${bind[@]}" "$previous" original; then exit 4; fi
if (sha256sum() { command sha256sum "$@"; return 1; }; bg_authorize_successor "${authorize[@]}"); then exit 8; fi
if (sha256sum() { printf '%s *-\nextra\n' "$digest"; }; bg_authorize_successor "${authorize[@]}"); then exit 9; fi
if bg_authorize_successor "${bind[@]}" "$previous" "$next" "$(printf '%064d' 0)" 1; then exit 10; fi
[[ ! -e $directory/successor && ! -e $directory/active/progress ]]
bg_authorize_successor "${authorize[@]}"
bg_authorize_successor "${authorize[@]}"
bg_restart_binding "${bind[@]}" "$previous" original
[[ $(cat "$directory/active/progress") == 1 ]]
if bg_arm_restart "${bind[@]}" "$other" other; then exit 5; fi
if bg_arm_restart "${bind[@]}" "$next" gap; then exit 6; fi
if (sha256sum() { command sha256sum "$@"; return 1; }; bg_arm_restart "${bind[@]}" "$next" next); then exit 11; fi
[[ ! -e $directory/accepted ]]
bg_arm_restart "${bind[@]}" "$next" next
bg_arm_restart "${bind[@]}" "$next" next
if bg_arm_restart "${bind[@]}" "$next" changed; then exit 7; fi
bg_confirm_restart "$directory" 2
bg_arm_restart "${bind[@]}" "$next" next
[[ $(cat "$directory/active/progress") == 2 ]]
cmp original/gate.json "$directory/active/gate.json"
complete=$(pwd -P)/complete
now=11
bg_prepare_restart_dir "$complete" instance "$old"
bg_arm_restart "$complete" instance "$old" "$new" "$previous" original
bg_confirm_restart "$complete" 2
bg_arm_restart "$complete" instance "$old" "$new" "$previous" original
[[ $(<"$complete/active/progress") == 2 && ! -e $complete/successor && ! -e $complete/accepted ]]
cmp original/gate.json "$complete/active/gate.json"
echo bound
''', tmp_path) == 'bound'


def test_expired_claim_requires_original_eligible_boot_through_handoff(tmp_path):
    source = (ROOT / 'maintenance/release/blue-green.sh').read_text(encoding='utf-8')
    source = source.replace('/opt/sub2api/releases', '$sandbox/releases').replace('/etc/nginx/conf.d', '$sandbox/nginx')
    assert shell(source + r'''
sandbox=$(pwd -P)
release_id=297-aaaaaaaaaaaa-1-deadbeef successor=297-aaaaaaaaaaaa-2-deadbeef
blue_green_v1=true state_dir=$sandbox/state active_claim=$sandbox/releases/.active-release
release_dir=$sandbox/releases/$release_id assets_dir=$sandbox/assets
active_container=old active_port=18080 active_instance_id=instance active_release_id=current active_slot_file=$sandbox/slot
candidate_image_id=candidate candidate_container=new generation=first
mkdir -p "$state_dir/nginx-ingress-transaction" "$active_claim" "$release_dir/rollback-input" "$assets_dir" nginx
echo '{"evidence":{"production_current_image_id":"original","migration_evidence":{"pending":[{"filename":"A","checksum":"1"},{"filename":"B","checksum":"2"}]}},"manifest":{"online_migration":{"steps":[{"filename":"A","checksum":"1"},{"filename":"B","checksum":"2"}]}}}' > "$active_claim/gate.json"
echo slot > slot
cp slot state/old-slot
touch state/nginx-ingress-transaction/rollback-complete state/nginx-upstream.conf nginx/sub2api-release-upstream.conf
echo original > state/pre-image-id
echo old-id > state/old-container-id
echo "sub2api-migrate-$release_id" > state/bg-migration-container
echo 'base|0' > state/pre-migrations.tsv
echo backup > state/recovery-point.age
(cd state && sha256sum pre-image-id > SHA256SUMS && sha256sum recovery-point.age > recovery-point.age.sha256)
printf '#!/bin/bash\nif [[ -e change ]]; then touch restarted; fi\n' > assets/restore-backup-units.sh
chmod 700 assets/restore-backup-units.sh
stat() { echo 0:600; }
jq() { command jq -b "$@"; }
docker() { case "$*" in 'inspect -f {{.Id}} old') echo old-id ;; 'inspect -f {{.Image}} {{.State.Status}} sub2api-migrate-'*) echo 'candidate exited' ;; 'ps '*) : ;; *) return 1 ;; esac; }
bg_slot_identity() { cat slot; }
bg_probe() { if [[ -e restarted ]]; then generation=second; fi; printf '{"ready":true,"background_ready":true,"boot_id":"%s"}' "$generation"; }
bg_assert_slot_runtime() { [[ $* == 'old instance old-id original running' ]]; }
bg_restart_mount() { :; }
bg_http() { :; }
bg_verify_backup() { :; }
bg_signed_inputs() { :; }
bg_check_restart() { :; }
timeout() { echo '[{"filename":"base","checksum":"0"},{"filename":"A","checksum":"1"}]'; }
bg_authorize_successor() { [[ $8 == 1 && $6 == "$successor" ]] && touch authorized; }
bg_immutable_receipt() { local path=$1; shift 2; printf '%s\n' "$@" > "$path"; }
bg_action eligible >/dev/null
bg_record migration-intent "$release_id" original candidate digest
bg_record armed "$release_id" instance digest
touch restarted
if bg_action eligible >/dev/null; then exit 1; fi
if bg_release_expired "$successor" digest; then exit 2; fi
[[ ! -e authorized && -d $active_claim ]]
rm restarted
touch change
if bg_release_expired "$successor" digest; then exit 3; fi
[[ -e authorized && ! -e $active_claim/successor && -d $active_claim ]]
rm change restarted
bg_release_expired "$successor" digest
printf '%s\n' "$release_id" "$successor" digest 1 | cmp -s - "$release_dir/.expired/successor"
[[ ! -e $active_claim ]]
touch restarted
active_claim=$release_dir/.expired
state_dir=$sandbox/new-state
mkdir "$state_dir"
cp state/old-container-id "$state_dir/old-container-id"
bg_action eligible >/dev/null
bg_same_record eligible instance second
echo transferred
''', tmp_path) == 'transferred'


def test_reissue_disconnect_reuses_same_successor_before_vm(tmp_path, monkeypatch):
    previous, successor, unrelated = [f'297-aaaaaaaaaaaa-{number}-deadbeef' for number in (1, 2, 3)]
    monkeypatch.setattr(supervisor, 'RUN_ROOT', tmp_path)
    monkeypatch.setattr(supervisor, '_runner_exit_proven', lambda runner: True)
    monkeypatch.setattr(supervisor, 'runner_checksum', lambda: 'signed')
    directory = tmp_path / previous
    (directory / 'gate').mkdir(parents=True)
    monkeypatch.setattr('release.vm_lifecycle.load_settings', lambda: None)
    manifest = dict(release_id=previous, deployment_mode='blue-green', commit_sha='a' * 40, profile='297',
                    vm_lifecycle_mode='unmanaged', launch_mode='worker',
                    expires_at=1, online_migration={'steps': ['A', 'B']})
    gate = dict(manifest=manifest, evidence={'candidate_image_id': 'sha256:' + 'c' * 64})
    monkeypatch.setattr(supervisor, 'verify_gate', Mock(return_value=gate))
    release = Mock(side_effect=[ConnectionError, None])
    monkeypatch.setattr(supervisor, '_release_expired_claim', release)
    for name, payload in [('manifest', manifest), ('runner', dict(status='failed', deployment_mode='blue-green', profile='297',
                                                                  runner_sha256='signed', commit='a' * 40)),
                          ('state', dict(stage='vm_validate', status='verified')),
                          ('release-state', dict(stage='production_release', status='blocked_reconciliation')),
                          ('gate/production-result', dict(deployment_mode='blue-green', status='blocked_reconciliation',
                           history=[dict(stage=stage) for stage in ('backup_verified', 'blue_green_backup_verified', 'nginx_ingress_applied', 'migration_and_switch')]))]:
        supervisor._write_json(directory / f'{name}.json', dict(payload, release_id=previous))
    supervisor._write_json(directory / 'gate/gate.json', gate)
    with pytest.raises(ConnectionError):
        supervisor._reissue_blue_green(previous, successor, '297', 'a' * 40)
    assert not (tmp_path / successor).exists()
    target = supervisor._reissue_blue_green(previous, unrelated, '297', 'a' * 40)
    assert target.name == successor and release.call_args_list[0] == release.call_args_list[1]
    assert (directory / 'successor.json').read_bytes() == (target / 'reissue.json').read_bytes()
    with pytest.raises(RuntimeError, match='already exists'):
        supervisor._reissue_blue_green(previous, unrelated, '297', 'a' * 40)


def test_managed_reissue_releases_only_after_proven_remote_handoff(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from release import vm_lifecycle

    directory = tmp_path / '297-aaaaaaaaaaaa-1-deadbeef'
    directory.mkdir()
    settings = SimpleNamespace(identity='vm')
    monkeypatch.setattr(supervisor, 'RUN_ROOT', tmp_path)
    manifest = dict(vm_lifecycle_mode='managed', launch_mode='worker', commit_sha='a' * 40)
    runner = dict(pid=123, process_token='old')
    lease = dict(schema=1, release_id=directory.name, source_commit=manifest['commit_sha'], vm_identity='vm',
                 lease_status='retained', vm_cleanup_status='retained_failure', vm_power_status='running',
                 initially_running=False, vm_started_by_release=True, vm_boot_id='boot', lease_token='b' * 32, **runner)
    monkeypatch.setattr(supervisor, '_runner_exit_proven', lambda runner: True)
    monkeypatch.setattr(vm_lifecycle, 'load_settings', lambda: settings)
    monkeypatch.setattr(vm_lifecycle, '_shared_dir', lambda settings: tmp_path)
    monkeypatch.setattr(vm_lifecycle, 'shared_lock', lambda *args: nullcontext())
    monkeypatch.setattr(vm_lifecycle, '_preserve_running_probe', Mock())
    for name, value in [('runner', runner), ('manifest', manifest), ('vm-lifecycle', lease)]:
        supervisor._write_json(directory / f'{name}.json', value)
    owner = tmp_path / 'owner.json'
    supervisor._write_json(owner, lease)
    with pytest.raises(ConnectionError):
        with supervisor._blue_green_owner(directory, manifest, runner, 'handoff'):
            raise ConnectionError()
    assert vm_lifecycle._read_state(owner) == lease
    for attempt in range(2):
        with supervisor._blue_green_owner(directory, manifest, runner, 'handoff') as complete:
            complete()
    assert vm_lifecycle._read_state(owner)['blue_green_handoff'] == 'handoff'
    assert supervisor._read_json(directory / 'vm-lifecycle.json') == lease
    with pytest.raises(RuntimeError, match='changed'):
        with supervisor._blue_green_owner(directory, manifest, runner, 'other'):
            pytest.fail('unrelated owner accepted')


def test_consumed_cleanup_replay_verifies_encrypted_files_without_refresh(tmp_path):
    source = (ROOT / 'maintenance/release/cleanup-state.sh').read_text(encoding='utf-8')
    source = source.replace('/opt/sub2api/active-app', 'active-app')
    (tmp_path / 'cleanup-state.sh').write_bytes(source.encode())
    assert shell(r'''
mkdir -p release/.consumed/assets state/nginx-ingress-transaction
export RELEASE_DIR=$(pwd -P)/release ACTIVE_CLAIM=$(pwd -P)/release/.consumed
cat > "$ACTIVE_CLAIM/assets/context.sh" <<'SH'
context_profile=297 deployment_mode=downtime active_claim=$ACTIVE_CLAIM state_dir=$(pwd -P)/state
docker() { echo healthy; }
systemctl() { if [[ $1 == is-active ]]; then echo active; else echo enabled; fi; }
stat() { if [[ $2 == %h ]]; then echo 1; else echo root:root:400:1; fi; }
SH
echo container=sub2api > active-app
touch state/nginx-ingress-transaction/applied state/pre-image-id state/plaintext
(cd state && echo encrypted > recovery-point.age && echo result > backup-result && sha256sum recovery-point.age > recovery-point.age.sha256 && sha256sum backup-result > backup-result.sha256)
bash cleanup-state.sh >/dev/null
[[ ! -e state/plaintext && ! -e state/nginx-ingress-transaction ]]
cp "$ACTIVE_CLAIM/plaintext-cleaned" original
bash cleanup-state.sh >/dev/null
cmp "$ACTIVE_CLAIM/plaintext-cleaned" original
touch state/plaintext
if bash cleanup-state.sh >/dev/null; then exit 1; fi
[[ -f state/plaintext ]]
rm state/plaintext
echo corrupt >> state/recovery-point.age
if bash cleanup-state.sh >/dev/null; then exit 1; fi
echo verified
''', tmp_path) == 'verified'


def test_blue_green_consumed_rechecks_online_recovery_point():
    from release.finalization import _retained_recovery_script

    old = 'sha256:' + 'a' * 64
    manifest = dict(release_id='sample', schema=2, deployment_mode='blue-green', online_migration={}, production_current_image_id=old)
    backup = dict(backup_fixture(), pre_switch_image_id=old)
    script = _retained_recovery_script(manifest, backup)
    assert 'backup_attempt_id=sample-1' in script
    with pytest.raises(RuntimeError, match='online recovery point'):
        _retained_recovery_script(manifest, dict(backup, backup_attempt_id='other-1'))


ORDINARY_STOPPED = r'''
state_dir=.
context_profile=297
active_release_id=296-ordinary
release_id=release
candidate_image_id=candidate
runtime='original image started'
stopped='original started finished exited 0'
printf '%s\n' original > old-container-id
printf '%s\n' image > pre-image-id
printf '%s\n' "$runtime" > downtime-stop-intent
printf '%s\n' "$stopped" > downtime-stopped
stat() { echo root:root:600:1; }
realpath() { echo /data; }
docker() { echo no; }
assert_downtime_frozen() { :; }
assert_downtime_storage_idle() { :; }
assert_no_application_writers() { [[ ! -e writer ]]; }
downtime_stop_identity() { cat downtime-stopped; }
downtime_nginx_state() { echo inactive; }
billing_handoff_command() { echo "$1 $2" >> commands; [[ ! -e disconnect ]]; }
if prepare_billing_review; then exit 1; fi
echo original > billing-history
historical=$(sha256sum billing-history | awk '{print $1}')
printf '{"schema":1,"release_id":"release","old_image_id":"image","history_sha256":"%s","historical_quota":"verified","source_id":"external","through":"before","unresolved":0,"reviewer":"operator"}\n' "$historical" > billing-precheck.json
prepare_billing_review
baseline=$(<billing-baseline)
record_billing_state review-required release "$runtime" candidate "$baseline"
record_billing_state fence release "$runtime" ordinary /data always
submit_proof() {
  touch -t 202401010101 billing-request
  echo journal > billing-ledger
  ledger=$(sha256sum billing-ledger | awk '{print $1}')
  printf '{"schema":1,"release_id":"release","stopped":"%s","precheck_sha256":"%s","final_delta":"verified","historical_quota":"verified","deferred_writes":"settled","balance":"verified","unresolved":%s,"ledger_sha256":"%s","reviewer":"operator"}\n' "$stopped" "$baseline" "$1" "$ledger" > billing-audit.json
  { cat billing-request; sha256sum billing-audit.json | awk '{print $1}'; } > billing-reconciliation
}
sleep() { submit_proof 0; }
'''


def test_ordinary_handoff_requires_frozen_audit_and_reverses_after_disconnect(tmp_path):
    source = (ROOT / 'maintenance/release/downtime.sh').read_text(encoding='utf-8')
    assert shell(source + ORDINARY_STOPPED + r'''
touch writer
if assert_legacy_handoff ordinary-to-managed check; then exit 1; fi
rm writer
assert_legacy_handoff ordinary-to-managed check
SECONDS=$((SECONDS+123))
touch disconnect
if assert_legacy_handoff ordinary-to-managed; then exit 1; fi
[[ -f billing-ordinary-to-managed-intent && ! -e billing-ordinary-to-managed-done ]]
rm disconnect
(
  billing_handoff_command() { echo more >> billing-ledger; }
  for direction in ordinary-to-managed managed-to-ordinary; do
    if assert_legacy_handoff "$direction"; then exit 1; fi
    [[ -f billing-$direction-intent && ! -e billing-$direction-done ]]
    echo journal > billing-ledger
  done
)
assert_legacy_handoff managed-to-ordinary
cmp billing-approved billing-managed-to-ordinary-done
if assert_legacy_handoff ordinary-to-managed; then exit 1; fi
echo tampered >> billing-ledger
if assert_legacy_handoff managed-to-ordinary; then exit 1; fi
awk '{print $1}' commands
''', tmp_path) == 'ordinary-to-managed\nmanaged-to-ordinary'


@pytest.mark.parametrize('case', ['missing', 'unresolved', 'deadline', 'late', 'lost', 'changed', 'before_window'])
def test_ordinary_failed_review_never_automatically_reopens_or_migrates(case, tmp_path):
    source = (ROOT / 'maintenance/release/downtime.sh').read_text(encoding='utf-8')
    assert shell(source + ORDINARY_STOPPED + 'case_name=' + case + r'''
sleep() {
  case "$case_name" in
    missing) SECONDS=$((SECONDS+123)) ;;
    unresolved) submit_proof 1 ;;
    deadline) submit_proof 0; SECONDS=$((SECONDS+120)) ;;
    late) submit_proof 0; SECONDS=$((SECONDS+123)) ;;
    lost) return 1 ;;
    changed) submit_proof 0; echo more >> billing-history ;;
  esac
}
if [[ $case_name != before_window ]] && assert_legacy_handoff ordinary-to-managed check; then exit 1; fi
if assert_legacy_handoff managed-to-ordinary; then exit 1; fi
if assert_legacy_handoff ordinary-to-managed check; then exit 1; fi
if [[ $case_name == before_window ]]; then [[ ! -e billing-window ]]; else [[ -e billing-window ]]; fi
[[ -e billing-restore-required && ! -e commands && ! -e billing-approved ]]
echo original > billing-history
submit_proof 0
SECONDS=$((SECONDS+86400))
if assert_legacy_handoff ordinary-to-managed; then exit 1; fi
if assert_legacy_handoff managed-to-ordinary; then exit 1; fi
billing_restore_sha256=$(printf '%064d' 0)
if assert_legacy_handoff managed-to-ordinary; then exit 1; fi
billing_restore_sha256=$(sha256sum billing-reconciliation | awk '{print $1}')
touch writer
if assert_legacy_handoff managed-to-ordinary; then exit 1; fi
rm writer
assert_legacy_handoff managed-to-ordinary
assert_legacy_handoff managed-to-ordinary
if assert_legacy_handoff ordinary-to-managed check; then exit 1; fi
[[ ! -e commands && ! -e billing-approved && $(<billing-restore-approved) == "$billing_restore_sha256" ]]
echo more >> billing-ledger
if assert_legacy_handoff managed-to-ordinary; then exit 1; fi
echo verified
''', tmp_path) == 'verified'


def test_billing_handoff_compose_flags_only_allow_proven_absent_candidate(tmp_path):
    source = (ROOT / 'maintenance/release/downtime.sh').read_text(encoding='utf-8')
    assert shell(source + r'''
state_dir=.
active_container=sub2api
deploy_dir=.
release_id=sample
release_compose_args=()
candidate_image_id=sha256:$(printf '%064d' 1)
proof=$(printf '%064d' 2)
echo original > old-container-id
echo frozen > downtime-stopped
load_release_compose_files() { :; }
record_billing_state() { :; }
downtime_stop_identity() { echo frozen; }
assert_no_application_writers() { :; }
docker() {
  case "$*" in
    'ps '*) if [[ -e candidate ]]; then echo candidate; fi ;;
    'inspect -f {{.Id}} '*) echo original ;;
    'inspect -f {{.HostConfig.RestartPolicy.Name}} '*) echo no ;;
    'image inspect '*) echo "$candidate_image_id" ;;
    'compose '*config*) printf '{"services":{"sub2api":{"image":"%s","volumes":[{"type":"bind","target":"/app/data","source":"%s"}]}}}' "$candidate_image_id" "$source_path" ;;
    'volume inspect -f {{.Mountpoint}} data') echo /data ;;
    'compose '*run*)
      [[ " $* " == *" -v /data:/app/data:rw -e DATA_DIR=/app/data -e SUB2API_BILLING_CANDIDATE_INSTANCE=sample-active -e SUB2API_BILLING_CANDIDATE_NEVER_STARTED=$expected -e SUB2API_BILLING_RECONCILIATION_SHA256=$proof sub2api -billing-handoff-json=$direction "* ]] || return 1
      printf '{"schema":1,"direction":"%s","reconciliation_sha256":"%s","pending_quota":0,"cache_cleared":true}' "$direction" "$proof" ;;
    *) return 1 ;;
  esac
}
expected=
source_path=/other
if billing_handoff_command ordinary-to-managed "$proof" /data; then exit 1; fi
source_path=/data
assert_billing_volume '{"volumes":{"root":{"name":"data"}},"services":{"sub2api":{"volumes":[{"type":"volume","target":"/app/data","source":"root"}]}}}' /data
billing_handoff_command ordinary-to-managed "$proof" /data
touch candidate
if billing_handoff_command managed-to-ordinary "$proof" /data; then exit 1; fi
rm candidate
expected=1
billing_handoff_command managed-to-ordinary "$proof" /data
expected=
touch billing-start-intent
billing_handoff_command managed-to-ordinary "$proof" /data
echo verified
''', tmp_path) == 'verified'


def test_error_thresholds_and_insufficient_baseline(tmp_path):
    assert shell('''
base='{"uptime_seconds":600,"rolling_requests_600s":100,"rolling_errors_5xx_600s":2}'
if bg_bad_window "$base" 49 5; then exit 1; fi
if bg_bad_window "$base" 100 2; then exit 1; fi
if bg_bad_window "$base" 100 3; then exit 1; fi
if bg_bad_window '{"uptime_seconds":599,"rolling_requests_600s":100,"rolling_errors_5xx_600s":0}' 50 2; then exit 1; fi
bg_bad_window "$base" 50 2
echo pass
''', tmp_path) == "pass"


def test_nginx_worker_snapshot_binds_systemd_master_and_rejects_bad_rows(tmp_path):
    context = (ROOT / "maintenance/release/context.sh").read_text(encoding="utf-8")
    count = context[context.index("nginx_draining_worker_count()"):context.index("wait_for_application_drain()")]
    assert shell(count + r'''
blue_green_v1=true
master_pid=90
header=" PID PPID COMMAND"
master=" 90 1 nginx: master process /usr/sbin/nginx -g daemon off;"
active=" 91 90 nginx: worker process"
draining=" 92 90 nginx: worker process is shutting down"
timeout() {
  case "$*" in
    '5 systemctl show --property=MainPID --value nginx') echo "$master_pid"; return "$service_rc" ;;
    '5 ps -ww -p 90 --ppid 90 -o pid,ppid,args') printf '%s\n' "$rows"; return "$ps_rc" ;;
    *) return 97 ;;
  esac
}
service_rc=0 ps_rc=0
valid="$header
$master
$active
$draining"
rows=$valid
[[ $(bg_nginx_workers) == '90 1 91' && $(nginx_draining_worker_count timeout 5) == 1 ]]
for rows in "" "$header" "$header
$master" "$header
$active" "$valid
$master" "$valid
$active" "$valid
 93 77 nginx: worker process" "$valid
 93 90 nginx: worker process is shutting" "$valid
 93 90 unrelated process" "PID PPID ARGS
$master
$active" "$header
$master
 x 90 nginx: worker process"; do
  if nginx_draining_worker_count timeout 5; then exit 1; fi
done
rows=$valid
ps_rc=1
if bg_nginx_workers; then exit 1; fi
ps_rc=0 service_rc=1
if bg_nginx_workers; then exit 1; fi
service_rc=0 master_pid=0
if bg_nginx_workers; then exit 1; fi
echo pass
''', tmp_path) == "pass"


@pytest.mark.parametrize("direction", ["candidate", "rollback"])
def test_nginx_route_fences_old_workers_and_rechecks_same_target_on_resume(tmp_path, direction):
    assert shell("direction=" + direction + "\n" + r'''
state_dir=. release_id=release old_release_id=prior managed_upstream=upstream active_slot_file=slot
old_container=blue candidate_container=green old_port=18080 candidate_port=18081
old_instance_id=old candidate_instance_id=new old_image=original candidate_image_id=next
domain=fixture.invalid direct_ip=127.0.0.1
if [[ $direction == candidate ]]; then
  expected=new ready=false image=next target=18081 previous_port=18080
else
  expected=old ready=true image=original target=18080 previous_port=18081
fi
printf 'server 127.0.0.1:%s;\n' "$previous_port" > upstream
echo original > slot
stat() { echo 0:600; }
docker() { [[ $1 == inspect ]] || return 1; echo "$image healthy"; }
nginx() { [[ $* == -t ]]; }
systemctl() { [[ $* == 'reload nginx' ]] || return 1; reloads=$((reloads+1)); }
sleep() { SECONDS=$((SECONDS+step)); tick=$((tick+1)); }
bg_nginx_workers() {
  if (( reloads == 0 )); then echo '90 0 91 92'
  elif (( reloads == 1 )); then echo '90 1 92 93'
  elif (( tick == 0 )); then echo '90 2 93 94'
  elif (( tick == 1 )); then echo '90 2'
  else echo '90 2 94'; fi
}
bg_http() {
  [[ $2 == "$expected" && $3 == "$ready" ]] || return 1
  [[ $1 != "http://127.0.0.1:$target" ]] || return 0
  [[ $1 == "https://$domain" && "$*" == *"--resolve $domain:443:$direct_ip"* ]] || return 1
  (( tick >= 2 )) || exit 81
  checks=$((checks+1))
  [[ $checks != 2 ]]
}
reloads=0 checks=0 step=31 tick=0
if bg_route "$direction"; then exit 2; fi
[[ $reloads == 1 && $checks == 0 && $(<slot) == original && -e route-switch-intent ]]
[[ -e bg-$direction-reload && ! -e bg-$direction-routed && ! -e route-switched ]]
step=1 tick=0
bg_route "$direction"
[[ $reloads == 2 && $checks == 4 && -e bg-$direction-routed && -e route-switched && ! -e route-switch-intent ]]
grep -Fxq "instance_id=$expected" slot
grep -Fxq "port=$target" slot
echo pass
''', tmp_path) == "pass"


def test_nginx_route_timeout_or_master_change_never_confirms(tmp_path):
    assert shell(r'''
domain=fixture.invalid direct_ip=127.0.0.1 checks=0
sleep() { SECONDS=$((SECONDS+31)); }
bg_nginx_workers() { echo '99 0 92'; }
bg_http() { checks=$((checks+1)); }
if bg_wait_route '90 0 91' new false; then exit 1; fi
[[ $checks == 0 ]]
bg_nginx_workers() { echo '90 0 92'; return 1; }
if bg_wait_route '90 0 91' new false; then exit 1; fi
[[ $checks == 0 ]]
bg_nginx_workers() { echo '90 0 92'; }
if bg_wait_route '90 0 91' new false; then exit 1; fi
[[ $checks == 1 ]]
echo pass
''', tmp_path) == "pass"


def test_drain_requires_three_consecutive_zeros_and_rejects_unknown(tmp_path):
    assert shell('''
state_dir=. release_id=release
bg_receiving_live() { :; }
bg_settlement_receipt() { :; }
sleep() { SECONDS=$((SECONDS+$1)); }
bg_connections() { echo 0; }
nginx_draining_worker_count() { echo 0; }
bg_probe() {
  local pending=0
  if [[ ! -e first ]]; then touch first; elif [[ ! -e second ]]; then touch second; pending=1; fi
  printf '{"draining":true,"inflight_http":0,"inflight_sse":0,"inflight_ws":0,"pending_settlements":%d,"pending_usage_tasks":0,"pending_cache_writes":0,"pending_reservations":0,"pending_durable":0,"settlement_verified":true,"settlement_receipt_sha256":"%064d"}' "$pending" 1
}
SECONDS=0
bg_drain slot old boot
(( SECONDS >= 20 ))
bg_connections() { echo unknown; }
if bg_drain slot new boot; then exit 1; fi
[[ ! -e bg-drained-new ]]
bg_connections() { echo 1; }
sleep() { SECONDS=$((SECONDS+3600)); }
if bg_drain slot other boot; then exit 1; fi
[[ -e bg-drain-other-timeout && ! -e bg-drained-other ]]
echo pass
''', tmp_path) == "pass"


def test_probe_binds_instance_and_boot(tmp_path):
    sample = dict(schema=1, instance_id="slot", boot_id="generation", ready=True, draining=False, billing_managed=True,
                  background_ready=False, background_failed=False, inflight_http=0, inflight_sse=0,
                  pending_usage_tasks=0, pending_cache_writes=0, pending_reservations=0, pending_durable=0, settlement_verified=False,
                  inflight_ws=0, pending_settlements=0, requests_total=12, errors_5xx_total=1,
                  uptime_seconds=610, rolling_requests_600s=10, rolling_errors_5xx_600s=1)
    body = "bg_internal() { echo '" + json.dumps(sample) + "'; }\n"
    result = shell(body + '''
if bg_probe container wrong generation; then exit 1; fi
if bg_probe container slot restarted; then exit 1; fi
bg_probe container slot generation
''', tmp_path)
    assert json.loads(result) == sample
    sample['pending_usage_tasks'] = 1
    assert shell("bg_internal() { echo '" + json.dumps(sample) + "'; }\n" + '''
if bg_probe container slot generation; then exit 1; fi
echo rejected
''', tmp_path) == 'rejected'


def test_bidirectional_stop_retries_bind_drain_round_and_receiver(tmp_path):
    assert shell(r'''
old_container=old candidate_container=new
bg_same_record() { local file="$state_dir/bg-$1"; shift; printf '%s\n' "$@" | cmp -s - "$file"; }
bg_generation() { echo 'image id started 0'; }
bg_receiving_live() { [[ $receiver == stable ]]; }
bg_settlement_receipt() { :; }
bg_probe() { printf '{"draining":true,"settlement_receipt_sha256":"%064d"}\n' 1; }
bg_quiescent() { :; }
bg_connections() { echo 0; }
nginx_draining_worker_count() { echo 0; }
sleep() { SECONDS=$((SECONDS+$1)); }
date() { echo 1790000000; }
timeout() { echo running; }
docker() { [[ $* == 'stop --time -1 id' ]] && touch "$state_dir/stopped"; }
bg_stopped() { [[ -f $state_dir/stopped ]]; }
for slot in old new; do
  state_dir=first-$slot release_id=first receiver=changed
  mkdir "$state_dir"
  bg_record "stop-$slot-intent" 'image id started 0' boot1
  if bg_stop "$slot" "$slot" boot1 image; then exit 1; fi
  [[ ! -e $state_dir/stopped ]]
  receiver=stable
  if bg_drain "$slot" "$slot" boot2; then exit 2; fi
  bg_stop "$slot" "$slot" boot1 image
  [[ -f $state_dir/stopped ]]
  state_dir=second-$slot release_id=second
  mkdir "$state_dir"
  bg_drain "$slot" "$slot" boot2
  bg_record "drain-$slot-intent" second boot2 1789996400
  if bg_drain "$slot" "$slot" boot2; then exit 3; fi
  [[ -f $state_dir/bg-drain-$slot-timeout ]]
  if bg_stop "$slot" "$slot" boot2 image; then exit 4; fi
  [[ ! -e $state_dir/stopped ]]
done
echo pass
''', tmp_path) == 'pass'


def test_stop_refuses_changed_generation_on_both_paths(tmp_path):
    assert shell('''
state_dir=. release_id=sample old_container=old candidate_container=new
bg_generation() { printf 'image id %s 0\\n' "$(cat generation)"; }
bg_drain() { printf '%s\\n' sample A "$(bg_probe)" > "bg-settlements-$2-3"; }
bg_receiving_live() { :; }
bg_settlement_receipt() { :; }
bg_record() { if [[ $1 == stop-*-intent ]]; then echo B > generation; fi; }
bg_probe() { printf '{"draining":true,"inflight_http":0,"inflight_sse":0,"inflight_ws":0,"pending_settlements":0,"pending_cache_writes":0,"pending_usage_tasks":0,"pending_reservations":0,"pending_durable":0,"settlement_verified":true,"settlement_receipt_sha256":"%064d"}' 1; }
bg_connections() { echo 0; }
nginx_draining_worker_count() { echo 0; }
docker() { touch unexpected; }
for slot in old new; do
  echo A > generation
  if bg_stop "$slot" "$slot" A image; then exit 1; fi
  [[ ! -e unexpected ]]
done
echo preserved
''', tmp_path) == 'preserved'


def test_durable_receipt_rechecks_bytes_and_boot_after_exit(tmp_path):
    assert shell(r'''
bg_data_dir() { pwd -P; }
state_dir=. release_id=sample
mkdir -p .sub2api-settlements/slot
path=.sub2api-settlements/slot/receipt.json
printf '%s' '{"schema":1,"instance_id":"slot","boot_id":"A","pending_durable":0,"jobs":{},"accepted":10,"completed":10}' > "$path"
make_sample() {
  printf '{"instance_id":"slot","boot_id":"A","settlement_receipt_sha256":"%s"}' "$(sha256sum "$path" | awk '{print $1}')"
}
sample=$(make_sample)
bg_settlement_receipt old slot A "$sample"
if bg_settlement_receipt old slot B "$sample"; then exit 1; fi
sed -i 's/"completed":10/"completed":9/' "$path"
if bg_settlement_receipt old slot A "$sample"; then exit 1; fi
if bg_settlement_receipt old slot A "$(make_sample)"; then exit 1; fi
sed -i 's/"completed":9/"completed":10/;s/"jobs":{}/"jobs":{"pending":"billing"}/' "$path"
if bg_settlement_receipt old slot A "$(make_sample)"; then exit 1; fi
echo checked
''', tmp_path) == 'checked'


def test_stop_recovery_checks_actual_docker_generation(tmp_path):
    assert shell(r'''
state_dir=. release_id=sample old_container=old candidate_container=new
id=$(printf '%064d' 1)
echo "$id" > old-container-id
printf '%s\n' sample new "$id" > bg-started
bg_same_record() { local file="bg-$1"; shift; printf '%s\n' "$@" | cmp -s - "$file"; }
timeout() { echo "image $id 2026-01-01T00:00:00Z $(cat restart)"; }
docker() { echo 'exited 0 false'; echo 1 > restart; }
bg_settlement_receipt() { :; }
for slot in old new; do
  echo 0 > restart
  bg_record "stop-$slot-intent" "$(bg_generation "$slot" image)" A
  sample=$(printf '{"instance_id":"%s","boot_id":"A","draining":true,"inflight_http":0,"inflight_sse":0,"inflight_ws":0,"pending_settlements":0,"pending_cache_writes":0,"pending_usage_tasks":0,"pending_reservations":0,"pending_durable":0,"settlement_verified":true,"settlement_receipt_sha256":"%064d"}' "$slot" 1)
  for index in 1 2 3; do bg_record "settlements-$slot-$index" sample A "$sample"; done
  if bg_stopped "$slot" "$slot" A image; then exit 1; fi
  [[ $(cat restart) == 1 && ! -e bg-stopped-$slot ]]
  if bg_stopped "$slot" "$slot" A image; then exit 1; fi
done
echo rejected
''', tmp_path) == 'rejected'


def test_reverse_restart_reuses_stopped_slot_before_and_after_interruption(tmp_path):
    assert shell(r'''
state_dir=. release_id=sample old_release_id=prior old_container=old candidate_container=new
old_port=18080 old_instance_id=prior-candidate old_image=image candidate_image_id=other old_boot=first candidate_boot=next
id=$(printf '%064d' 1)
stopped="image $id 2025-12-01T00:00:00Z 0"
bg_same_record() { local file="bg-$1"; shift; printf '%s\n' "$@" | cmp -s - "$file"; }
bg_assert_slot_runtime() { [[ $1 == old && $3 == "$id" && $5 == "$(cat status)" ]]; }
bg_shared_directory() { [[ $2 == new && $3 == prior-candidate ]]; }
bg_restart_mount() { [[ $1 == "$id" && $2 == /opt/sub2api/releases/prior/restart-input && $5 == "$(cat status)" ]]; }
bg_stopped() { bg_record stopped-prior-candidate "$stopped" first; }
bg_restart_proof() { [[ ! -f invalid && $2 == "$id" && $4 == prior ]]; }
bg_generation() { if [[ $(cat status) == exited ]]; then echo "$stopped"; else echo "image $id 2026-01-01T00:00:01Z 0"; fi; }
date() { if [[ $1 == +%s ]]; then echo 1767225600; else command date "$@"; fi; }
docker() {
  if [[ $1 == inspect ]]; then cat status; return; fi
  [[ $1 == start && $2 == "$id" && ! -e before ]] || return 1
  echo started >> starts
  echo running > status
  return 1
}
bg_slot_identity() { :; }
bg_probe() { printf '{"ready":true,"background_ready":true,"boot_id":"%s"}\n' "${current_boot:-second}"; }
bg_record stop-prior-candidate-intent "$stopped" first
bg_record drained-prior-candidate first 30
echo exited > status
touch invalid
if bg_restart_old "$id"; then exit 1; fi
[[ ! -e bg-restart-intent && ! -e starts ]]
rm invalid
touch before
if bg_restart_old "$id"; then exit 1; fi
[[ -e bg-restart-intent && ! -e starts ]]
rm before
if bg_restart_old "$id"; then exit 1; fi
[[ ! -e bg-restarted && $(cat status) == running ]]
bg_restart_old "$id"
[[ $old_boot == second && $(cat starts) == started ]]
old_boot=first
if current_boot=third bg_restart_old "$id"; then exit 1; fi
bg_restart_old "$id"
[[ $old_boot == second && $(cat starts) == started ]]
echo checked
''', tmp_path) == 'checked'


def test_candidate_launch_reconciles_lost_receipt_without_extending_deadline(tmp_path):
    assert shell(r'''
state_dir=. active_claim=. release_dir=. release_id=sample blue_green_v1=true
candidate_container=green candidate_port=18081 candidate_image_id=image candidate_instance_id=sample-candidate
active_container=blue active_instance_id=old
id=$(printf '%064d' 1)
nonce=00000000-0000-0000-0000-000000000001
echo signed > gate.json
digest=$(sha256sum gate.json | awk '{print $1}')
epoch=1767225600
fake_clock=$((epoch+10))
date() { if [[ $1 == +%s ]]; then echo "$fake_clock"; else command date "$@"; fi; }
bg_same_record() { local file="bg-$1"; shift; printf '%s\n' "$@" | cmp -s - "$file"; }
bg_shared_directory() { [[ $1 == blue && $2 == green && $3 == old ]]; }
bg_restart_mount() { [[ $1 == green && $2 == ./restart-input && $3 == sample-candidate && $4 == image ]]; }
docker() { echo "$id"; }
timeout() {
  printf '[{"Id":"%s","Image":"image","RestartCount":%s,"Created":"2026-01-01T00:00:01Z","State":{"StartedAt":"2026-01-01T00:00:02Z","Status":"running","FinishedAt":"0001-01-01T00:00:00Z"},"Config":{"Labels":{"sub2api.launch":"%s"}}}]\n' "$id" "${restarts:-0}" "$nonce"
}
bg_record start-intent sample image green 18081
if bg_action start-state >/dev/null 2>&1; then exit 1; fi
bg_record launch sample "$digest" "$nonce" "$epoch"
bg_action start-state | grep -Fx candidate_state=running
[[ ! -e bg-started && ! -e bg-candidate-boot ]]
bg_record started sample green "$id"
bg_attest_launch "$id"
if restarts=1 bg_attest_launch "$id"; then exit 1; fi
if nonce=other bg_attest_launch "$id"; then exit 1; fi
fake_clock=$((epoch+180))
if bg_attest_launch "$id"; then exit 1; fi
if bg_ready green sample-candidate 18081 image "$epoch"; then exit 1; fi
bg_record candidate-boot same
bg_attest_launch "$id"
echo changed >> gate.json
if bg_attest_launch "$id"; then exit 1; fi
''', tmp_path) == 'candidate_state=running'


def test_candidate_readiness_never_counts_a_failed_static_asset(tmp_path):
    assert shell('''
timeout() { echo 'image healthy'; }
bg_probe() { echo '{"ready":true,"background_ready":false,"background_failed":false,"draining":false,"boot_id":"test"}'; }
bg_http() { return 0; }
asset_checks=0
bg_assets() { asset_checks=$((asset_checks+1)); (( asset_checks != 2 )); }
sleep() { SECONDS=$((SECONDS+$1)); }
SECONDS=0
bg_ready slot new 18081 image
(( asset_checks == 5 ))
bg_assets() { return 1; }
sleep() { SECONDS=$((SECONDS+180)); }
if bg_ready slot new 18081 image; then exit 1; fi
''', tmp_path) == "test"

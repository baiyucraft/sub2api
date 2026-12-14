"""Offline controls for the single-worker downtime entry and signed assets."""
import argparse
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest import mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
ASSETS = SCRIPTS / 'maintenance/release'
sys.path.insert(0, str(SCRIPTS))
from release import cli, deploy_config, finalization, observer, production, supervisor
from release.production_snapshot import snapshot_sha256


def test_entry_reuses_contract_and_one_worker(monkeypatch, tmp_path):
    head = 'a' * 40
    monkeypatch.setattr(cli, '_git_output', lambda *args, **kwargs: head + '\n')
    monkeypatch.setattr(cli, 'pin_deployment_environment', mock.Mock())
    start = mock.Mock(return_value='fixture')
    follow = mock.Mock(return_value=0)
    monkeypatch.setattr(observer, 'start', start)
    monkeypatch.setattr(observer, 'follow', follow)
    monkeypatch.setattr(sys, 'argv', ['release.py', 'deploy-downtime'])
    cli.main()
    start.assert_called_once()
    follow.assert_called_once()
    args = start.call_args.args[0]
    assert (args.profile, args.commit, args.deployment_mode, args.recovery_gate_mode) == (cli.CURRENT_RELEASE_PROFILE, head, 'downtime', 'auto')
    config = tmp_path / 'config.json'
    config.write_text(json.dumps(dict(schema=1, profile=args.profile, commit='b' * 40, mode='downtime')))
    sys.argv[1:] = deploy_config.prepare_arguments(['deploy-downtime', '--config', str(config)], tmp_path)
    with pytest.raises(RuntimeError, match='HEAD'):
        cli.main()
    sys.argv[1:] = ['deploy-downtime', '--mode', 'blue-green']
    with pytest.raises(SystemExit):
        cli.main()
    start.assert_called_once()


def test_resume_and_rollback_never_start_worker(monkeypatch):
    monkeypatch.setattr(cli, 'pin_deployment_environment', mock.Mock())
    with mock.patch.object(observer, 'start') as start, mock.patch.object(observer, 'follow', return_value=0) as follow, \
            mock.patch.object(supervisor, 'reconcile') as reconcile:
        monkeypatch.setattr(sys, 'argv', ['release.py', 'resume', 'fixture'])
        cli.main()
        assert follow.call_args.args[0].release_id == 'fixture'
        sys.argv[1:] = ['rollback', 'fixture', '--mode', 'recover']
        cli.main()
        assert reconcile.call_args.args[0].mode == 'recover'
        start.assert_not_called()


def test_worker_doctor_must_match_target(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, 'RUN_ROOT', tmp_path)
    monkeypatch.setattr(cli, '_event_logger', mock.Mock())
    args = argparse.Namespace(profile=cli.CURRENT_RELEASE_PROFILE, commit='a' * 40, deployment_mode='downtime', release_id='fixture')
    doctor = mock.Mock(profile={'name': args.profile}, commit='b' * 40)
    with pytest.raises(RuntimeError, match='doctor does not match'):
        cli.deploy(args, acquire_lock=False, local_doctor=doctor)
    doctor._ssh.assert_not_called()
    doctor.commit = args.commit
    doctor._ssh.side_effect = RuntimeError('offline boundary')
    with pytest.raises(RuntimeError, match='offline boundary'):
        cli.deploy(args, acquire_lock=False, local_doctor=doctor)
    doctor.run.assert_not_called()


def test_one_preflight_compares_snapshot_and_candidate():
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.stage = mock.Mock()
    release.release_dir, release.active_assets = '/fixture', '/assets'
    release.profile = {'minimum_rack_free_bytes': 1}
    release.manifest = {'migration_catalog': []}
    image = 'sha256:' + 'a' * 64
    snapshot = dict(current_image_id=image, production_current_commit_sha='a' * 40, schema_migrations=[])
    release.evidence = dict(production_current_image_id=image, production_snapshot_sha256=snapshot_sha256(snapshot),
                            migration_evidence={'pending': []})
    plan = dict(conflicts=[], existing_checksums_verified=True, pending=[], existing=[], catalog_sha256='c', checksum_policy_sha256='p')
    values = dict(preflight='pass', snapshot_b64=base64.b64encode(json.dumps(snapshot).encode()).decode(),
                  pre_switch_image_id=image, migration_pending_count='0', migration_status='verified',
                  candidate_pending_names='', candidate_pending_checksums='', candidate_catalog_sha256='c',
                  candidate_checksum_policy_sha256='p', candidate_plan_pending_count='0')
    release.run_remote = mock.Mock(return_value=values)
    with mock.patch.object(production, 'plan_migrations', return_value=plan):
        release.preflight_v2()
        release.run_remote.assert_called_once()
        assert 'snapshot_b64' in release.run_remote.call_args.args[2]
        values['candidate_pending_names'] = 'other.sql'
        with pytest.raises(RuntimeError, match='candidate pending migration names'):
            release.preflight_v2()
        release.evidence['production_snapshot_sha256'] = 'stale'
        with pytest.raises(RuntimeError, match='snapshot differs'):
            release.preflight_v2()


def test_frozen_receipt_and_historical_format_are_distinct():
    manifest = dict(release_id='fixture', deployment_mode='downtime', release_asset_sha256={})
    backup = dict(artifact='a.tar.age', transport_artifact='b.tar.age', artifact_size='1',
                  artifact_sha256='e' * 64, release_sha256='e' * 64, pre_switch_image_id='sha256:' + 'a' * 64,
                  traffic_preserved='true', redis_backup_mode='rdb', no_restart_path_proven='true', local_restore_point_ready='true')
    assert 'traffic_preserved=true' in finalization._retained_recovery_script(manifest, backup)
    manifest['release_asset_sha256']['.agents/skills/sub2api-production-deploy/scripts/maintenance/release/downtime.sh'] = 'f' * 64
    with pytest.raises(RuntimeError, match='incomplete'):
        finalization._retained_recovery_script(manifest, backup)
    backup['writes_frozen'] = backup.pop('traffic_preserved')
    assert 'writes_frozen=true' in finalization._retained_recovery_script(manifest, backup)


def test_interrupted_downtime_rechecks_exit_before_any_mutation():
    with mock.patch.object(supervisor, '_inspect_reconciliation', return_value={'decision': 'runner_active'}), \
            mock.patch.object(supervisor, 'SSHRunner') as ssh, pytest.raises(RuntimeError, match='no longer eligible'):
        supervisor._resume_interrupted_downtime('fixture')
    ssh.assert_not_called()


@pytest.mark.parametrize('case', ['ok', 'wrong_runner', 'wrong_image', 'stderr', 'applied', 'unproven_exit',
                                  'cleaned', 'archived', 'unproven_before_migration', 'checkpoint'])
def test_interrupted_downtime_requires_signed_identity_and_independent_proof(tmp_path, monkeypatch, case):
    monkeypatch.setattr(supervisor, 'RUN_ROOT', tmp_path)
    identifier = '294-aaaaaaaaaaaa-1-deadbeef'
    run = tmp_path / identifier
    gate = run / 'gate'
    gate.mkdir(parents=True)
    candidate, baseline = 'sha256:' + 'c' * 64, 'sha256:' + 'b' * 64
    manifest = dict(release_id=identifier, commit_sha='a' * 40, profile='294', deployment_mode='downtime',
                    runner_sha256='e' * 64, profile_contract_sha256='1' * 64,
                    release_asset_sha256={'.agents/skills/sub2api-production-deploy/scripts/maintenance/release/downtime.sh': '2' * 64})
    document = dict(manifest=manifest, evidence=dict(candidate_image_id=candidate, production_current_image_id=baseline,
                                                     candidate_archive_sha256='d' * 64))
    runner = dict(release_id=identifier, profile='294', deployment_mode='downtime', status='running', exit_code=None,
                  process_token='original', pid=123, terminal_receipt_schema=1, runner_sha256=manifest['runner_sha256'],
                  commit='f' * 40 if case == 'wrong_runner' else manifest['commit_sha'])
    supervisor._write_json(run / 'manifest.json', manifest)
    supervisor._write_json(run / 'runner.json', runner)
    supervisor._write_json(run / 'state.json', dict(release_id=identifier, status='verified', stage='vm_validate'))
    supervisor._write_json(gate / 'production-result.json', dict(release_id=identifier, history=[{'stage': 'freeze'}]))
    supervisor._write_json(gate / 'gate.json', document)
    (gate / 'gate.sig').write_bytes(b'fixture')
    monkeypatch.setattr(supervisor, 'verify_gate', mock.Mock(return_value=document))
    monkeypatch.setattr(supervisor, 'assert_release_allowed', mock.Mock())
    monkeypatch.setattr(supervisor, '_process_token', lambda pid: 'original' if case == 'unproven_exit' else 'other')
    remote = dict(active_claim='matching', state_present='true', consumed='false', recovered='false', downtime_resume_state='absent',
                  ingress_transaction='applied' if case == 'applied' else 'absent', plaintext_cleaned='false',
                  route_started='false', migration_started='false', candidate_exists='false', running_image_id=baseline,
                  nginx_active='false', app_health='unhealthy', backup_timer_enabled='false')
    if case in {'archived', 'cleaned'}:
        remote.update(downtime_resume_state='cleaned', app_health='healthy', backup_timer_enabled='true', nginx_active='true',
                      active_claim='absent' if case == 'archived' else 'matching',
                      recovered='true' if case == 'archived' else 'false', plaintext_cleaned='true')
    if case == 'unproven_before_migration':
        remote.update(ingress_transaction='unsafe')
    if case == 'checkpoint':
        remote.update(downtime_resume_state='coordinated', plaintext_cleaned='true')
    proof = dict.fromkeys(production.RECOVERED_CLAIM_FIELDS, 'true')
    proof.update(application_health='pass', running_image_id='sha256:' + 'f' * 64 if case == 'wrong_image' else baseline)
    ssh = mock.Mock()
    monkeypatch.setattr(supervisor, 'SSHRunner', lambda: ssh)
    done = {'release_claim_reconciled': 'true'}
    result = supervisor.UnexpectedRemoteStderr('fixture', done) if case == 'stderr' else mock.Mock(values=done)
    responses = [mock.Mock(values=remote), mock.Mock(values=remote)]
    if case != 'archived':
        responses.append(result)
    ssh.run.side_effect = [*responses, mock.Mock(values=proof)]
    args = argparse.Namespace(release_id=identifier, mode='recover')
    if case in {'unproven_before_migration', 'checkpoint'}:
        inspection = supervisor._inspect_reconciliation(identifier)
        assert inspection['decision'] == ('blocked' if case == 'unproven_before_migration' else 'coordinated_restore_required')
        assert ssh.run.call_count == 1
        return
    if case in {'wrong_runner', 'unproven_exit', 'wrong_image'}:
        with pytest.raises(RuntimeError):
            supervisor.reconcile(args)
        if case != 'wrong_image':
            assert all('resume-old.sh' not in call.args[1] for call in ssh.run.call_args_list)
        assert supervisor._read_json(run / 'runner.json') == runner
        return
    supervisor.reconcile(args)
    script = ssh.run.call_args_list[2].args[1]
    if case in {'archived', 'cleaned'}:
        assert 'assets/resume-old.sh >/dev/null' not in script
        assert ('assets/reconcile.sh' in script) == (case == 'cleaned')
    else:
        assert script.index('flock -n 8') < script.index('sha256sum --strict') < script.index('assets/resume-old.sh')
        assert script.index('assets/restore-backup-units.sh >/dev/null') < script.index('assets/cleanup-state.sh') < script.index('assets/reconcile.sh')
        assert ('assets/rollback-nginx-ingress.sh' in script) == (case == 'applied')
        assert 'profile-contract.json' in script and 'assets/downtime.sh' in script
    assert ssh.run.call_count == (3 if case == 'archived' else 4)
    saved, raw = supervisor._json_snapshot(run / 'runner.json', required=True)
    assert saved['status'] == 'recovered' and saved['interrupted_runner'] == runner and saved['exit_code'] == 1
    supervisor.require_terminal_receipt(run, saved, raw)
    if case == 'ok':
        ssh.run.side_effect = [mock.Mock(values=proof), mock.Mock(values={**proof, 'running_image_id': 'sha256:' + 'e' * 64})]
        assert supervisor.recovered_result_view(identifier)['running_image_id'] == baseline
        with pytest.raises(RuntimeError, match='running_image_id'):
            supervisor.recovered_result_view(identifier)


def test_terminal_evidence_requires_freeze_then_backup_then_migration(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, 'RUN_ROOT', tmp_path)
    identifier = '294-aaaaaaaaaaaa-1-deadbeef'
    run = tmp_path / identifier
    (run / 'gate').mkdir(parents=True)
    manifest = dict(release_id=identifier, profile='294', deployment_mode='downtime', release_asset_sha256={
        '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/downtime.sh': 'a' * 64})
    candidate = 'sha256:' + 'b' * 64
    gate = dict(manifest=manifest, evidence=dict(candidate_image_id=candidate))
    monkeypatch.setattr(supervisor, 'verify_gate', mock.Mock(return_value=gate))
    supervisor._write_json(run / 'manifest.json', manifest)
    supervisor._write_json(run / 'state.json', dict(stage='vm_validate', status='verified'))
    supervisor._write_json(run / 'release-state.json', dict(stage='production_release', status='verified'))
    stages = ['freeze', 'release_state_captured', 'backup', 'backup_verified', 'migration_and_switch', 'public_route_verification']
    receipts = {'release_state_captured', 'backup_verified'}
    history = [dict(stage=stage, evidence={'writes_frozen': 'true'} if stage in receipts else {}) for stage in stages]
    history.append(dict(stage='production_verified', evidence=dict(
        direct_health='pass', direct_route_health='pass', direct_streaming='not_checked', dmit_route_health='pass',
        dmit_streaming='not_checked', canary_usage_recorded='not_checked', real_client_ip='not_checked', final_health='pass',
        dmit_final_health='pass', gate_consumed='true', plaintext_state_removed='true', backup_units_restored='true',
        nginx_ingress_policy='pass', running_image_id=candidate)))

    def verify():
        supervisor._write_json(run / 'gate/production-result.json', dict(status='verified', stage='production_verified', history=history))
        return supervisor._verified_evidence_view(identifier)

    assert verify()['status'] == 'verified'
    history[1], history[2] = history[2], history[1]
    with pytest.raises(RuntimeError, match='ordering'):
        verify()
    history[1], history[2] = history[2], history[1]
    history[3]['evidence'] = {'traffic_preserved': 'true'}
    with pytest.raises(RuntimeError, match='freeze evidence'):
        verify()


def test_freeze_before_dump_and_verified_point_before_migration():
    backup = (ASSETS / 'backup.sh').read_text()
    switch = (ASSETS / 'switch.sh').read_text()
    expose = (ASSETS / 'expose.sh').read_text()
    assert backup.index('assert_downtime_frozen') < backup.index('pg_dump -U') < backup.index('redis_command --rdb')
    assert backup.index('redis_command --rdb') < backup.rindex('assert_downtime_frozen') < backup.index('backup_stage=commit_result')
    assert switch.index('assert_downtime_point') < switch.index('mark_switch_stage migration_started')
    assert switch.index('  begin_migration\n') < switch.index('--migration-apply-plan-json')
    assert expose.index('"$state_dir/route-switch-intent"') < expose.index('systemctl start nginx')
    restore = (ASSETS / 'restore.sh').read_text()
    assert restore.index('assert_frozen_backup_receipt') < restore.index('recovery_checkpoint_init')
    assert restore.index('assert_no_application_writers') < restore.index('dropdb --if-exists')


def run_shell(tmp_path, script, *args):
    git_bash = Path('C:/Program Files/Git/bin/bash.exe')
    bash = str(git_bash) if git_bash.is_file() else shutil.which('bash')
    if not bash:
        pytest.skip('Bash required')
    source = (ASSETS / 'downtime.sh').read_text()
    return subprocess.run([bash, '--noprofile', '--norc', '-s', '--', *args], input='set -Eeuo pipefail\n' + source + '\n' + script,
                          cwd=tmp_path, capture_output=True, text=True, timeout=15,
                          env={k: v for k, v in os.environ.items() if k not in {'ENV', 'BASH_ENV', 'SHELLOPTS'}})


@pytest.mark.parametrize('mode,count', [('host', '1'), ('bridge', '2'), ('broken', '')])
def test_drain_counts_established_connections_on_actual_listener(tmp_path, mode, count):
    context = (ASSETS / 'context.sh').read_text()
    helper = context[context.index('application_connection_count()'):context.index('critical_startup_log_count()')]
    result = run_shell(tmp_path, helper + r'''
fixture_mode=$1 active_container=sub2api active_port=18080
printf 'sl local_address rem_address st\n0: 00000000:46A0 00000000:0000 01\n1: 00000000:1F90 00000000:0000 01\n' > tcp
printf 'sl local_address rem_address st\n0: 00000000:46A0 00000000:0000 0A\n1: 00000000:1F90 00000000:0000 01\n' > tcp6
if [[ $fixture_mode == broken ]]; then printf 'bad\n' > tcp6; fi
docker() {
  if [[ $1 == inspect ]]; then printf '%s\n' "$fixture_mode"; return; fi
  [[ $1 == exec && $2 == sub2api && $3 == awk ]] || return 1
  awk "$4" "$5" "$6" tcp tcp6
}
application_connection_count sub2api
''', mode)
    assert (result.returncode == 0) == bool(count), result.stderr
    assert result.stdout.strip() == count


@pytest.mark.parametrize('drain', ['0', 'unknown', 'timeout', '1'])
def test_graceful_drain_requires_positive_proof(tmp_path, drain):
    result = run_shell(tmp_path, r'''
state_dir=. release_id=fixture active_container=sub2api result=$1
assert_downtime_baseline() { return 0; }
nginx() { [[ $* == '-s quit' ]] && touch quit; }
wait_for_application_drain() { [[ -f quit ]] && printf '%s\n' "$result"; }
sub2api_required_systemctl() { printf 'inactive\n'; }
drain_downtime_ingress
printf 'drained\n'
''', drain)
    assert (result.returncode == 0) == (drain == '0'), result.stderr
    assert ('drained' in result.stdout) == (drain == '0')


@pytest.mark.parametrize('failure', ['none', 'restart', 'active', 'ps', 'pg', 'redis', 'checksum', 'marker'])
def test_migration_guard_rejects_drift_or_unreadable_probes(tmp_path, failure):
    result = run_shell(tmp_path, r'''
state_dir=. release_id=fixture active_container=sub2api candidate_image_id=candidate failure=$1
assert_downtime_baseline() { return 0; }
release_redis_password() { printf 'fixture\n'; }
sub2api_required_systemctl() { if [[ $failure == active ]]; then printf active; else printf inactive; fi; }
docker() {
  case "$1:$2" in
    inspect:-f) printf '%064d start end exited 0\n' 1 ;;
    ps:-q) [[ $failure != ps ]] ;;
    exec:sub2api-postgres) printf '0\n'; [[ $failure != pg ]] ;;
    exec:-i) read -r value; printf 'id=1\n'; [[ $failure != redis ]] ;;
    *) return 88 ;;
  esac
}
downtime_stop_identity > downtime-stopped
if [[ $failure == restart ]]; then printf 'other' > downtime-stopped; fi
printf 'old\n' > pre-image-id
mkdir metadata
printf 'release_id=fixture\ncandidate_image_id=candidate\npre_switch_image_id=old\nwrites_frozen=true\nredis_backup_mode=rdb\n' > metadata/manifest.txt
tar -cf recovery-point.tar ./metadata/manifest.txt
printf 'encrypted' > recovery-point.age
digest=$(sha256sum recovery-point.age | awk '{print $1}')
printf 'artifact_sha256=%s\nwrites_frozen=true\nno_restart_path_proven=true\nlocal_restore_point_ready=true\nredis_backup_mode=rdb\n' "$digest" > backup-result
if [[ $failure == marker ]]; then printf 'wrong\n' > backup-result; fi
for file in recovery-point.tar recovery-point.age backup-result; do
  sha256sum "$file" | awk -v file="$file" '{print $1 "  " file}' > "$file.sha256"
done
if [[ $failure == checksum ]]; then printf 'drift' >> recovery-point.tar; fi
printf 'ready\n'
assert_downtime_point
printf 'allowed\n'
''', failure)
    assert 'ready' in result.stdout, result.stderr
    assert (result.returncode == 0) == (failure == 'none'), result.stderr
    assert ('allowed' in result.stdout) == (failure == 'none')

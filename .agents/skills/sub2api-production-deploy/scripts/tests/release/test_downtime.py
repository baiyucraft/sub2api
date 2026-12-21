"""Offline controls for the single-worker downtime entry and signed assets."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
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
        sys.argv[1:] = ['rollback', 'fixture', '--mode', 'coordinated-recover']
        with pytest.raises(SystemExit):
            cli.main()
        reconcile.assert_called_once()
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


def online_values(identifier='fixture'):
    return dict(artifact='a.tar.age', transport_artifact='b.tar.age', artifact_size='1', artifact_sha256='e' * 64,
                traffic_preserved='true', redis_backup_mode='rdb', no_restart_path_proven='true', local_restore_point_ready='true',
                **production.ONLINE_METADATA, redis_started_at='20261214T080000Z', postgres_snapshot_at='20261214T080001Z',
                files_copied_at='20261214T080002Z', backup_completed_at='20261214T080003Z', backup_attempt_id=identifier + '-1')


@pytest.mark.parametrize('case', ['lost_reply', 'retry', 'stale', 'promotion_error'])
def test_online_receipt_retry_before_stop(case):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.release_id, release.deployment_mode, release.manifest = 'fixture', 'downtime', {}
    release.release_dir, release.active_assets, release.state_dir = '/test', '/assets', '/state'
    release.gate_dir, release.stage, release.runner = Path('fixture'), mock.Mock(), mock.Mock()
    release.profile = {'minimum_backup_free_bytes': 1}
    release.environment = mock.Mock(servers={'backup': {'host': 'fixture'}}, deployment={
        'backup_upload': dict(node='backup', user='fixture', port=22, key_path='/fixture')})
    values = online_values()
    responses = [RuntimeError('lost reply')]
    if case in {'retry', 'stale'}:
        responses += [RuntimeError('no receipt'), dict(backup_failure_stage='upload', backup_failure_exit_code='1')]
        if case == 'retry':
            values['backup_attempt_id'] = 'fixture-2'
    promotion = dict(backup_promotion='verified', release_artifact='fixture', release_sha256='e' * 64, release_free_bytes='2')
    if case == 'promotion_error':
        promotion['release_sha256'] = 'd' * 64
    release.run_remote = mock.Mock(side_effect=[*responses, values, promotion, {'cleanup': 'true'}])
    with mock.patch.object(production, 'ensure_backup_capacity'), mock.patch.object(production.time, 'sleep'):
        if case in {'stale', 'promotion_error'}:
            with pytest.raises(RuntimeError, match='attempt differs|checksum differs'):
                release.backup()
            assert 'backup_verified' not in [call.args[0] for call in release.stage.call_args_list]
            return
        release.backup()
    assert 'test "$required_observed" = 19' in release.run_remote.call_args_list[1].args[1]
    assert release.stage.call_args.args == ('backup_verified', {**values, **promotion})


@pytest.mark.parametrize('change', ['none', 'stale_attempt', 'wrong_release', 'lost_promotion', 'inverted', 'claim_frozen', 'wrong_sha'])
def test_online_receipt_bound_to_stop_and_promotion(change):
    values = dict(online_values(), release_artifact='fixture', backup_promotion='verified', release_sha256='e' * 64)
    digest = production.promoted_receipt_sha('fixture', values)
    stop = dict(writes_frozen='true', outbox_checkpoint='true', promoted_receipt_sha256=digest,
                drain_started_at='20261214T080004Z', stopped_at='20261214T080005Z')
    if change == 'none':
        assert production.promoted_receipt_sha('fixture', values, stop) == digest
        release = production.ProductionRelease.__new__(production.ProductionRelease)
        release.release_id, release.release_dir, release.active_assets = 'fixture', '/fixture', '/assets'
        release.backup_values, release.run_remote, release.stage = values, mock.Mock(return_value=stop), mock.Mock()
        release.stop_downtime()
        assert release.stage.call_args_list[0] == mock.call('downtime_draining', timeout=1200)
        assert release.run_remote.call_args.kwargs['timeout'] == 1200
        manifest = dict(release_id='fixture', deployment_mode='downtime', release_asset_sha256={
            '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/stop-downtime.sh': 'a' * 64})
        values.update(stop, pre_switch_image_id='sha256:' + 'a' * 64)
        assert digest in finalization._retained_recovery_script(manifest, values)
        return
    if change == 'stale_attempt': values['backup_attempt_id'] = 'fixture-2'
    if change == 'wrong_release': values['release_artifact'] = 'other'
    if change == 'lost_promotion': values.pop('backup_promotion')
    if change == 'inverted': stop['drain_started_at'] = '20261214T080000Z'
    if change == 'claim_frozen': values['writes_frozen'] = 'true'
    if change == 'wrong_sha': stop['promoted_receipt_sha256'] = 'f' * 64
    with pytest.raises(RuntimeError):
        production.promoted_receipt_sha('fixture', values, stop)


@pytest.mark.parametrize('case', ['online_failure', 'empty', 'partial', 'unknown', 'exposed', 'start_failed',
                                  'early', 'early_bad', 'published', 'missing', 'extra', 'published_bad'])
def test_live_data_recovery_never_stages_database_restore(case, tmp_path):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.deployment_mode, release.mask_intent, release.units_masked = 'downtime', True, True
    release.profile = dict(public_domain='fixture.test', direct_public_ip='192.0.2.1')
    release.migration_started = case not in {'online_failure', 'early', 'early_bad', 'published'}
    release.route_switch_attempted = case == 'exposed'
    release.stage, release.result = mock.Mock(), {}
    release.release_dir, release.active_assets, release.state_dir = '/test', '/assets', '/state'
    release.release_id, release.image_id, release.gate_dir = 'fixture', 'candidate', Path('fixture')
    release.manifest = dict(schema=2, deployment_mode='downtime', release_asset_sha256={
        '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/stop-downtime.sh': 'a' * 64})
    release.evidence = dict(production_current_image_id='old', migration_evidence={'pending': ['sql'] if case == 'partial' else []})
    release.remote_migration_committed = mock.Mock(return_value=None if case == 'unknown' else True)
    release.remote_units_masked = mock.Mock(return_value=True)
    release.restore_backup_units = mock.Mock(return_value={'backup_units_restored': 'true'})
    release.run_remote = mock.Mock(side_effect=[RuntimeError('start failed') if case == 'start_failed' else
                                  dict(old_application_resumed='true', running_image_id='old'), {}, {}, {}])
    if case in {'early', 'early_bad', 'published', 'missing', 'extra', 'published_bad'}:
        from test_ssh_output import FakeClient
        from test_freeze_recovery import shell

        release.migration_started = False
        release.manifest.update(release_id=release.release_id)
        for name in ('downtime.sh', 'freeze-recovery.sh'):
            release.manifest['release_asset_sha256']['.agents/skills/sub2api-production-deploy/scripts/maintenance/release/' + name] = 'a' * 64
        runner = object.__new__(production.SSHRunner)
        responses = iter([dict(old_application_resumed='true', running_image_id='old'), {}, {}, {}])

        def parse_receipt(host, script, fields, timeout=300):
            if 'freeze_published' not in fields:
                return next(responses)
            if case.startswith('published'):
                (tmp_path / 'freeze-published').touch()
            stub = r'''
assets/cleanup-state.sh() {
  [[ $FREEZE_RECOVERY_ONLY == true ]]
  printf '%s\n' backup_units_restored=true running_image_id=old plaintext_state_removed=true state_cleanup=removed
}
assets/reconcile.sh() { echo release_claim_reconciled=true; }
'''
            result = shell(tmp_path, stub + script[script.index('if test -f freeze-published'):], require_jq=False)
            assert result.returncode == 0, result.stderr
            output = result.stdout
            if case == 'missing': output = output.replace('running_image_id=old\n', '')
            if case == 'extra': output += 'unexpected=true\n'
            if case == 'early_bad': output = output.replace('backup_units_restored=true', 'backup_units_restored=false')
            if case == 'published_bad': output = output.replace('state_cleanup=pending', 'state_cleanup=removed')
            runner.connect = lambda name, **kwargs: FakeClient(output.encode(), b'', 0)
            return runner.run(host, script, fields, timeout=timeout).values

        release.run_remote.side_effect = parse_receipt
    with mock.patch.object(production, 'stage_recovery_bundle') as stage, mock.patch.object(production, 'sha256_file'), \
            mock.patch.object(production, 'recovered_claim_probe_script'), mock.patch.object(production, 'validate_recovered_claim_evidence', return_value={}):
        if case in {'early', 'early_bad', 'missing', 'extra', 'published_bad'}:
            if case == 'early':
                release.recover()
                assert release.result['status'] == 'recovered' and release.run_remote.call_count == 2
            else:
                with pytest.raises(RuntimeError, match={'missing': 'omitted required', 'extra': 'undeclared field'}.get(case, 'unproven')):
                    release.recover()
            script = release.run_remote.call_args_list[0].args[1]
            assert script.index('sha256sum --strict') < script.index('FREEZE_RECOVERY_ONLY=true') < script.index('assets/reconcile.sh')
            assert 'resume-old.sh' not in script and '/restore.sh' not in script
            release.restore_backup_units.assert_not_called()
            release.remote_units_masked.assert_not_called()
        elif case in {'online_failure', 'empty', 'published'}:
            release.recover()
            release.restore_backup_units.assert_called_once()
            resume = release.run_remote.call_args_list[int(case == 'published')]
            assert 'resume-old.sh' in resume.args[1] and resume.kwargs['timeout'] == 1200
            assert 'PUBLIC_DOMAIN=fixture.test DIRECT_IP=192.0.2.1' in resume.args[1]
            assert release.stage.call_args_list[0] == mock.call('recovery_started', timeout=1800)
            assert release.result['status'] == 'recovered'
        else:
            with pytest.raises(RuntimeError):
                release.recover()
            assert release.run_remote.call_count == int(case == 'start_failed')
        stage.assert_not_called()


def test_interrupted_downtime_rechecks_exit_before_any_mutation():
    with mock.patch.object(supervisor, '_inspect_reconciliation', return_value={'decision': 'runner_active'}), \
            mock.patch.object(supervisor, 'SSHRunner') as ssh, pytest.raises(RuntimeError, match='no longer eligible'):
        supervisor._resume_interrupted_downtime('fixture')
    ssh.assert_not_called()


@pytest.mark.parametrize('case', ['ok', 'wrong_runner', 'wrong_image', 'stderr', 'drain_timeout', 'applied', 'unproven_exit',
                                  'cleaned', 'archived', 'unproven_before_migration', 'checkpoint', 'recreated', 'partial', 'uncommitted', 'public',
                                  'capturing', 'no_state', 'late', 'unsafe', 'unhealthy', 'missing_preflight', 'repeated_freeze',
                                  'cleaning', 'cleaning_retained', 'cleaning_partial', 'cleaning_public', 'billing', 'wrong_billing_asset'])
def test_interrupted_downtime_requires_signed_identity_and_independent_proof(tmp_path, monkeypatch, case):
    monkeypatch.setattr(supervisor, 'RUN_ROOT', tmp_path)
    billing = case in {'billing', 'wrong_billing_asset'}
    identifier = '297-aaaaaaaaaaaa-1-deadbeef' if billing else '294-aaaaaaaaaaaa-1-deadbeef'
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
    if billing:
        manifest.update(profile='297', schema=2)
        runner.update(profile='297', status='blocked_reconciliation', exit_code=1)
        for name in ('downtime.sh', 'stop-downtime.sh', 'resume-old.sh'):
            path = ASSETS / name
            manifest['release_asset_sha256'][path.relative_to(supervisor.WORKSPACE).as_posix()] = supervisor.sha256_file(path)
        if case == 'wrong_billing_asset':
            manifest['release_asset_sha256'][path.relative_to(supervisor.WORKSPACE).as_posix()] = '0' * 64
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
    if case.startswith('cleaning') or case in {'capturing', 'no_state', 'late', 'unsafe', 'unhealthy', 'missing_preflight', 'repeated_freeze'}:
        manifest.update(schema=2)
        manifest['release_asset_sha256']['.agents/skills/sub2api-production-deploy/scripts/maintenance/release/freeze-recovery.sh'] = '3' * 64
        supervisor._write_json(run / 'manifest.json', manifest)
        supervisor._write_json(gate / 'gate.json', document)
        remote.update(downtime_resume_state='unsafe' if case == 'unsafe' else 'capturing', nginx_active='true',
                      app_health='unhealthy' if case == 'unhealthy' else 'healthy', state_present='false' if case == 'no_state' else 'true')
        stages = ['stage_assets_verified', 'production_preflight_v2_verified', 'pre_switch_public_health_verified', 'freeze']
        if case == 'late':
            stages.append('backup')
        if case == 'repeated_freeze':
            stages.append('freeze')
        if case == 'missing_preflight':
            stages.remove('production_preflight_v2_verified')
        supervisor._write_json(gate / 'production-result.json', dict(release_id=identifier, history=[{'stage': name} for name in stages]))
    if case in {'recreated', 'partial', 'uncommitted', 'public'}:
        manifest.update(schema=2)
        manifest['release_asset_sha256']['.agents/skills/sub2api-production-deploy/scripts/maintenance/release/stop-downtime.sh'] = '3' * 64
        document['evidence']['migration_evidence'] = dict(pending=[] if case != 'partial' else [{'filename': 'pending.sql'}])
        supervisor._write_json(run / 'manifest.json', manifest)
        supervisor._write_json(gate / 'gate.json', document)
        supervisor._write_json(gate / 'production-result.json', dict(release_id=identifier, history=[{'stage': 'migration_and_switch'}]))
        remote.update(migration_started='true', running_image_id=candidate, ingress_transaction='applied',
                      downtime_resume_state='absent' if case == 'uncommitted' else 'committed',
                      route_started='true' if case == 'public' else 'false')
    proof = dict.fromkeys(production.RECOVERED_CLAIM_FIELDS, 'true')
    proof.update(application_health='pass', running_image_id='sha256:' + 'f' * 64 if case == 'wrong_image' else baseline)
    ssh = mock.Mock()
    ssh.deployment_environment = mock.Mock(public_domain='fixture.test', direct_route={'address': '192.0.2.1'},
                                           assert_current=mock.Mock())
    monkeypatch.setattr(supervisor, 'SSHRunner', lambda: ssh)
    done = {'release_claim_reconciled': 'true'}
    result = supervisor.UnexpectedRemoteStderr('fixture', done) if case == 'stderr' else mock.Mock(values=done)
    if case == 'drain_timeout':
        result = production.RemoteCommandFailed('racknerd', 70)
    responses = [mock.Mock(values=remote), mock.Mock(values=remote)]
    if case != 'archived':
        responses.append(result)
    if case.startswith('cleaning'):
        from test_freeze_recovery import isolate, shell
        from test_ssh_output import FakeClient

        def inspect_cleanup(host, script, fields, **kwargs):
            if fields == {'release_claim_reconciled'}:
                return result
            if fields == production.RECOVERED_CLAIM_FIELDS:
                return mock.Mock(values=proof)
            assert 'downtime_resume_state' in fields
            setup = r'''
work=$PWD
claim=$work/opt/sub2api/releases/.active-release
state=$work/opt/sub2api/backups/release-state/$ID
mkdir -p "$claim" "$work/opt/sub2api/releases/$ID"
echo container=sub2api > "$work/opt/sub2api/active-app"
echo "release_id=$ID" > "$claim/release_id"
touch "$claim/gate.json" "$claim/freeze-published" "$claim/freeze-cleanup" "$claim/downtime-resumed"
(cd "$claim" && sha256sum gate.json > CLAIM_SHA256SUMS)
if [[ $CASE != cleaning ]]; then mkdir -p "$state"; fi
case "$CASE" in
  cleaning_public) touch "$state/route-switch-intent" ;;
  cleaning_partial) mkdir -p "$state/nginx-ingress-transaction/stale" ;;
  cleaning_retained) touch "$state/recovery-point.age" ;;
esac
systemctl() { if [[ $1 == is-active ]]; then echo active; else echo enabled; fi; }
docker() {
  case "$*" in
    'ps -a '*) echo sub2api ;;
    *Health.Status*) echo healthy ;;
    *'{{.Image}}'*) echo "$OLD" ;;
    *) return 1 ;;
  esac
}
'''
            observed = shell(tmp_path, setup + isolate(script), require_jq=False, ID=identifier, OLD=baseline, CASE=case)
            assert observed.returncode == 0, observed.stderr
            parser = object.__new__(production.SSHRunner)
            parser.connect = lambda name, **kwargs: FakeClient(observed.stdout.encode(), observed.stderr.encode(), 0)
            return parser.run(host, script, fields)

        ssh.run.side_effect = inspect_cleanup
    else:
        ssh.run.side_effect = [*responses, mock.Mock(values=proof)]
    args = argparse.Namespace(release_id=identifier, mode='recover')
    if billing:
        monkeypatch.setattr(cli, 'pin_deployment_environment', mock.Mock())
        monkeypatch.setattr(sys, 'argv', ['release.py', 'reconcile', identifier, '--mode', 'recover',
                                          '--billing-reconciliation-sha256', 'a' * 64])
        if case == 'wrong_billing_asset':
            with pytest.raises(RuntimeError, match='signed pre-migration'):
                cli.main()
            assert ssh.run.call_count == 1
            return
        ssh.run.side_effect = [responses[0], result, mock.Mock(values=proof)]
        cli.main()
        script = ssh.run.call_args_list[1].args[1]
        assert 'assets/resume-old.sh ' + 'a' * 64 + ' >/dev/null' in script
        assert 'assets/switch.sh ' not in script and 'assets/consume.sh ' not in script
        assert ssh.run.call_count == 3
        assert supervisor._read_json(run / 'runner.json')['status'] == 'recovered'
        return
    if case == 'drain_timeout':
        with pytest.raises(RuntimeError, match='ingress_timeout'):
            supervisor.reconcile(args)
        assert ssh.run.call_count == 3 and supervisor._read_json(run / 'runner.json') == runner
        return
    if case in {'partial', 'uncommitted', 'public', 'late', 'unsafe', 'unhealthy', 'missing_preflight', 'repeated_freeze', 'cleaning_public'}:
        with pytest.raises(RuntimeError, match='not allowed'):
            supervisor.reconcile(args)
        assert ssh.run.call_count == 1
        return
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
    if case in {'capturing', 'no_state'}:
        assert script.index('assets/freeze-recovery.sh') < script.index('FREEZE_RECOVERY_ONLY=true') < script.index('assets/reconcile.sh')
        assert 'assets/resume-old.sh' not in script and 'assets/restore.sh' not in script
    elif case.startswith('cleaning'):
        assert 'PUBLISHED_CLEANUP_RETRY=true assets/cleanup-state.sh' in script and 'assets/reconcile.sh' in script
        assert 'assets/resume-old.sh >/dev/null' not in script
    elif case in {'archived', 'cleaned'}:
        assert 'assets/resume-old.sh >/dev/null' not in script
        assert ('assets/reconcile.sh' in script) == (case == 'cleaned')
    else:
        assert script.index('flock -n 8') < script.index('sha256sum --strict') < script.index('assets/resume-old.sh')
        assert 'PUBLIC_DOMAIN=fixture.test DIRECT_IP=192.0.2.1 assets/resume-old.sh' in script
        assert ssh.run.call_args_list[2].kwargs['timeout'] == 1800
        assert script.index('assets/restore-backup-units.sh >/dev/null') < script.index('assets/cleanup-state.sh') < script.index('assets/reconcile.sh')
        assert ('assets/rollback-nginx-ingress.sh' in script) == (case in {'applied', 'recreated'})
        if case == 'recreated':
            assert 'assert_empty_plan_rollback' in script and '/restore.sh ' not in script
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
    manifest['release_asset_sha256']['.agents/skills/sub2api-production-deploy/scripts/maintenance/release/stop-downtime.sh'] = 'b' * 64
    supervisor._write_json(run / 'manifest.json', manifest)
    gate['evidence']['production_current_image_id'] = 'sha256:' + 'c' * 64
    history[1]['evidence'] = dict(traffic_preserved='true', release_state_captured='true', backup_units_masked='true',
                                  pre_switch_image_id=gate['evidence']['production_current_image_id'])
    values = dict(online_values(identifier), release_artifact=identifier, backup_promotion='verified', release_sha256='e' * 64)
    history[3]['evidence'] = values
    with pytest.raises(RuntimeError, match='ordering'):
        verify()
    stop = dict(writes_frozen='true', outbox_checkpoint='true', promoted_receipt_sha256=production.promoted_receipt_sha(identifier, values),
                drain_started_at='20261214T080004Z', stopped_at='20261214T080005Z')
    history[4:4] = [dict(stage='downtime_draining'), dict(stage='downtime_stopped', evidence=stop)]
    assert verify()['status'] == 'verified'
    stop['writes_frozen'] = 'false'
    with pytest.raises(RuntimeError, match='stop evidence'):
        verify()


def test_online_dump_and_verified_point_before_stop_and_migration():
    backup = (ASSETS / 'backup.sh').read_text()
    switch = (ASSETS / 'switch.sh').read_text()
    expose = (ASSETS / 'expose.sh').read_text()
    assert 'assert_downtime_frozen' not in backup
    assert backup.index('pg_advisory_lock(') < backup.index('redis_command --rdb')
    assert backup.index('pg_export_snapshot') < backup.index('pg_advisory_unlock(') < backup.index('--snapshot=')
    assert backup.index('redis_command --rdb') < backup.index('pg_export_snapshot') < backup.index('--snapshot=')
    assert backup.index('backup_stage=encrypt') < backup.index('backup_stage=local_restore_point') < backup.index('if backup_upload_send_release ')
    stop = (ASSETS / 'stop-downtime.sh').read_text()
    assert stop.index('assert_online_backup_receipt') < stop.index('drain_downtime_ingress') < stop.index('stop_downtime_application old')
    assert 'assert_downtime_point' not in stop
    assert switch.index('assert_downtime_point') < switch.index('mark_switch_stage migration_started')
    assert switch.index('  begin_migration\n') < switch.index('--migration-apply-plan-json')
    assert expose.index('"$state_dir/route-switch-intent"') < expose.index('systemctl start nginx')
    restore = (ASSETS / 'restore.sh').read_text()
    assert restore.index('assert_frozen_backup_receipt') < restore.index('recovery_checkpoint_init')
    assert restore.index('assert_no_application_writers') < restore.index('dropdb --if-exists')
    assert restore.index('UNRECOVERABLE_RELEASE') < restore.index('recovery_checkpoint_init')
    assert restore.index('assert_promoted_point') < restore.index('recovery_checkpoint_init')
    assert 'wait_for_outbox_checkpoint "$replay_target"' in restore


def run_shell(tmp_path, script, *args):
    git_bash = Path('C:/Program Files/Git/bin/bash.exe')
    bash = str(git_bash) if git_bash.is_file() else shutil.which('bash')
    if not bash:
        pytest.skip('Bash required')
    # Git Bash launches a Windows process for each external tool. The fixture
    # advances its own virtual clock and asserts the production deadlines.
    harness_timeout = 60 if git_bash.is_file() else 15
    source = (ASSETS / 'downtime.sh').read_text()
    return subprocess.run([bash, '--noprofile', '--norc', '-s', '--', *args], input='set -Eeuo pipefail\n' + source + '\n' + script,
                          cwd=tmp_path, capture_output=True, text=True, timeout=harness_timeout,
                          env={k: v for k, v in os.environ.items() if k not in {'ENV', 'BASH_ENV', 'SHELLOPTS'}})


@pytest.mark.parametrize('case', ['candidate', 'absent', 'reenter', 'ledger', 'image', 'config', 'public', 'marker', 'start_failed'])
def test_empty_plan_recreates_only_application(tmp_path, case):
    if not shutil.which('jq'):
        pytest.skip('jq required')
    result = run_shell(tmp_path, r'''
fixture=$1 state_dir=state deploy_dir=deploy active_claim=claim release_dir=release release_id=fixture
deployment_mode=downtime manifest_schema=2 active_container=sub2api old_port=18080 active_port=18080
old_instance_id=old candidate_instance_id=fixture-active active_slot_file=slot
mkdir state deploy claim release
old_image=sha256:$(printf '%064d' 1) candidate_image_id=sha256:$(printf '%064d' 2)
catalog=$(printf '%064d' 3) snapshot=$(printf '%064d' 4)
printf '{"manifest":{"schema":2,"release_id":"fixture","deployment_mode":"downtime","catalog_sha256":"%s"},"evidence":{"production_snapshot_sha256":"%s","production_current_image_id":"%s","candidate_image_id":"%s","migration_evidence":{"pending":[]}}}\n' "$catalog" "$snapshot" "$old_image" "$candidate_image_id" > claim/gate.json
printf '%s\n' "$old_image" > state/pre-image-id
printf 'pre\n' > state/pre-migrations.tsv
printf 'fixture\n' > state/downtime-drain-intent
touch state/downtime-stopped state/nginx-upstream.conf
printf 'plan_sha256=%s\ncatalog_sha256=%s\nproduction_snapshot_sha256=%s\n' "$(printf '[]' | sha256sum | awk '{print $1}')" "$catalog" "$snapshot" > state/migration-committed
printf 'old\n' > state/old-slot
printf 'container=sub2api\nport=18080\nimage_id=%s\nrelease_id=fixture\ninstance_id=fixture-active\n' "$candidate_image_id" > slot
for file in .env docker-compose.release-active.yml; do printf 'old\n' > state/$file; printf 'new\n' > deploy/$file; done
for file in env override; do sha256sum deploy/.env | awk '{print $1}' > state/candidate-$file.sha256; done
(cd state && sha256sum .env docker-compose.release-active.yml old-slot pre-image-id pre-migrations.tsv > SHA256SUMS)
if [[ $fixture == public ]]; then touch state/route-switch-intent; fi
if [[ $fixture == marker ]]; then printf 'drift\n' >> state/migration-committed; fi
if [[ $fixture == config ]]; then printf 'drift\n' >> deploy/.env; fi
stat() { printf 'root:root:600:1\n'; }
cmp() { if [[ $3 == /etc/nginx/* ]]; then return 0; fi; command cmp "$@"; }
sub2api_required_systemctl() { printf inactive; }
load_release_compose_files() { release_compose_files=(docker-compose.release-active.yml); release_compose_args=(); }
assert_sub2api_compose_closure() { cmp -s state/.env deploy/.env && cmp -s state/docker-compose.release-active.yml deploy/docker-compose.release-active.yml; }
assert_no_application_writers() { [[ -f stopped || $fixture == absent ]]; }
write_release_activation_marker() { [[ $* == 'sub2api old' ]]; }
timeout() { if [[ $1 == --signal=KILL ]]; then shift; fi; shift; "$@"; }
downtime_nginx_state() { printf inactive; }
docker() {
  case "$1:$2" in
    ps:-aq) return 0 ;;
    ps:-a) if [[ $fixture != absent || -f rebuilt ]]; then printf 'sub2api\n'; fi ;;
    exec:sub2api-postgres) if [[ $fixture == ledger ]]; then printf drift; else printf pre; fi ;;
    image:inspect) if [[ $fixture == image ]]; then printf wrong; else printf '%s' "$old_image"; fi ;;
    inspect:-f)
      if [[ $3 == *State.StartedAt* ]]; then
        status=running
        if [[ -f stopped ]]; then status=exited; fi
        printf '%064d %s started %s\n' 5 "$candidate_image_id" "$status"
      elif [[ $3 == *Config.Env* ]]; then
        if [[ -f rebuilt ]]; then printf 'SUB2API_INSTANCE_ID=old\n'; else printf 'SUB2API_INSTANCE_ID=fixture-active\n'; fi
      elif [[ -f rebuilt ]]; then printf '%s' "$old_image"; else printf '%s' "$candidate_image_id"; fi ;;
    stop:-t) [[ $* == "stop -t -1 $(printf '%064d' 5)" ]] && touch stopped ;;
    compose:up) [[ $* == 'compose up -d --no-deps --pull never --force-recreate sub2api' && $fixture != start_failed ]] && touch rebuilt ;;
    *) return 88 ;;
  esac
}
resume_empty_plan_application
cmp -s slot state/old-slot
if [[ $fixture == reenter ]]; then printf 'fixture\n' > state/downtime-resume-intent; resume_empty_plan_application; fi
''', case)
    success = case in {'candidate', 'absent', 'reenter'}
    assert (result.returncode == 0) == success, result.stderr
    assert (tmp_path / 'rebuilt').exists() == success
    assert (tmp_path / 'stopped').exists() == (case in {'candidate', 'reenter', 'start_failed'})


@pytest.mark.parametrize('watermark,bounds,ok', [('5', '4|5', True), ('6', '4|5', False), ('3', '4|5', False),
                                                ('5', '0|5', True), ('5', '0|4', False), ('?', '0|5', False)])
def test_scheduler_replay_and_pruned_rows(tmp_path, watermark, bounds, ok):
    result = run_shell(tmp_path, r'''
value=$1 bounds_value=$2
release_redis_password() { printf fixture; }
timeout() { if [[ $4 == -i ]]; then read -r _; printf '%s\n' "$value"; else printf '%s\n' "$bounds_value"; fi; }
assert_outbox_checkpoint 4
''', watermark, bounds)
    assert (result.returncode == 0) == ok, result.stderr


@pytest.mark.parametrize('case', ['valid', 'lock_failed', 'unlock_failed', 'bad_export', 'ahead', 'failed_read'])
def test_actual_snapshot_readers_use_one_export(tmp_path, case):
    backup = (ASSETS / 'backup.sh').read_text()
    block = backup[backup.index('  coproc PG_SNAPSHOT'):backup.index('  watermark_before=')]
    block += backup[backup.index('  watermark_after='):backup.index('\nfi\nbackup_stage=config')]
    result = run_shell(tmp_path, r'''
work=. watermark_before=3 fixture=$1
mkdir database metadata
outbox_watermark() { printf 4; }
timeout() { shift; "$@"; }
docker() {
  if [[ $2 == -i ]]; then
    read -r lock
    [[ $lock == *pg_advisory_lock* && $lock == *scheduler_outbox_cleanup* ]] || return 2
    if [[ $fixture == lock_failed ]]; then printf 'busy\n'; return; fi
    printf 'locked\n'
    read -r begin
    [[ $begin == *pg_export_snapshot*pg_advisory_unlock* ]] || return 2
    if [[ $fixture == bad_export ]]; then printf 'bad\n'; return; fi
    printf '00000001-00000002-1\n'
    if [[ $fixture == unlock_failed ]]; then printf 'f\n'; return; fi
    printf 't\n'
    read -r close
    [[ $close == 'ROLLBACK;' ]] || return 3
    return
  fi
  printf '%s\n' "$*" >> calls
  if [[ $* == *scheduler_outbox* ]]; then
    if [[ $fixture == ahead ]]; then printf '2|3\n'; else printf '5|5\n'; fi
  elif [[ $fixture == failed_read && $* == *row_to_json* ]]; then return 71
  else printf 'fixture\n'; fi
}
''' + block, case)
    assert (result.returncode == 0) == (case == 'valid'), result.stderr
    if case == 'valid':
        calls = (tmp_path / 'calls').read_text()
        assert '--snapshot=00000001-00000002-1' in calls
        assert calls.count("SET TRANSACTION SNAPSHOT '00000001-00000002-1'") == 4
        assert (tmp_path / 'metadata/outbox.txt').read_text().strip() == '3|4|5'


@pytest.mark.parametrize('mode,persistent', [('host', '1'), ('bridge', '0'), ('bad_inode', None), ('changed', None)])
def test_online_observer_checks_socket_identity_and_only_returns_counts(tmp_path, mode, persistent):
    result = run_shell(tmp_path, r'''
active_container=sub2api active_port=18080 fixture=$1
assert_downtime_online() { return 0; }
assert_downtime_generation() { return 0; }
downtime_runtime() {
  if [[ $fixture == changed && -f second ]]; then echo 'new running'; else echo 'old running'; fi
}
sleep() { [[ $1 == 10 ]] && touch second; }
timeout() { shift 2; "$@"; }
docker() {
  if [[ $1 == inspect ]]; then printf '%s\n' "$fixture"; return; fi
  local inode=12000
  if [[ -f second ]]; then inode=13000; fi
  if [[ $fixture == bad_inode ]]; then inode=bad; fi
  printf 'sl local_address rem_address st\n0: 00000000:46A0 00000000:0000 01 a b c d e 11111\n' > tcp
  printf 'sl local_address rem_address st\n0: 00000000:1F90 00000000:0000 01 a b c d e %s\n' "$inode" > tcp6
  shift 2
  "${@:1:4}" tcp tcp6
}
observe_downtime_requests
''', mode)
    if persistent is None:
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout == f'active_connections=1\npersistent_connections={persistent}\n'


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
assert_downtime_online() { return 0; }
nginx() { [[ $* == '-s quit' ]] && touch quit; }
timeout() { [[ $1 == --signal=KILL ]]; shift 2; "$@"; }
ps() { printf bash; }
sleep() { SECONDS=$((SECONDS + 3600)); }
downtime_application_sample() { [[ -f quit ]] && printf '%s\n' "$result"; }
downtime_nginx_state() { printf 'inactive\n'; }
drain_downtime_ingress
printf 'drained\n'
''', drain)
    assert (result.returncode == 0) == (drain == '0'), result.stderr
    assert ('drained' in result.stdout) == (drain == '0')


@pytest.mark.parametrize('status,reason', [(70, 'ingress_timeout'), (71, 'nginx_unknown'), (72, 'application_drain_unknown'),
                                           (73, 'drain_state_changed'), (74, 'nginx_quit_failed'),
                                           (75, 'application_stop_unconfirmed'), (76, 'application_writers_unproven'),
                                           (77, 'application_unhealthy'), (78, 'nginx_start_failed'), (17, 'unknown'),
                                           (79, 'sample_timeout'), (80, 'background_not_ready'), (81, 'outbox_unconfirmed'),
                                           (82, 'ingress_unconfirmed'), (-1, 'ssh_disconnected'),
                                           (TimeoutError('private'), 'ssh_timeout'), (EOFError('private'), 'ssh_disconnected')])
def test_downtime_failure_evidence_withholds_remote_output(status, reason, tmp_path):
    from test_ssh_output import FakeClient

    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.runner = object.__new__(production.SSHRunner)
    release.runner.connect = lambda name, **kwargs: FakeClient(b'private stdout\xff', b'private stderr', status)
    if isinstance(status, Exception):
        release.runner.connect = mock.Mock(side_effect=status)
    release.run_remote = release.runner.run
    release.result_path = tmp_path / 'production-result.json'
    release.result = {'history': [], 'status': 'running'}
    release.release_id = 'fixture'
    for operation in ('stop', 'resume'):
        with pytest.raises(RuntimeError if reason.startswith('ssh_') else production.RemoteCommandFailed) as caught:
            release._downtime_command(operation, 'fixture', set())
        assert 'private' not in str(caught.value)
        result = json.loads(release.result_path.read_bytes())
        assert 'private' not in str(result)
        assert result['history'][-1]['evidence'] == {'operation': operation, 'downtime_failure_code': reason}
        assert (result['status'] == 'blocked_reconciliation') == (reason in {'ssh_timeout', 'ssh_disconnected', 'sample_timeout'})


@pytest.mark.parametrize('error', [TimeoutError(), EOFError(), production.RemoteCommandFailed('fixture', 79),
                                   production.RemoteCommandFailed('fixture', 70)])
def test_downtime_command_preserves_unconfirmed_claim_without_redispatch(error, tmp_path):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.release_id, release.release_dir, release.active_assets = 'fixture', '/fixture', '/assets'
    release.gate_dir, release.deployment_mode = tmp_path, 'downtime'
    release.result, release.result_path = {'history': [], 'status': 'running'}, tmp_path / 'production-result.json'
    release.profile, release.runner, release.environment = {'minimum_backup_free_bytes': 1}, mock.Mock(), mock.Mock()
    release.claimed, release.frozen, release.migration_started, release.public_exposed = True, True, False, False
    release.backup_values = dict(online_values(), release_artifact='fixture', backup_promotion='verified', release_sha256='e' * 64)
    release.upload_assets, release.preflight, release.verify_public_health_routes = mock.Mock(), mock.Mock(), mock.Mock()
    release.freeze, release.backup, release.migration_preflight = mock.Mock(), mock.Mock(), mock.Mock()
    release.remote_gate_consumed, release.recover = mock.Mock(return_value=False), mock.Mock()
    release.run_remote = mock.Mock(side_effect=error)
    with mock.patch.object(production, 'ensure_backup_capacity'), pytest.raises(RuntimeError):
        release.execute()
    release.run_remote.assert_called_once()
    release.migration_preflight.assert_not_called()
    if getattr(error, 'exit_code', None) == 70:
        release.recover.assert_called_once()
    else:
        assert release.claimed and json.loads(release.result_path.read_bytes())['status'] == 'blocked_reconciliation'
        release.remote_gate_consumed.assert_not_called()
        release.recover.assert_not_called()


def test_downtime_probe_hard_deadline_for_term_ignoring_client(tmp_path):
    client = tmp_path / 'ps'
    client.write_text("#!/usr/bin/env bash\ntrap '' TERM\necho started > probe\nsleep 4\necho late >> probe\n",
                      encoding='ascii', newline='\n')
    client.chmod(0o755)
    start = time.monotonic()
    result = run_shell(tmp_path, r'''
PATH="$PWD:$PATH"
downtime_deadline=$((SECONDS + 1))
code=0
downtime_probe ps -eo comm= || code=$?
downtime_probe_failure "$code" 71 processes_unknown
''')
    elapsed = time.monotonic() - start
    assert result.returncode == 79, (result.stdout, result.stderr)
    assert 'downtime_failure=sample_timeout' in result.stderr
    assert 0.9 <= elapsed < 3.5, elapsed
    assert (tmp_path / 'probe').read_text().splitlines() == ['started']


def test_downtime_probe_never_signals_service_commands(tmp_path):
    result = run_shell(tmp_path, r'''
timeout() { echo unexpected; return 1; }
! downtime_probe docker stop -t -1 sub2api
! downtime_probe systemctl start nginx
! downtime_probe docker exec sub2api sh -c true
''')
    assert result.returncode == 0 and not result.stdout


def ingress_fixture():
    contract = (ASSETS / 'compose-contract.sh').read_text()
    context = (ASSETS / 'context.sh').read_text()
    return (contract[contract.index('sub2api_required_systemctl()'):contract.index('sub2api_capture_nul()')]
            + context[context.index('application_connection_count()'):context.index('release_compose_value_with_active_override()')]
            + r'''
unset SECONDS
SECONDS=0 fixture=$1 deployment_mode=downtime release_id=fixture active_container=sub2api
shift
state_dir=state deploy_dir=. active_claim=claim assets_dir=assets PROMOTED_RECEIPT_SHA256=receipt
PUBLIC_DOMAIN=fixture.test DIRECT_IP=192.0.2.1 active_port=18080
fixture_id=$(printf '%064d' 1) image=sha256:$(printf '%064d' 2) candidate_image_id=sha256:$(printf '%064d' 3)
second_id=$(printf '%064d' 4)
mkdir state claim
printf '%s\n' "$image" > state/pre-image-id
printf '%s\n' "$fixture_id" > state/old-container-id
printf 'port=18080\ninstance_id=old\nrelease_id=old\n' > state/pre-active-app
source() { [[ $1 == assets/* ]]; }
verify_published_freeze() { [[ ! -f bad_freeze ]]; }
assert_downtime_unmigrated() { [[ ! -e state/migration-committed && ! -e state/route-switch-intent ]]; }
assert_sub2api_compose_closure() { echo host; }
assert_sub2api_runtime_contract() { [[ $fixture != wrong_runtime ]]; }
assert_online_backup_receipt() { [[ $1 == receipt ]]; }
wait_for_outbox_checkpoint() { echo outbox >> actions; [[ $fixture != outbox_lag ]]; }
assert_outbox_checkpoint() { :; }
assert_downtime_frozen() { [[ -f stopped ]]; }
timeout() {
  if [[ $1 == --signal=KILL ]]; then
    shift
    [[ $1 =~ ^[1-5]s$ && ${3:-} != stop ]] || return 90
  else
    [[ $* == "65s docker stop -t -1 $fixture_id" ]] || return 90
  fi
  local limit=$1
  shift
  [[ $limit == 65s || $limit =~ ^[1-5]s$ ]] || return 90
  if [[ $fixture == edge && $SECONDS == 599 ]]; then [[ $limit == 1s ]] || return 90; fi
  case "$fixture:$1:${2:-}" in
    slow_ctl:systemctl:*|slow_ps:ps:*|slow_inspect:docker:inspect|slow_exec:docker:exec) return 137 ;;
  esac
  "$@"
}
curl() {
  local headers= instance=old ready=true endpoint=local
  if [[ $* == *'https://'* ]]; then
    [[ $* == *'--resolve fixture.test:443:192.0.2.1'* && $* == *'https://fixture.test/health'* ]] || return 94
    endpoint=direct
  else
    [[ $* == *'http://127.0.0.1:18080/health'* ]] || return 94
  fi
  echo "$endpoint" >> probes
  while (( $# )); do if [[ $1 == -D ]]; then headers=$2; break; fi; shift; done
  if [[ $fixture == wrong_instance || $fixture == wrong_route && $endpoint == direct ]]; then instance=other; fi
  if [[ $fixture == background ]]; then ready=false; fi
  if [[ $fixture == reopen_race && $endpoint == local ]]; then touch switched_generation; fi
  if [[ $fixture == after_open_race && $endpoint == direct ]]; then touch switched_generation; fi
  printf 'X-Sub2API-Instance: %s\r\nX-Sub2API-Background-Ready: %s\r\n' "$instance" "$ready" > "$headers"
  if [[ $fixture == bad_http && $endpoint == direct ]]; then echo 503; else echo 200; fi
}
sleep() {
  case $fixture in
    long) SECONDS=389 ;;
    edge) if (( SECONDS == 0 )); then SECONDS=599; else [[ $1 == 1 ]] || exit 97; SECONDS=600; fi ;;
    wrong_instance|background) SECONDS=$((SECONDS + 60)) ;;
    at_limit) SECONDS=600 ;;
    late) if (( SECONDS < 600 )); then SECONDS=600; else SECONDS=601; fi ;;
    timeout|unknown_time|pending) SECONDS=$((SECONDS + 600)) ;;
    migrating) touch state/migration-committed; SECONDS=389 ;;
    exposed) touch state/route-switch-intent; SECONDS=389 ;;
    corrupt) touch bad_freeze; SECONDS=389 ;;
    tamper) echo other > state/downtime-drain-intent; SECONDS=389 ;;
    exit_during_wait|pending_exit) touch stopped; SECONDS=389 ;;
    *) SECONDS=$((SECONDS + 2)) ;;
  esac
  (( SECONDS <= 1200 )) || exit 96
  echo "wait:$SECONDS" >> actions
}
nginx() {
  if [[ $* == -t ]]; then return 0; fi
  [[ $* == '-s quit' && -f state/downtime-drain-intent ]] || return 90
  echo quit >> actions
  [[ $fixture != quit_failed ]]
}
systemctl() {
  if [[ $* == 'start nginx' ]]; then
    [[ -f state/downtime-resume-intent && ! -e stopped ]] || return 91
    [[ $fixture != start_failure ]] || return 17
    echo "open:$SECONDS" >> actions
    touch opened
    return
  fi
  [[ $* == 'is-active nginx' ]] || return 92
  if [[ ! -f state/downtime-drain-intent || -f opened ]]; then echo active; return; fi
  case $fixture in
    unknown) echo unknown; return 3 ;;
    bad_status) echo inactive; return 17 ;;
    failed) echo failed; return 3 ;;
    timeout) echo active; return ;;
    late) if (( SECONDS < 601 )); then echo active; return; fi ;;
    at_limit|edge) if (( SECONDS < 600 )); then echo active; return; fi ;;
    long|migrating|exposed|tamper|corrupt|exit_during_wait) if (( SECONDS < 389 )); then echo deactivating; return 3; fi ;;
    reactivated) if [[ -f sampled ]]; then echo active; return; fi ;;
    before_stop) if [[ -f actions && $(<actions) == *outbox* ]]; then echo active; return; fi ;;
  esac
  echo inactive; return 3
}
ps() {
  echo bash
  [[ $fixture != ps_error ]] || return 17
  if [[ $fixture == workers && $SECONDS == 0 ]]; then echo nginx; fi
}
docker() {
  case "$*" in
    'inspect sub2api') return 0 ;;
    'inspect '"$second_id")
      touch second_inspected
      [[ $fixture != unreadable_writer ]] || return 17
      if [[ $fixture == sidecar ]]; then
        echo '[{"Path":"redis-server","Config":{"Labels":{"com.docker.compose.service":"redis"},"Entrypoint":null,"Cmd":["redis-server"]}}]'
      else
        echo '[{"Path":"/app/sub2api","Config":{"Labels":{"com.docker.compose.service":"sub2api"},"Entrypoint":["/app/sub2api"],"Cmd":null}}]'
      fi ;;
    *'{{.HostConfig.NetworkMode}} sub2api') echo host ;;
    'exec sub2api awk '*)
      if [[ $fixture == exit_during_sample && ! -f sampled ]]; then touch stopped sampled; return 17; fi
      touch sampled
      if [[ $fixture == connections && $SECONDS == 0 ]]; then echo 1; else echo 0; fi
      [[ $fixture != connection_error ]] ;;
    'inspect -f {{.State.Status}} sub2api')
      if [[ -f stopped ]]; then echo exited; elif [[ $fixture == restarting ]]; then echo restarting; else echo running; fi ;;
    *'{{.State.Health.Status}} '*) if [[ $fixture == unhealthy ]]; then echo unhealthy; else echo healthy; fi ;;
    *'{{.Id}} sub2api') if [[ $fixture == switched ]]; then printf '%064d\n' 9; else echo "$fixture_id"; fi ;;
    *'{{.State.StartedAt}} {{.State.Status}} sub2api')
      local status=running generation=original id=$fixture_id
      if [[ -f stopped ]]; then status=exited; elif [[ $fixture == restarting ]]; then status=restarting; fi
      if [[ $fixture == switched ]]; then id=$second_id; fi
      if [[ -f switched_generation || $fixture == pending_other || $fixture == stop_race && -f state/downtime-stop-intent ]]; then generation=other; fi
      if [[ -f restarted ]]; then generation=restarted; fi
      echo "$id $image $generation $status" ;;
    *'{{.State.ExitCode}} sub2api')
      if [[ $fixture == wrong_exit ]]; then echo "$fixture_id other end exited 0"; else echo "$fixture_id original end exited 0"; fi ;;
    'ps -q --no-trunc')
      if [[ $fixture == writer_race ]]; then touch switched_generation; fi
      if [[ ! -f stopped ]]; then echo "$fixture_id"; fi
      if [[ $fixture == *writer || $fixture == sidecar ]]; then echo "$second_id"; fi ;;
    'stop -t -1 '"$fixture_id")
      echo "stop:$SECONDS" >> actions
      if [[ $fixture == late_race ]]; then touch switched_generation; return 124; fi
      [[ $fixture != stop_timeout ]] || return 124; touch stopped ;;
    'start '"$fixture_id") echo "start:$SECONDS" >> actions; [[ -f stopped ]] && rm stopped && touch restarted ;;
    *) echo "unexpected docker probe $1" >&2; return 93 ;;
  esac
}
''')


def require_container_jq(case):
    if case.endswith('writer') or case == 'sidecar':
        if not shutil.which('jq'):
            pytest.skip('real jq required for container inspection')
        subprocess.run(['jq', '-en', 'true'], capture_output=True, check=True, timeout=5)


@pytest.mark.parametrize('case,code', [('long', 0), ('at_limit', 0), ('edge', 0), ('connections', 0), ('workers', 0), ('sidecar', 0),
                                        ('late', 70), ('timeout', 70), ('unknown', 71), ('bad_status', 71),
                                        ('failed', 71), ('ps_error', 71), ('restarting', 72), ('connection_error', 72),
                                        ('reactivated', 73), ('quit_failed', 74), ('stop_timeout', 75),
                                        ('before_stop', 73), ('writer', 76), ('unreadable_writer', 76), ('migrating', 1),
                                        ('slow_ps', 79), ('slow_ctl', 79), ('slow_inspect', 79), ('slow_exec', 79),
                                        ('writer_race', 73), ('stop_race', 73), ('late_race', 75), ('wrong_exit', 75),
                                        ('outbox_lag', 81)])
def test_downtime_stop_under_lock(tmp_path, case, code):
    require_container_jq(case)
    stop = (ASSETS / 'stop-downtime.sh').read_text()
    result = run_shell(tmp_path, ingress_fixture() + stop[stop.index('cd "$deploy_dir"'):], case)
    assert result.returncode == code, (result.stdout, result.stderr)
    assert ('writes_frozen=true' in result.stdout) == (code == 0)
    actions = (tmp_path / 'actions').read_text().splitlines()
    assert actions[0] == 'quit' and actions.count('quit') == 1
    if code == 0:
        end = {'long': 389, 'at_limit': 600, 'edge': 600, 'sidecar': 0}.get(case, 2)
        assert actions == ['quit', *(['wait:599'] if case == 'edge' else []), *([f'wait:{end}'] if end else []), 'outbox', f'stop:{end}']
    elif case not in {'stop_timeout', 'late_race', 'wrong_exit'}:
        assert 'stop:' not in str(actions)
    if case in {'writer', 'unreadable_writer', 'sidecar'}:
        assert (tmp_path / 'second_inspected').exists()
        assert 'jq:' not in result.stderr
    if case == 'late_race':
        result = run_shell(tmp_path, ingress_fixture().replace('mkdir state claim', ':') + resume_body(), case)
        assert result.returncode != 0 and not (tmp_path / 'opened').exists()
        assert not (tmp_path / 'claim/downtime-resumed').exists()
    if case == 'late':
        assert actions == ['quit', 'wait:600']
        result = run_shell(tmp_path, ingress_fixture().replace('mkdir state claim', 'SECONDS=600') + resume_body(), case)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / 'actions').read_text().splitlines()[-3:] == ['wait:601', 'outbox', 'open:601']
        assert 'old_application_resumed=true' in result.stdout


def resume_body():
    resume = (ASSETS / 'resume-old.sh').read_text()
    return resume[resume.index('[[ -d $state_dir'):resume.index('load_release_compose_files "$state_dir"')]


def test_ordinary_stop_requires_review_on_every_recovery(tmp_path):
    if not shutil.which('jq'):
        pytest.skip('jq required')
    fixture = ingress_fixture().replace('mkdir state claim', 'mkdir -p state claim').replace(
        "    'inspect sub2api')", r'''    *'{{.HostConfig.RestartPolicy.Name}} '*) if [[ -e restored ]]; then echo always; else echo no; fi ;;
    'exec sub2api-postgres psql '*) if [[ -e pg_busy ]]; then echo 1; else echo 0; fi ;;
    'exec -i sub2api-redis '*) cat >/dev/null; echo id=1; if [[ -e redis_busy ]]; then echo id=2; fi ;;
    'inspect -f {{.Image}} '*) echo "$image" ;;
    'update --restart=always '*) touch restored ;;
    'inspect sub2api')''') + r'''
context_profile=297 active_release_id=296-ordinary
release_redis_password() { echo fixture; }
stat() { echo root:root:600:1; }
realpath() { echo "$PWD/data"; }
sync() { :; }
if [[ ! -e state/billing-fence ]]; then
  mkdir data
  touch stopped actions
  echo fixture > state/downtime-drain-intent
  echo "$fixture_id $image original" > state/downtime-stop-intent
  echo history > state/billing-history
  history=$(sha256sum state/billing-history | awk '{print $1}')
  printf '{"schema":1,"release_id":"fixture","old_image_id":"%s","history_sha256":"%s","historical_quota":"verified","source_id":"journal","through":"first","unresolved":0,"reviewer":"operator"}\n' "$image" "$history" > state/billing-precheck.json
  prepare_billing_review
  record_billing_state review-required fixture "$fixture_id $image original" "$candidate_image_id" "$(<state/billing-baseline)"
  record_billing_state fence fixture "$fixture_id $image original" ordinary "$PWD/data" always
fi
'''
    state = tmp_path / 'state'
    for step in ('lost', 'unresolved', 'late', 'wrong', 'pg_busy', 'redis_busy', 'quota', 'approved'):
        if step in ('unresolved', 'late'):
            request = (state / 'billing-request').read_bytes()
            (state / 'billing-ledger').write_bytes(b'original settlement\n')
            audit = dict(schema=1, release_id='fixture', stopped=request.decode().splitlines()[2],
                         precheck_sha256=(state / 'billing-baseline').read_text().strip(), final_delta='verified',
                         historical_quota='verified', deferred_writes='settled', balance='verified',
                         unresolved=int(step == 'unresolved'), reviewer='operator',
                         ledger_sha256=hashlib.sha256((state / 'billing-ledger').read_bytes()).hexdigest())
            raw = json.dumps(audit).encode()
            (state / 'billing-audit.json').write_bytes(raw)
            proof = request + hashlib.sha256(raw).hexdigest().encode() + b'\n'
            (state / 'billing-reconciliation').write_bytes(proof)
            digest = hashlib.sha256(proof).hexdigest()
        args = [digest] if step in ('unresolved', 'pg_busy', 'redis_busy', 'quota', 'approved') else ['0' * 64] if step == 'wrong' else []
        marker = tmp_path / ('data/.sub2api-ordinary-quota-active' if step == 'quota' else step)
        if step in ('pg_busy', 'redis_busy', 'quota'):
            marker.touch()
        result = run_shell(tmp_path, fixture + resume_body(), 'ordinary', *args)
        if step in ('pg_busy', 'redis_busy', 'quota'):
            marker.unlink()
        if step != 'approved':
            assert result.returncode == 76, (step, result.stderr)
            assert (tmp_path / 'stopped').exists() and not (tmp_path / 'opened').exists()
            assert not (tmp_path / 'restored').exists() and not (state / 'downtime-restart-intent').exists()
        else:
            assert result.returncode == 0, result.stderr
            assert (tmp_path / 'opened').exists() and (tmp_path / 'restored').exists()
            assert (state / 'billing-restore-approved').read_text().strip() == digest
            assert (tmp_path / 'actions').read_text().splitlines().count('start:0') == 1


@pytest.mark.parametrize('case,success', [('long', True), ('exit_during_wait', True), ('reenter', True), ('reopen', True), ('sidecar', True),
                                          ('pending_exit', True), ('exit_during_sample', True), ('start_failure', False),
                                          ('timeout', False), ('pending', False), ('bad_status', False), ('reenter_writer', False),
                                          ('reactivated', False), ('unknown', False), ('migrating', False),
                                          ('exposed', False), ('tamper', False), ('corrupt', False),
                                          ('switched', False), ('writer', False), ('wrong_runtime', False), ('unhealthy', False),
                                          ('pending_other', False), ('reopen_race', False), ('reenter_other', False),
                                          ('background', False), ('wrong_instance', False), ('outbox_lag', False),
                                          ('wrong_route', False), ('bad_http', False), ('after_open_race', False),
                                          ('slow_ps', False), ('slow_ctl', False), ('slow_inspect', False), ('slow_exec', False)])
def test_downtime_resume_rereads_state_after_wait(tmp_path, case, success):
    require_container_jq(case)
    result = run_shell(tmp_path, ingress_fixture() + r'''
echo fixture > state/downtime-drain-intent
if [[ $fixture == reenter* || $fixture == reopen* ]]; then
  echo fixture > state/downtime-resume-intent
  echo "fixture $fixture_id $image original" > state/downtime-resume-generation
  if [[ $fixture == reenter* ]]; then touch opened; fi
  if [[ $fixture == reenter_other ]]; then touch switched_generation; fi
fi
if [[ $fixture == pending* ]]; then echo "$fixture_id $image original" > state/downtime-stop-intent; fi
touch actions
''' + resume_body(), case)
    assert (result.returncode == 0) == success, result.stderr
    assert ('old_application_resumed=true' in result.stdout) == success
    assert (tmp_path / 'claim/downtime-resumed').exists() == success
    actions = (tmp_path / 'actions').read_text().splitlines()
    assert 'quit' not in actions and 'stop:' not in str(actions)
    assert ('start:389' in actions) == (case in {'exit_during_wait', 'pending_exit'})
    assert ('open:389' in actions) == (case in {'long', 'exit_during_wait', 'pending_exit'})
    assert ('start:0' in actions) == (case == 'exit_during_sample')
    post_open = {'bad_http', 'wrong_route', 'after_open_race'}
    assert ('open:0' in actions) == (case in {'exit_during_sample', 'reopen', 'sidecar'} | post_open)
    if success:
        probes = (tmp_path / 'probes').read_text().splitlines()
        assert probes[0] == 'local' and probes[-1] == 'direct' and 'outbox' in actions
    if case in {'writer', 'reenter_writer', 'sidecar'}:
        assert (tmp_path / 'second_inspected').exists()
        assert 'jq:' not in result.stderr
    if case in {'wrong_instance', 'background', 'outbox_lag', 'wrong_route', 'bad_http'}:
        assert result.returncode == (82 if case in post_open else 81 if case == 'outbox_lag' else 80)
    if not success and case not in post_open:
        assert 'open:' not in str(actions) and 'start:' not in str(actions)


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
redis_started_at=20261214T000001Z postgres_snapshot_at=20261214T000002Z files_copied_at=20261214T000003Z
printf 'release_id=fixture\ncandidate_image_id=candidate\npre_switch_image_id=old\ntraffic_preserved=true\nredis_backup_mode=rdb\n' > metadata/manifest.txt
online_snapshot_metadata >> metadata/manifest.txt
tar -cf recovery-point.tar ./metadata/manifest.txt
printf 'encrypted' > recovery-point.age
digest=$(sha256sum recovery-point.age | awk '{print $1}')
printf 'artifact_sha256=%s\ntraffic_preserved=true\nno_restart_path_proven=true\nlocal_restore_point_ready=true\nredis_backup_mode=rdb\n' "$digest" > backup-result
online_snapshot_metadata >> backup-result
sha256sum backup-result | awk '{print $1}' > promoted-receipt.sha256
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

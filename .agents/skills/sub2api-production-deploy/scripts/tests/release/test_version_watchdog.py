from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from release import doctor, migration_planner, version_watchdog as watchdog


RID = '297-aaaaaaaaaaaa-1-aaaaaaaa'
IMAGE = 'sha256:' + 'c' * 64
KEY = hashlib.sha256(b'trust').hexdigest()
ROUTES = ('app.example.test', '192.0.2.1', '192.0.2.2')
CONFIG = dict(zip(('PUBLIC_DOMAIN', 'DIRECT_IP', 'RELAY_IP', 'TRUST_SHA256'), (*ROUTES, KEY)))
CATALOG = [{'filename': '001_first.sql', 'checksum': 'f' * 64}]


def gate(mode='blue-green'):
    return {'gate_version': 2, 'profile_id': 297, 'manifest': {
        'schema': 2, 'profile': '297', 'deployment_mode': mode, 'release_id': RID,
        'commit_sha': 'a' * 40, 'version': '1.0-baiyu', 'migration_catalog': CATALOG,
        'checksum_policy_sha256': migration_planner.checksum_policy_sha256(),
        'catalog_sha256': migration_planner.catalog_sha256(CATALOG), 'created_at': 10, 'expires_at': 9999,
    }, 'evidence': {'candidate_image_id': IMAGE}}


def check():
    return watchdog.verify(*ROUTES, KEY, migration_planner.plan_migrations)


def test_real_openssl_rejects_modified_claim(tmp_path, monkeypatch):
    if not shutil.which('openssl'):
        pytest.skip('OpenSSL required for signature verification')
    public, private = tmp_path / 'test.pub', tmp_path / 'test.key'
    raw, signature = tmp_path / 'gate.json', tmp_path / 'gate.sig'
    raw.write_text(json.dumps(gate()))
    (tmp_path / 'release_id').write_text('release_id=' + RID)
    for arguments in (['genpkey', '-algorithm', 'ed25519', '-out', private],
                      ['pkey', '-in', private, '-pubout', '-out', public],
                      ['pkeyutl', '-sign', '-rawin', '-inkey', private, '-in', raw, '-out', signature]):
        subprocess.run(['openssl', *arguments], capture_output=True, check=True, timeout=10)
    monkeypatch.setattr(watchdog, 'TRUST', public)
    monkeypatch.setattr(watchdog, 'regular', Path.read_bytes)
    digest = hashlib.sha256(public.read_bytes()).hexdigest()
    assert watchdog.signed_claim(tmp_path, digest)[0]['release_id'] == RID
    raw.write_text(json.dumps(gate('downtime')))
    with pytest.raises(subprocess.CalledProcessError):
        watchdog.signed_claim(tmp_path, digest)


@pytest.fixture
def host(tmp_path, monkeypatch):
    def setup(mode='blue-green', fault='', network='bridge'):
        name = 'sub2api-candidate-' + RID if mode == 'blue-green' else 'sub2api'
        instance = RID + ('-candidate' if mode == 'blue-green' else '-active')
        record = gate(mode)
        slot = dict(container=name, instance_id=instance, release_id=RID, port='18080', image_id=IMAGE)
        claim = tmp_path / 'releases' / RID / '.consumed'
        claim.mkdir(parents=True)
        upstream = 'upstream sub2api_release_backend {\n server 127.0.0.1:18080;\n keepalive 128;\n}'
        if fault == 'route':
            upstream = upstream.replace('18080', '18081')
        files = {'active-app': ''.join(f'{key}={value}\n' for key, value in slot.items()),
                 'gate.json': json.dumps(record), 'gate.sig': 'fixture', 'release_id': 'release_id=' + RID,
                 'marker': f'release_id={RID}\ncandidate_image_id={IMAGE}', watchdog.UPSTREAM.name: upstream,
                 watchdog.TRUST.name: 'other' if fault == 'trust' else 'trust'}
        if fault == 'slot':
            files['active-app'] += 'port=18081\n'
        calls = []

        def command(*args):
            calls.append(args)
            if args[0] == 'openssl':
                assert '-verify' in args and '-rawin' in args and '-sigfile' in args
                if fault == 'signature':
                    raise subprocess.CalledProcessError(1, args)
                return 'Signature Verified Successfully'
            if args[:2] == ('docker', 'ps'):
                return name + ('\nsub2api' if fault == 'second_app' else '')
            if args[:2] == ('docker', 'inspect'):
                return ('wrong' if fault == 'image' else IMAGE) + ' healthy ' + network
            if args[-1] == '--version':
                commit = 'b' * 40 if fault == 'commit' else 'a' * 40
                version = '1.0' if fault == 'version' else '1.0-baiyu'
                return f'Sub2API {version} (commit: {commit}, built: 2026)'
            if 'wget' in args:
                assert args[-1] == 'http://127.0.0.1:' + ('19080' if network == 'host' else '18081') + '/internal/release'
                return json.dumps(dict(schema=1, instance_id=instance, ready=True, background_ready=fault != 'background',
                                       background_failed=False, draining=fault == 'draining'))
            if 'psql' in args:
                assert 'BEGIN READ ONLY' in args[-1] and 'ROLLBACK' in args[-1]
                return json.dumps([dict(CATALOG[0], checksum='a' * 64)] if fault == 'migration' else CATALOG)
            if args[0] == 'systemctl':
                assert args[1:] == ('is-active', 'nginx')
                return 'active'
            if args[0] == 'curl':
                assert '-k' not in args and args[-1].endswith('/health')
                wrong = fault == 'relay' and args[-2].endswith(ROUTES[2])
                return 'X-Sub2API-Instance: ' + ('old' if wrong else instance) + '\nX-Sub2API-Background-Ready: true\n\n200'
            raise AssertionError(args)

        monkeypatch.setattr(watchdog, 'ROOT', tmp_path)
        monkeypatch.setattr(watchdog, 'regular', lambda path: files[path.name].encode())
        monkeypatch.setattr(watchdog, 'command', command)
        return calls, files

    return setup


@pytest.mark.parametrize('mode', ['blue-green', 'downtime'])
@pytest.mark.parametrize('network', ['host', 'bridge'])
def test_signed_steady_state_requires_both_routes_and_live_runtime(host, mode, network):
    calls, _ = host(mode, network=network)
    assert check() == 'verified'
    assert [args[-2] for args in calls if '--resolve' in args] == [f'{ROUTES[0]}:443:{ip}' for ip in ROUTES[1:]]


@pytest.mark.parametrize('fault', ['slot', 'signature', 'trust', 'image', 'version', 'commit', 'route', 'relay',
                                   'migration', 'second_app', 'background', 'draining'])
def test_drift_and_missing_proof_never_pass(host, fault):
    host(fault=fault)
    with pytest.raises((watchdog.VerificationFailure, subprocess.CalledProcessError)):
        check()


def test_claim_requires_valid_signature_and_deadline_and_distinguishes_switch(host, monkeypatch, tmp_path):
    calls, files = host()
    claim = tmp_path / 'releases/.active-release'
    claim.mkdir()
    os.utime(claim, (90, 90))
    monkeypatch.setattr(watchdog.time, 'time', lambda: 100)
    assert check() == 'releasing'
    intent = tmp_path / 'backups/release-state' / RID / 'route-switch-intent'
    intent.parent.mkdir(parents=True)
    intent.touch()
    os.utime(intent, (99, 99))
    files[intent.name] = 'phase=candidate\nroute_port=18081\nprevious_port=18080\n'
    assert check() == 'switching'
    monkeypatch.setattr(watchdog.time, 'time', lambda: 9999)
    with pytest.raises(watchdog.VerificationFailure, match='stale_release'):
        check()
    assert all(args[0] == 'openssl' for args in calls)


@pytest.mark.parametrize('mode,phase,port,switched,success', [
    ('blue-green', 'unknown', '18081', False, False), ('blue-green', 'candidate', '18080', False, False),
    ('blue-green', 'candidate', '18081', True, True), ('blue-green', 'rollback', '18081', True, True),
    ('blue-green', 'final', '18081', True, True), ('blue-green', 'final', '18081', False, False),
    ('downtime', 'downtime', '18080', False, True), ('downtime', 'candidate', '18081', True, False),
])
def test_phase_must_match_mode_and_expire_after_rename(host, monkeypatch, tmp_path, mode, phase, port, switched, success):
    _, files = host(mode)
    (tmp_path / 'releases/.active-release').mkdir()
    name = 'route-switched' if switched else 'route-switch-intent'
    route = tmp_path / 'backups/release-state' / RID / name
    route.parent.mkdir(parents=True)
    route.touch()
    os.utime(route, (100, 100))
    files[name] = f'phase={phase}\nroute_port={port}\nprevious_port=18080\n'
    monkeypatch.setattr(watchdog.time, 'time', lambda: 200)
    if not success:
        with pytest.raises(watchdog.VerificationFailure, match='route_intent'):
            check()
        return
    assert check() == 'switching'
    monkeypatch.setattr(watchdog.time, 'time', lambda: 101 + watchdog.PHASE_TIMEOUTS[phase])
    with pytest.raises(watchdog.VerificationFailure, match='stale_phase'):
        check()


@pytest.mark.parametrize('change', ['rename', 'replace', 'malformed', 'stale', 'repeated'])
def test_route_rename_retries_once_and_alerts_on_real_faults(host, tmp_path, monkeypatch, change):
    _, files = host()
    monkeypatch.setattr(watchdog.time, 'time', lambda: 5000)
    (tmp_path / 'releases/.active-release').mkdir()
    route = tmp_path / 'backups/release-state' / RID / 'route-switch-intent'
    route.parent.mkdir(parents=True)
    route.touch()
    os.utime(route, (4900, 4900))
    switched = route.with_name('route-switched')
    contents = 'phase=candidate\nroute_port=18081\nprevious_port=18080\n'
    files[route.name] = files[switched.name] = contents
    reads = []
    original = watchdog.regular
    notify = Mock()
    command = watchdog.command

    def rename(path):
        if path in (route, switched):
            reads.append(path)
            if path == route:
                path.rename(switched)
                if change == 'malformed':
                    files[switched.name] = contents.replace('18081', '18080')
                if change == 'stale':
                    os.utime(switched, (1, 1))
                if change != 'replace':
                    raise FileNotFoundError()
            elif change == 'repeated':
                path.rename(route)
        return original(path)

    monkeypatch.setattr(watchdog, 'regular', rename)
    monkeypatch.setattr(watchdog, 'command', lambda *args, **kwargs: notify(**kwargs) if args[0] == 'curl' else command(*args))
    config = dict(CONFIG, HEALTHCHECKS_URL='https://example.test/monitor')
    failed = change not in ('rename', 'replace')
    assert watchdog.monitor(config, migration_planner.plan_migrations) == int(failed)
    assert reads == [route, switched]
    assert notify.call_count == 1 and ('/fail' in notify.call_args.kwargs['data']) == failed


def test_claim_appears_during_steady_state_error(host, monkeypatch, tmp_path):
    host()
    monkeypatch.setattr(watchdog.time, 'time', lambda: 200)

    def cutover(*args):
        claim = tmp_path / 'releases/.active-release'
        claim.mkdir()
        os.utime(claim, (150, 150))
        raise watchdog.VerificationFailure('runtime_image')

    monkeypatch.setattr(watchdog, 'verify_runtime', cutover)
    assert check() == 'releasing'


def test_claim_consumed_during_check_reloads_steady_state(host, monkeypatch, tmp_path):
    host()
    claim = tmp_path / 'releases/.active-release'
    claim.mkdir()
    original = watchdog.signed_claim

    def consume(directory, trust):
        if directory == claim:
            claim.rename(tmp_path / 'consumed')
            raise FileNotFoundError()
        return original(directory, trust)

    monkeypatch.setattr(watchdog, 'signed_claim', consume)
    assert check() == 'verified'


@pytest.mark.parametrize('fault', ['', 'checksum', 'image', 'proof', 'mount', 'prefix', 'unlisted', 'key',
                                   'recovered', 'recovered_other', 'recovered_phase', 'recovered_resigned',
                                   'recovered_mount', 'recovered_rw', 'recovered_nested', 'recovered_cmd',
                                   'recovered_progress', 'recovered_identity', 'recovered_key', 'recovered_file',
                                   'recovered_bytes', 'recovered_commit', 'recovered_plan', 'recovered_regressed'])
def test_only_signed_rollback_extensions_can_expand_old_catalog(host, monkeypatch, tmp_path, fault):
    host('downtime')
    original_command = watchdog.command
    original_regular = watchdog.regular
    identifier = '298-bbbbbbbbbbbb-2-bbbbbbbb'
    candidate = 'sha256:' + 'b' * 64
    extra = {'filename': '002_added.sql', 'checksum': 'e' * 64}
    recovered = fault.startswith('recovered')
    directory = tmp_path / 'releases' / identifier / ('.recovered' if recovered else 'rollback-input')
    directory.mkdir(parents=True)
    if recovered:
        state = tmp_path / 'backups/release-state' / identifier
        state.mkdir(parents=True)
        (state / 'bg-reverse-drained').write_text(identifier)
        (state / 'old-container-id').write_text('1' * 64 if fault == 'recovered_other' else '2' * 64)
        (state / 'bg-rollback-intent').write_text(f'{identifier}\nsub2api\n18080\n{IMAGE}\n')
        phase = 'candidate' if fault == 'recovered_phase' else 'rollback'
        (state / 'route-switched').write_text(f'phase={phase}\nroute_port=18080\nprevious_port=18081\n')
    forward = gate()
    forward['profile_id'] = 298
    catalog = CATALOG + [dict(extra, non_transactional=False)]
    baseline = dict(production_current_image_id=IMAGE, catalog_sha256=migration_planner.catalog_sha256(catalog),
                    checksum_policy_sha256=migration_planner.checksum_policy_sha256(), production_snapshot_sha256='f' * 64)
    forward['manifest'].update(baseline, release_id=identifier, profile='298', commit_sha='b' * 40,
                               migration_catalog=catalog, online_migration={'schema': 1, 'steps': [dict(extra, kind='expand',
                                                                                         raw_sha256='1' * 64)]})
    forward['evidence'].update(baseline, candidate_image_id=candidate,
                               migration_evidence={'existing_checksums_verified': True, 'pending': []},
                               online_migration=dict(old_image_id=IMAGE, candidate_image_id=candidate,
                                                     old_read_write_verified=True, candidate_read_write_verified=True,
                                                     concurrent_writes_verified=True, rollback_read_write_verified=fault != 'proof',
                                                     completed_prefix=[] if fault == 'prefix' else [extra]))
    if recovered:
        restart = tmp_path / 'releases' / RID / 'restart-input'
        (restart / 'active').mkdir(parents=True)
        original = json.loads(json.dumps(forward))
        if fault != 'recovered_regressed':
            original['evidence']['online_migration'].pop('completed_prefix')
            original['evidence']['migration_evidence']['pending'] = [extra]
        else:
            forward['evidence']['online_migration'].pop('completed_prefix')
            forward['evidence']['migration_evidence']['pending'] = [extra]
        if fault == 'recovered_commit':
            original['manifest']['commit_sha'] = 'b' * 39 + 'c'
        if fault == 'recovered_plan':
            original['manifest']['online_migration']['steps'][0]['raw_sha256'] = '2' * 64
        if fault == 'recovered_resigned':
            original['manifest']['created_at'] -= 1
        instance = RID + '-active'
        script = (doctor.RELEASE_PACKAGE_ROOT.parent / 'maintenance/release/rollback-input.sh').read_text()
        launcher = script.split("cat <<'SH'\n", 1)[1].split('\nSH\n', 1)[0] + '\n'
        restart_files = {'start.sh': launcher, 'instance': instance + '\n', 'image': IMAGE + '\n',
                         'active/identity': f'{instance}\n{IMAGE}\n{candidate}\n{identifier}\n',
                         'active/progress': '2\n' if fault == 'recovered_progress' else '1\n',
                         'active/gate.json': json.dumps(original), 'active/gate.sig': 'signature',
                         'active/gate.pub': 'untrusted' if fault == 'recovered_key' else 'trust'}
        if fault == 'recovered_identity':
            restart_files['active/identity'] = restart_files['active/identity'].replace(instance, 'wrong')
        if fault == 'recovered_file':
            restart_files['start.sh'] += 'exit 0\n'

    def regular(path):
        if recovered and restart in path.parents:
            return restart_files[path.relative_to(restart).as_posix()].encode()
        if recovered and path.parent == state:
            return path.read_bytes()
        if recovered and path.parent == directory and path.name in ('marker', 'release_id'):
            return ('release_id=' + identifier).encode()
        if path.parent == directory and path.name == 'gate.json':
            return json.dumps(forward).encode()
        if path.name == 'gate.pub':
            return b'other' if fault == 'key' else b'trust'
        return original_regular(path)

    def command(*args):
        if 'inspect' in args and '.Config.Cmd' in args[-2]:
            mount = {'Type': 'bind', 'Source': str(restart), 'Destination': watchdog.RESTART_ROOT,
                     'RW': fault == 'recovered_rw'}
            mounts = [] if fault == 'recovered_mount' else [mount]
            if fault == 'recovered_nested':
                mounts.append(dict(mount, Destination=watchdog.RESTART_ROOT + '/active'))
            launch = ['/bin/sh', watchdog.RESTART_ROOT + '/start.sh'] if fault != 'recovered_cmd' else ['/app/sub2api']
            return '\n'.join(['2' * 64 + ' ' + IMAGE + ' true', '["/app/docker-entrypoint.sh"]',
                              json.dumps(launch), json.dumps(mounts), 'SUB2API_INSTANCE_ID=' + instance])
        if 'sha256sum' in args:
            assert args[:5] == ('docker', 'exec', '-u', 'sub2api', '2' * 64)
            if fault == 'recovered_bytes':
                return 'changed'
            return '\n'.join(hashlib.sha256(data.encode()).hexdigest() + '  ' + watchdog.RESTART_ROOT + '/' + name
                             for name, data in restart_files.items())
        if 'psql' in args:
            row = dict(extra, checksum='9' * 64) if fault == 'checksum' else extra
            return json.dumps(CATALOG + [row] + ([dict(extra, filename='003_extra.sql')] if fault == 'unlisted' else []))
        if 'inspect' in args and '.Config.Env' in args[-2]:
            if recovered:
                return ''
            lines = ['SUB2API_ROLLBACK_GATE=/input/gate.json', 'SUB2API_RELEASE_ID=' + identifier,
                     'SUB2API_OLD_IMAGE_ID=' + (candidate if fault == 'image' else IMAGE),
                     'SUB2API_CANDIDATE_IMAGE_ID=' + candidate]
            for filename in ('gate.json', 'gate.sig', 'gate.pub'):
                lines.append(f'mount /input/{filename} {directory / filename}')
            return '\n'.join(lines[:-1] if fault == 'mount' else lines)
        return original_command(*args)

    monkeypatch.setattr(watchdog, 'regular', regular)
    monkeypatch.setattr(watchdog, 'command', command)
    if fault and fault not in ('recovered', 'recovered_resigned'):
        with pytest.raises(watchdog.VerificationFailure):
            check()
    else:
        assert check() == 'verified'


def test_notify_failure_only_discloses_allowlisted_status(monkeypatch, capsys):
    config = dict(CONFIG, HEALTHCHECKS_URL='https://example.test/secret')
    command = Mock()
    monkeypatch.setattr(watchdog, 'command', command)
    monkeypatch.setattr(watchdog, 'verify', Mock(side_effect=RuntimeError('secret failure')))
    assert watchdog.monitor(config, None) == 1
    assert 'secret' not in str(command.call_args.args)
    assert 'secret/fail' in command.call_args.kwargs['data']
    assert watchdog.monitor(CONFIG, None) == 2
    monkeypatch.setattr(watchdog, 'verify', Mock(return_value='verified'))
    assert watchdog.monitor(config, None) == 0
    assert '/fail' not in command.call_args.kwargs['data']
    assert 'secret' not in capsys.readouterr().out


def test_doctor_embeds_only_read_only_check_and_timer_is_independent():
    assert doctor.version_probe_script({'name': '296'}, KEY) == ''
    script = doctor.version_probe_script(dict(name='297', public_domain=ROUTES[0], direct_public_ip=ROUTES[1],
                                               relay_public_ip=ROUTES[2]), KEY)
    probe = script.split("'SUB2API_VERSION_PROBE'\n")[1].split('\nSUB2API_VERSION_PROBE')[0]
    compile(probe, '<doctor>', 'exec')
    assert "__name__ = 'release_doctor'" in probe
    bash = Path('C:/Program Files/Git/bin/bash.exe')
    executable = str(bash) if bash.is_file() else shutil.which('bash')
    if executable:
        subprocess.run([executable, '--noprofile', '--norc', '-n'], input=script, text=True, check=True, timeout=10)
    timer = (doctor.RELEASE_PACKAGE_ROOT / 'sub2api-version-watchdog.timer').read_text()
    unit = (doctor.RELEASE_PACKAGE_ROOT / 'sub2api-version-watchdog.service').read_text()
    assert 'OnCalendar=*-*-* *:00/5:00' in timer and 'Persistent=yes' in timer
    assert 'Wants=network-online.target' in unit and 'After=docker.service network-online.target nginx.service' in unit
    assert 'is-enabled sub2api-version-watchdog.timer' in script and 'is-active sub2api-version-watchdog.timer' in script
    assert 'ProtectSystem=strict' in unit and '-I -B ' in unit and 'EnvironmentFile=/etc/sub2api-version-watchdog.env' in unit


@pytest.mark.parametrize('extra,mode,success', [('', '', True), ('instance_id=old\n', '', False),
                                               ('', 'downtime', False), ('release_id=malformed\n', '', False)])
def test_doctor_first_downtime_bootstrap_requires_exact_legacy_slot(tmp_path, extra, mode, success):
    git_bash = Path('C:/Program Files/Git/bin/bash.exe')
    executable = str(git_bash) if git_bash.is_file() else shutil.which('bash')
    if not executable:
        pytest.skip('Bash required')
    (tmp_path / 'slot').write_bytes(f'container=sub2api\nport=18080\nimage_id={IMAGE}\n{extra}'.encode())
    script = doctor.version_probe_script(dict(name='297', public_domain=ROUTES[0], direct_public_ip=ROUTES[1],
                                               relay_public_ip=ROUTES[2]), KEY)
    setup = f'''set -Eeuo pipefail
active_slot=slot active_container=sub2api active_port=18080 active_image={IMAGE}
docker() {{ echo 'SUB2API_RELEASE_MODE={mode}'; }}
systemctl() {{ [[ $1 == show ]] && echo loaded; }}
'''
    result = subprocess.run([executable, '--noprofile', '--norc', '-s'], input=setup + script, text=True,
                            cwd=tmp_path, capture_output=True, timeout=30)
    assert (result.returncode == 0) == success, result.stderr


@pytest.mark.parametrize('scenario', ['first', 'ready', 'service_failed', 'enable_failed', 'inactive', 'unknown'])
def test_timer_activation_after_consumption_is_idempotent_and_strict(tmp_path, scenario):
    git_bash = Path('C:/Program Files/Git/bin/bash.exe')
    executable = str(git_bash) if git_bash.is_file() else shutil.which('bash')
    if not executable:
        pytest.skip('Bash required')
    runner = Mock()
    runner.deployment_environment.direct_route = {'target_node': 'fixture'}
    runner.run.return_value.values = {'version_watchdog_timer': 'active'}
    doctor.ensure_version_watchdog(runner, '297', 'downtime')
    node, script, fields = runner.run.call_args.args
    assert node == 'fixture' and fields == {'version_watchdog_timer'}
    setup = '''systemctl() {
  case "$1" in
    is-enabled) if [[ $scenario == unknown ]]; then echo disabled; return 2; fi
                if [[ $scenario == ready || -f enabled ]]; then echo enabled; else echo disabled; return 1; fi ;;
    is-active) if [[ $scenario == ready || ( -f enabled && $scenario != inactive ) ]]; then echo active; else echo inactive; return 3; fi ;;
    start) [[ $2 == sub2api-version-watchdog.service ]] && touch started && [[ $scenario != service_failed ]] ;;
    --quiet) [[ -f started && $* == '--quiet enable --now sub2api-version-watchdog.timer' && $scenario != enable_failed ]] && touch enabled ;;
    *) return 8 ;;
  esac
}
'''
    result = subprocess.run([executable, '--noprofile', '--norc', '-s'], input='scenario=' + scenario + '\n' + setup + script,
                            text=True, cwd=tmp_path, capture_output=True, timeout=30)
    assert (result.returncode == 0) == (scenario in ('ready', 'first')), result.stderr
    assert (tmp_path / 'started').exists() == (scenario not in ('ready', 'unknown'))
    assert (tmp_path / 'enabled').exists() == (scenario in ('first', 'inactive'))


def test_timer_only_activates_for_new_downtime_and_needs_exact_receipt():
    runner = Mock()
    doctor.ensure_version_watchdog(runner, '296', 'downtime')
    doctor.ensure_version_watchdog(runner, '297', 'blue-green')
    assert not runner.mock_calls
    runner.deployment_environment.direct_route = {'target_node': 'fixture'}
    runner.run.return_value.values = {}
    with pytest.raises(doctor.DoctorFailure):
        doctor.ensure_version_watchdog(runner, {'name': '297'}, 'downtime')

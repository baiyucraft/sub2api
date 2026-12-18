from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from release import capacity, production
from release.doctor import ReleaseDoctor
from release.migration_planner import migration_checksum, plan_migrations
from release.paths import WORKSPACE


RELEASE = '294-aaaaaaaaaaaa-1-aaaaaaaa'
GIB = capacity.GIB
PROFILE = {'minimum_rack_free_bytes': 10 * GIB, 'minimum_backup_free_bytes': 5 * GIB, 'minimum_free_after_bytes': 2 * GIB}
DOWNTIME_ASSET = '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/downtime.sh'


def signed_downtime():
    digest = hashlib.sha256((production.MAINTENANCE_ROOT / 'downtime.sh').read_bytes()).hexdigest()
    return {'schema': 2, 'deployment_mode': 'downtime', 'release_asset_sha256': {DOWNTIME_ASSET: digest}}


def sample(node, script, fields, timeout):
    assert timeout == 120 and node in {'prod', 'store', 'local_vm'}
    values = {name: '1' for name in fields}
    for name in fields:
        if name.endswith('_free_bytes'):
            values[name] = str(100 * GIB)
        elif name.endswith('_bytes'):
            values[name] = str(GIB)
    return SimpleNamespace(values=values)


@pytest.fixture
def doctor():
    instance = ReleaseDoctor.__new__(ReleaseDoctor)
    instance.profile = PROFILE
    instance.environment = SimpleNamespace(direct_route={'target_node': 'prod'}, deployment={'backup_upload': {'node': 'store'}},
                                           assert_current=Mock())
    instance.runner = Mock(spec=capacity.SSHRunner)
    instance.runner.run.side_effect = sample
    return instance


@pytest.mark.parametrize('mode', ['fast', 'specialized', 'full'])
def test_doctor_aggregates_concurrent_writes_without_crediting_retention(doctor, tmp_path, mode):
    report = doctor.check_peak_capacity(tmp_path, RELEASE, mode)
    assert report == json.loads((tmp_path / 'capacity-preflight.json').read_bytes())
    assert report['status'] == 'verified'
    assert [call.args[0] for call in doctor.runner.run.call_args_list] == ['prod', 'store', 'local_vm']
    doctor.runner.run_with_input.assert_not_called()
    nodes = report['nodes']
    for role in nodes:
        assert len(nodes[role]['filesystems']) == 1
        assert nodes[role]['cleanup_review']['credited_bytes'] == 0
    rack = nodes['racknerd']['filesystems'][0]
    backup = nodes['backup']['filesystems'][0]
    encrypted = report['estimates']['encrypted_bytes']
    daily = report['estimates']['next_daily_bytes']
    assert encrypted == 2 * GIB + capacity.ARCHIVE_MARGIN
    assert daily == encrypted
    assert backup['phase_bytes'] == {'promotion': 2 * encrypted, 'next_daily': 2 * encrypted + daily}
    assert backup['required_bytes'] == 5 * GIB + capacity.UPLOAD_RESERVE_BYTES + 2 * encrypted + daily
    assert rack['phase_bytes']['online_backup'] == 5 * encrypted + 3 * GIB
    assert ('snapshot' in rack['phase_bytes']) == (mode != 'fast')
    assert nodes['vm']['filesystems'][0]['required_bytes'] > 8 * GIB


@pytest.mark.parametrize('node,partition', [('prod', 'state'), ('store', 'daily'), ('local_vm', 'database')])
def test_separate_mount_shortfall_blocks_even_with_older_copies(doctor, tmp_path, node, partition):
    def low_space(host, *args, **kwargs):
        result = sample(host, *args, **kwargs)
        if host == node:
            result.values[partition + '_device'] = '2'
            result.values[partition + '_free_bytes'] = '1'
        return result

    doctor.runner.run.side_effect = low_space
    with pytest.raises(RuntimeError, match='insufficient release peak'):
        doctor.check_peak_capacity(tmp_path, RELEASE, 'specialized')
    saved = json.loads((tmp_path / 'capacity-preflight.json').read_bytes())
    assert saved['status'] == 'insufficient'
    failed = [item for value in saved['nodes'].values() for item in value['filesystems'] if not item['sufficient']]
    assert len(failed) == 1 and failed[0]['paths'] == [partition]
    assert failed[0]['shortfall_bytes'] == failed[0]['required_bytes'] - 1


@pytest.mark.parametrize('value', [None, '', '-1', '01', '0', 'secret', '9' * 19])
def test_unproven_measurements_are_redacted_and_never_pass(doctor, tmp_path, value):
    def invalid(*args, **kwargs):
        result = sample(*args, **kwargs)
        result.values['database_bytes'] = value
        return result

    doctor.runner.run.side_effect = invalid
    with pytest.raises(RuntimeError, match='capacity measurement'):
        doctor.check_peak_capacity(tmp_path, RELEASE, 'fast')
    raw = (tmp_path / 'capacity-preflight.json').read_bytes()
    assert json.loads(raw)['status'] == 'unproven' and b'secret' not in raw


def test_actual_gate_archive_rechecked_before_asset_upload(doctor, tmp_path):
    gate = tmp_path / 'gate'
    gate.mkdir()
    content = gzip.compress(b'fixture' * 2000)
    (gate / 'candidate.tar.gz').write_bytes(content)
    result = capacity.check_peak_capacity(doctor.runner, doctor.environment, PROFILE, tmp_path, RELEASE, 'fast', len(content))
    assert result['candidate'] == {'candidate_size': len(content), 'unpacked_bytes': 14000}
    assert capacity.promotion_reserve(result, 10 * GIB) == 10 * GIB
    assert capacity.promotion_reserve(result, 10) == result['estimates']['next_daily_bytes']
    assert set(result['nodes']) == {'backup', 'racknerd'}
    with pytest.raises(RuntimeError, match='image size'):
        capacity.check_peak_capacity(doctor.runner, doctor.environment, PROFILE, tmp_path, RELEASE, 'fast', len(content) + 1)
    assert json.loads((tmp_path / 'capacity-production.json').read_bytes())['status'] == 'unproven'


def test_separate_daily_storage_does_not_consume_release_partition(doctor, tmp_path):
    def separate(host, *args, **kwargs):
        result = sample(host, *args, **kwargs)
        if host == 'store':
            result.values['daily_device'] = '3'
        return result

    doctor.runner.run.side_effect = separate
    result = doctor.check_peak_capacity(tmp_path, RELEASE, 'full')
    devices = result['nodes']['backup']['filesystems']
    assert devices[0]['peak_write_bytes'] == result['estimates']['encrypted_bytes']
    assert devices[1]['peak_write_bytes'] == devices[0]['peak_write_bytes'] + result['estimates']['next_daily_bytes']
    assert capacity.promotion_reserve(result, 50 * GIB) == 50 * GIB


@pytest.mark.parametrize('shared', [True, False])
def test_production_rechecks_actual_transport_and_daily_at_promotion(doctor, tmp_path, monkeypatch, shared):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.profile, release.environment, release.runner = PROFILE, doctor.environment, doctor.runner
    release.gate_dir, release.release_id = tmp_path / 'gate', RELEASE
    release.capacity_report = {'estimates': {'next_daily_bytes': 100}}
    release.stage = Mock()
    release._generate_backup = Mock(return_value={'artifact_size': '120', 'artifact_sha256': 'digest',
                                                  'transport_artifact': 'transport', 'local_restore_point_ready': 'true'})
    minimum = PROFILE['minimum_backup_free_bytes'] + capacity.UPLOAD_RESERVE_BYTES
    maintenance = Mock(return_value={'last_required_free_bytes': minimum + 120 + (120 if shared else 0)})
    monkeypatch.setattr(production, 'ensure_backup_capacity', maintenance)
    release.run_remote = Mock(side_effect=[{'release_sha256': 'digest', 'release_free_bytes': str(minimum)}, {'cleanup': 'true'}])
    if shared:
        with pytest.raises(RuntimeError, match='insufficient backup capacity'):
            release.backup()
    else:
        release.backup()
    assert maintenance.call_args.kwargs == {'pending_write_bytes': 120, 'next_daily_bytes': 120}
    assert 'NEXT_DAILY_BYTES=120' in release.run_remote.call_args_list[0].args[1]


def test_296_physical_database_dump_archive_and_vm_are_distinct(doctor, tmp_path):
    release_id = '296-bbbbbbbbbbbb-1-bbbbbbbb'
    name = '318_activity_spend_floors.sql'
    checksum = migration_checksum((WORKSPACE / 'backend/migrations' / name).read_bytes())
    catalog = [{'filename': name, 'checksum': checksum}]
    plan = plan_migrations(catalog, [])
    manifest = {'release_id': release_id, 'migration_catalog': catalog, 'catalog_sha256': plan['catalog_sha256']}
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    (tmp_path / 'production-snapshot.json').write_text(json.dumps({'plan': plan, 'schema_migrations': []}))
    physical, dump, redis, config = 19312514751, 1757696041, 51554904, 213973750
    production_free, vm_free, image = 20456108032, 42363936768, 280517964
    payload = dump + redis + config

    def sized(host, *args, **kwargs):
        result = sample(host, *args, **kwargs)
        for key in result.values:
            if key.endswith('_free_bytes') and host != 'store':
                result.values[key] = str(production_free if host == 'prod' else vm_free)
        if host == 'prod':
            result.values.update(database_bytes=str(physical), image_bytes=str(image), redis_bytes=str(redis),
                                 data_bytes=str(config), log_bytes='0', latest_daily_bytes=str(payload),
                                 previous_daily_bytes=str(payload - 10000000), recent_release_bytes='0')
        if host == 'local_vm':
            result.values.update(database_bytes=str(2 * GIB), image_bytes=str(image))
        return result

    doctor.runner.run.side_effect = sized
    with pytest.raises(RuntimeError, match='on racknerd$'):
        doctor.check_peak_capacity(tmp_path, release_id, 'full')
    report = json.loads((tmp_path / 'capacity-preflight.json').read_bytes())
    estimate = report['estimates']
    assert estimate['encrypted_bytes'] == 2090333559
    assert estimate['migration_kind'] == 'empty_table' and estimate['migration_bytes'] == 64 * 1024 ** 2
    rack = report['nodes']['racknerd']['filesystems'][0]
    assert rack['required_bytes'] == 10 * GIB + 5 * 2090333559 + 3 * image
    assert rack['shortfall_bytes'] == rack['required_bytes'] - production_free
    assert rack['phase_bytes']['migration'] == 3 * 2090333559 + 3 * image + estimate['migration_bytes']
    assert report['nodes']['vm']['sufficient'] and estimate['probe_database_bytes'] == physical
    observed = {role: info['measurements'] for role, info in report['nodes'].items()}
    for name in capacity.FILESYSTEMS['racknerd']:
        observed['racknerd'][name + '_free_bytes'] = rack['required_bytes']
    assert capacity.plan_capacity(PROFILE, observed, 'full', migration='empty_table')['status'] == 'verified'
    assert capacity.plan_capacity(PROFILE, observed, 'full')['status'] == 'insufficient'


def test_missing_history_and_observed_growth(doctor):
    rack = capacity.measure(doctor.runner, 'prod', 'racknerd')
    backup = capacity.measure(doctor.runner, 'store', 'backup')
    rack.update(database_bytes=20 * GIB, log_bytes=0, latest_daily_bytes=3 * GIB, previous_daily_bytes=2 * GIB)
    growing = capacity.backup_estimates(rack, backup)
    assert growing['growth_bytes'] == GIB and growing['encrypted_bytes'] == 4 * GIB
    assert growing['next_daily_bytes'] == 5 * GIB
    rack.update(latest_daily_bytes=0, previous_daily_bytes=0, recent_release_bytes=0)
    fallback = capacity.backup_estimates(rack, backup)
    assert fallback['backup_source'] == 'physical_fallback' and fallback['encrypted_bytes'] > 22 * GIB
    rack.update(latest_daily_bytes=1024, recent_release_bytes=2048)
    assert capacity.backup_estimates(rack, backup) == fallback
    rack.update(previous_daily_bytes=3 * GIB)
    single = capacity.backup_estimates(rack, backup)
    assert single['backup_source'] == 'recent_daily' and single['encrypted_bytes'] == 3 * GIB + (3 * GIB // 10)


def test_recent_inventory_selects_daily_and_release_separately(tmp_path):
    bash = Path('C:/Program Files/Git/bin/bash.exe')
    executable = str(bash) if bash.is_file() else shutil.which('bash')
    if not executable:
        pytest.skip('Bash required')
    for name, size in [('20261216T000000Z', 100), ('20261215T000000Z', 75), ('20261214T000000Z', 999),
                       (RELEASE + '-20261216T010000Z', 150), ('20261217T010000Z', 2000)]:
        path = tmp_path / f'sub2api-{name}.tar.age'
        path.write_bytes(b'x' * size)
    os.utime(path, (1_600_000_000, 1_600_000_000))
    inventory = capacity.PROBES['racknerd'].split('find /opt/sub2api/backups/automated ', 1)[1]
    script = 'set -Eeuo pipefail\nfind . ' + inventory.split(capacity.DOCKER_PROBE, 1)[0]
    result = subprocess.run([executable, '--noprofile', '--norc'], input=script, text=True, cwd=tmp_path,
                            check=True, capture_output=True, timeout=20)
    assert result.stdout.splitlines() == ['latest_daily_bytes=100', 'previous_daily_bytes=75', 'recent_release_bytes=150']


def test_migration_allowance_requires_matching_plan_and_exact_sql(tmp_path):
    name = '318_activity_spend_floors.sql'
    catalog = [{'filename': name, 'checksum': 'f' * 64}]
    pending = plan_migrations(catalog, [])
    manifest = {'release_id': RELEASE, 'migration_catalog': catalog, 'catalog_sha256': pending['catalog_sha256']}
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    path = tmp_path / 'production-snapshot.json'
    path.write_text(json.dumps({'plan': pending, 'schema_migrations': []}))
    assert capacity.migration_kind(tmp_path, RELEASE) == 'unknown'
    path.write_text(json.dumps({'plan': pending, 'schema_migrations': catalog}))
    with pytest.raises(RuntimeError, match='migration plan mismatch'):
        capacity.migration_kind(tmp_path, RELEASE)
    path.write_text(json.dumps({'plan': plan_migrations(catalog, catalog), 'schema_migrations': catalog}))
    assert capacity.migration_kind(tmp_path, RELEASE) == 'none'


def test_vm_budget_stages_inputs_extraction_output_and_existing_floor(doctor):
    observations = {role: capacity.measure(doctor.runner, host, role) for role, host in
                    [('racknerd', 'prod'), ('backup', 'store'), ('vm', 'local_vm')]}
    vm = observations['vm']
    vm.update(input_device=2, gates_device=3, database_bytes=18 * GIB)
    for mode in ('fast', 'specialized'):
        result = capacity.plan_capacity(PROFILE, observations, mode, migration='none')
        devices = result['nodes']['vm']['filesystems']
        inputs, gates = devices[1]['phase_bytes'], devices[2]['phase_bytes']
        snapshot = result['estimates']['snapshot_bytes']
        assert result['estimates']['probe_database_bytes'] == (18 * GIB if mode == 'fast' else GIB)
        assert inputs['restore'] == 0 and inputs['build'] == snapshot
        assert gates['gate_output'] == gates['restore'] + 2 * GIB
        assert devices[0]['required_bytes'] == 39 * GIB + 1 + devices[0]['phase_bytes']['post_build']
        if mode != 'fast':
            assert inputs['extract'] == gates['extract'] == snapshot > 0


def test_historical_gate_defaults_to_specialized_before_upload(doctor, tmp_path, monkeypatch):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.profile, release.environment, release.runner = PROFILE, doctor.environment, doctor.runner
    release.gate_dir, release.release_id = tmp_path / 'gate', RELEASE
    release.manifest, release.evidence = {'schema': 2}, {'candidate_size': 10}
    release.claimed, release.result = False, {}
    release.remote_gate_claimed = release.remote_active_claim_exists = Mock(return_value=False)
    release.stage = Mock()
    release.upload_assets = Mock(side_effect=RuntimeError('stop at upload'))
    monkeypatch.setattr(production, 'ensure_backup_capacity', Mock())
    check = Mock()
    monkeypatch.setattr(production, 'check_peak_capacity', check)
    with pytest.raises(RuntimeError, match='stop at upload'):
        release.execute()
    assert check.call_args.args[-2:] == ('specialized', 10)


def test_legacy_signed_downtime_skips_missing_observer_only(tmp_path, monkeypatch):
    monkeypatch.setattr(production, 'MAINTENANCE_ROOT', tmp_path)
    script = tmp_path / 'downtime.sh'
    script.write_bytes(b'assert_downtime_online() { true; }\n')
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.manifest = signed_downtime()
    release.observe_downtime_requests, release.migration_preflight_v2, release.backup = Mock(), Mock(), Mock()
    release.prepare_downtime()
    release.observe_downtime_requests.assert_not_called()
    release.migration_preflight_v2.assert_called_once_with(online=True)
    release.backup.assert_called_once_with()
    script.write_bytes(b'changed')
    with pytest.raises(RuntimeError, match='differs from signed Gate'):
        release.prepare_downtime()


def test_production_capacity_failure_stops_before_stage_and_freeze(doctor, tmp_path, monkeypatch):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.profile, release.environment, release.runner = PROFILE, doctor.environment, doctor.runner
    release.gate_dir, release.release_id = tmp_path / 'gate', RELEASE
    release.evidence = {'candidate_size': 1024}
    release.manifest = {'schema': 2, 'recovery_gate': {'mode': 'fast'}}
    release.claimed, release.result = False, {}
    release.remote_gate_claimed = release.remote_active_claim_exists = Mock(return_value=False)
    release.upload_assets, release.freeze, release.stage = Mock(), Mock(), Mock()
    monkeypatch.setattr(production, 'ensure_backup_capacity', Mock())
    monkeypatch.setattr(production, 'check_peak_capacity', Mock(side_effect=RuntimeError('insufficient peak')))
    with pytest.raises(RuntimeError, match='insufficient peak'):
        release.execute()
    release.upload_assets.assert_not_called()
    release.freeze.assert_not_called()


PG_PARENT = {'Type': 'volume', 'Destination': '/var/lib/postgresql', 'Source': 'ROOT/volume'}
PG_CHILD = {'Type': 'bind', 'Destination': '/var/lib/postgresql/data', 'Source': 'ROOT/bind data'}


@pytest.mark.parametrize('mounts,directory,expected', [
    ([PG_PARENT, PG_CHILD], '/var/lib/postgresql/data', 'bind data'),
    ([PG_CHILD, PG_PARENT], '/var/lib/postgresql/data/base', 'bind data/base'),
    ([PG_PARENT], '/var/lib/postgresql/18/docker', 'volume/18/docker'),
    ([PG_CHILD], '/var/lib/postgresql/data', 'bind data'),
    ([PG_PARENT, PG_CHILD], '/var/lib/postgresql/data2', 'volume/data2'),
    ([PG_PARENT, PG_CHILD, PG_CHILD], '/var/lib/postgresql/data', None),
    ([PG_CHILD], '/var/lib/postgresql/data2', None),
    ([], '/var/lib/postgresql/data', None),
    ([PG_PARENT], 'relative', None),
    ([PG_PARENT], '/var/lib/postgresql/../etc', None),
    ([PG_PARENT, dict(PG_CHILD, Destination='relative')], '/var/lib/postgresql/data', None),
    ([PG_PARENT, dict(PG_CHILD, Type='tmpfs')], '/var/lib/postgresql/data', None),
    ([PG_PARENT, dict(PG_CHILD, Source='ROOT/../volume')], '/var/lib/postgresql/data', None),
    ([dict(PG_CHILD, Source='ROOT/missing')], '/var/lib/postgresql/data', None),
    ([PG_CHILD], '/var/lib/postgresql/data', 'wrong-inode'),
    ([PG_CHILD], '/var/lib/postgresql/data', 'wrong-device'),
    ([PG_CHILD], '/var/lib/postgresql/data', 'symlink'),
    ([PG_CHILD], '/var/lib/postgresql/data', 'replaced'),
])
def test_postgres_storage_requires_verified_deepest_mount(tmp_path, mounts, directory, expected):
    bash = Path('C:/Program Files/Git/bin/bash.exe')
    executable = str(bash) if bash.is_file() else shutil.which('bash')
    if not executable:
        pytest.skip('Bash required')
    for name in ('volume/18/docker', 'volume/data2', 'bind data/base'):
        (tmp_path / name).mkdir(parents=True)
    script = r'''
set -Eeuo pipefail
python3() { "$PYTHON" "$@" | tr -d '\r'; }
storage() { printf '%s %s %s\n' "$1" "$database" "${2#"$PWD/"}"; }
pg_client=(psql)
docker() {
  case "$1:$3" in
    inspect:'{{.Id}}')
      if [[ $CASE == replaced && -n ${pg_id:-} ]]; then printf '%064d\n' 2; else printf '%064d\n' 1; fi ;;
    inspect:'{{json .Mounts}}') echo "${MOUNTS//ROOT/$PWD}" ;;
    exec:psql) [[ $* == *'SHOW data_directory'* ]] && printf '123\n%s\n' "$DIRECTORY" ;;
    exec:readlink) if [[ $CASE == symlink ]]; then echo /elsewhere; else echo "$DIRECTORY"; fi ;;
    exec:stat)
      case "$CASE" in
        wrong-inode) stat -Lc '%d:%i' -- volume ;;
        wrong-device) stat -Lc '9999999999:%i' -- 'bind data' ;;
        symlink|replaced) stat -Lc '%d:%i' -- 'bind data' ;;
        *) stat -Lc '%d:%i' -- "$CASE" ;;
      esac ;;
    *) return 1 ;;
  esac
}
''' + capacity.POSTGRES_STORAGE
    env = dict(os.environ, PYTHON=sys.executable.replace('\\', '/'), MSYS2_ARG_CONV_EXCL='*',
               MOUNTS=json.dumps(mounts), DIRECTORY=directory, CASE=expected or 'bind data')
    result = subprocess.run([executable, '--noprofile', '--norc'], input=script, text=True,
                            cwd=tmp_path, env=env, capture_output=True, timeout=15)
    if expected in (None, 'wrong-inode', 'wrong-device', 'symlink', 'replaced'):
        assert result.returncode != 0 and not result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout == f'database 123 {expected}\n'


def test_storage_probes_are_read_only_and_syntactically_valid():
    bash = Path('C:/Program Files/Git/bin/bash.exe')
    executable = str(bash) if bash.is_file() else shutil.which('bash')
    if not executable:
        pytest.skip('Bash required')
    for script in capacity.PROBES.values():
        assert all(action not in script for action in ('rm -', 'prune', 'mktemp', 'flock', 'apply ', 'dry-run'))
        subprocess.run([executable, '--noprofile', '--norc', '-n'], input=script, text=True, check=True, timeout=10)


def test_observation_overlaps_online_work_and_rechecks_persistent_connections():
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.manifest = signed_downtime()
    started, finished = threading.Event(), threading.Event()
    events = []

    def observe(ready):
        started.set()
        assert ready.wait(5) and finished.is_set()
        events.append('sample')
        return {'persistent_connections': '1' if events.count('sample') == 1 else '0', 'samples': '1',
                'peak_persistent_connections': '1'}

    def backup():
        assert started.wait(5)
        events.append('backup')
        finished.set()

    release.observe_downtime_requests = observe
    release.backup = backup
    release.migration_preflight_v2 = Mock()
    release.stage = Mock()
    release.prepare_downtime()
    release.migration_preflight_v2.assert_called_once_with(online=True)
    assert events == ['backup', 'sample', 'sample']
    assert release.stage.call_args.args[0] == 'downtime_requests_checked'
    assert release.stage.call_args.args[1]['samples'] == '2'
    assert release.stage.call_args.args[1]['wait_result'] == 'quiet'


def test_busy_observer_preserves_graceful_drain_and_unknown_blocks(monkeypatch):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.manifest = signed_downtime()
    release.migration_preflight_v2, release.backup, release.stage = Mock(), Mock(), Mock()
    release.observe_downtime_requests = Mock(return_value={'persistent_connections': '1'})
    monkeypatch.setattr(production, 'time', SimpleNamespace(monotonic=Mock(side_effect=[0, 120])))
    release.prepare_downtime()
    assert release.stage.call_args.args[1]['wait_result'] == 'graceful_drain_required'
    release.stage.reset_mock()
    release.observe_downtime_requests.side_effect = RuntimeError('unknown sample')
    with pytest.raises(RuntimeError, match='unknown sample'):
        release.prepare_downtime()
    release.stage.assert_not_called()


@pytest.mark.parametrize('connections', ['0', '2', 'bad', None])
def test_request_observation_only_accepts_bounded_counts(doctor, connections):
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.runner, release.environment = doctor.runner, doctor.environment
    release.release_dir, release.active_assets = '/fixture', '/assets'
    release._resolve_host = Mock(return_value='prod')
    release.runner.run.side_effect = None
    release.runner.run.return_value.values = {'active_connections': '1', 'persistent_connections': connections}
    ready = threading.Event()
    ready.set()
    if connections == '0':
        assert release.observe_downtime_requests(ready)['samples'] == '1'
        assert 'deploy_dir=/opt/sub2api' in release.runner.run.call_args.args[1]
    else:
        with pytest.raises(RuntimeError, match='invalid downtime request'):
            release.observe_downtime_requests(ready)


def test_online_work_only_moves_verified_replay_hooks():
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.manifest = {'schema': 2}
    release.deployment_mode = 'downtime'
    release.active_assets, release.release_dir = '/assets', '/fixture'
    replay = [name for name, hook in production.HOOK_REGISTRY.items() if hook.get('replay')]
    release.migration_plan = {'existing': [{'filename': replay[0], 'status': 'verified'}]}
    release.evidence = {'migration_evidence': {'pending': [{'filename': replay[1]}]}}
    release.run_remote, release.stage = Mock(), Mock()
    release.migration_preflight_v2(online=True)
    assert release.run_remote.call_count == 1 and 'MIGRATION_STATUS=verified' in release.run_remote.call_args.args[1]
    release.migration_preflight()
    assert release.run_remote.call_count == 2 and 'MIGRATION_STATUS=absent' in release.run_remote.call_args.args[1]

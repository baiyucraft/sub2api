from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from release import capacity, capacity_policy, gate, production, recovery_evidence
from release.capacity_policy import UPLOAD_RESERVE_BYTES
from release.doctor import ReleaseDoctor
from release.migration_capacity_evidence import WORKLOAD_TABLES, verify_migration_capacity_evidence
from release.migration_planner import migration_checksum, plan_migrations
from release.paths import WORKSPACE
from release.production_snapshot import snapshot_sha256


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
        if name.endswith('_allocation_unit'):
            values[name] = '4096'
        elif name.endswith('_free_bytes'):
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
    assert backup['required_bytes'] == 5 * GIB + UPLOAD_RESERVE_BYTES + 2 * encrypted + daily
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
    minimum = PROFILE['minimum_backup_free_bytes'] + UPLOAD_RESERVE_BYTES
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
    state = tmp_path / 'state'
    state.mkdir()
    stale = state / RELEASE
    stale.mkdir()
    (stale / 'recovery-point.age').write_bytes(b'x' * 2010)
    os.utime(stale / 'recovery-point.age', (1_600_000_000, 1_600_000_000))
    inventory = capacity.PROBES['racknerd'].split('\n{\nfind /opt/sub2api/backups/automated ', 1)[1]
    script = 'set -Eeuo pipefail\n{\nfind . ' + inventory.split(capacity.DOCKER_PROBE, 1)[0]
    script = script.replace('/opt/sub2api/backups/release-state', 'state')
    result = subprocess.run([executable, '--noprofile', '--norc'], input=script, text=True, cwd=tmp_path,
                            check=True, capture_output=True, timeout=20)
    assert result.stdout.splitlines() == ['latest_daily_bytes=100', 'previous_daily_bytes=75', 'recent_release_bytes=150']
    current = state / V2_RELEASE
    current.mkdir()
    (current / 'recovery-point.age').write_bytes(b'x' * 215)
    (current / 'recovery-point.age.tmp').write_bytes(b'x' * 2011)
    result = subprocess.run([executable, '--noprofile', '--norc'], input=script, text=True, cwd=tmp_path,
                            check=True, capture_output=True, timeout=20)
    assert result.stdout.splitlines() == ['latest_daily_bytes=100', 'previous_daily_bytes=75', 'recent_release_bytes=215']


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


V2_RELEASE = '299-aaaaaaaaaaaa-1-bbbbbbbb'


def v2_manifest():
    files = ('backup.sh', 'backup-upload.sh', 'promote-backup.sh')
    return dict(schema=2, release_id=V2_RELEASE, profile='299', deployment_mode='downtime',
                release_asset_sha256={capacity.skill_asset_path('maintenance/release/' + name):
                                      hashlib.sha256((production.MAINTENANCE_ROOT / name).read_bytes()).hexdigest()
                                      for name in files})


def test_release_v2_requires_bound_assets_and_keeps_legacy_prices(doctor, tmp_path):
    manifest = v2_manifest()
    assert capacity.release_transport_v2(manifest)
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    report = doctor.check_peak_capacity(tmp_path, V2_RELEASE, 'full')
    assert report['estimates']['release_transport'] == 'release-v2'
    assert report['estimates']['migration_kind'] == 'unknown'
    signed = manifest['release_asset_sha256']
    signed.pop(next(iter(signed)))
    with pytest.raises(RuntimeError, match='transport assets'):
        capacity.release_transport_v2(manifest)
    assert not capacity.release_transport_v2(signed_downtime())
    assert not capacity.release_transport_v2({'release_asset_sha256': dict.fromkeys(signed, 'e' * 64)})


PROFILE_300_BASELINE = '475438424f8a841411f2a183f76fe8e668c7b8f6'
PROFILE_300_TARGET = '3b7e30105eb4e7a3c4a35ecc652be89678710c77'


@pytest.fixture(scope='module')
def profile_300_migration_inputs():
    def read_catalog(commit):
        tree = subprocess.check_output(['git', 'ls-tree', '-rz', commit, '--', 'backend/migrations'],
                                       cwd=WORKSPACE, timeout=15)
        files = [entry.split(b'\t', 1) for entry in tree.split(b'\0') if entry.endswith(b'.sql')]
        objects = [(metadata.split()[-1], path.rsplit(b'/', 1)[-1].decode()) for metadata, path in files]
        data = subprocess.check_output(['git', 'cat-file', '--batch'],
                                       input=b''.join(oid + b'\n' for oid, _ in objects),
                                       cwd=WORKSPACE, timeout=15)
        stream = io.BytesIO(data)
        catalog = []
        for oid, filename in objects:
            actual_oid, kind, length = stream.readline().split()
            assert actual_oid == oid and kind == b'blob'
            content = stream.read(int(length))
            assert stream.read(1) == b'\n'
            if content.strip():
                catalog.append(dict(filename=filename, checksum=migration_checksum(content),
                                    non_transactional=filename.endswith('_notx.sql')))
        assert not stream.read()
        return catalog

    catalog = read_catalog(PROFILE_300_TARGET)
    applied = [{'filename': item['filename'], 'checksum': item['checksum']} for item in read_catalog(PROFILE_300_BASELINE)]
    plan = plan_migrations(catalog, applied)
    source_image = 'sha256:c3190cb281d655892486c74e3e269ceac9e7b75da9d870bd780c32376330980d'
    snapshot = dict(current_image_id=source_image, production_current_commit_sha=PROFILE_300_BASELINE,
                    schema_migrations=applied, plan=plan)
    manifest = {
        **v2_manifest(),
        'release_id': f'300-{PROFILE_300_TARGET[:12]}-1-aaaaaaaa',
        'profile': '300',
        'commit_sha': PROFILE_300_TARGET,
        'production_current_image_id': source_image,
        'production_snapshot_sha256': snapshot_sha256(snapshot),
        'migration_catalog': catalog,
        'catalog_sha256': plan['catalog_sha256'],
        'checksum_policy_sha256': plan['checksum_policy_sha256'],
        'recovery_gate': dict(mode='full', base_commit=PROFILE_300_BASELINE, target_commit=PROFILE_300_TARGET),
    }
    return manifest, snapshot


@pytest.mark.parametrize('target_profile', ['300', '301'])
def test_estimate_never_overrides_formal_preflight(doctor, tmp_path, profile_300_migration_inputs, target_profile):
    manifest, snapshot = deepcopy(profile_300_migration_inputs)
    manifest['profile'] = target_profile
    manifest['release_id'] = target_profile + manifest['release_id'][3:]
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    (tmp_path / 'production-snapshot.json').write_text(json.dumps(snapshot), encoding='utf-8')

    def read_capacity(host, *args, **kwargs):
        values = sample(host, *args, **kwargs)
        if host == 'prod':
            values.values['database_bytes'] = str(64 * GIB)
            values.values['database_free_bytes'] = str(25 * GIB)
        return values

    doctor.runner.run.side_effect = read_capacity
    identifier = manifest['release_id']
    with pytest.raises(RuntimeError, match='insufficient release peak capacity on racknerd'):
        doctor.check_peak_capacity(tmp_path, identifier, 'full')
    report = json.loads((tmp_path / 'capacity-preflight.json').read_bytes())
    estimate = report['migration_capacity_estimate']
    assert capacity.migration_kind(tmp_path, identifier) == 'unknown'
    assert report['status'] == 'insufficient'
    assert report['estimates']['migration_bytes'] == 64 * GIB
    assert report['nodes']['racknerd']['filesystems'][0]['reserve_bytes'] == 10 * GIB
    assert estimate['status'] == 'diagnostic_only' and estimate['estimated_sufficient'] is True
    assert estimate['estimates']['migration_bytes'] == 256 * 1024 ** 2
    assert estimate['binding']['profile'] == target_profile
    assert estimate['estimates']['migration_kind'] == f'profile_{target_profile}_estimate'
    assert estimate['binding']['target_commit'] == PROFILE_300_TARGET
    assert estimate['binding']['production_snapshot_sha256'] == snapshot_sha256(snapshot)
    assert len(estimate['binding']['pending']) == 11
    assert set(estimate['nodes']) == {'racknerd', 'backup', 'vm'}
    assert estimate['nodes']['backup'] == report['nodes']['backup']
    for role, phase in [('racknerd', 'pending_cleanup_daily'), ('vm', 'gate_output')]:
        normal, proposed = [part['nodes'][role]['filesystems'][0] for part in (report, estimate)]
        assert proposed['reserve_bytes'] == normal['reserve_bytes']
        assert normal['phase_bytes'][phase] - proposed['phase_bytes'][phase] == 64 * GIB - 256 * 1024 ** 2


@pytest.fixture
def migration_capacity_inputs(doctor, tmp_path, profile_300_migration_inputs):
    manifest, snapshot = deepcopy(profile_300_migration_inputs)
    now = int(time.time())
    manifest.update(profile='301', release_id='301' + manifest['release_id'][3:], created_at=now - 360,
                    expires_at=now + 300)
    manifest['recovery_gate'].update(schema=2, evidence_sha256='a' * 64, full_recovery_evidence={'payload': {
        'source': {'pre_image_id': snapshot['current_image_id']},
    }})
    helper = Path(capacity.__file__).with_name('vm_migration_capacity.py')
    manifest['release_asset_sha256'][capacity.skill_asset_path('release/vm_migration_capacity.py')] = hashlib.sha256(helper.read_bytes()).hexdigest()
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    (tmp_path / 'production-snapshot.json').write_text(json.dumps(snapshot), encoding='utf-8')
    gate_dir = tmp_path / 'gate'
    gate_dir.mkdir()
    archive = gzip.compress(b'fixture' * 2000)
    (gate_dir / 'candidate.tar.gz').write_bytes(archive)
    pending = [{key: item[key] for key in ('filename', 'checksum')} for item in snapshot['plan']['pending']]
    evidence = dict(candidate_image_id='sha256:' + 'f' * 64, vm_restore_verified=True, vm_database_boundary=True,
                    candidate_size=len(archive), production_current_image_id=snapshot['current_image_id'],
                    migration_evidence=dict(pending=pending, existing_checksums_verified=True,
                                            isolated_upgrade_verified=True, final_schema_verified=True))
    evidence.update({key: manifest[key] for key in ('production_snapshot_sha256', 'catalog_sha256', 'checksum_policy_sha256')})
    evidence['migration_capacity'] = {
        **{key: value for key, value in evidence.items() if key.endswith('sha256') or key == 'candidate_image_id'},
        'schema': 1, 'measurement_source': 'isolated_production_restore', 'completed': True,
        'pending': deepcopy(pending), 'started_at': now - 19, 'completed_at': now - 16,
        'database_bytes_before': 64 * GIB, 'database_bytes_after': 64 * GIB + 10000,
        'wal_generated_bytes': 2 ** 22, 'peak_data_growth_bytes': 2 ** 19, 'peak_wal_growth_bytes': 0,
        'peak_temp_growth_bytes': 0, 'temp_generated_bytes': 0, 'usage_logs_heap_bytes_before': 42 * GIB,
        'existing_count': 369, 'applied_count': 380, 'sample_count': 11, 'largest_sample_gap_ms': 350,
        'usage_logs_filenode_unchanged': True, 'replay_verified': True, 'pgdata_wal_same_filesystem': True,
        'recovery_archive_sha256': 'b' * 64, 'postgres_dump_sha256': 'c' * 64, 'postgres_settings_sha256': 'd' * 64,
        'workload_rows_before': dict.fromkeys(WORKLOAD_TABLES, 500),
    }

    def low_capacity(host, *args, **kwargs):
        values = sample(host, *args, **kwargs)
        if host == 'prod':
            values.values.update(database_bytes=str(64 * GIB), database_free_bytes=str(25 * GIB))
        return values

    doctor.runner.run.side_effect = low_capacity
    return manifest, snapshot, evidence


def add_growth_trial(evidence):
    original = evidence['migration_capacity']
    trial = deepcopy(original)
    trial.update(measurement_source='isolated_production_restore_with_growth',
                 started_at=original['completed_at'] + 1, completed_at=original['completed_at'] + 4,
                 workload_rows_before={'users': 1524, 'extra_cost_entries': 1524,
                                       'redeem_codes': 1524, 'activity_draw_requests': 4596})
    original['growth_trial'] = trial
    return trial


@pytest.mark.parametrize('change', ['empty', 'nested', 'order', 'too_few', 'too_many', 'malformed',
                                    'source', 'image', 'archive', 'dump', 'settings', 'replay',
                                    'coverage', 'filenode', 'wal', 'temp', 'peak', 'original'])
def test_signed_growth_trial_requires_two_independent_measurements(migration_capacity_inputs, change):
    manifest, _, evidence = migration_capacity_inputs
    original = evidence['migration_capacity']
    trial = add_growth_trial(evidence)
    # Exactly 256 MiB is acceptable, an additional byte in any component is not.
    trial.update(peak_data_growth_bytes=128 * 1024**2, wal_generated_bytes=128 * 1024**2)
    assert verify_migration_capacity_evidence(manifest, evidence) == original
    if change == 'empty':
        original['growth_trial'] = None
    elif change == 'nested':
        trial['growth_trial'] = deepcopy(trial)
    elif change == 'order':
        trial['started_at'] -= 2
        trial['completed_at'] -= 2
    elif change in ('too_few', 'too_many', 'malformed'):
        trial['workload_rows_before']['users'] = {'too_few': 1523, 'too_many': 1525, 'malformed': 1524.0}[change]
    elif change == 'original':
        original['wal_generated_bytes'] = 256 * 1024**2
    else:
        key, value = {
            'source': ('measurement_source', 'isolated_production_restore'),
            'image': ('candidate_image_id', 'sha256:' + '1' * 64),
            'archive': ('recovery_archive_sha256', '9' * 64),
            'dump': ('postgres_dump_sha256', '9' * 64),
            'settings': ('postgres_settings_sha256', '9' * 64),
            'replay': ('replay_verified', False), 'coverage': ('largest_sample_gap_ms', 2001),
            'filenode': ('usage_logs_filenode_unchanged', False),
            'wal': ('wal_generated_bytes', 128 * 1024**2 + 1), 'temp': ('temp_generated_bytes', 1),
            'peak': ('peak_data_growth_bytes', 128 * 1024**2 + 1),
        }[change]
        trial[key] = value
    with pytest.raises(ValueError, match='migration capacity evidence'):
        verify_migration_capacity_evidence(manifest, evidence)


def test_vm_signer_checks_the_pinned_validator_and_the_measurement(tmp_path, migration_capacity_inputs):
    manifest, _, evidence = migration_capacity_inputs
    directory = Path(capacity.__file__).parent
    relative = capacity.skill_asset_path("release/migration_capacity_evidence.py")
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    shutil.copyfile(directory / source.name, source)
    pin = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest["release_asset_sha256"][relative] = pin
    signer = (directory / "sign-gate.sh").read_text(encoding="utf-8")
    snippet = signer.split("<<'CAPACITY_PY'\n", 1)[1].split("\nCAPACITY_PY\n", 1)[0]
    snippet = snippet.replace('Path("/opt/sub2api-src")', 'Path(sys.argv[2])')
    path = tmp_path / "gate.json"

    def check_signer():
        path.write_text(json.dumps({"manifest": manifest, "evidence": evidence}), encoding="utf-8")
        return subprocess.run([sys.executable, "-ISB", "-", str(path), str(tmp_path)],
                              input=snippet.encode(), capture_output=True).returncode

    assert check_signer() == 0
    valid = deepcopy(evidence["migration_capacity"])
    trial = add_growth_trial(evidence)
    assert check_signer() == 0
    trial['postgres_dump_sha256'] = '8' * 64
    assert check_signer() != 0
    for overrides in ({"wal_generated_bytes": 256 * 1024**2}, {"replay_verified": False},
                      {"sample_count": True}, {"claimed": True}, {"candidate_image_id": "sha256:" + "4" * 64}):
        evidence["migration_capacity"] = {**valid, **overrides}
        assert check_signer() != 0
    evidence["migration_capacity"] = valid
    manifest["deployment_mode"] = "blue-green"
    assert check_signer() != 0
    manifest["deployment_mode"] = "downtime"
    manifest["release_asset_sha256"][relative] = "0" * 64
    assert check_signer() != 0
    source.write_bytes(b"def verify_migration_capacity_evidence(*args): pass\n")
    manifest["release_asset_sha256"][relative] = hashlib.sha256(source.read_bytes()).hexdigest()
    assert check_signer() != 0


def test_provisional_budget_only_opens_vm_preflight(doctor, tmp_path, monkeypatch, migration_capacity_inputs):
    manifest, _, evidence = migration_capacity_inputs
    full_dr = Mock()
    monkeypatch.setattr(recovery_evidence, 'verify_reviewed_report', full_dr)
    report = doctor.check_peak_capacity(tmp_path, manifest['release_id'], 'full')
    full_dr.assert_called_once_with(manifest['recovery_gate'], workspace=WORKSPACE)
    assert report['migration_capacity'] == {'authority': 'vm_measurement_pending'}
    assert report['estimates']['migration_kind'] == capacity.PROVISIONAL_MIGRATION_CAPACITY
    assert report['estimates']['migration_bytes'] == 256 * 1024 ** 2
    assert report['nodes']['racknerd']['filesystems'][0]['reserve_bytes'] == 10 * GIB
    assert report['estimates']['probe_database_bytes'] == 64 * GIB
    with pytest.raises(RuntimeError, match='insufficient release peak capacity on racknerd'):
        capacity.check_peak_capacity(doctor.runner, doctor.environment, PROFILE, tmp_path, manifest['release_id'],
                                    'full', evidence['candidate_size'], gate_manifest=manifest, gate_evidence=evidence)
    assert not doctor.runner.run_with_sensitive_input.called


@pytest.mark.parametrize('drift', [None, 'raw', 'changed_document', 'missing', 'wal', 'temp', 'peak', 'time', 'sequence',
                                   'candidate', 'unrestored', 'settings', 'volume', 'rows', 'changed_helper'])
def test_signed_vm_measurements_select_or_fall_back_to_whole_database(doctor, tmp_path, monkeypatch,
                                                                    migration_capacity_inputs, drift):
    manifest, snapshot, evidence = migration_capacity_inputs
    measured = evidence['migration_capacity']
    gate_dir = tmp_path / 'gate'
    authenticated = Mock(side_effect=lambda *args, **kwargs: dict(manifest=manifest, evidence=evidence))
    monkeypatch.setattr(gate, 'verify_gate', authenticated)
    monkeypatch.setattr(recovery_evidence, 'verify_reviewed_report', Mock())
    actual = {'migration_database_device': '1', 'migration_settings_sha256': measured['postgres_settings_sha256'],
              'migration_history_sha256': hashlib.sha256(capacity.canonical_json(snapshot['schema_migrations'])).hexdigest(),
              'migration_workload': json.dumps(measured['workload_rows_before'])}
    doctor.runner.run_with_sensitive_input.return_value = SimpleNamespace(values=actual)
    if drift == 'missing':
        del evidence['migration_capacity']
    elif drift == 'wal':
        measured['wal_generated_bytes'] = 256 * 1024 ** 2
    elif drift == 'temp':
        measured['temp_generated_bytes'] = 256 * 1024 ** 2
    elif drift == 'peak':
        measured['peak_data_growth_bytes'] = 256 * 1024 ** 2
    elif drift == 'time':
        measured['completed_at'] = manifest['expires_at']
    elif drift == 'sequence':
        measured['pending'].reverse()
    elif drift == 'candidate':
        measured['candidate_image_id'] = 'sha256:' + '2' * 64
    elif drift == 'unrestored':
        evidence['vm_restore_verified'] = False
    elif drift == 'rows':
        actual['migration_workload'] = json.dumps({**measured['workload_rows_before'], 'users': 501})
    elif drift == 'settings':
        actual['migration_settings_sha256'] = '3' * 64
    elif drift == 'volume':
        actual['migration_database_device'] = '2'
    elif drift == 'changed_document':
        authenticated.side_effect = None
        authenticated.return_value = dict(manifest=manifest, evidence={**evidence, 'candidate_size': 1})
    elif drift == 'changed_helper':
        manifest['release_asset_sha256'][capacity.skill_asset_path('release/vm_migration_capacity.py')] = '4' * 64
    elif drift == 'raw':
        gate_dir = None

    args = doctor.runner, doctor.environment, PROFILE, tmp_path, manifest['release_id'], 'full', evidence['candidate_size']
    kwargs = dict(gate_manifest=manifest, gate_evidence=evidence, signed_gate_dir=gate_dir)
    if drift is not None:
        with pytest.raises(RuntimeError, match='insufficient release peak capacity on racknerd'):
            capacity.check_peak_capacity(*args, **kwargs)
        report = json.loads((tmp_path / 'capacity-production.json').read_bytes())
        assert report['estimates']['migration_bytes'] == 64 * GIB
        assert 'migration_capacity' not in report
        if drift in {'raw', 'missing'}:
            authenticated.assert_not_called()
        if drift in {'raw', 'missing', 'changed_helper'}:
            doctor.runner.run_with_sensitive_input.assert_not_called()
        return

    assert verify_migration_capacity_evidence(manifest, evidence) == measured
    report = capacity.check_peak_capacity(*args, **kwargs)
    assert report['estimates']['migration_kind'] == capacity.SIGNED_MIGRATION_CAPACITY
    assert report['estimates']['migration_bytes'] == 256 * 1024 ** 2
    assert report['migration_capacity']['authority'] == 'signed_vm_gate'
    assert doctor.runner.run_with_sensitive_input.call_args.args[0] == 'prod'
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.runner, release.environment, release.profile = doctor.runner, doctor.environment, PROFILE
    release.deployment_mode, release.release_id, release.production_snapshot = 'downtime', manifest['release_id'], snapshot
    release.manifest, release.evidence, release.capacity_report = manifest, evidence, report
    release._check_release_storage(sealed=False)
    actual['migration_workload'] = json.dumps({**measured['workload_rows_before'], 'users': 501})
    with pytest.raises(RuntimeError, match='insufficient release-v2 capture or promotion capacity'):
        release._check_release_storage(sealed=True)
    report['migration_capacity']['authority'] = 'vm_measurement_pending'
    with pytest.raises(RuntimeError, match='does not match the signed VM Gate'):
        release._transport_budget()


@pytest.mark.parametrize('table', sorted(WORKLOAD_TABLES))
def test_verified_growth_bound_before_backup_and_after_drain(doctor, tmp_path, monkeypatch,
                                                           migration_capacity_inputs, table):
    manifest, snapshot, evidence = migration_capacity_inputs
    measured = evidence['migration_capacity']
    trial = add_growth_trial(evidence)
    monkeypatch.setattr(gate, 'verify_gate', Mock(return_value=dict(manifest=manifest, evidence=evidence)))
    monkeypatch.setattr(recovery_evidence, 'verify_reviewed_report', Mock())
    live = dict(migration_database_device='1', migration_settings_sha256=measured['postgres_settings_sha256'],
                migration_history_sha256=hashlib.sha256(capacity.canonical_json(snapshot['schema_migrations'])).hexdigest(),
                migration_workload=json.dumps(dict(measured['workload_rows_before'], users=507, extra_cost_entries=501)))
    doctor.runner.run_with_sensitive_input.return_value = SimpleNamespace(values=live)
    args = doctor.runner, doctor.environment, PROFILE, tmp_path, manifest['release_id'], 'full', evidence['candidate_size']
    kwargs = dict(gate_manifest=manifest, gate_evidence=evidence, signed_gate_dir=tmp_path / 'gate')
    report = capacity.check_peak_capacity(*args, **kwargs)
    assert report['estimates']['migration_kind'] == capacity.SIGNED_MIGRATION_CAPACITY
    release = production.ProductionRelease.__new__(production.ProductionRelease)
    release.runner, release.environment, release.profile = doctor.runner, doctor.environment, PROFILE
    release.deployment_mode, release.release_id, release.production_snapshot = 'downtime', manifest['release_id'], snapshot
    release.manifest, release.evidence, release.capacity_report = manifest, evidence, report
    limit = trial['workload_rows_before'].copy()
    live['migration_workload'] = json.dumps(limit)
    release._check_release_storage(sealed=False)
    release._check_release_storage(sealed=True)
    limit[table] += 1
    live['migration_workload'] = json.dumps(limit)
    with pytest.raises(RuntimeError, match='insufficient release-v2 capture or promotion capacity'):
        release._check_release_storage(sealed=True)
    with pytest.raises(RuntimeError, match='insufficient release peak capacity on racknerd'):
        capacity.check_peak_capacity(*args, **kwargs)
    trial['workload_rows_before'][table] += 1
    with pytest.raises(ValueError, match='growth workload differs'):
        release._check_release_storage(sealed=True)


@pytest.mark.parametrize('split_volume', [False, True])
def test_live_probe_runs_shared_source_and_checks_device(split_volume):
    helper = f'''
import json
from pathlib import Path
PG_CONTAINER = 'sub2api-postgres'
def command(*args):
    assert args == ('docker', 'inspect', '-f', '{{{{.Id}}}}', PG_CONTAINER)
    return b'bound-container'
def observe(container, name):
    assert container == 'bound-container' and name == 'sub2api'
    state = dict.fromkeys(('database_oid', 'container_started', 'postmaster_started', 'system_identifier',
                           'server_version_num', 'settings', 'migrations'), 'observed')
    return state, {{'data': Path('/fixture/data'), 'wal': Path('/fixture/wal'), 'temp': Path('/fixture/temp')}}
def workload_counts(container, name):
    return {{'users': 5}}
def directory_identity(path):
    return (2 if {split_volume!r} and path.name == 'wal' else 1, 1)
def settings_digest(state):
    return 'a' * 64
def digest(migrations):
    assert migrations == 'observed'
    return 'b' * 64
def canonical(rows):
    return json.dumps(rows, separators=(',', ':')).encode()
if __name__ == '__main__':
    raise SystemExit(2)
'''
    result = subprocess.run([sys.executable, '-I', '-B', '-c', capacity._MIGRATION_WORKLOAD_PROBE],
                            input=helper.encode(), capture_output=True, timeout=10, check=False)
    assert not result.stderr
    if split_volume:
        assert result.returncode == 1 and not result.stdout
    else:
        assert result.returncode == 0
        assert dict(line.split('=', 1) for line in result.stdout.decode().splitlines()) == {
            'migration_database_device': '1', 'migration_settings_sha256': 'a' * 64,
            'migration_history_sha256': 'b' * 64, 'migration_workload': '{"users":5}',
        }


@pytest.mark.parametrize('drift', ['profile', 'unreviewed', 'blue_green', 'target', 'source', 'source_image', 'full',
                                   'snapshot_digest', 'snapshot_order', 'plan_order', 'pending_applied',
                                   'pending_checksum', 'checksum_policy'])
def test_profile_300_estimate_rejects_plan_or_identity_drift(profile_300_migration_inputs, drift):
    manifest, snapshot = deepcopy(profile_300_migration_inputs)
    if drift == 'profile':
        manifest['profile'] = '301'
    elif drift == 'unreviewed':
        manifest['profile'] = '302'
        manifest['release_id'] = '302' + manifest['release_id'][3:]
    elif drift == 'blue_green':
        manifest['deployment_mode'] = 'blue-green'
    elif drift == 'target':
        manifest['commit_sha'] = 'f' * 40
    elif drift == 'source':
        snapshot['production_current_commit_sha'] = manifest['recovery_gate']['base_commit'] = 'a' * 40
    elif drift == 'source_image':
        snapshot['current_image_id'] = manifest['production_current_image_id'] = 'sha256:' + 'a' * 64
    elif drift == 'full':
        manifest['recovery_gate']['mode'] = 'specialized'
    elif drift == 'snapshot_digest':
        manifest['production_snapshot_sha256'] = 'b' * 64
    elif drift == 'snapshot_order':
        snapshot['schema_migrations'].reverse()
    elif drift == 'plan_order':
        snapshot['plan']['pending'].reverse()
    elif drift == 'pending_applied':
        snapshot['schema_migrations'].append({
            key: snapshot['plan']['pending'][0][key] for key in ('filename', 'checksum')
        })
    elif drift == 'pending_checksum':
        next(item for item in manifest['migration_catalog'] if item['filename'].startswith('329_'))['checksum'] = 'd' * 64
    else:
        manifest['checksum_policy_sha256'] = 'c' * 64
    if drift in {'source', 'source_image', 'snapshot_order', 'pending_applied', 'pending_checksum'}:
        snapshot['plan'] = plan_migrations(manifest['migration_catalog'], snapshot['schema_migrations'])
        manifest['production_snapshot_sha256'] = snapshot_sha256(snapshot)
        manifest['catalog_sha256'] = snapshot['plan']['catalog_sha256']
    assert capacity.migration_319_329_budget_binding(manifest, snapshot) is None
    assert capacity.estimate_migration_319_329_capacity(PROFILE, {}, manifest, snapshot) is None


@pytest.mark.parametrize('separate', [True, False])
@pytest.mark.parametrize('fixed_reserve', [True, False])
def test_release_v2_physical_peaks_and_headroom(doctor, separate, fixed_reserve):
    observed = {role: capacity.measure(doctor.runner, node, role, release_id=V2_RELEASE)
                for role, node in [('racknerd', 'prod'), ('backup', 'store')]}
    rack, store = observed['racknerd'], observed['backup']
    if separate:
        rack.update(state_device=2, automated_device=3)
        store.update(daily_device=4, releases_device=5)
    candidate = dict(candidate_size=GIB, unpacked_bytes=GIB)
    def plan():
        return capacity.plan_capacity(PROFILE, observed, 'full', candidate,
                                      transport_v2=True, fixed_reserve=fixed_reserve)
    report = plan()
    assert report['status'] == 'verified'
    e, d = (report['estimates'][k] for k in ('encrypted_bytes', 'next_daily_bytes'))
    daily_backup_write = d + (2 * 4096 if fixed_reserve else 0)
    assert report['estimates']['migration_bytes'] == rack['database_bytes']
    def phases(role, path):
        return next(group['phase_bytes'] for group in report['nodes'][role]['filesystems'] if path in group['paths'])
    state = phases('racknerd', 'state')
    destination = phases('backup', 'releases')
    assert destination['promotion'] == e + 5 * 4096
    assert destination['next_daily'] == e + 5 * 4096 + (0 if separate else daily_backup_write)
    assert state['online_backup'] == 2 * e + 14 * 4096 + (0 if separate else 3 * GIB)
    assert state['migration'] == 2 * e + 6 * 4096 + (0 if separate else 4 * GIB)
    assert state['rollback_extract'] == 3 * e + 19 * 4096 + (0 if separate else 4 * GIB)
    assert state['next_daily'] == e + 3 * 4096 + (0 if separate else 4 * GIB + 2 * d + 11 * 4096)
    assert state['pending_cleanup_daily'] == state['next_daily'] + e + 3 * 4096
    if separate:
        automated = phases('racknerd', 'automated')
        assert automated['online_backup'] == automated['rollback_extract'] == 0
        assert automated['next_daily'] == 2 * d + 11 * 4096
        assert phases('backup', 'daily') == {'promotion': 0, 'next_daily': daily_backup_write}
    for role, node in report['nodes'].items():
        for device in node['filesystems']:
            assert device['reserve_bytes'] == (1073741824 if fixed_reserve else
                                               {'racknerd': 10 * GIB, 'backup': 5 * GIB + UPLOAD_RESERVE_BYTES}[role])
            path = device['paths'][0]
            space = observed[role]
            space[path + '_free_bytes'] = device['required_bytes']
            assert plan()['status'] == 'verified'
            space[path + '_free_bytes'] -= 1
            assert plan()['status'] == 'insufficient'
            space[path + '_free_bytes'] += 1
            space[path + '_free_inodes'] = 0
            assert plan()['status'] == 'insufficient'
            space[path + '_free_inodes'] = 1


@pytest.fixture
def v2_release(doctor, tmp_path, monkeypatch):
    obj = production.ProductionRelease.__new__(production.ProductionRelease)
    obj.runner, obj.environment = doctor.runner, doctor.environment
    obj.environment.servers = {'store': {'host': 'fixture.invalid'}}
    obj.environment.deployment['backup_upload'].update(user='fixture', key_path='/fixture', port=22)
    obj.profile, obj.manifest, obj.deployment_mode = PROFILE, v2_manifest(), 'downtime'
    obj.stage, obj.run_remote = Mock(), Mock()
    obj.gate_dir, obj.release_id = tmp_path / 'gate', V2_RELEASE
    obj.release_dir, obj.active_assets, obj.state_dir = '/opt/sub2api/releases/' + V2_RELEASE, '/assets', '/state'
    obj.runner.create_temp_dir.return_value = '/tmp/fixture'
    observed = {role: capacity.measure(doctor.runner, node, role, release_id=V2_RELEASE)
                for role, node in [('racknerd', 'prod'), ('backup', 'store')]}
    candidate = dict(candidate_size=GIB, unpacked_bytes=GIB)
    obj.capacity_report = dict(capacity.plan_capacity(PROFILE, observed, 'full', candidate, transport_v2=True),
                               release_id=V2_RELEASE, candidate=candidate)
    obj.runner.reset_mock()
    monkeypatch.setattr(production, 'ensure_backup_capacity', Mock(side_effect=AssertionError('no cleanup')))
    monkeypatch.setattr(production.time, 'sleep', Mock())
    return obj


def test_fixed_capacity_policy_matches_preflight_capture_and_promotion(v2_release, tmp_path):
    obj = v2_release
    digest = hashlib.sha256(Path(capacity_policy.__file__).read_bytes()).hexdigest()
    obj.manifest['release_asset_sha256'][capacity_policy.ASSET] = digest
    (tmp_path / 'manifest.json').write_text(json.dumps(obj.manifest))
    preflight = capacity.check_peak_capacity(obj.runner, obj.environment, obj.profile, tmp_path,
                                             obj.release_id, 'full')
    assert preflight['estimates']['capacity_policy'] == capacity_policy.CAPACITY_POLICY
    with pytest.raises(RuntimeError, match='unproven release-v2 capacity report'):
        obj._transport_budget()
    observed = {role: node['measurements'] for role, node in preflight['nodes'].items()}
    candidate = obj.capacity_report['candidate']
    obj.capacity_report = dict(capacity.plan_capacity(PROFILE, observed, 'full', candidate,
                                                      transport_v2=True, fixed_reserve=True),
                               release_id=V2_RELEASE, candidate=candidate)
    daily = 3 * GIB
    free = 1073741824 + daily + 2 * 4096
    obj.run_remote.side_effect = [
        transfer_values(), dict(backup_promotion='verified', release_artifact=V2_RELEASE, release_sha256='a' * 64,
                                release_free_bytes=str(free)), {'cleanup': 'true'}]
    obj.backup()
    assert 'RELEASE_PRODUCTION_FLOOR=1073741824' in obj.run_remote.call_args_list[0].args[1]
    assert 'RELEASE_MINIMUM_FREE_BYTES=1073741824' in obj.run_remote.call_args_list[0].args[1]
    promotion = obj.run_remote.call_args_list[1].args[1]
    assert f'NEXT_DAILY_BYTES={daily}' in promotion and 'MINIMUM_FREE_BYTES=1073741824' in promotion
    assert obj.stage.call_args.args[0] == 'backup_verified'


@pytest.mark.parametrize('problem', ['absent', 'wrong_release', 'not_verified', 'legacy', 'missing',
                                     'no_candidate', 'device', 'floor', 'no_estimate',
                                     0, -1, True, '123', 10 ** 18])
def test_v2_unproven_capacity_never_starts_capture(v2_release, problem):
    obj = v2_release
    report = obj.capacity_report
    if problem == 'absent':
        del obj.capacity_report
    elif problem == 'no_candidate':
        report['candidate'] = None
    elif problem == 'device':
        del report['nodes']['racknerd']['measurements']['state_device']
    elif problem == 'floor':
        obj.profile = dict(PROFILE, minimum_rack_free_bytes=10 * GIB - 1)
    elif problem == 'no_estimate':
        del report['estimates']['encrypted_bytes']
    elif problem == 'wrong_release':
        report['release_id'] = RELEASE
    elif problem == 'not_verified':
        report['status'] = 'insufficient'
    elif problem == 'legacy':
        report['estimates'].pop('release_transport')
    elif problem == 'missing':
        report['estimates'].pop('next_daily_bytes')
    else:
        report['estimates']['next_daily_bytes'] = problem
    with pytest.raises(RuntimeError, match='release-v2'):
        obj.backup()
    obj.runner.run.assert_not_called()
    obj.run_remote.assert_not_called()
    obj.stage.assert_not_called()


def transfer_values():
    stamp = '20261221T100000Z'
    return dict(artifact=f'sub2api-{V2_RELEASE}-{stamp}.tar.age', transport_artifact=f'sub2api-{stamp}.tar.age',
                artifact_sha256='a' * 64, artifact_size=str(3 * GIB), recovery_tar_size=str(3 * GIB - 100),
                recovery_extract_bytes=str(3 * GIB), backup_attempt_id=V2_RELEASE + '-1', backup_transfer_attempt='2', traffic_preserved='true',
                redis_backup_mode='rdb', no_restart_path_proven='true', local_restore_point_ready='true',
                **production.ONLINE_METADATA, **dict.fromkeys(production.ONLINE_TIMES, stamp))


@pytest.mark.parametrize('case', ['normal', 'lost_reply', 'upload_failed', 'bad_transfer', 'old_capture',
                                  'stale_name', 'post_short', 'promotion_retry'])
def test_v2_one_capture_and_exact_promotion(v2_release, case):
    obj = v2_release
    values = transfer_values()
    floor = 5 * GIB + UPLOAD_RESERVE_BYTES
    promotion = dict(backup_promotion='verified', release_artifact=V2_RELEASE, release_sha256='a' * 64,
                     release_free_bytes=str(floor + 3 * GIB - int(case == 'post_short')))
    if case == 'bad_transfer':
        values['backup_transfer_attempt'] = '4'
    if case == 'old_capture':
        values['backup_attempt_id'] = V2_RELEASE + '-2'
    if case == 'stale_name':
        values['artifact'] = 'other.tar.age'
    obj.run_remote.side_effect = [
        *([RuntimeError('lost')] if case == 'lost_reply' else []),
        *([RuntimeError('failed'), RuntimeError('absent'),
           {'backup_failure_stage': 'upload', 'backup_failure_exit_code': '1'}] if case == 'upload_failed' else []),
        *([{k: v for k, v in values.items() if k not in production.TRANSFER_FIELDS},
           {k: values[k] for k in production.TRANSFER_FIELDS}] if case == 'lost_reply' else [values]),
        *([RuntimeError('ack lost')] if case == 'promotion_retry' else []), promotion, {'cleanup': 'true'}]
    if case in {'normal', 'lost_reply', 'promotion_retry'}:
        obj.backup()
        assert obj.stage.call_args.args[0] == 'backup_verified'
        assert 'backup_transfer_attempt' not in obj.backup_values
        assert obj.backup_values['backup_attempt_id'] == V2_RELEASE + '-1'
        assert production.promoted_receipt_sha(V2_RELEASE, obj.backup_values)
        promotions = [c.args[1] for c in obj.run_remote.call_args_list if c.args[1].endswith('promote-backup.sh')]
        assert len(promotions) == (2 if case == 'promotion_retry' else 1) and len(set(promotions)) == 1
        for value in ('RELEASE_TRANSPORT_V2=1', f'ARTIFACT_SIZE={3 * GIB}',
                      f'MINIMUM_FREE_BYTES={floor}', f'NEXT_DAILY_BYTES={3 * GIB}'):
            assert value in promotions[0]
    else:
        with pytest.raises(RuntimeError):
            obj.backup()
        assert all(c.args[0] != 'backup_verified' for c in obj.stage.call_args_list)
        if case != 'post_short':
            obj.runner.create_temp_dir.assert_not_called()
    captures = [c.args[1] for c in obj.run_remote.call_args_list if c.args[1].endswith('/backup.sh')]
    assert len(captures) == 1
    assert next(c.kwargs['timeout'] for c in obj.run_remote.call_args_list
                if c.args[1].endswith('/backup.sh')) == 2400
    assert obj.stage.call_args_list[0].kwargs['timeout'] == 600
    assert 'RELEASE_STATE_UNIT=4096' in captures[0] and 'RELEASE_STATE_DEVICE=1' in captures[0]
    assert 'RELEASE_CAPTURE_BYTES=' in captures[0]
    assert 'RELEASE_TRANSPORT_V2=1' in captures[0] and f'RELEASE_MINIMUM_FREE_BYTES={floor}' in captures[0]
    assert f"RELEASE_NEXT_DAILY_BYTES={obj.capacity_report['estimates']['next_daily_bytes']}" in captures[0]


def test_v2_uses_larger_daily_on_refresh_without_rewriting_verified_report(v2_release):
    obj = v2_release
    original = json.dumps(obj.capacity_report, sort_keys=True)

    def change(node, *args, **kwargs):
        result = sample(node, *args, **kwargs)
        if node == 'prod':
            result.values['recent_release_bytes'] = str(7 * GIB)
        return result

    obj.runner.run.side_effect = change
    obj.run_remote.side_effect = [
        transfer_values(),
        dict(backup_promotion='verified', release_artifact=V2_RELEASE, release_sha256='a' * 64,
             release_free_bytes=str(20 * GIB)), {'cleanup': 'true'}]
    obj.backup()
    daily = 7 * GIB + capacity.ARCHIVE_MARGIN
    assert f'RELEASE_NEXT_DAILY_BYTES={daily}' in obj.run_remote.call_args_list[0].args[1]
    assert f'NEXT_DAILY_BYTES={daily}' in obj.run_remote.call_args_list[1].args[1]
    assert json.dumps(obj.capacity_report, sort_keys=True) == original


@pytest.mark.parametrize('where', ['before', 'production', 'backup', 'device', 'growth'])
def test_v2_drift_and_actual_sizes_precede_promotion(v2_release, where):
    obj = v2_release
    obj.run_remote.return_value = transfer_values()
    calls = 0
    def change(node, *args, **kwargs):
        nonlocal calls
        calls += 1
        result = sample(node, *args, **kwargs)
        if where == 'growth' and node == 'prod':
            result.values['recent_release_bytes'] = str(7 * GIB)
        if where == 'growth' and node == 'store':
            result.values['releases_free_bytes'] = str(15 * GIB)
        if where == 'before' and node == 'store':
            result.values['releases_free_bytes'] = '1'
        if calls > 2 and node == 'prod':
            if where == 'device':
                result.values['state_device'] = '2'
            if where == 'production':
                # The tar and age already exist. No credit for a pending cleanup.
                result.values['state_free_bytes'] = str(10 * GIB + GIB + 2 * 3 * GIB - 1)
        if calls > 2 and node == 'store' and where == 'backup':
            result.values['daily_free_bytes'] = str(5 * GIB + UPLOAD_RESERVE_BYTES + 3 * GIB - 1)
        return result
    obj.runner.run.side_effect = change
    with pytest.raises(RuntimeError, match='storage identity changed|insufficient release-v2'):
        obj.backup()
    assert obj.run_remote.call_count == int(where not in ('before', 'growth'))
    obj.runner.create_temp_dir.assert_not_called()


@pytest.mark.parametrize('missing', [None, 1, 0])
def test_release_store_odd_sizes_charge_each_file_before_grouping(doctor, missing):
    observed = capacity.measure(doctor.runner, 'store', 'backup', release_id=V2_RELEASE)
    if missing is None:
        observed.pop('release_profile_missing')
    else:
        observed['release_profile_missing'] = missing
    floor = 5905580032
    release, daily = 1048577, 1052671
    directory = 0 if missing == 0 else 4096
    required = 5907701760 + directory

    def check(free, sealed=False):
        observed['releases_free_bytes'] = free
        phases = capacity.release_store_phases(observed, release, daily, sealed=sealed)
        return capacity.filesystem_peaks('backup', observed, phases, floor)[0]

    assert check(required)['required_bytes'] == required
    assert check(required)['sufficient']
    assert check(required - 1)['shortfall_bytes'] == 1
    assert check(5907701760)['shortfall_bytes'] == directory
    assert check(floor + 1052672 + directory, True)['sufficient']
    assert check(floor + 1052672 + directory - 1, True)['shortfall_bytes'] == 1


def test_release_store_heterogeneous_devices_and_sealed_resume(doctor):
    store = capacity.measure(doctor.runner, 'store', 'backup', release_id=V2_RELEASE)
    store.update(daily_device=2, daily_allocation_unit=16384, releases_device=3, releases_allocation_unit=1024)
    floor = 5905580032
    phases = capacity.release_store_phases(store, 1048577, 1052671)
    assert phases['next_daily'] == {'daily': 65 * 16384, 'releases': (1025 + 5) * 1024}
    for path, amount in phases['next_daily'].items():
        store[path + '_free_bytes'] = floor + amount - 1
        result = capacity.filesystem_peaks('backup', store, phases, floor)
        assert [item['paths'] for item in result if not item['sufficient']] == [[path]]
        store[path + '_free_bytes'] += 1
        assert all(item['sufficient'] for item in capacity.filesystem_peaks('backup', store, phases, floor))
    assert capacity.release_store_phases(store, 1048577, 1052671, sealed=True)['next_daily']['releases'] == 1024
    store['release_profile_missing'] = 0
    assert capacity.release_store_phases(store, 1048577, 1052671, sealed=True)['next_daily']['releases'] == 0


@pytest.mark.parametrize('unit', [None, 0, 511, True, 8192])
def test_v2_unit_missing_invalid_or_conflicting_alias_fails_before_capture(v2_release, unit):
    observed = v2_release.capacity_report['nodes']['racknerd']['measurements']
    observed['state_allocation_unit'] = unit
    with pytest.raises(RuntimeError, match='allocation unit'):
        v2_release.backup()
    v2_release.run_remote.assert_not_called()
    v2_release.stage.assert_not_called()


def test_release_state_tar_and_age_round_separately_from_daily_and_extract(doctor):
    rack = capacity.measure(doctor.runner, 'prod', 'racknerd', release_id=V2_RELEASE)
    rack.update(state_device=2, state_allocation_unit=1024, automated_device=3, automated_allocation_unit=8192)
    costs = capacity.release_backup_phases(rack, 1025, 8193, 17)
    assert costs['migration'] == {'state': 2 * 2048 + 7 * 1024, 'database': 4096}
    assert costs['pending_cleanup_daily']['automated'] == 2 * 16384 + 11 * 8192
    sealed = capacity.release_backup_phases(rack, 1025, 8193, 17, sealed=True, extract=32769)
    assert sealed['migration']['state'] == 0
    assert sealed['rollback_extract']['state'] == 33792


@pytest.mark.parametrize('delta', [0, -1])
def test_v2_post_promotion_uses_rounded_daily_without_paid_profile(v2_release, delta):
    values = dict(transfer_values(), artifact_size=str(3 * GIB + 1))
    floor = 5905580032
    v2_release.run_remote.side_effect = [
        values, dict(backup_promotion='verified', release_artifact=V2_RELEASE, release_sha256='a' * 64,
                     release_free_bytes=str(floor + 3 * GIB + 4096 + delta)), {'cleanup': 'true'}]
    if delta:
        with pytest.raises(RuntimeError, match='insufficient backup capacity'):
            v2_release.backup()
    else:
        v2_release.backup()
    command = v2_release.run_remote.call_args_list[1].args[1]
    assert f'ARTIFACT_SIZE={3 * GIB + 1}' in command and f'NEXT_DAILY_BYTES={3 * GIB + 1}' in command


@pytest.mark.parametrize('change', ['unknown', 'unit', 'device', 'profile'])
def test_v2_probe_and_fresh_capacity_identity(v2_release, change):
    obj = v2_release
    def observed(node, script, fields, timeout):
        assert script.startswith('release_profile=299\n')
        assert 'stat -f -c %S' in script
        result = sample(node, script, fields, timeout)
        if node == 'store':
            if change == 'unknown':
                result.values.pop('daily_allocation_unit')
            elif change == 'unit':
                for k in fields:
                    if k.endswith('_allocation_unit'):
                        result.values[k] = '8192'
            elif change == 'device':
                result.values['daily_device'] = str(10 ** 18)
            else:
                result.values['release_profile_missing'] = '2'
        return result
    obj.runner.run.side_effect = observed
    with pytest.raises(RuntimeError, match='capacity measurement invalid|identity changed|profile directory'):
        obj.backup()
    obj.run_remote.assert_not_called()
    obj.stage.assert_not_called()

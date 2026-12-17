from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from release import bluegreen_peak, capacity


RID = '297-aaaaaaaaaaaa-1-aaaaaaaa'
MANIFEST = {'release_id': RID, 'profile': '297', 'deployment_mode': 'blue-green'}
IMAGES = dict(zip(bluegreen_peak.ROLES, ['sha256:' + digit * 64 for digit in '123']))
IDS = dict(zip(bluegreen_peak.ROLES, [digit * 64 for digit in '456']))
PEAK = {'samples': 601, 'duration_seconds': 1800, 'cpu_millicores': 120, 'memory_bytes': 2 ** 28,
        'started_ms': 1000, 'first_sample_ms': 2000, 'last_sample_ms': 1802000, 'finished_ms': 1802500,
        'max_gap_ms': 3000, 'container_ids': IDS, 'image_ids': IMAGES,
        'docker_inodes': 3, 'data_inodes': 4, 'database_inodes': 5,
        'file_descriptors': 100, 'pg_connections': 6, 'redis_connections': 30,
        'docker_bytes': 10, 'data_bytes': 20, 'database_bytes': 30}
LIVE = {'cpu_limit': 2000, 'cpu_millicores': 150, 'cpu_available': 1000,
        'memory_bytes': 2 ** 27, 'memory_available_bytes': 2 ** 30, 'file_descriptors': 60,
        'fd_limit': 1024, 'fd_available': 500, 'pg_connections': 9, 'pg_limit': 90,
        'redis_connections': 10, 'redis_limit': 100, 'candidate_port': 18081, 'port_available': 1}
EVIDENCE = {'dual_instance_peak': PEAK, 'candidate_image_id': IMAGES['candidate'],
            'bluegreen_drill': {'images': IMAGES, 'measurements': {'launch_ms': 1500, 'activated_ms': 1801500},
                                'lifecycle': {'candidate_container_id': IDS['candidate']}}}


def test_unbound_peak_rejected_before_host_queries(tmp_path):
    runner = Mock()
    with pytest.raises(RuntimeError, match='unproven'):
        capacity.check_peak_capacity(runner, Mock(), {}, tmp_path, RID, 'fast', 100, gate_manifest=MANIFEST,
                                     gate_evidence=dict(EVIDENCE, candidate_image_id='sha256:' + 'f' * 64))
    assert not runner.mock_calls


@pytest.mark.parametrize('invalid', [None, {}, {**PEAK, 'samples': 1}, {**PEAK, 'duration_seconds': 1799},
                                     {**PEAK, 'cpu_millicores': True}, {**PEAK, 'other': 9},
                                     {**PEAK, 'file_descriptors': 0}, {**PEAK, 'memory_bytes': -1}])
def test_missing_or_invalid_peak_prevents_live_operations(tmp_path, invalid):
    runner = Mock()
    with pytest.raises(RuntimeError, match='unproven'):
        capacity.check_peak_capacity(runner, Mock(), {}, tmp_path, RID, 'fast', 100,
                                     gate_manifest=MANIFEST, gate_evidence={'dual_instance_peak': invalid})
    assert not runner.mock_calls
    assert json.loads((tmp_path / 'capacity-production.json').read_text())['status'] == 'unproven'


@pytest.mark.parametrize('field,value,resource', [('cpu_available', 187, 'cpu_millicores'),
                                                   ('memory_available_bytes', 2 ** 28, 'memory_bytes'),
                                                   ('fd_available', 124, 'file_descriptors'),
                                                   ('fd_limit', 124, 'file_descriptors'),
                                                   ('pg_limit', 20, 'pg_connections'),
                                                   ('redis_limit', 47, 'redis_connections'),
                                                   ('port_available', 0, 'port')])
def test_vm_and_live_worst_case_with_headroom(field, value, resource):
    report = capacity.dual_instance_budget(PEAK, {**LIVE, field: value})
    assert not report['sufficient'] and report['shortfall'][resource] > 0
    assert report['required'] == {'cpu_millicores': 188, 'memory_bytes': 5 * 2 ** 26,
                                  'file_descriptors': 125, 'pg_connections': 12, 'redis_connections': 38, 'port': 1}


def test_measurements_reject_malformed_remote_values_and_compile_embedded_probe():
    runner = Mock()
    runner.run.return_value.values = {key: str(value) for key, value in LIVE.items()}
    assert capacity.measure_live_capacity(runner, 'prod') == LIVE
    source = runner.run.call_args.args[1].split("'SUB2API_CAPACITY'\n")[1].split('\nSUB2API_CAPACITY')[0]
    compile(source, '<probe>', 'exec')
    runner.run.return_value.values.update(cpu_limit='01')
    with pytest.raises(RuntimeError, match='measurement'):
        capacity.measure_live_capacity(runner, 'prod')


@pytest.mark.parametrize('path', ['docker', 'containerd', 'database', 'data', 'port', 'ok', 'downtime'])
def test_signed_capacity_blocks_per_device_and_records_resource_shortfall(tmp_path, path):
    profile = {'minimum_rack_free_bytes': 100, 'minimum_backup_free_bytes': 100}
    environment = SimpleNamespace(direct_route={'target_node': 'prod'}, assert_current=Mock(),
                                  deployment={'backup_upload': {'node': 'backup'}})
    archive = tmp_path / 'gate' / 'candidate.tar.gz'
    archive.parent.mkdir()
    archive.write_bytes(gzip.compress(b'candidate'))

    def probe(node, script, fields, timeout):
        if fields == capacity.LIVE_FIELDS:
            assert node == 'prod' and path != 'downtime'
            return SimpleNamespace(values={key: str(value) for key, value in
                                           dict(LIVE, port_available=int(path != 'port')).items()})
        values = {name: str(100 * capacity.GIB) if '_free_' in name else '1' for name in fields}
        if node == 'prod' and path in ('docker', 'containerd', 'data', 'database'):
            values[path + '_device'] = '2'
            values[path + '_free_bytes'] = str(capacity.ARCHIVE_MARGIN)
        return SimpleNamespace(values=values)

    runner = Mock(spec=capacity.SSHRunner)
    runner.run.side_effect = probe
    manifest = dict(MANIFEST, deployment_mode='downtime') if path == 'downtime' else MANIFEST
    args = (runner, environment, profile, tmp_path, RID, 'fast', archive.stat().st_size)
    kwargs = {'gate_manifest': manifest, 'gate_evidence': EVIDENCE}
    if path in ('ok', 'downtime'):
        report = capacity.check_peak_capacity(*args, **kwargs)
        assert report['status'] == 'verified' and ('dual_instance' in report) == (path == 'ok')
    else:
        with pytest.raises(RuntimeError, match='insufficient release peak capacity on racknerd'):
            capacity.check_peak_capacity(*args, **kwargs)
        report = json.loads((tmp_path / 'capacity-production.json').read_text())
        assert report['status'] == 'insufficient'
        assert not report['dual_instance']['sufficient']
        assert report['dual_instance']['resources_sufficient'] == (path != 'port')
        assert report['dual_instance']['disk_sufficient'] == (path == 'port')
        if path == 'port':
            assert report['dual_instance']['shortfall']['port'] == 1
        else:
            device = next(item for item in report['nodes']['racknerd']['filesystems'] if path in item['paths'])
            source = 'docker' if path == 'containerd' else path
            assert device['paths'] == [path] and device['shortfall_bytes'] >= PEAK[source + '_bytes'] + 100


def test_vm_sampler_tracks_growth_and_peaks_and_fails_on_interrupted_sampling(monkeypatch):
    sampler = bluegreen_peak.PeakSampler('candidate', 'pg', 'redis', *IMAGES.values())
    sampler.peak.update(started_ms=1000, container_ids=IDS)
    sampler.initial = dict(data_bytes=20, database_bytes=30, data_inodes=2, database_inodes=5)
    sampler.previous = dict(timestamp=1000, cpu_usec=0)
    sampler._inspect = Mock()
    sampler._snapshot = Mock(side_effect=[dict(PEAK, timestamp=2000+index*3000, cpu_usec=index*930000,
                                              memory_bytes=2 ** 30, database_bytes=140, data_bytes=120,
                                              data_inodes=6, database_inodes=10) for index in range(601)])
    monkeypatch.setattr(bluegreen_peak, '_clock_ms', lambda: 1802500)
    sampler.started()
    for index in range(599):
        sampler._record()
    peak = sampler.stop()
    assert peak == dict(PEAK, memory_bytes=2 ** 30, database_bytes=110, data_bytes=100, cpu_millicores=310)
    broken = bluegreen_peak.PeakSampler('candidate', 'pg', 'redis', *IMAGES.values())
    broken._snapshot = Mock(side_effect=ValueError('private detail'))
    broken.stopping.wait = Mock(return_value=False)
    broken._collect()
    broken.thread = Mock()
    broken.thread.is_alive.return_value = False
    with pytest.raises(RuntimeError, match='VM capacity sampling failed'):
        broken.stop()


def test_live_sample_has_three_windows_and_checks_host_internal_port(monkeypatch):
    slot = 'container=sub2api\nport=18081\n'
    monkeypatch.setattr(Path, 'read_text', lambda path: slot)
    monkeypatch.setattr(Path, 'is_symlink', lambda path: False)
    monkeypatch.setattr(bluegreen_peak.os, 'sched_getaffinity', lambda pid: {0, 1}, raising=False)
    monkeypatch.setattr(bluegreen_peak.time, 'sleep', Mock())
    monkeypatch.setattr(bluegreen_peak, '_process', lambda name: ('process', 'group'))
    monkeypatch.setattr(bluegreen_peak, '_run', lambda *args: 'host' if 'inspect' in args else
                        ('LISTEN' if ':19080' in args else ''))
    samples = [dict(LIVE, identity=('process', 'group'), affinity={0, 1}, constraints={},
                    ticks=index * 200, idle=idle, cpu_usec=cpu,
                    timestamp=index) for index, idle, cpu in [(1, 100, 100), (2, 250, 100100), (3, 300, 320100)]]
    monkeypatch.setattr(bluegreen_peak, '_host_snapshot', Mock(side_effect=samples))
    assert bluegreen_peak.live_capacity() == dict(LIVE, cpu_available=500, cpu_millicores=220,
                                                 candidate_port=18080, port_available=0)


@pytest.mark.parametrize('change', [dict(samples=2), dict(max_gap_ms=10001), dict(max_gap_ms=2999),
                                    dict(finished_ms=1806000), dict(started_ms=1600), dict(last_sample_ms=1801999),
                                    dict(image_ids=dict(IMAGES, postgres='sha256:' + '9' * 64)),
                                    dict(container_ids=dict(IDS, candidate='9' * 64))])
def test_reject_sparse_stale_or_unbound_vm_evidence(change):
    binding = (IMAGES['candidate'], IMAGES, 1500, 1801500, IDS['candidate'])
    bluegreen_peak.validate_peak(PEAK, *binding)
    with pytest.raises(RuntimeError, match='unproven'):
        bluegreen_peak.validate_peak(dict(PEAK, **change), *binding)


@pytest.mark.parametrize('field,new', [(0, 'f' * 64), (1, 'sha256:' + 'f' * 64), (3, '456'),
                                        (4, 'new-boot'), (5, '1')])
def test_sampling_rejects_substituted_runtime(monkeypatch, field, new):
    sampler = bluegreen_peak.PeakSampler('candidate', 'pg', 'redis', *IMAGES.values())
    rows = [[IDS[role], IMAGES[role], 'running', '123', 'boot', '0'] for role in bluegreen_peak.ROLES]
    monkeypatch.setattr(bluegreen_peak, '_run', lambda *args: '\n'.join(' '.join(row) for row in rows))
    monkeypatch.setattr(bluegreen_peak, '_process', lambda name, pid: (pid, name))
    rows[0][2:4] = ['created', '0']
    sampler._inspect(before_start=True)
    rows[0][2:4] = ['running', '123']
    sampler._inspect()
    rows[0][field] = new
    with pytest.raises(RuntimeError, match='changed'):
        sampler._inspect()


@pytest.mark.parametrize('missed', ['startup', 'middle', 'end', 'none'])
def test_created_container_baseline_through_verified_activation(monkeypatch, missed):
    sampler = bluegreen_peak.PeakSampler(IDS['candidate'], 'pg', 'redis', *IMAGES.values())
    sampler.thread = Mock()
    sampler.thread.is_alive.return_value = False
    now = 1000
    launched = False

    def runtime(*args):
        if args[:2] == ('docker', 'inspect') and len(args) == 7:
            return '\n'.join(f'{IDS[role]} {IMAGES[role]} ' +
                             ('created 0' if not launched and role == 'candidate' else 'running 123') + ' boot 0'
                             for role in bluegreen_peak.ROLES)
        if args[:2] == ('docker', 'inspect') and '.Mounts' in args[3]:
            assert not launched and args[-1] == IDS['candidate']
            return '/data'
        if args[:3] == ('docker', 'exec', IDS['postgres']):
            return '/pg' if 'SHOW data_directory' in args[-1] else '6'
        if args[0] == 'du':
            assert Path(args[-1]) in (Path('/data'), Path('/proc/123/root/pg'))
            return '130' if launched else '100'
        if args[:3] == ('docker', 'inspect', '--size'):
            return '100'
        if args[:2] == ('docker', 'diff'):
            return 'C /app\nA /app/log'
        if args[:3] == ('docker', 'exec', IDS['redis']):
            return 'connected_clients:9\nmaxclients:200'
        raise AssertionError(args)

    monkeypatch.setattr(bluegreen_peak, '_run', runtime)
    monkeypatch.setattr(bluegreen_peak, '_clock_ms', lambda: now)
    monkeypatch.setattr(bluegreen_peak, '_process', lambda name, pid: (Path('/proc/123'), name))
    monkeypatch.setattr(bluegreen_peak, '_usage', lambda *args: dict(memory_bytes=10000, cpu_usec=now * 10,
                                                                    file_descriptors=15))
    sampler.start()
    launched = True
    now += 10001 if missed == 'startup' else 500
    if missed == 'startup':
        with pytest.raises(RuntimeError, match='sampling failed'):
            sampler.started()
        return
    sampler.started()
    for index in range(179):
        now += 10000
        sampler._record()
    if missed == 'middle':
        now += 10001
        with pytest.raises(RuntimeError, match='measurement gap'):
            sampler._record()
        return
    now += 10000
    if missed == 'end':
        monkeypatch.setattr(bluegreen_peak, '_clock_ms', Mock(side_effect=[now, now + 10001]))
        with pytest.raises(RuntimeError, match='interval'):
            sampler.stop()
        return
    result = sampler.stop()
    bluegreen_peak.validate_peak(result, IMAGES['candidate'], IMAGES, 1100, now - 1, IDS['candidate'])
    assert result['docker_inodes'] == 3 and result['data_inodes'] == result['database_bytes'] == 30


def test_host_applies_ancestor_limits_even_when_leaf_unlimited(tmp_path, monkeypatch):
    monkeypatch.setattr(bluegreen_peak, 'CGROUP', tmp_path)
    parent = tmp_path / 'slice'
    leaf = parent / 'app'
    leaf.mkdir(parents=True)
    (leaf / 'cpu.max').write_text('max 100000')
    (leaf / 'memory.max').write_text('max')
    (parent / 'cpu.max').write_text('50000 100000')
    (parent / 'cpu.stat').write_text('usage_usec 300000')
    (parent / 'memory.max').write_text('5000')
    (parent / 'memory.current').write_text('4900')
    assert bluegreen_peak._constraints(leaf, 8000) == ({parent: (500, 300000)}, 100)
    (parent / 'cpu.max').unlink()
    with pytest.raises(FileNotFoundError):
        bluegreen_peak._constraints(leaf, 8000)


@pytest.mark.parametrize('path', ['docker', 'containerd', 'database', 'data'])
def test_inode_budget_blocks_even_if_bytes_sufficient(path):
    dual = capacity.dual_instance_budget(PEAK, LIVE)
    costs = dual['additional_disk_inodes']
    observed = {name + suffix: value for name in capacity.FILESYSTEMS['racknerd']
                for suffix, value in [('_device', 1), ('_free_bytes', 100 * capacity.GIB), ('_free_inodes', 20000)]}
    observed[path + '_device'] = 2
    observed[path + '_free_inodes'] = costs[path] - 1
    devices = capacity.filesystem_peaks('racknerd', observed, {'launch': dual['additional_disk_bytes']}, 0,
                                        inode_costs=costs)
    device = next(item for item in devices if path in item['paths'])
    assert device['shortfall_inodes'] == 1 and not device['sufficient'] and device['shortfall_bytes'] == 0
    assert sum(item['required_inodes'] for item in devices) == sum(costs.values())

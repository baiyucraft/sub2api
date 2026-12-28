"""Offline tests for Full DR phase budgets and physical allocation."""

import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace

import pytest


SCRIPTS = Path(__file__).resolve().parents[2]
DRIVER = SCRIPTS / 'full_dr/driver'
POLICY = runpy.run_path(str(DRIVER / 'capacity-policy.py'))
GIB = 1024 ** 3
BLOCK = 4096


def test_vm_budgets_reserve_staging_clone_and_restore_by_phase():
    source = {'source_archive_budget_bytes': GIB, 'image_inventory_bytes': 3 * GIB,
              'postgres_database_bytes': 5 * GIB, 'redis_memory_bytes': GIB // 64,
              'copied_config_bytes': GIB // 32,
              'production_max_wal_size_bytes': 2 * GIB, 'production_max_index_bytes': GIB,
              'source_stream_lengths': [GIB, BLOCK, BLOCK, GIB, GIB, GIB, BLOCK, BLOCK]}
    layout = {'archive_files': 80, 'archive_dirs': 20, 'runtime_files': 40, 'runtime_dirs': 10}
    budgets = {}
    for phase in POLICY['PHASE_COPIES']:
        budget = POLICY['vm_budget'](source, phase, 4 * GIB, GIB, GIB, GIB, BLOCK, archive_layout=layout)
        budgets[phase] = budget
        assert budget['vm_post_peak_bytes'] == 2 * GIB
        assert budget['vm_required_inodes'] >= 2 * 101 + 50 + 1024
        assert budget['pg_wal_index_and_query_work_bytes'] == 3 * GIB
    assert [row['input_copies_bytes'] // row['input_single_copy_bytes'] for row in budgets.values()] == [2, 2, 1, 1, 0]
    assert [row['pending_clone_bytes'] for row in budgets.values()] == [GIB, GIB, GIB, 0, 0]
    assert [row['sftp_upload_peak_bytes'] > 0 for row in budgets.values()] == [True, True, False, False, False]
    compact = POLICY['vm_budget'](source, 'before_launch', 4 * GIB, GIB, GIB, GIB, BLOCK,
                                  scenario_guest_optimization=True, archive_layout=layout)
    assert compact['vm_required_bytes'] < budgets['before_launch']['vm_required_bytes']
    assert compact['vm_required_inodes'] < budgets['before_launch']['vm_required_inodes']
    with pytest.raises(ValueError, match='unknown_capacity_phase'):
        POLICY['vm_budget'](source, 'before_signing', 0, GIB, GIB, GIB, BLOCK)


def test_growth_admission_rejects_one_byte_over_and_preserves_reserve():
    limits = {name: 100 for name in POLICY['WORKLOAD_GROWTH_BYTES']}
    limits['production_observed_wal_bytes'] = 100
    config = {'config_bound_bytes': 200, 'live_groups': {'app_data': {'logical_bytes': 100}}}
    window = {'samples': [{'du_count_links_roots': {'app_data': 100}}]}
    row = {**limits, 'config_sizing': json.dumps({'bound': config, 'window': window}),
           'production_capture_need_inodes': 50, 'source_archive_budget_bytes': GIB,
           'growth_margin_bytes': GIB, 'capture_peak_bytes': 3 * GIB, 'export_peak_bytes': GIB,
           'capacity_available_min_bytes': 4 * GIB, 'capacity_available_min_inodes': 50}
    approved = {'config': {'config_limit_bytes': 200, 'app_data_limit_bytes': 100},
                'workload_limits': limits, 'required_inodes': 50, 'plain_limit_bytes': GIB,
                'growth_margin_bytes': GIB, 'capture_peak_bytes': 3 * GIB, 'export_peak_bytes': GIB}
    check = POLICY['workload_within_admission']
    assert check(row, approved)
    for field in limits:
        assert not check(dict(row, **{field: 101}), approved)
    assert not check(dict(row, capacity_available_min_bytes=4 * GIB - 1), approved)
    assert not check(dict(row, capacity_available_min_inodes=49), approved)
    assert not check(dict(row, production_capture_need_inodes=51), approved)
    config['live_groups']['app_data']['logical_bytes'] += 1
    assert not check(dict(row, config_sizing=json.dumps({'bound': config, 'window': window})), approved)


def test_production_readiness_uses_lowest_current_inode_sample(monkeypatch):
    budget = POLICY['production_budget']
    config = {'native_config_bytes': BLOCK, 'config_bound_bytes': BLOCK}
    monkeypatch.setitem(budget.__globals__, 'config_sizing', lambda *_: config)
    monkeypatch.setitem(budget.__globals__, 'production_export_plan', lambda *_: [])
    monkeypatch.setitem(budget.__globals__, 'production_reserve_plan', lambda *_: (GIB, GIB))
    layout = {'device': 1, 'allocation_unit': BLOCK, 'boot_sha256': 'boot', 'config_window': {}, 'limits': {}}
    measurement = {'storage_before': [{'device': 1, 'block': BLOCK}],
                   'storage_after': [{'device': 1, 'block': BLOCK}], 'images': [{'image_size_bytes': BLOCK}]}
    window = {'started_ns': 10**9, 'finished_ns': 2 * 10**9}
    row = {name + '_free_bytes': 8 * GIB for name in ('root', 'docker', 'containerd', 'releases', 'work', 'pg', 'wal')}
    row.update(production_block_bytes=BLOCK, production_device=1, capacity_boot_sha256='boot',
               config_sizing=json.dumps({'window': window, 'bound': config, 'layout_sha256': 'layout'}),
               capacity_observed_at=1, pg_dump_bytes=BLOCK, redis_memory_bytes=BLOCK,
               postgres_database_bytes=BLOCK, config_root_objects=1, storage_filesystems=1)
    check = POLICY['production_peaks_match']
    for inodes, ready in ((258, 'true'), (257, 'false'), (0, 'false')):
        row['storage_free_inodes'] = f'900,900,900,900,900,900,{inodes}'
        expected = budget(row, measurement, layout, 'layout')
        assert expected['capacity_available_min_inodes'] == inodes
        assert check(dict(row, **expected, capacity_ready=ready), measurement, layout, 'layout')
        assert not check(dict(row, **expected, capacity_ready='false' if ready == 'true' else 'true'),
                         measurement, layout, 'layout')
        expected['capacity_available_min_inodes'] += 1
        assert not check(dict(row, **expected, capacity_ready=ready), measurement, layout, 'layout')


def test_native_sftp_pins_and_assembly_use_transfer_allocation():
    native_ssh = SCRIPTS / 'release/ssh.py'
    contract = POLICY['SFTP_CONTRACT']
    assert hashlib.sha256(native_ssh.read_bytes()).hexdigest() == contract['ssh_py_sha256']
    minimum = contract['parallel_min_bytes']
    budget = POLICY['sftp_file_budget']
    serial = budget(minimum, BLOCK, host='racknerd', direction='download')
    parallel = budget(minimum, BLOCK, host='local_vm', direction='upload')
    just_below = budget(minimum - 1, BLOCK, host='local_vm', direction='upload')
    assert serial['part_sizes'] == just_below['part_sizes'] == []
    assert len(parallel['part_sizes']) == contract['parallel_parts']
    assert parallel['peak_bytes'] > serial['peak_bytes']


def test_local_volume_reports_actual_allocated_bytes(tmp_path):
    root = tmp_path.resolve()
    file = root / 'fixture.tar'
    with file.open('xb') as stream:
        stream.write(bytes(2 * BLOCK + 17))
        stream.flush()
        os.fsync(stream.fileno())
    volume = POLICY['local_storage'](root)
    allocated = POLICY['local_file_allocation'](file, file.stat().st_size, volume['device'])
    assert POLICY['physical_allocation_matches'](allocated, file.stat().st_size, volume['allocation_unit'])
    with pytest.raises(RuntimeError):
        POLICY['local_file_allocation'](file, file.stat().st_size, volume['device'] + 1)


def test_stream_guard_blocks_one_block_or_inode_short_before_open(monkeypatch, tmp_path):
    writer = POLICY['write_bounded_stream']
    maximum = POLICY['stream_limit'](BLOCK + 1, BLOCK)
    opens = []

    def open_descriptor(_path, *_args, **kwargs):
        assert not kwargs, 'capacity rejection must precede file creation'
        opens.append(_path)
        return 12

    native_os = SimpleNamespace(O_RDONLY=0, O_DIRECTORY=1, O_NOFOLLOW=2,
                                path=os.path, open=open_descriptor, close=lambda fd: None)
    monkeypatch.setitem(sys.modules, 'os', native_os)
    for free, inodes in ((GIB + maximum - BLOCK, 20), (GIB + maximum, 4)):
        monkeypatch.setitem(writer.__globals__, 'filesystem_sample', lambda *args: (free, inodes))
        with pytest.raises(RuntimeError, match='stream_initial_capacity_unavailable'):
            writer(str(tmp_path / 'fixture.tar'), io.BytesIO(), 1, BLOCK, BLOCK + 1, maximum, GIB, 4, lambda: None)
    assert len(opens) == 2
    assert not (tmp_path / 'fixture.tar').exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='requires Linux st_blocks, statvfs and O_NOFOLLOW')
def test_stream_guard_enforces_real_filesystem_allocation(tmp_path):
    path = tmp_path / 'fixture.tar'
    fs = os.statvfs(tmp_path)
    size = 2 * fs.f_frsize + 15
    payload = bytes(size)
    limit = POLICY['stream_limit'](size, fs.f_frsize)
    result = POLICY['write_bounded_stream'](
        str(path), io.BytesIO(payload), tmp_path.stat().st_dev, fs.f_frsize, size, limit, fs.f_frsize, 1, lambda: None,
    )
    assert path.read_bytes() == payload
    assert result['allocated_bytes'] == path.stat().st_blocks * 512 <= limit
    with pytest.raises(FileExistsError):
        POLICY['write_bounded_stream'](
            str(path), io.BytesIO(payload), tmp_path.stat().st_dev, fs.f_frsize, size, limit, fs.f_frsize, 1, lambda: None,
        )


def test_meter_fixture_payload_pins_current_program_and_manifest():
    meter = runpy.run_path(str(SCRIPTS / 'full_dr/vm-meter-check.py'))
    source = POLICY['STREAM_ALLOCATION_SOURCE'] + '\n' + POLICY['ARCHIVE_METER_SOURCE']
    args = ('a' * 40, '100-' + 'b' * 12 + '-200-abcdef12', source, POLICY['ARCHIVE_LAYOUT_GROUPS'])
    payload = meter['fixture_payload'](*args, 'c' * 64)
    assert payload == meter['fixture_payload'](*args, 'c' * 64)
    assert payload != meter['fixture_payload'](*args, 'd' * 64)
    assert len(meter['CASES']) == 9
    assert b'FULL_DR_CAPTURE_CONFIG_WITNESS' in payload
    assert b'stream_initial_capacity_unavailable' in payload
    assert b'/usr/bin/env -S /usr/bin/python3 -X utf8 -I -S -B' in payload


def test_meter_fixture_requires_the_expected_redacted_rejection_and_file_state():
    fixture = runpy.run_path(str(SCRIPTS / 'full_dr/vm-meter-check.py'))
    verify = fixture['rejection_reason']
    for case, reason in fixture['EXPECTED_REJECTIONS'].items():
        stderr = f'capture_stage=archive_capacity_meter reason={reason}\n'.encode()
        result = SimpleNamespace(returncode=1, stdout=b'', stderr=stderr)
        ciphertext = case == 'mutation'
        assert verify(case, result, ciphertext_created=ciphertext, receipt_created=False) == reason
        for field, rejected in (('returncode', 2), ('stdout', b'unexpected'), ('stderr', b''),
                                ('stderr', stderr + b'unexpected\n')):
            forged = SimpleNamespace(**dict(vars(result), **{field: rejected}))
            with pytest.raises(RuntimeError, match='fixture_wrong_rejection_' + case):
                verify(case, forged, ciphertext_created=ciphertext, receipt_created=False)
        for has_ciphertext, has_receipt in ((ciphertext, True), (not ciphertext, False)):
            with pytest.raises(RuntimeError, match='fixture_wrong_rejection_' + case):
                verify(case, result, ciphertext_created=has_ciphertext, receipt_created=has_receipt)


def test_seed_digest_binds_each_provisioning_input(tmp_path):
    clone = runpy.run_path(str(DRIVER / 'guest-clone.py'))
    descriptor, receipt = tmp_path / 'runtime-seed.json', tmp_path / 'runtime-receipt.json'
    descriptor.write_bytes(b'{"status":"verified"}')
    receipt.write_bytes(b'{"guest_started":false}')
    root = tmp_path / 'rootfs'
    root.mkdir()
    binary = root / 'binary'
    binary.write_bytes(b'current binary')
    compose = clone['COMPOSE_SHA256']
    docker = clone['DOCKER_VERSION']
    provisioning = (SCRIPTS.parent / 'references/backup-and-restore.md').read_text(encoding='utf-8')
    assert docker in provisioning and compose in provisioning

    def fingerprint():
        return clone['seed_identity'](descriptor, receipt, clone['inventory'](root), docker, compose)['vm_seed_sha256']

    approved = fingerprint()
    for path in (descriptor, receipt, binary):
        original = path.read_bytes()
        path.write_bytes(original + b' ')
        assert fingerprint() != approved
        path.write_bytes(original)
        assert fingerprint() == approved

"""Verify the versioned controller, the session originals and the frozen copies."""

import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys


HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
ROOT = SCRIPTS.parents[3]
DRIVER = HERE / 'driver'
FLAGS = ('-X', 'utf8', '-I', '-S', '-B')
DRIVER_FILES = frozenset((
    'active-source.py', 'capacity-policy.py', 'capture-current-source.py', 'clock-proof.py',
    'collect-drill-result.py', 'guest-clone.py', 'hold-locks.py', 'independent-review-offline.py',
    'independent-review-post-v3.py', 'launch-drill.py', 'make-drill-inputs.py', 'monitor-guest.py',
    'prepare-closure.py', 'prepare-runtime.py', 'run.py', 'sign-drill-result.py',
    'source-transfer.py', 'stage-drill.py', 'stage-helper.py',
))
ACTIVE_FILES = frozenset((
    'manifest.json', 'gate/gate.json', 'gate/gate.sig', 'gate/production-result.json',
    'release-report.json',
))
OWNER_FILES = {
    'owner-source.json': 'owner_source_sha256',
    'owner-item-readback.json': 'owner_item_sha256',
    'owner-scope.json': 'owner_scope_sha256',
}
MANIFEST_FIELDS = {
    'schema', 'target_commit', 'profile', 'mode', 'files', 'active_release_id',
    'active_files', *OWNER_FILES.values(), 'guest_storage_report_sha256',
}
EPISODE_FILES = {
    'recovery-review-scope.json': 'scope_file_sha256',
    'production-observation.json': 'production_observation_file_sha256',
    'active-pin.json': 'active_pin_sha256',
    'production-export-lengths.json': 'production_export_lengths_sha256',
    'production-archive-layout.json': 'production_archive_layout_sha256',
    'archive-meter-linux.json': 'archive_meter_linux_sha256',
}


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def hex_digest(value, length=64):
    return isinstance(value, str) and re.fullmatch(f'[0-9a-f]{{{length}}}', value) is not None


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def document(data):
    def unique(items):
        values = dict(items)
        require(len(values) == len(items), 'duplicate_json_key')
        return values

    def invalid_number(_):
        raise ValueError('nonfinite_json_number')

    value = json.loads(data, object_pairs_hook=unique, parse_constant=invalid_number)
    require(type(value) is dict, 'json_object_required')
    return value


def physical(path, *, directory=False):
    require(path.is_absolute() and path.resolve(strict=True) == path, 'canonical_absolute_path_required')
    info = path.lstat()
    require(not getattr(info, 'st_file_attributes', 0) & 0x400, 'reparse_point_forbidden')
    if directory:
        require(stat.S_ISDIR(info.st_mode), 'directory_required')
    else:
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'single_regular_file_required')
    return info


def original(path, expected=None, *, limit=64 * 1024 * 1024):
    before = physical(path)
    require(0 < before.st_size <= limit, 'input_size_out_of_bounds')
    data = path.read_bytes()
    after = physical(path)
    keys = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
    require(len(data) == before.st_size and all(getattr(before, k) == getattr(after, k) for k in keys),
            'input_changed_during_read')
    require(expected is None or digest(data) == expected, 'input_digest_differs')
    return data


def save(path, data):
    with path.open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    require(original(path) == data, 'write_readback_differs')


def fixed_environment():
    require(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
            and sys.flags.utf8_mode and not sys.flags.optimize, 'use_python_X_utf8_I_S_B')
    require(not any(os.environ.get(key) for key in (
        'SUB2API_EVENT_LOG', 'SUB2API_RELEASE_ID', 'SUB2API_DEPLOYMENT_MODE',
    )), 'inherited_release_context_forbidden')
    for key in tuple(os.environ):
        if key.startswith('GIT_'):
            del os.environ[key]
    os.environ.update(GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1',
                      SUB2API_APP_ROOT=str(ROOT), SUB2API_RUN_ROOT=str(ROOT / '.tmp/releases'),
                      SUB2API_SSH_CONFIG=str(ROOT / '.ssh.local'))


def git(*args):
    return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=ROOT)


def verify_target(commit, profile):
    fixed_environment()
    require(hex_digest(commit, 40) and git('symbolic-ref', 'HEAD').strip() == b'refs/heads/main'
            and git('rev-parse', 'HEAD').strip() == git('rev-parse', 'refs/remotes/origin/main').strip() == commit.encode()
            and not git('status', '--porcelain', '--untracked-files=all'), 'clean_pushed_main_required')
    runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
    from release.profiles import CURRENT_RELEASE_PROFILE, get_profile

    require(profile == CURRENT_RELEASE_PROFILE and get_profile(profile)['name'] == profile,
            'current_release_profile_required')


def driver_inventory(commit):
    prefix = DRIVER.relative_to(ROOT).as_posix()
    entries = {}
    for entry in git('ls-tree', '-rz', commit, '--', prefix).split(b'\0'):
        if entry:
            info, path = entry.split(b'\t', 1)
            mode, kind, object_id = info.split()
            require(mode in (b'100644', b'100755') and kind == b'blob', 'versioned_driver_must_be_regular')
            entries[Path(os.fsdecode(path)).relative_to(prefix).as_posix()] = object_id
    require(entries.keys() == DRIVER_FILES and {path.name for path in DRIVER.iterdir()} == DRIVER_FILES,
            'versioned_driver_inventory_differs')
    result = {}
    for name, object_id in entries.items():
        source = DRIVER / name
        raw = original(source)
        header = f'blob {len(raw)}\0'.encode()
        if len(object_id) == 40:
            computed = hashlib.sha1(header + raw).hexdigest()
        else:
            computed = digest(header + raw)
        require(computed.encode() == object_id, 'versioned_driver_bytes_differ_from_target')
        compile(raw, str(source), 'exec', dont_inherit=True)
        result[name] = digest(raw)
    return result


def verify_manifest(path, expected):
    require(hex_digest(expected), 'manifest_sha256_required')
    manifest = document(original(path, expected))
    require(set(manifest) == MANIFEST_FIELDS and type(manifest['schema']) is int and manifest['schema'] == 1
            and manifest['mode'] == 'downtime', 'invalid_source_manifest')
    verify_target(manifest['target_commit'], manifest['profile'])
    files, active = manifest['files'], manifest['active_files']
    release_id = manifest['active_release_id']
    require(isinstance(release_id, str) and re.fullmatch(r'[1-9][0-9]*-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}', release_id)
            and type(files) is dict and files.keys() == DRIVER_FILES
            and type(active) is dict and active.keys() == ACTIVE_FILES
            and all(hex_digest(value) for value in (*files.values(), *active.values(),
                                                    *(manifest[key] for key in OWNER_FILES.values())))
            and (manifest['guest_storage_report_sha256'] is None or hex_digest(manifest['guest_storage_report_sha256'])),
            'invalid_manifest_inventory')
    require(files == driver_inventory(manifest['target_commit']), 'source_manifest_driver_bytes_differ')
    for name, expected in active.items():
        original(ROOT / '.tmp/releases' / release_id / name, expected)
    return manifest


def build_manifest(commit, profile, active_release_id, owners, guest_report):
    verify_target(commit, profile)
    require(re.fullmatch(r'[1-9][0-9]*-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}', active_release_id),
            'invalid_active_release_id')
    active = ROOT / '.tmp/releases' / active_release_id
    owner_hashes = {OWNER_FILES[name]: digest(original(path)) for name, path in owners.items()}
    return {'schema': 1, 'target_commit': commit, 'profile': profile, 'mode': 'downtime',
            'files': driver_inventory(commit), 'active_release_id': active_release_id,
            'active_files': {name: digest(original(active / name)) for name in sorted(ACTIVE_FILES)},
            **owner_hashes,
            'guest_storage_report_sha256': digest(original(guest_report)) if guest_report is not None else None}


def session_path(session):
    require(isinstance(session, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', session)
            and session.upper() not in {'CON', 'PRN', 'AUX', 'NUL', *(f'{p}{n}' for p in ('COM', 'LPT') for n in range(1, 10))},
            'invalid_session_name')
    return ROOT / '.tmp/full-dr' / session


def run_paths(run):
    require(run.is_absolute() and run.parent == session_path(run.parent.name)
            and re.fullmatch(r'run-[0-9a-f]{12}-r[1-9][0-9]*', run.name), 'invalid_run_path')
    stamp = run.name.removeprefix('run-')
    return run.parent / f'observation-{stamp}', run.parent / f'work-{stamp}'


def prepare_record(run, manifest, manifest_sha256):
    return {'schema': 1, 'target_commit': manifest['target_commit'], 'profile': manifest['profile'],
            'mode': manifest['mode'], 'active_release_id': manifest['active_release_id'],
            'run': run.relative_to(ROOT).as_posix(), 'source_manifest_sha256': manifest_sha256}


def verify_owner_scope(run, manifest, data):
    scope = document(data)
    require(type(scope['schema']) is int and scope['schema'] == 1
            and scope['type'] == 'full-dr-owner-authorization' and scope['decision'] == 'approve'
            and scope['scope'] == 'offline-full-dr-only'
            and scope['session'] == run.parent.name and scope['run'] == run.name
            and all(scope[key] == manifest[key] for key in (
                'target_commit', 'profile', 'mode', 'active_release_id', 'owner_source_sha256', 'owner_item_sha256',
            )), 'owner_scope_is_for_another_run')


def verify_run(run, manifest_sha256):
    observation, work = run_paths(run)
    for path in (run, observation, work):
        physical(path, directory=True)
    manifest = verify_manifest(run.parent / 'source-manifest.json', manifest_sha256)
    require(run.name.startswith(f"run-{manifest['target_commit'][:12]}-r"), 'run_target_differs')
    require(original(work / 'prepare.json') == canonical(prepare_record(run, manifest, manifest_sha256)),
            'prepared_run_binding_changed')
    for name, key in OWNER_FILES.items():
        original(run.parent / name, manifest[key])
    verify_owner_scope(run, manifest, original(run.parent / 'owner-scope.json', manifest['owner_scope_sha256']))
    require({path.name for path in run.iterdir() if path.suffix.lower() == '.py'} == DRIVER_FILES,
            'run_driver_inventory_differs')
    for name, expected in manifest['files'].items():
        original(run / name, expected)
    return manifest


def verify_frozen(run, manifest, manifest_sha256, intent_sha256=None):
    """Check the byte bindings before dispatching code from the run directory."""
    _, work = run_paths(run)
    prepare = prepare_record(run, manifest, manifest_sha256)
    marker = document(original(work / 'freeze-started.json'))
    require(marker['binding'] == prepare, 'freeze_start_binding_differs')
    intent_raw = original(run / 'drill-intent.json', intent_sha256)
    intent = document(intent_raw)
    episode_raw = original(run / 'episode-pins.json', marker['episode_pins_sha256'])
    episode = document(episode_raw)
    phases = document(original(run / 'phase-sources.json', intent['phase_source_pins_sha256']))
    closure = document(original(run / 'closure-receipt.json', intent['closure_receipt_sha256']))
    review = document(original(work / 'review-material.json'))
    closure_line, review_line = original(work / 'freeze-result.json').splitlines()
    frozen = document(closure_line)
    require(type(intent['schema']) is int and intent['schema'] == 1
            and intent['target_commit'] == episode['target_commit'] == phases['target_commit'] == manifest['target_commit']
            and intent['profile'] == episode['profile'] == phases['profile'] == manifest['profile']
            and phases['deployment_mode'] == manifest['mode']
            and phases['files'] == manifest['files'] and phases['copied_prior_evidence'] is False
            and episode['source_manifest_sha256'] == phases['source_manifest_sha256'] == manifest_sha256
            and phases['episode_pins_sha256'] == digest(episode_raw)
            and intent['base_commit'] == episode['base_commit'] == phases['base_commit']
            and intent['bundle_sha256'] == episode['helper_bundle_sha256'] == phases['helper_bundle_sha256']
            and intent['production_snapshot_sha256'] == episode['production_snapshot_sha256']
            and intent['production_identity'] == phases['production_identity'] == document(original(run / 'active-pin.json'))
            and intent['production_identity']['active_app']['release_id'] == manifest['active_release_id']
            and intent['production_current_image_id'] == episode['production_current_image_id']
            and intent['scope_file_sha256'] == episode['scope_file_sha256']
            and closure['target_commit'] == intent['target_commit']
            and closure['base_commit'] == intent['base_commit']
            and frozen['status'] == 'local_closure_prepared'
            and frozen['drill_id'] == intent['drill_id'] and frozen['intent_sha256'] == digest(intent_raw)
            and review == document(review_line)
            and review['intent_sha256'] == digest(intent_raw)
            and review['authorization_sha256'] == digest(original(run / 'user-authorization.txt')),
            'frozen_run_binding_differs')
    for name, key in EPISODE_FILES.items():
        require(hex_digest(episode[key]) and episode[key] == phases[key], 'frozen_input_binding_differs')
        original(run / name, episode[key])
    for name, key in OWNER_FILES.items():
        if name != 'owner-scope.json':
            original(run / name, manifest[key])
    report = manifest['guest_storage_report_sha256']
    if report is not None:
        original(run / 'guest-storage-linux-tests.json', report)
    return intent


def archive_meter_matches(value, run, manifest, manifest_sha256, meter, fixture_payload, *, now, expected_rejections):
    """Accept only the complete, fresh Linux test result for this generated program."""
    cases = value.get('cases')
    expected = ('success', *expected_rejections)
    if (type(cases) is not list or any(type(case) is not dict for case in cases)
            or tuple(case.get('case') for case in cases) != expected):
        return False
    receipt = cases[0].get('meter_receipt')
    boot = value.get('boot_id')
    return (value.get('status') == 'passed' and value.get('target_commit') == manifest['target_commit']
            and value.get('source_manifest_sha256') == manifest_sha256
            and value.get('run_dir') == run.relative_to(ROOT).as_posix()
            and type(value.get('exit')) is int and value['exit'] == 0
            and value.get('meter_source_sha256') == digest(meter.encode())
            and value.get('fixture_source_sha256') == digest(fixture_payload)
            and isinstance(value.get('kernel'), str) and value['kernel'].endswith('-generic')
            and isinstance(boot, str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', boot)
            and type(value.get('observed_at')) is int and 0 <= now - value['observed_at'] <= 7200
            and all(value.get(key) is True for key in ('cleaned', 'isolated_mount_namespace', 'fixture_locks_held'))
            and type(receipt) is dict and receipt.get('target_commit') == manifest['target_commit']
            and receipt.get('release_id') == manifest['active_release_id']
            and receipt.get('production_boot_sha256') == digest((boot + '\n').encode())
            and 'reason' not in cases[0]
            and all(type(case.get('exit')) is int and case['exit'] == (0 if name == 'success' else 1)
                    and case.get('receipt_created') is (name == 'success')
                    and case.get('ciphertext_created') is (name in ('success', 'mutation'))
                    for name, case in zip(expected, cases))
            and all(case.get('reason') == expected_rejections[case['case']] and 'meter_receipt' not in case
                    for case in cases[1:]))

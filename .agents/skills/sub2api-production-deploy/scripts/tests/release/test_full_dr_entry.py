"""Exercise the entrypoint with isolated Git data and a subprocess fixture driver."""

import hashlib
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest


SCRIPTS = Path(__file__).resolve().parents[2]
BIND = runpy.run_path(str(SCRIPTS / 'full_dr/binding.py'))
FLAGS = BIND['FLAGS']
PROFILE = '888'
ACTIVE_RELEASE = '887-abcdefabcdef-1234567890-abcdef01'
FIXTURE_DRIVER = '''
import hashlib
import json
from pathlib import Path
import sys

run = Path(__file__).resolve().parent
session = run.parent
phase, *flags = sys.argv[1:]
manifest = json.loads((session / 'source-manifest.json').read_bytes())
profile, target = manifest['profile'], manifest['target_commit']
stamp = run.name.removeprefix('run-')
observation = run.with_name('observation-' + stamp)
work = run.with_name('work-' + stamp)
def sha(data):
    return hashlib.sha256(data).hexdigest()
def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':')).encode()
def write(name, value):
    (run / name).write_bytes(canonical(value))

identity = {'active_app': {'release_id': manifest['active_release_id']}}
observations = {
    'scope': ('recovery-review-scope.json', 'scope_file_sha256'),
    'snapshot': ('production-observation.json', 'production_observation_file_sha256'),
    'active-pin': ('active-pin.json', 'active_pin_sha256'),
    'export-lengths': ('production-export-lengths.json', 'production_export_lengths_sha256'),
    'archive-layout': ('production-archive-layout.json', 'production_archive_layout_sha256'),
    'archive-meter-linux': ('archive-meter-linux.json', 'archive_meter_linux_sha256'),
}
if phase == 'observe':
    assert '--observe-production-readonly' in flags
    assert Path(flags[flags.index('--observation-dir') + 1]) == observation
    for label, (name, key) in observations.items():
        (observation / name).write_bytes(canonical(identity if label == 'active-pin' else {'label': label}))
elif phase in ('validate-inputs', 'freeze'):
    episode = {
        'schema': 1, 'profile': profile, 'target_commit': target, 'base_commit': 'a' * 40,
        'helper_bundle_sha256': 'b' * 64, 'production_snapshot_sha256': 'c' * 64,
        'source_manifest_sha256': flags[flags.index('--source-manifest-sha256') + 1],
        'production_current_image_id': 'sha256:' + 'd' * 64,
    }
    for label, (name, key) in observations.items():
        path = Path(flags[flags.index('--' + label) + 1])
        assert path == observation / name
        raw = path.read_bytes()
        episode[key] = sha(raw)
        if phase == 'freeze':
            (run / name).write_bytes(raw)
    episode_sha = sha(canonical(episode))
    if phase == 'validate-inputs':
        print(json.dumps({'status': 'validated_inputs', 'target': target, 'profile': profile,
                          'execution_authorized': False, 'source_count': len(manifest['files']),
                          'source_set_sha256': sha(canonical(manifest['files'])), 'episode_pins_sha256': episode_sha}))
    else:
        write('episode-pins.json', episode)
        fields = {**episode, 'deployment_mode': 'downtime', 'production_identity': identity,
                  'files': manifest['files'], 'copied_prior_evidence': False, 'episode_pins_sha256': episode_sha}
        write('phase-sources.json', fields)
        closure = {'target_commit': target, 'base_commit': episode['base_commit']}
        write('closure-receipt.json', closure)
        intent = {'schema': 1, 'drill_id': 'synthetic-drill', 'profile': profile,
                  'target_commit': target, 'base_commit': episode['base_commit'],
                  'closure_receipt_sha256': sha(canonical(closure)), 'phase_source_pins_sha256': sha(canonical(fields)),
                  'bundle_sha256': episode['helper_bundle_sha256'], 'production_identity': identity,
                  'production_snapshot_sha256': episode['production_snapshot_sha256'],
                  'production_current_image_id': episode['production_current_image_id'],
                  'scope_file_sha256': episode['scope_file_sha256']}
        write('drill-intent.json', intent)
        for name in ('owner-source.json', 'owner-item-readback.json'):
            (run / name).write_bytes((session / name).read_bytes())
        write('user-authorization.txt', {'fixture': 'owner bound'})
        material = {'intent_sha256': sha(canonical(intent)), 'drill_id': intent['drill_id'],
                    'authorization_sha256': sha((run / 'user-authorization.txt').read_bytes())}
        print(json.dumps({'status': 'local_closure_prepared', 'intent_sha256': material['intent_sha256'],
                          'drill_id': intent['drill_id']}))
        print(json.dumps(material))
elif phase == 'review-material':
    print((work / 'review-material.json').read_text().strip())
elif phase in ('hold', 'capture', 'retain'):
    assert '--execute' in flags
    print('fixture-' + phase)
else:
    raise RuntimeError('unexpected fixture phase')
'''


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def repo(tmp_path, request):
    root = tmp_path / 'fixture-repo'
    root.mkdir()

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, text=True).strip()

    git('init', '-q', '-b', 'main')
    scripts = root / SCRIPTS.relative_to(BIND['ROOT'])
    driver = scripts / 'full_dr/driver'
    driver.mkdir(parents=True)
    shutil.copyfile(SCRIPTS / 'full_dr.py', scripts / 'full_dr.py')
    shutil.copyfile(SCRIPTS / 'full_dr/binding.py', scripts / 'full_dr/binding.py')
    for name in BIND['DRIVER_FILES']:
        path = driver / name
        if getattr(request, 'param', None) == 'versioned':
            shutil.copyfile(SCRIPTS / 'full_dr/driver' / name, path)
        else:
            content = FIXTURE_DRIVER if name == 'run.py' else '# synthetic driver fixture\n'
            path.write_text(content, encoding='utf-8', newline='\n')
    release = scripts / 'release'
    release.mkdir()
    (release / '__init__.py').touch()
    (release / 'profiles.py').write_text(
        f'CURRENT_RELEASE_PROFILE = {PROFILE!r}\ndef get_profile(name): return {{"name": name}}\n',
        encoding='utf-8', newline='\n',
    )
    (release / 'process.py').write_text('def process_identity(pid): return f"fixture:{pid}"\n',
                                       encoding='utf-8', newline='\n')
    shutil.copyfile(SCRIPTS / 'release.py', scripts / 'release.py')
    (root / '.gitignore').write_text('.tmp/\n', encoding='utf-8', newline='\n')
    git('config', 'core.autocrlf', 'false')
    git('config', 'user.email', 'fixture@example.invalid')
    git('config', 'user.name', 'Fixture')
    git('add', '.')
    git('-c', 'commit.gpgsign=false', 'commit', '-qm', 'Synthetic offline fixture')
    commit = git('rev-parse', 'HEAD')
    git('update-ref', 'refs/remotes/origin/main', commit)
    active = root / '.tmp/releases' / ACTIVE_RELEASE
    for name in BIND['ACTIVE_FILES']:
        path = active / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'synthetic active original')
    inputs = root / '.tmp/inputs'
    inputs.mkdir()
    for name in BIND['OWNER_FILES']:
        (inputs / name).write_text('{"fixture":true}', encoding='utf-8')
    run = root / '.tmp/full-dr/offline-fixture' / f'run-{commit[:12]}-r1'
    scope = {
        'schema': 1, 'type': 'full-dr-owner-authorization', 'decision': 'approve',
        'scope': 'offline-full-dr-only', 'target_commit': commit, 'profile': PROFILE,
        'mode': 'downtime', 'active_release_id': ACTIVE_RELEASE, 'session': run.parent.name, 'run': run.name,
        'owner_source_sha256': digest(inputs / 'owner-source.json'),
        'owner_item_sha256': digest(inputs / 'owner-item-readback.json'),
    }
    (inputs / 'owner-scope.json').write_text(json.dumps(scope), encoding='utf-8')
    owners = ('--owner-source', inputs / 'owner-source.json', '--owner-item-readback',
              inputs / 'owner-item-readback.json', '--owner-scope', inputs / 'owner-scope.json')
    manifest = inputs / 'source-manifest.json'

    def cli(phase, *args, ok=True):
        result = subprocess.run([sys.executable, *FLAGS, str(scripts / 'full_dr.py'), phase,
                                 *(str(value) for value in args)], cwd=root, capture_output=True, text=True, encoding='utf8')
        assert (result.returncode == 0) is ok, result.stdout + result.stderr
        return result

    cli('manifest', '--commit', commit, '--profile', PROFILE, '--active-release-id', ACTIVE_RELEASE,
        '--output', manifest, *owners)
    observation = run.with_name(run.name.replace('run-', 'observation-', 1))
    work = run.with_name(run.name.replace('run-', 'work-', 1))
    source = ('--source-manifest-sha256', digest(manifest))
    pinned = ('--run-dir', run, *source)
    return root, driver, cli, git, manifest, owners, run, observation, work, source, pinned


def closure(repo):
    _, _, cli, _, manifest, owners, run, observation, _, source, pinned = repo
    cli('verify', '--source-manifest', manifest, *owners, *source)
    cli('prepare', '--source-manifest', manifest, *owners, *pinned)
    assert {file.name for file in run.iterdir()} == BIND['DRIVER_FILES']
    cli('observe', '--observe-production-readonly', *pinned)
    evidence = ('--observation-sha256', *(digest(observation / file) for file in (
        'recovery-review-scope.json', 'production-observation.json', 'active-pin.json',
        'production-export-lengths.json', 'production-archive-layout.json',
    )), '--archive-meter-linux-sha256', digest(observation / 'archive-meter-linux.json'),
        '--snapshot-sha256', 'c' * 64, '--helper-sha256', 'b' * 64)
    cli('validate', *evidence, *pinned)
    assert {file.name for file in run.iterdir()} == BIND['DRIVER_FILES']
    cli('freeze', *evidence, *pinned)
    intent = ('--intent-sha256', digest(run / 'drill-intent.json'))
    cli('verify-frozen', *pinned, *intent)
    return intent


def test_prepare_validate_freeze_and_reject_replay(repo):
    root, _, cli, _, manifest, owners, run, _, _, source, pinned = repo
    intent = closure(repo)
    assert 'attempt_already_exists' in cli('prepare', '--source-manifest', manifest, *owners, *pinned, ok=False).stderr
    other = run.with_name(run.name.removesuffix('1') + '2')
    assert 'owner_scope_is_for_another_run' in cli('prepare', '--source-manifest', manifest, *owners,
                                                 '--run-dir', other, *source, ok=False).stderr
    # Real active originals and the owner scope are checked again on re-entry.
    file = root / '.tmp/releases' / ACTIVE_RELEASE / 'gate/gate.sig'
    file.write_bytes(b'changed')
    assert 'input_digest_differs' in cli('verify-frozen', *pinned, *intent, ok=False).stderr
    file.write_bytes(b'synthetic active original')
    (run.parent / 'owner-scope.json').write_bytes(b'{}')
    assert 'input_digest_differs' in cli('verify-frozen', *pinned, *intent, ok=False).stderr
    assert 'invalid_run_path' in cli('verify-frozen', '--run-dir', run.parent / '..' / run.parent.name / run.name,
                                    *source, *intent, ok=False).stderr


def test_driver_drift_is_rejected_before_subprocess(repo):
    root, driver, cli, git, manifest, owners, run, _, _, _, pinned = repo
    cli('prepare', '--source-manifest', manifest, *owners, *pinned)
    sentinel = root / '.tmp/never-executed'
    script = run / 'run.py'
    initial = script.read_bytes()
    poison = f'from pathlib import Path\nPath({str(sentinel)!r}).touch()\n'.encode()
    script.write_bytes(poison)
    assert 'input_digest_differs' in cli('observe', '--observe-production-readonly', *pinned, ok=False).stderr
    script.write_bytes(initial)
    rel = (driver / 'run.py').relative_to(root)
    git('update-index', '--assume-unchanged', rel.as_posix())
    (driver / 'run.py').write_bytes(poison)
    assert 'versioned_driver_bytes_differ_from_target' in cli('observe', '--observe-production-readonly',
                                                              *pinned, ok=False).stderr
    assert not sentinel.exists()


def test_real_subprocess_receipts_and_replay(repo):
    _, _, cli, _, _, _, _, _, work, _, pinned = repo
    intent = closure(repo)
    for phase in ('hold', 'capture', 'retain'):
        flags = (*intent, '--review-sha256', 'f' * 64, '--execute', *pinned)
        assert cli(phase, *flags).stdout == f'fixture-{phase}\n'
        receipt = work / 'receipts' / phase
        start, end = [json.loads((receipt / name).read_bytes()) for name in ('start.json', 'exit.json')]
        assert start['intent_sha256'] == intent[1]
        assert end['pid'] > 0 and end['process_token'] == f"fixture:{end['pid']}"
        assert end['returncode'] == 0 and end['start_sha256'] == digest(receipt / 'start.json')
        assert end['stdout_sha256'] == digest(receipt / 'stdout')
        assert end['stderr_sha256'] == digest(receipt / 'stderr')
        cli(phase, *flags, ok=False)


def test_reject_unpushed_main(repo):
    _, _, cli, git, manifest, owners, _, _, _, source, _ = repo
    git('update-ref', '-d', 'refs/remotes/origin/main')
    cli('verify', '--source-manifest', manifest, *owners, *source, ok=False)


@pytest.mark.parametrize('repo', ['versioned'], indirect=True)
def test_manifest_and_prepare_on_all_versioned_drivers(repo):
    _, driver, cli, _, manifest, owners, run, _, _, source, pinned = repo
    checked = json.loads(cli('verify', '--source-manifest', manifest, *owners, *source).stdout)
    cli('prepare', '--source-manifest', manifest, *owners, *pinned)
    assert checked['source_count'] == 19
    assert {path.name for path in run.iterdir()} == BIND['DRIVER_FILES']
    for name in BIND['DRIVER_FILES']:
        assert (run / name).read_bytes() == (driver / name).read_bytes()


def test_linux_meter_requires_fresh_complete_same_run_payload():
    meter_check = runpy.run_path(str(SCRIPTS / 'full_dr/vm-meter-check.py'))
    policy = runpy.run_path(str(SCRIPTS / 'full_dr/driver/capacity-policy.py'))
    rejections = meter_check['EXPECTED_REJECTIONS']
    meter = '\n'.join(policy[name] for name in ('STREAM_ALLOCATION_SOURCE', 'ARCHIVE_METER_SOURCE'))
    target, manifest_sha = 'a' * 40, 'b' * 64
    manifest = {'target_commit': target, 'active_release_id': ACTIVE_RELEASE}
    payload = meter_check['fixture_payload'](target, ACTIVE_RELEASE, meter, policy['ARCHIVE_LAYOUT_GROUPS'], manifest_sha)
    run = BIND['ROOT'] / '.tmp/full-dr/linux-fixture/run-aaaaaaaaaaaa-r1'
    boot = '12345678-abcd-1234-abcd-1234567890ab'
    cases = [{'case': name, 'exit': 0 if name == 'success' else 1,
              'receipt_created': name == 'success', 'ciphertext_created': name in ('success', 'mutation')}
             for name in ('success', *rejections)]
    cases[0]['meter_receipt'] = {'release_id': ACTIVE_RELEASE, 'target_commit': target,
                                'production_boot_sha256': BIND['digest']((boot + '\n').encode())}
    for case in cases[1:]:
        case['reason'] = rejections[case['case']]
    report = {'status': 'passed', 'exit': 0, 'kernel': '6.8.0-generic', 'boot_id': boot, 'observed_at': 10_000,
              'target_commit': target, 'run_dir': run.relative_to(BIND['ROOT']).as_posix(),
              'source_manifest_sha256': manifest_sha, 'meter_source_sha256': BIND['digest'](meter.encode()),
              'fixture_source_sha256': BIND['digest'](payload), 'isolated_mount_namespace': True,
              'fixture_locks_held': True, 'cleaned': True, 'cases': cases}
    def matches(value, path=run):
        return BIND['archive_meter_matches'](value, path, manifest, manifest_sha, meter, payload, now=10_001,
                                             expected_rejections=rejections)

    assert matches(report)
    for field, value in {
        'cases': cases[:-1], 'source_manifest_sha256': 'c' * 64, 'fixture_source_sha256': 'd' * 64,
        'meter_source_sha256': 'e' * 64, 'boot_id': 'abcdefab-abcd-1234-abcd-1234567890ab',
        'isolated_mount_namespace': False, 'observed_at': 1,
    }.items():
        assert not matches({**report, field: value})
    for index, case in enumerate(cases[1:], 1):
        missing_reason = {name: value for name, value in case.items() if name != 'reason'}
        different_reason = next(reason for reason in rejections.values() if reason != case['reason'])
        for invalid in (missing_reason, {**case, 'reason': different_reason}, {**case, 'reason': 'unclassified'}):
            assert not matches({**report, 'cases': [*cases[:index], invalid, *cases[index+1:]]})
    assert not matches({**report, 'cases': [{**cases[0], 'reason': None}, *cases[1:]]})
    assert not matches(report, run.with_name('run-aaaaaaaaaaaa-r2'))


def test_native_freeze_preserves_scope_with_compact_evidence(tmp_path, monkeypatch):
    driver_path = SCRIPTS / 'full_dr/driver/run.py'
    run = tmp_path / 'run-aaaaaaaaaaaa-r1'
    run.mkdir()
    (run / 'run.py').touch()
    observation = tmp_path / 'observation-aaaaaaaaaaaa-r1'
    target, release_id = 'a' * 40, ACTIVE_RELEASE
    manifest = {'profile': PROFILE, 'target_commit': target, **dict.fromkeys(BIND['OWNER_FILES'].values(), 'b' * 64)}
    active = {'COMMIT': 'c' * 40, 'IMAGE': 'sha256:' + 'd' * 64, 'RELEASE_ID': release_id,
              'IDENTITY_FILE': 'active-pin.json', 'validate_pin': lambda value: value,
              'verify_origin': lambda *args: None}
    real_run_path = runpy.run_path

    def module(path, *args, **kwargs):
        if Path(path).name == 'binding.py':
            return {**BIND, 'verify_run': lambda *args: manifest,
                    'original': lambda *args: b'synthetic source manifest'}
        if Path(path).name == 'active-source.py':
            return active
        return real_run_path(path, *args, **kwargs)

    monkeypatch.setattr(runpy, 'run_path', module)
    freeze = runpy.run_path(str(driver_path))['freeze']
    names = {
        'scope': 'recovery-review-scope.json', 'snapshot': 'production-observation.json',
        'active_pin': 'active-pin.json', 'export_lengths': 'production-export-lengths.json',
        'archive_layout': 'production-archive-layout.json', 'archive_meter_linux': 'archive-meter-linux.json',
    }
    raw = {file: json.dumps({'fixture': file}, separators=(',', ':')).encode() for file in names.values()}
    scope = raw[names['scope']]
    compact = {'guest-storage-linux-tests.json': b'linux-report', 'guest-storage-linux-tests.log': b'linux-log',
               'guest-storage-asset-bridge.json': b'linux-bridge'}
    saved = {}
    reviewer = {
        'DRIVER_FILES': ('run.py',), 'OWNER_SOURCE': 'owner-source.json', 'OWNER_ITEM': 'owner-item-readback.json',
        'validate_owner_authorization': lambda *args: None, 'authorization_record': lambda *args: b'authorization',
    }
    monkeypatch.setattr(subprocess, 'run', lambda *args, **kwargs: None)
    freeze.__globals__.update(
        P=run, PACKAGE_ROOT=run.parent, clean=lambda *args, **kwargs: None,
        verify_source_manifest=lambda *args: None, observation_directory=lambda path: path,
        pins=lambda: {'run.py': 'a' * 64}, review_module=lambda: reviewer,
        external_input=lambda path, checksum: raw.get(path.name, b'owner material'),
        validate_export_measurement=lambda *args, **kwargs: {'storage_after': [{'device': 7, 'block': 4096}]},
        validate_archive_layout=lambda *args, **kwargs: {'device': 7, 'allocation_unit': 4096},
        archive_meter_linux_matches=lambda *args: True, guest_storage_inputs=lambda *args: compact,
        validate_scope=lambda *args: {'report': {}},
        save=saved.__setitem__, sha=lambda name: 'e' * 64, read=lambda name: {}, raw=lambda name: b'{}',
        review_material=lambda *args, **kwargs: {},
    )
    args = SimpleNamespace(commit=target, phase='freeze', **{key: observation / name for key, name in names.items()},
                           **dict.fromkeys((*[key + '_sha256' for key in names if key != 'snapshot'],
                                            'helper_sha256', 'snapshot_sha256', 'snapshot_file_sha256',
                                            'source_manifest_sha256'), 'a' * 64))
    freeze(args)
    assert saved[names['scope']] == scope
    assert all(saved[name] == value for name, value in compact.items())

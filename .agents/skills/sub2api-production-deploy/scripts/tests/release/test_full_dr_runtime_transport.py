"""Use the production driver code with disconnected SSH and holder fixtures."""

from collections import deque
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import pytest


SCRIPTS = Path(__file__).resolve().parents[2]
DRIVER = SCRIPTS / 'full_dr/driver'


@pytest.fixture
def driver(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    root = tmp_path / '.tmp/full-dr/session/run-aaaaaaaaaaaa-r1'
    root.mkdir(parents=True)
    for name in ('hold-locks.py', 'source-transfer.py', 'capacity-policy.py', 'capture-current-source.py',
                 'guest-clone.py', 'launch-drill.py', 'sign-drill-result.py'):
        shutil.copyfile(DRIVER / name, root / name)
    (root / 'drill-intent.json').write_text(json.dumps({'target_commit': 'a' * 40}))
    (root / 'recovery-review-scope.json').write_text(json.dumps({
        'report': {'base_commit': 'b' * 40}, 'production_current_image_id': 'sha256:' + 'c' * 64,
    }))
    real_run_path = runpy.run_path
    inputs = {'parse': json.loads, 'reviewed_driver': lambda intent: 'a' * 64, 'ACTIVE': {'REMOTE': ''},
              'CONTROL': ('release', 'abort', 'retain')}

    def run_path(path, *args, **kwargs):
        path = Path(path)
        if path.name == 'release.py':
            return real_run_path(str(SCRIPTS / 'release.py'), *args, **kwargs)
        if path.name == 'run.py':
            return inputs
        return real_run_path(str(path), *args, **kwargs)

    monkeypatch.setattr(runpy, 'run_path', run_path)
    return root, run_path(str(root / 'hold-locks.py')), run_path(str(root / 'source-transfer.py'))


@pytest.fixture
def bash_shell():
    git = shutil.which('git')
    bash = Path(git).resolve().parents[1] / 'bin/bash.exe' if os.name == 'nt' and git else shutil.which('bash')
    if not bash or not Path(bash).is_file():
        pytest.skip('requires Bash to execute the generated capture guard')
    return [str(bash), '--noprofile', '--norc']


def test_capture_rejects_different_image_of_same_size_before_capture(driver, bash_shell):
    root, _, _ = driver
    capture = runpy.run_path(str(root / 'capture-current-source.py'))
    images = [{'role': role, 'image_id': 'sha256:' + character * 64, 'image_size_bytes': 100}
              for role, character in zip(('app', 'postgres', 'redis'), 'abc')]
    guard = capture['image_capacity_script'](images)
    for slot in (None, 'app', 'postgres', 'redis'):
        ids = [row['image_id'] if row['role'] != slot else 'sha256:' + 'd' * 64 for row in images]
        shell = f'''set -Eeuo pipefail
active_container=fixture-app
docker() {{
    case "$1:$5" in
        container:fixture-app) printf '%s\\n' {ids[0]} ;;
        container:sub2api-postgres) printf '%s\\n' {ids[1]} ;;
        container:sub2api-redis) printf '%s\\n' {ids[2]} ;;
        image:*) printf '100\\n' ;;
        *) return 2 ;;
    esac
}}
{guard}
printf 'capture_admitted=%s\\n' "$images"
'''
        result = subprocess.run([*bash_shell, '-s'], input=shell.encode(), capture_output=True)
        if slot is None:
            assert result.returncode == 0 and result.stdout == b'capture_admitted=300\n'
        else:
            assert result.returncode == 1 and result.stdout == b''


def test_native_download_rejects_bad_ciphertext_and_does_not_repeat(driver, monkeypatch):
    root, _, source = driver
    data = b'encrypted offline fixture'
    capture = {'content': {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()},
               'artifact': '/source/artifact.tar.age', 'receipt': '/source/receipt.json'}
    (root / 'capture-receipt.json').write_bytes(b'{}')
    (root / 'source').mkdir()
    scope = source['download'].__globals__
    monkeypatch.setitem(scope, 'validate_metadata', lambda *_: None)
    monkeypatch.setitem(scope, 'ACTIVE', {'confirm': lambda *_: None})
    monkeypatch.setitem(scope, 'local_download_capacity', lambda *_: {})
    calls = []

    def receive(host, remote, destination):
        calls.append((host, remote))
        destination.write_bytes(b'x' * len(data))

    runner = SimpleNamespace(download_file=receive)
    with pytest.raises(RuntimeError, match='ciphertext_download_differs'):
        source['download'](runner, capture, {})
    with pytest.raises(RuntimeError, match='source_download_already_attempted'):
        source['download'](runner, capture, {})
    assert calls == [('racknerd', capture['artifact'])]
    assert not (root / 'source/download-receipt.json').exists()


def test_upload_requires_exact_order_and_no_shadow_inputs(driver, monkeypatch):
    _, _, source = driver
    scope = source['upload'].__globals__
    monkeypatch.setitem(scope, 'validate_metadata', lambda *_: None)
    destination = '/opt/sub2api-full-recovery-input/fixture'
    plan = [('unreviewed', destination, destination + '/unreviewed', {'bytes': 1})]
    with pytest.raises(RuntimeError, match='vm_upload_order_or_sizes_not_admitted'):
        source['upload'](None, {}, {}, {}, destination, {}, plan, {'vm_breakdown': {'sftp_upload_lengths': [1]}})


def test_terminal_control_rejects_ambiguous_intent_and_abort_after_side_effect(driver, monkeypatch):
    root, locks, _ = driver
    controls = locks['control'].__globals__['DRIVER']
    request = {'intent_sha256': 'intent-sha', 'binding': 'binding', 'failure_sha256': None}
    monkeypatch.setitem(controls, 'read', lambda _: request)
    monkeypatch.setitem(controls, 'sha', lambda _: 'intent-sha')
    monkeypatch.setitem(controls, 'phase_state', lambda _: ('capture', None))
    (root / 'locks-abort.json').touch()
    assert locks['control']({}, 'binding') == 'abort'
    (root / 'key-generation-intent.json').touch()
    with pytest.raises(RuntimeError, match='pre_capture_abort_not_proven'):
        locks['control']({}, 'binding')
    with pytest.raises(RuntimeError, match='control_binding_differs'):
        locks['control']({}, 'other-binding')
    (root / 'locks-release.json').touch()
    with pytest.raises(RuntimeError, match='ambiguous_terminal_request'):
        locks['control']({}, 'binding')


def test_published_local_identity_is_bound_to_both_held_locks(driver, monkeypatch):
    root, locks, _ = driver
    lock_type = locks['RunLock']
    global_path = root / '.release.lock'
    shared = root / 'shared'
    shared.mkdir()
    vm_path = shared / 'lease.lock'
    global_path.touch()
    vm_path.touch()
    vm_expected = lock_type._identity(vm_path.lstat())
    data = b'{"drill_id":"drill"}'
    intent_sha = hashlib.sha256(data).hexdigest()
    driver_api = locks['publish_local_lock_identity'].__globals__['DRIVER']

    def save(name, value):
        with (root / name).open('x') as stream:
            json.dump(value, stream)

    monkeypatch.setitem(driver_api, 'save', save)
    monkeypatch.setitem(driver_api, 'sha', lambda name: intent_sha)
    state = {'pid': os.getpid(), 'process_token': 'local-process', 'lease_status': 'active'}
    publish = locks['publish_local_lock_identity']
    with lock_type(global_path, require_existing=True) as global_lock:
        with lock_type(vm_path, require_existing=True) as vm_lock:
            lease = SimpleNamespace(shared=shared, lock=vm_lock, state=state)
            with pytest.raises(RuntimeError, match='shared_vm_lock_identity_changed'):
                publish(global_lock, lease, vm_path, (0, 0), {'drill_id': 'drill'})
            assert not (root / 'locks-local-identity.json').exists()
            publish(global_lock, lease, vm_path, vm_expected, {'drill_id': 'drill'})
            with pytest.raises(FileExistsError):
                publish(global_lock, lease, vm_path, vm_expected, {'drill_id': 'drill'})
            assert json.loads((root / 'locks-local-identity.json').read_bytes()) == {
                'schema': 1, 'drill_id': 'drill', 'intent_sha256': intent_sha,
                'pid': os.getpid(), 'process_token': 'local-process',
                'locks': {'local_global': list(lock_type._identity(os.fstat(global_lock.descriptor))),
                          'local_vm': list(lock_type._identity(os.fstat(vm_lock.descriptor)))},
            }


def test_remote_helper_uses_fixed_interpreter_and_reviewed_bundle(driver):
    _, locks, _ = driver
    helper = '/opt/full-dr/stage/helper'
    for target, entry in (
            ({'module': 'release.full_recovery_authorization'}, 'runpy.run_module'),
            ({'alias': 'full_recovery_drill.py'}, 'runpy.run_path')):
        command = shlex.split(locks['remote_helper_command'](helper, **target))
        assert command[:-1] == ['/usr/bin/python3', '-X', 'utf8', '-I', '-S', '-B', '-c']
        code = command[-1]
        assert helper in code and entry in code
        assert 'site.getsitepackages()' in code and 'site.addsitedir' not in code
        compile(code, '<isolated-helper>', 'exec')


def test_generated_isolated_vm_commands_have_valid_shell_and_python(driver, bash_shell, monkeypatch):
    root, locks, _ = driver
    clone = (root / 'guest-clone.py').read_bytes()
    adapter = locks['DRIVER']

    def digest(data):
        return hashlib.sha256(data).hexdigest()

    adapter.update(raw=lambda _: clone, digest=digest, canonical=lambda value: json.dumps(value).encode(),
                   MANIFEST={'files': {'guest-clone.py': digest(clone)}})
    seed = locks['vm_sample_script']()
    monkeypatch.setitem(adapter, 'raw', lambda _: clone + b'\n')
    with pytest.raises(RuntimeError, match='guest_clone_driver_changed'):
        locks['vm_sample_script']()

    launch = runpy.run_path(str(root / 'launch-drill.py'))
    sign = runpy.run_path(str(root / 'sign-drill-result.py'))
    for api in (launch['LOCK_API'], sign['LOCKS']):
        api.update(helper_binding=lambda *_: 'binding', remote_holder_shell=lambda *_: '', helper_stage_check=lambda *_: '')
    stage = '/opt/sub2api-full-recovery-input/fixture'
    intent = {'drill_id': 'drill', 'target_commit': 'a' * 40, 'scope_file_sha256': 'b' * 64, 'bundle_sha256': 'c' * 64}
    proof = {'boot_id': 'boot', 'run_binding': 'binding'}
    launch_script, _ = launch['build'](stage, intent, 1200, {}, proof)
    sign_script, _ = sign['build'](stage, intent, {}, {'classification.json': 'd' * 64}, proof)
    for script in (seed, launch_script, sign_script):
        result = subprocess.run([*bash_shell, '-n'], input=script.encode(), capture_output=True)
        assert result.returncode == 0, result.stderr
        blocks = re.findall(r"<<'([A-Z_]+)'\n(.*?)\n\1\n", script, re.DOTALL)
        assert blocks
        for label, code in blocks:
            compile(code, label, 'exec')


class HolderChannel:
    def __init__(self, *, peer_eof):
        self.observation = {'boot_id': 'boot', 'locks': {'9': {'mode': 'WRITE'}, '8': {'mode': 'READ'}}}
        self.closed = self.eof_received = self.closing = False
        self.peer_eof = peer_eof
        self.frames = deque()
        self.nonces = []
        self.push(status='held', observation=self.observation)

    def push(self, **frame):
        self.frames.append((json.dumps(frame) + '\n').encode())

    def settimeout(self, seconds):
        assert 0 < seconds <= 30

    def write(self, payload):
        if payload == 'release-independent-maintenance\n':
            self.closing = True
            self.push(status='released')
        else:
            nonce = payload.strip().partition(':')[2]
            self.nonces.append(nonce)
            self.push(status='held', nonce=nonce, observation=self.observation)

    def flush(self):
        pass

    def shutdown_write(self):
        assert self.closing

    def exit_status_ready(self):
        return self.closing

    def recv_exit_status(self):
        return 0

    def recv(self, _):
        if self.frames:
            return self.frames.popleft()
        self.eof_received = self.peer_eof
        return b''

    def recv_stderr(self, _):
        return b''


@pytest.mark.parametrize('peer_eof', [True, False])
def test_holder_heartbeat_and_terminal_release_require_peer_eof(driver, monkeypatch, peer_eof):
    _, locks, _ = driver
    channel = HolderChannel(peer_eof=peer_eof)
    holder = locks['maintain'].__globals__
    phases = []
    records = {}
    published = []
    stdin = SimpleNamespace(write=channel.write, flush=channel.flush, channel=channel)
    connection = SimpleNamespace(
        get_transport=lambda: SimpleNamespace(is_active=lambda: True, set_keepalive=lambda _: None),
        exec_command=lambda *_args, **_kwargs: (stdin, SimpleNamespace(channel=channel), None),
        close=lambda: phases.append('connection_closed'),
    )
    runner = SimpleNamespace(connect=lambda node: connection)
    lease = SimpleNamespace(state={'vm_boot_id': 'boot', 'process_token': 'local'},
                            complete=lambda: pytest.fail('retain must preserve the shared owner'))
    intent = {'drill_id': 'drill', 'target_commit': 'target', 'source_release_id': 'release'}
    for name, substitute in {
        'run_binding': lambda _: 'run binding',
        'require_active_owner': lambda *_: None,
        'require_local_lease': lambda *_: ({}, b'original owner'),
        'control': lambda *_: 'retain',
        'idle_probe': lambda *_: phases.append('idle_probe'),
        'publish': lambda row: published.append(dict(row)),
        'publish_release_fact': lambda row: records.update(remote_fact=row),
    }.items():
        monkeypatch.setitem(holder, name, substitute)
    monkeypatch.setitem(holder['DRIVER'], 'save', lambda name, row: records.update({name: row}))
    monkeypatch.setitem(holder['DRIVER'], 'sha', lambda name: 'owner-sha'
                        if name in ('vm-lifecycle.json', 'locks-active-lease.json') else name)

    if peer_eof:
        final = locks['maintain'](lease, runner, intent, 'run binding', 'a' * 64)
        assert final['status'] == 'remote_released'
        assert records['remote_fact']['remote_exit_proven'] is True
    else:
        with pytest.raises(RuntimeError, match='remote_exit_unproven'):
            locks['maintain'](lease, runner, intent, 'run binding', 'a' * 64)
        assert published[-1]['status'] == 'release_outcome_uncertain'
        assert 'remote_fact' not in records
    assert records['locks-active-lease.json'] == b'original owner'
    assert 'locks-release-intent.json' in records
    assert published[0]['status'] == 'held' and published[0]['heartbeat_at'] > 0
    assert len(set(channel.nonces)) == len(channel.nonces) >= 5
    assert phases == ['idle_probe', 'idle_probe', 'connection_closed']

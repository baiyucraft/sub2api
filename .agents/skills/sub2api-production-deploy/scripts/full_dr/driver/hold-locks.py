"""Hold existing shared ownership and Gate EX / unit SH for one fresh drill."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import stat
import subprocess
import sys
import time
P = Path(__file__).resolve().parent
ROOT = P.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)

from release.atomic import atomic_write, canonical_json, read_replaceable_bytes
from release.full_recovery_guest import NGINX_MIME_BYTES, NGINX_MIME_SHA256
from release.state import RunLock
from release.vm_lifecycle import _shared_dir, _state_snapshot, load_settings, VMLease
from release.paths import RUN_ROOT
from release.process import process_identity
from release.recovery_evidence import load_signed_evidence, verify_full_recovery_evidence
from release.ssh import SSHRunner
VM_INPUT = '/opt/sub2api-full-recovery-input'
REMOTE_PYTHON = '/usr/bin/python3 -X utf8 -I -S -B'
REVIEW_DRIVER = runpy.run_path(str(P / 'run.py'))['reviewed_driver']
REMOTE = r"""
import fcntl,hashlib,json,os,re,stat,sys
from pathlib import Path
def need(ok,why):
 if not ok:raise RuntimeError(why)
need(os.geteuid()==0,'root_required')
boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
need(re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',boot),'invalid_boot')
paths={9:Path('/opt/sub2api-deploy/release-gates/release.lock'),8:Path('/usr/local/libexec/.sub2api-release-unit.lock')}
fds={}
for number,path in paths.items():
 before=path.lstat()
 need(path.resolve()==path and stat.S_ISREG(before.st_mode) and before.st_uid==before.st_gid==0 and before.st_nlink==1 and
      stat.S_IMODE(before.st_mode) in ((0o600,0o644) if number==9 else (0o600,)),'unsafe_shared_lock')
 opened=os.open(path,os.O_RDWR|os.O_NOFOLLOW)
 if opened!=number:
  os.dup2(opened,number);os.close(opened)
 fd=number;fds[number]=fd
 fcntl.flock(fd,(fcntl.LOCK_EX if number==9 else fcntl.LOCK_SH)|fcntl.LOCK_NB)
 need((before.st_dev,before.st_ino)==(os.fstat(fd).st_dev,os.fstat(fd).st_ino),'shared_lock_identity_changed')
def observation():
 locks={}
 for number,fd in fds.items():
  path=paths[number];a=path.lstat();b=os.fstat(fd);mode='WRITE' if number==9 else 'READ'
  need((a.st_dev,a.st_ino,a.st_uid,a.st_gid,a.st_nlink)==(b.st_dev,b.st_ino,0,0,1),'held_lock_inode_drift')
  lines=Path('/proc/self/fdinfo/'+str(fd)).read_text().splitlines()
  records=[re.fullmatch(r'lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+(WRITE|READ)\s+(\d+)\s+(\S+)\s+0\s+EOF',s) for s in lines if s.startswith('lock:')]
  need(len(records)==1 and records[0] and records[0][1]==mode and int(records[0][2])==os.getpid(),'held_flock_mode_drift')
  locks[str(number)]={'mode':mode,'device':b.st_dev,'inode':b.st_ino,'fd':fd}
 need(Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boot,'held_boot_drift')
 start=Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19]
 return {'pid':os.getpid(),'starttime':start,'boot_id':boot,'locks':locks}

def serve(stream,alarm):
 # Arm before stdout as well. A half-open pipe or partial line cannot reset the timer.
 alarm(120)
 print(json.dumps({'status':'held','observation':observation()},sort_keys=True),flush=True)
 while True:
  raw=stream.readline(65)
  need(raw and len(raw)<=64 and raw.endswith(b'\n'),'maintenance_holder_stdin_closed_or_invalid')
  token=raw[:-1].decode('ascii')
  if token=='release-independent-maintenance':print(json.dumps({'status':'released'},sort_keys=True),flush=True);sys.exit(0)
  need(re.fullmatch('probe(?:-closing)?:[0-9a-f]{32}',token),'invalid_lock_probe')
  state=observation()
  alarm(1800 if token.startswith('probe-closing:') else 120)
  print(json.dumps({'status':'held','nonce':token.split(':')[1],'observation':state},sort_keys=True),flush=True)

import signal
signal.signal(signal.SIGALRM,signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_UNBLOCK,{signal.SIGALRM})
serve(sys.stdin.buffer,signal.alarm)
"""
ABORT_REMOTE = r'''
import json,os,re,stat,subprocess
from pathlib import Path
def need(ok,why):
 if not ok:raise RuntimeError(why)
d=DATA['drill_id'];root=Path('/var/lib/sub2api-full-recovery-drills')/d/'rootfs'
unit=subprocess.run(['systemctl','show','sub2api-'+d+'.service','--property=LoadState,ActiveState,MainPID,ControlPID,ControlGroup'],capture_output=True,text=True,timeout=15)
fields=dict(line.split('=',1) for line in unit.stdout.splitlines())
idle=fields.get('LoadState')=='not-found' and fields.get('ActiveState')=='inactive'
failed=DATA['retain'] and fields.get('LoadState')=='loaded' and fields.get('ActiveState') in ('inactive','failed')
need(unit.returncode in (0,1) and (idle or failed) and fields.get('MainPID')=='0' and fields.get('ControlPID')=='0', 'abort_unit_not_idle')
group=fields['ControlGroup']
if group:
 need(group=='/system.slice/sub2api-'+d+'.service','unknown_cgroup')
 path=Path('/sys/fs/cgroup'+group)
 if path.exists():need(not any(p.read_text().strip() for p in path.rglob('cgroup.procs')),'worker_cgroup_active')
need(DATA['retain'] or not os.path.lexists(root.parent),'abort_guest_root_present')
for line in Path('/proc/self/mountinfo').read_text().splitlines():
 mount=line.split(' ')[4].replace('\\040',' ').replace('\\134','\\')
 need(mount!=str(root) and not mount.startswith(str(root)+'/'),'abort_rootfs_mounted')
for proc in Path('/proc').iterdir():
 if not proc.name.isdigit():continue
 try:cmd=(proc/'cmdline').read_bytes()
 except (FileNotFoundError,ProcessLookupError):continue
 if b'\0' in cmd:need(not (b'systemd-nspawn' in cmd and (d.encode() in cmd or str(root).encode() in cmd)),'abort_worker_active')
print('abort_idle=true')
'''


def need(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def read(name): return DRIVER['read'](name)


def remote_helper_imports(helper, *, aliases=False):
    """Use the verified bundle and the system Python installation without site hooks."""
    return f'''
from pathlib import Path
import site, stat, sys

helper = Path({helper!r})
scripts = helper / 'sources/.agents/skills/sub2api-production-deploy/scripts'
for path in (helper, scripts):
    info = path.lstat()
    assert path.resolve() == path and stat.S_ISDIR(info.st_mode)
    assert (info.st_uid, info.st_gid) == (0, 0) and stat.S_IMODE(info.st_mode) == 0o700
sys.path.insert(0, str(scripts))
if {aliases!r}:
    sys.path.insert(0, str(helper))
for path in map(Path, site.getsitepackages()):
    if path.is_dir():
        info = path.lstat()
        assert path.resolve() == path and info.st_uid == info.st_gid == 0
        assert stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o022
        sys.path.append(str(path))
'''


def remote_helper_command(helper, *, module=None, alias=None):
    code = remote_helper_imports(helper, aliases=alias is not None) + '\nimport runpy\n'
    if module is not None:
        code += f'runpy.run_module({module!r}, run_name="__main__", alter_sys=True)\n'
    else:
        code += f'sys.argv[0] = str(helper / {alias!r})\nrunpy.run_path(sys.argv[0], run_name="__main__")\n'
    return REMOTE_PYTHON + ' -c ' + shlex.quote(code)


def run_binding(intent):
    need(not sys.flags.optimize, 'unoptimized_validation_required')
    episode = DRIVER['episode']()
    pins = read('phase-sources.json')
    frozen = read_replaceable_bytes(P / 'drill-intent.json', max_bytes=8192)
    need(json.loads(frozen) == intent and type(intent['schema']) is int and intent['schema'] == 1
         and re.fullmatch(r'full-dr-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}', intent['drill_id'])
         and intent['target_commit'] == episode['target_commit'] and intent['base_commit'] == DRIVER['BASE']
         and intent['production_current_image_id'] == DRIVER['IMAGE']
         and canonical_json(intent['production_identity']) == canonical_json(pins['production_identity']) == canonical_json(DRIVER['ACTIVE']['PIN'])
         and intent['phase_source_pins_sha256'] == DRIVER['sha']('phase-sources.json')
         and pins['episode_pins_sha256'] == DRIVER['sha'](DRIVER['EPISODE_FILE'])
         and intent['production_snapshot_sha256'] == pins['production_snapshot_sha256'] == episode['production_snapshot_sha256']
         and intent['bundle_sha256'] == pins['helper_bundle_sha256'] == episode['helper_bundle_sha256']
         and intent['scope_file_sha256'] == pins['scope_file_sha256'] == episode['scope_file_sha256']
         and intent['profile'] == DRIVER['PROFILE'] and 'recovery_release_id' not in intent
         and re.fullmatch(DRIVER['PROFILE'] + r'-' + intent['target_commit'][:12] + r'-[0-9]+-[0-9a-f]{8}', intent['source_release_id'])
         and all(pins[k] == intent[k] for k in ('target_commit', 'base_commit', 'profile')),
         'frozen_run_identity_invalid')
    return ' '.join((intent['drill_id'], intent['target_commit'], intent['source_release_id'],
                     hashlib.sha256(frozen).hexdigest()))


def require_local_lease(intent, held):
    owner, owner_raw = _state_snapshot(P / 'vm-lifecycle.json')
    need(held['owner_sha256'] == hashlib.sha256(owner_raw).hexdigest()
         and re.fullmatch('[a-f0-9]{64}', owner['vm_identity']) and owner['source_commit'] == intent['target_commit']
         and owner['release_id'] == intent['source_release_id'] and re.fullmatch('[a-f0-9]{32}', owner['lease_token'])
         and owner['lease_status'] == 'active' and owner['vm_cleanup_status'] == 'pending'
         and owner['vm_power_status'] == 'running' and owner['vm_boot_id'] == held['vm_boot_id']
         and owner['pid'] == held['pid'] and owner['process_token'] == held['process_token'],
         'local_lease_changed')
    return owner, owner_raw


def require_active_owner(intent, held):
    settings = load_settings()
    need(settings is not None, 'shared_vm_settings_missing')
    lease, lease_raw = require_local_lease(intent, held)
    owner, owner_raw = _state_snapshot(_shared_dir(settings) / 'owner.json')
    need(
        owner == lease and owner_raw == lease_raw and owner['vm_identity'] == settings.identity,
        'active_shared_owner_changed')


def capture_sha(intent, proof):
    proposed, finished, receipt = (read(name) for name in (
        'capture-intent.json', 'capture-completed.json', 'capture-receipt.json'))
    stage = DRIVER['read']('capture-stage.json')
    expected = {'drill_id': intent['drill_id'], 'target_commit': intent['target_commit'],
                'release_id': intent['source_release_id'], 'intent_sha256': proof['run_binding'].split()[-1],
                'vm_boot_id': proof['boot_id']}
    value = receipt['artifact_sha256']
    need(all(row.get(k) == v for row in (proposed, stage, finished) for k, v in expected.items())
         and proposed['remote_dir'] == stage['remote_dir'] == finished['capture_remote_dir']
         and stage['capture_bound'] is True and stage['capture_intent_sha256'] == DRIVER['sha']('capture-intent.json')
         and finished['capture_stage_sha256'] == DRIVER['sha']('capture-stage.json')
         and proposed['marker_sha256'] == stage['marker_sha256'] == hashlib.sha256(
             (proof['run_binding'] + ' ' + proof['boot_id'] + ' ' + proposed['remote_dir'] + '\n').encode()).hexdigest()
         and re.fullmatch(r'/opt/sub2api/releases/full-dr-capture\.[A-Za-z0-9]{8}', proposed['remote_dir'])
         and receipt['release_id'] == intent['source_release_id']
         and receipt['pre_switch_image_id'] == receipt['captured_image_id'] == intent['production_current_image_id']
         and re.fullmatch(r'[0-9a-f]{64}', value) and finished['artifact_sha256'] == value,
         'capture_run_or_boot_differs')
    return value


def helper_prefix(intent):
    return 'review-stage.' + intent['drill_id'].removeprefix('full-dr-').replace('-', '')


def helper_binding(intent, proof, stage):
    need(re.fullmatch(re.escape(VM_INPUT + '/' + helper_prefix(intent)) + r'[A-Za-z0-9]{8}', stage),
         'helper_stage_outside_current_drill')
    return proof['run_binding'] + ' ' + proof['boot_id'] + ' ' + capture_sha(intent, proof) + ' ' + stage + '\n'


def helper_stage(receipt, intent, proof):
    stage = receipt['remote']
    binding = helper_binding(intent, proof, stage)
    need(receipt == DRIVER['read']('helper-stage-intent.json') and receipt['binding_sha256'] == hashlib.sha256(binding.encode()).hexdigest()
         and receipt['capture_sha256'] == capture_sha(intent, proof)
         and receipt['vm_boot_id'] == proof['boot_id']
         and receipt['drill_id'] == intent['drill_id'] and receipt['target_commit'] == intent['target_commit']
         and receipt['source_release_id'] == intent['source_release_id']
         and receipt['intent_sha256'] == proof['run_binding'].split()[-1], 'helper_stage_receipt_differs')
    return stage


def helper_stage_check(intent, proof, stage):
    q = shlex.quote
    binding = helper_binding(intent, proof, stage).rstrip('\n')
    marker = q(stage + '/.run-binding')
    return f"""test "$(realpath -e -- {q(VM_INPUT)})" = {q(VM_INPUT)}
test "$(stat -c '%u:%g:%a' -- {q(VM_INPUT)})" = 0:0:700
test "$(realpath -e -- {q(stage)})" = {q(stage)}
test "$(stat -c '%u:%g:%a' -- {q(stage)})" = 0:0:700
test -f {marker}
test ! -L {marker}
test "$(stat -c '%u:%g:%a:%h' -- {marker})" = 0:0:400:1
printf '%s\\n' {q(binding)} | cmp -s - {marker}
"""


def upload_review_file(runner, intent, proof, stage, name, raw):
    need(name in ('helper.tar', 'review-objects.pack', 'classification.json', 'recovery-review-scope.json',
                  'offline-request.json', 'guest-manifest.json', 'drill-config.json',
                  'review-offline-approval.json', 'review-offline-findings.json',
                  'review-post-approval.json', 'review-post-v3-findings.json'), 'unknown_review_file')
    q = shlex.quote
    dest = q(stage + '/' + name)
    expected = hashlib.sha256(raw).hexdigest()
    script = ('set -Eeuo pipefail\nset -o noclobber\numask 077\n' + remote_holder_shell(proof) + helper_stage_check(intent, proof, stage)
              + f"""test ! -e {dest}
test ! -L {dest}
cat > {dest}
test "$(stat -c '%u:%g:%a:%h:%s' -- {dest})" = 0:0:600:1:{len(raw)}
test "$(sha256sum < {dest} | cut -d' ' -f1)" = {expected}
chmod 400 -- {dest}
printf 'review_file_verified=true\\n'
""")
    need(require_holder(intent, runner) == proof, 'holder_changed_before_upload')
    values = runner.run_with_input('local_vm', script, {'review_file_verified'}, raw, timeout=180).values
    need(values == {'review_file_verified': 'true'} and require_holder(
        intent, runner) == proof, 'review_file_upload_unverified')


CHECK_REMOTE = r"""
import json,os,re,stat
from pathlib import Path

def check(ok):
    if not ok:
        raise RuntimeError('live_vm_holder_unproven')

def verify_holder(proof):
    check(os.geteuid()==0 and Path('/proc/sys/kernel/random/boot_id').read_text().strip()==proof['boot_id'])
    pid=proof['pid']
    check(type(pid) is int and pid>1)
    proc=Path('/proc')/str(pid)
    start=lambda: (proc/'stat').read_text().rsplit(')',1)[1].split()[19]
    check(start()==proof['starttime'])
    check((proc/'cmdline').read_bytes().split(b'\0')[-2]==proof['run_binding'].encode('ascii'))
    paths={'9':'/opt/sub2api-deploy/release-gates/release.lock','8':'/usr/local/libexec/.sub2api-release-unit.lock'}
    for fd, path in paths.items():
        lock=proof['locks'][fd]
        file=Path(path)
        info=file.lstat()
        opened=(proc/'fd'/fd).stat()
        identity=(info.st_dev,info.st_ino)
        check(file.resolve()==file and stat.S_ISREG(info.st_mode) and info.st_uid==info.st_gid==0 and info.st_nlink==1)
        check(stat.S_IMODE(info.st_mode) in ((0o600,0o644) if fd=='9' else (0o600,)))
        check(identity==(opened.st_dev,opened.st_ino)==(lock['device'],lock['inode']))
        mode='WRITE' if fd=='9' else 'READ'
        rows=[line for line in (proc/'fdinfo'/fd).read_text().splitlines() if line.startswith('lock:')]
        check(len(rows)==1 and re.fullmatch(r'lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+'+mode+r'\s+'+str(pid)+r'\s+\S+\s+0\s+EOF',rows[0]))
    check(start()==proof['starttime'] and Path('/proc/sys/kernel/random/boot_id').read_text().strip()==proof['boot_id'])
"""


def remote_holder_shell(proof):
    return "python3 -X utf8 -I -S -B - <<'CHECK_LIVE_HOLDER'\n" + CHECK_REMOTE + \
        "\nverify_holder(" + repr(proof) + ")\nCHECK_LIVE_HOLDER\n"


def local_holder(intent):
    REVIEW_DRIVER(intent)
    binding = run_binding(intent)
    held = DRIVER['holder_status']()
    pins = DRIVER['parse'](read_replaceable_bytes(P / 'phase-sources.json', max_bytes=8192))
    pid, token = held['pid'], held['process_token']
    boot = held['vm_boot_id']
    proof = {**held['remote'], 'run_binding': held['run_binding']}
    need(held['schema'] == 1 and held['status'] == 'held' and all(
        held[k] == intent[k] for k in ('drill_id', 'target_commit', 'source_release_id'))
        and proof['run_binding'] == binding, 'holder_intent_differs')
    need(all(held[k] is True for k in ('global_release_lock', 'canonical_vm_guard', 'remote_vm_gate_lock', 'remote_unit_lock'))
         and held['remote_vm_gate_mode'] == 'WRITE' and held['remote_unit_mode'] == 'READ', 'holder_modes_differ')
    need(type(held['heartbeat_at']) is int and 0 <= int(time.time()) - held['heartbeat_at'] <= 15
         and type(pid) is int and pid > 0 and isinstance(token, str) and bool(token)
         and process_identity(pid) == token, 'holder_heartbeat_or_process_unproven')
    need(held['holder_sha256'] == pins['files']['hold-locks.py'] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
         'holder_source_differs')
    need(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', boot)
         and proof['boot_id'] == boot and held['review_sha256'] == REVIEW_DRIVER(intent),
         'holder_boot_unproven')
    require_local_lease(intent, held)
    need(type(proof['pid']) is int and proof['pid'] > 1 and re.fullmatch(r'[1-9][0-9]*', proof['starttime'])
         and set(proof['locks']) == {'8', '9'}, 'holder_remote_process_unproven')
    for fd, mode in (('9', 'WRITE'), ('8', 'READ')):
        record = proof['locks'][fd]
        need(set(record) == {'mode', 'device', 'inode', 'fd'} and record['fd'] == int(fd) and record['mode'] == mode
             and type(record['device']) is int and record['device'] >= 0 and type(record['inode']) is int
             and record['inode'] > 0, 'holder_remote_lock_unproven')
    return held, proof


def require_holder(intent, runner=None):
    held, proof = local_holder(intent)
    require_active_owner(intent, held)
    if runner is not None:
        script = CHECK_REMOTE + '\nverify_holder(' + repr(proof) + ')\nprint("holder_verified=true")\n'
        result = runner.run_with_input(
            'local_vm',
            'python3 -X utf8 -I -S -B -',
            {'holder_verified'},
            script.encode(),
            timeout=30)
        need(result.values == {'holder_verified': 'true'}, 'holder_remote_probe_failed')
        latest = require_holder(intent)
        need(latest == proof, 'holder_remote_identity_changed')
    return proof


def publish(row): atomic_write(P / 'locks-status.json', canonical_json(row) + b'\n')


def publish_release_fact(row):
    DRIVER['save']('locks-release-fact.json', canonical_json(row) + b'\n')


def release_identity(intent, record, action):
    binding = run_binding(intent)
    need(action in DRIVER['CONTROL'] and record['requested'] == action and control(intent, binding) == action,
         'release_control_changed')
    need(all(record[k] == intent[k] for k in ('drill_id', 'target_commit', 'source_release_id'))
         and record['run_binding'] == binding and record['holder_sha256'] == DRIVER['sha']('hold-locks.py')
         and record['review_sha256'] == REVIEW_DRIVER(intent) and record['remote']['boot_id'] == record['vm_boot_id']
         and record['owner_sha256'] == DRIVER['sha']('locks-active-lease.json'), 'release_holder_changed')
    return {**{k: record[k] for k in ('drill_id', 'target_commit', 'source_release_id', 'requested', 'holder_sha256',
                                      'owner_sha256', 'remote', 'pid', 'process_token', 'vm_boot_id', 'review_sha256', 'started_at')},
            'binding': binding, 'drill_intent_sha256': DRIVER['sha']('drill-intent.json'),
            'control_sha256': DRIVER['sha']('locks-' + action + '.json')}


def verify_released_owner(intent, status, settings, lifecycle, local_raw, shared, shared_raw):
    active, active_raw = _state_snapshot(P / 'locks-active-lease.json')
    need(active_raw == canonical_json(active) + b'\n' and hashlib.sha256(active_raw).hexdigest() == status['owner_sha256']
         and active['vm_identity'] == settings.identity and re.fullmatch('[a-f0-9]{64}', active['vm_identity'])
         and active['release_id'] == intent['source_release_id'] and active['source_commit'] == intent['target_commit']
         and active['vm_boot_id'] == status['remote']['boot_id'] == status['vm_boot_id']
         and type(active['pid']) is int and active['pid'] == status['pid'] > 0
         and active['process_token'] == status['process_token'] and active['process_token']
         and re.fullmatch('[a-f0-9]{32}', active['lease_token']) and active['lease_status'] == 'active'
         and active['vm_cleanup_status'] == 'pending' and active['vm_power_status'] == 'running'
         and type(active['vm_started_by_release']) is bool and active['initially_running'] is not active['vm_started_by_release']
         and type(active['initially_running']) is bool, 'unbound_active_lease')
    power = lifecycle['vm_power_status']
    started = active['vm_started_by_release']
    need(power in (('stopped',) if started else ('running', 'stopped')) and type(lifecycle['updated_at']) is int
         and active['updated_at'] <= status['remote_released_at'] <= lifecycle['updated_at'] <= int(time.time()), 'release_transition_invalid')
    expected = dict(active, lease_status='released', updated_at=lifecycle['updated_at'], vm_power_status=power,
                    vm_cleanup_status='verified' if started else 'preserved')
    need(shared == lifecycle == expected and shared_raw == local_raw ==
         canonical_json(expected) + b'\n', 'release_owner_state_differs')


def reconcile_release(intent):
    need(os.path.lexists(P / 'locks-release-intent.json'), 'release_evidence_missing')
    requested = DRIVER['read']('locks-release-intent.json')
    if not os.path.lexists(P / 'locks-release-fact.json'):
        return {'schema': 1, 'status': 'release_outcome_uncertain', 'safe_to_recover': False,
                'drill_id': intent['drill_id'], 'release_intent_sha256': DRIVER['sha']('locks-release-intent.json'),
                'remote_fact_sha256': None, 'read_only': True,
                'reason': 'remote_release_fact_missing'}
    fact = DRIVER['read']('locks-release-fact.json')
    status = DRIVER['holder_status']()
    action = requested['requested']
    identity = release_identity(intent, status, action)
    expected_request = dict(
        identity,
        schema=1,
        status='release_requested',
        requested_at=requested['requested_at'],
        read_only_after_request=True)
    expected_fact = dict(identity, schema=1, status='remote_released', remote_exit_proven=True, read_only_after_request=True,
                         remote_released_at=status['remote_released_at'], release_intent_sha256=DRIVER['sha']('locks-release-intent.json'))
    need(type(requested['requested_at']) is int and type(status['remote_released_at']) is int and
         status['started_at'] <= requested['requested_at'] <= status['remote_released_at'] <= int(time.time()) and
         status['remote_exit_proven'] is True and status['release_intent_sha256'] == expected_fact['release_intent_sha256'] and
         status['remote_fact_sha256'] == DRIVER['sha']('locks-release-fact.json') and
         DRIVER['raw']('locks-release-intent.json') == canonical_json(expected_request) + b'\n' and
         DRIVER['raw']('locks-release-fact.json') == canonical_json(expected_fact) + b'\n', 'release_evidence_differs')
    lifecycle, local_raw = _state_snapshot(P / 'vm-lifecycle.json')
    shared, shared_raw = {}, b''
    settings = load_settings()
    if settings is not None:
        shared, shared_raw = _state_snapshot(_shared_dir(settings) / 'owner.json')
    if action in ('release', 'abort') and lifecycle.get('lease_status') == shared.get('lease_status') == 'released':
        need(status['status'] in ('remote_released', 'remote_released_lease_unconfirmed',
             'released' if action == 'release' else 'failed_released'), 'release_status_differs')
        verify_released_owner(intent, status, settings, lifecycle, local_raw, shared, shared_raw)
        return {'schema': 1, 'status': 'released_verified', 'safe_to_recover': True,
                'drill_id': intent['drill_id'], 'release_intent_sha256': DRIVER['sha']('locks-release-intent.json'),
                'remote_fact_sha256': DRIVER['sha']('locks-release-fact.json'),
                'local_lifecycle_sha256': hashlib.sha256(local_raw).hexdigest(),
                'holder_status': status.get('status'), 'read_only': True}
    return {'schema': 1, 'status': 'remote_released_lease_unconfirmed', 'safe_to_recover': False,
            'drill_id': intent['drill_id'], 'release_intent_sha256': DRIVER['sha']('locks-release-intent.json'),
            'remote_fact_sha256': DRIVER['sha']('locks-release-fact.json'),
            'local_lifecycle_status': lifecycle.get('lease_status'), 'shared_owner_status': None if shared is None else shared.get('lease_status'),
            'holder_status': status.get('status'), 'read_only': True,
            'reason': 'local_and_shared_release_not_both_proven'}


SIDE_EFFECTS = ('key-generation-intent.json', 'key-public.json', 'session.json', 'recipient-public.txt', 'capture-intent.json',
                'capture-stage.json', 'capture-transaction-provenance.json', 'capture-execution.json', 'capture-completed.json',
                'source-snapshot.json', 'capture-receipt.json', 'helper-stage-intent.json',
                'source', 'helper-stage.json', 'guest-runtime-result.json', 'stage-drill-intent.json',
                'guest-stage-receipt.json', 'drill-launch-intent.json', 'drill-launch-receipt.json')
DRIVER = runpy.run_path(str(P / 'run.py'))
CAPACITY = runpy.run_path(str(P / 'capacity-policy.py'))


def capacity_components(capacity, phase, uploaded, metrics, *, preview_admission=None):
    policy = metrics.get('guest_storage_policy')
    need(policy in (None, DRIVER['GUEST_STORAGE_POLICY']), 'guest_storage_capacity_policy_unknown')
    intent = read('drill-intent.json')
    layout_name = DRIVER['ARCHIVE_LAYOUT']
    layout = DRIVER['validate_archive_layout'](read(layout_name), DRIVER['ACTIVE']['PIN'], DRIVER['TARGET'])
    need(DRIVER['sha'](layout_name) == DRIVER['episode']()['production_archive_layout_sha256']
         and (layout['device'], layout['allocation_unit'], layout['boot_sha256']) == (
             int(capacity['production_device']), int(capacity['production_block_bytes']), capacity['capacity_boot_sha256']),
         'capture_archive_layout_identity_changed')
    meter = None
    measurement = DRIVER['validate_export_measurement'](
        read(DRIVER['EXPORT_LENGTHS']), DRIVER['ACTIVE']['PIN'], DRIVER['TARGET'])
    if preview_admission is None:
        approved, binding = DRIVER['capacity_admission'](intent)
        admission = approved['growth_admission']
        need(capacity['capacity_admission_sha256'] == binding['capacity_source_sha256']
             and (int(metrics['vm_device']), int(metrics['vm_block_bytes'])) == (approved['device'], approved['vm_block']),
             'runtime_capacity_admission_changed')
    else:
        need(phase == 'before_capture', 'capacity_preview_phase_invalid')
        admission = preview_admission
    if phase == 'before_capture':
        need(CAPACITY['production_peaks_match'](capacity, measurement, layout, DRIVER['sha'](layout_name))
             and CAPACITY['workload_within_admission'](capacity, admission),
             'production_before_capture_budget_changed')
        block = int(capacity['production_block_bytes'])
        sizes = CAPACITY['transfer_sizes'](measurement, admission['plain_limit_bytes'], block)
        capacity = dict(capacity, source_stream_lengths=sizes, image_stream_lengths=sizes[1:4])
    else:
        meter = read('archive-capacity-meter.json')
        capture = read('capture-receipt.json')
        completed = read('capture-completed.json')
        execution = read('capture-execution.json')
        sizing = read('capture-capacity-preflight.json')
        need(all(CAPACITY['production_peaks_match'](row, measurement, layout, DRIVER['sha'](layout_name))
                 and row['capacity_ready'] == 'true' and CAPACITY['workload_within_admission'](row, admission)
                 and row['capacity_admission_sha256'] == binding['capacity_source_sha256'] for row in (sizing, execution))
             and CAPACITY['production_locked_capture_matches'](capture.get('capacity_recheck'), execution, admission)
             and all(capacity[key] == execution[key] for key in ('config_sizing', 'copied_config_bytes', 'native_config_bytes'))
             and completed['capacity_admission_sha256'] == binding['capacity_source_sha256']
             and DRIVER['sha']('archive-capacity-meter.json') == completed['archive_capacity_meter_sha256']
             and CAPACITY['archive_meter_matches'](meter, layout, capture, intent, execution,
                                                   DRIVER['sha'](layout_name), admission), 'capture_archive_meter_not_admitted')
    source = CAPACITY['admitted_source'](capacity, admission, initial=phase == 'before_capture')
    budget = CAPACITY['vm_budget'](
        source, phase, uploaded, scenario_guest_optimization=policy is not None,
        archive_layout=layout['limits'], archive_meter=meter,
        seed_inode_bound=int(metrics['vm_seed_inodes']) if phase in
        ('before_capture', 'before_upload', 'before_runtime') else 0,
        **{arg: int(metrics[name]) for arg, name in (
            ('clone', 'vm_seed_bytes'), ('vm_db', 'vm_pg_bytes'), ('vm_image', 'vm_image_bytes'),
            ('block', 'vm_block_bytes'))},
    )
    seed_sha = metrics['vm_seed_sha256']
    need(re.fullmatch(r'[0-9a-f]{64}', seed_sha), 'vm_seed_digest_invalid')
    return dict(budget, vm_seed_sha256=seed_sha)


VM_CAPACITY_NUMBERS = {
    'vm_free_bytes', 'vm_free_inodes', 'vm_device', 'vm_block_bytes',
    'vm_seed_bytes', 'vm_seed_inodes', 'vm_pg_bytes', 'vm_image_bytes',
}


def vm_sample_script(proof=None):
    clone_code = DRIVER['raw']('guest-clone.py')
    manifest = DRIVER['MANIFEST']
    need(DRIVER['digest'](clone_code) == manifest['files']['guest-clone.py'], 'guest_clone_driver_changed')
    seed_code = "namespace = {'__name__': '_full_dr_seed_probe'}\n" + (
        f"exec(compile({clone_code!r}, '<full-dr-guest-clone>', 'exec'), namespace)\n"
        f"source, _, _, identity = namespace['seed_runtime']({(NGINX_MIME_BYTES, NGINX_MIME_SHA256)!r})\n"
        "print('seed_source=' + str(source))\n"
        "print('vm_seed_sha256=' + identity['vm_seed_sha256'])\n"
    )
    return 'set -Eeuo pipefail\n' + ('' if proof is None else remote_holder_shell(proof)) + r'''
printf 'boot_id=%s\n' "$(cat /proc/sys/kernel/random/boot_id)"
seed_report=$(python3 -X utf8 -I -S -B - <<'FULL_DR_SEED_IDENTITY'
FULL_DR_SEED_IDENTITY_CODE
FULL_DR_SEED_IDENTITY
)
mapfile -t seed_fields <<< "$seed_report"
test "${#seed_fields[@]}" -eq 2
seed_path=${seed_fields[0]#seed_source=}
seed_sha=${seed_fields[1]#vm_seed_sha256=}
[[ $seed_path =~ ^/var/lib/sub2api-full-recovery-runtime-seeds/full-dr-[a-f0-9-]{36}/rootfs$ ]]
[[ $seed_sha =~ ^[a-f0-9]{64}$ ]]
stage=/opt/sub2api-full-recovery-input
if test ! -e "$stage" && test ! -L "$stage"; then stage=/opt; fi
docker_root=$(docker --context default info --format '{{.DockerRootDir}}')
test "$docker_root" = /var/lib/docker
paths=(/opt "$stage" /var/lib/sub2api-full-recovery-drills /var/lib/docker /var/lib/containerd "$seed_path")
for dir in "${paths[@]}"; do test -d "$dir"; test "$(realpath -e "$dir")" = "$dir"; done
devices=$(stat -c '%d' -- "${paths[@]}" | sort -u | wc -l)
test "$devices" -eq 1
device=$(stat -c '%d' -- "$stage")
block=$(stat -f -c '%S' -- "$stage")
read -r seed_size seed_inodes < <(python3 -X utf8 -I -S -B - "$seed_path" "$device" "$block" <<'FULL_DR_SEED_ALLOCATION'
import sys
FULL_DR_SEED_CODE
allocated, bound, inodes = seed_allocation(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))
print(bound, inodes)
FULL_DR_SEED_ALLOCATION
)
pg=$(docker --context default exec sub2api-postgres sh -c 'exec psql -U "${POSTGRES_USER:-sub2api}" -d sub2api_dev -X -A -t -v ON_ERROR_STOP=1 -c "SELECT pg_database_size(current_database())"')
app=$(docker --context default inspect -f '{{.Image}}' sub2api-dev)
[[ $app =~ ^sha256:[a-f0-9]{64}$ ]]
image=$(docker --context default image inspect -f '{{.Size}}' "$app")
free=$(df -PB1 -- "$stage" | awk 'NR==2 && $4 ~ /^[0-9]+$/ {print $4}')
free_inodes=$(stat -f -c '%d' -- "$stage")
for number in "$seed_size" "$seed_inodes" "$pg" "$image" "$free" "$free_inodes" "$device" "$block"; do
    [[ $number =~ ^[1-9][0-9]{0,17}$ ]]
done
printf 'vm_free_bytes=%s\nvm_free_inodes=%s\nvm_device=%s\nvm_block_bytes=%s\nvm_seed_bytes=%s\nvm_seed_inodes=%s\nvm_pg_bytes=%s\nvm_image_bytes=%s\nvm_seed_sha256=%s\n' "$free" "$free_inodes" "$device" "$block" "$seed_size" "$seed_inodes" "$pg" "$image" "$seed_sha"
'''.replace('FULL_DR_SEED_CODE', CAPACITY['SEED_ALLOCATION_SOURCE']).replace('FULL_DR_SEED_IDENTITY_CODE', seed_code)


def read_vm_capacity_sample(ssh, proof=None):
    fields = VM_CAPACITY_NUMBERS | {'boot_id', 'vm_seed_sha256'}
    value = ssh.run_with_input('local_vm', 'bash -s', fields, vm_sample_script(proof).encode(), timeout=180).values
    need(set(value) == fields, 'incomplete_vm_capacity_sample')
    need(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value['boot_id'])
         and (proof is None or proof['boot_id'] == value['boot_id']), 'capacity_boot_differs')
    need(re.fullmatch(r'[0-9a-f]{64}', value['vm_seed_sha256'])
         and all(re.fullmatch(r'[1-9][0-9]{0,17}', value[key]) for key in VM_CAPACITY_NUMBERS),
         'vm_capacity_sample_fields')
    return {**{key: int(value[key]) for key in VM_CAPACITY_NUMBERS},
            'boot_id': value['boot_id'], 'vm_seed_sha256': value['vm_seed_sha256']}


def vm_capacity(ssh, intent, proof, capacity, phase, uploaded=0):
    from release.profiles import get_profile
    need(get_profile(intent['profile'])['minimum_free_after_bytes'] == CAPACITY['VM_POST_PEAK_BYTES'],
         'native_vm_reserve_policy_changed')
    preflight = proof is None
    need(not preflight or phase == 'before_capture', 'preflight_phase_invalid')
    if phase == 'before_capture':
        DRIVER['validate_export_measurement'](read(DRIVER['EXPORT_LENGTHS']), DRIVER['ACTIVE']['PIN'],
                                              intent['target_commit'], max_age_seconds=7200)
        DRIVER['validate_archive_layout'](read(DRIVER['ARCHIVE_LAYOUT']), DRIVER['ACTIVE']['PIN'],
                                          intent['target_commit'], max_age_seconds=7200)
    if not preflight:
        need(require_holder(intent, ssh) == proof, 'capacity_holder_changed')
    value = read_vm_capacity_sample(ssh, proof)
    free = int(value['vm_free_bytes'])
    policy = DRIVER['guest_storage_policy'](intent)
    approved, binding = DRIVER['capacity_admission'](intent, fresh=phase == 'before_capture')
    admission = approved['growth_admission']
    need((value['boot_id'], value['vm_device'], value['vm_block_bytes']) ==
         (approved['vm_boot'], approved['device'], approved['vm_block']), 'vm_capacity_approval_device_changed')
    need(value['vm_seed_sha256'] == approved['vm_conservative']['vm_seed_sha256'], 'approved_vm_seed_changed')
    breakdown = capacity_components(capacity, phase, uploaded, dict(value, guest_storage_policy=policy))
    required = breakdown['vm_required_bytes']
    local_fs = CAPACITY['local_storage'](P)
    need(all(local_fs[key] == approved['local_filesystem'][key] for key in ('device', 'allocation_unit', 'directory_inode', 'resident_files')),
         'controller_capacity_approval_device_changed')
    local = local_fs['available_bytes']
    local_need = CAPACITY['PRODUCTION_FIXED_BYTES']
    if phase == 'before_capture':
        local_need = CAPACITY['controller_capture_need'](read(DRIVER['EXPORT_LENGTHS']), admission,
                                                         int(capacity['production_block_bytes']), local_fs['allocation_unit'])
    production_ready = capacity['capacity_ready'] == 'true' and int(
        capacity['source_archive_budget_bytes']) <= 8589934592
    local_ready = local >= local_need and (local_fs['free_inodes'] is None or local_fs['free_inodes'] >= 16)
    ceiling = approved['vm_compact_requires_independent_approval'] if policy else approved['vm_conservative']
    vm_ready = (free >= required and int(value['vm_free_inodes']) >= breakdown['vm_required_inodes']
                and required <= ceiling['vm_required_bytes'] and breakdown['vm_required_inodes'] <= ceiling['vm_required_inodes'])
    local_ready = local_ready and local_need <= approved['local_required_bytes']
    ready = production_ready and vm_ready and local_ready
    receipt = {'phase': 'preflight' if preflight else phase, 'drill_id': intent['drill_id'], 'vm_boot_id': value['boot_id'], 'observed_at': int(time.time()),
               'vm_free_bytes': free, 'vm_required_bytes': required, 'local_free_bytes': local, 'local_required_bytes': local_need,
               'local_filesystem': local_fs,
               'vm_metrics': {**{key: value[key] for key in VM_CAPACITY_NUMBERS | {'vm_seed_sha256'}},
                              'guest_storage_policy': policy}, 'vm_breakdown': breakdown,
               'production_ready': production_ready, 'local_ready': local_ready, 'vm_ready': vm_ready,
               'budget_sha256': DRIVER['digest'](DRIVER['canonical'](capacity)),
               'archive_layout_sha256': DRIVER['sha'](DRIVER['ARCHIVE_LAYOUT']),
               'capacity_admission_sha256': binding['capacity_source_sha256'],
               'archive_meter_sha256': DRIVER['sha']('archive-capacity-meter.json') if phase != 'before_capture' else None,
               'intent_sha256': DRIVER['sha']('drill-intent.json'), 'ready': ready}
    if not preflight:
        DRIVER['save']('capacity-' + phase + '.json', receipt)
    print(json.dumps(receipt, sort_keys=True), flush=True)
    need(production_ready, 'production_capacity_below_floor')
    need(ready, 'insufficient_vm_or_local_capacity')
    if not preflight:
        need(require_holder(intent, ssh) == proof, 'capacity_holder_changed')
    return receipt


def control(intent, binding):
    pending = [x for x in DRIVER['CONTROL'] if os.path.lexists(P / f'locks-{x}.json')]
    if not pending:
        return None
    need(len(pending) == 1, 'ambiguous_terminal_request')
    action = pending[0]
    request = DRIVER['read'](f'locks-{action}.json')
    need(request['intent_sha256'] == DRIVER['sha']('drill-intent.json')
         and request['binding'] == binding, 'control_binding_differs')
    if action == 'retain':
        need(request['reason'] == DRIVER['retention_reason'](intent), 'retention_reason_changed')
        return action
    next_name, failure = DRIVER['phase_state'](intent)
    if action == 'abort':
        need(next_name == 'capture' and request['failure_sha256'] == (DRIVER['sha']('phase-capture-exit.json') if failure else None)
             and not any(os.path.lexists(P / name) for name in SIDE_EFFECTS), 'pre_capture_abort_not_proven')
    else:
        need(next_name == 'release' and failure is None and request['verification_sha256'] == DRIVER['sha']('signed-verification.json'),
             'verified_release_not_proven')
    return action


def idle_probe(runner, intent, action):
    need(action in ('abort', 'retain'), 'invalid_idle_probe')
    code = 'DATA=' + repr({'drill_id': intent['drill_id'], 'retain': action == 'retain'}) + '\n' + ABORT_REMOTE
    result = runner.run_with_input(
        'local_vm',
        'python3 -X utf8 -I -S -B -',
        {'abort_idle'},
        code.encode(),
        timeout=60)
    need(result.values == {'abort_idle': 'true'}, 'abort_idle_unproven')


def verify_finish(intent):
    result = read('signed-verification.json')
    need(result['status'] == 'verified' and result['drill_id'] == intent['drill_id'] and result['target_commit'] == intent['target_commit'] and
         result['file_sha256'] == DRIVER['sha']('full-recovery-evidence.json'), 'fresh_signed_verification_required')
    evidence = load_signed_evidence(P / 'full-recovery-evidence.json')
    verified = verify_full_recovery_evidence(evidence, workspace=ROOT, report=read('classification.json'))
    payload = evidence['payload']
    need(verified.drill_id == intent['drill_id'] and verified.target_commit == intent['target_commit'] and
         result['evidence_sha256'] == verified.evidence_sha256 and payload['recovery_helper_bundle_sha256'] == intent['bundle_sha256'] and
         payload['source']['release_id'] == intent['source_release_id'] and payload['source']['pre_image_id'] == intent['production_current_image_id'] and
         payload['source']['artifact_sha256'] == read('capture-completed.json')['artifact_sha256'] and
         payload['review']['findings_sha256'] == DRIVER['sha']('review-post-v3-findings.json'), 'trusted_full_evidence_required')


def remaining(deadline):
    left = deadline - time.perf_counter()
    if left <= 0:
        raise TimeoutError('holder_channel_deadline')
    return left


def read_frame(channel, deadline):
    # Paramiko readline() can spend a fresh timeout on every partial read.
    data = bytearray()
    while b'\n' not in data:
        channel.settimeout(remaining(deadline))
        chunk = channel.recv(4097 - len(data))
        remaining(deadline)
        need(chunk and len(data) + len(chunk) <= 4096, 'remote_holder_eof_or_oversize')
        data.extend(chunk)
    need(data.count(b'\n') == 1 and data.endswith(b'\n'), 'remote_holder_framing')
    return DRIVER['parse'](bytes(data))


def released(channel, deadline):
    need(read_frame(channel, deadline) == {'status': 'released'}, 'remote_exit_unproven')
    # recv_exit_status() itself ignores channel.settimeout().
    while not channel.exit_status_ready():
        time.sleep(min(0.05, remaining(deadline)))
    remaining(deadline)
    need(channel.recv_exit_status() == 0, 'remote_exit_unproven')
    for read in (channel.recv, channel.recv_stderr):
        channel.settimeout(remaining(deadline))
        need(read(1) == b'', 'remote_exit_unproven')
        remaining(deadline)
    # Paramiko also closes both buffers on transport loss, without a peer EOF.
    need(channel.eof_received is True, 'remote_exit_unproven')


def maintain(lease, runner, intent, binding, review):
    client = runner.connect('local_vm')
    record = None
    try:
        transport = client.get_transport()
        need(transport is not None and transport.is_active(), 'remote_holder_transport_unavailable')
        transport.set_keepalive(5)
        stdin, stdout, stderr = client.exec_command(
            '/usr/bin/python3 -X utf8 -I -S -B -c ' + shlex.quote(REMOTE) + ' ' + shlex.quote(binding), get_pty=False, timeout=15)
        channel = stdout.channel

        def live():
            return transport.is_active() and not channel.exit_status_ready() and not channel.closed and not channel.eof_received

        def probe(closing=False, timeout=30):
            need(live(), 'remote_holder_exited')
            nonce = secrets.token_hex(16)
            channel.settimeout(15)
            start = time.perf_counter()
            sent_at = int(time.time())
            stdin.write(('probe-closing:' if closing else 'probe:') + nonce + '\n')
            stdin.flush()
            reply = read_frame(channel, start + timeout)
            need(reply['status'] == 'held' and reply['nonce'] == nonce and live(), 'remote_holder_probe_failed')
            observed = reply['observation']
            need(observed['boot_id'] == lease.state['vm_boot_id'] and observed['locks']['9']['mode'] == 'WRITE'
                 and observed['locks']['8']['mode'] == 'READ', 'remote_holder_mode_or_boot_differs')
            return observed, start, sent_at
        first = read_frame(channel, time.perf_counter() + 15)
        need(first['status'] == 'held' and first['observation'] == probe(timeout=15)[0], 'remote_locks_not_held')
        remote = first['observation']
        record = {'schema': 1, 'status': 'held', 'drill_id': intent['drill_id'], 'target_commit': intent['target_commit'],
                  'source_release_id': intent['source_release_id'], 'run_binding': binding, 'review_sha256': review,
                  'pid': os.getpid(), 'process_token': lease.state['process_token'], 'holder_sha256': DRIVER['sha']('hold-locks.py'),
                  'owner_sha256': DRIVER['sha']('vm-lifecycle.json'), 'global_release_lock': True, 'canonical_vm_guard': True,
                  'remote_vm_gate_lock': True, 'remote_unit_lock': True, 'remote_vm_gate_mode': 'WRITE', 'remote_unit_mode': 'READ',
                  'remote': remote, 'vm_boot_id': remote['boot_id'], 'started_at': int(time.time())}

        def verify(closing=False):
            for _ in range(2):
                observed, start, sent_at = probe(closing)
                need(observed == remote and run_binding(intent) ==
                     binding and REVIEW_DRIVER(intent) == review, 'holder_drift')
                require_active_owner(intent, record)
                need(live(), 'remote_holder_exited')
                elapsed = time.perf_counter() - start
                age = int(time.time()) - sent_at
                need(elapsed >= 0 and age >= 0, 'holder_clock_reversed')
                if elapsed <= 15 and age <= 15:
                    return sent_at
                # A late but fully validated reply only drains the current nonce.
                # Require one distinct, fresh challenge on this same channel.
            raise TimeoutError('holder_probe_stale')

        def heartbeat():
            sent_at = verify()
            need(live(), 'remote_holder_exited')
            record.update(heartbeat_at=sent_at)
            publish(record)
        heartbeat()
        print(json.dumps({'status': 'held', 'drill_id': intent['drill_id']}), flush=True)
        while True:
            heartbeat()
            action = control(intent, binding)
            if not action:
                time.sleep(2)
                continue
            record.update(status='closing', requested=action)
            publish(record)
            verify(closing=True)
            if action in ('abort', 'release'):
                from release.doctor import ReleaseDoctor
                from release.production_snapshot import decode_snapshot, snapshot_sha256
                snapshot = ReleaseDoctor(
                    intent['profile'],
                    intent['target_commit'],
                    runner=runner).check_racknerd(
                    require_ingress_policy=False)
                need(snapshot['production_current_commit_sha'] == intent['base_commit'] and
                     snapshot_sha256(decode_snapshot(snapshot['production_snapshot_b64'])) == intent['production_snapshot_sha256'] and
                     snapshot['production_current_image_id'] == intent['production_current_image_id'], 'baseline_changed')
            if action in ('abort', 'retain'):
                for _ in range(2):
                    verify(closing=True)
                    idle_probe(runner, intent, action)
            if action == 'release':
                verify_finish(intent)
                DRIVER['ACTIVE']['validate_evidence'](
                    read, read('guest-manifest.json'), read('offline-request.json'))
            if action in ('abort', 'release'):
                DRIVER['ACTIVE']['confirm'](runner)
            need(control(intent, binding) == action, 'terminal_request_changed')
            verify()
            _, owner_raw = require_local_lease(intent, record)
            DRIVER['save']('locks-active-lease.json', owner_raw)
            identity = release_identity(intent, record, action)
            release_intent = {**identity, 'schema': 1, 'status': 'release_requested', 'requested_at': int(time.time()),
                              'read_only_after_request': True}
            need(live(), 'remote_holder_exited')
            DRIVER['save']('locks-release-intent.json', canonical_json(release_intent) + b'\n')
            record.update(release_intent_sha256=DRIVER['sha']('locks-release-intent.json'))
            publish(record)
            channel.settimeout(15)
            deadline = time.perf_counter() + 15
            need(live(), 'remote_holder_exited')
            stdin.write('release-independent-maintenance\n')
            stdin.flush()
            stdin.channel.shutdown_write()
            released(channel, deadline)
            remote_fact = {**identity, 'schema': 1, 'status': 'remote_released', 'release_intent_sha256': record['release_intent_sha256'],
                           'remote_exit_proven': True, 'remote_released_at': int(time.time()), 'read_only_after_request': True}
            record.update(status='remote_exit_observed', remote_exit_proven=True,
                          remote_released_at=remote_fact['remote_released_at'])
            publish(record)
            publish_release_fact(remote_fact)
            record.update(status='remote_released', remote_fact_sha256=DRIVER['sha']('locks-release-fact.json'))
            publish(record)
            if action != 'retain':
                try:
                    require_active_owner(intent, record)
                    lease.complete()
                    need(lease.completed and lease.state['lease_status'] == 'released' and
                         reconcile_release(intent)['safe_to_recover'] is True, 'lease_exit_unproven')
                except BaseException as error:
                    reconciliation = {'schema': 1, 'status': 'remote_released_lease_unconfirmed',
                                      'drill_id': intent['drill_id'], 'target_commit': intent['target_commit'],
                                      'source_release_id': intent['source_release_id'], 'requested': action,
                                      'release_intent_sha256': record['release_intent_sha256'],
                                      'remote_fact_sha256': DRIVER['sha']('locks-release-fact.json'),
                                      'lease_complete_attempted': True, 'error_type': type(error).__name__,
                                      'error': str(error)[:256], 'recorded_at': int(time.time()),
                                      'read_only_reconciliation_required': True}
                    atomic_write(P / 'locks-release-reconciliation.json', canonical_json(reconciliation) + b'\n')
                    record.update(status=reconciliation['status'], lease_complete_attempted=True,
                                  reconciliation_sha256=DRIVER['sha']('locks-release-reconciliation.json'),
                                  failure_type=type(error).__name__, failed_at=int(time.time()))
                    publish(record)
                    raise
            return record
    except BaseException as error:
        if record is not None:
            if record.get('remote_exit_proven') and os.path.lexists(P / 'locks-release-fact.json'):
                record.update(status='remote_released_lease_unconfirmed',
                              failure_type=type(error).__name__, failed_at=int(time.time()),
                              read_only_reconciliation_required=True)
            elif record.get('release_intent_sha256'):
                record.update(status='release_outcome_uncertain', failure_type=type(error).__name__,
                              failed_at=int(time.time()), read_only_reconciliation_required=True)
            else:
                record.update(status='failed_held', failure_type=type(error).__name__, failed_at=int(time.time()))
            publish(record)
        raise
    finally:
        client.close()


def publish_local_lock_identity(global_lock, lease, vm_lock_path, vm_expected, intent):
    need(global_lock.descriptor is not None and lease.lock is not None and lease.shared is not None
         and lease.shared / 'lease.lock' == vm_lock_path, 'local_lock_handles_missing')
    local_global = RunLock._identity(os.fstat(global_lock.descriptor))
    global_lock._verify_existing(local_global)
    local_vm = RunLock._identity(vm_lock_path.lstat())
    need(local_vm == vm_expected, 'shared_vm_lock_identity_changed')
    need(lease.state['pid'] == os.getpid() and lease.state['lease_status'] == 'active',
         'local_holder_process_changed')
    DRIVER['save']('locks-local-identity.json', {
        'schema': 1, 'drill_id': intent['drill_id'], 'intent_sha256': DRIVER['sha']('drill-intent.json'),
        'pid': lease.state['pid'], 'process_token': lease.state['process_token'],
        'locks': {'local_global': list(local_global), 'local_vm': list(local_vm)},
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args()
    need(sys.flags.isolated == sys.flags.no_site == sys.flags.utf8_mode == sys.flags.dont_write_bytecode == 1 and not sys.flags.optimize,
         'use_python_X_utf8_I_S_B')
    need(
        not any(
            os.environ.get(k) for k in (
                'SUB2API_EVENT_LOG',
                'SUB2API_RELEASE_ID',
                'SUB2API_DEPLOYMENT_MODE')),
        'old_context_forbidden')
    if not args.execute:
        print(json.dumps({'status': 'offline_plan_only', 'remote_gate_mode': 'WRITE',
              'remote_unit_mode': 'READ', 'remote_executed': False}))
        return
    intent = DRIVER['read']('drill-intent.json')
    DRIVER['clean'](intent['target_commit'])
    binding = run_binding(intent)
    review = REVIEW_DRIVER(intent)
    runner = SSHRunner(require_environment=True)
    token = process_identity(os.getpid())
    need(token, 'local_process_identity_missing')
    # No VM boot, lock, lease, key or staging until all three live budgets pass.
    preflight = subprocess.run([sys.executable, *DRIVER['FLAGS'], str(P / 'capture-current-source.py'), '--preflight'],
                               cwd=ROOT, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    need(preflight.returncode == 0, 'preflight_blocked_before_owner')
    DRIVER['clean'](intent['target_commit'])
    need(run_binding(intent) == binding and REVIEW_DRIVER(intent) == review, 'preflight_binding_changed')

    def check_empty():
        need(not any(os.path.lexists(P / name) for name in ('locks-status.json', 'vm-lifecycle.json', *SIDE_EFFECTS,
                                                            'locks-abort.json', 'locks-release.json', 'locks-retain.json', 'locks-release-intent.json',
                                                            'locks-active-lease.json', 'locks-release-fact.json', 'locks-release-reconciliation.json',
                                                            'locks-local-identity.json')), 'existing_holder_requires_inspection')

    def publish_terminal():
        nonlocal status
        status = {
            'retain': 'failed_retained',
            'abort': 'failed_released',
            'release': 'released'}[
            record['requested']]
        need(
            lease.state['lease_status'] == (
                'retained' if status == 'failed_retained' else 'released'),
            'lease_status_unproven')
        record.update(status=status, completed_at=int(time.time()), vm_power_status=lease.state['vm_power_status'],
                      vm_cleanup_status=lease.state['vm_cleanup_status'])
        publish(record)
    status = None
    with RunLock(RUN_ROOT / '.release.lock', require_existing=True) as global_lock:
        check_empty()
        lease = VMLease(
            P,
            intent['source_release_id'],
            ssh=runner,
            process_token=token,
            commit=intent['target_commit'])
        need(lease.enabled and lease.settings.shared_dir is not None, 'canonical_shared_domain_required')
        shared = _shared_dir(lease.settings)
        vm_lock_path = shared / 'lease.lock'
        vm_expected = RunLock._identity(vm_lock_path.lstat())
        owner, _ = _state_snapshot(shared / 'owner.json')
        need(
            owner.get('lease_status') == 'released' and owner['vm_identity'] == lease.settings.identity,
            'previous_owner_not_released')
        with lease:
            lease.ensure_ready()
            publish_local_lock_identity(global_lock, lease, vm_lock_path, vm_expected, intent)
            record = maintain(lease, runner, intent, binding, review)
        publish_terminal()
    print(json.dumps({'status': status,
                      'drill_id': intent['drill_id'],
                      'vm_cleanup_status': lease.state['vm_cleanup_status']}),
          flush=True)
    if status != 'released':
        raise SystemExit(2)


if __name__ == '__main__':
    main()

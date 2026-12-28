"""Authorize and launch this prepared drill once; requires explicit --execute."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release.atomic import read_replaceable_bytes
from release.full_recovery_authorization import validate_offline_approval
from release.ssh import SSHRunner
from release.full_recovery_drill import cfg
from release.full_recovery_guest import validate_manifest

LOCK_API = runpy.run_path(str(HERE / 'hold-locks.py'))
require_holder = LOCK_API['require_holder']


def read(name): return json.loads(read_replaceable_bytes(HERE / name, max_bytes=4 * 1024 * 1024))
def sha(raw): return hashlib.sha256(raw).hexdigest()


def write(name, value):
    with (HERE / name).open('xb') as stream:
        stream.write(LOCK_API['DRIVER']['canonical'](value))
        stream.flush()
        os.fsync(stream.fileno())


def allowed_timeout(request, now):
    review = runpy.run_path(str(HERE / 'independent-review-offline.py'))
    return review['allowed_timeout'](request, now)


def launch_record(intent, proof, timeout, hashes):
    return {'schema': 1, 'status': 'worker_launched', 'drill_id': intent['drill_id'], 'unit': 'sub2api-' + intent['drill_id'],
            'vm_boot_id': proof['boot_id'], 'run_binding': proof['run_binding'], 'runtime_limit': timeout, 'inputs': hashes,
            'authorization_verified': 'true', 'probe_ready': 'true', 'plan_verified': 'true', 'drill_started': 'true'}


def read_launch(runner, intent, proof):
    planned = read('drill-launch-intent.json')
    assert set(planned) == {'schema', 'drill_id', 'unit', 'started_at', 'timeout', 'script_sha256', 'input_sha256', 'approval_sha256', 'findings_sha256'}
    assert type(planned['schema']) is int and type(planned['started_at']) is int and planned['started_at'] > 0
    assert set(planned['input_sha256']) == {'guest-manifest.json', 'offline-request.json', 'drill-config.json'}
    assert planned['schema'] == 1 and planned['drill_id'] == intent['drill_id'] and planned['unit'] == 'sub2api-' + intent['drill_id']
    assert type(planned['timeout']) is int and 600 <= planned['timeout'] <= 7200
    hashes = {**planned['input_sha256'], 'review-offline-approval.json': planned['approval_sha256'],
            'review-offline-findings.json': planned['findings_sha256']}
    assert all(sha(read_replaceable_bytes(HERE / name, max_bytes=1024 * 1024)) == digest for name, digest in hashes.items())
    stage = LOCK_API['helper_stage'](read('helper-stage.json'), intent, proof)
    script, _ = build(stage, intent, planned['timeout'], hashes, proof)
    assert sha(script.encode()) == planned['script_sha256']
    record = launch_record(intent, proof, planned['timeout'], hashes)
    code = LOCK_API['CHECK_REMOTE'] + '\nverify_holder(' + repr(proof) + ')\n' + f'''
import json
p=Path('/var/lib/sub2api-full-recovery-drills')/{intent['drill_id']!r}/'launch-confirmed.json'
info=p.lstat()
assert p.resolve()==p and stat.S_ISREG(info.st_mode) and info.st_uid==info.st_gid==0
assert info.st_nlink==1 and stat.S_IMODE(info.st_mode)==0o400 and 0<info.st_size<16384
raw=p.read_bytes()
assert json.dumps(json.loads(raw),sort_keys=True,separators=(',',':')).encode()==raw
print('launch_receipt='+raw.decode('ascii'))
'''
    assert require_holder(intent, runner) == proof
    reply = runner.run_with_input('local_vm', 'python3 -X utf8 -I -S -B -', {'launch_receipt'}, code.encode(), timeout=45).values
    raw = reply['launch_receipt'].encode()
    value = LOCK_API['DRIVER']['parse'](raw)
    assert type(value['started_at']) is int and value['started_at'] > 0
    record['started_at'] = value['started_at']
    assert raw == LOCK_API['DRIVER']['canonical'](record)
    LOCK_API['DRIVER']['validate_launch_record'](intent, proof, planned, record)
    assert require_holder(intent, runner) == proof
    return record


def build(stage, intent, timeout, hashes, proof):
    # Both mappings are embedded as Python literals, including nested holder locks.
    hashes, proof = json.loads(LOCK_API['DRIVER']['canonical']([hashes, proof]))
    issued = '/var/lib/sub2api-full-recovery-drills/' + intent['drill_id']
    root = issued + '/rootfs'
    helper = stage + '/helper'
    unit = 'sub2api-' + intent['drill_id']
    q = shlex.quote
    context = stage + '/review-context'
    gitdir = stage + '/review.git'
    python = LOCK_API['REMOTE_PYTHON']
    authorize = LOCK_API['remote_helper_command'](helper, module='release.full_recovery_authorization')
    drill = LOCK_API['remote_helper_command'](helper, alias='full_recovery_drill.py')
    binding_text = LOCK_API['helper_binding'](intent, proof, stage)
    lock_command = LOCK_API['remote_holder_shell'](proof)
    script = f'''set -Eeuo pipefail
set -o noclobber
umask 077
unset PYTHONOPTIMIZE
export GIT_DIR={q(gitdir)}
export SUB2API_APP_ROOT={q(context)}
check_staged_context() {{
{lock_command}
python3 -X utf8 -I -S -B - <<'CHECK_CONTEXT'
from pathlib import Path
import hashlib,json,stat
p=Path({stage!r})
root=Path({root!r})
for directory in (p,p.parent,root,root.parent):
 info=directory.lstat()
 assert stat.S_ISDIR(info.st_mode) and directory.resolve()==directory and info.st_uid==info.st_gid==0
 if directory!=root: assert stat.S_IMODE(info.st_mode)==0o700
binding=p/'.run-binding'
info=binding.lstat()
assert stat.S_ISREG(info.st_mode) and binding.resolve()==binding and info.st_nlink==1
assert info.st_uid==info.st_gid==0 and stat.S_IMODE(info.st_mode)==0o400
expected_binding={binding_text!r}
assert binding.read_text()==expected_binding
runtime=root.parent/'guest-runtime-receipt.json'
info=runtime.lstat()
assert stat.S_ISREG(info.st_mode) and runtime.resolve()==runtime and info.st_nlink==1
assert info.st_uid==info.st_gid==0 and stat.S_IMODE(info.st_mode)==0o400
runtime=json.loads(runtime.read_bytes())
assert runtime['run_binding_sha256']==hashlib.sha256(expected_binding.encode()).hexdigest()
assert runtime['rootfs']==str(root) and runtime['guest_started'] is False
for name,expected in {hashes!r}.items():
 file=p/name
 info=file.lstat()
 assert stat.S_ISREG(info.st_mode) and file.resolve()==file and info.st_nlink==1
 assert info.st_uid==info.st_gid==0 and stat.S_IMODE(info.st_mode)==0o400 and info.st_size<=1024*1024
 assert hashlib.sha256(file.read_bytes()).hexdigest()==expected
p=Path({(context+'/.git')!r});info=p.lstat()
assert stat.S_ISREG(info.st_mode) and info.st_nlink==1 and p.resolve()==p
assert info.st_uid==info.st_gid==0 and stat.S_IMODE(info.st_mode)==0o400
assert p.read_text()=='gitdir: '+{gitdir!r}+'\\n'
assert Path({gitdir!r}).is_dir() and Path({gitdir!r}).resolve()==Path({gitdir!r})
CHECK_CONTEXT
}}
check_staged_context
cd {q(helper+'/sources')}
test ! -e {q(issued+'/drill-authorization.json')}
test ! -L {q(issued+'/drill-authorization.json')}
check_staged_context
{authorize} authorize-drill --payload {q(stage+'/offline-request.json')} --approval {q(stage+'/review-offline-approval.json')} --findings {q(stage+'/review-offline-findings.json')} --output {q(issued+'/drill-authorization.json')} >{q(issued+'/authorization.raw.log')} 2>&1
check_staged_context
{python} - <<'VERIFY_AUTHORIZATION'
{LOCK_API['remote_helper_imports'](helper)}
import json,os,stat
from pathlib import Path
from release.full_recovery_drill_authorization import verify_authorization
from release.paths import TRUSTED_VM_PUBLIC_KEY,WORKSPACE
p=Path({stage!r});request=json.loads((p/'offline-request.json').read_bytes())
assert WORKSPACE.resolve()==Path({context!r})
authorization=Path({(issued+'/drill-authorization.json')!r})
actual=verify_authorization(authorization,trust=TRUSTED_VM_PUBLIC_KEY,bundle=p/'helper',drill_id=request['drill_id'],release_id=request['release_id'],expected_bundle=request['recovery_helper_bundle_sha256'])
assert actual==request
target=Path({(root+'/opt/sub2api-full-recovery-input/authorization.json')!r});raw=authorization.read_bytes()
fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o400)
with os.fdopen(fd,'wb') as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
VERIFY_AUTHORIZATION
check_staged_context
{drill} probe >{q(issued+'/probe.json')}
check_staged_context
{drill} plan {q(stage+'/drill-config.json')} {q(root)} >{q(issued+'/plan.json')}
python3 -X utf8 -I -S -B - <<'CHECK_PLAN'
import json
from pathlib import Path
d=Path({issued!r})
assert json.loads((d/'probe.json').read_bytes())['status']=='ready_for_plan'
assert json.loads((d/'plan.json').read_bytes())['status']=='planned'
CHECK_PLAN
test "$(systemctl show {q(unit)} --property=LoadState --value)" = not-found
for path in {q(issued+'/run-result.json')} {q(issued+'/run.raw.log')} {q(issued+'/guest.raw.log')} {q(issued+'/measurements.json')}; do test ! -e "$path"; test ! -L "$path"; done
check_staged_context
test ! -e {q(issued+'/launch-confirmed.json')}
test ! -L {q(issued+'/launch-confirmed.json')}
launch_second=$(date +%s)
python3 -X utf8 -I -S -B - "$launch_second" <<'CHECK_REMAINING'
import json,sys
with open({(stage+'/offline-request.json')!r}) as stream: request=json.load(stream)
assert int(sys.argv[1])+{timeout}+60<=request['expires_at']
CHECK_REMAINING
systemd-run --quiet --unit={q(unit)} --property=Type=exec --property=UMask=0077 --property=StandardOutput=append:{q(issued+'/run-result.json')} --property=StandardError=append:{q(issued+'/run.raw.log')} --setenv=GIT_DIR={q(gitdir)} --setenv=SUB2API_APP_ROOT={q(context)} {drill} run {q(stage+'/drill-config.json')} {q(root)} --timeout {timeout}
python3 -X utf8 -I -S -B - "$launch_second" <<'STORE_LAUNCH'
import json,os,sys
receipt={launch_record(intent,proof,timeout,hashes)!r}
receipt['started_at']=int(sys.argv[1])
fd=os.open({(issued+'/launch-confirmed.json')!r},os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_WRONLY,0o400)
with os.fdopen(fd,'wb') as stream:
 stream.write(json.dumps(receipt,sort_keys=True,separators=(',',':')).encode());stream.flush();os.fsync(stream.fileno())
STORE_LAUNCH
printf 'authorization_verified=true\\nprobe_ready=true\\nplan_verified=true\\ndrill_started=true\\n'
'''
    return script, unit


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.utf8_mode
            and sys.flags.dont_write_bytecode and not sys.flags.optimize):
        raise RuntimeError('fixed_interpreter_required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--timeout', type=int, default=7200)
    args = parser.parse_args()
    assert 600 <= args.timeout <= 7200
    intent = read('drill-intent.json')
    receipt = read('guest-stage-receipt.json')
    staged_names = ('guest-manifest.json', 'offline-request.json', 'drill-config.json')
    approval_names = ('review-offline-approval.json', 'review-offline-findings.json')
    inputs = {name: read_replaceable_bytes(HERE / name, max_bytes=1024 * 1024) for name in (*staged_names, *approval_names)}
    request = validate_offline_approval(*(inputs[name] for name in ('offline-request.json', *approval_names)), now=int(time.time()))
    manifest = validate_manifest(json.loads(inputs['guest-manifest.json']))
    LOCK_API['DRIVER']['ACTIVE']['validate_evidence'](read, manifest, request)
    config = cfg(json.loads(inputs['drill-config.json']))
    assert re.fullmatch(r'full-dr-[0-9a-f-]{36}', intent['drill_id'])
    assert request['drill_id'] == receipt['drill_id'] == intent['drill_id'] and request['release_id'] == intent['source_release_id']
    assert request['target_commit'] == intent['target_commit'] and receipt['identity_verified'] is True and receipt['guest_started'] is False
    assert request['drill_context']['commit_sha'] == intent['base_commit']
    assert request['pre_image_id'] == intent['production_current_image_id'] == manifest['pre_image_id'] == config['pre_image_id']
    assert request['recovery_helper_bundle_sha256'] == intent['bundle_sha256'] == receipt['bundle_sha256'] == config['recovery_helper_bundle_sha256']
    assert all(request[key] == manifest[key] == config[key] for key in ('drill_id', 'release_id'))
    hashes = {name: sha(inputs[name]) for name in staged_names}
    assert receipt['input_sha256'] == hashes and request['guest_manifest_sha256'] == hashes['guest-manifest.json']
    findings = json.loads(inputs['review-offline-findings.json'])
    assert findings['guest_manifest_sha256'] == hashes['guest-manifest.json'] and findings['drill_config_sha256'] == hashes['drill-config.json']
    driver = LOCK_API['DRIVER']
    driving_review = driver['read'](driver['DRIVER_REVIEW'])
    transfer_review = driver['read'](driver['TRANSFER_REVIEW'])
    assert request['reviewer'] == driving_review['reviewer'] == transfer_review['reviewer']
    assert request['user_authorization_sha256'] == driving_review['authorization_sha256'] == transfer_review['authorization_sha256'] == driver['sha']('user-authorization.txt')
    helper = read('helper-stage.json')
    runtime = read('guest-runtime-result.json')
    assert runtime['rootfs'] == '/var/lib/sub2api-full-recovery-drills/' + intent['drill_id'] + '/rootfs'
    assert runtime['drill_id'] == intent['drill_id'] and runtime['guest_started'] is False
    proof = require_holder(intent)
    stage = LOCK_API['helper_stage'](helper, intent, proof)
    assert request['artifact_sha256'] == helper['capture_sha256'] == receipt['capture_sha256']
    assert receipt['helper_stage'] == stage and receipt['vm_boot_id'] == proof['boot_id']
    assert receipt['intent_sha256'] == proof['run_binding'].split()[-1] and receipt['target_commit'] == intent['target_commit']
    assert runtime['run_binding_sha256'] == sha(LOCK_API['helper_binding'](intent, proof, stage).encode())
    remote_hashes = {name: sha(raw) for name, raw in inputs.items()}
    args.timeout = min(args.timeout, allowed_timeout(request, int(time.time())))
    script, unit = build(stage, intent, args.timeout, remote_hashes, proof)
    if not args.execute:
        print(json.dumps({'status': 'offline_plan_only', 'drill_id': intent['drill_id'], 'unit': unit, 'script_sha256': sha(script.encode()), 'input_sha256': hashes}, sort_keys=True))
        return
    runner = SSHRunner(require_environment=True)
    assert require_holder(intent, runner) == proof
    capacity = LOCK_API['CAPACITY']['receiving_source'](read('capture-execution.json'), request['artifact_bytes'],
                                                     read('source/export-receipt.json'), read('archive-capacity-meter.json'),
                                                     LOCK_API['CAPACITY']['read_transfer_metadata_lengths'](HERE))
    launch_capacity = LOCK_API['vm_capacity'](runner, intent, proof, capacity, 'before_launch')
    assert config.get('guest_restore_capacity') == LOCK_API['CAPACITY']['guest_restore_capacity'](launch_capacity), 'guest_restore_capacity_changed'
    assert int(time.time()) + args.timeout + 300 <= request['expires_at'], 'insufficient_remaining_authorization_window'
    assert not (HERE / 'drill-launch-intent.json').exists() and not (HERE / 'drill-launch-receipt.json').exists(), 'existing launch attempt must be observed; never launch twice'
    write('drill-launch-intent.json', {'schema': 1, 'drill_id': intent['drill_id'], 'unit': unit, 'started_at': int(time.time()), 'timeout': args.timeout, 'script_sha256': sha(script.encode()), 'input_sha256': hashes, 'approval_sha256': remote_hashes['review-offline-approval.json'], 'findings_sha256': remote_hashes['review-offline-findings.json']})
    for name in approval_names:
        LOCK_API['upload_review_file'](runner, intent, proof, stage, name, inputs[name])
    assert require_holder(intent, runner) == proof
    values = runner.run_with_input('local_vm', 'bash -s', {'authorization_verified', 'probe_ready', 'plan_verified', 'drill_started'}, script.encode(), timeout=240).values
    assert values == {key: 'true' for key in ('authorization_verified', 'probe_ready', 'plan_verified', 'drill_started')}
    out = read_launch(runner, intent, proof)
    write('drill-launch-receipt.json', out)
    print(json.dumps(out, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()

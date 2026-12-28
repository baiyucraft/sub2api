"""Stage only this drill's verified inputs; requires explicit --execute."""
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
from release.backup_keys import prepare_identity
from release.full_recovery_drill import cfg
from release.full_recovery_drill_authorization import validate
from release.full_recovery_guest import validate_manifest
from release.recovery_bundle import verify_recovery_bundle, recovery_bundle_sha256
from release.ssh import SSHRunner
LOCKS = runpy.run_path(str(HERE / 'hold-locks.py'))
SOURCE = runpy.run_path(str(HERE / 'source-transfer.py'))


def read(name): return json.loads(read_replaceable_bytes(HERE / name, max_bytes=4 * 1024 * 1024))
def sha(raw): return hashlib.sha256(raw).hexdigest()


def write(name, value):
    with (HERE / name).open('x', encoding='utf-8') as stream:
        json.dump(value, stream, sort_keys=True, separators=(',', ':'))
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())


REMOTE = r'''
import hashlib,json,os,shutil,stat,sys,time
from pathlib import Path
os.umask(0o077)
stage,source,root=(Path(DATA[k]) for k in ('stage','source','rootfs'))
def regular(path):
 info=path.lstat()
 assert stat.S_ISREG(info.st_mode) and info.st_nlink==1 and path.resolve()==path
 assert info.st_uid==info.st_gid==0 and stat.S_IMODE(info.st_mode) in (0o400,0o500,0o600,0o644)
def digest(path):
 regular(path); h=hashlib.sha256()
 with path.open('rb') as stream:
  for block in iter(lambda:stream.read(1048576),b''):h.update(block)
 return h.hexdigest()
def directory(path):
 assert path.resolve()==path and path.is_dir() and not path.is_symlink()
 info=path.stat();assert info.st_uid==info.st_gid==0 and not stat.S_IMODE(info.st_mode)&0o022
def ensure(path):
 path.mkdir(parents=True,exist_ok=True,mode=0o700);directory(path)
def verify_run_inputs():
 verify_holder(DATA['holder'])
 for path,expected in ((stage/'.run-binding',DATA['helper_binding']),
                       (source/'.capture',DATA['source_binding'])):
  regular(path)
  assert stat.S_IMODE(path.stat().st_mode)==0o400 and path.read_text()==expected
 runtime=json.loads((root.parent/'guest-runtime-receipt.json').read_bytes())
 assert runtime['run_binding_sha256']==hashlib.sha256(DATA['helper_binding'].encode()).hexdigest()
 assert runtime['rootfs']==str(root) and runtime['guest_started'] is False
def copy(src,dst,expected,mode=0o400):
 verify_run_inputs()
 assert digest(src)==expected;ensure(dst.parent)
 if dst.exists():assert digest(dst)==expected and stat.S_IMODE(dst.stat().st_mode)==mode
 else:
  fd=os.open(dst,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,mode)
  with os.fdopen(fd,'wb') as out,src.open('rb') as inp:
   copied=0
   while True:
    block=inp.read(1048576)
    if not block:break
    out.write(block);copied+=len(block)
    if copied%(8*1048576)==0:
     out.flush();os.fsync(out.fileno());verify_run_inputs()
   out.flush();os.fsync(out.fileno());os.fchmod(out.fileno(),mode)
  verify_run_inputs()
  assert digest(dst)==expected
 assert dst.stat().st_mode&0o777==mode
 verify_run_inputs()
def copy_bound(src,dst,name,expected):
 verify_run_inputs(); ensure(dst.parent)
 index=len(copy_witnesses)
 item=DATA['copies'][index]
 assert item['name']==name and item['sha256']==expected and digest(src)==expected
 size=item['bytes']; step=item['allocation']; block=step['block']
 with src.open('rb') as stream:
  original=os.fstat(stream.fileno())
  assert original.st_dev==step['device'] and original.st_size==size
  assert physical_allocation_matches(original.st_blocks*512,size,block)
  assert original.st_blocks*512==item['source_allocated_bytes']
  copied=write_bounded_stream(str(dst),stream,step['device'],block,size,step['physical_limit_bytes'],
                             step['step_reserve_bytes'],step['future_inodes'],verify_run_inputs)
  after=os.fstat(stream.fileno())
  assert (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns,after.st_blocks)==(
   original.st_dev,original.st_ino,original.st_size,original.st_mtime_ns,original.st_ctime_ns,original.st_blocks)
 dst.chmod(0o400)
 assert digest(dst)==expected and dst.stat().st_ino==copied['inode']
 copy_witnesses.append(dict(step,name=name,sha256=expected,**copied))
 verify_run_inputs()
copy_witnesses=[]
directory(stage);directory(source);directory(root)
assert root.stat().st_mode&0o777==0o700
for marker,expected in ((stage/'.run-binding',DATA['helper_binding']),
                        (source/'.capture',DATA['source_binding'])):
 regular(marker);assert stat.S_IMODE(marker.stat().st_mode)==0o400 and marker.read_text()==expected
runtime_path=root.parent/'guest-runtime-receipt.json'
regular(runtime_path)
runtime=json.loads(runtime_path.read_bytes())
assert runtime['run_binding_sha256']==hashlib.sha256(DATA['helper_binding'].encode()).hexdigest()
assert runtime['rootfs']==str(root) and runtime['guest_started'] is False
for name,expected in DATA['input_sha256'].items():assert digest(stage/name)==expected
request=json.loads((stage/'offline-request.json').read_bytes())
manifest=json.loads((stage/'guest-manifest.json').read_bytes())
config=json.loads((stage/'drill-config.json').read_bytes())
assert request['drill_id']==manifest['drill_id']==config['drill_id']==DATA['drill_id']
assert request['release_id']==manifest['release_id']==config['release_id']==DATA['release_id']
assert request['guest_manifest_sha256']==DATA['input_sha256']['guest-manifest.json']
helper=stage/'helper'
assert digest(helper/'recovery_bundle.py')==request['bundle_verifier_sha256']
sys.path.insert(0,str(helper))
import recovery_bundle,full_recovery_guest
bundle_doc=json.loads((helper/'recovery-helper-bundle.json').read_bytes())
assert recovery_bundle.recovery_bundle_sha256(bundle_doc)==DATA['bundle_sha256']
recovery_bundle.verify_recovery_bundle(helper,bundle_doc)
inputs=root/'opt/sub2api-full-recovery-input';ensure(inputs)
assert inputs.stat().st_mode&0o777==0o700
assert not os.path.lexists(inputs/'identity.age'), 'existing identity requires inspection'
copy_bound(source/'source/artifact.tar.age',inputs/'artifact.tar.age','artifact.tar.age',config['artifact_sha256'])
copy_bound(source/'source-snapshot.json',inputs/'source-snapshot.json','source-snapshot.json',request['drill_context']['source_snapshot_sha256'])
for item in manifest['images']:
 name=Path(item['path']).name
 copy_bound(source/'images'/name,root/item['path'].lstrip('/'),name,item['sha256'])
for item in manifest['backup_units']:
 copy_bound(source/'units'/item['name'],root/item['path'].lstrip('/'),item['name'],item['sha256'])
release=root/'opt/sub2api/releases'/config['release_id'];ensure(release)
bundle=release/'recovery-helpers'/config['recovery_helper_bundle_sha256'];ensure(bundle.parent)
if not bundle.exists():shutil.copytree(helper,bundle,copy_function=shutil.copyfile)
for path in (bundle,*bundle.rglob('*')):
 assert path.resolve()==path and not path.is_symlink()
 if path.is_dir():path.chmod(0o700)
 else:
  regular(path);path.chmod(0o500 if path.suffix=='.sh' else 0o400)
recovery_bundle.verify_recovery_bundle(bundle,bundle_doc)
copy(helper/'sources/.agents/skills/sub2api-production-deploy/scripts/release/trust/vm-gate-ed25519.pub',
     root/'opt/sub2api-release-trust/vm-gate-ed25519.pub',request['trusted_public_key_sha256'],0o644)
verify_run_inputs()
result=full_recovery_guest.stage(root,stage/'guest-manifest.json')
verify_run_inputs()
assert result['guest_manifest_sha256']==DATA['input_sha256']['guest-manifest.json']
print('stage_json='+json.dumps({'schema':1,'status':'staged','drill_id':DATA['drill_id'],
 'helper_verified':True,'source_verified':True,'guest_started':False,
 'manifest_sha256':result['guest_manifest_sha256'],'completed_at':int(time.time()),
 'stream_allocations':copy_witnesses},sort_keys=True,separators=(',',':')))
'''


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.utf8_mode
            and sys.flags.dont_write_bytecode and not sys.flags.optimize):
        raise RuntimeError('fixed_interpreter_required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args()
    intent = read('drill-intent.json')
    request = read('offline-request.json')
    manifest = read('guest-manifest.json')
    config = read('drill-config.json')
    assert re.fullmatch(r'full-dr-[0-9a-f-]{36}', intent['drill_id'])
    validate(request, now=int(time.time()))
    validate_manifest(manifest)
    cfg(config)
    LOCKS['DRIVER']['ACTIVE']['validate_evidence'](read, manifest, request)
    assert request['drill_id'] == manifest['drill_id'] == config['drill_id'] == intent['drill_id']
    assert request['release_id'] == manifest['release_id'] == config['release_id'] == intent['source_release_id']
    assert request['target_commit'] == intent['target_commit']
    bundle = read('helper/recovery-helper-bundle.json')
    verify_recovery_bundle(HERE / 'helper', bundle)
    assert recovery_bundle_sha256(bundle) == intent['bundle_sha256'] == request['recovery_helper_bundle_sha256']
    proof = LOCKS['require_holder'](intent)
    captured_intent, capture = SOURCE['capture_inputs']()
    assert captured_intent == intent and request['artifact_sha256'] == LOCKS['capture_sha'](intent, proof) == capture['content']['sha256']
    helper_meta = read('helper-stage.json')
    stage = LOCKS['helper_stage'](helper_meta, intent, proof)
    source = SOURCE['vm_stage'](read('source/vm-stage.json'), intent, capture, proof)
    helper_binding = LOCKS['helper_binding'](intent, proof, stage)
    source_binding = ' '.join((proof['run_binding'], capture['content']['sha256'], proof['boot_id'], source)) + '\n'
    rootfs = '/var/lib/sub2api-full-recovery-drills/' + intent['drill_id'] + '/rootfs'
    hashes = {name: sha(read_replaceable_bytes(HERE / name)) for name in ('guest-manifest.json', 'offline-request.json', 'drill-config.json')}
    assert hashes['guest-manifest.json'] == request['guest_manifest_sha256']
    data = {'stage': stage, 'source': source, 'rootfs': rootfs, 'drill_id': intent['drill_id'],
          'release_id': intent['source_release_id'], 'bundle_sha256': intent['bundle_sha256'], 'input_sha256': hashes,
          'holder': proof, 'source_binding': source_binding, 'helper_binding': helper_binding}
    policy = LOCKS['CAPACITY']
    uploaded = read('source/vm-upload-receipt.json')['files']
    source_capacity = policy['receiving_source'](read('capture-execution.json'), request['artifact_bytes'],
                                               read('source/export-receipt.json'), read('archive-capacity-meter.json'),
                                               policy['read_transfer_metadata_lengths'](HERE))
    uploaded_bytes = sum(x['bytes'] for x in uploaded)
    if args.execute:
        assert not (HERE / 'stage-drill-intent.json').exists() and not (HERE / 'guest-stage-receipt.json').exists(), 'existing staging attempt requires inspection'
        runner = SSHRunner(require_environment=True)
        stage_capacity = LOCKS['vm_capacity'](runner, intent, proof, source_capacity, 'before_stage', uploaded_bytes)
    else:
        metrics = read('capacity-before_runtime.json')['vm_metrics']
        stage_capacity = {'vm_metrics': metrics, 'vm_breakdown': LOCKS['capacity_components'](source_capacity, 'before_stage', uploaded_bytes, metrics)}
    copy_policy = policy['vm_copy_policy'](stage_capacity)
    copy_inputs = {item['name']: item for item in uploaded}
    names = ['artifact.tar.age', 'source-snapshot.json', *[Path(item['path']).name for item in manifest['images']],
           *[item['name'] for item in manifest['backup_units']]]
    sizes = [copy_inputs[name]['bytes'] for name in names]
    assert policy['source_copy_budget'](sizes, copy_policy['block']) <= stage_capacity['vm_breakdown']['input_single_copy_bytes']
    data['copies'] = [dict(name=name, bytes=item['bytes'], sha256=item['sha256'],
                         source_allocated_bytes=item['allocation']['allocated_bytes'],
                         allocation=policy['vm_copy_step'](copy_policy, sizes[index:]))
                    for index, name in enumerate(names) for item in (copy_inputs[name],)]
    code = ('DATA=' + repr(data) + '\n' + LOCKS['CHECK_REMOTE'] + '\nverify_holder(DATA["holder"])\n'
          + policy['STREAM_ALLOCATION_SOURCE'] + '\n' + REMOTE)
    compile(code, '<stage-remote>', 'exec')
    if not args.execute:
        print(json.dumps({'status': 'offline_plan_only', 'drill_id': intent['drill_id'], 'remote_script_sha256': sha(code.encode()), 'input_sha256': hashes}, sort_keys=True))
        return
    assert read('drill-config.json').get('guest_restore_capacity') == LOCKS['CAPACITY']['guest_restore_capacity'](stage_capacity)
    assert request['approved_identity_sha256'] == read('key-public.json')['identity_sha256']
    identity = prepare_identity(drill_id=intent['drill_id'],
                              expected_recipient_sha256=request['approved_recipient_sha256'],
                              expected_identity_sha256=request['approved_identity_sha256'])
    assert identity.metadata['identity_sha256'] == request['approved_identity_sha256']
    write('stage-drill-intent.json', {'schema': 1, 'drill_id': intent['drill_id'], 'started_at': int(time.time()), 'remote_script_sha256': sha(code.encode()), 'input_sha256': hashes})
    for name, expected in hashes.items():
        raw = read_replaceable_bytes(HERE / name)
        assert sha(raw) == expected
        LOCKS['upload_review_file'](runner, intent, proof, stage, name, raw)
    assert LOCKS['require_holder'](intent, runner) == proof
    result = runner.run_with_input('local_vm', 'python3 -X utf8 -I -S -B -', {'stage_json'}, code.encode(), timeout=600)
    receipt = json.loads(result.values['stage_json'])
    assert receipt['drill_id'] == intent['drill_id'] and receipt['guest_started'] is False
    witnesses = receipt['stream_allocations']
    assert len(witnesses) == len(data['copies']) and all(policy['guest_input_copy_matches'](
        row, item['allocation'], item['name'], item['sha256'], item['bytes'])
        for row, item in zip(witnesses, data['copies'], strict=True)), 'guest_physical_copy_readback_failed'
    inputs = rootfs + '/opt/sub2api-full-recovery-input'
    parent = shlex.quote(inputs)
    path = shlex.quote(inputs + '/identity.age')
    expected = request['approved_identity_sha256']
    raw_identity = read_replaceable_bytes(identity.identity_path, max_bytes=4096)
    assert sha(raw_identity) == expected
    check = (
        'set -Eeuo pipefail\nset -o noclobber\numask 077\n'
        + LOCKS['remote_holder_shell'](proof) + LOCKS['helper_stage_check'](intent, proof, stage)
        + f'''test "$(realpath -e -- {parent})" = {parent}
test "$(stat -c '%u:%g:%a' -- {parent})" = 0:0:700
test ! -e {path}
test ! -L {path}
cat > {path}
test "$(stat -c '%u:%g:%a:%h' -- {path})" = 0:0:600:1
test "$(sha256sum < {path} | cut -d' ' -f1)" = {expected}
chmod 400 -- {path}
printf 'identity_verified=true\\n'
'''
    )
    assert LOCKS['require_holder'](intent, runner) == proof
    verified = runner.run_with_input('local_vm', check, {'identity_verified'}, raw_identity, timeout=30).values
    assert verified == {'identity_verified': 'true'}
    assert LOCKS['require_holder'](intent, runner) == proof
    receipt.update(identity_verified=True, input_sha256=hashes, bundle_sha256=intent['bundle_sha256'],
                   helper_stage=stage, capture_sha256=request['artifact_sha256'], vm_boot_id=proof['boot_id'],
                   intent_sha256=proof['run_binding'].split()[-1], target_commit=intent['target_commit'])
    write('guest-stage-receipt.json', receipt)
    print(json.dumps(receipt, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()

"""Collect this drill's original result bytes only after terminal verification.

The default is an offline plan. --execute observes the VM and downloads two
receipts; it never starts/stops a unit, modifies remote files, or signs evidence.
"""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import time
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release.atomic import read_replaceable_bytes
from release.full_recovery_drill import cfg
from release.process import process_identity
from release.recovery_bundle import recovery_bundle_sha256, verify_recovery_bundle
from release.recovery_evidence import validate_measurements

MAX_BYTES = 4 * 1024 * 1024
PREFIX = '.agents/skills/sub2api-production-deploy/scripts/'
RESULT_FIELDS = {'schema', 'status', 'drill_id', 'measurements_sha256',
                 'owned_guest_destroyed', 'signed_review', 'candidate_load_status'}


def need(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def parse(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            need(key not in value, 'duplicate_json_field')
            value[key] = item
        return value

    def invalid(_):
        raise RuntimeError('nonfinite_json')
    value = json.loads(raw.decode('utf-8'), object_pairs_hook=unique, parse_constant=invalid)
    need(isinstance(value, dict), 'json_object_required')
    return value


def safe_file(path):
    for item in (path, *path.parents):
        info = item.lstat()
        need(not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400,
             'linked_local_path')
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= MAX_BYTES,
         'unsafe_local_receipt')


def raw(name):
    path = HERE / name
    safe_file(path)
    return read_replaceable_bytes(path, max_bytes=MAX_BYTES)


def read(name):
    return parse(raw(name))


def write_new(name, data):
    with (HERE / name).open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    need(raw(name) == data, 'local_receipt_readback_failed')


def require_lock(intent, runner=None):
    return runpy.run_path(str(HERE / 'hold-locks.py'))['require_holder'](intent, runner)


REMOTE = r'''
import hashlib,importlib.util,json,os,re,stat,subprocess,sys,time
from copy import deepcopy
from pathlib import Path
sys.dont_write_bytecode=True
MAX_BYTES=4*1024*1024
class Blocked(RuntimeError):pass
def need(condition,reason):
 if not condition:raise Blocked(reason)
def sha(raw):return hashlib.sha256(raw).hexdigest()
def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()
def parse(raw):
 def unique(pairs):
  value={}
  for key,item in pairs:
   need(key not in value,'duplicate_json_field');value[key]=item
  return value
 def invalid(_):raise Blocked('nonfinite_json')
 value=json.loads(raw.decode('utf-8'),object_pairs_hook=unique,parse_constant=invalid)
 need(isinstance(value,dict),'json_object_required');return value
def read(path,modes=(0o400,),maximum=MAX_BYTES):
 for ancestor in (path.parent,*path.parent.parents):
  info=ancestor.lstat();need(stat.S_ISDIR(info.st_mode) and not ancestor.is_symlink() and
   ancestor.resolve()==ancestor and info.st_uid==info.st_gid==0 and not info.st_mode&0o022,'unsafe_remote_ancestor')
 before=path.lstat()
 need(stat.S_ISREG(before.st_mode) and before.st_nlink==1 and path.resolve()==path and
  before.st_uid==before.st_gid==0 and stat.S_IMODE(before.st_mode) in modes and 0<before.st_size<=maximum,'unsafe_remote_receipt')
 fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
 with os.fdopen(fd,'rb') as stream:
  opened=os.fstat(stream.fileno());data=stream.read(maximum+1);after=os.fstat(stream.fileno())
 current=path.lstat()
 def identity(info):return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_nlink,info.st_mode,info.st_uid,info.st_gid)
 need(identity(before)==identity(opened)==identity(after)==identity(current) and len(data)==before.st_size<=maximum,'remote_receipt_changed')
 return data,{'path':str(path),'sha256':sha(data),'bytes':len(data),'device':before.st_dev,
  'inode':before.st_ino,'mtime_ns':before.st_mtime_ns,'ctime_ns':before.st_ctime_ns,
  'uid':before.st_uid,'gid':before.st_gid,'mode':oct(stat.S_IMODE(before.st_mode)),'links':before.st_nlink}
def command(argv):
 value=subprocess.run(argv,capture_output=True,text=True,timeout=30,check=False)
 need(value.returncode==0,'runtime_observation_failed');return value.stdout
def terminal(unit,root):
 fields={'LoadState','ActiveState','SubState','Result','ExecMainStatus','ExecMainCode','MainPID','ControlPID','ControlGroup','InvocationID'}
 result=subprocess.run(['systemctl','show',unit,'--property='+','.join(sorted(fields))],capture_output=True,text=True,timeout=20,check=False)
 need(result.returncode in (0,1),'unit_observation_failed')
 state={}
 for line in result.stdout.splitlines():
  key,sep,value=line.partition('=')
  if sep and key in fields:
   need(key not in state and re.fullmatch(r'[A-Za-z0-9_./:-]{0,200}',value) is not None,'unit_field_invalid');state[key]=value
 need(set(state)==fields,'unit_fields_incomplete')
 expected='/system.slice/'+unit+'.service'
 need(state['ControlGroup'] in ('',expected),'unit_cgroup_differs')
 need(state['Result']=='success' and state['ExecMainStatus']=='0' and state['ActiveState']!='failed','worker_did_not_exit_successfully')
 if (state['LoadState']=='loaded' and state['ActiveState']=='active' and state['SubState']=='running'
     and state['ExecMainCode']=='0' and state['ControlGroup']==expected and re.fullmatch('[1-9][0-9]*',state['MainPID'])):
  raise Blocked('worker_not_terminal')
 need(state['LoadState'] in ('loaded','not-found') and state['ActiveState']=='inactive' and state['SubState']=='dead'
  and state['MainPID']==state['ControlPID']=='0','worker_terminal_state_unproven')
 if state['LoadState']=='loaded':
  need(state['Result']=='success' and state['ExecMainStatus']=='0' and state['ExecMainCode']=='1','worker_did_not_exit_successfully')
 else:
  # Successful transient units may already be unloaded. Do not invent their exit status.
  need(state['Result']=='success' and state['ExecMainStatus']==state['ExecMainCode']=='0' and not state['InvocationID'],'unloaded_unit_fields_differ')
 need(not root.exists() and not root.is_symlink(),'owned_guest_not_destroyed')
 for line in Path('/proc/self/mountinfo').read_text().splitlines():
  target=line.split(' ')[4].replace(chr(92)+'040',' ').replace(chr(92)+'134',chr(92))
  need(not (target==str(root) or target.startswith(str(root)+'/')),'owned_guest_mount_remaining')
 for proc in Path('/proc').iterdir():
  if not proc.name.isdigit():continue
  try:groups=(proc/'cgroup').read_text().splitlines()
  except (FileNotFoundError,ProcessLookupError):continue
  for line in groups:
   group=line.split(':',2)[2]
   need(not (group==expected or group.startswith(expected+'/')),'worker_cgroup_still_populated')
 return {'properties':state,'exit_status_available':state['LoadState']=='loaded',
  'basis':'inactive_loaded_success' if state['LoadState']=='loaded' else 'unloaded_unit_with_complete_receipts_and_empty_cgroup'}
def main():
 stage=Path(DATA['stage']);helper=stage/'helper';issued=Path('/var/lib/sub2api-full-recovery-drills')/DATA['drill_id'];root=issued/'rootfs'
 need(issued.is_dir() and issued.resolve()==issued and not issued.is_symlink(),'drill_namespace_unavailable')
 snapshots={};records={}
 name='launch-confirmed.json'
 snapshots[name],records[name]=read(issued/name,maximum=16384)
 need(records[name]['sha256']==DATA['launch_receipt_sha256'],'remote_launch_receipt_changed')
 unit='sub2api-'+DATA['drill_id'];state_before=terminal(unit,root)
 for name,modes in (('run-result.json',(0o600,)),('measurements.json',(0o400,)),('guest-measurements.json',(0o400,))):
  snapshots[name],records[name]=read(issued/name,modes)
 if DATA['guest_storage_policy']:
  name='guest-temporary-storage.json'
  snapshots[name],records[name]=read(issued/name,(0o400,0o600),maximum=16384)
 run=parse(snapshots['run-result.json']);measured=parse(snapshots['measurements.json']);guest=parse(snapshots['guest-measurements.json'])
 need(set(run)==set(DATA['result_fields']) and type(run['schema']) is int and run['schema']==1 and run['status']=='measured'
  and run['drill_id']==DATA['drill_id'] and run['owned_guest_destroyed'] is True
  and run['signed_review']=='pending' and run['candidate_load_status']=='not_required','run_result_not_measured')
 need(run['measurements_sha256']==records['measurements.json']['sha256'],'run_result_digest_differs')
 for name in ('drill-config.json','offline-request.json'):
  data,info=read(stage/name);need(info['sha256']==DATA['input_sha256'][name],'staged_input_drift')
 config=parse(read(stage/'drill-config.json')[0]);request=parse(read(stage/'offline-request.json')[0])
 # Verify the frozen standalone verifier before importing any helper code.
 source,info=read(helper/'recovery_bundle.py');need(info['sha256']==DATA['bundle_verifier_sha256'],'bundle_verifier_drift')
 bundle_raw,bundle_info=read(helper/'recovery-helper-bundle.json')
 need(bundle_info['sha256']==DATA['bundle_file_sha256'],'bundle_document_drift')
 spec=importlib.util.spec_from_file_location('collection_frozen_bundle',helper/'recovery_bundle.py');api=importlib.util.module_from_spec(spec);spec.loader.exec_module(api)
 bundle=parse(bundle_raw);need(api.recovery_bundle_sha256(bundle)==DATA['bundle_sha256'] and bundle['commit_sha']==DATA['target_commit'],'bundle_identity_differs')
 api.verify_recovery_bundle(helper,bundle)
 context=stage/'review-context';gitdir=stage/'review.git';pointer,info=read(context/'.git',maximum=4096)
 need(pointer==('gitdir: '+str(gitdir)+'\n').encode() and gitdir.is_dir() and gitdir.resolve()==gitdir,'review_context_differs')
 os.environ.update(SUB2API_APP_ROOT=str(context),GIT_DIR=str(gitdir),PYTHONDONTWRITEBYTECODE='1')
 sys.path.insert(0,str(helper/'sources/.agents/skills/sub2api-production-deploy/scripts'))
 from release.full_recovery_drill import cfg,validate_guest_receipt
 from release.recovery_evidence import validate_measurements
 from release.full_recovery_drill_authorization import verify_authorization
 from release.paths import WORKSPACE,TRUSTED_VM_PUBLIC_KEY
 need(WORKSPACE==context,'review_context_import_differs');cfg(config)
 need(measured['created_at']>=DATA['launch_started_at']-5 and measured['completed_at']<=int(time.time())+2,'measurement_execution_time_differs')
 approval=verify_authorization(issued/'drill-authorization.json',trust=TRUSTED_VM_PUBLIC_KEY,bundle=helper,
  drill_id=DATA['drill_id'],release_id=DATA['release_id'],expected_bundle=DATA['bundle_sha256'],now=measured['created_at'])
 need(approval==request,'authorization_request_differs')
 validate_guest_receipt(guest,config);validate_measurements(measured['measurements'],measured)
 need(set(measured)==set(guest) and measured['drill_id']==DATA['drill_id'] and measured['recovery_helper_bundle_sha256']==DATA['bundle_sha256'],'measurement_identity_differs')
 projected=deepcopy(measured);projected['created_at']=guest['created_at'];projected['completed_at']=guest['completed_at']
 projected['measurements'].pop('rto')
 for key in ('owned_guest_destroyed','foreign_resources_unchanged','foreign_before_sha256','foreign_after_sha256'):projected['measurements']['cleanup'].pop(key)
 need(projected==guest and measured['created_at']<=guest['created_at']<=guest['completed_at']<=measured['completed_at'],'original_guest_receipt_differs')
 source=measured['source']
 need(all(source[key]==request[key] for key in ('artifact_sha256','artifact_bytes','pre_image_id','release_id','approved_identity_sha256','approved_recipient_sha256')),'source_request_differs')
 need(request['drill_context']['source_snapshot_sha256']==DATA['source_snapshot_sha256'] and request['drill_context']['commit_sha']==DATA['base_commit'] and request['target_commit']==DATA['target_commit'],'source_commit_context_differs')
 isolated=measured['measurements']['isolation']
 need(sha(Path('/etc/machine-id').read_bytes())==isolated['host_identity_sha256'],'host_identity_drift')
 for name,ns in isolated['namespaces'].items():need(os.readlink('/proc/1/ns/'+name)==ns['host'],'host_namespace_drift')
 need(sha(command(['docker','info','--format','{{.ID}}']).strip().encode())==isolated['host_docker_engine_id_sha256'],'host_docker_engine_drift')
 cleanup=measured['measurements']['cleanup']
 for direction in ('before','after'):
  data,info=read(issued/('foreign-'+direction+'.fingerprints.json'))
  need(parse(data)['metadata_sha256']==cleanup['foreign_'+direction+'_sha256'],'foreign_fingerprint_receipt_differs');records['foreign-'+direction+'.fingerprints.json']=info
 authorization,info=read(issued/'drill-authorization.json',(0o400,0o600));records['drill-authorization.json']=info
 for name,data in snapshots.items():
  modes=(0o600,) if name=='run-result.json' else (0o400,0o600) if name=='guest-temporary-storage.json' else (0o400,)
  need(read(issued/name,modes)[0]==data,'result_changed_during_verification')
 state_after=terminal(unit,root)
 return {'schema':1,'status':'terminal_measured_unsigned','drill_id':DATA['drill_id'],'release_id':DATA['release_id'],
  'target_commit':DATA['target_commit'],'bundle_sha256':DATA['bundle_sha256'],'observed_at':int(time.time()),
  'boot_id_sha256':sha(Path('/proc/sys/kernel/random/boot_id').read_bytes()),'unit_before':state_before,'unit_after':state_after,
  'rootfs_destroyed':True,'files':records,'original_guest_preserved':True,'source_bound':True,'signed_review':'pending'}
try:out=main()
except Exception as error:
 out={'schema':1,'status':'blocked','drill_id':DATA['drill_id'],
  'boot_id_sha256':sha(Path('/proc/sys/kernel/random/boot_id').read_bytes()),
  'reason_code':str(error) if isinstance(error,Blocked) else 'formal_or_runtime_verification_failed','error_type':type(error).__name__}
print('collection='+json.dumps(out,sort_keys=True,separators=(',',':')))
'''


def inputs():
    names = ('drill-intent.json', 'closure-receipt.json', 'recovery-review-scope.json',
             'drill-config.json', 'offline-request.json', 'guest-manifest.json', 'guest-stage-receipt.json',
             'helper-stage.json', 'drill-launch-intent.json', 'drill-launch-receipt.json',
             'source/source-snapshot.json')
    hashes = {name: sha(raw(name)) for name in names}
    intent, request = read('drill-intent.json'), read('offline-request.json')
    config, staged = read('drill-config.json'), read('guest-stage-receipt.json')
    launched, launch_intent = read('drill-launch-receipt.json'), read('drill-launch-intent.json')
    need(re.fullmatch(r'full-dr-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}', intent['drill_id']), 'invalid_drill_id')
    need(re.fullmatch(r'[0-9]{3}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}', intent['source_release_id']), 'invalid_release_id')
    cfg(config)
    need('postrelease_candidate' not in config, 'unsupported_candidate_extension')
    need(hashes['closure-receipt.json'] == intent['closure_receipt_sha256'] and
         hashes['recovery-review-scope.json'] == intent['scope_file_sha256'], 'frozen_scope_drift')
    bundle = read('helper/recovery-helper-bundle.json')
    verify_recovery_bundle(HERE / 'helper', bundle)
    need(recovery_bundle_sha256(bundle) == intent['bundle_sha256'] and bundle['commit_sha'] == intent['target_commit'], 'frozen_bundle_drift')
    for name in ('full_recovery_drill.py', 'recovery_evidence.py', 'recovery_bundle.py'):
        need(sha(read_replaceable_bytes(SCRIPTS / 'release' / name)) == bundle['files'][PREFIX + 'release/' + name], 'local_formal_api_drift')
    unit = 'sub2api-' + intent['drill_id']
    need(launched['status'] == 'worker_launched' and launched['unit'] == launch_intent['unit'] == unit and
         all(launched[key] == 'true' for key in ('authorization_verified', 'probe_ready', 'plan_verified', 'drill_started')), 'launch_not_verified')
    need(all(item['drill_id'] == intent['drill_id'] for item in (request, config, staged, launched, launch_intent)), 'drill_input_identity_differs')
    need(request['release_id'] == config['release_id'] == intent['source_release_id'] and request['target_commit'] == intent['target_commit'], 'source_release_identity_differs')
    staged_hashes = {name: hashes[name] for name in ('guest-manifest.json', 'offline-request.json', 'drill-config.json')}
    need(staged['input_sha256'] == launch_intent['input_sha256'] == staged_hashes and staged['bundle_sha256'] == intent['bundle_sha256'], 'launch_input_drift')
    snapshot = read('source/source-snapshot.json')
    need(request['drill_context']['source_snapshot_sha256'] == hashes['source/source-snapshot.json'] and
         request['drill_context']['commit_sha'] == snapshot['production_current_commit_sha'] == intent['base_commit'] and
         request['pre_image_id'] == config['pre_image_id'] == snapshot['current_image_id'] == intent['production_current_image_id'], 'actual_source_snapshot_differs')
    stage = read('helper-stage.json')['remote']
    prefix = '/opt/sub2api-full-recovery-input/review-stage.' + intent['drill_id'].removeprefix('full-dr-').replace('-', '')
    need(re.fullmatch(re.escape(prefix) + r'[A-Za-z0-9]{8}', stage) and staged['helper_stage'] == stage, 'unsafe_stage_namespace')
    data = {'drill_id': intent['drill_id'], 'release_id': intent['source_release_id'], 'stage': stage,
            'target_commit': intent['target_commit'], 'base_commit': intent['base_commit'],
            'bundle_sha256': intent['bundle_sha256'], 'bundle_file_sha256': sha(raw('helper/recovery-helper-bundle.json')),
            'bundle_verifier_sha256': bundle['files'][PREFIX + 'release/recovery_bundle.py'],
            'source_snapshot_sha256': hashes['source/source-snapshot.json'], 'launch_started_at': launched['started_at'],
            'launch_receipt_sha256': hashes['drill-launch-receipt.json'],
            'result_fields': sorted(RESULT_FIELDS), 'input_sha256': staged_hashes,
            'guest_storage_policy': runpy.run_path(str(HERE / 'run.py'))['guest_storage_policy'](intent)}
    return intent, config, hashes, data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--readiness-name', default='collect-readiness.json')
    parser.add_argument('--readiness-sha256')
    args = parser.parse_args()
    intent, config, hashes, data = inputs()
    code = 'DATA=' + repr(data) + '\n' + REMOTE
    compile(code, '<collect-drill-remote>', 'exec')
    code_sha = sha(code.encode())
    if not args.execute:
        print(json.dumps({'status': 'offline_plan_only', 'drill_id': intent['drill_id'],
              'script_sha256': sha(Path(__file__).read_bytes()), 'remote_code_sha256': code_sha,
              'input_sha256': hashes, 'remote_executed': False, 'signature_issued': False}, sort_keys=True))
        return
    for name in ('run-result.json', 'measurements.json', 'collection-provenance.json', 'guest-temporary-storage.json'):
        need(not (HERE / name).exists() and not (HERE / name).is_symlink(), 'existing_collection_requires_inspection')
    proof = require_lock(intent)
    from release.ssh import SSHRunner
    runner = SSHRunner(require_environment=True)
    need(not getattr(runner, 'release_id', None), 'collector_must_not_create_remote_logs')
    issued = '/var/lib/sub2api-full-recovery-drills/' + intent['drill_id']
    runner.temp_dirs.add(('local_vm', issued))

    def inspect():
        need(require_lock(intent, runner) == proof, 'collector_holder_changed')
        result = runner.run_with_input('local_vm', 'python3 -X utf8 -I -S -B -', {'collection'}, code.encode(), timeout=180)
        observed = parse(result.values['collection'].encode())
        need(observed['status'] == 'terminal_measured_unsigned', 'remote_collection_blocked:' + observed.get('reason_code', 'unknown'))
        need(observed['boot_id_sha256'] == sha((proof['boot_id'] + '\n').encode()), 'collector_boot_changed')
        need(observed['drill_id'] == intent['drill_id'] and observed['bundle_sha256'] == intent['bundle_sha256'] and
             observed['target_commit'] == intent['target_commit'] and observed['release_id'] == intent['source_release_id'], 'remote_collection_identity_differs')
        return observed
    if args.readiness_sha256:
        need(re.fullmatch(r'collect-readiness-[0-9]{4}\.json', args.readiness_name), 'collect_readiness_name_invalid')
        readiness_raw = raw(args.readiness_name)
        need(sha(readiness_raw) == args.readiness_sha256, 'collect_readiness_changed')
        readiness = parse(readiness_raw)
        need(readiness['schema'] == 1 and readiness['status'] == 'ready' and
             readiness['drill_id'] == intent['drill_id'] and
             readiness['target_commit'] == intent['target_commit'] and
             readiness['proof_boot_id'] == proof['boot_id'] and
             readiness['remote_code_sha256'] == code_sha and
             readiness['retryable'] is False and
             readiness['observation']['status'] == 'terminal_measured_unsigned' and
             readiness['observation']['drill_id'] == intent['drill_id'] and
             readiness['observation']['boot_id_sha256'] == sha((proof['boot_id'] + '\n').encode()) and
             readiness['observation']['files']['launch-confirmed.json']['sha256'] == data['launch_receipt_sha256'],
             'collect_readiness_not_ready')
        before = readiness['observation']
    else:
        before = inspect()
    staging = HERE / ('.collect-' + uuid.uuid4().hex + '.partial')
    staging.mkdir(mode=0o700)
    downloaded = {}
    receipt_names = ['run-result.json', 'measurements.json']
    if data['guest_storage_policy']:
        receipt_names.append('guest-temporary-storage.json')
    for name in receipt_names:
        runner.download_file('local_vm', issued + '/' + name, staging / name)
        safe_file(staging / name)
        data_raw = read_replaceable_bytes(staging / name, max_bytes=MAX_BYTES)
        expected = before['files'][name]
        need(len(data_raw) == expected['bytes'] and sha(data_raw) == expected['sha256'], 'downloaded_receipt_digest_differs')
        downloaded[name] = data_raw
    after = inspect()
    need(before['files'] == after['files'] and before['boot_id_sha256'] == after['boot_id_sha256'], 'remote_receipts_or_boot_changed')
    run, measured = parse(downloaded['run-result.json']), parse(downloaded['measurements.json'])
    need(set(run) == RESULT_FIELDS and run['status'] == 'measured' and run['drill_id'] == intent['drill_id'] and
         run['measurements_sha256'] == sha(downloaded['measurements.json']), 'local_run_result_differs')
    need(measured['drill_id'] == intent['drill_id'] and measured['recovery_helper_bundle_sha256'] == intent['bundle_sha256'], 'local_measurement_identity_differs')
    need(all(measured['source'][key] == config[key] for key in ('artifact_sha256', 'release_id', 'pre_image_id', 'approved_identity_sha256', 'approved_recipient_sha256')), 'local_source_differs')
    validate_measurements(measured['measurements'], measured)
    need(require_lock(intent, runner) == proof, 'collector_holder_changed')
    for name, contents in downloaded.items():
        write_new(name, contents)
    provenance = {'schema': 1, 'status': 'collected_unsigned_measurements', 'drill_id': intent['drill_id'],
                  'target_commit': intent['target_commit'], 'bundle_sha256': intent['bundle_sha256'],
                  'script_sha256': sha(Path(__file__).read_bytes()), 'remote_code_sha256': code_sha,
                  'input_sha256': hashes, 'remote_before': before, 'remote_after': after,
                  'downloaded_sha256': {name: sha(value) for name, value in downloaded.items()},
                  'collected_at': int(time.time()), 'signature_issued': False, 'signed_review': 'pending'}
    write_new('collection-provenance.json', canonical(provenance) + b'\n')
    print(json.dumps({'status': provenance['status'], 'drill_id': intent['drill_id'],
          'downloaded_sha256': provenance['downloaded_sha256'], 'provenance_sha256': sha(raw('collection-provenance.json')),
          'unit_basis': after['unit_after']['basis'], 'signed_review': 'pending'}, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()

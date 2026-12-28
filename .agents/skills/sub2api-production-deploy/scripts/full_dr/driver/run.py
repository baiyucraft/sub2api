"""Offline reference verification, final freeze and one-shot live phase dispatcher."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import stat
import subprocess
import sys
import time

P = Path(__file__).resolve().parent
ROOT = P.parents[3]
PACKAGE_ROOT = P.parent
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
BINDING = runpy.run_path(str(SCRIPTS / 'full_dr/binding.py'))
MANIFEST_SHA256 = os.environ.get('SUB2API_FULL_DR_MANIFEST_SHA256')
if MANIFEST_SHA256 is None and __name__ != '__main__':
    MANIFEST_SHA256 = BINDING['digest'](BINDING['original'](PACKAGE_ROOT / 'source-manifest.json'))
MANIFEST = BINDING['verify_run'](P, MANIFEST_SHA256)
PROFILE = MANIFEST['profile']
TARGET = MANIFEST['target_commit']
if __name__ == '__main__' and sys.argv[1:2] not in (
    ['observe'], ['observe-exports'], ['observe-archive-layout'], ['observe-vm-capacity'], ['validate-inputs'], ['freeze'],
):
    BINDING['verify_frozen'](P, MANIFEST, MANIFEST_SHA256)
ACTIVE = runpy.run_path(str(P / 'active-source.py'))
BASE = ACTIVE['COMMIT']
IMAGE = ACTIVE['IMAGE']
EPISODE_FILE = 'episode-pins.json'
SNAPSHOT_FILE = 'production-observation.json'
IDENTITY_FILE = ACTIVE['IDENTITY_FILE']
EXPORT_LENGTHS = 'production-export-lengths.json'
ARCHIVE_LAYOUT = 'production-archive-layout.json'
ARCHIVE_METER_LINUX = 'archive-meter-linux.json'
EPISODE_DIGESTS = (
    'scope_file_sha256', 'helper_bundle_sha256', 'production_snapshot_sha256',
    'production_observation_file_sha256', 'active_pin_sha256','production_export_lengths_sha256',
    'production_archive_layout_sha256','archive_meter_linux_sha256','source_manifest_sha256',
)
DRIVER_REVIEW = 'followup-driver-independent-review.json'
TRANSFER_REVIEW = 'source-transfer-independent-review.json'
GUEST_STORAGE_POLICY = 'guest-private-temporary-storage-v1'
GUEST_STORAGE_TEST_REPORT = 'guest-storage-linux-tests.json'
GUEST_STORAGE_TEST_OUTPUT = 'guest-storage-linux-tests.log'
GUEST_STORAGE_ASSET_PROOF = 'guest-storage-asset-bridge.json'
GUEST_STORAGE_CHECKS = {
    'full_linux_filesystem_tests', 'same_mount_and_exclusive_root_owned_source',
    'no_overwrite_and_byte_identity', 'inventory_removed_before_formal_restore',
    'interruption_resume_and_failed_receipts', 'outer_local_and_production_artifacts_unchanged',
    'guest_and_host_boot_namespace_binding', 'synchronous_before_restore_capacity_guard',
}
GUEST_STORAGE_ASSETS={'.agents/skills/sub2api-production-deploy/scripts/'+name for name in (
    'release/full_recovery_drill.py','release/full_recovery_guest.py','release/full_recovery_source.py',
    'maintenance/release/recovery-isolation.sh','maintenance/release/restore.sh',
    'maintenance/release/full-recovery-capture.sh')}
STEPS = {
    'preflight': ('capture-current-source.py','--preflight'),
    'hold': ('hold-locks.py','--execute'),
    'capture': ('capture-current-source.py',),
    'probe': ('source-transfer.py','probe'),
    'download': ('source-transfer.py','download'),
    'export': ('source-transfer.py','export-images'),
    'upload': ('source-transfer.py','upload'),
    'helper': ('stage-helper.py',),
    'runtime': ('prepare-runtime.py',),
    'inputs': ('make-drill-inputs.py',),
    'stage': ('stage-drill.py','--execute'),
    'launch': ('launch-drill.py','--execute'),
    'monitor': ('monitor-guest.py','--watch'),
    'collect': ('collect-drill-result.py','--execute'),
    'clock': ('clock-proof.py','--execute'),
    'sign': ('sign-drill-result.py','--execute'),
}
ONCE = tuple(name for name in STEPS if name not in ('preflight','hold','monitor'))
CONTROL = ('release','abort','retain')
RECOVER = 'reconcile-launch'
RECONCILE_RELEASE = 'reconcile-release'
FLAGS = ('-X','utf8','-I','-S','-B')


def need(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def canonical(value):
    return json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def raw(name):
    path = P/name
    need(path.is_relative_to(P) and '..' not in path.parts and path.resolve(strict=True)==path,'linked_or_external_input')
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and not getattr(info,'st_file_attributes',0)&0x400
         and 0 < info.st_size <= 64*1024*1024,'unsafe_input')
    if path.name.casefold() in ('locks-status.json','vm-lifecycle.json'):
        # A concurrent replace can change the pathname's size after lstat. Read one open snapshot.
        from release.atomic import read_replaceable_bytes
        data=read_replaceable_bytes(path,max_bytes=8192 if path.name.casefold()=='locks-status.json' else 16384)
        need(data,'empty_live_snapshot')
        return data
    data = path.read_bytes()
    need(len(data)==info.st_size,'short_input')
    return data


def parse(data):
    def unique(items):
        result = dict(items)
        need(len(result)==len(items),'duplicate_json_key')
        return result
    value = json.loads(data,object_pairs_hook=unique,parse_constant=lambda _: need(False,'invalid_number'))
    need(isinstance(value,dict),'object_required')
    return value


def read(name):
    return parse(raw(name))


def holder_status():
    return read('locks-status.json')


def sha(name):
    return digest(raw(name))


def save(name,value):
    data = value if isinstance(value,bytes) else canonical(value)
    with (P/name).open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    need(raw(name)==data,'failed_readback')


def git(*args):
    return subprocess.check_output(['git','--no-optional-locks',*args],cwd=ROOT).decode().strip()


def pins():
    return {item.name:sha(item.name) for item in sorted(P.glob('*.py'))}


def review_module():
    return runpy.run_path(str(P/'independent-review-offline.py'))


def hex_string(value, length):
    return isinstance(value,str) and re.fullmatch(f'[0-9a-f]{{{length}}}',value) is not None


def verify_source_manifest(expected):
    need(expected == MANIFEST_SHA256, 'source_manifest_pin_differs')
    need(BINDING['verify_run'](P, expected) == MANIFEST, 'source_manifest_changed')
    return expected


def check_target_directory(target):
    need(target == TARGET and P.name.startswith(f'run-{target[:12]}-r'), 'run_target_differs')
    BINDING['run_paths'](P)


def observation_directory(path):
    output=path.absolute()
    expected=PACKAGE_ROOT/('observation-'+P.name.removeprefix('run-'))
    need(output==expected and output.resolve(strict=True)==output and output.is_dir(),
         'dedicated_observation_directory_required')
    return output


def clean(target, *, pushed=False):
    check_target_directory(target)
    BINDING['verify_target'](target, PROFILE)


def episode():
    document=read(EPISODE_FILE)
    need(set(document)=={'schema','profile','base_commit','target_commit','production_current_image_id',*EPISODE_DIGESTS}
         and type(document['schema']) is int and document['schema']==1 and document['profile']==PROFILE
         and document['base_commit']==BASE and document['production_current_image_id']==IMAGE
         and all(hex_string(document[field],64) for field in EPISODE_DIGESTS),'invalid_episode_pins')
    need(ACTIVE['PIN'] is not None and sha(IDENTITY_FILE)==document['active_pin_sha256'],'active_pin_drift')
    need(sha(EXPORT_LENGTHS)==document['production_export_lengths_sha256'],'export_lengths_drift')
    need(sha(ARCHIVE_LAYOUT)==document['production_archive_layout_sha256'],'archive_layout_drift')
    need(sha(ARCHIVE_METER_LINUX)==document['archive_meter_linux_sha256'],'archive_meter_linux_drift')
    verify_source_manifest(document['source_manifest_sha256'])
    check_target_directory(document['target_commit'])
    return document


def raw_external(path):
    path=path.absolute()
    need(not path.is_relative_to(P) and path.resolve(strict=True)==path,'external_input_path_required')
    info=path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and not getattr(info,'st_file_attributes',0)&0x400
         and 0<info.st_size<=64*1024*1024,'unsafe_external_input')
    data=path.read_bytes()
    need(len(data)==info.st_size,'external_input_size_differs')
    return data


def external_input(path, expected):
    data=raw_external(path)
    need(digest(data)==expected,'external_input_digest_differs')
    return data


def validate_export_measurement(value, identity, target, *, max_age_seconds=None):
    engine=value.get('engine')
    need(set(value)=={'schema','target_commit','source_release_id','identity','images','units','observed_at',
                     'engine','storage_before','storage_after','export_argv','network_output'}
         and type(value['schema']) is int and value['schema']==1 and value['identity']==identity
         and value['target_commit']==target and value['source_release_id']==ACTIVE['RELEASE_ID']
         and value['network_output']=='allowlisted_counts_only' and value['export_argv']==['docker','save','--','<image-id>']
         and type(value['observed_at']) is int,'export_measurement_schema')
    if max_age_seconds is not None:
        need(0<=int(time.time())-value['observed_at']<=max_age_seconds,'export_length_observation_expired')
    need(isinstance(engine,dict) and set(engine)=={'id_sha256','version','driver','driver_status_sha256','docker_root','architecture'}
         and all(hex_string(engine[name],64) for name in ('id_sha256','driver_status_sha256'))
         and engine['docker_root']=='/var/lib/docker' and engine['architecture']=='x86_64'
         and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+',engine['version']) and engine['driver'] in ('overlayfs','overlay2'),
         'export_measurement_engine')
    paths=['/var/lib/docker','/var/lib/containerd','/var/lib/docker/tmp','/tmp']
    storage=value['storage_before']+value['storage_after']
    need([row['path'] for row in storage]==paths*2 and len({(row['device'],row['block']) for row in storage})==1
         and all(set(row)=={'path','block','device','free_bytes','free_inodes'} and
                 all(type(row[key]) is int and row[key]>0 for key in ('block','device','free_bytes','free_inodes'))
                 and not row['block']&(row['block']-1) for row in storage),'export_measurement_storage')
    images,units=value['images'],value['units']
    need([row['role'] for row in images]==['app','postgres','redis'] and images[0]['image_id']==identity['image_id']
         and all(set(row)=={'role','image_id','image_size_bytes','archive_bytes','platform'}
                 and row['platform']=='linux/amd64' and row['image_id'].startswith('sha256:')
                 and hex_string(row['image_id'][7:],64) and all(type(row[key]) is int and row[key]>0
                 for key in ('archive_bytes','image_size_bytes')) for row in images)
         and [row['name'] for row in units]==['sub2api-backup.service','sub2api-backup.timer']
         and all(set(row)=={'name','bytes'} and type(row['bytes']) is int and 0<row['bytes']<=4*1024**2 for row in units),
         'export_measurement_inventory')
    return value


def validate_scope(data, snapshot_bytes, document):
    from release import recovery_evidence as evidence
    from release.capacity_policy import commit_capacity_v1
    from release.cli import _classify_recovery
    from release.migration_planner import discover_migration_catalog, plan_migrations
    from release.production_snapshot import snapshot_sha256
    from release.profiles import get_profile

    target=document['target_commit']
    need(commit_capacity_v1(target),'final_signed_capacity_policy_required')
    capture_asset='.agents/skills/sub2api-production-deploy/scripts/maintenance/release/full-recovery-capture.sh'
    capture_program=git('show',target+':'+capture_asset)
    need(all(marker in capture_program for marker in ('full-dr-capture-v1','CAPTURE_CAPACITY_REQUIRED_INODES',
         'capacity_recheck')),'final_capture_lock_capacity_contract_required')
    need(digest(data)==document['scope_file_sha256'] and
         digest(snapshot_bytes)==document['production_observation_file_sha256'],'episode_input_bytes_differ')
    snapshot=parse(snapshot_bytes)
    need(set(snapshot)=={'production_current_commit_sha','current_image_id','schema_migrations'}
         and snapshot['production_current_commit_sha']==BASE and snapshot['current_image_id']==IMAGE
         and isinstance(snapshot['schema_migrations'],list),'unexpected_production_snapshot')
    rows=snapshot['schema_migrations']
    need(rows and all(isinstance(row,dict) and set(row)=={'filename','checksum'} and
         isinstance(row['filename'],str) and hex_string(row['checksum'],64) for row in rows)
         and len({row['filename'] for row in rows})==len(rows),'invalid_schema_migration_observation')
    need(snapshot_sha256(snapshot)==document['production_snapshot_sha256'],'native_snapshot_digest_differs')

    wrapper=parse(data)
    need(set(wrapper)=={'scope','report','production_current_image_id'}
         and wrapper['production_current_image_id']==IMAGE,'unexpected_scope_wrapper')
    report,scope=wrapper['report'],wrapper['scope']
    need(report==evidence.original_report(report) and report['target_commit']==scope['target_commit']==target
         and report['base_commit']==scope['base_commit']==BASE
         and report['mode']=='full' and 'recovery_change_requires_review' in report['reason_codes']
         and scope['recovery_helper_bundle_sha256']==document['helper_bundle_sha256']
         and digest(canonical(report))==scope['classification_sha256'],'full_classification_base_or_helper_differs')
    catalog=discover_migration_catalog(ROOT,target)
    plan=plan_migrations(catalog,rows)
    need(plan['existing_checksums_verified'],'production_migration_history_requires_reconciliation')
    need(get_profile(PROFILE)['name']==PROFILE and _classify_recovery(target,snapshot,catalog,'auto')==report
         and evidence.derive_expected_scope(ROOT,report)==scope,'native_classification_scope_or_helper_differs')
    return wrapper


def observe(args):
    """Read one current native production snapshot into a private local directory."""
    need(args.observe_production_readonly and not args.execute and args.observation_dir,
         'explicit_readonly_observation_required')
    target=args.commit
    clean(target,pushed=True)
    output=observation_directory(args.observation_dir)
    private_root=PACKAGE_ROOT.resolve(strict=True)
    need(output!=private_root and output.is_relative_to(private_root) and output.resolve(strict=True)==output
         and not output.is_relative_to(P) and output.is_dir() and not any(output.iterdir()),
         'new_private_observation_directory_required')
    from release.cli import _classify_recovery
    from release.migration_planner import discover_migration_catalog
    from release.production_snapshot import decode_snapshot, snapshot_script, snapshot_sha256
    from release.recovery_evidence import derive_expected_scope
    from release.ssh import SSHRunner

    runner=SSHRunner(require_environment=True)
    need(not any(getattr(runner,key,None) for key in ('event_log_path','release_id','deployment_mode')),
         'production_observe_requires_no_remote_logs')
    ACTIVE['verify_origin'](ROOT,BASE,IMAGE)
    identity=ACTIVE['confirm'](runner)
    recorded=runner.run_with_input('racknerd','bash -s',{'snapshot_b64'},snapshot_script().encode(),timeout=90).values
    snapshot=decode_snapshot(recorded['snapshot_b64'])
    need(snapshot['production_current_commit_sha']==BASE and snapshot['current_image_id']==IMAGE,
         'observed_active_source_differs')
    need(ACTIVE['confirm'](runner)==identity,'observed_active_slot_changed')
    report=_classify_recovery(target,snapshot,discover_migration_catalog(ROOT,target),'auto')
    scope=derive_expected_scope(ROOT,report)
    scope_bytes=canonical({'report':report,'scope':scope,'production_current_image_id':IMAGE})
    snapshot_bytes=canonical(snapshot)
    document={'target_commit':target,'scope_file_sha256':digest(scope_bytes),
              'helper_bundle_sha256':scope['recovery_helper_bundle_sha256'],
              'production_snapshot_sha256':snapshot_sha256(snapshot),
              'production_observation_file_sha256':digest(snapshot_bytes),
              'active_pin_sha256':digest(canonical(identity))}
    validate_scope(scope_bytes,snapshot_bytes,document)
    clean(target,pushed=True)
    for name,data in ((SNAPSHOT_FILE,snapshot_bytes),('recovery-review-scope.json',scope_bytes),
                      (IDENTITY_FILE,canonical(identity))):
        with (output/name).open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        need(external_input(output/name,digest(data))==data,'observation_readback_failed')
    print(json.dumps({'status':'readonly_observation_saved','profile':PROFILE,**document},sort_keys=True))


def observe_exports(args):
    need(args.observe_production_readonly and not args.execute and args.observation_dir,'readonly_export_scan_required')
    clean(args.commit,pushed=True)
    output=observation_directory(args.observation_dir)
    private_root=PACKAGE_ROOT.resolve(strict=True)
    need(output.parent==private_root and output.resolve(strict=True)==output and output.is_dir()
         and not os.path.lexists(output/'production-export-lengths.json'),'export_observation_output_invalid')
    from release.ssh import SSHRunner
    runner=SSHRunner(require_environment=True)
    need(not any(getattr(runner,key,None) for key in ('event_log_path','release_id','deployment_mode')),'export_observe_requires_no_remote_logs')
    identity=ACTIVE['confirm'](runner)
    need(canonical(identity)==(output/IDENTITY_FILE).read_bytes(),'export_slot_differs')
    script=r'''
def capture(args):
    return subprocess.check_output(args,text=True,timeout=180).strip()
initial=observe()
def engine():
    value=json.loads(capture(['docker','info','--format','[{{json .ID}},{{json .ServerVersion}},{{json .Driver}},{{json .DriverStatus}},{{json .DockerRootDir}},{{json .Architecture}}]']))
    check(len(value)==6 and all(isinstance(value[index],str) and value[index] for index in (0,1,2,4,5)))
    root=Path(value[4]);containerd=Path('/var/lib/containerd');docker_tmp=root/'tmp'
    paths=(root,containerd,docker_tmp,Path('/tmp'))
    check(all(path.resolve(strict=True)==path and path.is_dir() for path in paths))
    observations=[]
    for path in paths:
        fs=os.statvfs(path)
        observations.append({'path':str(path),'device':path.stat().st_dev,'block':fs.f_frsize,
                             'free_bytes':fs.f_bavail*fs.f_frsize,'free_inodes':fs.f_favail})
    check(len({row['device'] for row in observations})==1 and min(row['free_bytes'] for row in observations)>2*1024**3)
    identity={'id_sha256':hashlib.sha256(value[0].encode()).hexdigest(),'version':value[1],'driver':value[2],
              'driver_status_sha256':hashlib.sha256(json.dumps(value[3],sort_keys=True).encode()).hexdigest(),
              'docker_root':value[4],'architecture':value[5]}
    return identity,observations
engine_before,storage_before=engine()
images=[]
for role,container in [('app',initial['active_app']['container']),('postgres','sub2api-postgres'),('redis','sub2api-redis')]:
    image=capture(['docker','container','inspect','--format','{{.Image}}','--',container])
    check(re.fullmatch(r'sha256:[0-9a-f]{64}',image))
    size=capture(['docker','image','inspect','--format','{{.Size}}','--',image])
    platform=capture(['docker','image','inspect','--format','{{.Os}}/{{.Architecture}}','--',image])
    length=capture(['bash','-o','pipefail','-c','timeout 120 docker save -- "$1" | wc -c','image-export-count',image])
    check(re.fullmatch('[1-9][0-9]*',size) and re.fullmatch('[1-9][0-9]*',length) and re.fullmatch('[a-z0-9]+/[a-z0-9]+',platform))
    check(capture(['docker','container','inspect','--format','{{.Image}}','--',container])==image)
    images.append({'role':role,'image_id':image,'image_size_bytes':int(size),'archive_bytes':int(length),'platform':platform})
units=[]
for unit in ('sub2api-backup.service','sub2api-backup.timer'):
    path=capture(['systemctl','show','-p','FragmentPath','--value',unit])
    file=Path(path); info=file.lstat()
    check(file.is_absolute() and file.resolve(strict=True)==file and stat.S_ISREG(info.st_mode)
          and info.st_uid==0 and info.st_nlink==1 and 0<info.st_size<=4*1024**2)
    units.append({'name':unit,'bytes':info.st_size})
check(initial==observe())
engine_after,storage_after=engine()
check(engine_after==engine_before and all(a['path']==b['path'] and a['device']==b['device'] and a['block']==b['block']
                                          for a,b in zip(storage_before,storage_after)))
value={'images':images,'units':units,'identity':initial,'observed_at':int(__import__('time').time()),
       'engine':engine_before,'storage_before':storage_before,'storage_after':storage_after,
       'export_argv':['docker','save','--','<image-id>'],'network_output':'allowlisted_counts_only'}
print('export_lengths='+json.dumps(value,sort_keys=True,separators=(',',':')))
'''
    result=runner.run_with_input('racknerd','python3 -X utf8 -I -S -B -',{'export_lengths'},
                                 (ACTIVE['REMOTE']+script).encode(),timeout=450)
    value=parse(result.values['export_lengths'].encode())
    need(value['identity']==identity==ACTIVE['confirm'](runner),'export_identity_changed')
    value.update(schema=1,target_commit=args.commit,source_release_id=ACTIVE['RELEASE_ID'])
    validate_export_measurement(value,identity,args.commit,max_age_seconds=300)
    with (output/'production-export-lengths.json').open('xb') as stream:
        stream.write(canonical(value));stream.flush();os.fsync(stream.fileno())
    print(json.dumps(value,sort_keys=True))


def validate_archive_layout(value, identity, target, *, max_age_seconds=None):
    policy=runpy.run_path(str(P/'capacity-policy.py'))
    need(set(value)=={'schema','target_commit','source_release_id','identity','samples','limits','age','config_window',
                      'boot_sha256','device','allocation_unit','available_bytes','free_inodes','observed_at'}
         and value['schema']==2 and value['target_commit']==target and value['identity']==identity
         and value['source_release_id']==ACTIVE['RELEASE_ID'] and hex_string(value['boot_sha256'],64)
         and all(type(value[key]) is int and value[key]>0 for key in ('device','allocation_unit',
             'available_bytes','free_inodes','observed_at')) and value['available_bytes']%value['allocation_unit']==0,
         'archive_layout_observation_invalid')
    policy['allocated'](0,value['allocation_unit'])
    need(value['limits']==policy['archive_layout_limits'](value['samples']),'archive_layout_limits_invalid')
    window=value['config_window']
    policy['config_window_rows'](window)
    need(value['samples']==[row['layout'] for row in window['samples']]
         and 0<=value['observed_at']-window['finished_ns']//10**9<=15,'archive_config_window_binding_invalid')
    age=value['age']
    need(set(age)=={'path','sha256','device','inode'} and age['path'] in ('/usr/bin/age','/usr/local/bin/age')
         and hex_string(age['sha256'],64) and all(type(age[key]) is int and age[key]>0 for key in ('device','inode')),
         'archive_layout_age_identity_invalid')
    if max_age_seconds is not None:
        need(0<=int(time.time())-value['observed_at']<=max_age_seconds,'archive_layout_observation_expired')
    return value


def archive_meter_linux_matches(value, target):
    fixture = runpy.run_path(str(SCRIPTS / 'full_dr/vm-meter-check.py'))
    policy = runpy.run_path(str(P / 'capacity-policy.py'))
    meter = '\n'.join(policy[key] for key in ('STREAM_ALLOCATION_SOURCE', 'ARCHIVE_METER_SOURCE'))
    payload = fixture['fixture_payload'](target, ACTIVE['RELEASE_ID'], meter,
                                         policy['ARCHIVE_LAYOUT_GROUPS'], MANIFEST_SHA256)
    return target == TARGET and BINDING['archive_meter_matches'](
        value, P, MANIFEST, MANIFEST_SHA256, meter, payload, now=int(time.time()),
        expected_rejections=fixture['EXPECTED_REJECTIONS'],
    )


def observe_archive_layout(args):
    need(args.observe_production_readonly and not args.execute and args.observation_dir,'readonly_archive_layout_required')
    clean(args.commit,pushed=True)
    output=observation_directory(args.observation_dir)
    private_root=PACKAGE_ROOT.resolve(strict=True)
    need(output.parent==private_root and output.resolve(strict=True)==output and output.is_dir()
         and not os.path.lexists(output/ARCHIVE_LAYOUT),'archive_layout_output_invalid')
    from release.ssh import SSHRunner
    runner=SSHRunner(require_environment=True)
    need(not any(getattr(runner,key,None) for key in ('event_log_path','release_id','deployment_mode')),
         'archive_layout_requires_no_remote_logs')
    identity=ACTIVE['confirm'](runner)
    need(canonical(identity)==(output/IDENTITY_FILE).read_bytes(),'archive_layout_slot_differs')
    policy=runpy.run_path(str(P/'capacity-policy.py'))
    remote=r'''
import shutil,time
initial=observe()
def age_identity():
    path=Path(shutil.which('age') or '/nonexistent')
    info=path.lstat()
    check(str(path) in ('/usr/bin/age','/usr/local/bin/age') and path.resolve(strict=True)==path
          and stat.S_ISREG(info.st_mode) and info.st_uid==0 and info.st_gid==0 and info.st_nlink==1
          and info.st_mode&0o022==0 and info.st_mode&0o100 and 0<info.st_size<=32*1024**2)
    return {'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
            'device':info.st_dev,'inode':info.st_ino}
age=age_identity()
window,(boot,device,block)=observe_config_window()
check(observe()==initial and age_identity()==age)
path=Path('/opt/sub2api');fs=os.statvfs(path)
check((boot,device,block)==(hashlib.sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest(),
                           path.stat().st_dev,fs.f_frsize))
value={'identity':initial,'samples':[row['layout'] for row in window['samples']],'config_window':window,'age':age,
       'device':device,'allocation_unit':block,'available_bytes':fs.f_bavail*block,'free_inodes':fs.f_favail,'boot_sha256':boot,
       'observed_at':int(time.time())}
print('archive_layout='+json.dumps(value,sort_keys=True,separators=(',',':')))
'''
    code=ACTIVE['REMOTE']+policy['CONFIG_ACCOUNTING_SOURCE']+remote
    result=runner.run_with_input('racknerd','python3 -X utf8 -I -S -B -',{'archive_layout'},code.encode(),timeout=150).values
    value=parse(result['archive_layout'].encode())
    need(value['identity']==identity==ACTIVE['confirm'](runner),'archive_layout_identity_changed')
    value.update(schema=2,target_commit=args.commit,source_release_id=ACTIVE['RELEASE_ID'],
                 limits=policy['archive_layout_limits'](value['samples']))
    validate_archive_layout(value,identity,args.commit,max_age_seconds=300)
    with (output/ARCHIVE_LAYOUT).open('xb') as stream:
        stream.write(canonical(value));stream.flush();os.fsync(stream.fileno())
    print(json.dumps(value,sort_keys=True))


def observe_vm_capacity(args):
    need(args.observe_vm_readonly and not args.observe_production_readonly and not args.execute and args.observation_dir,
         'explicit_vm_capacity_observation_required')
    clean(args.commit,pushed=True)
    output=observation_directory(args.observation_dir)
    private_root=PACKAGE_ROOT.resolve(strict=True)
    path=output/'vm-capacity-observation.json'
    need(output.parent==private_root and output.resolve(strict=True)==output and output.is_dir()
         and not os.path.lexists(path),'vm_capacity_observation_output_invalid')
    from release.ssh import SSHRunner
    runner=SSHRunner(require_environment=True)
    need(not any(getattr(runner,key,None) for key in ('event_log_path','release_id','deployment_mode')),
         'vm_capacity_observe_requires_no_remote_logs')
    locks=runpy.run_path(str(P/'hold-locks.py'))
    value={'schema':1,'target_commit':args.commit,'source_release_id':ACTIVE['RELEASE_ID'],
           **locks['read_vm_capacity_sample'](runner),'observed_at':int(time.time()),
           'probe_sha256':digest(locks['vm_sample_script']().encode())}
    with path.open('xb') as stream:
        stream.write(canonical(value));stream.flush();os.fsync(stream.fileno())
    print(json.dumps(value,sort_keys=True))


def workload(args):
    document=episode()
    capture=runpy.run_path(str(P/'capture-current-source.py'))
    payload=capture['readonly_workload_payload']()
    proof=digest(payload)
    if args.phase=='workload-plan':
        need(not args.execute and not args.observation_dir and not args.observe_production_readonly,'workload_plan_is_offline')
        print(json.dumps({'probe_sha256':proof,'source_manifest_sha256':document['source_manifest_sha256'],
                          'intent_sha256':sha('drill-intent.json'),'phase_source_pins_sha256':sha('phase-sources.json')},sort_keys=True))
        return
    need(args.observe_production_readonly and not args.execute and args.observation_dir
         and args.workload_sha256==proof,'readonly_workload_requires_pinned_payload')
    output=observation_directory(args.observation_dir)
    need(output.parent==PACKAGE_ROOT and output.resolve(strict=True)==output and output.is_dir()
         and not output.is_relative_to(P),'workload_observation_directory_required')
    file=output/'production-workload-observation.json'
    need(not os.path.lexists(file),'workload_already_observed')
    from release.ssh import SSHRunner
    runner=SSHRunner(require_environment=True)
    need(not any(getattr(runner,key,None) for key in ('event_log_path','release_id','deployment_mode')),
         'workload_observation_requires_no_remote_logs')
    fields=capture['CAPACITY_FIELDS']
    raw=runner.run_with_input('racknerd','bash -s',fields,payload,timeout=1250).values
    layout=read(ARCHIVE_LAYOUT)
    need(parse(raw['production_identity'].encode())==ACTIVE['PIN']
         and (int(raw['production_device']),int(raw['production_block_bytes']),raw['capacity_boot_sha256'])==
             (layout['device'],layout['allocation_unit'],layout['boot_sha256']),'workload_identity_changed')
    need(capture['verified_peaks'](raw),'production_workload_derived_fields_changed')
    value={**raw,'production_identity':ACTIVE['PIN'],'probe_sha256':proof,'schema':1,'target_commit':TARGET,
           'source_release_id':ACTIVE['RELEASE_ID'],'intent_sha256':sha('drill-intent.json'),
           'phase_source_pins_sha256':sha('phase-sources.json'),'archive_layout_sha256':sha(ARCHIVE_LAYOUT),
           'export_lengths_sha256':sha(EXPORT_LENGTHS),'source_manifest_sha256':document['source_manifest_sha256']}
    with file.open('xb') as stream:
        stream.write(canonical(value));stream.flush();os.fsync(stream.fileno())
    print(json.dumps(value,sort_keys=True))


def freeze(args):
    target=args.commit
    required=(args.scope_sha256,args.helper_sha256,args.snapshot_sha256,args.snapshot_file_sha256,
              args.active_pin_sha256,args.export_lengths_sha256,args.archive_layout_sha256,args.archive_meter_linux_sha256,
              args.source_manifest_sha256)
    need(args.scope and args.snapshot and args.active_pin and args.export_lengths and args.archive_layout and args.archive_meter_linux and
         all(hex_string(value,64) for value in required),'final_inputs_required')
    clean(target,pushed=True)
    verify_source_manifest(args.source_manifest_sha256)
    observation=observation_directory(args.scope.parent)
    expected={'scope':'recovery-review-scope.json','snapshot':SNAPSHOT_FILE,'active_pin':IDENTITY_FILE,
              'export_lengths':EXPORT_LENGTHS,'archive_layout':ARCHIVE_LAYOUT}
    need(all(getattr(args,key).absolute()==observation/name for key,name in expected.items()),
         'freeze_observation_inputs_cross_run')
    need(args.archive_meter_linux == observation / ARCHIVE_METER_LINUX, 'archive_meter_report_cross_run')
    files=pins()
    need(set(files)==set(review_module()['DRIVER_FILES'])=={entry.name for entry in P.iterdir()},
         'empty_new_package_with_reviewed_sources_required')
    document={'schema':1,'profile':PROFILE,'base_commit':BASE,'target_commit':target,
              'production_current_image_id':IMAGE,**dict(zip(EPISODE_DIGESTS,required,strict=True))}
    scope_bytes=external_input(args.scope,args.scope_sha256)
    snapshot_bytes=external_input(args.snapshot,args.snapshot_file_sha256)
    identity_bytes=external_input(args.active_pin,args.active_pin_sha256)
    identity=ACTIVE['validate_pin'](parse(identity_bytes))
    export_bytes=external_input(args.export_lengths,args.export_lengths_sha256)
    export=validate_export_measurement(parse(export_bytes),identity,target,max_age_seconds=7200)
    layout_bytes=external_input(args.archive_layout,args.archive_layout_sha256)
    layout=validate_archive_layout(parse(layout_bytes),identity,target,max_age_seconds=7200)
    linux_bytes=external_input(args.archive_meter_linux,args.archive_meter_linux_sha256)
    linux=parse(linux_bytes)
    need(archive_meter_linux_matches(linux,target),'archive_meter_linux_evidence_invalid')
    reviewer=review_module()
    sources = {name: external_input(PACKAGE_ROOT / name, MANIFEST[key])
               for name, key in BINDING['OWNER_FILES'].items()}
    reviewer['validate_owner_authorization'](sources[reviewer['OWNER_SOURCE']], sources[reviewer['OWNER_ITEM']])
    guest_files = guest_storage_inputs(observation, target)
    need((layout['device'],layout['allocation_unit'])==(export['storage_after'][0]['device'],export['storage_after'][0]['block']),
         'production_observation_storage_differs')
    need(canonical(identity)==identity_bytes,'active_pin_requires_canonical_bytes')
    wrapper=validate_scope(scope_bytes,snapshot_bytes,document)
    ACTIVE['verify_origin'](ROOT,BASE,IMAGE)
    clean(target,pushed=True)
    if args.phase=='validate-inputs':
        print(json.dumps({'status':'validated_inputs','profile':PROFILE,'target':target,
              'episode_pins_sha256':digest(canonical(document)),'source_count':len(files),
              'source_set_sha256':digest(canonical(files)),'execution_authorized':False},sort_keys=True))
        return
    for name, evidence_bytes in guest_files.items():
        save(name, evidence_bytes)
    save(EPISODE_FILE,document)
    save(SNAPSHOT_FILE,snapshot_bytes)
    save(IDENTITY_FILE,identity_bytes)
    save(EXPORT_LENGTHS,export_bytes)
    save(ARCHIVE_LAYOUT,layout_bytes)
    save(ARCHIVE_METER_LINUX,linux_bytes)
    save('recovery-review-scope.json',scope_bytes)
    save('classification.json',wrapper['report'])
    save('phase-sources.json',{'schema':1,'type':'full-dr-phase-source-pins','profile':PROFILE,
         'production_identity':identity,
         'deployment_mode':'downtime','target_commit':target,'base_commit':BASE,
         **{field:document[field] for field in EPISODE_DIGESTS},
         'episode_pins_sha256':sha(EPISODE_FILE),'copied_prior_evidence':False,'files':files})
    subprocess.run([sys.executable,*FLAGS,str(P/'prepare-closure.py'),'--profile',PROFILE],cwd=ROOT,check=True)
    intent=read('drill-intent.json')
    for name in (reviewer['OWNER_SOURCE'], reviewer['OWNER_ITEM']):
        save(name, sources[name])
    save('user-authorization.txt',reviewer['authorization_record'](
        raw('drill-intent.json'),sources[reviewer['OWNER_SOURCE']],sources[reviewer['OWNER_ITEM']]))
    clean(target,pushed=True)
    print(json.dumps(review_material(intent,identity=identity),sort_keys=True))


def review_material(intent, *, identity=None):
    active = identity if identity is not None else ACTIVE['PIN']
    document=episode() if identity is None else read(EPISODE_FILE)
    pins_doc=read('phase-sources.json')
    report=read('classification.json')
    wrapper=read('recovery-review-scope.json')
    closure=read('closure-receipt.json')
    reviewer=review_module()
    need(raw('user-authorization.txt')==reviewer['authorization_record'](
        raw('drill-intent.json'),raw(reviewer['OWNER_SOURCE']),raw(reviewer['OWNER_ITEM'])),
        'frozen_owner_authorization_differs')
    need(report==wrapper['report'] and report['mode']=='full' and pins_doc['files']==pins()
         and pins_doc['profile']==intent['profile']==PROFILE and pins_doc['deployment_mode']=='downtime'
         and report['target_commit']==pins_doc['target_commit']==intent['target_commit']==closure['target_commit']==document['target_commit']
         and report['base_commit']==pins_doc['base_commit']==intent['base_commit']==closure['base_commit']==BASE
         and sha('phase-sources.json')==intent['phase_source_pins_sha256']
         and sha(EPISODE_FILE)==pins_doc['episode_pins_sha256']
         and sha(SNAPSHOT_FILE)==document['production_observation_file_sha256']
         and sha(IDENTITY_FILE)==document['active_pin_sha256']
         and sha(EXPORT_LENGTHS)==document['production_export_lengths_sha256']
         and sha(ARCHIVE_LAYOUT)==document['production_archive_layout_sha256']
         and sha(ARCHIVE_METER_LINUX)==document['archive_meter_linux_sha256']
         and all(pins_doc[field]==document[field] for field in EPISODE_DIGESTS)
         and sha('recovery-review-scope.json')==intent['scope_file_sha256']==pins_doc['scope_file_sha256']==closure['scope_file_sha256']
         and digest(canonical(wrapper['scope']))==intent['scope_sha256']==closure['scope_sha256']
         and sha('classification.json')==closure['classification_file_sha256']==closure['classification_sha256']
         and sha('closure-receipt.json')==intent['closure_receipt_sha256']
         and intent['production_current_image_id']==wrapper['production_current_image_id']==IMAGE
         and pins_doc['production_snapshot_sha256']==intent['production_snapshot_sha256']
         and canonical(pins_doc['production_identity'])==canonical(intent['production_identity'])==canonical(active)
         and intent['bundle_sha256']==pins_doc['helper_bundle_sha256']==closure['helper_bundle_sha256']==wrapper['scope']['recovery_helper_bundle_sha256'],
         'frozen_scope_or_driver_drift')
    measured=validate_export_measurement(read(EXPORT_LENGTHS),active,intent['target_commit'])
    block=measured['storage_after'][0]['block']
    capacity=runpy.run_path(str(P/'capacity-policy.py'))
    transport=capacity['SFTP_CONTRACT']
    need(digest((SCRIPTS/'release/ssh.py').read_bytes())==transport['ssh_py_sha256'],'managed_sftp_contract_changed')
    streams=capacity['production_export_plan'](measured,block)
    allocation={'policy':capacity['STREAM_POLICY'],'device':measured['storage_after'][0]['device'],
                'allocation_unit':block,'write_window_bytes':capacity['STREAM_WRITE_BYTES'],
                'streams':streams,'initial_write_peak_bytes':capacity['export_write_budget'](streams,block,new_directory=True),
                'archive_allocation_meter_source_sha256':digest((capacity['STREAM_ALLOCATION_SOURCE']+'\n'+capacity['ARCHIVE_METER_SOURCE']).encode()),
                'production_reserve_bytes':capacity['PRODUCTION_FIXED_BYTES'],
                'offsite_reserve_bytes':capacity['OFFSITE_FIXED_BYTES'],'vm_post_peak_bytes':capacity['VM_POST_PEAK_BYTES']}
    layout=validate_archive_layout(read(ARCHIVE_LAYOUT),active,intent['target_commit'])
    config_basis=capacity['config_sizing'](layout['config_window'],layout['config_window'],layout['limits'])
    return {'schema':1,'profile':PROFILE,'deployment_mode':'downtime','target_commit':intent['target_commit'],
            'stream_allocation':allocation,
            'sftp_contract':transport,
            'config_accounting':{'program_sha256':digest(capacity['CONFIG_ACCOUNTING_SOURCE'].encode()),
                                 'layout_sha256':document['production_archive_layout_sha256'],'frozen_basis':config_basis,
                                 'growth_envelope':capacity['frozen_config_growth'](layout)},
            'source_manifest_sha256':document['source_manifest_sha256'],
            'production_identity':active,
            'active_pin_sha256':document['active_pin_sha256'],
            'production_current_image_id':IMAGE,'production_snapshot_sha256':document['production_snapshot_sha256'],
            'episode_pins_sha256':pins_doc['episode_pins_sha256'],
            'production_observation_file_sha256':document['production_observation_file_sha256'],
            'production_export_lengths_sha256':document['production_export_lengths_sha256'],
            'production_archive_layout_sha256':document['production_archive_layout_sha256'],
            'archive_meter_linux_sha256':document['archive_meter_linux_sha256'],
            'base_commit':BASE,'drill_id':intent['drill_id'],'source_release_id':intent['source_release_id'],
            'reviewed_files':pins_doc['files'],'phase_source_pins_sha256':sha('phase-sources.json'),
            'scope_file_sha256':sha('recovery-review-scope.json'),'scope_sha256':intent['scope_sha256'],
            'scope_inventory_count':len(wrapper['scope']['inventory']),'classification_file_sha256':sha('classification.json'),
            'classification_sha256':closure['classification_sha256'],'closure_receipt_sha256':sha('closure-receipt.json'),
            'intent_sha256':sha('drill-intent.json'),'helper_bundle_sha256':intent['bundle_sha256'],
            'authorization_sha256':sha('user-authorization.txt')}


def capacity_admission(intent, *, fresh=False, offline_fixture=False):
    work=PACKAGE_ROOT/('work-'+P.name.removeprefix('run-'))
    observation=PACKAGE_ROOT/('observation-'+P.name.removeprefix('run-'))
    need(os.path.lexists(work/'offline-only.json')==offline_fixture,'offline_fixture_no_execution_admission')
    source_raw=raw_external(work/'capacity-source.json')
    budget_raw=raw_external(work/'budget.json')
    source,budget=parse(source_raw),parse(budget_raw)
    keys=('schema','source_mode','phase','target_commit','source_release_id','offline_fixture','device','vm_boot',
          'required_bytes','source_manifest_sha256')
    status='offline_fixture_only' if offline_fixture else 'pending_independent_preview_review'
    need(budget=={**{key:source[key] for key in keys},'capacity_source_sha256':digest(source_raw)}
         and source['status']==status and source['offline_fixture'] is offline_fixture
         and source['phase']=='before_capture' and source['target_commit']==intent['target_commit']
         and source['drill_id']==intent['drill_id'] and source['capture_release_id']==intent['source_release_id']
         and source['intent_sha256']==sha('drill-intent.json')
         and source['phase_source_pins_sha256']==sha('phase-sources.json')
         and source['source_manifest_sha256']==episode()['source_manifest_sha256']
         and parse(external_input(work/'review-material.json',source['review_material_sha256']))==review_material(intent),
         'production_capacity_pair_binding_invalid')
    workload=parse(external_input(observation/'production-workload-observation.json',source['workload_sha256']))
    vm=parse(external_input(observation/'vm-capacity-observation.json',source['vm_observation_sha256']))
    layout=validate_archive_layout(read(ARCHIVE_LAYOUT),ACTIVE['PIN'],intent['target_commit'])
    measured=validate_export_measurement(read(EXPORT_LENGTHS),ACTIVE['PIN'],intent['target_commit'])
    cap=runpy.run_path(str(P/'capacity-policy.py'))
    plan=cap['growth_admission'](workload,measured,layout,sha(ARCHIVE_LAYOUT))
    payload=runpy.run_path(str(P/'capture-current-source.py'))['readonly_workload_payload'](fresh=False)
    locks=runpy.run_path(str(P/'hold-locks.py'))
    beginning=(int(workload['capacity_observed_at']),vm['observed_at'],layout['observed_at'],measured['observed_at'])
    need(workload['probe_sha256']==digest(payload) and workload['production_identity']==ACTIVE['PIN']
         and workload['source_release_id']==vm['source_release_id']==source['source_release_id']==ACTIVE['RELEASE_ID']
         and workload['target_commit']==vm['target_commit']==TARGET
         and workload['intent_sha256']==source['intent_sha256']
         and workload['phase_source_pins_sha256']==source['phase_source_pins_sha256']
         and workload['source_manifest_sha256']==source['source_manifest_sha256']
         and workload['archive_layout_sha256']==sha(ARCHIVE_LAYOUT) and workload['export_lengths_sha256']==sha(EXPORT_LENGTHS)
         and (vm['boot_id'],vm['vm_device'],vm['vm_block_bytes'])==(source['vm_boot'],source['device'],source['vm_block'])
         and hex_string(vm['vm_seed_sha256'],64)
         and vm['probe_sha256']==digest(locks['vm_sample_script']().encode())
         and source['observations_expire_at']==min(beginning)+7200
         and (not fresh or all(0<=int(time.time())-stamp<=7200 for stamp in beginning))
         and source['growth_admission']==plan,'production_capacity_source_unproven')
    for key,storage in (('vm_conservative',None),('vm_compact_requires_independent_approval',GUEST_STORAGE_POLICY)):
        expected=locks['capacity_components'](workload,'before_capture',0,dict(vm,guest_storage_policy=storage),
                                              preview_admission=plan)
        need(source[key]==expected,'approved_vm_peak_changed')
    local=source['local_filesystem']
    unit=local['allocation_unit']
    local_need=cap['controller_capture_need'](measured,plan,layout['allocation_unit'],unit)
    need(source['required_bytes']==source['vm_conservative']['vm_required_bytes']
         and source['vm_required_inodes']==source['vm_conservative']['vm_required_inodes']
         and source['vm_available_bytes']==vm['vm_free_bytes'] and source['vm_available_inodes']==vm['vm_free_inodes']
         and source['production_required_bytes']==cap['PRODUCTION_FIXED_BYTES']+
             max(plan['capture_peak_bytes'],plan['export_peak_bytes'])
         and source['production_free_bytes']==int(workload['capacity_available_min_bytes'])
         and source['production_required_inodes']==plan['required_inodes']
         and source['production_available_inodes']==int(workload['capacity_available_min_inodes'])
         and source['local_required_bytes']==local_need and source['local_allocation_unit']==unit
         and source['local_available_bytes']==local['available_bytes']>=local_need
         and source['sftp_contract']==cap['SFTP_CONTRACT']
         and (local['free_inodes'] is None or local['free_inodes']>=16)
         and source['offsite_reserve_bytes']==cap['OFFSITE_FIXED_BYTES'] and source['offsite_actual_recheck_required'] is True,
         'approved_disk_peak_changed')
    return source,{'capacity_source_sha256':digest(source_raw),'budget_sha256':digest(budget_raw)}


def reviewed_driver(intent):
    material=review_material(intent)
    _,budget_binding=capacity_admission(intent)
    material['capacity_admission']=budget_binding
    driver,transfer=read(DRIVER_REVIEW),read(TRANSFER_REVIEW)
    reviewer = review_module()
    material_sha256 = digest(canonical(material))
    for row in (driver, transfer):
        need(all(canonical(row.get(k)) == canonical(v) for k, v in material.items())
             and row['independent'] is True and row['decision'] == 'approve'
             and row['owner_scope_reviewed'] is True
             and row['role'] == 'independent-reviewer' and row['reviewer'] == reviewer['reviewer']()
             and row['material_sha256'] == material_sha256, 'independent_review_binding_differs')
    need(driver['type']=='full-dr-driver-review' and transfer['type']=='full-dr-source-transfer-review'
         and driver['reviewer']==transfer['reviewer'] and transfer['driver_review_sha256']==sha(DRIVER_REVIEW)
         and transfer['source_transfer_sha256']==sha('source-transfer.py') and
         set(transfer['checks'])==reviewer['SOURCE_TRANSFER_CHECKS'] and
         all(v is True for v in transfer['checks'].values()),'independent_source_review_required')
    guest_storage_policy(intent,transfer)
    return digest(canonical([sha(DRIVER_REVIEW),sha(TRANSFER_REVIEW)]))


def reviewed_post_inputs(intent):
    from release.full_recovery_authorization import _approval
    names=('review-post-approval.json','review-post-v3-findings.json','measurements.json')
    inputs={name:raw(name) for name in names}
    hashes={name:digest(data) for name,data in inputs.items()}
    approval=_approval(parse(inputs[names[0]]),now=int(time.time()))
    findings=parse(inputs[names[1]])
    request=read('offline-request.json')
    need(approval['findings_sha256']==hashes[names[1]] and approval['receipt_sha256']==hashes[names[2]] and
         findings['reviewer']==approval['reviewer']==request['reviewer']==read(DRIVER_REVIEW)['reviewer'] and
         findings['audit_id']==approval['audit_id']==request['audit_id'] and
         approval['user_authorization_sha256']==request['user_authorization_sha256']==sha('user-authorization.txt') and
         findings['drill_id']==intent['drill_id'] and findings['target_commit']==intent['target_commit'] and
         findings['formal_measurements_approved'] is True and
         findings['clock_boundary_review']['proof_sha256']==sha('clock-proof.json') and
         findings['checks'] and all(value is True for value in findings['checks'].values()) and
         all(sha(name)==value for name,value in findings['input_sha256'].items()),'post_review_or_clock_changed')
    return inputs,hashes


def guest_storage_inputs(observation, target):
    report_sha256 = MANIFEST['guest_storage_report_sha256']
    names = (GUEST_STORAGE_TEST_REPORT, GUEST_STORAGE_TEST_OUTPUT, GUEST_STORAGE_ASSET_PROOF)
    if report_sha256 is None:
        need(not any(os.path.lexists(observation / name) for name in names), 'unbound_guest_storage_evidence')
        return {}
    report_raw = external_input(observation / GUEST_STORAGE_TEST_REPORT, report_sha256)
    report = parse(report_raw)
    log = external_input(observation / GUEST_STORAGE_TEST_OUTPUT, report['guest_storage_linux_tests_log_sha256'])
    need(linux_test_evidence_matches(report, digest(log), target), 'guest_storage_linux_tests_unproven')
    bridge_raw = raw_external(observation / GUEST_STORAGE_ASSET_PROOF)
    bridge = parse(bridge_raw)
    need(bridge['target_commit'] == target and bridge['test_report_sha256'] == report_sha256
         and bridge['test_log_sha256'] == digest(log)
         and bridge['fixture_capsule_sha256'] == report['fixture_capsule_sha256'], 'linux_asset_bridge_differs')
    return dict(zip(names, (report_raw, log, bridge_raw), strict=True))


def guest_storage_policy(intent, transfer=None):
    """The conservative budget is the default for older and unreviewed collectors."""
    if transfer is None:
        transfer=read(TRANSFER_REVIEW)
    approval=transfer.get('guest_storage_policy')
    if approval is None:
        return None
    need(isinstance(approval,dict) and set(approval)=={
         'policy','target_commit','helper_bundle_sha256','assets','linux_test_report_sha256','linux_asset_proof_sha256','checks'}
         and approval['policy']==GUEST_STORAGE_POLICY and approval['target_commit']==intent['target_commit']
         and approval['helper_bundle_sha256']==intent['bundle_sha256']
         and set(approval['checks'])==GUEST_STORAGE_CHECKS
         and all(value is True for value in approval['checks'].values()),'guest_storage_review_invalid')
    report=read(GUEST_STORAGE_TEST_REPORT)
    need(sha(GUEST_STORAGE_TEST_REPORT)==approval['linux_test_report_sha256']==MANIFEST['guest_storage_report_sha256']
         and linux_test_evidence_matches(report,sha(GUEST_STORAGE_TEST_OUTPUT),intent['target_commit']),
         'guest_storage_linux_tests_unproven')
    bundle=read('helper/recovery-helper-bundle.json')
    inventory=bundle['files']
    assets=approval['assets']
    bridge=read(GUEST_STORAGE_ASSET_PROOF)
    need(sha(GUEST_STORAGE_ASSET_PROOF)==approval['linux_asset_proof_sha256']
         and bridge['target_commit']==intent['target_commit'] and bridge['helper_bundle_sha256']==intent['bundle_sha256']
         and bridge['test_report_sha256']==approval['linux_test_report_sha256']
         and bridge['test_log_sha256']==report['guest_storage_linux_tests_log_sha256']
         and bridge['fixture_capsule_sha256']==report['fixture_capsule_sha256'] and bridge['assets']==assets
         and all(hex_string(bridge[key],64) for key in ('archive_sha256','archive_members_sha256')),
         'linux_asset_bridge_differs')
    need(isinstance(assets,dict) and GUEST_STORAGE_ASSETS==set(assets)
         and all(path in inventory and inventory[path]==digest_ and hex_string(digest_,64)
                 for path,digest_ in assets.items())
         and all(inventory[path]==checksum for path,checksum in report['tested_asset_sha256'].items() if path in inventory),
         'guest_storage_helper_bytes_differ')
    from release.recovery_bundle import recovery_bundle_sha256,verify_recovery_bundle
    need(recovery_bundle_sha256(bundle)==intent['bundle_sha256'],'guest_storage_bundle_drift')
    verify_recovery_bundle(P/'helper',bundle)
    return GUEST_STORAGE_POLICY


def linux_test_evidence_matches(report, log_sha, target):
    native=report['guest_budget']['fixture_native_storage']
    mounts=native['different_mount']
    same=native['same_mount']['receipt']
    guard=native['pre_restore_statvfs_fixture']
    capture=report['capture_budget']['fixture_locked_recheck']
    commands=report['commands']
    critical_nodes={'test_kernel_move_preserves_inode_and_external_copy',
                    'test_ciphertext_move_rejects_without_mutating_source[existing]',
                    'test_ciphertext_move_rejects_without_mutating_source[different_mount]',
                    'test_restore_keeps_formal_checkpoints_and_reads_inventory_before_removal',
                    'test_guest_restore_capacity_checks_current_allocation_and_exact_floor',
                    'test_capture_reads_real_filesystem_under_backup_lock',
                    'test_capture_rejects_one_block_short_and_one_inode_short'}
    required_tested_assets={'.agents/skills/sub2api-production-deploy/scripts/'+name for name in (
        'release/full_recovery_drill.py','maintenance/release/full-recovery-capture.sh')}
    return (report['schema']==1 and report['commit']==native['commit']==target and report['isolated_only'] is True
            and report['formal_helper_bundle_sha256'] is None and report['formal_budget_admission']=='pending_independent_live_measurements'
            and report['guest_storage_linux_tests_log_sha256']==report['artifact_sha256']['run.log']==log_sha
            and len(commands)==4 and {row['phase'] for row in commands}=={'collect','run','historical-rotator','native'}
            and all(row['argv'] and type(row['exit']) is int and row['exit']==0 for row in commands)
            and native['system']=='Linux' and native['boot_id']==report['vm_boot_id'] and bool(native['kernel'])
            and native['mount_namespace_inode']!=native['pid1_mount_namespace_inode']
            and mounts['source_fs']['device']==mounts['destination_fs']['device']
            and mounts['source_fs']['mount_id']!=mounts['destination_fs']['mount_id']
            and mounts['source_preserved']['sha256']==same['sha256']
            and native['existing_target']['errno']==17 and native['existing_target']['source_preserved']['sha256']==same['sha256']
            and native['existing_target']['destination_preserved']['sha256']!=same['sha256']
            and same['source_inode']==same['destination_inode'] and same['source_absent'] is True
            and native['inventory_before_restore_fixture']['absent'] is True
            and guard['state_free_bytes_before_restore']>=guard['state_required_bytes_before_restore']
            and guard['rejected_required_bytes']>guard['state_required_bytes_before_restore']
            and capture['policy']=='full-dr-capture-v1' and capture['reserve_bytes']==1073741824
            and required_tested_assets<=set(report['tested_asset_sha256'])
            and not report['skipped_nodes']
            and critical_nodes<={node.rsplit('::',1)[-1] for node in report['passed_nodes']})


def phase_state(intent):
    key=sha('drill-intent.json')
    reconciled=os.path.lexists(P/'launch-reconciled.json')
    if reconciled:
        need(os.path.lexists(P/'phase-launch-start.json'),'orphan_launch_reconciliation')
    for index,name in enumerate(ONCE):
        start=f'phase-{name}-start.json'
        end=f'phase-{name}-exit.json'
        uncertain=f'phase-{name}-uncertain.json'
        later=any(os.path.lexists(P/f'phase-{after}-{tag}.json') for after in ONCE[index+1:] for tag in ('start','exit','uncertain'))
        if not os.path.lexists(P/start):
            need(not later and not os.path.lexists(P/end) and not os.path.lexists(P/uncertain),'orphan_or_out_of_order_receipt')
            return name,None
        need(read(start)=={'phase':name,'intent_sha256':key,'drill_id':intent['drill_id']},'phase_start_differs')
        if os.path.lexists(P/uncertain):
            need(name=='launch' and not os.path.lexists(P/end) and (reconciled or not later),'uncertain_phase_requires_launch_inspection')
            uncertain_doc=read(uncertain)
            need(set(uncertain_doc)=={'phase','start_sha256','exception','recorded_at'} and
                 uncertain_doc['phase']==name and uncertain_doc['start_sha256']==sha(start) and
                 type(uncertain_doc['exception']) is str and uncertain_doc['exception'] and
                 type(uncertain_doc['recorded_at']) is int and 0<uncertain_doc['recorded_at']<=int(time.time()) and
                 raw(uncertain)==canonical(uncertain_doc),'uncertain_receipt_differs')
            if reconciled:
                need(raw('launch-reconciled.json')==canonical(_launch_reconciliation(intent,uncertain_sha=sha(uncertain))),
                     'reconciliation_changed')
                continue
            return name,{'phase':name,'uncertain':True,'start_sha256':sha(start),
                         'failure_sha256':sha(uncertain)}
        need(os.path.lexists(P/end),'phase_running_or_uncertain')
        result=read(end)
        need(set(result)=={'start_sha256','phase','returncode','exited_at'} and type(result['exited_at']) is int
             and 0<result['exited_at']<=int(time.time()) and result['start_sha256']==sha(start)
             and result['phase']==name and type(result['returncode']) is int and raw(end)==canonical(result),
             'phase_exit_differs')
        if name=='launch' and reconciled:
            need(result['returncode']!=0 and raw('launch-reconciled.json')==canonical(_launch_reconciliation(intent,exit_sha=sha(end))),
                 'reconciliation_changed')
            continue
        if result['returncode']:
            need(not later,'phase_after_failure')
            return name,result
    return 'release',None


def validate_launch_record(intent,proof,planned,record):
    from release.full_recovery_authorization import validate_offline_approval
    names=('guest-manifest.json','offline-request.json','drill-config.json',
           'review-offline-approval.json','review-offline-findings.json')
    inputs={name:raw(name) for name in names}
    hashes={name:digest(data) for name,data in inputs.items()}
    unit='sub2api-'+intent['drill_id']
    need(set(planned)=={'schema','drill_id','unit','started_at','timeout','script_sha256','input_sha256','approval_sha256','findings_sha256'}
         and type(planned['schema']) is int and planned['schema']==1 and planned['drill_id']==intent['drill_id']
         and planned['unit']==unit and type(planned['timeout']) is int and 600<=planned['timeout']<=7200
         and type(planned['started_at']) is int and 0<planned['started_at']<=int(time.time())
         and re.fullmatch('[0-9a-f]{64}',planned['script_sha256'])
         and planned['input_sha256']=={n:hashes[n] for n in names[:3]}
         and planned['approval_sha256']==hashes[names[3]] and planned['findings_sha256']==hashes[names[4]],
         'launch_intent_or_inputs_changed')
    started=record['started_at']
    expected={'schema':1,'status':'worker_launched','drill_id':intent['drill_id'],'unit':unit,
              'vm_boot_id':proof['boot_id'],'run_binding':proof['run_binding'],'runtime_limit':planned['timeout'],
              'inputs':hashes,'started_at':started,'authorization_verified':'true','probe_ready':'true',
              'plan_verified':'true','drill_started':'true'}
    need(type(started) is int and started>0 and canonical(record)==canonical(expected)
         and proof['run_binding']==' '.join((intent['drill_id'],intent['target_commit'],intent['source_release_id'],sha('drill-intent.json'))),
         'remote_launch_record_changed')
    # A later readback proves a past launch. Never extend the original authorization.
    request=validate_offline_approval(inputs[names[1]],inputs[names[3]],inputs[names[4]],now=started)
    need(request['drill_id']==intent['drill_id'] and request['release_id']==intent['source_release_id']
         and request['target_commit']==intent['target_commit'] and request['drill_context']['commit_sha']==intent['base_commit']
         and request['recovery_helper_bundle_sha256']==intent['bundle_sha256']
         and request['pre_image_id']==intent['production_current_image_id']
         and request['guest_manifest_sha256']==hashes[names[0]]
         and parse(inputs[names[4]])['drill_config_sha256']==hashes[names[2]]
         and request['reviewer']==read(DRIVER_REVIEW)['reviewer']
         and request['user_authorization_sha256']==sha('user-authorization.txt')
         and started+planned['timeout']+60<=request['expires_at'],'launch_authorization_differs')


def _launch_reconciliation(intent,exit_sha=None,uncertain_sha=None):
    need((exit_sha is None) != (uncertain_sha is None),'reconciliation_phase_evidence_required')
    need(os.path.lexists(P/'drill-launch-intent.json') and os.path.lexists(P/'drill-launch-receipt.json'),
         'reconciliation_receipts_required')
    held=holder_status()
    proof={**held['remote'],'run_binding':held['run_binding']}
    record=read('drill-launch-receipt.json')
    validate_launch_record(intent,proof,read('drill-launch-intent.json'),record)
    need(raw('launch-confirmed.remote.json')==raw('drill-launch-receipt.json')==canonical(record),
         'missing_or_changed_remote_confirmation')
    receipt_sha=sha('drill-launch-receipt.json')
    return {'schema':1,'status':'verified_remote_launch_receipt','launch_repeated':False,
            'drill_id':intent['drill_id'],'target_commit':intent['target_commit'],
            'phase_exit_sha256':exit_sha,'phase_uncertain_sha256':uncertain_sha,
            'intent_sha256':sha('drill-launch-intent.json'),'receipt_sha256':receipt_sha,
            'remote_evidence_sha256':sha('launch-confirmed.remote.json'),'read_only':True}


def retention_reason(intent):
    name,failure=phase_state(intent)
    if failure:
        need(not failure.get('uncertain') and not (name=='launch' and os.path.lexists(P/'drill-launch-intent.json')),
             'launch_uncertain_requires_reconcile')
        return {'failed_phase':name,'failure_sha256':sha(f'phase-{name}-exit.json')}
    if name=='collect':
        status=parse(raw('guest-monitor.jsonl').splitlines()[-1])
        need(status['drill_id']==intent['drill_id'] and status['unit']['ActiveState']=='failed' and
             status['unit']['MainPID']=='0' and status['failure'] and not status['measurements_exists'],'failure_not_confirmed')
        return {'terminal_failure_sha256':sha('guest-monitor.jsonl')}
    if name in ('stage','launch'):
        request=read('offline-request.json')
        need(request['drill_id']==intent['drill_id'] and request['target_commit']==intent['target_commit']
             and type(request['expires_at']) is int and int(time.time())>request['expires_at'] and
             not os.path.lexists(P/'drill-launch-intent.json'),'unexpired_or_launch_uncertain')
        return {'expired_request_sha256':sha('offline-request.json')}
    raise RuntimeError('no_confirmed_failure_or_expiry')


@contextmanager
def only_dispatcher():
    guard=P/'.dispatching'
    guard.mkdir()
    try:
        yield
    finally:
        guard.rmdir()


def submit(action,request):
    # Publish once on Windows. The holder must never observe a partial JSON write.
    need(action in CONTROL and not any(os.path.lexists(P/f'locks-{op}.json') for op in CONTROL),
         'terminal_request_already_exists')
    save('terminal-request.pending',request)
    os.rename(P/'terminal-request.pending',P/f'locks-{action}.json')
    print(json.dumps({'status':'request_submitted_check_holder_exit','action':action}))


def save_collect_readiness(row):
    for index in range(10000):
        name=f'collect-readiness-{index:04d}.json'
        if not os.path.lexists(P/name):
            save(name,row)
            return name
    raise RuntimeError('collect_readiness_attempt_limit')


def collection_readiness(observation,intent,proof,code_sha):
    need(type(observation.get('schema')) is int and observation['schema']==1 and
         observation.get('drill_id')==intent['drill_id'] and
         observation.get('boot_id_sha256')==digest((proof['boot_id']+'\n').encode()),'collection_identity_changed')
    readiness={'schema':1,'status':observation['status'],'drill_id':intent['drill_id'],
               'target_commit':intent['target_commit'],'proof_boot_id':proof['boot_id'],
               'observed_at':int(time.time()),'observation':observation,
               'remote_code_sha256':code_sha,'retryable':False}
    if observation['status']=='blocked' and observation.get('reason_code')=='worker_not_terminal' and observation.get('error_type')=='Blocked':
        need(set(observation)=={'schema','status','reason_code','drill_id','boot_id_sha256','error_type'},'unexpected_blocked_evidence')
        readiness['status']='retryable_not_ready';readiness['retryable']=True
        return readiness
    need(observation['status']=='terminal_measured_unsigned' and observation.get('target_commit')==intent['target_commit']
         and observation.get('release_id')==intent['source_release_id'] and observation.get('bundle_sha256')==intent['bundle_sha256']
         and observation['files']['launch-confirmed.json']['sha256']==sha('drill-launch-receipt.json'),
         'not_ready_no_collection_attempted')
    readiness['status']='ready'
    return readiness


def reconcile_release(intent):
    locks=runpy.run_path(str(P/'hold-locks.py'))
    return locks['reconcile_release'](intent)


def dispatch(args):
    name=args.phase
    if not args.execute:
        print(json.dumps({'status':'offline_plan_only','phase':name,'entry':STEPS.get(name),'remote_executed':False}))
        return
    need(args.commit and args.intent_sha256 and args.review_sha256,'explicit_live_binding_required')
    if name not in ('preflight','hold','monitor'):
        with only_dispatcher():
            return run_phase(args)
    return run_phase(args)


def run_phase(args):
    name=args.phase
    clean(args.commit,pushed=True)
    intent=read('drill-intent.json')
    need(intent['target_commit']==args.commit and sha('drill-intent.json')==args.intent_sha256
         and reviewed_driver(intent)==args.review_sha256,'intent_or_reviews_differ')
    locks=runpy.run_path(str(P/'hold-locks.py'))
    locks['run_binding'](intent)
    if name==RECONCILE_RELEASE:
        print(json.dumps(locks['reconcile_release'](intent),sort_keys=True))
        return
    if name in ('preflight','hold'):
        need(not os.path.lexists(P/'locks-status.json') and not os.path.lexists(P/'vm-lifecycle.json'),'holder_already_attempted')
        closure=read('closure-receipt.json')
        need(sha('helper.tar')==closure['helper_tar_sha256'] and sha('review-objects.pack')==closure['review_objects_sha256'],
             'local_archive_changed')
    else:
        from release.ssh import SSHRunner
        runner=SSHRunner(require_environment=True)
        proof=locks['require_holder'](intent,runner)
        need(not any(os.path.lexists(P/f'locks-{op}.json') for op in CONTROL) and not os.path.lexists(P/'terminal-request.pending'),
             'terminal_request_already_exists')
        if name=='retain':
            reason=retention_reason(intent)
            locks['idle_probe'](runner,intent,name)
            submit('retain',{'intent_sha256':args.intent_sha256,'binding':proof['run_binding'],'reason':reason})
            return
        if name!='monitor': next_name,failed=phase_state(intent)
        if name=='abort':
            need(next_name=='capture' and (failed is None or
                 (failed.get('uncertain') is not True and failed.get('returncode',0)!=0)),'pre_capture_only')
            need(not any(os.path.lexists(P/f) for f in locks['SIDE_EFFECTS']),'effects_require_reconciliation')
            locks['idle_probe'](runner,intent,name)
            submit('abort',{'intent_sha256':args.intent_sha256,'binding':proof['run_binding'],
                 'failure_sha256':sha('phase-capture-exit.json') if failed else None})
            return
        if name==RECOVER:
            need(next_name=='launch' and failed and
                 (failed.get('uncertain') is True or failed.get('returncode',0)!=0), 'launch_recovery_evidence_required')
            record=runpy.run_path(str(P/'launch-drill.py'))['read_launch'](runner,intent,proof)
            if not os.path.lexists(P/'launch-confirmed.remote.json'): save('launch-confirmed.remote.json',record)
            need(raw('launch-confirmed.remote.json')==canonical(record),'remote_launch_readback_changed')
            if not os.path.lexists(P/'drill-launch-receipt.json'): save('drill-launch-receipt.json',record)
            need(read('drill-launch-receipt.json')==record,'launch_receipt_changed')
            save('launch-reconciled.json',_launch_reconciliation(
                 intent,exit_sha=sha('phase-launch-exit.json') if not failed.get('uncertain') else None,
                 uncertain_sha=failed['failure_sha256'] if failed.get('uncertain') else None))
            print(json.dumps({'status':'verified_remote_launch_receipt','launch_repeated':False}))
            return
        if name=='monitor':
            need((P/'drill-launch-intent.json').is_file(),'launch_intent_required')
        else:
            need(next_name==name and failed is None,'out_of_order_or_failed_phase')
        if name=='release':
            submit('release',{'intent_sha256':args.intent_sha256,'binding':proof['run_binding'],
                 'verification_sha256':sha('signed-verification.json')})
            return
    script,*fixed=STEPS[name]
    if name=='inputs':
        fixed.extend(['--reviewer',read(DRIVER_REVIEW)['reviewer'],'--audit-id','audit-'+secrets.token_hex(16),
                      '--user-authorization-sha256',sha('user-authorization.txt')])
    if name in ('stage','launch'):
        from release.full_recovery_drill_authorization import validate
        request=read('offline-request.json')
        now=int(time.time())
        validate(request,now=now)
        need(request['drill_id']==intent['drill_id'] and request['target_commit']==intent['target_commit'],
             'offline_request_intent_differs')
        runpy.run_path(str(P/'launch-drill.py'))['allowed_timeout'](request,int(time.time()))
    if name=='launch':
        from release.full_recovery_authorization import validate_offline_approval
        validate_offline_approval(raw('offline-request.json'),raw('review-offline-approval.json'),raw('review-offline-findings.json'),now=int(time.time()))
        need(read('offline-request.json')['reviewer']==read(DRIVER_REVIEW)['reviewer'] and
             read('offline-request.json')['user_authorization_sha256']==sha('user-authorization.txt'), 'offline_review_identity_changed')
    if name=='collect':
        collector=runpy.run_path(str(P/script))
        _,_,_,data=collector['inputs']()
        code=('DATA='+repr(data)+'\n'+collector['REMOTE']).encode()
        result=runner.run_with_input('local_vm','python3 -X utf8 -I -S -B -',{'collection'},code,timeout=180)
        observation=collector['parse'](result.values['collection'].encode())
        need(locks['require_holder'](intent,runner)==proof,'collector_holder_changed')
        readiness=collection_readiness(observation,intent,proof,digest(code))
        if readiness['retryable']:
            readiness_name=save_collect_readiness(readiness)
            print(json.dumps({'status':'retryable_not_ready','phase_started':False,
                              'reason_code':observation.get('reason_code'),'readiness':readiness_name}),flush=True)
            return
        readiness_name=save_collect_readiness(readiness)
        fixed.extend(['--readiness-name',readiness_name,'--readiness-sha256',sha(readiness_name)])
    if name=='sign':
        _,hashes=reviewed_post_inputs(intent)
        fixed.extend(['--approved-inputs-sha256',digest(canonical(hashes))])
    if name in ONCE:
        start=f'phase-{name}-start.json'
        save(start,{'phase':name,'intent_sha256':args.intent_sha256,'drill_id':intent['drill_id']})
    options={'cwd':ROOT,'creationflags':getattr(subprocess,'CREATE_NO_WINDOW',0),'stderr':subprocess.DEVNULL}
    try:
        code=subprocess.run([sys.executable,*FLAGS,str(P/script),*fixed],**options).returncode
    except BaseException as exc:
        if name in ONCE:
            save(f'phase-{name}-uncertain.json',{'phase':name,'start_sha256':sha(start),
                'exception':type(exc).__name__,'recorded_at':int(time.time())})
        raise
    if name in ONCE:
        save(f'phase-{name}-exit.json',{'phase':name,'returncode':code,'start_sha256':sha(start),'exited_at':int(time.time())})
    if code:
        print(json.dumps({'status':'blocked','phase':name,'exit_code':code,'inspect_before_any_further_action':True}))
    raise SystemExit(code)


def main():
    parser=argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    parser.add_argument('phase',choices=('observe','observe-exports','observe-archive-layout','observe-vm-capacity',
                                        'workload-plan','observe-workload',
                                        'validate-inputs','freeze','review-material','check-reviews',RECOVER,RECONCILE_RELEASE,*STEPS,*CONTROL))
    parser.add_argument('--commit')
    parser.add_argument('--profile',choices=(PROFILE,),required=True)
    parser.add_argument('--mode',choices=('downtime',),required=True)
    parser.add_argument('--scope',type=Path)
    parser.add_argument('--snapshot',type=Path)
    parser.add_argument('--active-pin',type=Path)
    parser.add_argument('--export-lengths',type=Path)
    parser.add_argument('--archive-layout',type=Path)
    parser.add_argument('--archive-meter-linux',type=Path)
    parser.add_argument('--observation-dir',type=Path)
    parser.add_argument('--observe-production-readonly',action='store_true')
    parser.add_argument('--observe-vm-readonly',action='store_true')
    for name in ('scope','helper','snapshot','snapshot-file','active-pin','export-lengths','archive-layout',
                 'archive-meter-linux','source-manifest','workload','intent','review'):
        parser.add_argument('--'+name+'-sha256')
    parser.add_argument('--execute',action='store_true')
    args=parser.parse_args()
    need(args.source_manifest_sha256 == MANIFEST_SHA256, 'source_manifest_pin_differs')
    check_target_directory(args.commit)
    if P.name.startswith('run-'):
        work=PACKAGE_ROOT/('work-'+P.name.removeprefix('run-'))
        if os.path.lexists(work/'offline-only.json'):
            need(args.phase in ('validate-inputs','freeze','review-material','workload-plan'),
                 'offline_fixture_cannot_contact_nodes_or_issue_approvals')
    if args.phase.startswith('observe'):
        clean(args.commit,pushed=True)
        verify_source_manifest(args.source_manifest_sha256)
    if args.phase in ('workload-plan','observe-workload'):
        clean(args.commit,pushed=True)
        return workload(args)
    if args.phase=='observe-vm-capacity':
        return observe_vm_capacity(args)
    need(not args.observe_vm_readonly,'vm_observation_flag_requires_vm_observe')
    if args.phase=='observe':
        return observe(args)
    if args.phase=='observe-exports':
        return observe_exports(args)
    if args.phase=='observe-archive-layout':
        return observe_archive_layout(args)
    need(not args.observe_production_readonly and not args.observation_dir,'observation_flags_require_observe')
    if args.phase in ('validate-inputs','freeze','review-material','check-reviews'):
        need(not args.execute,'offline_command_only')
        if args.phase in ('validate-inputs','freeze'):
            return freeze(args)
        intent=read('drill-intent.json')
        if args.phase=='review-material':
            print(json.dumps(review_material(intent),sort_keys=True))
        else:
            print(json.dumps({'review_sha256':reviewed_driver(intent),'intent_sha256':sha('drill-intent.json')}))
        return
    dispatch(args)


if __name__=='__main__':
    main()

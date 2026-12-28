"""Transfer one freshly captured source within its reserved production and VM directories."""

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import string
import runpy
import secrets
import shlex
import stat
import time

ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release.atomic import read_replaceable_bytes
from release.production_snapshot import snapshot_script, decode_snapshot, snapshot_sha256
from release.ssh import SSHRunner

P = Path(__file__).resolve().parent
OUT = P / 'source'
ROLES = ('app', 'postgres', 'redis')
UNITS = ('sub2api-backup.service', 'sub2api-backup.timer')
VM_BASE = '/opt/sub2api-full-recovery-input'
CAPTURE_BASE = '/opt/sub2api/releases'
CAPTURE_PATTERN = re.escape(CAPTURE_BASE) + r'/full-dr-capture\.[A-Za-z0-9]{8}'
SHA = r'[0-9a-f]{64}'
RELEASE = r'[1-9][0-9]{0,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}'
BOOTSTRAP = runpy.run_path(str(P / 'hold-locks.py'))
ACTIVE = BOOTSTRAP['DRIVER']['ACTIVE']
CAPACITY = runpy.run_path(str(P / 'capacity-policy.py'))
PRODUCTION_EXPORT_LOCKS = r'''
hold_export_lock() {
    local path=$1 number=$2 identity
    test -f "$path"
    test ! -L "$path"
    identity=$(stat -c '%d:%i:%u:%g:%a:%h' -- "$path")
    case "$identity" in *:0:0:600:1|*:0:0:644:1) ;; *) return 1 ;; esac
    if [[ "$number" == 8 ]]; then exec 8<"$path"; else exec 9<"$path"; fi
    test "$(stat -Lc '%d:%i:%u:%g:%a:%h' "/proc/self/fd/$number")" = "$identity"
    flock -xn "$number"
    test "$(stat -c '%d:%i:%u:%g:%a:%h' -- "$path")" = "$identity"
}
hold_export_lock /run/lock/sub2api-production-release.lock 8
hold_export_lock /run/lock/sub2api-backup-global.lock 9
'''
WRITER_FAILURES = ('stream_filesystem_changed', 'stream_plan_invalid', 'stream_initial_capacity_unavailable',
                   'stream_write_budget_exhausted', 'stream_short_write', 'stream_pending_allocation_invalid',
                   'stream_intermediate_allocation_invalid',
                   'stream_terminal_allocation_invalid', 'stream_io_failed', 'stream_writer_failed')
BOUNDED_EXPORT = CAPACITY['STREAM_ALLOCATION_SOURCE'] + f'\nWRITER_FAILURES={WRITER_FAILURES!r}\n' + r'''
import json,sys
try:
    value=write_bounded_stream(sys.argv[1],sys.stdin.buffer,*map(int,sys.argv[2:]),lambda:None)
except Exception as error:
    reason=str(error) if type(error) is RuntimeError and str(error) in WRITER_FAILURES else (
        'stream_io_failed' if isinstance(error,OSError) else 'stream_writer_failed')
    print('archive_writer='+reason)
    print('archive_allocation=')
    raise SystemExit(1) from None
print('archive_writer=ok')
print('archive_allocation='+json.dumps(value,separators=(',',':'),sort_keys=True))
'''
require_holder = BOOTSTRAP['require_holder']
q = shlex.quote


def need(value, reason):
    if not value:
        raise RuntimeError(reason)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def read(path):
    return json.loads(read_replaceable_bytes(path, max_bytes=1024 * 1024))


def digest(path):
    need(path.is_file() and not path.is_symlink() and path.resolve() == path, 'unsafe_local_input')
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def file_identity(record):
    return (type(record.get('bytes')) is int and record['bytes'] > 0
            and matches(SHA, record.get('sha256')))


def write(name, data):
    path = OUT / name
    raw = json.dumps(data, sort_keys=True, separators=(',', ':')).encode() + b'\n'
    with path.open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def suffix():
    return ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))


def create_capture_stage(ssh, intent, proof, *, fresh, guard):
    need(require_holder(intent, ssh) == proof, 'capture_holder_changed')
    remote = CAPTURE_BASE + '/full-dr-capture.' + suffix()
    need(matches(CAPTURE_PATTERN, remote), 'capture_directory_invalid')
    binding = {'drill_id': intent['drill_id'], 'release_id': intent['source_release_id'],
             'target_commit': intent['target_commit'], 'intent_sha256': proof['run_binding'].split()[-1],
             'vm_boot_id': proof['boot_id']}
    content = proof['run_binding'] + ' ' + proof['boot_id'] + ' ' + remote
    stage_check = production_stage_check(remote, content)
    marker = q(remote + '/.capture-run')
    script = ('set -Eeuo pipefail\nset -o noclobber\numask 077\n' + f'''test "$(id -u)" = 0
test "$(realpath -e -- {CAPTURE_BASE})" = {CAPTURE_BASE}
test -d {CAPTURE_BASE}
test "$(stat -c %u -- {CAPTURE_BASE})" = 0
''' + absent(CAPTURE_BASE + '/.active-release') + absent(remote) + guard + f'''mkdir -m 700 -- {q(remote)}
''' + private_dir(remote) + f'''printf '%s\\n' {q(content)} > {marker}
chmod 400 -- {marker}
''' + stage_check + "printf 'capture_bound=true\\n'")
    api = BOOTSTRAP['DRIVER']
    planned = {'schema': 1, 'remote_dir': remote, **binding, 'create_script_sha256': api['digest'](script.encode()),
             'marker_sha256': api['digest']((content + '\n').encode())}
    fresh()
    api['save']('capture-intent.json', planned)
    need(require_holder(intent, ssh) == proof and api['read']('capture-intent.json') == planned, 'capture_plan_changed')
    fresh()
    result = ssh.run('racknerd', script, {'capture_bound'})
    need(result.values == {'capture_bound': 'true'} and require_holder(intent, ssh) == proof, 'capture_creation_uncertain')
    need(api['read']('capture-intent.json') == planned, 'capture_plan_changed')
    api['save']('capture-stage.json', {'schema': 1, 'remote_dir': remote, 'capture_intent_sha256': api['sha']('capture-intent.json'),
                'marker_sha256': planned['marker_sha256'], 'capture_bound': True, **binding})
    ssh.temp_dirs.add(('racknerd', remote))
    return remote, binding, stage_check


def capture_inputs():
    intent, requested, session, completed, receipt, execution, snapshot = (
        read(P / name) for name in (
            'drill-intent.json', 'capture-intent.json', 'session.json', 'capture-completed.json',
            'capture-receipt.json', 'capture-execution.json', 'source-snapshot.json')
    )
    scope = read(P / 'recovery-review-scope.json')
    need(all(ACTIVE['exact'](item.get('production_identity'), ACTIVE['PIN']) for item in (completed, intent))
         and ACTIVE['exact'](json.loads(execution['production_identity']), ACTIVE['PIN']), 'capture_active_identity_differs')
    planned, target, base, image = (intent[k] for k in (
        'source_release_id', 'target_commit', 'base_commit', 'production_current_image_id'))
    drill = intent['drill_id']
    need(matches(r'full-dr-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', drill)
         and matches(r'[0-9a-f]{40}', target) and matches(r'[0-9a-f]{40}', base)
         and matches('sha256:' + SHA, image) and matches(RELEASE, planned)
         and planned.startswith(intent['profile'] + '-' + target[:12] + '-'), 'capture_run_identity_invalid')
    need(digest(P / 'recovery-review-scope.json') == intent['scope_file_sha256']
         and scope['report']['target_commit'] == target and scope['report']['base_commit'] == base
         and scope['production_current_image_id'] == image, 'capture_scope_differs')
    need(all(item['schema'] == 1 and item['drill_id'] == drill and item['release_id'] == planned
             for item in (requested, session, completed)) and requested['target_commit'] == session['target_commit'] == target
         and session['base_commit'] == base and session['pre_image_id'] == image
         and session['bundle_sha256'] == intent['bundle_sha256'], 'capture_run_differs')
    remote = requested['remote_dir']
    stage = read(P / 'capture-stage.json')
    need(matches(CAPTURE_PATTERN, remote) and stage['capture_bound'] is True
         and completed['capture_remote_dir'] == stage['remote_dir'] == remote
         and stage['capture_intent_sha256'] == digest(P / 'capture-intent.json')
         and completed['capture_stage_sha256'] == digest(P / 'capture-stage.json')
         and stage['marker_sha256'] == requested['marker_sha256']
         and all(stage[k] == requested[k] == completed[k] for k in ('drill_id', 'release_id', 'target_commit', 'intent_sha256', 'vm_boot_id')),
         'capture_directory_invalid')
    stamp = receipt['captured_at']
    need(matches(r'[0-9]{8}T[0-9]{6}Z', stamp), 'capture_timestamp_invalid')
    captured = int(datetime.datetime.strptime(stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=datetime.timezone.utc).timestamp())
    artifact = remote + '/sub2api-' + stamp + '.tar.age'
    receipt_path = remote + '/' + planned + '-capture-receipt.json'
    content = {'bytes': receipt['artifact_bytes'], 'sha256': receipt['artifact_sha256']}
    need(intent['created_at'] <= session['created_at'] <= captured <= int(time.time())
         and receipt['schema'] == 1 and receipt['release_id'] == planned
         and receipt['kind'] == 'encrypted-production-baseline-capture' and receipt['capture_purpose'] == 'pre_gate'
         and receipt['cross_store_writes_frozen'] is False and receipt['captured_image_id'] == receipt['pre_switch_image_id'] == image
         and completed['production_switch_performed'] is False and completed['artifact_path'] == artifact
         and file_identity(content) and all(item['artifact_sha256'] == content['sha256'] and item['artifact_bytes'] == content['bytes']
                                            for item in (completed, receipt)), 'capture_receipt_differs')
    snapshot_sha = digest(P / 'source-snapshot.json')
    need(snapshot_sha256(snapshot) == intent['production_snapshot_sha256'], 'production_snapshot_drift')
    need(execution['capture_exit'] == '0' and execution['capture_status'] == 'verified'
         and execution['capture_receipt'] == receipt_path and execution['artifact_sha256'] == content['sha256']
         and execution['artifact_bytes'] == str(content['bytes']) and execution['production_current_commit_sha'] == base
         and execution['production_current_image_id'] == image and snapshot['production_current_commit_sha'] == base
         and snapshot['current_image_id'] == image and completed['source_snapshot_sha256'] == snapshot_sha,
         'capture_execution_differs')
    capture = {'remote': remote, 'artifact': artifact, 'receipt': receipt_path, 'receipt_sha': digest(P / 'capture-receipt.json'),
             'base': base, 'image': image, 'content': content, 'snapshot': snapshot, 'snapshot_sha': snapshot_sha}
    return intent, capture


def validate_metadata(value, capture):
    for key, path, sha in (
        ('artifact', capture['artifact'], capture['content']['sha256']),
        ('capture_receipt', capture['receipt'], capture['receipt_sha']),
    ):
        record = value[key]
        need(file_identity(record) and record['path'] == path and record['sha256'] == sha
             and record['mode'] in ('0o400', '0o600') and record['uid'] == record['gid'] == 0, 'source_metadata_file_differs')
    need(value['artifact']['bytes'] == capture['content']['bytes'], 'source_artifact_size_differs')
    need(capture['base'] == ACTIVE['COMMIT'] and capture['image'] == ACTIVE['IMAGE'], 'source_active_baseline_differs')
    ACTIVE['validate_meta'](value)
    images = value['images']
    need(isinstance(images, list) and [r['role'] for r in images] == list(ROLES), 'source_image_roles_differ')
    need(all(set(r) == {'role', 'image_id', 'image_size_bytes'} and matches('sha256:' + SHA, r['image_id'])
             and type(r['image_size_bytes']) is int and r['image_size_bytes'] > 0 for r in images)
         and images[0]['image_id'] == capture['image'], 'source_images_differ')
    return value


def vm_stage(value, intent, capture, proof):
    stage = value['stage']
    need(matches(re.escape(VM_BASE) + r'/full-dr-stage\.[A-Za-z0-9]{8}/' + re.escape(intent['drill_id']), stage)
         and value['drill_id'] == intent['drill_id'] and value['release_id'] == intent['source_release_id']
         and value['capture_sha256'] == capture['content']['sha256'] and value['vm_boot_id'] == proof['boot_id']
         and value['intent_sha256'] == proof['run_binding'].split()[-1]
         and value['target_commit'] == intent['target_commit'],
         'source_vm_stage_differs')
    return stage


def export_records(value, metadata, capture, intent):
    validate_metadata(metadata, capture)
    need(ACTIVE['exact'](value.get('production_identity'), ACTIVE['PIN']), 'export_active_identity_differs')
    export = capture['remote'] + '/source-transfer-current'
    need(value['export_dir'] == export and value['drill_id'] == intent['drill_id']
         and value['release_id'] == intent['source_release_id'] and value['capture_sha256'] == capture['content']['sha256'],
         'source_export_binding_differs')
    records = value['records']
    need(isinstance(records, list) and len(records) == 5, 'source_export_count_differs')
    images = metadata['images']
    for row, observed in zip(records[:3], images):
        role = observed['role']
        need(set(row) == {'role', 'image_id', 'remote_path', 'bytes', 'sha256'} and row['role'] == role
             and row['image_id'] == observed['image_id'] and row['remote_path'] == export + '/' + role + '.tar'
             and file_identity(row), 'source_export_image_differs')
    for row, name in zip(records[3:], UNITS):
        need(set(row) == {'name', 'remote_path', 'bytes', 'sha256'} and row['name'] == name
             and row['remote_path'] == export + '/' + name and file_identity(row), 'source_export_unit_differs')
    export_intent = read(OUT / 'export-intent.json')
    execution = read(P / 'capture-execution.json')
    driver = BOOTSTRAP['DRIVER']
    measured = driver['validate_export_measurement'](read(P / driver['EXPORT_LENGTHS']), metadata['production_identity'],
                                                   intent['target_commit'])
    need(export_intent['export_dir'] == export and export_intent['drill_id'] == intent['drill_id']
         and export_intent['capture_sha256'] == capture['content']['sha256']
         and export_intent['measurement_sha256'] == digest(P / driver['EXPORT_LENGTHS'])
         and export_intent['streams'] == CAPACITY['production_export_plan'](measured, int(execution['production_block_bytes']))
         and CAPACITY['production_export_matches'](value, execution, export_intent), 'source_export_capacity_binding_differs')
    return records


def private_dir(path):
    p = q(path)
    return f'''test -d {p}
test ! -L {p}
test "$(realpath -e -- {p})" = {p}
test "$(stat -c '%u:%g:%a' -- {p})" = 0:0:700
'''


def absent(path):
    p = q(path)
    return f'test ! -e {p}\ntest ! -L {p}\n'


def observed_file(path, record):
    p = q(path)
    mode = q('0:0:400:1:' + str(record['bytes']))
    sha = q(record['sha256'])
    return f'''test -f {p}
test ! -L {p}
test "$(stat -c '%u:%g:%a:%h:%s' -- {p})" = {mode}
test "$(sha256sum < {p} | cut -d' ' -f1)" = {sha}
'''


def production_stage_check(remote, binding):
    marker = q(remote + '/.capture-run')
    return private_dir(remote) + f'''test -f {marker}
test ! -L {marker}
test "$(stat -c '%u:%g:%a:%h' -- {marker})" = 0:0:400:1
printf '%s\\n' {q(binding)} | cmp -s - {marker}
'''


REMOTE_PROBE = ACTIVE['REMOTE'] + r"""
import hashlib,json,os,stat,subprocess
from pathlib import Path

def need(ok):
    if not ok:
        raise RuntimeError('capture_live_probe_differs')

root=Path(DATA['remote'])
info=root.lstat()
need(root.resolve()==root and stat.S_ISDIR(info.st_mode) and info.st_uid==info.st_gid==0 and stat.S_IMODE(info.st_mode)==0o700)
marker=root/'.capture-run'
info=marker.lstat()
need(marker.resolve()==marker and stat.S_ISREG(info.st_mode) and info.st_uid==info.st_gid==0
     and info.st_nlink==1 and stat.S_IMODE(info.st_mode)==0o400 and info.st_size<=1024)
need(marker.read_text()==DATA['binding']+'\n')
out={'production_identity':observe()}
for role,name in [('artifact',DATA['artifact']),('capture_receipt',DATA['receipt'])]:
    p=Path(name)
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as f:
        s=os.fstat(f.fileno())
        need(stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_uid==s.st_gid==0 and stat.S_IMODE(s.st_mode) in (0o400,0o600))
        h=hashlib.sha256()
        for b in iter(lambda:f.read(1024*1024),b''):
            h.update(b)
    out[role]={'path':name,'sha256':h.hexdigest(),'bytes':s.st_size,'mode':oct(stat.S_IMODE(s.st_mode)),'uid':s.st_uid,'gid':s.st_gid}
slot=out['production_identity']['active_app']
import re
out['active_app']=slot
out['images']=[]
for role,c in [('app',slot['container']),('postgres','sub2api-postgres'),('redis','sub2api-redis')]:
    image=subprocess.check_output(['docker','inspect','--format','{{.Image}}','--',c],text=True).strip()
    need(re.fullmatch(r'sha256:[0-9a-f]{64}',image))
    size=subprocess.check_output(['docker','image','inspect','--format','{{.Size}}','--',image],text=True).strip()
    out['images'].append({'role':role,'image_id':image,'image_size_bytes':int(size)})
need(observe()==out['production_identity'])
print('source_metadata='+json.dumps(out,separators=(',',':'),sort_keys=True))
"""


def live_metadata(ssh, capture, proof):
    command = ssh.run('racknerd', snapshot_script(), {'snapshot_b64'}, timeout=180)
    need(decode_snapshot(command.values['snapshot_b64']) == capture['snapshot'], 'live_production_snapshot_differs')
    paths = {k: capture[k] for k in ('remote', 'artifact', 'receipt')}
    paths['binding'] = proof['run_binding'] + ' ' + proof['boot_id'] + ' ' + capture['remote']
    script = 'DATA = ' + repr(paths) + '\n' + REMOTE_PROBE
    result = ssh.run_with_input('racknerd', 'python3 -X utf8 -I -S -B -', {'source_metadata'}, script.encode(), timeout=300)
    metadata = validate_metadata(BOOTSTRAP['DRIVER']['parse'](result.values['source_metadata']), capture)
    snapshot = ssh.run('racknerd', snapshot_script(), {'snapshot_b64'}, timeout=180)
    need(decode_snapshot(snapshot.values['snapshot_b64']) == capture['snapshot'], 'live_production_snapshot_changed')
    return metadata


def bound_stage_command(stage, intent, capture, proof):
    marker = stage + '/.capture'
    content = ' '.join((proof['run_binding'], capture['content']['sha256'], proof['boot_id'], stage))
    return (BOOTSTRAP['remote_holder_shell'](proof) + private_dir(VM_BASE) + private_dir(stage.rsplit('/', 1)[0]) + private_dir(stage)
            + f'''test -f {q(marker)}
test ! -L {q(marker)}
test "$(stat -c '%u:%g:%a:%h' -- {q(marker)})" = 0:0:400:1
printf '%s\\n' {q(content)} | cmp -s - {q(marker)}
''')


def prepare_stage(ssh, intent, capture, proof):
    need(require_holder(intent, ssh) == proof, 'source_holder_changed')
    parent = VM_BASE + '/full-dr-stage.' + suffix()
    stage = parent + '/' + intent['drill_id']
    value = {'stage': stage, 'drill_id': intent['drill_id'], 'release_id': intent['source_release_id'],
           'capture_sha256': capture['content']['sha256'], 'vm_boot_id': proof['boot_id'], 'created_at': int(time.time()),
           'target_commit': intent['target_commit'], 'intent_sha256': proof['run_binding'].split()[-1]}
    vm_stage(value, intent, capture, proof)
    BOOTSTRAP['DRIVER']['save']('source/vm-stage-intent.json', value)
    marker = stage + '/.capture'
    content = ' '.join((proof['run_binding'], capture['content']['sha256'], proof['boot_id'], stage))
    need(require_holder(intent, ssh) == proof, 'source_holder_changed')
    script = 'set -Eeuo pipefail\nset -o noclobber\numask 077\n' + BOOTSTRAP['remote_holder_shell'](proof)
    script += 'if test ! -e ' + VM_BASE + ' && test ! -L ' + VM_BASE + '; then mkdir -m 700 ' + VM_BASE + '; fi\n'
    script += private_dir(VM_BASE) + absent(parent) + 'mkdir -m 700 -- ' + q(parent) + '\n' + private_dir(parent) + absent(stage)
    script += f'''mkdir -m 700 -- {q(stage)} {q(stage+'/images')} {q(stage+'/units')} {q(stage+'/source')}
printf '%s\\n' {q(content)} > {q(marker)}
chmod 400 -- {q(marker)}
printf 'stage_ready=true\\n'
'''
    need(ssh.run('local_vm', script, {'stage_ready'}).values == {'stage_ready': 'true'}, 'source_vm_stage_create_failed')
    write('vm-stage.json', value)


def download(ssh, capture, metadata):
    validate_metadata(metadata, capture)
    start = time.time()
    dst = OUT / 'artifact.tar.age'
    receipt = OUT / 'capture-receipt.remote.json'
    need(not os.path.lexists(dst) and not os.path.lexists(receipt), 'source_download_already_attempted')
    sizes = (capture['content']['bytes'], (P / 'capture-receipt.json').stat().st_size)
    ACTIVE['confirm'](ssh)
    archive_capacity = local_download_capacity(sizes)
    ssh.download_file('racknerd', capture['artifact'], dst)
    need(dst.stat().st_size == capture['content']['bytes'] and digest(dst) == capture['content']['sha256'], 'ciphertext_download_differs')
    archive_capacity = local_download_readback(dst, archive_capacity)
    ACTIVE['confirm'](ssh)
    receipt_capacity = local_download_capacity(sizes[1:])
    need(all(receipt_capacity[key] == archive_capacity[key] for key in ('device', 'directory_inode', 'allocation_unit')),
         'local_download_filesystem_changed')
    ssh.download_file('racknerd', capture['receipt'], receipt)
    need(digest(receipt) == capture['receipt_sha'], 'receipt_download_differs')
    receipt_capacity = local_download_readback(receipt, receipt_capacity)
    write('download-receipt.json', {'artifact_sha256': capture['content']['sha256'], 'artifact_bytes': capture['content']['bytes'],
                                  'production_identity': metadata['production_identity'],
                                  'capture_receipt_sha256': capture['receipt_sha'], 'duration_seconds': round(time.time() - start, 3),
                                  'local_download_capacity': [archive_capacity, receipt_capacity],
                                  'completed_at': int(time.time())})


def local_download_capacity(sizes):
    sample = CAPACITY['local_storage'](OUT)
    reserve = CAPACITY['PRODUCTION_FIXED_BYTES']
    peak, inodes = CAPACITY['sftp_pending_peak'](sizes, sample['allocation_unit'], host='racknerd', direction='download')
    required = reserve + peak
    need(sample['available_bytes'] >= required and (sample['free_inodes'] is None or sample['free_inodes'] >= inodes + 1),
         'insufficient_local_download_filesystem')
    return dict(sample, required_bytes=required, reserve_bytes=reserve, sizes=list(sizes), download_host='racknerd',
                transfer_peak_inodes=inodes)


def local_download_readback(path, witness):
    after = CAPACITY['local_storage'](OUT)
    block = after['allocation_unit']
    size = witness['sizes'][0]
    physical = CAPACITY['local_file_allocation'](path, size, witness['device'])
    tail, tail_inodes = CAPACITY['sftp_pending_peak'](witness['sizes'][1:], block, host=witness['download_host'], direction='download')
    need(all(after[key] == witness[key] for key in ('device', 'directory_inode', 'allocation_unit', 'resident_files'))
         and CAPACITY['physical_allocation_matches'](physical, size, block, resident=after['resident_files'])
         and after['available_bytes'] >= witness['reserve_bytes'] + tail
         and (after['free_inodes'] is None or after['free_inodes'] >= tail_inodes + 1),
         'local_download_allocation_invalid')
    return dict(witness, allocated_bytes=physical, after_free_bytes=after['available_bytes'], after_free_inodes=after['free_inodes'])


def export(ssh, intent, capture, metadata, proof):
    validate_metadata(metadata, capture)
    export_dir = capture['remote'] + '/source-transfer-current'
    need(require_holder(intent, ssh) == proof, 'source_holder_changed')
    source_dir = production_stage_check(capture['remote'], proof['run_binding'] + ' ' + proof['boot_id'] + ' ' + capture['remote'])
    captured_capacity = read(P / 'capture-execution.json')
    block = int(captured_capacity['production_block_bytes'])
    device = int(captured_capacity['production_device'])
    reserve = CAPACITY['PRODUCTION_FIXED_BYTES']
    driver = BOOTSTRAP['DRIVER']
    measured = driver['validate_export_measurement'](read(P / driver['EXPORT_LENGTHS']),
        metadata['production_identity'], intent['target_commit'], max_age_seconds=7200)
    need([{key: row[key] for key in ('role', 'image_id', 'image_size_bytes')} for row in measured['images']] == metadata['images'],
         'production_export_identity_or_size_drift')
    need(all((row['device'], row['block']) == (device, block)
             for row in measured['storage_before'] + measured['storage_after']),
         'production_export_measurement_filesystem_changed')
    plan = CAPACITY['production_export_plan'](measured, block)
    identity_code = r'''
import hashlib,json,subprocess,sys
expected=json.loads(sys.argv[1])
value=json.loads(subprocess.check_output(['docker','info','--format','[{{json .ID}},{{json .ServerVersion}},{{json .Driver}},{{json .DriverStatus}},{{json .DockerRootDir}},{{json .Architecture}}]']))
actual={'id_sha256':hashlib.sha256(value[0].encode()).hexdigest(),'version':value[1],'driver':value[2],
        'driver_status_sha256':hashlib.sha256(json.dumps(value[3],sort_keys=True).encode()).hexdigest(),
        'docker_root':value[4],'architecture':value[5]}
if actual!=expected:raise SystemExit('production_export_engine_changed')
'''
    engine_check = 'python3 -X utf8 -I -S -B -c ' + q(identity_code) + ' ' + q(json.dumps(measured['engine'], sort_keys=True)) + '\n'
    export_intent = {'export_dir': export_dir, 'drill_id': intent['drill_id'],
        'vm_boot_id': proof['boot_id'], 'capture_sha256': capture['content']['sha256'], 'images': metadata['images'], 'units': UNITS,
        'policy': CAPACITY['STREAM_POLICY'], 'streams': plan,
        'initial_write_peak_bytes': CAPACITY['export_write_budget'](plan, block, new_directory=True),
        'measurement_sha256': digest(P / BOOTSTRAP['DRIVER']['EXPORT_LENGTHS']),
        'device': device, 'allocation_unit': block, 'reserve_bytes': reserve}
    BOOTSTRAP['DRIVER']['save']('source/export-intent.json', export_intent)

    def capacity(remaining, *, new_directory=False):
        write_peak = CAPACITY['export_write_budget'](remaining, block, new_directory=new_directory)
        inode_need = len(remaining) + len(UNITS) + 4 + int(new_directory)
        extra_path = '' if new_directory else ' ' + q(export_dir)
        return f'''capacity_rows=
for path in {q(capture['remote'])} /var/lib/docker /var/lib/docker/tmp /var/lib/containerd /tmp{extra_path}; do
test "$(realpath -e "$path")" = "$path"
test "$(stat -c '%d' -- "$path")" -eq {device}
test "$(stat -f -c '%S' -- "$path")" -eq {block}
read -r free inodes < <(stat -f -c '%a %d' -- "$path")
[[ $free =~ ^[1-9][0-9]{{0,14}}$ ]]
[[ $inodes =~ ^[1-9][0-9]{{0,14}}$ ]]
test "$((free * {block}))" -ge {CAPACITY['PRODUCTION_FIXED_BYTES']+write_peak}
test "$inodes" -ge {inode_need}
capacity_rows+="$((free * {block})):$inodes,"
done
printf 'archive_entry=%s\\n' "$capacity_rows"
'''

    def directory_row(text):
        seen_device, inode, sectors = map(int, text.split(':'))
        return {'device': seen_device, 'inode': inode, 'allocated_bytes': sectors * 512, 'block': block}

    try:
        ready = ssh.run('racknerd', 'set -Eeuo pipefail\n' + PRODUCTION_EXPORT_LOCKS + source_dir + engine_check + capacity(plan, new_directory=True)
                      + absent(export_dir) + ACTIVE['guard']()
                      + f'''mkdir -m 700 -- {q(export_dir)}
test "$(stat -c %d -- {q(export_dir)})" -eq {device}
test "$(( $(stat -c %b -- {q(export_dir)}) * 512 ))" -le {CAPACITY['export_directory_budget'](block)}
printf 'export_directory=%s\\n' "$(stat -c '%d:%i:%b' -- {q(export_dir)})"
''', {'archive_entry', 'export_directory'}).values
        directory = directory_row(ready['export_directory'])
        folder_inode = directory['inode']
        folder_paths = CAPACITY['production_entry_witness'](ready['archive_entry'])
        directory['paths'] = folder_paths
        need(CAPACITY['export_directory_matches'](directory, device, block, folder_inode)
             and CAPACITY['production_entry_matches'](folder_paths, plan, block, new_directory=True), 'source_export_directory_unproven')
    except Exception:
        write('export-failure.json', {'phase': 'export', 'status': 'blocked', 'item': 0, 'reason': 'export_directory_guard_or_transport'})
        raise RuntimeError('source_export_directory_blocked') from None
    ssh.temp_dirs.add(('racknerd', export_dir))
    inventory = [({'role': entry['role'], 'image_id':entry['image_id']}, entry['role'] + '.tar',
                f"docker save -- {q(entry['image_id'])}") for entry in metadata['images']]
    inventory.extend(({'name': unit}, unit,
                      'src=$(systemctl show -p FragmentPath --value ' + q(unit) + '); '
                      'test -f "$src"; test ! -L "$src"; cat -- "$src"') for unit in UNITS)
    records = []
    allocations = []
    directory_sample = f'''stat -c '%d:%i:%b' -- {q(export_dir)}'''
    directory_guard = f'''sample=$({directory_sample})
IFS=: read -r seen_device seen_inode seen_sectors <<<"$sample"
test "$seen_device:$seen_inode" = {device}:{folder_inode}
test "$((seen_sectors * 512))" -le {CAPACITY['export_directory_budget'](block)}
'''
    for index, (identity, name, command) in enumerate(inventory):
        path = export_dir + '/' + name
        need(require_holder(intent, ssh) == proof, 'source_holder_changed')
        script = ('set -Eeuo pipefail\numask 077\n' + PRODUCTION_EXPORT_LOCKS + source_dir
                + private_dir(export_dir) + absent(path) + engine_check + capacity(plan[index:])
                + directory_guard + "printf 'archive_directory_before=%s\\n' \"$sample\"\n")
        if index < len(measured['images']):
            image = measured['images'][index]
            script += 'test "$(docker image inspect --format \'{{.Os}}/{{.Architecture}}\' -- ' + q(image['image_id']) + ')" = ' + q(image['platform']) + '\n'
        current = plan[index]
        remaining = plan[index + 1:]
        keep = reserve + sum(row['physical_limit_bytes'] for row in remaining)
        keep_inodes = len(remaining) + len(UNITS) + 4
        writer = (f'python3 -X utf8 -I -S -B -c {q(BOUNDED_EXPORT)} {q(path)} {device} {block} '
                f'{current["logical_bytes"]} {current["physical_limit_bytes"]} {keep} {keep_inodes}')
        script += ACTIVE['guard']() + 'set +e\n( ' + command + ' ) 2>/dev/null | ' + writer + ''' 2>/dev/null
pipeline=$?
set -e
if (( pipeline != 0 )); then
  printf 'archive_pipeline=blocked\\narchive_bytes=\\narchive_sha256=\\narchive_stat=\\narchive_directory_after=\\n'
  exit 0
fi
printf 'archive_pipeline=ok\\n'
''' + engine_check + ACTIVE['guard']() + directory_guard + "printf 'archive_directory_after=%s\\n' \"$sample\"\n"
        script += f'''chmod 400 -- {q(path)}
test -f {q(path)}
test ! -L {q(path)}
test "$(stat -c '%u:%g:%a:%h' -- {q(path)})" = 0:0:400:1
printf 'archive_bytes=%s\\n' "$(stat -c %s -- {q(path)})"
printf 'archive_sha256=%s\\n' "$(sha256sum < {q(path)} | cut -d' ' -f1)"
printf 'archive_stat=%s\\n' "$(stat -c '%d:%i:%b:%s' -- {q(path)})"
'''
        reason = 'stream_remote_guard_or_transport'
        try:
            value = ssh.run('racknerd', script, {'archive_bytes', 'archive_sha256', 'archive_allocation', 'archive_stat',
                                           'archive_writer', 'archive_pipeline', 'archive_entry', 'archive_directory_before',
                                           'archive_directory_after'}, timeout=600).values
            if value.get('archive_pipeline') == 'blocked':
                writer_reason = value.get('archive_writer')
                reason = writer_reason if writer_reason in WRITER_FAILURES else 'stream_producer_or_pipeline_failed'
                raise RuntimeError('export_pipeline_blocked')
            reason = 'stream_result_identity_invalid'
            need(value.get('archive_pipeline') == value.get('archive_writer') == 'ok', 'export_pipeline_unproven')
            actual = json.loads(value['archive_allocation'])
            entry = CAPACITY['production_entry_witness'](value['archive_entry'])
            directories = {f'directory_{when}': directory_row(value[f'archive_directory_{when}']) for when in ('before', 'after')}
            record = {**identity, 'remote_path': path, 'bytes': int(value['archive_bytes']), 'sha256': value['archive_sha256']}
            need(set(actual) == {'allocated_bytes', 'low_water_bytes', 'inode', 'before_free_bytes', 'before_free_inodes', 'after_free_bytes', 'free_inodes'}
                 and all(type(n) is int and n > 0 for n in actual.values()) and file_identity(record)
                 and record['bytes'] == current['logical_bytes']
                 and CAPACITY['physical_allocation_matches'](actual['allocated_bytes'], record['bytes'], block)
                 and actual['low_water_bytes'] >= keep and actual['free_inodes'] >= keep_inodes
                 and all(CAPACITY['export_directory_matches'](row, device, block, folder_inode) for row in directories.values())
                 and CAPACITY['production_entry_matches'](entry, plan[index:], block)
                 and value['archive_stat'] == f"{device}:{actual['inode']}:{actual['allocated_bytes']//512}:{record['bytes']}",
                 'export_result_identity_invalid')
        except Exception:
            write('export-failure.json', {'phase': 'export', 'status': 'blocked', 'item': index + 1, 'reason': reason})
            raise RuntimeError('source_export_stream_blocked') from None
        records.append(record)
        allocations.append(dict(current, sha256=record['sha256'],
                                entry_paths=entry, allocated_overhead_bytes=actual['allocated_bytes'] - current['data_bytes'],
                                **actual, **directories))
    result = {'records': records, 'export_dir': export_dir, 'drill_id': intent['drill_id'],
            'production_identity': metadata['production_identity'],
            'release_id': intent['source_release_id'], 'capture_sha256': capture['content']['sha256'], 'completed_at': int(time.time()),
            'capacity': {'policy': CAPACITY['STREAM_POLICY'], 'device': device, 'allocation_unit': block,
                        'reserve_bytes': reserve, 'streams': allocations, 'directory': directory}}
    export_records(result, metadata, capture, intent)
    write('export-receipt.json', result)
    download_exports(ssh, intent, proof, records)


def check_export_copy(dst, record):
    # Only repeat a local read blocked by a Windows sharing or byte-range lock.
    for attempt in range(3):
        try:
            info = dst.lstat()
            need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and dst.resolve(strict=True) == dst and
                 not getattr(info, 'st_file_attributes', 0)&0x400 and info.st_size == record['bytes'],
                 'source_export_copy_invalid')
            if dst.name in UNITS and info.st_size <= 1024 * 1024:
                data = read_replaceable_bytes(dst, max_bytes=info.st_size)
                need(len(data) == record['bytes'], 'source_export_copy_invalid')
                actual = hashlib.sha256(data).hexdigest()
            else:
                actual = digest(dst)
            need(actual == record['sha256'], 'source_export_download_differs')
            return
        except OSError as error:
            if getattr(error, 'winerror', None) not in (32, 33) or attempt == 2:
                raise
            time.sleep((0.1, 0.3)[attempt])


def download_exports(ssh, intent, proof, records):
    # export_records has already bound the five records to this exact inventory.
    names = tuple(role + '.tar' for role in ROLES) + UNITS
    capacity = []
    for index, (name, record) in enumerate(zip(names, records, strict=True), 1):
        dst = OUT / name
        step = 'holder'
        try:
            need(require_holder(intent, ssh) == proof, 'source_holder_changed')
            step = 'destination'
            need(OUT.resolve(strict=True) == OUT and not os.path.lexists(dst), 'source_export_download_already_attempted')
            step = 'download'
            ACTIVE['confirm'](ssh)
            witness = local_download_capacity([row['bytes'] for row in records[index - 1:]])
            if capacity:
                need(all(witness[key] == capacity[0][key] for key in ('device', 'directory_inode', 'allocation_unit')),
                     'local_download_filesystem_changed')
            ssh.download_file('racknerd', record['remote_path'], dst)
            step = 'readback'
            check_export_copy(dst, record)
            capacity.append(local_download_readback(dst, witness))
            if index == len(names):
                step = 'final_holder'
                need(require_holder(intent, ssh) == proof, 'source_holder_changed')
        except Exception as error:
            # Emit only fixed fields. Never serialize stderr, exceptions or paths.
            kind = ('timeout' if isinstance(error, TimeoutError) else
                  'sharing' if isinstance(error, OSError) and getattr(error, 'winerror', None) in (32, 33) else
                  'permission' if isinstance(error, PermissionError) else
                  'io' if isinstance(error, (OSError, EOFError)) else
                  'check' if isinstance(error, RuntimeError) else 'other')
            failure = {'phase': 'export', 'status': 'blocked', 'item': index, 'step': step, 'kind': kind}
            try:
                need(OUT.resolve(strict=True) == OUT, 'unsafe_local_input')
                write('export-failure.json', failure)
            except (OSError, RuntimeError):
                print(json.dumps(failure, sort_keys=True), flush=True)
            raise RuntimeError('source_export_copy_failed') from None
    write('export-download-allocation.json', {'drill_id': intent['drill_id'], 'files': list(names), 'checks': capacity})


def plan_upload(stage, capture, records):
    snapshot, receipt = CAPACITY['read_transfer_metadata_lengths'](P)
    files = [capture['content'], {'bytes': snapshot, 'sha256': capture['snapshot_sha']},
           {'bytes': receipt, 'sha256': capture['receipt_sha']}, *records]
    folders = ('source', '', 'source', 'images', 'images', 'images', 'units', 'units')
    plan = []
    for name, folder, record in zip(CAPACITY['UPLOAD_NAMES'], folders, files, strict=True):
        src = OUT / name
        need(file_identity(record) and src.is_file() and src.stat().st_size == record['bytes']
             and digest(src) == record['sha256'], 'source_local_upload_bytes_differ')
        parent = stage + '/' + folder if folder else stage
        plan.append((name, parent, parent + '/' + name, record))
    return plan


VM_COPY_OBSERVATION = CAPACITY['STREAM_ALLOCATION_SOURCE'] + r'''
import os,stat,sys
path=sys.argv[1]
device,block,size,minimum,inodes=map(int,sys.argv[2:7])
field=sys.argv[7]
if field not in ('vm_copy','vm_published'):
    raise SystemExit('vm_copy_observation_field_invalid')
fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
try:
    physical=0
    if size:
        os.fsync(fd)
        info=os.fstat(fd)
        physical=info.st_blocks*512
        if (not stat.S_ISREG(info.st_mode) or info.st_size!=size or info.st_nlink!=1
                or not physical_allocation_matches(physical,size,block)):
            raise SystemExit('vm_copy_allocation_invalid')
    free,free_inodes=filesystem_sample(fd,device,block)
    if free<minimum or free_inodes<inodes:
        raise SystemExit('vm_copy_capacity_unavailable')
    print(f'{field}={free}:{free_inodes}:{physical}')
finally:
    os.close(fd)
'''


def vm_copy_command(path, step, size=0, field='vm_copy'):
    required = step['after_required_bytes' if size else 'before_required_bytes']
    inodes = step['after_required_inodes' if size else 'before_required_inodes']
    return (f"python3 -X utf8 -I -S -B -c {q(VM_COPY_OBSERVATION)} {q(path)} {step['device']} "
            f"{step['block']} {size} {required} {inodes} {q(field)}\n")


def upload(ssh, intent, capture, metadata, stage, proof, plan, capacity):
    validate_metadata(metadata, capture)
    sizes = [row[3]['bytes'] for row in plan]
    breakdown = capacity['vm_breakdown']
    need(tuple(row[0] for row in plan) == CAPACITY['UPLOAD_NAMES'] and sizes == breakdown['sftp_upload_lengths'],
         'vm_upload_order_or_sizes_not_admitted')
    ACTIVE['confirm'](ssh)
    ssh.temp_dirs.add(('local_vm', stage))
    stage_check = bound_stage_command(stage, intent, capture, proof)
    copy_policy = CAPACITY['vm_copy_policy'](capacity)
    need(CAPACITY['source_copy_budget'](sizes, copy_policy['block']) <= breakdown['input_single_copy_bytes'],
         'vm_copy_exceeds_admitted_plan')
    uploaded = []
    for index, (name, parent, dst, record) in enumerate(plan):
        incoming = parent + '/.incoming-' + secrets.token_hex(16)
        step = CAPACITY['vm_upload_step'](copy_policy, sizes[index:])
        transport = CAPACITY['SFTP_CONTRACT']
        checkpoints = ''
        if step['sftp']['part_sizes']:
            checkpoints = absent(incoming + transport['assembled_suffix']) + ''.join(
                absent(f"{incoming}{transport['part_suffix']}{part:02d}") for part in range(len(step['sftp']['part_sizes'])))
        BOOTSTRAP['DRIVER']['save']('source/upload-' + name + '-intent.json', {'drill_id': intent['drill_id'],
            'vm_boot_id': proof['boot_id'], 'incoming': incoming, 'destination': dst, 'bytes': record['bytes'],
            'sha256': record['sha256'], 'allocation': step})
        need(require_holder(intent, ssh) == proof, 'source_holder_changed')
        ready = ('set -Eeuo pipefail\n' + stage_check + private_dir(parent) + absent(dst) + absent(incoming) + checkpoints
               + vm_copy_command(parent, step))
        before, before_inodes, empty = map(int, ssh.run('local_vm', ready, {'vm_copy'}).values['vm_copy'].split(':'))
        need(empty == 0 and before >= step['before_required_bytes']
             and before_inodes >= step['before_required_inodes'], 'source_upload_target_unproven')
        need(require_holder(intent) == proof, 'source_upload_holder_changed')
        try:
            ssh.upload_file('local_vm', OUT / name, incoming, 0o400)
        except Exception:
            write('vm-upload-failure.json', {'phase': 'upload', 'item': index + 1, 'reason': 'sftp_upload_blocked',
                                           'checkpoint_reconciliation_required': bool(checkpoints)})
            raise RuntimeError('sftp_upload_blocked') from None
        need(require_holder(intent, ssh) == proof, 'source_holder_changed')
        check = ('set -Eeuo pipefail\n' + stage_check + private_dir(parent) + checkpoints + observed_file(incoming, record)
               + vm_copy_command(incoming, step, record['bytes'])
               + absent(dst) + BOOTSTRAP['remote_holder_shell'](proof)
               + f'copy_identity=$(stat -c "%d:%i" -- {q(incoming)})\nln -T -- {q(incoming)} {q(dst)}\nrm -- {q(incoming)}\n'
               + observed_file(dst, record) + f'test "$(stat -c "%d:%i" -- {q(dst)})" = "$copy_identity"\n'
               + checkpoints + vm_copy_command(dst, step, record['bytes'], 'vm_published') + "printf 'verified=true\\n'")
        values = ssh.run('local_vm', check, {'verified', 'vm_copy', 'vm_published'}, timeout=300).values
        after, after_inodes, physical = map(int, values['vm_copy'].split(':'))
        published, published_inodes, published_physical = map(int, values['vm_published'].split(':'))
        witness = dict(step, before_free_bytes=before, before_free_inodes=before_inodes,
                     after_free_bytes=after, after_free_inodes=after_inodes, allocated_bytes=physical,
                     published_free_bytes=published, published_free_inodes=published_inodes, published_allocated_bytes=published_physical,
                     checkpoints_absent_after_publish=True)
        need(values['verified'] == 'true' and CAPACITY['vm_copy_matches'](witness, copy_policy, sizes[index:]),
             'source_upload_readback_failed')
        uploaded.append({'name': name, 'path': dst, 'bytes': record['bytes'], 'sha256': record['sha256'], 'allocation': witness})
    write('vm-upload-receipt.json', {'stage': stage, 'files': uploaded, 'active_app': metadata['active_app'],
                                   'production_identity': metadata['production_identity'],
                                   'drill_id': intent['drill_id'], 'release_id': intent['source_release_id'],
                                   'vm_boot_id': proof['boot_id'], 'completed_at': int(time.time())})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('phase', choices=('probe', 'download', 'export-images', 'upload'))
    phase = parser.parse_args().phase
    intent, capture = capture_inputs()
    proof = require_holder(intent)
    need(BOOTSTRAP['capture_sha'](intent, proof) == capture['content']['sha256'], 'source_capture_binding_differs')
    if phase != 'probe':
        metadata = validate_metadata(read(OUT / 'source-metadata.json'), capture)
        stage = vm_stage(read(OUT / 'vm-stage.json'), intent, capture, proof)
        need(read(OUT / 'vm-stage.json') == read(OUT / 'vm-stage-intent.json'), 'vm_stage_plan_changed')
        if phase == 'upload':
            records = export_records(read(OUT / 'export-receipt.json'), metadata, capture, intent)
            plan = plan_upload(stage, capture, records)
    ssh = SSHRunner(require_environment=True)
    need(require_holder(intent, ssh) == proof, 'source_holder_changed')
    seen = live_metadata(ssh, capture, proof)
    ssh.temp_dirs.add(('racknerd', capture['remote']))
    if phase == 'probe':
        need(not os.path.lexists(OUT), 'source_directory_already_exists')
        OUT.mkdir(mode=0o700)
        for name, limit in CAPACITY['TRANSFER_METADATA_LIMITS'].items():
            raw = read_replaceable_bytes(P / name, max_bytes=limit)
            with (OUT / name).open('xb') as stream:
                stream.write(raw)
        need(digest(OUT / 'source-snapshot.json') == capture['snapshot_sha']
             and digest(OUT / 'capture-receipt.json') == capture['receipt_sha'], 'source_copy_differs')
        write('source-metadata.json', seen)
        prepare_stage(ssh, intent, capture, proof)
    else:
        need(seen == metadata, 'live_source_identity_changed')
        need(require_holder(intent, ssh) == proof, 'source_holder_changed')
        if phase == 'download':
            download(ssh, capture, metadata)
        elif phase == 'export-images':
            export(ssh, intent, capture, metadata, proof)
        else:
            capacity = CAPACITY['receiving_source'](read(P / 'capture-execution.json'), capture['content']['bytes'],
                                                  {'records': records}, read(P / 'archive-capacity-meter.json'),
                                                  CAPACITY['read_transfer_metadata_lengths'](P))
            admission = BOOTSTRAP['vm_capacity'](ssh, intent, proof, capacity, 'before_upload', sum(x[3]['bytes'] for x in plan))
            upload(ssh, intent, capture, metadata, stage, proof, plan, admission)
    print(json.dumps({'phase': phase, 'drill_id': intent['drill_id'], 'status': 'verified'}), flush=True)


if __name__ == '__main__':
    main()

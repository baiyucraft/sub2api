"""Run the reviewed meter against throwaway Linux files in a private mount namespace."""
import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import time

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = SCRIPTS.parents[3]
EXPECTED_REJECTIONS = {
    'archive_limit': 'archive_member_budget',
    'group_limit': 'archive_group_member_budget',
    'corruption': 'capture_archive_corrupt',
    'link': 'archive_member_type',
    'age_drift': 'capture_age_drift',
    'age_fail': 'capture_native_age_failed',
    'unheld_lock': 'capture_lock_not_held',
    'mutation': 'capture_post_age_drift',
}
CASES = ('success', *EXPECTED_REJECTIONS)
SHA256 = re.compile(r'[0-9a-f]{64}')


def rejection_reason(case, result, *, ciphertext_created, receipt_created):
    expected = EXPECTED_REJECTIONS[case]
    stderr = f'capture_stage=archive_capacity_meter reason={expected}\n'.encode('ascii')
    if (result.returncode != 1 or result.stdout != b'' or result.stderr != stderr or receipt_created
            or ciphertext_created != (case == 'mutation')):
        raise RuntimeError('fixture_wrong_rejection_' + case)
    return expected


FIXTURE=r'''
import fcntl,hashlib,io,json,os,platform,re,stat,subprocess,sys,tarfile,tempfile,time
from pathlib import Path

def check(condition,reason):
    if not condition:raise RuntimeError(reason)

def invoke_meter(invocation, env, mode):
    arguments = dict(env=env, pass_fds=(8, 9), stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    if mode != 'unheld_lock':
        return subprocess.run(invocation, **arguments)
    # Keep the actual lock alive through a duplicate of its open description.
    # Hand the meter a separate, unlocked description of the same inode on fd 9.
    locked = os.dup(9)
    try:
        unlocked = os.open('/run/lock/sub2api-backup-global.lock', os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.dup2(unlocked, 9, inheritable=False)
            return subprocess.run(invocation, **arguments)
        finally:
            os.close(unlocked)
            os.dup2(locked, 9, inheritable=False)
    finally:
        os.close(locked)

def run_case(directory,name,mode,age,recipient,release,boot,groups):
    stage=directory/name;stage.mkdir(mode=0o700)
    recipient_path=stage/'recipient.txt';recipient_path.write_bytes(recipient);recipient_path.chmod(0o600)
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    plain = Path('/var/lib/sub2api/recovery-capture') / f'.full-{release}-{stamp}.tar'
    out = stage / f'sub2api-{stamp}.tar.age'
    with tarfile.open(plain,'w',format=tarfile.GNU_FORMAT) as tar:
        for path in ('.','./config','./config/app','./config/app/data'):
            entry=tarfile.TarInfo(path);entry.type=tarfile.DIRTYPE;entry.mode=0o700;tar.addfile(entry)
        names=('./config/app/data/a','./config/app/data/b') if mode=='group_limit' else ('./config/app/data/a',)
        for path in names:
            entry=tarfile.TarInfo(path);entry.size=3;entry.mode=0o600
            if mode=='link':entry.type=tarfile.SYMTYPE;entry.linkname='outside';entry.size=0
            tar.addfile(entry,io.BytesIO(b'abc'))
    plain.chmod(0o600)
    if mode=='corruption':plain.write_bytes(b'not a tar')
    if mode=='age_fail':age=Path('/usr/bin/false')
    if mode=='mutation':
        age=stage/'age-mutation-fixture'
        age.write_text('#!/bin/sh\nprintf x >> '+str(plain)+'\nexec /usr/bin/age "$@"\n');age.chmod(0o700)
    identity=age.stat()
    age_sha='0'*64 if mode=='age_drift' else hashlib.sha256(age.read_bytes()).hexdigest()
    filesystem=os.statvfs(stage)
    cfg={'policy':'full-dr-archive-placement-v1','target_commit':TARGET,'drill_id':'fixture','release_id':release,
         'layout_sha256':MANIFEST_SHA, 'capacity_admission_sha256':MANIFEST_SHA,
         'approved_plain_limit':1048576, 'config_limit_bytes':4096, 'app_data_limit_bytes':3,'output_dir':str(stage),'device':stage.stat().st_dev,
         'production_boot_sha256':boot,'allocation_unit':filesystem.f_frsize,'reserve_bytes':1024**3,
         'recipient_file_sha256':hashlib.sha256(recipient).hexdigest(),'parser_limit':100000,
         'limits':{'groups':groups,'archive_files':1,'archive_dirs':3 if mode=='archive_limit' else 4,
                   'runtime_files':4,'runtime_dirs':4},
         'age':{'path':str(age),'sha256':age_sha,'device':identity.st_dev,'inode':identity.st_ino}}
    if mode=='group_limit':cfg['limits']['archive_files']=2
    program=stage/'age-capacity-meter';program.write_text('#!/usr/bin/env -S /usr/bin/python3 -X utf8 -I -S -B\nCONFIG='+repr(cfg)+'\n'+METER);program.chmod(0o500)
    witness = {'layout_sha256': MANIFEST_SHA,
               'bound': {'policy': 'full-dr-config-window-v2', 'live_groups': groups}}
    env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'FULL_DR_CAPTURE_PLAIN_LIMIT': '1048576',
           'FULL_DR_CAPTURE_CONFIG_WITNESS': json.dumps(witness, sort_keys=True)}
    invocation=[str(program),'-R',str(recipient_path),'-o',str(out),str(plain)]
    result=invoke_meter(invocation,env,mode)
    receipt=stage/'archive-capacity-meter.json'
    observed={'case':name,'exit':result.returncode,'ciphertext_created':out.exists(),'receipt_created':receipt.exists()}
    if mode=='success':
        reason=re.fullmatch(rb'capture_stage=archive_capacity_meter reason=([a-z0-9_]+)\n',result.stderr)
        if reason:raise RuntimeError(reason[1].decode())
        check(result.returncode==0 and not result.stdout and not result.stderr and out.is_file() and receipt.is_file(),'success_shape')
        evidence=json.loads(receipt.read_bytes())
        check(evidence['plaintext_sha256']==hashlib.sha256(plain.read_bytes()).hexdigest()
              and evidence['ciphertext_sha256']==hashlib.sha256(out.read_bytes()).hexdigest()
              and evidence['counts']['files']==1 and evidence['counts']['dirs']==4
              and evidence['groups']['app_data']=={'files':1,'dirs':1,'logical_bytes':3},'success_capacity')
        observed['meter_receipt']=evidence
    else:
        observed['reason']=rejection_reason(mode,result,ciphertext_created=out.exists(),
                                            receipt_created=receipt.exists())
    plain.unlink()
    return observed

def isolated(directory):
    for source,target in ((directory/'var-lib','/var/lib'),(directory/'lock','/run/lock')):
        subprocess.run(['mount','--bind',str(source),target],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
    for fd,name in ((8,'sub2api-production-release.lock'),(9,'sub2api-backup-global.lock')):
        opened=os.open(Path('/run/lock')/name,os.O_RDONLY|os.O_NOFOLLOW)
        if opened!=fd:os.dup2(opened,fd,inheritable=False);os.close(opened)
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    boot=hashlib.sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest()
    recipient=(directory/'fixture-recipient.txt').read_bytes()
    groups={name:{'files':1,'dirs':1,'logical_bytes':3} for name in GROUP_NAMES}
    modes=('success',*EXPECTED_REJECTIONS)
    cases=[run_case(directory,mode,mode,Path('/usr/bin/age'),recipient,RELEASE,boot,groups) for mode in modes]
    print(json.dumps({'cases':cases,'kernel':platform.release(),'boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                      'fixture_locks_held':True,'isolated_mount_namespace':True},sort_keys=True,separators=(',',':')))

def fixture():
    check(os.geteuid()==0,'fixture_root_required')
    with tempfile.TemporaryDirectory(prefix='full-dr-meter-',dir='/tmp') as scratch:
        directory=Path(scratch)
        (directory/'var-lib/sub2api/recovery-capture').mkdir(mode=0o700,parents=True)
        locks=directory/'lock';locks.mkdir(mode=0o700)
        for name in ('sub2api-production-release.lock','sub2api-backup-global.lock'):
            lock=locks/name;lock.touch(mode=0o600)
        identity=directory/'fixture-identity.age'
        subprocess.run(['age-keygen','-o',str(identity)],capture_output=True,check=True,timeout=15)
        recipient=subprocess.check_output(['age-keygen','-y',str(identity)],stderr=subprocess.DEVNULL,timeout=15)
        (directory/'fixture-recipient.txt').write_bytes(recipient)
        program=directory/'fixture.py';program.write_text(FIXTURE_PROGRAM)
        result=subprocess.run(['unshare','--mount','--propagation','private','python3','-X','utf8','-I','-S','-B',str(program),str(directory)],
                               capture_output=True,timeout=120)
        returncode=result.returncode
        if returncode!=0:
            # Return only the exception class and fixture assertion name, never raw diagnostics.
            match=re.search(rb'(?m)^(?:RuntimeError|PermissionError|CalledProcessError): ([a-z0-9_]+)$',result.stderr)
            detail=match[1].decode() if match else 'private_namespace_runner_failed'
            return {'status':'failed','exit':returncode,'detail':detail,'cleaned':True}
        data=json.loads(result.stdout)
    check(not directory.exists(),'fixture_directory_not_cleaned')
    return {'status':'passed','exit':0,'cleaned':True,**data}
'''



def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_file(path, maximum=4 * 1024 * 1024):
    from release.atomic import read_replaceable_bytes

    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, 'st_file_attributes', 0) & 0x400
            and path.resolve(strict=True) == path, 'unsafe_bound_file')
    return read_replaceable_bytes(path, max_bytes=maximum)


def document(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, 'duplicate_document_field')
            result[key] = value
        return result

    def reject_constant(_):
        raise RuntimeError('invalid_document_number')

    result = json.loads(data, object_pairs_hook=unique, parse_constant=reject_constant)
    require(type(result) is dict, 'document_object_required')
    return result


def git(*args):
    from release.process import check_output_hidden

    return check_output_hidden(['git', *args], cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()


def check_main(target):
    require(git('symbolic-ref', 'HEAD') == 'refs/heads/main'
            and all(git('rev-parse', '--verify', ref + '^{commit}') == target
                    for ref in ('HEAD', 'origin/main'))
            and not git('status', '--porcelain'), 'clean_pushed_main_required')


def checked_context(run, manifest_sha):
    require(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
            and sys.flags.utf8_mode and not sys.flags.optimize, 'fixed_interpreter_required')
    require(not any(os.environ.get(key) for key in
                    ('SUB2API_EVENT_LOG', 'SUB2API_RELEASE_ID', 'SUB2API_DEPLOYMENT_MODE')),
            'background_context_forbidden')
    for key in list(os.environ):
        if key.startswith('GIT_'):
            del os.environ[key]
    os.environ.update(SUB2API_APP_ROOT=str(ROOT), SUB2API_RUN_ROOT=str(ROOT / '.tmp/releases'),
                      SUB2API_SSH_CONFIG=str(ROOT / '.ssh.local'), GIT_OPTIONAL_LOCKS='0',
                      GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1')
    runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
    require(run.is_absolute() and run.is_dir() and run.resolve(strict=True) == run
            and run.parent.parent == ROOT / '.tmp/full-dr', 'absolute_canonical_run_required')
    require(SHA256.fullmatch(manifest_sha) is not None, 'expected_manifest_digest_required')
    raw = read_file(run.parent / 'source-manifest.json')
    require(digest(raw) == manifest_sha, 'source_manifest_changed')
    manifest = document(raw)
    target = manifest['target_commit']
    release = manifest['active_release_id']
    require(type(manifest['schema']) is int and manifest['schema'] == 1
            and manifest['mode'] == 'downtime' and type(manifest['profile']) is str
            and re.fullmatch(r'[0-9a-f]{40}', target)
            and re.fullmatch(r'[1-9][0-9]*-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}', release)
            and re.fullmatch(r'run-' + target[:12] + r'-r[1-9][0-9]*', run.name),
            'source_manifest_scope_invalid')
    check_main(target)
    return manifest


def check_driver(run, manifest, name):
    expected = manifest['files'][name]
    require(digest(read_file(run / name)) == expected == digest(read_file(SCRIPTS / 'full_dr/driver' / name)),
            'frozen_driver_changed')


def fixture_payload(target, active_release_id, meter, groups, source_manifest_sha256):
    """Build the exact isolated payload used by the VM and independent readback."""
    prefix = (f'TARGET={target!r}\nRELEASE={active_release_id!r}\nMETER={meter!r}\n'
              f'GROUP_NAMES={groups!r}\nMANIFEST_SHA={source_manifest_sha256!r}\n'
              f'EXPECTED_REJECTIONS={EXPECTED_REJECTIONS!r}\n' + inspect.getsource(rejection_reason) + '\n')
    inner = prefix + FIXTURE + '\nisolated(Path(sys.argv[1]))\n'
    code = (prefix + f'FIXTURE_PROGRAM={inner!r}\n' + FIXTURE
            + '\nprint("meter_fixture="+json.dumps(fixture(),separators=(",",":")))\n')
    payload = code.encode()
    compile(payload, '<full-dr-meter-fixture>', 'exec')
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', required=True, action='store_true')
    parser.add_argument('--run-dir', required=True, type=Path)
    parser.add_argument('--source-manifest-sha256', required=True)
    args = parser.parse_args()
    run = args.run_dir
    manifest = checked_context(run, args.source_manifest_sha256)
    check_driver(run, manifest, 'capacity-policy.py')
    policy = runpy.run_path(str(run / 'capacity-policy.py'))
    meter = policy['STREAM_ALLOCATION_SOURCE'] + '\n' + policy['ARCHIVE_METER_SOURCE']
    target = manifest['target_commit']
    payload = fixture_payload(target, manifest['active_release_id'], meter,
                              policy['ARCHIVE_LAYOUT_GROUPS'], args.source_manifest_sha256)
    observation = run.with_name('observation-' + run.name.removeprefix('run-'))
    require(observation.resolve() == observation, 'unsafe_meter_observation_dir')
    observation.mkdir(exist_ok=True)
    output = observation / 'archive-meter-linux.json'
    require(not os.path.lexists(output), 'meter_observation_exists')
    from release.ssh import SSHRunner

    runner = SSHRunner(require_environment=True)
    runner.deployment_environment.assert_current()
    runner.assert_configuration_current()
    require(not any(getattr(runner, key, None) for key in ('event_log_path', 'release_id', 'deployment_mode')),
            'remote_context_forbidden')
    result = runner.run_with_input(
        'local_vm', 'python3 -X utf8 -I -S -B -', {'meter_fixture'}, payload, timeout=150,
    ).values
    runner.deployment_environment.assert_current()
    runner.assert_configuration_current()
    require(set(result) == {'meter_fixture'}, 'meter_fixture_output_missing')
    data = document(result['meter_fixture'])
    require(checked_context(run, args.source_manifest_sha256) == manifest, 'source_manifest_changed')
    check_driver(run, manifest, 'capacity-policy.py')
    data.update(target_commit=target, observed_at=int(time.time()), meter_source_sha256=digest(meter.encode()),
                fixture_source_sha256=digest(payload), source_manifest_sha256=args.source_manifest_sha256,
                run_dir=run.relative_to(ROOT).as_posix())
    raw = (json.dumps(data, sort_keys=True, indent=2) + '\n').encode()
    with output.open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps({'result': data, 'file': str(output), 'sha256': digest(raw)}, sort_keys=True))
    if data['status'] != 'passed':
        raise SystemExit(1)


if __name__ == '__main__':
    main()

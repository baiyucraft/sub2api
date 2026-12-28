"""Read-only observation of this drill; never starts, stops or repairs it."""
import hashlib
import argparse
import json
import os
from pathlib import Path
import re
import runpy
import stat
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release.atomic import read_replaceable_bytes
from release.ssh import SSHRunner

REMOTE = r'''
import hashlib,json,os,re,stat,subprocess,time
from pathlib import Path
base=Path('/var/lib/sub2api-full-recovery-drills')/DATA['drill_id']
root=base/'rootfs';out=root/'opt/sub2api-full-recovery'
assert base.resolve()==base and base.is_dir() and not base.is_symlink()
boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
assert boot==DATA['vm_boot_id'], 'unexpected_vm_boot'
unit='sub2api-'+DATA['drill_id']
result=subprocess.run(['systemctl','show',unit,'--property=LoadState,ActiveState,SubState,Result,ExecMainStatus,MainPID'],capture_output=True,text=True,timeout=20)
assert result.returncode in (0,1), 'unit observation failed'
state={}
for line in result.stdout.splitlines():
 key,sep,value=line.partition('=')
 if sep and key in {'LoadState','ActiveState','SubState','Result','ExecMainStatus','MainPID'}:
  assert re.fullmatch(r'[A-Za-z0-9_-]{0,80}',value);state[key]=value
def safe_file(path):
 info=path.lstat()
 assert stat.S_ISREG(info.st_mode) and info.st_nlink==1 and path.resolve()==path and info.st_size<=4*1024*1024
 return info
def read_json(path):safe_file(path);return json.loads(path.read_bytes())
stages=[]
if out.is_dir():
 for path in out.glob('stage-*'):
  if path.is_file() and not path.is_symlink() and re.fullmatch(r'stage-[a-z_]+',path.name):stages.append(path)
disk=os.statvfs(base)
value={'schema':2,'drill_id':DATA['drill_id'],'observed_at':int(time.time()),
 'observed_monotonic_ns':time.monotonic_ns(),'vm_boot_id':boot,'run_binding':DATA['run_binding'],
 'launch_intent_sha256':DATA['launch_intent_sha256'],'unit':state,
 'rootfs_exists':root.is_dir(),'stages':sorted(path.name[6:] for path in stages),
 'latest_stage':max(stages,key=lambda path:path.stat().st_mtime_ns).name[6:] if stages else None,
 'failure':None,'measurements_exists':(base/'measurements.json').is_file(),
 'checkpoints':[],'postgres_processes':[],'guest_identity':None,'postgres_disk':None,
 'postgres_settings':None,'postgres_database':None,
 'vm_device':base.stat().st_dev,'allocation_unit':disk.f_frsize,
 'free_bytes':disk.f_bavail*disk.f_frsize,'free_inodes':disk.f_favail}
failure=out/'failure.json'
if failure.is_file():
 data=read_json(failure);value['failure']={key:data[key] for key in ('schema','status','stage','error_type','reason_code') if key in data}
checkpoint=root/'opt/sub2api/releases'/DATA['release_id']/'recovery-checkpoints'
if checkpoint.is_dir():
 value['checkpoints']=sorted(path.name for path in checkpoint.iterdir() if path.is_file() and not path.is_symlink() and re.fullmatch(r'[a-z_]+\.(started|done)',path.name))
result_path=base/'run-result.json'
if result_path.is_file() and safe_file(result_path).st_size:
 try:
  data=read_json(result_path);value['result']={key:data[key] for key in ('schema','status','drill_id','measurements_sha256','owned_guest_destroyed','signed_review','candidate_load_status','reason') if key in data}
 except ValueError:value['result']={'json_complete':False}
main=int(state.get('MainPID','0'));processes={}
for path in Path('/proc').iterdir():
 if not path.name.isdigit():continue
 try:
  text=(path/'stat').read_text();fields=text[text.rfind(')')+2:].split()
  processes[int(path.name)]={'parent':int(fields[1]),'fields':fields,'kind':(path/'comm').read_text().strip()}
 except (FileNotFoundError,ProcessLookupError):continue
owned={main} if main else set()
while True:
 found={pid for pid,data in processes.items() if data['parent'] in owned}
 if found<=owned:break
 owned.update(found)
namespaces=('mnt','pid','net','user','cgroup','uts','ipc')
def posix_identity(path):
 info=path.stat()
 return info.st_dev,info.st_ino
def read_start(proc):
 text=(proc/'stat').read_text()
 return int(text[text.rfind(')')+2:].split()[19])
def private_root_map(proc,name):
 rows=[list(map(int,line.split())) for line in (proc/name).read_text().splitlines()]
 if len(rows)!=1 or len(rows[0])!=3:return None
 inside,outside,length=rows[0]
 if inside!=0 or outside<65536 or length<65536 or outside+length>2**32-1:return None
 return {'inside':inside,'outside':outside,'length':length}
def ref(value):
 return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def guest_identity(pid):
 proc=Path('/proc')/str(pid)
 started=read_start(proc)
 fields=dict(line.split(':',1) for line in (proc/'status').read_text().splitlines() if ':' in line)
 nested=fields['NSpid'].split()
 if len(nested)<2 or nested[0]!=str(pid) or nested[-1]!='1':return None
 if posix_identity(proc/'root')!=posix_identity(root):return None
 ns={name:os.readlink(proc/'ns'/name) for name in namespaces}
 host_ns={name:os.readlink(Path('/proc/1/ns')/name) for name in namespaces}
 if any(ns[name]==host_ns[name] for name in namespaces):return None
 uid=private_root_map(proc,'uid_map');gid=private_root_map(proc,'gid_map')
 if uid is None or gid is None:return None
 guest_boot=(proc/'root/proc/sys/kernel/random/boot_id').read_text().strip()
 if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',guest_boot):return None
 inner_state=proc/'root/opt/sub2api/backups/release-state'/DATA['release_id']
 outer_state=root/'opt/sub2api/backups/release-state'/DATA['release_id']
 if not outer_state.is_dir() or outer_state.resolve()!=outer_state:return None
 state_device,state_inode=posix_identity(inner_state)
 if (state_device,state_inode)!=posix_identity(outer_state):return None
 backing_root=root.stat();visible_root=(proc/'root').stat()
 root_device,root_inode=backing_root.st_dev,backing_root.st_ino
 machine=(proc/'root/etc/machine-id').read_text().strip()
 if not re.fullmatch(r'[0-9a-f]{32}',machine):return None
 if (visible_root.st_dev,visible_root.st_ino)!=(root_device,root_inode):return None
 if (visible_root.st_uid,visible_root.st_gid)!=(uid['outside'],gid['outside']):return None
 if private_root_map(proc,'uid_map')!=uid or private_root_map(proc,'gid_map')!=gid:return None
 if os.readlink(proc/'ns/user')!=ns['user'] or read_start(proc)!=started:return None
 return {'pid':pid,'pid_start_ticks':started,'boot_id':guest_boot,'namespaces':ns,
         'uid_map':uid,'gid_map':gid,'root_device':root_device,'root_inode':root_inode,
         'root_view_uid':visible_root.st_uid,'root_view_gid':visible_root.st_gid,
         'root_backing_uid':backing_root.st_uid,'root_backing_gid':backing_root.st_gid,
         'rootfs_identity_sha256':ref({'device':root_device,'inode':root_inode,
                                      'guest_machine_id':machine,'collector':DATA['collector_sha256']}),
         'state_device':state_device,'state_inode':state_inode}
if root.is_dir() and root.resolve()==root:
 guests=[]
 for pid in sorted(owned):
  try:
   same=guest_identity(pid)
   if same is not None:guests.append(same)
  except (FileNotFoundError,ProcessLookupError,KeyError):continue
 if len(guests)==1:value['guest_identity']=guests[0]
def pg_disk(pid, start):
 proc=Path('/proc')/str(pid)
 data=proc/'cwd'
 if not (data/'PG_VERSION').is_file() or (data/'pg_wal').is_symlink():return None
 data_identity=posix_identity(data)
 paths={'pgdata':data,'wal':data/'pg_wal',
        'default_temp':data/'base/pgsql_tmp'}
 if not paths['wal'].is_dir() or paths['default_temp'].is_symlink():return None
 devices={name:(path if path.is_dir() else path.parent).stat().st_dev for name,path in paths.items()}
 if not all(device==value['vm_device'] for device in devices.values()):return None
 def allocation(directory):
  if not directory.is_dir():return 0
  entries={}
  for entry in directory.iterdir():
   info=entry.lstat()
   if info.st_dev!=value['vm_device'] or stat.S_ISLNK(info.st_mode):raise ValueError('pg_storage_changed')
   entries[info.st_ino]=info.st_blocks*512
  return sum(entries.values())
 wal=allocation(paths['wal']);temp=allocation(paths['default_temp'])
 if read_start(proc)!=start or posix_identity(data)!=data_identity:return None
 return {'pid':pid,'pid_start_ticks':start,'devices':devices,
         'pgdata_inode':data_identity[1],'wal_allocated_bytes':wal,'default_temp_allocated_bytes':temp}
def pg_settings(guest, physical):
 proc=Path('/proc')/str(guest['pid'])
 socket=proc/'root/run/docker.sock'
 if not stat.S_ISSOCK(socket.lstat().st_mode) or posix_identity(proc/'root')!=posix_identity(root):return None
 docker=['docker','--config','/proc/self/fd','-H','unix://'+str(socket)]
 def output(args):
  result=subprocess.run(docker+args,capture_output=True,text=True,timeout=8,
                        env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C.UTF-8'})
  if result.returncode!=0 or len(result.stdout)>16384:raise ValueError('Guest PostgreSQL observation failed')
  return result.stdout.strip()
 cid=output(['inspect','-f','{{.Id}}','sub2api-postgres'])
 if not re.fullmatch(r'[0-9a-f]{64}',cid):return None
 sql="""SELECT json_build_object('data_directory',current_setting('data_directory'),
        'max_wal_size_bytes',pg_size_bytes(current_setting('max_wal_size')),
        'min_wal_size_bytes',pg_size_bytes(current_setting('min_wal_size')),
        'wal_segment_bytes',pg_size_bytes(current_setting('wal_segment_size')),
        'wal_keep_bytes',pg_size_bytes(current_setting('wal_keep_size')),
        'archive_mode',current_setting('archive_mode'),
        'temp_tablespaces',current_setting('temp_tablespaces'),
        'default_tablespace',(SELECT t.spcname FROM pg_database d JOIN pg_tablespace t ON t.oid=d.dattablespace WHERE d.datname=current_database()),
        'custom_tablespaces',(SELECT count(*) FROM pg_tablespace WHERE spcname NOT IN ('pg_default','pg_global')),
        'replication_slots',(SELECT count(*) FROM pg_replication_slots))"""
 settings=json.loads(output(['exec',cid,'psql','-XqAt','-v','ON_ERROR_STOP=1','-U','sub2api','-d','sub2api','-c',sql]))
 directory=Path(settings.pop('data_directory'))
 if not directory.is_absolute() or '..' in directory.parts:return None
 mounts=json.loads(output(['inspect','-f','{{json .Mounts}}',cid]))
 covering=[(Path(row['Destination']),row) for row in mounts
           if directory.is_relative_to(Path(row['Destination']))]
 if not covering:return None
 dest,mount=max(covering,key=lambda pair:len(pair[0].parts))
 if sum(path==dest for path,_ in covering)!=1 or mount['Type'] not in ('bind','volume'):return None
 offset=Path(mount['Source'])/directory.relative_to(dest)
 if not offset.is_absolute() or '..' in offset.parts:return None
 path=root.joinpath(*offset.parts[1:])
 expected=physical['devices']['pgdata'],physical['pgdata_inode']
 inside=output(['exec',cid,'stat','-Lc','%d:%i','--',str(directory)])
 if (path.resolve(strict=True)!=path or posix_identity(path)!=expected
     or inside!='%d:%d'%expected or read_start(proc)!=guest['pid_start_ticks']
     or output(['inspect','-f','{{.Id}}','sub2api-postgres'])!=cid):return None
 if (settings['temp_tablespaces']!='' or settings['default_tablespace']!='pg_default'
     or settings['custom_tablespaces']!=0 or settings['replication_slots']!=0):return None
 sizes=None
 if DATA['postgres_database_needed'] and value['latest_stage'] in {
     'guest_application_interrupt','guest_application_resume','guest_application_reverify'}:
  sql="""SELECT json_build_object('database_bytes',pg_database_size(current_database()),
           'max_user_index_bytes',coalesce((SELECT max(pg_relation_size(i.indexrelid))
           FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'),0))"""
  sizes=json.loads(output(['exec',cid,'psql','-XqAt','-v','ON_ERROR_STOP=1','-U','sub2api','-d','sub2api','-c',sql]))
  if not all(type(sizes.get(field)) is int and sizes[field]>0 for field in ('database_bytes','max_user_index_bytes')):
   sizes=None
 return settings,sizes
for pid in sorted(owned):
 data=processes.get(pid)
 if not data or data['kind'] not in ('postgres','pg_restore','psql'):continue
 try:
  io={key:int(number.strip()) for key,number in (line.split(':',1) for line in (Path('/proc')/str(pid)/'io').read_text().splitlines()) if key in ('read_bytes','write_bytes','rchar','wchar')}
 except (FileNotFoundError,ProcessLookupError):continue
 fields=data['fields'];value['postgres_processes'].append({'pid':pid,'kind':data['kind'],
  'cpu_ms':round((int(fields[11])+int(fields[12]))*1000/os.sysconf('SC_CLK_TCK')),'start_ticks':int(fields[19]),**io})
 if data['kind']=='postgres' and value['guest_identity'] and value['postgres_disk'] is None:
  try:value['postgres_disk']=pg_disk(pid,int(fields[19]))
  except (FileNotFoundError,ProcessLookupError,ValueError):pass
application=value['latest_stage'] in {'guest_application_interrupt','guest_application_resume','guest_application_reverify'}
if (DATA['postgres_settings_needed'] or DATA['postgres_database_needed'] and application) and value['guest_identity'] and value['postgres_disk']:
 try:
  measured=pg_settings(value['guest_identity'],value['postgres_disk'])
  if measured is not None:value['postgres_settings'],value['postgres_database']=measured
 except (FileNotFoundError,ProcessLookupError,KeyError,ValueError,subprocess.TimeoutExpired):pass
value['below_12gib']=value['free_bytes']<12*1024**3
print('data='+json.dumps(value,sort_keys=True,separators=(',',':')))
'''


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.utf8_mode
            and sys.flags.dont_write_bytecode and not sys.flags.optimize):
        raise RuntimeError('fixed_interpreter_required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--watch', action='store_true')
    args = parser.parse_args()
    intent = json.loads(read_replaceable_bytes(HERE / 'drill-intent.json', max_bytes=16384))
    assert re.fullmatch(r'full-dr-[0-9a-f-]{36}', intent['drill_id'])
    assert re.fullmatch(r'[0-9]{3}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}', intent['source_release_id'])
    runner = SSHRunner(require_environment=True)
    assert not getattr(runner, 'release_id', None), 'monitor_must_not_create_remote_logs'
    locks = runpy.run_path(str(HERE / 'hold-locks.py'))
    proof = locks['require_holder'](intent)
    driver = locks['DRIVER']
    request = driver['read']('offline-request.json')
    data = {'drill_id': intent['drill_id'], 'release_id': intent['source_release_id'],
          'vm_boot_id': proof['boot_id'], 'run_binding': proof['run_binding'],
          'launch_intent_sha256': driver['sha']('drill-launch-intent.json'),
          'collector_sha256': request['collector_sha256']}
    path = HERE / 'guest-monitor.jsonl'
    data['postgres_settings_needed'] = True
    data['postgres_database_needed'] = True
    deadline = time.monotonic() + driver['read']('drill-launch-intent.json')['timeout'] + 300
    while True:
        sample_started = time.monotonic()
        code = ('DATA=' + repr(data) + '\n' + locks['CHECK_REMOTE'] + '\nverify_holder(' + repr(proof) + ')\n' + REMOTE)
        compile(code, '<monitor-remote>', 'exec')
        value = json.loads(runner.run_with_input('local_vm', 'python3 -X utf8 -I -S -B -', {'data'}, code.encode(), timeout=45).values['data'])
        assert all(value[key] == data[key] for key in ('drill_id', 'vm_boot_id', 'run_binding', 'launch_intent_sha256'))
        assert locks['require_holder'](intent) == proof, 'monitor_holder_changed'
        if path.exists():
            info = path.lstat()
            assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not getattr(info, 'st_file_attributes', 0)&0x400
        with path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        summary = {key: item for key, item in value.items() if key not in ('stages', 'postgres_processes')}
        summary['postgres_process_count'] = len(value['postgres_processes'])
        summary['restore_processes'] = [item for item in value['postgres_processes'] if item['kind'] in ('pg_restore', 'psql')]
        print(json.dumps(summary, sort_keys=True), flush=True)
        if value['postgres_settings'] is not None:
            data['postgres_settings_needed'] = False
        if value['postgres_database'] is not None:
            data['postgres_database_needed'] = False
        if not args.watch or value.get('failure') or value.get('result', {}).get('status') or time.monotonic() >= deadline:
            break
        time.sleep(max(0, 10 - (time.monotonic() - sample_started)))


if __name__ == '__main__':
    main()

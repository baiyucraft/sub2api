"""Full DR capture and same-filesystem Guest capacity policy in bytes."""

import hashlib
import inspect
import json
import re

GIB = 1024 ** 3
PRODUCTION_FIXED_BYTES = GIB
OFFSITE_FIXED_BYTES = GIB
CAPTURE_POLICY = 'full-dr-capture-v1'
VM_POST_PEAK_BYTES = 2 * GIB
VM_MIN_PREP_BYTES = 8 * GIB
GUEST_SAMPLE_MAX_GAP_NS = 60 * 10**9
ARCHIVE_LIMIT_BYTES = 8 * GIB
PLAINTEXT_ENVELOPE_BYTES = 64 * 1024**2
APP_DATA_GROWTH_BYTES = 128 * 1024**2
# Conservative growth allowances over the two-hour admission window.
WORKLOAD_GROWTH_BYTES = {
    'pg_dump_bytes':16*1024**2, 'redis_memory_bytes':8*1024**2,
    'postgres_database_bytes':128*1024**2, 'production_max_index_bytes':1024**2,
    'production_max_wal_size_bytes':0,
}
IMAGE_EXPORT_UNIT_LIMIT_BYTES = 4 * 1024**2
TRANSFER_METADATA_LIMITS = {'source-snapshot.json':1024**2,'capture-receipt.json':1024**2}
STREAM_POLICY = 'full-dr-stream-allocation-v1'
STREAM_WRITE_BYTES = 1024**2
SFTP_CONTRACT = {'ssh_py_sha256':'f71ba7e5c5ac198949679c3d636b3d0eb337d2c826d6ceacbcc45b35834ff661',
                 'parallel_min_bytes':32*1024**2,'parallel_parts':8,'sequential_download_hosts':['racknerd'],
                 'part_suffix':'.parallel-part-','assembled_suffix':'.parallel-assembled'}
EXPORT_ENGINE_BYTES = 128 * 1024**2
EXPORT_NAMES = ('app.tar','postgres.tar','redis.tar','sub2api-backup.service','sub2api-backup.timer')
UPLOAD_NAMES = ('artifact.tar.age',*TRANSFER_METADATA_LIMITS,*EXPORT_NAMES)
UPLOAD_IMAGE_SLICE = slice(1+len(TRANSFER_METADATA_LIMITS),-2)
ARCHIVE_MAX_MEMBERS = 100_000
PHASE_COPIES = {'before_capture': 2, 'before_upload': 2, 'before_runtime': 1, 'before_stage': 1, 'before_launch': 0}
ARCHIVE_LAYOUT_GROUPS = ('app_data','cert_live','cert_archive','cert_renewal','nginx_selected',
                         'nginx_release_configs','nginx_release_backups','nginx_optional','restart_input')
# The source helper accepts 31 unique Compose inputs. The absent-override
# marker and the two integrity receipts can add three files.
COMPOSE_FILE_LIMIT = 34
ARCHIVE_GENERATED_FILES = 16
ARCHIVE_GENERATED_DIRS = 13
RUNTIME_GENERATED_INODES = 128
ARCHIVE_LAYOUT_SOURCE = r'''
def capture_layout():
    import os,re,stat,subprocess
    from pathlib import Path
    device=Path('/opt/sub2api').stat().st_dev
    def tree(path,follow=False,ancestors=()):
        info=path.lstat()
        if stat.S_ISLNK(info.st_mode):
            target=path.resolve(strict=True)
            if (not follow or not target.is_relative_to('/etc/letsencrypt/archive')
                or not stat.S_ISREG(target.stat().st_mode)):
                raise ValueError('capture_layout_link')
            info=target.stat()
        if info.st_dev!=device:raise ValueError('capture_layout_device')
        if stat.S_ISREG(info.st_mode):return (1,0,info.st_size)
        if not stat.S_ISDIR(info.st_mode) or info.st_ino in ancestors:
            raise ValueError('capture_layout_special')
        return combine((0,1,0),*(tree(item,follow,ancestors+(info.st_ino,)) for item in path.iterdir()))
    def combine(*rows):
        return tuple(sum(row[i] for row in rows) for i in range(3))
    def regular(paths):
        rows=[tree(path) for path in paths]
        if any(row[:2]!=(1,0) for row in rows):raise ValueError('capture_layout_expected_file')
        return combine(*rows)
    def placeholder(path):
        return regular([path]) if os.path.lexists(path) else (1,0,0)
    nginx=Path('/etc/nginx')
    selected=[]
    for path in (nginx/'sites-enabled').iterdir():
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or path.name.endswith('.sub2api-release-backup'):continue
        result=subprocess.run(['grep','-Eq',r'^[[:space:]]*proxy_pass[[:space:]]+http://sub2api_release_backend;[[:space:]]*$','--',str(path)],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=5).returncode
        if result==0:selected.append(path)
        elif result!=1:raise ValueError('capture_layout_nginx_read')
    if len(selected)!=1:raise ValueError('capture_layout_managed_site')
    backups=nginx/'sub2api-release-backups'
    restart=Path('/opt/sub2api/releases')/RELEASE_ID/'restart-input'
    if {path.name for path in restart.iterdir()}!={'start.sh','instance','image'}:
        raise ValueError('capture_layout_restart_input')
    live=Path('/etc/letsencrypt')
    result={
        'app_data':tree(Path('/opt/sub2api/data')),
        'cert_live':tree(live/'live',True),'cert_archive':tree(live/'archive'),
        'cert_renewal':tree(live/'renewal'),
        'nginx_selected':regular([nginx/'nginx.conf',*selected]),
        'nginx_release_configs':regular(list((nginx/'conf.d').glob('sub2api-release-*.conf'))),
        'nginx_release_backups':regular(list(backups.iterdir())) if backups.is_dir() and not backups.is_symlink()
                                else placeholder(backups),
        'nginx_optional':combine(*(placeholder(path) for path in (
            nginx/'snippets/sub2api-release-ingress.conf',nginx/'conf.d/sub2api-release-observability.conf',
            Path('/etc/logrotate.d/sub2api-upstream-access')))),
        'restart_input':tree(restart),
    }
    if result['nginx_release_configs']==(0,0,0):result['nginx_release_configs']=(1,0,0)
    return {name:dict(zip(('files','dirs','logical_bytes'),row)) for name,row in sorted(result.items())}
'''


def archive_layout_limits(samples):
    if not isinstance(samples,list) or len(samples)!=2:
        raise ValueError('capture_layout_samples_invalid')
    for sample in samples:
        if not isinstance(sample,dict) or set(sample)!=set(ARCHIVE_LAYOUT_GROUPS):
            raise ValueError('capture_layout_scope_invalid')
        if any(not isinstance(row,dict) or set(row)!={'files','dirs','logical_bytes'}
               or any(type(value) is not int or value<0 for value in row.values()) for row in sample.values()):
            raise ValueError('capture_layout_entries_invalid')
    limits={group:{key:max(sample[group][key] for sample in samples) for key in ('files','dirs','logical_bytes')}
            for group in ARCHIVE_LAYOUT_GROUPS}
    files=sum(row['files'] for row in limits.values())
    dirs=sum(row['dirs'] for row in limits.values())
    if files+dirs==0 or files+dirs+COMPOSE_FILE_LIMIT+ARCHIVE_GENERATED_FILES+ARCHIVE_GENERATED_DIRS>ARCHIVE_MAX_MEMBERS:
        raise ValueError('capture_layout_native_member_limit')
    return {'groups':limits,'archive_files':files+COMPOSE_FILE_LIMIT+ARCHIVE_GENERATED_FILES,
            'archive_dirs':dirs+ARCHIVE_GENERATED_DIRS,
            'runtime_files':files+2*COMPOSE_FILE_LIMIT+RUNTIME_GENERATED_INODES,
            'runtime_dirs':dirs+RUNTIME_GENERATED_INODES}


CONFIG_ROOTS = ('app_data','nginx_root','letsencrypt_root')
CONFIG_ACCOUNTING_POLICY = 'full-dr-config-window-v2'
CONFIG_NGINX_PATHS = {
    'NGINX_INGRESS_SNIPPET':'/etc/nginx/snippets/sub2api-release-ingress.conf',
    'NGINX_OBSERVABILITY_CONF':'/etc/nginx/conf.d/sub2api-release-observability.conf',
    'NGINX_UPSTREAM_LOGROTATE':'/etc/logrotate.d/sub2api-upstream-access',
    'NGINX_SITE_BACKUP_DIR':'/etc/nginx/sub2api-release-backups',
}


def config_window_rows(window):
    if (not isinstance(window,dict) or set(window)!={'started_ns','finished_ns','same_process_pid','samples'}
            or any(type(window[key]) is not int or window[key]<=0 for key in ('started_ns','finished_ns','same_process_pid'))
            or not 0 < window['finished_ns']-window['started_ns'] <= 120*10**9):
        raise ValueError('config_window_clock_invalid')
    samples=window['samples']
    if not isinstance(samples,list) or len(samples)!=2 or any(not isinstance(row,dict) or set(row)!=
            {'started_ns','finished_ns','du_roots','du_count_links_roots','layout','logrotate_external_bytes'} for row in samples):
        raise ValueError('config_window_samples_invalid')
    archive_layout_limits([row['layout'] for row in samples])
    previous=window['started_ns']
    result=[]
    for row in samples:
        if (any(type(row[key]) is not int for key in ('started_ns','finished_ns','logrotate_external_bytes'))
                or not previous<=row['started_ns']<row['finished_ns']<=window['finished_ns']):
            raise ValueError('config_window_sample_order_invalid')
        previous=row['finished_ns']
        plain,counted=(row[key] for key in ('du_roots','du_count_links_roots'))
        if any(not isinstance(roots,dict) or set(roots)!=set(CONFIG_ROOTS)
               or any(type(size) is not int or not 0<size<2**50 for size in roots.values()) for roots in (plain,counted)):
            raise ValueError('config_root_measurement_invalid')
        groups={key:item['logical_bytes'] for key,item in row['layout'].items()}
        external=row['logrotate_external_bytes']
        if not 0<=external<=groups['nginx_optional']:
            raise ValueError('config_external_logrotate_unproven')
        # Keep each in-root archive placement, including an observability file copied in two Nginx groups.
        covered={'app_data':groups['app_data'],
                 'nginx_root':sum(groups[key] for key in groups if key.startswith('nginx_'))-external,
                 'letsencrypt_root':groups['cert_archive']+groups['cert_renewal']}
        if any(counted[key]<max(plain[key],covered[key]) for key in CONFIG_ROOTS):
            raise ValueError('config_layout_root_coverage_unproven')
        result.append({'native_du_bytes':sum(plain.values()),'count_links_bytes':sum(counted.values()),
                       'hardlink_expansion_bytes':sum(counted[key]-plain[key] for key in CONFIG_ROOTS),
                       'layout_bytes':sum(groups.values()),'covered_layout_by_root':covered,
                       'extras':{'cert_live_dereferenced_bytes':groups['cert_live'],'external_logrotate_bytes':external,
                                 'external_restart_input_bytes':groups['restart_input']}})
    return result


def config_sizing(frozen, current, limits):
    early, later=config_window_rows(frozen),config_window_rows(current)
    if current!=frozen and current['started_ns']<frozen['finished_ns']:
        raise ValueError('config_live_precedes_frozen_window')
    observed=archive_layout_limits([row['layout'] for row in current['samples']])
    if any(observed['groups'][name][key]>limit[key] for name,limit in limits['groups'].items()
           for key in ('files','dirs')):
        raise ValueError('config_live_member_inventory_changed')
    rows=early+later
    extras={key:max(row['extras'][key] for row in rows) for key in early[0]['extras']}
    expansion=max(row['hardlink_expansion_bytes'] for row in rows)
    initial=max(row['count_links_bytes'] for row in early)+sum(extras.values())
    native=max(row['native_du_bytes'] for row in later)
    # Keep each observed hardlink expansion and each genuinely separate copy, even if peaks differ by sample.
    later_bound=native+expansion+sum(extras.values())
    layout_peak=max(row['layout_bytes'] for row in rows)
    return {'policy':CONFIG_ACCOUNTING_POLICY,'native_config_bytes':native,'hardlink_expansion_bytes':expansion,
            'extras':extras,'frozen_root_plus_extras_bytes':initial,'live_root_plus_extras_bytes':later_bound,
            'layout_peak_bytes':layout_peak,'config_bound_bytes':max(initial,later_bound,layout_peak),
            'live_groups':observed['groups']}


CONFIG_WINDOW_SOURCE = r'''
def observe_config_window():
    import os,stat,subprocess,time
    from pathlib import Path

    roots=('/opt/sub2api/data','/etc/nginx','/etc/letsencrypt')
    logrotate=Path('/etc/logrotate.d/sub2api-upstream-access')
    if any(os.environ.get(key) not in (None,'',path) for key,path in CONFIG_NGINX_PATHS.items()):
        raise ValueError('config_capture_path_override_unproven')
    def storage():
        base=Path('/opt/sub2api')
        device=base.stat().st_dev
        block=os.statvfs(base).f_frsize
        boot=hashlib.sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest()
        if any(Path(path).resolve(strict=True)!=Path(path) or not Path(path).is_dir()
               or Path(path).stat().st_dev!=device for path in roots):
            raise ValueError('config_mount_identity_changed')
        return boot,device,block

    def du(count_links):
        argv=['du','-s','-B1','--apparent-size']
        if count_links:
            argv.append('--count-links')
        raw=subprocess.run([*argv,'--',*roots],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,check=True,timeout=25).stdout
        rows=[line.split(b'\t',1) for line in raw.splitlines()]
        if len(rows)!=len(roots) or any(len(row)!=2 or not row[0].isdigit() or row[1]!=os.fsencode(path)
                                       for row,path in zip(rows,roots)):
            raise ValueError('config_du_output_invalid')
        return dict(zip(CONFIG_ROOTS,(int(row[0]) for row in rows),strict=True))

    boot,device,block=storage()
    identity=observe()
    started=time.time_ns()
    samples=[]
    for _ in range(2):
        start=time.time_ns()
        native=du(False)
        counted=du(True)
        members=capture_layout()
        external=0
        if os.path.lexists(logrotate):
            info=logrotate.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_dev!=device or logrotate.resolve(strict=True)!=logrotate:
                raise ValueError('config_logrotate_identity_changed')
            external=info.st_size
        samples.append({'started_ns':start,'finished_ns':time.time_ns(),'du_roots':native,
                        'du_count_links_roots':counted,'layout':members,'logrotate_external_bytes':external})
    finished=time.time_ns()
    if storage()!=(boot,device,block) or observe()!=identity:
        raise ValueError('config_window_identity_changed')
    return {'started_ns':started,'finished_ns':finished,'same_process_pid':os.getpid(),'samples':samples}, (boot,device,block)
'''
CONFIG_ACCOUNTING_SOURCE = (
    f'CONFIG_ACCOUNTING_POLICY={CONFIG_ACCOUNTING_POLICY!r}\nCONFIG_ROOTS={CONFIG_ROOTS!r}\n'
    f'CONFIG_NGINX_PATHS={CONFIG_NGINX_PATHS!r}\n'
    f'ARCHIVE_LAYOUT_GROUPS={ARCHIVE_LAYOUT_GROUPS!r}\nCOMPOSE_FILE_LIMIT={COMPOSE_FILE_LIMIT}\n'
    f'ARCHIVE_GENERATED_FILES={ARCHIVE_GENERATED_FILES}\nARCHIVE_GENERATED_DIRS={ARCHIVE_GENERATED_DIRS}\n'
    f'ARCHIVE_MAX_MEMBERS={ARCHIVE_MAX_MEMBERS}\nRUNTIME_GENERATED_INODES={RUNTIME_GENERATED_INODES}\n'
    +'\n'.join(inspect.getsource(fn) for fn in (archive_layout_limits,config_window_rows,config_sizing))
    +ARCHIVE_LAYOUT_SOURCE+CONFIG_WINDOW_SOURCE)


def configuration_placement_matches(groups, locked, app_data_limit, config_limit):
    return (sum(row['logical_bytes'] for row in groups.values())<=config_limit
            and all(row['logical_bytes']<=(app_data_limit if name=='app_data' else locked[name]['logical_bytes'])
                    for name,row in groups.items()))


ARCHIVE_METER_SOURCE = inspect.getsource(configuration_placement_matches)+r'''
import hashlib,json,os,re,stat,subprocess,sys,tarfile
from pathlib import Path,PurePosixPath

class MeterContract(Exception):
    pass

def require(condition, reason):
    if not condition:raise MeterContract(reason)

def open_private(path, *, executable=False):
    require(path.is_absolute() and path.resolve(strict=True)==path,'path_identity')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC)
    info=os.fstat(fd)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink==1 and info.st_uid==info.st_gid==0,'file_identity')
    mode=stat.S_IMODE(info.st_mode)
    require((mode&0o100 and not mode&0o022) if executable else mode==0o600,'file_permissions')
    return fd

def fingerprint(fd):
    info=os.fstat(fd)
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_mode,info.st_nlink)

def digest(fd):
    os.lseek(fd,0,os.SEEK_SET)
    value=hashlib.sha256()
    for chunk in iter(lambda:os.read(fd,1024*1024),b''):value.update(chunk)
    os.lseek(fd,0,os.SEEK_SET)
    return value.hexdigest()

def has_locks():
    for fd,path in ((8,'/run/lock/sub2api-production-release.lock'),(9,'/run/lock/sub2api-backup-global.lock')):
        lock=Path(path);info=lock.lstat();opened=os.fstat(fd)
        require(lock.resolve(strict=True)==lock and stat.S_ISREG(info.st_mode) and info.st_uid==info.st_gid==0
                and info.st_nlink==1 and stat.S_IMODE(info.st_mode) in (0o600,0o644)
                and (info.st_dev,info.st_ino)==(opened.st_dev,opened.st_ino),'capture_lock_identity')
        info_path=Path('/proc/self/fdinfo')/str(fd)
        require(any(line.startswith('lock:') and line.split()[2:5]==['FLOCK','ADVISORY','WRITE']
                    for line in info_path.read_text().splitlines()),'capture_lock_not_held')

def member_counts(fd,unit):
    limits=CONFIG['limits']
    names={}; counts={'files':0,'dirs':0,'logical_bytes':0,'regular_allocated_bytes':0,
                     'config_files':0,'config_dirs':0,'config_logical_bytes':0,'config_allocated_bytes':0}
    variable={key:{'files':0,'dirs':0,'logical_bytes':0} for key in limits['groups']}
    spatial={
        'config/app/data':'app_data','config/certbot/live':'cert_live','config/certbot/archive':'cert_archive',
        'config/certbot/renewal':'cert_renewal','metadata/restart-input':'restart_input',
        'config/nginx/conf.d/':'nginx_release_configs','config/nginx/release-backups/':'nginx_release_backups',
        'config/nginx/sites-enabled/':'nginx_selected','config/nginx/snippets/':'nginx_optional',
        'config/nginx/logrotate/':'nginx_optional'}
    fixed_groups={'config/nginx/nginx.conf':'nginx_selected','config/nginx/observability.conf':'nginx_optional',
                  'config/nginx/observability.absent':'nginx_optional'}
    round_bytes=lambda size: (size+unit-1)//unit*unit
    def group_for(name):
        if name in fixed_groups:return fixed_groups[name]
        for directory,group in spatial.items():
            if name.startswith(directory) and (directory.endswith('/') or name==directory or name[len(directory)]=='/'):
                return group
        return None
    with os.fdopen(os.dup(fd),'rb') as raw,tarfile.open(fileobj=raw,mode='r:') as source:
        for item in source:
            name='.' if item.name in ('.','./') else item.name.removeprefix('./')
            parts=PurePosixPath(name).parts
            require(name=='.' or (parts and '/'.join(parts)==name and all(part not in ('.','..','/') for part in parts)),
                    'archive_member_path')
            require(name not in names and len(names)<CONFIG['parser_limit'] and (item.isfile() or item.isdir())
                    and item.sparse is None and not any(key.startswith('GNU.sparse') for key in item.pax_headers),
                    'archive_member_type')
            field='files' if item.isfile() else 'dirs'
            require(0<=item.size<=CONFIG['plain_limit'] and (item.isfile() or item.size==0),'archive_member_size')
            names[name]=field;counts[field]+=1
            require(counts[field]<=limits['archive_'+field],'archive_member_budget')
            counts['logical_bytes']+=item.size
            counts['regular_allocated_bytes']+=round_bytes(item.size)
            if name.startswith(('config/','metadata/restart-input')):
                counts['config_'+field]+=1;counts['config_logical_bytes']+=item.size
                counts['config_allocated_bytes']+=round_bytes(item.size)
            group=group_for(name)
            if group:
                row=variable[group];row[field]+=1;row['logical_bytes']+=item.size
                require(row[field]<=limits['groups'][group][field],'archive_group_member_budget')
    require(names.get('.')=='dirs' and all(names.get(str(PurePosixPath(name).parent))=='dirs' for name in names if name!='.'),
            'archive_parent_missing')
    require(counts['config_files']<=limits['runtime_files'] and counts['config_dirs']<=limits['runtime_dirs'],
            'runtime_member_budget')
    require(counts['logical_bytes']<=CONFIG['plain_limit'] and counts['files']>0 and counts['dirs']>0,'archive_payload_budget')
    return counts,variable

def main():
    require(os.geteuid()==0 and len(sys.argv)==6 and sys.argv[1]=='-R' and sys.argv[3]=='-o','capture_age_argv')
    os.umask(0o077)
    limit=os.environ.get('FULL_DR_CAPTURE_PLAIN_LIMIT','')
    require(re.fullmatch(r'[1-9][0-9]{0,11}',limit) and int(limit)==CONFIG['approved_plain_limit']
            and int(limit)<=8*1024**3,'capture_plain_limit')
    CONFIG['plain_limit']=int(limit)
    config_raw=os.environ.get('FULL_DR_CAPTURE_CONFIG_WITNESS','')
    require(0<len(config_raw)<=32768,'capture_config_witness_size')
    config=json.loads(config_raw)
    require(config['layout_sha256']==CONFIG['layout_sha256'] and config['bound']['policy']=='full-dr-config-window-v2',
            'capture_config_witness_scope')
    config_bound=CONFIG['config_limit_bytes']
    require(type(config_bound) is int and 0<config_bound<CONFIG['plain_limit'],'capture_config_witness_bound')
    recipient,output,plain=(Path(sys.argv[index]) for index in (2,4,5))
    directory=Path(CONFIG['output_dir']);release=CONFIG['release_id']
    stamp=re.fullmatch(r'\.full-'+re.escape(release)+r'-(\d{8}T\d{6}Z)\.tar',plain.name)
    require(stamp is not None and plain.parent==Path('/var/lib/sub2api/recovery-capture') and output.parent==directory
            and output.name=='sub2api-'+stamp[1]+'.tar.age' and recipient==directory/'recipient.txt'
            and not os.path.lexists(output),'capture_age_paths')
    directory_stat=directory.lstat()
    require(directory.resolve(strict=True)==directory and stat.S_ISDIR(directory_stat.st_mode)
            and (directory_stat.st_uid,directory_stat.st_gid,stat.S_IMODE(directory_stat.st_mode))==(0,0,0o700),
            'capture_output_identity')
    has_locks()
    lock_boot=hashlib.sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest()
    require(lock_boot==CONFIG['production_boot_sha256'],'capture_meter_boot')
    tar_fd=open_private(plain);recipient_fd=open_private(recipient);age_fd=open_private(Path(CONFIG['age']['path']),executable=True)
    os.fsync(tar_fd)
    observed=fingerprint(tar_fd);age_observed=fingerprint(age_fd)
    require(observed[0]==directory_stat.st_dev==CONFIG['device'] and 0<observed[2]<=CONFIG['plain_limit'],
            'capture_tar_allocation')
    require(age_observed[:2]==(CONFIG['age']['device'],CONFIG['age']['inode']) and digest(age_fd)==CONFIG['age']['sha256'],
            'capture_age_drift')
    require(digest(recipient_fd)==CONFIG['recipient_file_sha256'],'capture_recipient_drift')
    unit=CONFIG['allocation_unit']
    try:
        counts,groups=member_counts(tar_fd,unit)
    except tarfile.TarError:
        raise MeterContract('capture_archive_corrupt') from None
    require(configuration_placement_matches(groups,config['bound']['live_groups'],CONFIG['app_data_limit_bytes'],
                                            config_bound),'capture_config_bytes_exceed_locked_evidence')
    first_digest=digest(tar_fd)
    require(fingerprint(tar_fd)==observed and fingerprint(age_fd)==age_observed,'capture_input_drift')
    plain_physical=os.fstat(tar_fd).st_blocks*512
    require(physical_allocation_matches(plain_physical,observed[2],unit),'capture_plain_physical_limit')
    needed=CONFIG['reserve_bytes']+stream_limit(ciphertext_upper(observed[2]),unit)+3*unit
    space=os.statvfs(directory)
    require(space.f_frsize==unit and space.f_bavail*unit>=needed and space.f_favail>=4,'capture_encryption_headroom')
    has_locks()
    proc=subprocess.run([f'/proc/self/fd/{age_fd}','-R',f'/proc/self/fd/{recipient_fd}','-o',str(output),
                         f'/proc/self/fd/{tar_fd}'],pass_fds=(tar_fd,recipient_fd,age_fd),
                        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=900)
    require(proc.returncode==0,'capture_native_age_failed')
    require(first_digest==digest(tar_fd) and fingerprint(tar_fd)==observed
            and fingerprint(age_fd)==age_observed and digest(age_fd)==CONFIG['age']['sha256'],'capture_post_age_drift')
    has_locks()
    encrypted_fd=open_private(output)
    os.fsync(encrypted_fd)
    encrypted=fingerprint(encrypted_fd);encrypted_sha=digest(encrypted_fd)
    encrypted_physical=os.fstat(encrypted_fd).st_blocks*512
    after=os.statvfs(directory)
    require(encrypted==fingerprint(encrypted_fd) and encrypted[0]==observed[0] and encrypted[2]>observed[2]
            and encrypted[2]<=ciphertext_upper(observed[2])
            and physical_allocation_matches(encrypted_physical,encrypted[2],unit)
            and after.f_frsize==unit and after.f_favail>=3 and after.f_bavail*unit>=CONFIG['reserve_bytes'],
            'capture_ciphertext_identity')
    value={key:CONFIG[key] for key in ('policy','target_commit','drill_id','release_id','layout_sha256','age',
        'production_boot_sha256','device','allocation_unit','limits','parser_limit','plain_limit',
        'capacity_admission_sha256','app_data_limit_bytes')}
    value.update(schema=1,counts=counts,groups=groups,tar_inode=observed[1],plaintext_bytes=observed[2],
                 plaintext_sha256=first_digest,ciphertext_bytes=encrypted[2],ciphertext_sha256=encrypted_sha,
                 config_sizing_sha256=hashlib.sha256(config_raw.encode()).hexdigest(),config_bound_bytes=config_bound,
                 plaintext_allocated_bytes=plain_physical,ciphertext_allocated_bytes=encrypted_physical,
                 before_encryption_free_bytes=space.f_bavail*unit,before_encryption_free_inodes=space.f_favail,
                 after_encryption_free_bytes=after.f_bavail*unit,after_encryption_free_inodes=after.f_favail)
    receipt=directory/'archive-capacity-meter.json'
    fd=os.open(receipt,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'wb') as out:
        out.write(json.dumps(value,sort_keys=True,separators=(',',':')).encode());out.flush();os.fsync(out.fileno())

if __name__=='__main__':
    try:main()
    except MeterContract as error:
        raise SystemExit('capture_stage=archive_capacity_meter reason='+str(error)) from None
    except (OSError,ValueError,tarfile.TarError,subprocess.SubprocessError):
        raise SystemExit('capture_stage=archive_capacity_meter') from None
'''
SEED_ALLOCATION_SOURCE = r'''
def seed_allocation(root, device, block):
    import os
    import stat
    from pathlib import Path
    root = Path(root)
    if root.resolve(strict=True) != root or not root.is_dir():
        raise RuntimeError('seed_root_not_canonical')
    entries = {}
    def add(path):
        info = path.lstat()
        if info.st_dev != device:
            raise RuntimeError('seed_device_drift')
        entries.setdefault(info.st_ino, info)
    add(root)
    for parent, directories, files in os.walk(root, followlinks=False):
        for name in directories + files:
            add(Path(parent) / name)
    existing = sum(info.st_blocks * 512 for info in entries.values())
    data = sum(max(info.st_blocks * 512,
                   ((info.st_size + block - 1) // block) * block if stat.S_ISREG(info.st_mode) else block)
               for info in entries.values())
    return existing, data + len(entries) * block, len(entries)
'''


def allocated(size, block):
    if type(block) is not int or block <= 0 or block & (block - 1):
        raise ValueError('filesystem_allocation_unit_invalid')
    if type(size) is not int or size < 0:
        raise ValueError('filesystem_capacity_size_invalid')
    return ((size + block - 1) // block) * block


def stream_allocation(size, block):
    data = allocated(size, block)
    # One filesystem block per bounded write window plus one file-level block.
    # This is an admitted ceiling. A filesystem may consume more and must then stop.
    overhead = (1 + (size + STREAM_WRITE_BYTES - 1) // STREAM_WRITE_BYTES) * block
    return {'logical_bytes':size,'data_bytes':data,'overhead_bytes':overhead,'physical_limit_bytes':data+overhead}


def stream_limit(size, block):
    return stream_allocation(size, block)['physical_limit_bytes']


def physical_allocation_matches(actual, size, block, *, resident=False):
    return (type(actual) is int and 0 <= actual <= stream_limit(size,block)
            and (actual % block == 0 and actual >= allocated(size,block)
                 or resident and size <= min(1024,block) and (actual==0 or size<=actual<=min(1024,block))))


def ciphertext_upper(plain):
    return plain + ((plain + 65535) // 65536) * 16 + 65536


def filesystem_sample(fd, device, block):
    import os

    info, fs = os.fstat(fd), os.fstatvfs(fd)
    if info.st_dev != device or fs.f_frsize != block:
        raise RuntimeError('stream_filesystem_changed')
    return fs.f_bavail * block, fs.f_favail


def write_bounded_stream(path, source, device, block, expected, maximum, reserve, future_inodes, guard):
    import os

    if maximum != stream_limit(expected,block) or expected <= 0 or reserve <= 0 or future_inodes < 0:
        raise RuntimeError('stream_plan_invalid')
    parent = os.path.dirname(path)
    parent_fd = os.open(parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        before, inodes = filesystem_sample(parent_fd,device,block)
        if before < reserve + maximum or inodes < future_inodes + 1:
            raise RuntimeError('stream_initial_capacity_unavailable')
        fd = os.open(os.path.basename(path),os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=parent_fd)
        with os.fdopen(fd,'wb',buffering=0) as output:
            total = physical = 0
            low_water = before
            while chunk := source.read(STREAM_WRITE_BYTES):
                next_size = total + len(chunk)
                free, inodes_now = filesystem_sample(fd,device,block)
                if (next_size > expected or free < reserve + maximum - physical
                        or inodes_now < future_inodes):
                    raise RuntimeError('stream_write_budget_exhausted')
                if output.write(chunk) != len(chunk):
                    raise RuntimeError('stream_short_write')
                pending=os.fstat(fd).st_blocks*512
                pending_free,pending_inodes=filesystem_sample(fd,device,block)
                low_water=min(low_water,free,pending_free)
                if (pending>stream_limit(next_size,block) or pending>maximum
                        or pending_free<reserve or pending_inodes<future_inodes):
                    raise RuntimeError('stream_pending_allocation_invalid')
                os.fsync(fd)
                info = os.fstat(fd)
                physical = info.st_blocks * 512
                after, inodes_now = filesystem_sample(fd,device,block)
                low_water = min(low_water,free,after)
                if (info.st_size != next_size or info.st_nlink != 1
                        or not physical_allocation_matches(physical,next_size,block)
                        or physical > maximum or after < reserve + maximum - physical
                        or inodes_now < future_inodes):
                    raise RuntimeError('stream_intermediate_allocation_invalid')
                total = next_size
                if total % (8 * STREAM_WRITE_BYTES) == 0:
                    guard()
            os.fsync(fd)
            os.fsync(parent_fd)
            info = os.fstat(fd)
            final = info.st_blocks * 512
            after, inodes_now = filesystem_sample(fd,device,block)
            low_water = min(low_water,after)
            if (total != expected or info.st_size != expected or info.st_nlink != 1
                    or final < physical or not physical_allocation_matches(final,expected,block)
                    or low_water < reserve or inodes_now < future_inodes):
                raise RuntimeError('stream_terminal_allocation_invalid')
            return {'allocated_bytes':final,'low_water_bytes':low_water,'inode':info.st_ino,
                    'before_free_bytes':before,'before_free_inodes':inodes,
                    'after_free_bytes':after,'free_inodes':inodes_now}
    finally:
        os.close(parent_fd)


STREAM_ALLOCATION_SOURCE = f'STREAM_WRITE_BYTES = {STREAM_WRITE_BYTES}\n' + '\n'.join(
    inspect.getsource(fn) for fn in (allocated,stream_allocation,stream_limit,physical_allocation_matches,
                                    ciphertext_upper,filesystem_sample,write_bounded_stream))


def local_storage(path):
    import ctypes
    import os
    import shutil

    before = path.stat()
    if not path.is_dir() or path.resolve(strict=True) != path:
        raise RuntimeError('unsafe_local_storage')
    if os.name == 'nt':
        from ctypes import wintypes
        volume = ctypes.create_unicode_buffer(32768)
        api = ctypes.windll.kernel32
        if not api.GetVolumePathNameW(str(path),volume,len(volume)):
            raise RuntimeError('local_volume_unavailable')
        filesystem=ctypes.create_unicode_buffer(64)
        if not api.GetVolumeInformationW(volume,None,0,None,None,None,filesystem,len(filesystem)):
            raise RuntimeError('local_filesystem_type_unavailable')
        resident=filesystem.value.upper()=='NTFS'
        cluster,sector,free_clusters,total_clusters = (wintypes.DWORD() for _ in range(4))
        if not api.GetDiskFreeSpaceW(volume,ctypes.byref(cluster),ctypes.byref(sector),
                                    ctypes.byref(free_clusters),ctypes.byref(total_clusters)):
            raise RuntimeError('local_disk_allocation_unavailable')
        block, inodes = cluster.value * sector.value, None
        free = shutil.disk_usage(path).free
    else:
        fs = os.statvfs(path)
        block, inodes = fs.f_frsize, fs.f_favail
        free = fs.f_bavail * block
        resident=False
    after = path.stat()
    if (before.st_dev,before.st_ino) != (after.st_dev,after.st_ino):
        raise RuntimeError('local_filesystem_changed')
    allocated(0,block)
    return {'device':before.st_dev,'directory_inode':before.st_ino,'allocation_unit':block,
            'available_bytes':free,'free_inodes':inodes,'resident_files':resident}


def local_file_allocation(path, size, device):
    import os
    import stat

    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve(strict=True) != path
            or (info.st_size,info.st_dev) != (size,device)):
        raise RuntimeError('local_file_allocation_identity_changed')
    if os.name != 'nt':
        return info.st_blocks * 512
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class FileStandardInfo(ctypes.Structure):
        _fields_ = [('allocation',ctypes.c_int64),('end',ctypes.c_int64),('links',wintypes.DWORD),
                    ('delete_pending',ctypes.c_ubyte),('directory',ctypes.c_ubyte)]

    read_info = ctypes.windll.kernel32.GetFileInformationByHandleEx
    read_info.argtypes = (wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD)
    value = FileStandardInfo()
    with path.open('rb') as stream:
        opened = os.fstat(stream.fileno())
        if ((opened.st_dev,opened.st_ino,opened.st_size) != (info.st_dev,info.st_ino,size)
                or not read_info(msvcrt.get_osfhandle(stream.fileno()),1,ctypes.byref(value),ctypes.sizeof(value))
                or (value.end,value.links,value.delete_pending,value.directory) != (size,1,0,0)):
            raise RuntimeError('local_file_physical_allocation_unavailable')
    return value.allocation


def source_copy_budget(sizes, block):
    return sum(stream_limit(size,block) for size in sizes)


def sftp_file_budget(size, block, *, host, direction):
    if direction not in ('upload','download') or type(size) is not int or size<=0:
        raise ValueError('invalid_transfer_file')
    parallel=(size>=SFTP_CONTRACT['parallel_min_bytes']
              and (direction=='upload' or host not in SFTP_CONTRACT['sequential_download_hosts']))
    parts=SFTP_CONTRACT['parallel_parts'] if parallel else 0
    part_sizes=[]
    if parts:
        length,extra=divmod(size,parts)
        part_sizes=[length+int(index<extra) for index in range(parts)]
    complete=stream_limit(size,block)
    return {'part_sizes':part_sizes,'parts_physical_limit_bytes':source_copy_budget(part_sizes,block),
            'complete_physical_limit_bytes':complete,'peak_inodes':parts+1,
            'peak_bytes':complete+source_copy_budget(part_sizes,block)}


def sftp_pending_peak(sizes, block, *, host, direction):
    occupied=peak=inodes=0
    for index,size in enumerate(sizes):
        step=sftp_file_budget(size,block,host=host,direction=direction)
        peak=max(peak,occupied+step['peak_bytes'])
        inodes=max(inodes,index+step['peak_inodes'])
        occupied+=step['complete_physical_limit_bytes']
    return peak,inodes


def vm_copy_policy(capacity):
    metrics=capacity['vm_metrics']
    breakdown=capacity['vm_breakdown']
    return {'device':metrics['vm_device'],'block':metrics['vm_block_bytes'],
            'before_bytes':breakdown['vm_non_sftp_peak_bytes'],
            'reserve_bytes':breakdown['vm_non_sftp_peak_bytes']-breakdown['input_single_copy_bytes'],
            'required_inodes':breakdown['vm_non_sftp_required_inodes'],
            'transfer_floor_bytes':breakdown['native_vm_technical_floor_bytes']}


def vm_copy_step(policy, sizes):
    return dict(policy,physical_limit_bytes=stream_limit(sizes[0],policy['block']),
                step_reserve_bytes=policy['reserve_bytes']+source_copy_budget(sizes[1:],policy['block']),
                future_inodes=policy['required_inodes']+len(sizes)-1)


def vm_upload_step(policy, sizes):
    step=vm_copy_step(policy,sizes)
    block=step['block']
    transfer=sftp_file_budget(sizes[0],block,host='local_vm',direction='upload')
    pre,pre_inodes=sftp_pending_peak(sizes,block,host='local_vm',direction='upload')
    post,post_inodes=sftp_pending_peak(sizes[1:],block,host='local_vm',direction='upload')
    floor=step['transfer_floor_bytes']+export_directory_budget(block)
    return dict(step,sftp=transfer,before_required_bytes=max(floor+pre,step['step_reserve_bytes']+step['physical_limit_bytes']),
                before_required_inodes=max(pre_inodes+1,step['future_inodes']+1),
                after_required_bytes=max(floor+post,step['step_reserve_bytes']),
                after_required_inodes=max(post_inodes+1,step['future_inodes']))


def vm_copy_matches(witness, policy, sizes):
    step=vm_upload_step(policy,sizes)
    return (all(witness.get(key)==value for key,value in step.items())
            and physical_allocation_matches(witness['allocated_bytes'],sizes[0],step['block'])
            and witness['before_free_bytes']>=step['before_required_bytes']
            and witness['before_free_inodes']>=step['before_required_inodes']
            and witness['after_free_bytes']>=step['after_required_bytes']
            and witness['after_free_inodes']>=step['after_required_inodes']
            and witness['checkpoints_absent_after_publish'] is True
            and witness['published_allocated_bytes']==witness['allocated_bytes']
            and witness['published_free_bytes']>=step['after_required_bytes']
            and witness['published_free_inodes']>=step['after_required_inodes'])


def guest_input_copy_matches(row, step, name, digest, size):
    return (row['name']==name and row['sha256']==digest and all(row[key]==value for key,value in step.items())
            and physical_allocation_matches(row['allocated_bytes'],size,step['block'])
            and row['before_free_bytes']>=step['step_reserve_bytes']+step['physical_limit_bytes']
            and row['before_free_inodes']>=step['future_inodes']+1
            and min(row['before_free_bytes'],row['after_free_bytes'])>=row['low_water_bytes']>=step['step_reserve_bytes']
            and row['free_inodes']>=step['future_inodes'])


def production_export_plan(measurement, block):
    lengths, _ = measured_export_limits(measurement, block)
    return [dict(name=name,**stream_allocation(size,block)) for name,size in zip(EXPORT_NAMES,lengths,strict=True)]


def export_directory_budget(block):
    return 2 * block


def export_write_budget(plan, block, *, new_directory=False):
    return (sum(row['physical_limit_bytes'] for row in plan)+EXPORT_ENGINE_BYTES
            +(export_directory_budget(block) if new_directory else 0))


def production_entry_witness(text):
    return [{'free_bytes':int(free),'free_inodes':int(inodes)} for free,inodes in
            (pair.split(':') for pair in text.removesuffix(',').split(','))]


def production_entry_matches(paths, remaining, block, *, new_directory=False):
    free=PRODUCTION_FIXED_BYTES+export_write_budget(remaining,block,new_directory=new_directory)
    inodes=len(remaining)+len(EXPORT_NAMES[3:])+4+int(new_directory)
    # The five standard paths are sampled in the reported order. An existing export directory is sampled as path six.
    return (len(paths)==(5 if new_directory else 6)
            and all(set(row)=={'free_bytes','free_inodes'} and type(row['free_bytes']) is int
                    and type(row['free_inodes']) is int and row['free_bytes']%block==0
                    and row['free_bytes']>=free and row['free_inodes']>=inodes for row in paths))


def upload_sizes(ciphertext, metadata, streams):
    if (len(metadata)!=len(TRANSFER_METADATA_LIMITS)
            or not all(type(size) is int and 0<size<=limit
                       for size,limit in zip(metadata,TRANSFER_METADATA_LIMITS.values(),strict=True))):
        raise ValueError('vm_upload_metadata_size_outside_limit')
    if len(streams)!=len(EXPORT_NAMES) or not all(type(size) is int and size>0 for size in (ciphertext,*streams)):
        raise ValueError('vm_upload_stream_sizes_invalid')
    return [ciphertext,*metadata,*streams]


def read_transfer_metadata_lengths(directory):
    from release.atomic import read_replaceable_bytes

    sizes=[]
    for name,limit in TRANSFER_METADATA_LIMITS.items():
        original=read_replaceable_bytes(directory/name,max_bytes=limit)
        if not original or original!=read_replaceable_bytes(directory/'source'/name,max_bytes=limit):
            raise ValueError('vm_upload_metadata_copy_differs')
        sizes.append(len(original))
    return sizes


def transfer_sizes(measurement, plain, block):
    logical, _ = measured_export_limits(measurement,block)
    return upload_sizes(ciphertext_upper(plain),list(TRANSFER_METADATA_LIMITS.values()),logical)


def controller_capture_need(measurement, admission, production_block, local_block):
    sizes=transfer_sizes(measurement,admission['plain_limit_bytes'],production_block)
    peak,_=sftp_pending_peak(sizes,local_block,host='racknerd',direction='download')
    return PRODUCTION_FIXED_BYTES+export_directory_budget(local_block)+peak


def production_reserve_plan(plain, redis, images, block, plan):
    cipher = ciphertext_upper(plain)
    capture = stream_limit(plain,block)+stream_limit(cipher,block)+stream_limit(plain,block)
    capture += stream_limit(redis,block)
    legacy_export = plain + 2 * allocated(images,block) + EXPORT_ENGINE_BYTES
    export = max(legacy_export,stream_limit(cipher,block)+export_write_budget(plan,block,new_directory=True))
    return capture,export


PRODUCTION_PEAK_SOURCE = STREAM_ALLOCATION_SOURCE + f'\nEXPORT_ENGINE_BYTES = {EXPORT_ENGINE_BYTES}\n' + '\n'.join(
    inspect.getsource(fn) for fn in (export_directory_budget,export_write_budget,production_reserve_plan))


def production_budget(row, measurement, layout, layout_sha256):
    """Derive amounts from observed inputs, including the untouched root counters."""
    block=int(row['production_block_bytes'])
    device=int(row['production_device'])
    if ((device,block,row['capacity_boot_sha256'])!=(layout['device'],layout['allocation_unit'],layout['boot_sha256'])
            or any((item['device'],item['block'])!=(device,block) for item in measurement['storage_before']+measurement['storage_after'])):
        raise ValueError('production_budget_filesystem_changed')
    witness=json.loads(row['config_sizing'])
    window=witness['window']
    if (set(witness)!={'layout_sha256','window','bound'} or witness['layout_sha256']!=layout_sha256
            or not int(row['capacity_observed_at'])<=window['started_ns']//10**9<=window['finished_ns']//10**9
            <=int(row['capacity_observed_at'])+180):
        raise ValueError('production_config_witness_scope_invalid')
    config=config_sizing(layout['config_window'],window,layout['limits'])
    if witness['bound']!=config:
        raise ValueError('production_config_witness_numbers_changed')
    dump,redis,pg,objects=(int(row[key]) for key in ('pg_dump_bytes','redis_memory_bytes','postgres_database_bytes','config_root_objects'))
    names=('root_free_bytes','docker_free_bytes','containerd_free_bytes','releases_free_bytes','work_free_bytes','pg_free_bytes','wal_free_bytes')
    frees=[int(row[key]) for key in names]
    inode_samples = row['storage_free_inodes'].split(',')
    if (len(inode_samples) != len(names)
            or any(not re.fullmatch(r'0|[1-9][0-9]{0,14}', value) for value in inode_samples)
            or min(dump,redis,pg,objects,*frees)<=0 or int(row['storage_filesystems'])!=1):
        raise ValueError('production_workload_measurement_invalid')
    images=sum(item['image_size_bytes'] for item in measurement['images'])
    plain=sum(allocated(value,block) for value in (dump,redis,config['config_bound_bytes']))+PLAINTEXT_ENVELOPE_BYTES
    growth=max(GIB,allocated(pg//20,block))
    plan=production_export_plan(measurement,block)
    capture,export=production_reserve_plan(plain,redis,images,block,plan)
    capture+=growth
    free=min(frees)
    return {'native_config_bytes':config['native_config_bytes'],'copied_config_bytes':config['config_bound_bytes'],
            'image_inventory_bytes':images,'source_archive_budget_bytes':plain,'growth_margin_bytes':growth,
            'capture_peak_bytes':capture,'export_peak_bytes':export,'projected_free_bytes':free-max(capture,export),
            'capacity_available_min_bytes':free,'capacity_floor_bytes':PRODUCTION_FIXED_BYTES,
            'capacity_available_min_inodes':min(map(int, inode_samples)),
            'production_capture_need_inodes':2*objects+256}


def production_peaks_match(row, measurement, layout, layout_sha256):
    expected=production_budget(row,measurement,layout,layout_sha256)
    ready = (expected['projected_free_bytes'] >= PRODUCTION_FIXED_BYTES
             and expected['source_archive_budget_bytes'] <= ARCHIVE_LIMIT_BYTES
             and expected['capacity_available_min_inodes'] >= expected['production_capture_need_inodes'])
    return (all(int(row[key])==value for key,value in expected.items())
            and row['capacity_ready']==('true' if ready else 'false'))


def frozen_config_growth(layout):
    window=layout['config_window']
    basis=config_sizing(window,window,layout['limits'])
    app_base=max(row['du_count_links_roots']['app_data'] for row in window['samples'])
    return {'app_data_base_bytes':app_base,'app_data_growth_bytes':APP_DATA_GROWTH_BYTES,
            'app_data_limit_bytes':app_base+APP_DATA_GROWTH_BYTES,
            'config_limit_bytes':basis['config_bound_bytes']+APP_DATA_GROWTH_BYTES}


def config_growth_matches(config, admission):
    bound=config['bound']
    limit=admission['config']
    return (bound['config_bound_bytes']<=limit['config_limit_bytes']
            and bound['live_groups']['app_data']['logical_bytes']<=limit['app_data_limit_bytes']
            and all(row['du_count_links_roots']['app_data']<=limit['app_data_limit_bytes']
                    for row in config['window']['samples']))


def growth_admission(row, measurement, layout, layout_sha256):
    if not production_peaks_match(row,measurement,layout,layout_sha256) or row['capacity_ready']!='true':
        raise ValueError('initial_production_workload_unproven')
    block=layout['allocation_unit']
    config=frozen_config_growth(layout)
    baseline={key:int(row[key]) for key in WORKLOAD_GROWTH_BYTES}
    limits={key:value+WORKLOAD_GROWTH_BYTES[key] for key,value in baseline.items()}
    baseline['production_observed_wal_bytes']=int(row['production_observed_wal_bytes'])
    limits['production_observed_wal_bytes']=limits['production_max_wal_size_bytes']
    if any(value<=0 for value in baseline.values()):
        raise ValueError('growth_baseline_invalid')
    plain=sum(allocated(value,block) for value in (limits['pg_dump_bytes'],limits['redis_memory_bytes'],
                                                   config['config_limit_bytes']))+PLAINTEXT_ENVELOPE_BYTES
    capture,export=production_reserve_plan(plain,limits['redis_memory_bytes'],int(row['image_inventory_bytes']),block,
                                           production_export_plan(measurement,block))
    growth=max(GIB,allocated(limits['postgres_database_bytes']//20,block))
    plan={'schema':1,'layout_sha256':layout_sha256,'config':config,'workload_baseline':baseline,'workload_limits':limits,
          'plain_limit_bytes':plain,'capture_peak_bytes':capture+growth,'export_peak_bytes':export,
          'growth_margin_bytes':growth,'required_inodes':int(row['production_capture_need_inodes'])}
    if not workload_within_admission(row,plan):
        raise ValueError('initial_growth_admission_unavailable')
    return plan


def workload_within_admission(row, admission):
    return (config_growth_matches(json.loads(row['config_sizing']),admission)
            and all(0<int(row[key])<=limit for key,limit in admission['workload_limits'].items())
            and 0 < int(row['production_capture_need_inodes']) <= admission['required_inodes']
                <= int(row['capacity_available_min_inodes'])
            and 0<int(row['source_archive_budget_bytes'])<=admission['plain_limit_bytes']<=ARCHIVE_LIMIT_BYTES
            and 0<int(row['growth_margin_bytes'])<=admission['growth_margin_bytes']
            and 0<int(row['capture_peak_bytes'])<=admission['capture_peak_bytes']
            and 0<int(row['export_peak_bytes'])<=admission['export_peak_bytes']
            and int(row['capacity_available_min_bytes'])>=PRODUCTION_FIXED_BYTES+
                max(admission['capture_peak_bytes'],admission['export_peak_bytes']))


def admitted_source(row, admission, *, initial=False):
    result=dict(row,**admission['workload_limits'],copied_config_bytes=admission['config']['config_limit_bytes'])
    if initial:
        result['source_archive_budget_bytes']=admission['plain_limit_bytes']
    return result


def production_locked_capture_matches(receipt, execution, admission):
    checks = {'device':'production_device', 'block_bytes':'production_block_bytes','sample_ns':'capacity_sample_ns'}
    expected_fields = set(checks) | {'policy','boot_sha256','checked_ns','reserve_bytes','peak_bytes','required_inodes',
                                     'required_bytes','available_bytes','available_inodes'}
    if not isinstance(receipt,dict) or set(receipt)!=expected_fields or receipt['policy']!=CAPTURE_POLICY:
        return False
    if not all(type(receipt[key]) is int and receipt[key]>0 for key in expected_fields - {'boot_sha256','policy'}):
        return False
    return (
        all(receipt[key]==int(execution[field]) for key,field in checks.items())
        and receipt['peak_bytes']==admission['capture_peak_bytes']
        and int(execution['production_capture_need_inodes'])<=receipt['required_inodes']==admission['required_inodes']
        and receipt['boot_sha256']==execution['capacity_boot_sha256']
        and 0<=receipt['checked_ns']-receipt['sample_ns']<=300_000_000_000
        and receipt['checked_ns']>=int(execution['capacity_capture_ns'])
        and int(execution['capacity_available_min_bytes'])>=receipt['required_bytes']
        and int(execution['capacity_available_min_inodes'])>=receipt['required_inodes']
        and receipt['available_bytes']>=receipt['required_bytes']==receipt['peak_bytes']+PRODUCTION_FIXED_BYTES
        and receipt['available_bytes']%receipt['block_bytes']==0
        and receipt['reserve_bytes']==PRODUCTION_FIXED_BYTES
        and receipt['available_inodes']>=receipt['required_inodes']
    )


def image_tar_bound(total_image_bytes, production_block):
    # Three image Size readings arrive as an aggregate before capture. Each
    # bounded stream has twice its individually rounded Size as its ceiling.
    return 2 * (allocated(int(total_image_bytes), production_block)+2*production_block)


def measured_export_limits(measurement, block):
    images=measurement['images']
    units=measurement['units']
    if ([row['role'] for row in images]!=['app','postgres','redis']
        or [row['name'] for row in units]!=['sub2api-backup.service','sub2api-backup.timer']):
        raise ValueError('export_measurement_inventory_invalid')
    logical=[row['archive_bytes'] for row in images]+[row['bytes'] for row in units]
    if not all(type(size) is int and size>0 for size in logical):
        raise ValueError('export_measurement_sizes_invalid')
    return logical,[allocated(size,block) for size in logical]


def transfer_upper(capacity, measurement=None, *, receiving_block=None):
    block=int(capacity['production_block_bytes'])
    if measurement is None:
        images=image_tar_bound(capacity['image_inventory_bytes'],block)
        metadata=sum(TRANSFER_METADATA_LIMITS.values())
        return images,int(capacity['source_archive_budget_bytes'])+images+2*IMAGE_EXPORT_UNIT_LIMIT_BYTES+metadata
    receiving_block=block if receiving_block is None else receiving_block
    archive=int(capacity['source_archive_budget_bytes'])
    sizes=transfer_sizes(measurement,archive,block)
    return source_copy_budget(sizes[UPLOAD_IMAGE_SLICE],receiving_block),source_copy_budget(sizes,receiving_block)


def archive_meter_matches(meter, layout, capture, intent, execution, layout_sha256, admission):
    witness=execution['config_sizing']
    config=json.loads(witness)['bound']
    bindings={'schema':1,'policy':'full-dr-archive-placement-v1','target_commit':intent['target_commit'],
              'drill_id':intent['drill_id'],'release_id':intent['source_release_id'],
              'layout_sha256':layout_sha256,'age':layout['age'],'production_boot_sha256':layout['boot_sha256'],
              'device':int(execution['production_device']),'allocation_unit':int(execution['production_block_bytes']),
              'limits':layout['limits'],'parser_limit':ARCHIVE_MAX_MEMBERS,
              'plain_limit':admission['plain_limit_bytes'],
              'capacity_admission_sha256':execution['capacity_admission_sha256'],
              'app_data_limit_bytes':admission['config']['app_data_limit_bytes'],
              'config_sizing_sha256':hashlib.sha256(witness.encode()).hexdigest(),
              'config_bound_bytes':admission['config']['config_limit_bytes'],
              'plaintext_sha256':capture['recovery_point_sha256'],'ciphertext_sha256':capture['artifact_sha256'],
              'ciphertext_bytes':capture['artifact_bytes']}
    free_fields={'before_encryption_free_bytes','after_encryption_free_bytes'}
    inode_fields={'before_encryption_free_inodes','after_encryption_free_inodes'}
    if not isinstance(meter,dict) or set(meter)!=set(bindings)|free_fields|inode_fields|{
            'counts','groups','tar_inode','plaintext_bytes','plaintext_allocated_bytes','ciphertext_allocated_bytes'}:
        return False
    if any(meter[key]!=value for key,value in bindings.items()):return False
    counts=meter['counts'];groups=meter['groups'];limits=layout['limits'];block=meter['allocation_unit']
    expected={'files','dirs','logical_bytes','regular_allocated_bytes','config_files','config_dirs',
              'config_logical_bytes','config_allocated_bytes'}
    if (not isinstance(counts,dict) or set(counts)!=expected or any(type(v) is not int or v<=0 for v in counts.values())
        or not isinstance(groups,dict) or set(groups)!=set(ARCHIVE_LAYOUT_GROUPS)):
        return False
    return (all(isinstance(row,dict) and set(row)=={'files','dirs','logical_bytes'} and all(type(v) is int and v>=0 for v in row.values())
                and all(row[key]<=limits['groups'][name][key] for key in ('files','dirs')) for name,row in groups.items())
            and configuration_placement_matches(groups,config['live_groups'],bindings['app_data_limit_bytes'],bindings['config_bound_bytes'])
            and type(meter['tar_inode']) is int and meter['tar_inode']>0
            and type(meter['plaintext_bytes']) is int and counts['logical_bytes']<=meter['plaintext_bytes']<=meter['plain_limit']
            and physical_allocation_matches(meter['plaintext_allocated_bytes'],meter['plaintext_bytes'],block)
            and physical_allocation_matches(meter['ciphertext_allocated_bytes'],meter['ciphertext_bytes'],block)
            and all(type(meter[key]) is int and meter[key]%block==0 for key in free_fields)
            and all(type(meter[key]) is int for key in inode_fields)
            and meter['before_encryption_free_bytes']>=PRODUCTION_FIXED_BYTES+stream_limit(
                ciphertext_upper(meter['plaintext_bytes']),block)+3*block
            and meter['after_encryption_free_bytes']>=PRODUCTION_FIXED_BYTES
            and meter['before_encryption_free_inodes']>=4 and meter['after_encryption_free_inodes']>=3
            and meter['plaintext_bytes']<meter['ciphertext_bytes']
            <=meter['plaintext_bytes']+((meter['plaintext_bytes']+65535)//65536)*16+65536
            and counts['files']<=limits['archive_files'] and counts['dirs']<=limits['archive_dirs']
            and counts['files']+counts['dirs']<=ARCHIVE_MAX_MEMBERS
            and counts['config_files']<=counts['files'] and counts['config_dirs']<=counts['dirs']
            and counts['config_logical_bytes']<=counts['config_allocated_bytes']<=counts['regular_allocated_bytes']
            and counts['logical_bytes']<=counts['regular_allocated_bytes']
            and counts['regular_allocated_bytes']%block==counts['config_allocated_bytes']%block==0)


def guest_restore_capacity(capacity):
    metrics = capacity['vm_metrics']
    policy = metrics['guest_storage_policy']
    if not policy:
        return None
    block = metrics['vm_block_bytes']
    phase = capacity['vm_breakdown']['guest_phase_additional_bytes']['redis_and_application_interrupt']
    return {'policy':policy,'required_free_bytes':allocated(phase+VM_POST_PEAK_BYTES,block),
            'allocation_unit':block}


def receiving_source(capacity, artifact_bytes, export, meter, metadata_lengths):
    records=export['records']
    names=tuple(row['role']+'.tar' if 'role' in row else row['name'] for row in records)
    if names!=EXPORT_NAMES:
        raise ValueError('invalid_exported_storage_sizes')
    sizes=upload_sizes(artifact_bytes,metadata_lengths,[row['bytes'] for row in records])
    plain=meter['plaintext_bytes']
    block=int(capacity['production_block_bytes'])
    if (type(plain) is not int or not 0<plain<=meter['plain_limit']<=ARCHIVE_LIMIT_BYTES
            or not plain<artifact_bytes==meter['ciphertext_bytes']<=ciphertext_upper(plain)
            or block!=meter['allocation_unit']
            or not physical_allocation_matches(meter['plaintext_allocated_bytes'],plain,block)
            or not physical_allocation_matches(meter['ciphertext_allocated_bytes'],artifact_bytes,block)):
        raise ValueError('invalid_ciphertext_or_plaintext_allocation')
    return dict(capacity,artifact_plaintext_bytes=plain,artifact_ciphertext_bytes=artifact_bytes,
                image_transfer_bytes=sum(sizes[UPLOAD_IMAGE_SLICE]),
                source_stream_lengths=sizes,
                image_inventory_bytes=int(capacity['image_inventory_bytes']))


def export_directory_matches(row, device, block, inode):
    return (isinstance(row,dict) and row.get('device')==device and row.get('block')==block
            and type(row.get('inode')) is int and row['inode']==inode and inode>0
            and type(row.get('allocated_bytes')) is int and 0<row['allocated_bytes']<=export_directory_budget(block)
            and row['allocated_bytes']%block==0)


def production_export_matches(export, execution, intent):
    evidence=export.get('capacity')
    records=export['records']
    block=int(execution['production_block_bytes'])
    device=int(execution['production_device'])
    if not isinstance(evidence,dict) or not isinstance(evidence.get('streams'),list):
        return False
    streams=evidence['streams']
    plan=intent['streams']
    directory=evidence.get('directory')
    return (intent['policy']==evidence.get('policy')==STREAM_POLICY
            and device==intent['device']==evidence.get('device')
            and block==intent['allocation_unit']==evidence.get('allocation_unit')
            and PRODUCTION_FIXED_BYTES==intent['reserve_bytes']==evidence.get('reserve_bytes')
            and len(streams)==len(records)==len(plan)==len(EXPORT_NAMES)
            and intent['initial_write_peak_bytes']==export_write_budget(plan,block,new_directory=True)
            and isinstance(directory,dict) and export_directory_matches(directory,device,block,directory.get('inode'))
            and production_entry_matches(directory['paths'],plan,block,new_directory=True)
            and all(expected==dict(name=name,**stream_allocation(record['bytes'],block))
                    and record.get('name',str(record.get('role'))+'.tar')==name
                    and all(row.get(key)==value for key,value in expected.items())
                    and row['sha256']==record['sha256'] and type(row['inode']) is int and row['inode']>0
                    and physical_allocation_matches(row['allocated_bytes'],record['bytes'],block)
                    and row['allocated_overhead_bytes']==row['allocated_bytes']-expected['data_bytes']
                    and all(export_directory_matches(row.get(key),device,block,directory['inode'])
                            for key in ('directory_before','directory_after'))
                    and production_entry_matches(row['entry_paths'],plan[index:],block)
                    and row['before_free_bytes']>=PRODUCTION_FIXED_BYTES+sum(
                        later['physical_limit_bytes'] for later in plan[index:])
                    and row['before_free_inodes']>=len(plan)-index+len(EXPORT_NAMES[3:])+4
                    and min(row['before_free_bytes'],row['after_free_bytes'])>=row['low_water_bytes']
                    >=PRODUCTION_FIXED_BYTES+sum(later['physical_limit_bytes'] for later in plan[index+1:])
                    and row['free_inodes']>=len(plan)-index-1+len(EXPORT_NAMES[3:])+4
                    for index,(row,record,expected,name) in enumerate(zip(streams,records,plan,EXPORT_NAMES,strict=True))))


def guest_storage_receipt_matches(receipt, intent, launch_capacity, source, isolation, holder, policy):
    bindings = {'schema':1,'policy':policy,'drill_id':intent['drill_id'],
                'release_id':intent['source_release_id'],'target_commit':intent['target_commit'],
                'helper_bundle_sha256':intent['bundle_sha256'],'rootfs_identity_sha256':isolation['rootfs_identity_sha256'],
                'vm_boot_id':holder['boot_id'],'plaintext_sha256':source['recovery_point_sha256'],
                'guest_namespaces':{name:row['guest_pid1'] for name,row in isolation['namespaces'].items()}}
    if not isinstance(receipt,dict) or any(receipt.get(key)!=value for key,value in bindings.items()):
        return False
    guest_boot = receipt.get('guest_boot_id')
    if not isinstance(guest_boot,str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',guest_boot):
        return False
    metrics=launch_capacity['vm_metrics']
    breakdown=launch_capacity['vm_breakdown']
    encrypted=receipt.get('ciphertext')
    inventory=receipt.get('inventory')
    positive=((receipt,('state_free_bytes_before_restore','restore_ready_monotonic_ns')),
              (encrypted,('device','mount_id','source_inode','destination_inode','bytes','allocated_bytes',
                          'started_monotonic_ns','completed_monotonic_ns')),
              (inventory,('device','mount_id','inode','allocated_bytes','file_count',
                          'started_monotonic_ns','completed_monotonic_ns')))
    if not all(isinstance(row,dict) and all(type(row.get(field)) is int and row[field]>0 for field in fields)
               for row,fields in positive):
        return False
    block=metrics['vm_block_bytes']
    plan=guest_restore_capacity(launch_capacity)
    return (type(receipt['schema']) is int and plan is not None and plan['policy']==policy
            and encrypted['device']==inventory['device']
            and encrypted['mount_id']==inventory['mount_id']
            and encrypted['source_inode']==encrypted['destination_inode']
            and encrypted.get('source_links')==encrypted.get('destination_links')==1
            and encrypted.get('source_mode') in (0o400,0o600) and encrypted.get('destination_mode')==0o600
            and encrypted['bytes']==source['artifact_bytes'] and encrypted.get('sha256')==source['artifact_sha256']
            and encrypted['allocated_bytes'] % block==inventory['allocated_bytes'] % block==0
            and inventory['allocated_bytes']<=breakdown['collector_source_inventory_bytes']
            and encrypted.get('source_absent') is encrypted.get('parents_synced') is True
            and inventory.get('absent') is inventory.get('parent_synced') is True
            and encrypted['started_monotonic_ns']<=encrypted['completed_monotonic_ns']
            <=inventory['started_monotonic_ns']<=inventory['completed_monotonic_ns']
            <=receipt['restore_ready_monotonic_ns']
            and receipt.get('state_allocation_unit')==block
            and receipt.get('state_required_bytes_before_restore')==plan['required_free_bytes']
            and receipt['state_free_bytes_before_restore']>=plan['required_free_bytes'])


def private_guest_root_matches(identity, isolation, device):
    if not isinstance(identity,dict) or not isinstance(isolation,dict):
        return False
    uid,gid=identity.get('uid_map'),identity.get('gid_map')
    for mapping in (uid,gid):
        if not isinstance(mapping,dict) or set(mapping)!={'inside','outside','length'}:
            return False
        if (any(type(value) is not int for value in mapping.values()) or mapping['inside']!=0
            or min(mapping['outside'],mapping['length'])<65536 or mapping['outside']+mapping['length']>2**32-1):
            return False
    return (uid['outside']==isolation.get('uid0_host')==identity.get('root_view_uid')
            and uid['length']==isolation.get('uid0_range')
            and gid['outside']==identity.get('root_view_gid')
            and identity.get('root_backing_uid') in (0,uid['outside'])
            and identity.get('root_backing_gid') in (0,gid['outside'])
            and identity.get('root_device')==device
            and type(identity.get('root_inode')) is int and identity['root_inode']>0)


def guest_low_water(samples, receipt, capacity, holder, launch_intent_sha, window, isolation):
    """Confirm same-run samples and summarize physical use during the measured interval."""
    metrics = capacity['vm_metrics']
    bindings = {'schema':2, 'drill_id':receipt['drill_id'], 'vm_boot_id':holder['boot_id'],
                'run_binding':holder['run_binding'],'launch_intent_sha256':launch_intent_sha,
                'vm_device':metrics['vm_device'], 'allocation_unit':metrics['vm_block_bytes']}
    if not samples or any(any(row.get(key)!=value for key,value in bindings.items()) for row in samples):
        return None
    first,last=window['created_at'],window['completed_at']
    rows = [row for row in samples if first<=row['observed_at']<=last]
    limit=GUEST_SAMPLE_MAX_GAP_NS//10**9
    if len(rows)<3 or rows[0]['observed_at']-first>limit or last-rows[-1]['observed_at']>limit:
        return None
    ticks = [row['observed_monotonic_ns'] for row in rows]
    gaps=[b-a for a,b in zip(ticks,ticks[1:])]
    if any(not 0<gap<=GUEST_SAMPLE_MAX_GAP_NS for gap in gaps):
        return None
    minimum = min(rows,key=lambda row:row['free_bytes'])
    owned = [row for row in rows if row.get('guest_identity') is not None]
    if not owned or minimum['free_bytes'] < VM_POST_PEAK_BYTES:
        return None
    identity = owned[0]['guest_identity']
    if (any(row['guest_identity']!=identity for row in owned)
        or not private_guest_root_matches(identity,isolation,metrics['vm_device'])
        or identity['boot_id']!=receipt['guest_boot_id']
        or identity['namespaces']!=receipt['guest_namespaces']
        or identity['rootfs_identity_sha256']!=receipt['rootfs_identity_sha256']
        or identity['state_device']!=receipt['ciphertext']['device']
        or identity['state_device']!=metrics['vm_device']):
        return None
    stage_groups = ({'guest_restore_phases'}, {'guest_redis_delayed_start','guest_redis_lazy_expiry','guest_redis_boundary_probe'},
                    {'guest_application_interrupt','guest_application_resume','guest_application_reverify'})
    disk_rows = [row for row in owned if row.get('postgres_disk') is not None]
    if any(not any(row['latest_stage'] in group for row in disk_rows) for group in stage_groups):
        return None
    critical = [row for row in owned if any(row['latest_stage'] in group for group in stage_groups)]
    if any(row.get('postgres_disk') is None for row in critical):
        return None
    disk = [row['postgres_disk'] for row in disk_rows]
    config = [row['postgres_settings'] for row in disk_rows if row.get('postgres_settings') is not None]
    pg = [row['postgres_database'] for row in disk_rows if row.get('postgres_database') is not None]
    if not pg or not config or any(values!=config[0] for values in config):
        return None
    return {'sample_count':len(rows),'owned_sample_count':len(owned),
            'postgres_disk_sample_count':len(disk),'minimum_available_bytes':minimum['free_bytes'],
            'host_private_root':{key:identity[key] for key in ('pid','pid_start_ticks','uid_map','gid_map',
                'root_device','root_inode','root_view_uid','root_view_gid','root_backing_uid','root_backing_gid')},
            'minimum_available_stage':minimum['latest_stage'],
            'maximum_inter_sample_gap_ns':max(gaps),'postgres_settings':config[0],
            'largest_sampled_restored_postgres':max(pg,key=lambda values:values['database_bytes']),
            'largest_sampled_wal_and_temp_bytes':max((row['wal_allocated_bytes']+
                                                      row['default_temp_allocated_bytes'] for row in disk),default=None)}


def vm_budget(source, phase, uploaded, clone, vm_db, vm_image, block, *, scenario_guest_optimization=False,
              archive_member_bound=0, seed_inode_bound=0, archive_layout=None, archive_meter=None):
    if phase not in PHASE_COPIES:
        raise ValueError('unknown_capacity_phase')
    archive, images, pg, redis, config = (int(source[key]) for key in (
        'source_archive_budget_bytes', 'image_inventory_bytes', 'postgres_database_bytes', 'redis_memory_bytes',
        'copied_config_bytes'))
    if not (0 < archive <= ARCHIVE_LIMIT_BYTES and all(value > 0 for value in
            (images, pg, redis, config, clone, vm_db, vm_image)) and uploaded >= 0):
        raise ValueError('bad_vm_capacity_inputs')
    round_disk = lambda count: allocated(count, block)
    if not 0<=archive_member_bound<=ARCHIVE_MAX_MEMBERS or seed_inode_bound<0:
        raise ValueError('bad_vm_file_count_bounds')
    if archive_layout:
        archive_member_bound=archive_layout['archive_files']+archive_layout['archive_dirs']
        runtime_members=archive_layout['runtime_files']+archive_layout['runtime_dirs']
    else:
        runtime_members=archive_member_bound
    # Directory and inode overhead remains even after the file payload has
    # been measured. Each file can add one data block of rounding beforehand.
    extract_meta = (archive_member_bound+1)*2*block if archive_member_bound else 0
    runtime_meta = (runtime_members+1)*2*block if runtime_members else 0
    archive_payload=round_disk(archive)
    plain_tar=archive_payload
    state_input=archive_payload
    runtime_config=round_disk(config)
    input_copy_bytes=max(round_disk(uploaded),state_input+round_disk(int(source.get('image_transfer_bytes',images))))
    image_stream_bytes=round_disk(int(source.get('image_transfer_bytes',images)))
    if archive_meter is not None:
        if (source.get('artifact_plaintext_bytes',archive_meter['plaintext_bytes']),
            source.get('artifact_ciphertext_bytes',archive_meter['ciphertext_bytes']))!=(
                archive_meter['plaintext_bytes'],archive_meter['ciphertext_bytes']):
            raise ValueError('vm_meter_stream_sizes_changed')
        counts=archive_meter['counts']
        archive_member_bound=counts['files']+counts['dirs']
        archive_payload=round_disk(counts['regular_allocated_bytes'])
        extract_meta=(archive_member_bound+counts['dirs']+1)*block
        plain_tar=stream_limit(archive_meter['plaintext_bytes'],block)
        state_input=stream_limit(archive_meter['ciphertext_bytes'],block)
        runtime_config=round_disk(max(config,counts['config_allocated_bytes']))
    if 'source_stream_lengths' in source:
        input_copy_bytes=max(round_disk(uploaded),source_copy_budget(source['source_stream_lengths'],block))
        image_stream_bytes=source_copy_budget(source['source_stream_lengths'][UPLOAD_IMAGE_SLICE],block)
        if archive_meter is None:
            plain_tar=stream_limit(archive,block)
            state_input=stream_limit(ciphertext_upper(archive),block)
    input_copy_bytes=max(input_copy_bytes,state_input+image_stream_bytes)+8*block
    components = {
        'input_single_copy_bytes':input_copy_bytes,
        'input_copies_bytes': PHASE_COPIES[phase] * input_copy_bytes,
        'image_export_stream_bytes':image_stream_bytes,
        'pending_clone_bytes': round_disk(clone)
            if phase in ('before_capture', 'before_upload', 'before_runtime') else 0,
        'state_plain_tar_bytes': plain_tar,
        'prepared_runtime_config_bytes': runtime_config+runtime_meta,
        'image_content_and_snapshots_bytes': 2 * round_disk(images),
        'guest_metadata_and_logs_bytes': 64 * 1024**2,
        'vm_post_peak_bytes': VM_POST_PEAK_BYTES,
        'native_vm_technical_floor_bytes': max(VM_MIN_PREP_BYTES, 2 * (vm_db + vm_image) + GIB) + 1,
    }
    # The native planner's quarter-database amount already covers combined
    # growth. The index output is part of pg, and only its transient work
    # competes with WAL. Current production observations are proxies.
    wal_observed = int(source.get('production_max_wal_size_bytes', 0))
    index_observed = int(source.get('production_max_index_bytes', 0))
    workload = max(GIB, pg // 4, wal_observed + index_observed)
    state_ciphertext = 0 if scenario_guest_optimization else state_input
    inventory = archive_payload+extract_meta
    native_unpack = archive_payload+extract_meta
    phases = {
        'prepare_source': state_ciphertext + inventory,
        'postgres_restore_and_index':
            state_ciphertext + (0 if scenario_guest_optimization else inventory) + native_unpack
            + round_disk(pg) + round_disk(workload),
        'redis_and_application_interrupt':
            state_ciphertext + (0 if scenario_guest_optimization else inventory) + native_unpack
            + round_disk(pg) + round_disk(workload) + 2 * round_disk(redis),
    }
    components.update(
        state_ciphertext_copy_bytes=state_ciphertext,
        collector_source_inventory_bytes=inventory,
        native_restore_unpack_bytes=native_unpack,
        pg_restore_bytes=round_disk(pg),
        redis_restore_bytes=2 * round_disk(redis),
        pg_wal_index_and_query_work_bytes=round_disk(workload),
        production_max_wal_size_proxy_bytes=wal_observed,
        production_max_index_proxy_bytes=index_observed,
        guest_phase_additional_bytes=phases,
    )
    if archive_member_bound:
        simultaneous_trees=2 if scenario_guest_optimization else 3
        components.update(archive_members_upper_bound=archive_member_bound,
                          per_extracted_tree_overhead_bytes=extract_meta,
                          runtime_members_upper_bound=runtime_members,
                          vm_required_inodes=(simultaneous_trees-1)*(archive_member_bound+1)+runtime_members+seed_inode_bound+1024)
    writes = components['input_copies_bytes'] + components['pending_clone_bytes']
    retained = sum(components[key] for key in (
        'state_plain_tar_bytes','prepared_runtime_config_bytes','image_content_and_snapshots_bytes',
        'guest_metadata_and_logs_bytes','vm_post_peak_bytes'))
    restore_with_reserve = writes + retained + max(phases.values())
    image_load_peak = writes+components['image_content_and_snapshots_bytes']+image_stream_bytes+VM_POST_PEAK_BYTES
    if archive_member_bound:
        components['guest_image_load_before_decrypt_peak_bytes']=image_load_peak
    technical_floor=components['native_vm_technical_floor_bytes']
    guest_peak=max(restore_with_reserve,image_load_peak,writes+technical_floor)
    transfer_peak=transfer_inodes=0
    transfer_lengths=[]
    if phase in ('before_capture','before_upload') and 'source_stream_lengths' in source:
        transfer_lengths=source['source_stream_lengths']
        transfer_peak,transfer_inodes=sftp_pending_peak(transfer_lengths,block,host='local_vm',direction='upload')
        transfer_peak+=technical_floor+export_directory_budget(block)
        transfer_inodes+=1
    components.update(vm_non_sftp_peak_bytes=guest_peak,sftp_upload_peak_bytes=transfer_peak,
                      sftp_upload_peak_inodes=transfer_inodes,sftp_upload_lengths=transfer_lengths,
                      vm_required_bytes=max(guest_peak,transfer_peak))
    if 'vm_required_inodes' in components:
        components['vm_non_sftp_required_inodes']=components['vm_required_inodes']
        components['vm_required_inodes']=max(components['vm_non_sftp_required_inodes'],transfer_inodes)
    return components

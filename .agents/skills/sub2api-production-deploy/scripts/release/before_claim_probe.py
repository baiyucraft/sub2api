"""Fixed stdin probe. No arguments, downloads, cleanup, or persistent writes."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess


def require(ok):
    if not ok:
        raise RuntimeError('unproven')


def command(*args, data=None, accepted=(0,)):
    result = subprocess.run(args, input=data if data is not None else b'',
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
    require(result.returncode in accepted and not result.stderr and len(result.stdout) <= 1048576)
    return result.stdout.decode('utf-8').rstrip('\n')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def directory(path, private=False):
    for entry in (path, *path.parents):
        info = entry.lstat()
        require(stat.S_ISDIR(info.st_mode))
        if private and entry == path:
            require((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, 0, 0o700))


def regular(path, modes=None):
    directory(path.parent)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == info.st_gid == 0)
    require(not info.st_mode & 0o022 and (modes is None or stat.S_IMODE(info.st_mode) in modes))
    return info.st_dev, info.st_ino


def checksum(path, modes=None):
    identity = regular(path, modes)
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        require(identity == (info.st_dev, info.st_ino))
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(block)
    require(regular(path, modes) == identity)
    return hasher.hexdigest()


def lock(paths):
    import fcntl
    held = []
    for path, modes in paths:
        identity = regular(path, modes)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        info = os.fstat(fd)
        require((info.st_dev, info.st_ino) == identity)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(regular(path, modes) == identity)
        held.append(identity)
    return held


def idle(rid, guest):
    patterns = (('vm-space-clean.sh', 'sub2api-vm-validate', 'run-validator.sh', 'docker build',
                 'buildctl', 'full-recovery-guest', 'vm-dr-guest', 'sub2api-sign-gate',
                 'sub2api-sign-dr-evidence') if guest else
                ('claim-gate.sh', 'stage-release.sh', 'consume-gate.sh', 'rollback-route.sh'))

    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            args = (entry / 'cmdline').read_bytes().replace(b'\0', b' ')
        except (FileNotFoundError, ProcessLookupError):
            continue
        require(not any(word.encode() in args for word in (rid, *patterns)))
        require(not (guest and b'release-input/' in args and b'/bootstrap' in args))


def healthy(name, port=None):
    require(command('docker', 'inspect', '-f', '{{.State.Status}}:{{.State.Health.Status}}', name)
            == 'running:healthy')
    if port:
        require(command('curl', '-q', '--noproxy', '*', '-fsS', '--max-time', '10', '-o',
                        '/dev/null', '-w', '%{http_code}', 'http://127.0.0.1:' + port + '/health') == '200')


def absent(rid):

    for path in (Path('/opt/sub2api/releases'), Path('/opt/sub2api/backups/release-state')):
        directory(path)
        names = {path_item.name for path_item in path.iterdir()}
        require(not any(rid in name or name.startswith(('.active-release', '.prepared', '.prepare.')) for name in names))
    containers = command('docker', 'ps', '-a', '--format', '{{.Names}} {{.Image}}').splitlines()
    require(containers and all(rid not in line for line in containers))


def stage_identity(root, started_at):
    stages = []
    for path in root.iterdir():
        if 'release-stage' not in path.name:
            continue
        metadata = path.lstat()
        require(re.fullmatch(r'release-stage\.[A-Za-z0-9]{8}', path.name))
        directory(path, True)
        if metadata.st_mtime_ns // 10**9 < started_at - 60:
            continue
        require(not any(path.iterdir()))
        stages.append(dict(name_sha256=digest(path.name.encode()), dev=metadata.st_dev, ino=metadata.st_ino,
                           mtime_ns=metadata.st_mtime_ns, ctime_ns=metadata.st_ctime_ns))
    require(len(stages) <= 1)
    return stages[0] if stages else None


def no_candidate(config):
    images = command('docker', 'image', 'ls', '-a', '--no-trunc', '--format', '{{.ID}}|{{.Tag}}').splitlines()
    require(images)
    for row in images:
        image, tag = row.split('|')
        require(re.fullmatch('sha256:[a-f0-9]{64}', image) and image != config['candidate'] and config['target'] not in tag)
    ids = command('docker', 'ps', '-aq', '--no-trunc').splitlines()
    require(0 < len(ids) <= 256 and all(re.fullmatch('[a-f0-9]{64}', container) for container in ids))
    used = command('docker', 'inspect', '--format', '{{.Image}}', *ids).splitlines()
    require(len(used) == len(ids) and all(re.fullmatch('sha256:[a-f0-9]{64}', image) for image in used))
    require(config['candidate'] not in used)


def backup_service():
    unit = 'sub2api-backup.service'
    enabled = command('systemctl', 'is-enabled', unit, accepted=(0, 1))
    require(enabled in ('enabled', 'static', 'indirect', 'disabled'))
    active = command('systemctl', 'is-active', unit, accepted=(3,))
    require(active in ('inactive', 'failed'))
    fields = ('ActiveState', 'SubState', 'MainPID', 'ControlPID', 'ExecMainStatus', 'ExecMainExitTimestampMonotonic')
    report = command('systemctl', 'show', unit, '--all', '--property=' + ','.join(fields))
    rows = report.splitlines()
    values = dict(row.split('=', 1) for row in rows)
    require(len(rows) == len(fields) and set(values) == set(fields))
    require(values['ActiveState'] == active and values['SubState'] == {'inactive': 'dead', 'failed': 'failed'}[active])
    require(values['MainPID'] == values['ControlPID'] == '0')
    require(all(re.fullmatch('[0-9]{1,20}', values[key]) for key in fields[-2:]))
    return dict(values, enabled=enabled, is_active_exit=3)


def production(config):
    rid = config['release_id']
    absent(rid)
    root = Path('/opt/sub2api/releases')
    stage = stage_identity(root, config['started_at'])
    no_candidate(config)
    require(checksum(Path('/opt/sub2api-release-trust/vm-gate-ed25519.pub')) == config['trust'])
    slot = Path('/opt/sub2api/active-app')
    upstream = Path('/etc/nginx/conf.d/sub2api-release-upstream.conf')
    before = [checksum(slot), checksum(upstream)]
    raw = slot.read_text()
    require(rid not in raw)
    def one(key):
        value, = [s[len(key)+1:] for s in raw.splitlines() if s.startswith(key + '=')]
        return value
    name, port = one('container'), one('port')
    require(re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', name) and port in ('18080', '18081'))
    require(one('image_id') == config['image'])
    expected = 'upstream sub2api_release_backend {\n    server 127.0.0.1:' + port + ';\n    keepalive 128;\n}'
    require(upstream.read_text().rstrip('\n') == expected)
    require(command('systemctl', 'is-active', 'nginx') == 'active')
    require(command('systemctl', 'is-enabled', 'sub2api-backup.timer') == 'enabled')
    require(command('systemctl', 'is-active', 'sub2api-backup.timer') == 'active')
    service = backup_service()
    healthy(name, port)
    healthy('sub2api-postgres')
    healthy('sub2api-redis')

    encoded = command('bash', '-se', data=config['snapshot_script'].encode())
    require(encoded.startswith('snapshot_b64='))
    snapshot = json.loads(base64.b64decode(encoded.split('=', 1)[1], validate=True))
    require(snapshot['production_current_commit_sha'] == config['base'] and snapshot['current_image_id'] == config['image'])
    require(digest(json.dumps(snapshot, sort_keys=True, separators=(',', ':')).encode()) == config['snapshot'])
    require(before == [checksum(slot), checksum(upstream)])
    require(backup_service() == service)
    require(len(snapshot['schema_migrations']) == config['migration_count'])
    no_candidate(config)
    require(stage == stage_identity(root, config['started_at']))
    absent(rid)
    return dict(slot_sha256=before[0], upstream_sha256=before[1], port=port,
                base=config['base'], image=config['image'], snapshot=config['snapshot'], trust=config['trust'],
                active_claim=False, release_directory=False, consumed=False, state=False,
                prepared=False, empty_stage=stage, candidate_image=False, candidate_container=False,
                migration_count=config['migration_count'], active_slot_healthy=True, nginx=True, backup_timer=True, backup_service=service)


def vm(config):
    rid = config['release_id']
    root = Path('/opt/sub2api-deploy/release-gates')
    state = root / rid
    for path in (root, state, state / 'output'):
        directory(path, True)
    require(checksum(state / 'manifest.json', (0o400,)) == config['manifest'])
    final_stage = b'candidate_archive\n' if config['recovery_mode'] == 'fast' else b'old_image_tag_cleanup\n'
    require(checksum(state / 'stage', (0o600,)) == digest(final_stage))
    files = config['output']
    require({item.name for item in (state / 'output').iterdir()} == set(files))
    for name, expected in files.items():
        require(checksum(state / 'output' / name, (0o400,)) == expected)
    require(not {'probe-data', 'probe-redis-data', 'production-recovery', 'probe-connection',
                 'probe-vm-environment.json', 'stage.tmp'}.intersection(path_item.name for path_item in state.iterdir()))
    names = command('docker', 'ps', '-a', '--format', '{{.Names}}').splitlines()
    networks = command('docker', 'network', 'ls', '--format', '{{.Name}}').splitlines()
    volumes = command('docker', 'volume', 'ls', '--format', '{{.Name}}').splitlines()
    require('sub2api-dev' in names and 'sub2api-postgres' in names and networks)
    require(not any(filename.startswith(('sub2api-v2-', 'sub2api-probe-', 'sub2api-preview-')) or rid in filename
                    for filename in names + networks + volumes))
    tags = command('docker', 'image', 'ls', '--format', '{{.Repository}}:{{.Tag}}').splitlines()
    require(tags and 'sub2api:vm-old-' + rid not in tags)
    db = 'sub2api_v2_' + digest(rid.encode())[:24]
    query = "BEGIN READ ONLY; SELECT count(*) FROM pg_database WHERE datname='" + db + "'; COMMIT;"
    require(command('docker', 'exec', 'sub2api-postgres', 'sh', '-c',
                    'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d postgres -c "$1"',
                    'check', query) == '0')
    healthy('sub2api-dev', '8211')
    return dict(boot=config['boot'], manifest=config['manifest'], output=files, task='exited',
                probe_db=db, isolated_resources=False, old_tag=False, dev_healthy=True)


def main(config, guest):
    require(os.geteuid() == 0)
    boot = Path('/proc/sys/kernel/random/boot_id')
    if guest:
        require(boot.read_text().strip() == config['boot'])
        paths = [(Path('/usr/local/libexec/.sub2api-release-unit.lock'), (0o600,)),
                 (Path('/opt/sub2api-deploy/release-gates/release.lock'), (0o600, 0o644))]
    else:
        paths = [(Path('/run/lock/sub2api-production-release.lock'), None)]
    held = lock(paths)
    idle(config['release_id'], guest)
    facts = vm(config) if guest else production(config)
    idle(config['release_id'], guest)
    require([regular(path_item, modes) for path_item, modes in paths] == held)
    if guest:
        require(boot.read_text().strip() == config['boot'])
    facts.update(release_id=config['release_id'], node='local_vm' if guest else 'racknerd',
                 locks=held, idle=True, challenge=config['challenge'])
    print('facts=' + base64.b64encode(json.dumps(facts, sort_keys=True, separators=(',', ':')).encode()).decode())

"""Create this drill's never-started runtime only; no inputs, signing or boot."""
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import time
import uuid

DRILL_ROOT = Path('/var/lib/sub2api-full-recovery-drills')
SEEDS = Path('/var/lib/sub2api-full-recovery-runtime-seeds')
DRILL_NAME = r'full-dr-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}'
COMPOSE = 'usr/libexec/docker/cli-plugins/docker-compose'
RUNTIME_FILES = 19
# Approved Guest provisioning contract in references/backup-and-restore.md.
DOCKER_VERSION = '29.1.3'
COMPOSE_SHA256 = '5633cb21e06a7c88c7ca48a9334d3d0f7f892e9605ae9e9a45f9a095d4ffceb8'


def need(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def canon(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def sha(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def private_dir(path):
    info = path.lstat()
    need(path.resolve() == path and stat.S_ISDIR(info.st_mode)
         and info.st_uid == info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
         'canonical root-only directory required')


def safe_parents(path):
    for parent in reversed(path.parents):
        info = parent.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
             and not stat.S_IMODE(info.st_mode) & 0o022, 'unsafe ancestor')


def private_file(path):
    info = path.lstat()
    need(path.resolve() == path and stat.S_ISREG(info.st_mode)
         and info.st_uid == info.st_gid == 0 and info.st_nlink == 1
         and stat.S_IMODE(info.st_mode) in (0o400, 0o600), 'private file required')


def load(path):
    private_file(path)
    raw = path.read_bytes()
    need(len(raw) <= 4 * 1024 * 1024, 'bounded metadata required')

    def unique(pairs):
        result = {}
        for key, value in pairs:
            need(key not in result, 'duplicate metadata field')
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=unique,
                       parse_constant=lambda _: need(False, 'nonfinite metadata'))
    need(isinstance(value, dict), 'metadata object required')
    return value


def no_mounts(path):
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        name = line.split(' ')[4].replace('\\040', ' ').replace('\\134', '\\')
        need(name != str(path) and not name.startswith(str(path) + '/'), 'runtime mounted')


def guest_resolve(root, relative):
    pending, current, hops = list(PurePosixPath(relative).parts), [], 0
    while pending:
        part = pending.pop(0)
        if part in ('', '.'):
            continue
        if part == '..':
            need(bool(current), 'Guest link escaped root')
            current.pop()
            continue
        need(part != '/', 'unexpected absolute component')
        path = root.joinpath(*current, part)
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            hops += 1
            need(hops <= 40, 'Guest link loop')
            target = PurePosixPath(os.readlink(path))
            parts = list(target.parts)
            if target.is_absolute():
                current, parts = [], parts[1:]
            pending = parts + pending
        else:
            current.append(part)
    path = root.joinpath(*current)
    need(root in path.parents and path.resolve() == path, 'Guest link escaped root')
    return path


def inventory(folder):
    result = []
    for current, directories, names in os.walk(folder, followlinks=False):
        for name in sorted(directories + names):
            path = Path(current) / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                value = sha(path)
            elif stat.S_ISLNK(info.st_mode):
                value = os.readlink(path)
            elif stat.S_ISDIR(info.st_mode):
                value = 'directory'
            elif stat.S_ISCHR(info.st_mode) or stat.S_ISBLK(info.st_mode):
                value = [os.major(info.st_rdev), os.minor(info.st_rdev)]
            else:
                raise RuntimeError('unexpected runtime special object')
            result.append([path.relative_to(folder).as_posix(), stat.S_IFMT(info.st_mode),
                           stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, value])
    return sorted(result)


def runtime_check(root, files, mime):
    for relative in ('usr/share/zoneinfo/UTC', 'etc/nginx/mime.types'):
        item = guest_resolve(root, relative)
        need(item.is_file() and item.stat().st_size > 0, 'Guest runtime data absent')
    need(item == root / 'etc/nginx/mime.types' and (item.stat().st_size, sha(item)) == mime, 'Guest MIME data drift')
    for relative, expected in files.items():
        path = guest_resolve(root, relative)
        info = path.lstat()
        need(stat.S_ISREG(info.st_mode) and info.st_uid == info.st_gid == 0
             and {'bytes': info.st_size, 'sha256': sha(path)} == expected, 'runtime drift')
    for relative in ('var/lib/docker', 'var/lib/containerd', 'opt/sub2api',
                     'opt/sub2api-full-recovery-input', 'opt/sub2api-full-recovery',
                     'etc/sub2api-full-recovery.json', 'etc/sub2api-full-recovery-host.json',
                     'etc/systemd/system/sub2api-full-recovery.service'):
        path = root / relative
        need(not path.exists() and not path.is_symlink(), 'old recovery state present')
    for name, device in (('null', (1, 3)), ('zero', (1, 5)), ('random', (1, 8)), ('urandom', (1, 9))):
        info = (root / 'dev' / name).lstat()
        need(stat.S_ISCHR(info.st_mode) and (os.major(info.st_rdev), os.minor(info.st_rdev)) == device,
             'native Guest device required')


def seed_runtime(mime):
    """Fingerprint the provisioned, root-only seed in the registered VM trust domain.

    Its descriptor, receipt and tree are observed together for this run, then
    rechecked under the holder before cloning. The provisioning policy pins
    Docker and Compose independently of an individual seed's metadata.
    """
    safe_parents(SEEDS)
    private_dir(SEEDS)
    candidates = []
    for seed in SEEDS.iterdir():
        if not re.fullmatch(DRILL_NAME, seed.name):
            continue
        private_dir(seed)
        descriptor = seed / 'runtime-seed.json'
        if not os.path.lexists(descriptor):
            continue
        sd = load(descriptor)
        if sd.get('status') == 'verified':
            candidates.append((seed, sd))
    need(len(candidates) == 1, 'unique_verified_software_seed_required')
    seed, sd = candidates[0]
    source = seed / 'rootfs'
    for path in (seed, source):
        safe_parents(path)
        private_dir(path)
        no_mounts(path)
    descriptor, receipt = seed / 'runtime-seed.json', seed / 'runtime-receipt.json'
    rt = load(receipt)
    docker_version = sd.get('docker_version')
    need(sd['guest_started'] is rt['guest_started'] is False
         and sd['old_recovery_state_copied'] is rt['old_recovery_state_copied'] is False
         and sd['docker_data_absent'] is sd['containerd_data_absent'] is True
         and rt['docker_version'] == docker_version == DOCKER_VERSION, 'never_started_seed_required')
    files = rt['runtime_files']
    need(type(files) is dict and len(files) == RUNTIME_FILES and 'usr/sbin/ip' in files, 'runtime_inventory_invalid')
    runtime_files = {name: dict(value) for name, value in files.items()}
    for name in runtime_files:
        relative = PurePosixPath(name)
        need(not relative.is_absolute() and '..' not in relative.parts and relative.as_posix() == name,
             'unsafe_runtime_inventory_path')
    ip = guest_resolve(source, 'usr/sbin/ip')
    need(ip.is_file() and ip.stat().st_size > 0, 'Guest ip unavailable')
    # The seed inventory may name the symlink. Bind the actual guest binary from the tree.
    runtime_files['usr/sbin/ip'] = {'bytes': ip.stat().st_size, 'sha256': sha(ip)}
    compose = guest_resolve(source, COMPOSE)
    need(compose == source / COMPOSE and compose.is_file() and not compose.is_symlink()
         and (compose.stat().st_uid, compose.stat().st_gid, stat.S_IMODE(compose.stat().st_mode)) == (0, 0, 0o755),
         'root_owned_compose_plugin_required')
    compose_sha256 = sha(compose)
    need(compose_sha256 == COMPOSE_SHA256, 'approved_compose_plugin_changed')
    runtime_check(source, runtime_files, mime)
    tree = inventory(source)
    need(bool(tree), 'empty_seed_inventory')
    metadata = seed_identity(descriptor, receipt, tree, docker_version, compose_sha256)
    return source, runtime_files, tree, metadata


def seed_identity(descriptor, receipt, tree, docker_version, compose_sha256):
    metadata = {
        'seed_descriptor_sha256': sha(descriptor),
        'seed_receipt_sha256': sha(receipt),
        'seed_tree_sha256': hashlib.sha256(canon(tree)).hexdigest(),
        'docker_version': docker_version,
        'compose_plugin_sha256': compose_sha256,
    }
    return dict(metadata, vm_seed_sha256=hashlib.sha256(canon(metadata)).hexdigest())


def main():
    started = time.monotonic()
    need(os.geteuid() == 0, 'Linux root required')
    os.umask(0o077)
    need(type(INPUT) is dict and set(INPUT) == {'drill_id', 'target_commit', 'binding', 'clone', 'vm_seed_sha256'}
         and re.fullmatch(DRILL_NAME, INPUT['drill_id'])
         and re.fullmatch(r'[0-9a-f]{40}', INPUT['target_commit'])
         and re.fullmatch(r'[0-9a-f]{64}', INPUT['vm_seed_sha256'])
         and INPUT['binding'].startswith(INPUT['drill_id'] + ' ' + INPUT['target_commit'] + ' '),
         'invalid_fresh_drill_identity')
    drill, target, clone = INPUT['drill_id'], INPUT['target_commit'], INPUT['clone']
    base = DRILL_ROOT / drill
    rootfs = base / 'rootfs'
    safe_parents(base)
    info = DRILL_ROOT.lstat()
    need(stat.S_ISDIR(info.st_mode) and info.st_uid == info.st_gid == 0
         and not stat.S_IMODE(info.st_mode) & 0o022, 'unsafe_drill_root')
    no_mounts(DRILL_ROOT)
    need(base.resolve() == base and rootfs.resolve() == rootfs and not os.path.lexists(base),
         'exclusive_fresh_drill_required')
    machines = subprocess.run(['machinectl', 'list', '--no-legend', '--no-pager'],
                              capture_output=True, text=True, timeout=30)
    need(machines.returncode == 0 and not machines.stdout.strip(), 'Guest already active')
    for process in Path('/proc').iterdir():
        if process.name.isdigit():
            try:
                command = (process / 'cmdline').read_bytes().split(b'\0')
            except FileNotFoundError:
                continue
            need(not command or b'systemd-nspawn' not in command[0], 'nspawn process already active')
    verify_run_holder()
    source, files, source_tree, metadata = seed_runtime(MIME)
    need(metadata['vm_seed_sha256'] == INPUT['vm_seed_sha256'], 'observed_seed_changed')
    need(isinstance(clone, dict) and set(clone) == {'device', 'block', 'maximum', 'minimum_before', 'minimum_after'}
         and all(type(value) is int and value > 0 for value in clone.values()), 'clone_capacity_binding')
    need(source.stat().st_dev == base.parent.stat().st_dev == clone['device']
         and os.statvfs(base.parent).f_frsize == clone['block'], 'clone_device_or_block_drift')
    seed_used, seed_bound, seed_inodes = seed_allocation(source, clone['device'], clone['block'])
    need(seed_bound == clone['maximum'] and clone['minimum_before'] - seed_bound == clone['minimum_after']
         and seed_inodes > 0, 'clone_allocation_plan_changed')
    verify_run_holder()
    free_before = shutil.disk_usage(base.parent).free
    need(free_before >= clone['minimum_before'], 'insufficient_clone_capacity')
    base.mkdir(mode=0o700)
    private_dir(base)
    safe_parents(base)
    no_mounts(base)
    rootfs.mkdir(mode=0o700)
    verify_run_holder()
    low = free_before
    with (base / 'guest-clone.raw.log').open('xb') as log, (
            base / 'guest-clone-capacity.jsonl').open('xb') as capacity_log:
        with subprocess.Popen(['cp', '-a', '--reflink=never', '--sparse=never', '--',
                               str(source) + '/.', str(rootfs)], stdout=log, stderr=subprocess.STDOUT) as copying:
            while True:
                free = shutil.disk_usage(base).free
                low = min(low, free)
                capacity_log.write(canon({'free_bytes': free, 'boottime_ns': time.clock_gettime_ns(time.CLOCK_BOOTTIME)}) + b'\n')
                capacity_log.flush()
                if free < clone['minimum_after']:
                    copying.terminate()
                    copying.wait(timeout=15)
                    raise RuntimeError('clone_capacity_underflow')
                if copying.poll() is not None:
                    break
                time.sleep(0.25)
        os.fsync(capacity_log.fileno())
    need(copying.returncode == 0, 'clone failed; preserve owned diagnostics')
    verify_run_holder()
    private_dir(rootfs)
    runtime_check(rootfs, files, MIME)
    need(inventory(rootfs) == source_tree and inventory(source) == source_tree,
         'clone mismatch or source modified')
    machine_id = rootfs / 'etc/machine-id'
    original_id = source / 'etc/machine-id'
    need(machine_id.is_file() and not machine_id.is_symlink()
         and machine_id.stat().st_ino != original_id.stat().st_ino, 'machine-id independence required')
    verify_run_holder()
    machine_id.write_bytes((uuid.uuid4().hex + '\n').encode('ascii'))
    machine_id.chmod(0o644)
    verify_run_holder()
    final_tree = inventory(rootfs)
    actual, _, actual_inodes = seed_allocation(rootfs, clone['device'], clone['block'])
    free_after = shutil.disk_usage(base).free
    need(actual <= seed_bound and actual_inodes == seed_inodes and free_after >= clone['minimum_after'],
         'clone_physical_or_remaining_capacity_differs')
    delta = [item[0] for item, old in zip(final_tree, source_tree) if item != old]
    need(len(final_tree) == len(source_tree) and delta == ['etc/machine-id'], 'unexpected clone delta')
    result = {'schema': 1, 'status': 'runtime_prepared_never_started', 'drill_id': drill,
              'target_commit': target, 'rootfs': str(rootfs),
              **metadata, 'inventory_entries': len(source_tree),
              'ip_guest_resolved': True,
              'corrected_runtime_files_sha256': hashlib.sha256(canon(files)).hexdigest(), 'runtime_files_verified': len(files),
              'clone_tree_sha256': hashlib.sha256(canon(final_tree)).hexdigest(),
              'source_unchanged': True, 'guest_started': False, 'inputs_staged': False,
              'approved': False, 'signed': False, 'only_clone_delta': delta,
              'free_bytes': free_after, 'elapsed_seconds': round(time.monotonic() - started, 3),
              'clone_storage': {**clone, 'seed_allocated_bytes': seed_used, 'clone_allocated_bytes': actual,
                               'distinct_inodes': actual_inodes, 'before_free_bytes': free_before,
                               'lowest_sampled_free_bytes': min(low, free_after), 'after_free_bytes': free_after}}
    destination = base / 'guest-runtime-receipt.json'
    result['run_binding_sha256'] = hashlib.sha256(INPUT['binding'].encode('ascii')).hexdigest()
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(canon(result))
        stream.flush()
        os.fsync(stream.fileno())
    print('data=' + canon(result).decode('ascii'))


if __name__ == '__main__':
    main()

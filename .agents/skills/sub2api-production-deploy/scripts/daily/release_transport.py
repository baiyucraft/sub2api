#!/usr/bin/python3 -I
"""Root-owned release spool. Only the no-argument stdin protocol is delegated."""
import ctypes
import errno
import fcntl
import hashlib
import os
import re
import shutil
import stat
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path


ROOT = Path("/srv/sub2api-backups")
FLOOR = 1073741824
HEAD = b"age-encryption.org/v1\n"
ARTIFACT = "artifact.tar.age"
CHUNK = 1024 * 1024
RID = r"[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]{1,18}-[0-9a-f]{8}"
NAME = r"sub2api-([0-9]{8}T[0-9]{6}Z)\.tar\.age"
NUMBER = r"[1-9][0-9]{0,17}"
REQUEST = re.compile(rf"upload release-v2 ({RID}) ({NAME}) ([0-9a-f]{{64}}) ({NUMBER})")
CHECK = re.compile(rf"check release-v2 ({RID})")


def require(condition):
    if not condition:
        raise ValueError("release-v2 rejected")


def exists(path):
    # Permission or I/O errors must not be mistaken for an unused name.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def location(path):
    """st_dev alone cannot distinguish two bind mounts."""
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(os.path.samestat(info, path.lstat()) and not stat.S_ISLNK(info.st_mode))
        lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
        mount, = [int(line.split()[1]) for line in lines if line.startswith("mnt_id:")]
        return info.st_dev, mount
    finally:
        os.close(fd)


def directory(path, private=False):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == info.st_gid == 0)
    require(stat.S_IMODE(info.st_mode) == 0o700 if private else not info.st_mode & 0o022)
    require(path.resolve(strict=True) == path)
    return info


def regular(path, filesystem):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == info.st_gid == 0)
    require(stat.S_IMODE(info.st_mode) == 0o600 and location(path) == filesystem)
    return info


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def rename_new(source, target):
    # No fallback to rename(), link() or a copying cross-device move.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):  # AT_FDCWD, RENAME_NOREPLACE
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def prerequisites():
    require(sys.platform == "linux" and sys.version_info >= (3, 11)
            and os.getuid() == os.geteuid() == os.getegid() == 0)
    # Empty paths must fail without resolving or mutating an on-disk entry.
    try:
        rename_new("", "")
    except OSError as error:
        require(error.errno == errno.ENOENT)
    else:
        raise ValueError("unexpected renameat2 result")
    for parent in [*ROOT.parents, ROOT, ROOT / "releases"]:
        directory(parent)
    require(os.access(ROOT / "releases", os.W_OK | os.X_OK))
    owner = daily_owner()
    for path in (ROOT, ROOT / "releases", ROOT / "daily"):
        require(not os.statvfs(path).f_flag & os.ST_RDONLY)
    return owner


def daily_owner():
    daily = ROOT / "daily"
    info = daily.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid != 0 and stat.S_IMODE(info.st_mode) == 0o700)
    require(daily.resolve(strict=True) == daily)
    return info.st_uid


@contextmanager
def locked():
    with ExitStack() as locks:
        for name, mode in ((".release-promotion.lock", 0o640), (".backup-retention.lock", 0o644)):
            path = ROOT / name
            info = path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == info.st_gid == 0)
            require(stat.S_IMODE(info.st_mode) == mode)
            handle = locks.enter_context(path.open("rb"))
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(os.path.samestat(info, os.fstat(handle.fileno())) and os.path.samestat(info, path.lstat()))
        yield


def budgets(minimum, next_daily, size=0):
    require(minimum == str(FLOOR))
    require(re.fullmatch(NUMBER, next_daily) and int(next_daily) >= size)
    return int(minimum), int(next_daily)


def allocated(size, unit):
    return (size + unit - 1) // unit * unit


def outstanding(size, prior, unit):
    """An interrupted file may be sparse. Never credit holes or speculative preallocation."""
    if prior is None:
        return allocated(size, unit)
    # Linux st_blocks counts 512-byte sectors, not st_blksize or statvfs units.
    sectors = getattr(prior, "st_blocks", None)
    require(type(sectors) is int and 0 <= sectors < 2**63)
    occupied = sectors * 512 // unit * unit
    return allocated(size, unit) - min(allocated(prior.st_size, unit), occupied)


class SpaceBudget:
    """Bind mounts and allocation units for this locked operation, refresh free bytes at each step."""

    def __init__(self, filesystem, floor, daily):
        self.floor = floor
        self.daily = daily
        self.mounts = {ROOT / "releases": filesystem}
        self.units = {}

    def check(self, entries=0, files=()):
        available = {}
        for path in (ROOT, ROOT / "daily", ROOT / "releases"):
            mounted = location(path)
            require(self.mounts.setdefault(path, mounted) == mounted)
            device = mounted[0]
            unit = getattr(os.statvfs(path), "f_frsize", None)  # GNU stat -f %S
            # Match the bounded decimal readings accepted by capacity.measure.
            require(type(device) is int and 0 <= device < 10**18 and type(unit) is int and 512 <= unit < 10**18)
            require(self.units.setdefault(device, unit) == unit)
            free = shutil.disk_usage(path).free
            require(type(free) is int and 0 <= free < 10**18 and location(path) == mounted)
            available[device] = min(free, available.get(device, free))
        daily = self.mounts[ROOT / "daily"][0]
        release = self.mounts[ROOT / "releases"][0]
        unit = self.units[release]
        required = dict.fromkeys(available, self.floor)
        # The next scheduled-v1 upload also needs its staging directory and SHA-256 sidecar.
        daily_unit = self.units[daily]
        required[daily] += allocated(self.daily, daily_unit) + 2 * daily_unit
        required[release] += entries * unit + sum(outstanding(size, prior, unit) for size, prior in files)
        for device, free in available.items():
            require(free >= required[device])
        return available[release]


def layout(release, filesystem):
    releases = ROOT / "releases"
    profile = releases / release.split("-", 1)[0]
    stage = releases / (".upload-" + release)
    target = profile / release
    for path in (profile, stage, target):
        if exists(path):
            directory(path, private=True)
            require(location(path) == filesystem)
    require(not (exists(stage) and exists(target)))
    return stage, target


def details(command):
    match = REQUEST.fullmatch(command)
    require(match)
    release, name, stamp, digest, length = match.groups()
    datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
    require(int(length) > len(HEAD))
    checksum = f"{digest}  {ARTIFACT}\n".encode()
    manifest = f"release_id={release}\ntransport_artifact={name}\nsha256={digest}\n".encode()
    bundle = (checksum + f"{hashlib.sha256(checksum).hexdigest()}  {ARTIFACT}.sha256\n"
              f"{hashlib.sha256(manifest).hexdigest()}  manifest\n".encode())
    return release, name, digest, int(length), {ARTIFACT + ".sha256": checksum, "manifest": manifest, "bundle.sha256": bundle}


def verify(folder, filesystem, digest, size, metadata):
    directory(folder, private=True)
    require(location(folder) == filesystem and set(os.listdir(folder)) == {ARTIFACT, *metadata})
    for key, expected in metadata.items():
        path = folder / key
        require(regular(path, filesystem).st_size == len(expected) and path.read_bytes() == expected)
    artifact = folder / ARTIFACT
    info = regular(artifact, filesystem)
    require(info.st_size == size)
    with artifact.open("rb") as stream:
        require(stream.read(len(HEAD)) == HEAD)
        stream.seek(0)
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest)
    require(os.path.samestat(info, regular(artifact, filesystem)))
    return info


def consume(source, size, digest, partial=None, before_append=None):
    """Replay the entire input. Compare any persisted prefix before appending."""
    check = hashlib.sha256()
    remaining = size
    prefix = partial.seek(0, os.SEEK_END) if partial else 0
    if partial:
        partial.seek(0)
    header = bytearray()
    while remaining:
        limit = min(remaining, CHUNK)
        block = source.read(limit)
        require(block and len(block) <= limit)
        if len(header) < len(HEAD):
            header.extend(block[:len(HEAD) - len(header)])
            require(HEAD.startswith(header))
        check.update(block)
        if partial:
            compared = min(prefix, len(block))
            require(partial.read(compared) == block[:compared])
            prefix -= compared
            if compared < len(block):
                before_append(size - remaining + compared)
                require(partial.write(block[compared:]) == len(block) - compared)
                # Make even a short buffered write visible to stat before the
                # next sample. Durability is handled once at completion.
                partial.flush()
        remaining -= len(block)
    require(not source.read(1) and check.hexdigest() == digest)


def persisted(path, filesystem):
    # Resolve delayed allocation before measuring or sampling available space.
    before = regular(path, filesystem)
    with path.open("r+b") as stream:
        require(os.path.samestat(before, os.fstat(stream.fileno())))
        os.fsync(stream.fileno())
        info = regular(path, filesystem)
        require(os.path.samestat(before, info) and info.st_size == before.st_size)
        return info


def receive(stage, target, filesystem, budget, command, source, digest, size, metadata):
    # Only this root-only scratch name can be resumed, by the exact original request.
    part = stage / (".partial-" + hashlib.sha256(command.encode()).hexdigest())
    existing_stage = exists(stage)
    entries = set(os.listdir(stage)) if existing_stage else set()
    require(not entries or (part.name in entries and entries <= {part.name, *metadata}))
    prior = persisted(part, filesystem) if entries else None
    start = prior.st_size if prior else 0
    require(start <= size and (len(entries) <= 1 or start == size))
    pending = {part.name: (size, prior)}
    for name, expected in metadata.items():
        path = stage / name
        side = persisted(path, filesystem) if name in entries else None
        if side:
            require(side.st_size <= len(expected) and path.read_bytes() == expected[:side.st_size])
        pending[name] = (len(expected), side)
    need_profile = int(not exists(target.parent))
    budget.check(need_profile + int(not existing_stage), pending.values())
    if not existing_stage:
        stage.mkdir(mode=0o700)
    directory(stage, private=True)
    require(location(stage) == filesystem)
    sync_dir(stage.parent)
    budget.check(need_profile, pending.values())
    with part.open("r+b" if entries else "x+b") as output:
        info = regular(part, filesystem)
        require(os.path.samestat(os.fstat(output.fileno()), info) and info.st_size == start)
        require(prior is None or os.path.samestat(prior, info))

        def before_append(offset):
            # Recheck after reading each chunk, including the first one after
            # replay. Credit only observed allocation, never a logical offset.
            current = regular(part, filesystem)
            require(os.path.samestat(info, current) and current.st_size == offset)
            if prior and offset == start:
                require(current.st_blocks == prior.st_blocks)
            pending[part.name] = (size, current)
            budget.check(need_profile, pending.values())

        consume(source, size, digest, output, before_append)
        os.fsync(output.fileno())
    require(regular(part, filesystem).st_size == size)
    del pending[part.name]
    for name, expected in metadata.items():
        budget.check(need_profile, pending.values())
        path = stage / name
        _, previous = pending[name]
        with path.open("r+b" if previous else "xb") as sidecar:
            current = regular(path, filesystem)
            require(os.path.samestat(os.fstat(sidecar.fileno()), current))
            if previous:
                require(os.path.samestat(previous, current) and previous.st_size == current.st_size
                        and previous.st_blocks == current.st_blocks)
                sidecar.seek(current.st_size)
            sidecar.write(expected[current.st_size:])
            sidecar.flush()
            os.fsync(sidecar.fileno())
        del pending[name]
    sync_dir(stage)
    budget.check(need_profile)
    rename_new(part, stage / ARTIFACT)
    sync_dir(stage)


def handle_request(source):
    owner = prerequisites()
    require(os.environ.get("SUDO_UID") == str(owner))
    line = source.readline(512)
    require(len(line) < 512 and line.endswith(b"\n"))
    command, minimum, daily = line[:-1].decode("ascii").rsplit(" ", 2)
    probe = CHECK.fullmatch(command)
    if probe:
        release = probe[1]
        limits = budgets(minimum, daily)
        require(not source.read(1))
    else:
        release, name, digest, size, metadata = details(command)
        limits = budgets(minimum, daily, size)
    with locked():
        require(daily_owner() == owner)
        filesystem = location(ROOT / "releases")
        budget = SpaceBudget(filesystem, *limits)
        stage, target = layout(release, filesystem)
        if probe:
            require(not exists(stage) and not exists(target))
            # Probe has no artifact size yet. Each of the three bounded sidecars
            # fits in the smallest supported unit, plus the stage and optional profile.
            budget.check(4 + int(not exists(target.parent)))
            return f"READY release-v2 {release}"
        bundle = target if exists(target) else stage
        if bundle == target or exists(stage / ARTIFACT):
            budget.check(int(not exists(target.parent)))
            consume(source, size, digest)
        else:
            receive(stage, target, filesystem, budget, command, source, digest, size, metadata)
        require(layout(release, filesystem) == (stage, target))
        verify(bundle, filesystem, digest, size, metadata)
        sync_dir(bundle)
        sync_dir(bundle.parent)
        budget.check(int(not exists(target.parent)))
        return f"OK {name} {digest}"


def promote(command, minimum, next_daily):
    owner = prerequisites()
    require(os.environ.get("SUDO_UID") != str(owner))
    release, name, digest, size, metadata = details(command)
    limits = budgets(minimum, next_daily, size)
    with locked():
        require(daily_owner() == owner)
        filesystem = location(ROOT / "releases")
        budget = SpaceBudget(filesystem, *limits)
        stage, target = layout(release, filesystem)
        require(exists(stage) or exists(target))
        # The artifact is already charged to free space, including after a lost response.
        budget.check(int(not exists(target.parent)))
        if exists(stage):
            previous = verify(stage, filesystem, digest, size, metadata)
            if not exists(target.parent):
                budget.check(1)
                target.parent.mkdir(mode=0o700)
            sync_dir(stage.parent)
            require(layout(release, filesystem) == (stage, target))
            budget.check()
            rename_new(stage, target)
        else:
            previous = None
        # A failed fsync or readback never removes or replaces the installed bundle.
        sync_dir(target.parent)
        sync_dir(stage.parent)
        require(layout(release, filesystem) == (stage, target) and not exists(stage))
        current = verify(target, filesystem, digest, size, metadata)
        require(previous is None or os.path.samestat(previous, current))
        free = budget.check()
        return (f"backup_promotion=verified\nrelease_artifact={release}\n"
                f"release_sha256={digest}\nrelease_free_bytes={free}")


def main(args, source):
    if not args:
        return handle_request(source)
    require(len(args) == 7 and args[0] == "--promote" and not source.read(1))
    return promote("upload release-v2 " + " ".join(args[1:5]), args[5], args[6])


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(main(sys.argv[1:], sys.stdin.buffer))
    except Exception:
        sys.exit("release-v2 rejected")

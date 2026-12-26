"""The credential-free fixtures exercise the real state machine on private files."""
import errno
import hashlib
import importlib.util
import io
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


SCRIPTS = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("release_transport", SCRIPTS / "daily/release_transport.py")
transport = importlib.util.module_from_spec(SPEC)
if os.name == "nt":
    with patch.dict(sys.modules, {"fcntl": SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=Mock())}):
        SPEC.loader.exec_module(transport)
else:
    SPEC.loader.exec_module(transport)

RID = "299-164cdfc48a8d-1797829201-00000000"
NAME = "sub2api-20261215T123456Z.tar.age"
DATA = transport.HEAD + b"synthetic test only" * 12
SHA = hashlib.sha256(DATA).hexdigest()
SIZE = len(DATA)
BLOCK = 4096
FLOOR = 1073741824
DAILY = 8192
RESERVE = FLOOR + DAILY + 2 * BLOCK
CHECK = f"check release-v2 {RID} {FLOOR} {DAILY}"
UPLOAD = f"upload release-v2 {RID} {NAME} {SHA} {SIZE} {FLOOR} {DAILY}"
PROMOTE = ["--promote", RID, NAME, SHA, str(SIZE), str(FLOOR), str(DAILY)]
OK = f"OK {NAME} {SHA}"


def request(command=UPLOAD, payload=DATA):
    return transport.main([], io.BytesIO(command.encode() + b"\n" + payload))


def promote(args=PROMOTE, payload=b""):
    with patch.dict(os.environ, {"SUDO_UID": "0"}):
        return transport.main(args, io.BytesIO(payload))


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "backup"
    releases = root / "releases"
    daily = root / "daily"
    releases.mkdir(parents=True)
    daily.mkdir()
    (daily / NAME).write_bytes(b"unchanged independent daily")
    locks = {root / ".release-promotion.lock": 0o640, root / ".backup-retention.lock": 0o644}
    for path in locks:
        path.touch()
    stage = releases / (".upload-" + RID)
    target = releases / "299" / RID
    devices = {}
    free = {}
    units = {}
    sectors = {}
    owners = {}
    modes = {}
    aliases = set()
    log = []
    native_lstat = Path.lstat

    def attributes(path):
        info = native_lstat(path)
        if not path.is_relative_to(root):
            return info
        # Simulate POSIX ownership on unprivileged runners; links and sizes come from disk.
        mode = 0o700 if stat.S_ISDIR(info.st_mode) else 0o600
        kind = stat.S_IFLNK if path in aliases else stat.S_IFMT(info.st_mode)
        unit = units.get(releases, BLOCK)
        blocks = (info.st_size + unit - 1) // unit * (unit // 512) if type(unit) is int and unit >= 512 else 0
        return SimpleNamespace(st_mode=kind | modes.get(path, locks.get(path, mode)), st_uid=owners.get(path, 123 if path == daily else 0),
                               st_blocks=sectors.get(path, blocks),
                               st_gid=0, st_size=info.st_size, st_nlink=info.st_nlink, st_dev=info.st_dev, st_ino=info.st_ino)

    def move(old, new):
        if os.path.lexists(new):
            raise FileExistsError(new)
        old.rename(new)
        log.append(("rename", old, new))

    def sync(folder):
        log.append(("sync", folder))

    monkeypatch.setattr(Path, "lstat", attributes)
    monkeypatch.setattr(transport, "ROOT", root)
    monkeypatch.setattr(transport, "prerequisites", transport.daily_owner)
    monkeypatch.setenv("SUDO_UID", "123")
    monkeypatch.setattr(transport, "location", lambda p: devices.get(p, (1, 20)))
    monkeypatch.setattr(transport, "rename_new", move)
    monkeypatch.setattr(transport, "sync_dir", sync)
    monkeypatch.setattr(transport.os, "statvfs", lambda p: SimpleNamespace(f_frsize=units.get(p, BLOCK)), raising=False)
    monkeypatch.setattr(transport.shutil, "disk_usage", lambda p: SimpleNamespace(free=free.get(p, RESERVE + 20 * BLOCK)))
    if not hasattr(hashlib, "file_digest"):
        monkeypatch.setattr(hashlib, "file_digest", lambda f, alg: hashlib.new(alg, f.read()), raising=False)
    yield SimpleNamespace(**locals())
    assert (daily / NAME).read_bytes() == b"unchanged independent daily"
    assert list(daily.iterdir()) == [daily / NAME]


def test_no_duplicate_and_independent_readback_after_lost_replies(storage):
    s = storage
    assert request(CHECK, b"") == "READY release-v2 " + RID
    assert not list(s.releases.iterdir())
    assert request() == OK
    first = (s.stage / transport.ARTIFACT).stat()
    assert request() == OK
    assert not s.target.exists()
    with pytest.raises(ValueError):
        request(CHECK, b"")
    result = promote()
    assert result.splitlines() == ["backup_promotion=verified", "release_artifact=" + RID,
                                   "release_sha256=" + SHA, "release_free_bytes=" + str(RESERVE + 20 * BLOCK)]
    assert not s.stage.exists()
    assert {p.name for p in s.target.iterdir()} == {"artifact.tar.age", "artifact.tar.age.sha256", "manifest", "bundle.sha256"}
    manifest = f"release_id={RID}\ntransport_artifact={NAME}\nsha256={SHA}\n".encode()
    assert (s.target / "manifest").read_bytes() == manifest
    expected = "".join(f"{hashlib.sha256((s.target / k).read_bytes()).hexdigest()}  {k}\n"
                       for k in ("artifact.tar.age", "artifact.tar.age.sha256", "manifest"))
    assert (s.target / "bundle.sha256").read_bytes() == expected.encode()
    assert s.log[-3:] == [("rename", s.stage, s.target), ("sync", s.target.parent), ("sync", s.releases)]
    s.free[s.releases] = RESERVE
    assert request() == OK
    assert promote().endswith("release_free_bytes=" + str(RESERVE))
    assert os.path.samestat(first, (s.target / transport.ARTIFACT).stat())
    assert first.st_nlink == 1
    with pytest.raises(ValueError):
        request(CHECK, b"")
    s.free[s.root] = RESERVE - 1
    for action in (request, promote):
        with pytest.raises(ValueError):
            action()
    assert (s.target / transport.ARTIFACT).read_bytes() == DATA


def test_fragmented_pipe_reads_and_lock_order(storage):
    class ShortReads(io.BytesIO):
        def read(self, n=-1):
            return super().read(min(7, n))

    observed = []

    def lock(handle, operation):
        assert operation == transport.fcntl.LOCK_EX | transport.fcntl.LOCK_NB
        info = os.fstat(handle.fileno())
        observed.append(next(path.name for path in storage.locks if os.path.samestat(path.stat(), info)))

    with patch.object(transport.fcntl, "flock", lock):
        assert transport.main([], ShortReads(UPLOAD.encode() + b"\n" + DATA)) == OK
        assert promote().startswith("backup_promotion=verified")
    assert observed == [".release-promotion.lock", ".backup-retention.lock"] * 2


@pytest.mark.parametrize("failure", ["readonly", "old_python", "uid", "not_writable", "no_renameat2", "unsafe_parent"])
def test_preflight_checks_os_dependencies_without_changing_storage(tmp_path, monkeypatch, failure):
    folder = tmp_path.resolve()
    addresses = []
    monkeypatch.setattr(transport, "ROOT", folder)
    monkeypatch.setattr(transport, "sys", SimpleNamespace(platform="linux", version_info=(3, 10 if failure == "old_python" else 11)))
    checks = SimpleNamespace(getuid=lambda: 0, geteuid=lambda: int(failure == "uid"), getegid=lambda: 0,
                             statvfs=lambda _: SimpleNamespace(f_flag=int(failure == "readonly")), ST_RDONLY=1,
                             access=lambda *_: failure != "not_writable", W_OK=2, X_OK=1)
    monkeypatch.setattr(transport, "os", checks)
    monkeypatch.setattr(transport, "daily_owner", lambda: 123)

    def guard(path):
        addresses.append(path)
        if failure == "unsafe_parent":
            raise ValueError

    def rename(old, new):
        assert old == new == ""
        raise OSError(errno.ENOSYS if failure == "no_renameat2" else errno.ENOENT, "mock")

    monkeypatch.setattr(transport, "directory", guard)
    monkeypatch.setattr(transport, "rename_new", rename)
    with pytest.raises(ValueError):
        transport.prerequisites()
    if failure == "readonly":
        assert folder / "releases" in addresses
    assert not list(folder.iterdir())


@pytest.mark.parametrize("separate", [False, True])
def test_probe_then_capacity_drop_before_first_write(storage, separate):
    s = storage
    if separate:
        s.devices[s.daily] = (2, 22)
    exact = (FLOOR if separate else RESERVE) + 6 * BLOCK
    s.free.update({s.daily: RESERVE if separate else exact, s.releases: exact})
    assert request(CHECK, b"").startswith("READY")
    s.free[s.releases] -= 1
    with pytest.raises(ValueError):
        request()
    assert not s.stage.exists()
    s.free[s.releases] += 1
    assert request() == OK
    s.free[s.releases] = (FLOOR if separate else RESERVE) + BLOCK
    assert promote().startswith("backup_promotion=verified")


def frames(size, daily):
    payload = transport.HEAD + b"p" * (size - len(transport.HEAD))
    digest = hashlib.sha256(payload).hexdigest()
    fields = [RID, NAME, digest, str(size), str(FLOOR), str(daily)]
    return ("upload release-v2 " + " ".join(fields), payload, ["--promote", *fields], f"OK {NAME} {digest}")


@pytest.mark.parametrize("separate, drop", [(False, 1), (True, 1), (False, 0), (True, 0)])
def test_check_each_mib_before_writing_and_resume_the_only_partial(storage, monkeypatch, separate, drop):
    s = storage
    if separate:
        s.devices[s.daily] = (2, 22)
        s.units[s.daily] = 16384
    size = 9000022
    chunk = 1024 * 1024
    upload, payload, args, ok = frames(size, size)
    unit = s.units.get(s.daily, BLOCK)
    daily = ((size + unit - 1) // unit + 2) * unit
    total = ((size + BLOCK - 1) // BLOCK + 5) * BLOCK
    charges = []

    def usage(path):
        files = list(s.releases.rglob("*"))
        occupied = sum(BLOCK if p.is_dir() else ((p.stat().st_size + BLOCK - 1) // BLOCK) * BLOCK for p in files)
        written = next((p.stat().st_size for p in files if p.name.startswith(".partial-")), 0)
        if path == s.daily:
            charges.append(written)
        free = FLOOR + (daily if path == s.daily or not separate else 0)
        if path != s.daily or not separate:
            free += total - occupied
        if written >= chunk and path == s.daily:
            free -= drop
        return SimpleNamespace(free=free)

    monkeypatch.setattr(transport.shutil, "disk_usage", usage)
    if drop:
        with pytest.raises(ValueError):
            request(upload, payload)
        part, = s.stage.iterdir()
        assert part.stat().st_size == chunk
        assert part.read_bytes() == payload[:chunk]
        original = part.stat()
        with pytest.raises(ValueError):
            request(upload, payload)
        with pytest.raises(ValueError):
            promote(args)
        assert not s.target.parent.exists()
        assert list(s.stage.iterdir()) == [part]
        drop = 0
    else:
        original = None
    assert request(upload, payload) == ok
    assert set(range(0, size, chunk)) <= set(charges)
    assert (s.stage / transport.ARTIFACT).read_bytes() == payload
    if original:
        assert os.path.samestat(original, (s.stage / transport.ARTIFACT).stat())
    assert promote(args).startswith("backup_promotion=verified")


@pytest.mark.parametrize("sectors, extra", [(0, 2), (9, 1), (16, 0), (80, 0)])
def test_live_partial_uses_measured_allocation_even_on_short_non_aligned_writes(storage, monkeypatch, sectors, extra):
    s = storage
    size = 2 * BLOCK + 1
    upload, payload, _, ok = frames(size, size)
    writes = []
    real_sync = os.fsync
    syncs = []

    class Pipe(io.BytesIO):
        def read(self, n=-1):
            return super().read(min(n, BLOCK + 1))

    def usage(p):
        part = next(s.stage.glob(".partial-*"), None)
        if part and part in s.sectors and part.stat().st_size == BLOCK + 1:
            writes.append(part.stat().st_size)
            # 5 daily blocks, 4 remaining metadata/directory blocks, 1 payload
            # block beyond the first two, plus any unallocated prefix blocks.
            return SimpleNamespace(free=FLOOR + (10 + extra) * BLOCK - 1)
        return SimpleNamespace(free=FLOOR + 13 * BLOCK)

    command = upload.rsplit(" ", 2)[0]
    part = s.stage / (".partial-" + hashlib.sha256(command.encode()).hexdigest())
    s.sectors[part] = sectors
    monkeypatch.setattr(transport.shutil, "disk_usage", usage)
    monkeypatch.setattr(transport.os, "fsync", lambda fd: (syncs.append(fd), real_sync(fd))[1])
    with pytest.raises(ValueError):
        transport.main([], Pipe(upload.encode() + b"\n" + payload))
    assert writes and not syncs
    assert part.read_bytes() == payload[:BLOCK + 1]
    s.sectors.clear()
    assert request(upload, payload) == ok


@pytest.mark.parametrize("short", [4096, 1, 0])
def test_per_file_rounding_before_stage_and_through_promotion(storage, monkeypatch, short):
    # A single rounding after addition loses one block. Charge actual directory
    # entries and file allocations against the same device after each write.
    s = storage
    upload, payload, args, ok = frames(1048577, 1052671)
    exact = 1075875840
    assert exact == FLOOR + 2 * 1052672 + 7 * BLOCK

    def usage(_):
        used = sum(BLOCK if p.is_dir() else ((p.stat().st_size + BLOCK - 1) // BLOCK) * BLOCK
                   for p in s.releases.rglob("*"))
        return SimpleNamespace(free=exact - short - used)

    monkeypatch.setattr(transport.shutil, "disk_usage", usage)
    assert request(f"check release-v2 {RID} {FLOOR} 1052671", b"").startswith("READY")
    if short:
        with pytest.raises(ValueError):
            request(upload, payload)
        assert not s.stage.exists(), [(p.name, p.stat().st_size) for p in s.stage.iterdir()]
        assert not s.log
        return
    assert request(upload, payload) == ok
    assert usage(None).free == FLOOR + 1052672 + 3 * BLOCK
    assert request(upload, payload) == ok
    assert promote(args).endswith("release_free_bytes=1074802688")
    assert (s.target / transport.ARTIFACT).read_bytes() == payload
    assert request(upload, payload) == ok
    assert promote(args).endswith("release_free_bytes=1074802688")


@pytest.mark.parametrize("prefix, sectors, needed", [
    (4095, 8, 2), (4096, 8, 2), (4097, 16, 1), (8191, 16, 1), (8192, 16, 1),
    (4097, 8, 2), (4097, 0, 3), (4097, 9, 2), (4097, 32, 1),
])
def test_resume_credits_only_allocated_prefix_blocks(storage, prefix, sectors, needed):
    s = storage
    upload, payload, _, ok = frames(8193, 8193)
    with pytest.raises(ValueError):
        request(upload, payload[:prefix])
    part, = s.stage.iterdir()
    s.sectors[part] = sectors  # st_blocks is in 512-byte units, including on 4 KiB filesystems.
    s.free[s.releases] = FLOOR + (5 + needed + 4) * BLOCK - 1
    with pytest.raises(ValueError):
        request(upload, payload)
    assert part.read_bytes() == payload[:prefix]
    assert list(s.stage.iterdir()) == [part]
    s.free[s.releases] += 1
    assert request(upload, payload) == ok


@pytest.mark.parametrize("phase", ["probe", "upload", "retry", "promotion", "committed"])
def test_independent_granules_and_no_rebilling(storage, phase):
    s = storage
    s.devices[s.daily] = (2, 22)
    s.devices[s.root] = (3, 23)
    s.units.update({s.root: 1024, s.daily: 16384, s.releases: 2048})
    upload, payload, args, ok = frames(2049, 4097)
    if phase in ("retry", "promotion", "committed"):
        assert request(upload, payload) == ok
    if phase == "committed":
        promote(args)
    release_blocks = {"probe": 5, "upload": 7, "retry": 1, "promotion": 1, "committed": 0}[phase]
    s.free.update({s.root: FLOOR, s.daily: FLOOR + 3 * 16384, s.releases: FLOOR + release_blocks * 2048})

    def action():
        if phase == "probe":
            return request(f"check release-v2 {RID} {FLOOR} 4097", b"")
        if phase in ("promotion", "committed"):
            return promote(args)
        return request(upload, payload)

    for path in (s.daily, s.releases, s.root):
        s.free[path] -= 1
        with pytest.raises(ValueError):
            action()
        s.free[path] += 1
        assert s.stage.exists() == (phase in ("retry", "promotion"))
        assert s.target.parent.exists() == (phase == "committed")
    assert action().startswith(("READY", ok, "backup_promotion=verified"))


@pytest.mark.parametrize("kind, invalid", [
    ("free", True), ("free", None), ("free", -1), ("free", float("inf")), ("free", 10**18),
    ("device", True), ("device", -1), ("device", 10**18),
    ("unit", True), ("unit", 0), ("unit", 511), ("unit", 4096.0), ("unit", None),
    ("unit", 10**18), ("unit", 8192),  # conflicts with the other paths on this device
])
def test_unproven_capacity_readings_rejected_before_mutation(storage, kind, invalid):
    s = storage
    if kind == "device":
        s.devices[s.daily] = (invalid, 22)
    else:
        (s.free if kind == "free" else s.units)[s.daily] = invalid
    with pytest.raises(ValueError):
        request(CHECK, b"")
    with pytest.raises(ValueError):
        request()
    assert not list(s.releases.iterdir())


@pytest.mark.parametrize("sectors", [None, False, -1, 8.0, 2**63])
def test_invalid_partial_allocation_never_credits_or_appends(storage, sectors):
    with pytest.raises(ValueError):
        request(payload=DATA[:-1])
    part, = storage.stage.iterdir()
    storage.sectors[part] = sectors
    with pytest.raises(ValueError):
        request()
    assert part.read_bytes() == DATA[:-1]


@pytest.mark.parametrize("failure", ["sync", "changed_allocation", "less_space", "unit_change", "mount_change"])
def test_recheck_persisted_prefix_before_append(storage, monkeypatch, failure):
    s = storage
    with pytest.raises(ValueError):
        request(payload=DATA[:-1])
    part, = s.stage.iterdir()

    class Drift(io.BytesIO):
        def read(self, n=-1):
            if failure == "changed_allocation":
                s.sectors[part] = 0
            elif failure == "less_space":
                s.free[s.releases] = RESERVE + 4 * BLOCK - 1
            elif failure == "unit_change":
                s.units.update(dict.fromkeys([s.root, s.releases, s.daily], 2048))
            elif failure == "mount_change":
                s.devices[s.daily] = (1, 21)
            return super().read(n)

    if failure == "sync":
        monkeypatch.setattr(transport.os, "fsync", Mock(side_effect=OSError("unproven allocation")))
    with pytest.raises(OSError if failure == "sync" else ValueError):
        transport.main([], Drift(UPLOAD.encode() + b"\n" + DATA))
    assert part.read_bytes() == DATA[:-1]
    assert list(s.stage.iterdir()) == [part]


@pytest.mark.parametrize("length, sectors, extra", [(0, 0, 1), (5, 8, 0), (5, 0, 1)])
def test_interrupted_sidecar_accounted_per_file(storage, length, sectors, extra):
    s = storage
    with patch.object(transport, "rename_new", side_effect=OSError):
        with pytest.raises(OSError):
            request()
    side = s.stage / "manifest"
    data = side.read_bytes()
    side.write_bytes(data[:length])
    s.sectors[side] = sectors
    s.free[s.releases] = RESERVE + (1 + extra) * BLOCK - 1
    with pytest.raises(ValueError):
        request()
    assert side.read_bytes() == data[:length]
    s.free[s.releases] += 1
    assert request() == OK
    assert side.read_bytes() == data


@pytest.mark.parametrize("phase", ["part", "first", "second", "third", "profile"])
def test_remeasure_before_each_directory_or_file(storage, phase, monkeypatch):
    s = storage
    if phase == "profile":
        request()
        verify = transport.verify

        def drift(*args):
            info = verify(*args)
            s.free[s.releases] = RESERVE + BLOCK - 1
            return info

        monkeypatch.setattr(transport, "verify", drift)
        with pytest.raises(ValueError):
            promote()
        assert not s.target.parent.exists()
        assert (s.stage / transport.ARTIFACT).read_bytes() == DATA
        return

    def usage(_):
        entries = list(s.stage.iterdir()) if s.stage.exists() else []
        if s.stage.exists() and len(entries) == ["part", "first", "second", "third"].index(phase):
            if not entries or all(p.stat().st_size for p in entries):
                return SimpleNamespace(free=RESERVE + (5 - len(entries)) * BLOCK - 1)
        return SimpleNamespace(free=RESERVE + 6 * BLOCK)

    monkeypatch.setattr(transport.shutil, "disk_usage", usage)
    with pytest.raises(ValueError):
        request()
    assert len(list(s.stage.iterdir())) == ["part", "first", "second", "third"].index(phase)
    assert not (s.stage / transport.ARTIFACT).exists()


def test_existing_profile_needs_no_new_directory_charge(storage):
    s = storage
    s.target.parent.mkdir()
    s.free[s.releases] = RESERVE + 4 * BLOCK
    assert request(CHECK, b"").startswith("READY")
    with pytest.raises(ValueError):
        request()
    assert not s.stage.exists()
    s.free[s.releases] += BLOCK
    assert request() == OK
    s.free[s.releases] = RESERVE
    assert request() == OK
    assert promote().startswith("backup_promotion=verified")


@pytest.mark.parametrize("phase", ["probe", "upload", "retry", "promotion"])
def test_separate_daily_device_budget_protected_at_each_step(storage, phase):
    s = storage
    s.devices[s.daily] = (2, 22)
    if phase in ("retry", "promotion"):
        request()
    s.free[s.daily] = RESERVE - 1
    with pytest.raises(ValueError):
        if phase == "probe":
            request(CHECK, b"")
        elif phase == "promotion":
            promote()
        else:
            request()
    assert not s.target.exists()
    assert s.stage.exists() == (phase in ("retry", "promotion"))


def test_truncated_transfer_resumes_only_after_prefix_match_and_exact_remaining_budget(storage):
    s = storage
    prefix = DATA[:-32]
    with pytest.raises(ValueError):
        request(payload=prefix)
    part, = s.stage.iterdir()
    initial = part.stat()
    assert part.read_bytes() == prefix
    with pytest.raises(ValueError):
        request(payload=transport.HEAD + b"X" * (SIZE - len(transport.HEAD)))
    assert part.read_bytes() == prefix
    s.free[s.releases] = RESERVE + 4 * BLOCK - 1
    with pytest.raises(ValueError):
        request()
    assert part.read_bytes() == prefix
    s.free[s.releases] += 1
    assert request() == OK
    assert os.path.samestat(initial, (s.stage / transport.ARTIFACT).stat())


@pytest.mark.parametrize("damage", ["hardlink", "symlink", "uid", "mode", "extra", "digest", "sidecar", "manifest",
                                     "checksum", "device", "bind_mount", "file_mount", "second_source"])
def test_invalid_source_cannot_be_promoted_or_replaced(storage, damage):
    s = storage
    request()
    artifact = s.stage / transport.ARTIFACT
    if damage == "hardlink":
        os.link(artifact, s.root / "alias")
    elif damage == "symlink":
        s.aliases.add(artifact)
    elif damage == "uid":
        s.owners[artifact] = 123
    elif damage == "mode":
        s.modes[s.stage] = 0o770
    elif damage == "extra":
        (s.stage / "unknown").touch()
    elif damage == "digest":
        artifact.write_bytes(DATA[:-1] + b"!")
    elif damage in ("sidecar", "manifest", "checksum"):
        key = {"sidecar": "artifact.tar.age.sha256", "manifest": "manifest", "checksum": "bundle.sha256"}[damage]
        with (s.stage / key).open("ab") as f:
            f.write(b"\n")
    elif damage in ("device", "bind_mount"):
        s.devices[s.stage] = (3 if damage == "device" else 1, 21)
    elif damage == "file_mount":
        s.devices[artifact] = (1, 21)
    else:
        s.target.mkdir(parents=True)
    before = {p.name: p.read_bytes() for p in s.stage.iterdir()}
    for action in (request, promote):
        with pytest.raises((ValueError, OSError)):
            action()
    assert before == {p.name: p.read_bytes() for p in s.stage.iterdir()}


@pytest.mark.parametrize("target", [False, True])
def test_conflict_checks_exact_metadata_and_payload_before_and_after_commit(storage, target):
    request()
    if target:
        promote()
    for wrong in (UPLOAD.replace(SHA, "a" * 64), UPLOAD.replace(NAME, NAME.replace("123456", "123457")),
                  UPLOAD.replace(f" {SIZE} ", f" {SIZE + 1} ")):
        with pytest.raises(ValueError):
            request(wrong)
    with pytest.raises(ValueError):
        request(payload=DATA + b"x")
    with pytest.raises(ValueError):
        request(payload=DATA[:-1] + b"x")
    assert request() == OK
    assert storage.target.exists() == target


@pytest.mark.parametrize("phase", ["before", "after", "fsync", "post_read", "race"])
def test_promotion_failure_never_deletes_last_source(storage, phase, monkeypatch):
    s = storage
    request()
    original = (s.stage / transport.ARTIFACT).stat()
    original_verify = transport.verify

    def move(old, new):
        if phase == "race":
            new.mkdir()
            (new / "sentinel").write_bytes(b"untouched")
        if phase == "before":
            raise OSError(errno.EXDEV, "cannot cross mounts")
        s.move(old, new)
        if phase == "after":
            raise OSError("interrupted")

    def sync(folder):
        if phase == "fsync" and s.target.exists():
            raise OSError("fsync")
        s.sync(folder)

    def read(path, *args):
        if phase == "post_read" and path == s.target:
            raise OSError("readback")
        return original_verify(path, *args)

    with monkeypatch.context() as local:
        local.setattr(transport, "rename_new", move)
        local.setattr(transport, "sync_dir", sync)
        local.setattr(transport, "verify", read)
        with pytest.raises(OSError):
            promote()
    path = s.stage if phase in ("before", "race") else s.target
    assert os.path.samestat(original, (path / transport.ARTIFACT).stat())
    if phase == "race":
        assert (s.target / "sentinel").read_bytes() == b"untouched"
        with pytest.raises(ValueError):
            promote()
    else:
        assert promote().startswith("backup_promotion=verified")


def test_interruption_after_sidecars_before_publish_resumes(storage):
    with patch.object(transport, "rename_new", side_effect=OSError):
        with pytest.raises(OSError):
            request()
    part, = storage.stage.glob(".partial-*")
    info = part.stat()
    with pytest.raises(ValueError):
        promote()
    assert request() == OK
    assert os.path.samestat(info, (storage.stage / transport.ARTIFACT).stat())


@pytest.mark.parametrize("action", ["upload", "promote"])
def test_space_lost_after_rename_never_acknowledges_or_deletes(storage, action, monkeypatch):
    s = storage
    if action == "promote":
        request()

    def drift(old, new):
        s.move(old, new)
        s.free[s.daily] = RESERVE - 1

    monkeypatch.setattr(transport, "rename_new", drift)
    with pytest.raises(ValueError):
        (request if action == "upload" else promote)()
    path = (s.stage if action == "upload" else s.target) / transport.ARTIFACT
    assert path.read_bytes() == DATA
    s.free.clear()
    assert request() == OK


@pytest.mark.parametrize("value", [str(SIZE - 1), "0", "01", "true"])
def test_omitted_or_insufficient_daily_estimate_never_writes(storage, value):
    with pytest.raises(ValueError):
        request(UPLOAD.rsplit(" ", 1)[0] + " " + value)
    assert not storage.stage.exists()
    request()
    with pytest.raises(ValueError):
        promote([*PROMOTE[:-1], value])
    assert (storage.stage / transport.ARTIFACT).read_bytes() == DATA


def test_unknown_claim_and_tampered_target_are_not_repaired(storage):
    s = storage
    assert request(CHECK, b"").startswith("READY")
    s.stage.mkdir()
    (s.stage / "unknown").write_bytes(b"keep")
    with pytest.raises(ValueError):
        request()
    assert list(s.stage.iterdir()) == [s.stage / "unknown"]
    assert (s.stage / "unknown").read_bytes() == b"keep"


def test_receipt_loss_with_changed_target_fails_readback(storage):
    request()
    promote()
    artifact = storage.target / transport.ARTIFACT
    artifact.write_bytes(DATA[:-1] + b"!")
    for action in (request, promote):
        with pytest.raises(ValueError):
            action()
    assert not storage.stage.exists()
    assert artifact.read_bytes() == DATA[:-1] + b"!"


@pytest.mark.parametrize("invalid", ["0", "-1", "00", "012", "NaN", "1.0", "9999999999999999999"])
def test_bad_budgets_and_size_fail_before_creating_paths(storage, invalid):
    for index in (-1, -2, -3):
        parts = UPLOAD.split()
        parts[index] = invalid
        with pytest.raises(ValueError):
            request(" ".join(parts))
    for args in ([*PROMOTE[:-1], invalid], [*PROMOTE[:-2], invalid, str(DAILY)]):
        with pytest.raises(ValueError):
            promote(args)
    assert not storage.stage.exists()


@pytest.mark.parametrize("minimum", ["1073741823", "1073741825", "5368709120", "5905580032", "5905580033"])
def test_capacity_helper_rejects_every_other_floor(storage, minimum):
    with pytest.raises(ValueError):
        request(CHECK.replace(str(FLOOR), minimum), b"")
    with pytest.raises(ValueError):
        request(UPLOAD.replace(str(FLOOR), minimum))
    with pytest.raises(ValueError):
        promote([*PROMOTE[:-2], minimum, str(DAILY)])
    assert not list(storage.releases.iterdir())


def test_privileged_arguments_and_lock_failures_are_closed(storage):
    s = storage
    for args in (["--promote"], ["--unknown"], PROMOTE + ["extra"], PROMOTE):
        with pytest.raises(ValueError):
            transport.main(args, io.BytesIO())
    with pytest.raises(ValueError):
        promote(payload=b"x")
    with patch.dict(os.environ, {"SUDO_UID": "999"}):
        with pytest.raises(ValueError):
            request()
    for command in (UPLOAD.replace(str(FLOOR), str(FLOOR - 1)), UPLOAD[:-4] + str(SIZE - 1),
                    UPLOAD.replace(NAME, "../../escape"), UPLOAD.replace("123456", "256060"),
                    UPLOAD.replace("upload", "promote"), "check release-v2 " + RID, "X" * 512, UPLOAD + " x", CHECK):
        with pytest.raises(ValueError):
            request(command)
    with patch.object(transport.fcntl, "flock", side_effect=BlockingIOError):
        with pytest.raises(BlockingIOError):
            request()
    for path in s.locks:
        s.owners[path] = 123
        with pytest.raises(ValueError):
            request(CHECK, b"")
        s.owners.clear()
    assert not list(s.releases.iterdir())


@pytest.mark.parametrize("fault", ["readonly", "missing", "unsafe", "different_mount", "low_space", "owner"])
def test_readiness_is_read_only_and_refuses_unknown_or_unsafe_state(storage, fault, monkeypatch):
    s = storage
    if fault == "readonly":
        monkeypatch.setattr(transport, "prerequisites", Mock(side_effect=PermissionError))
    elif fault == "missing":
        next(iter(s.locks)).unlink()
    elif fault == "unsafe":
        s.target.parent.mkdir()
        s.modes[s.target.parent] = 0o777
    elif fault == "different_mount":
        s.target.parent.mkdir()
        s.devices[s.target.parent] = (1, 30)
    elif fault == "low_space":
        s.free[s.root] = RESERVE + 5 * BLOCK - 1
    else:
        s.owners[s.daily] = 0
    with pytest.raises((ValueError, OSError)):
        request(CHECK, b"")
    assert not s.stage.exists() and not s.target.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="real Linux renameat2, mount IDs, directory fsync and flock")
def test_linux_kernel_primitives_on_synthetic_files_only(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    assert transport.location(a) == transport.location(b)
    with pytest.raises(FileExistsError):
        transport.rename_new(a, b)
    assert a.is_dir() and b.is_dir()
    c = tmp_path / "c"
    transport.rename_new(a, c)
    assert c.is_dir() and not a.exists()
    transport.sync_dir(tmp_path)
    with (tmp_path / "lock").open("w") as first, (tmp_path / "lock").open("rb") as second:
        transport.fcntl.flock(first, transport.fcntl.LOCK_EX | transport.fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            transport.fcntl.flock(second, transport.fcntl.LOCK_EX | transport.fcntl.LOCK_NB)

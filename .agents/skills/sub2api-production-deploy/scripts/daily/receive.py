#!/usr/bin/python3 -I
"""Forced SSH command for daily backups and isolated release transports."""
import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path


ROOT = Path("/srv/sub2api-backups")
CLEANER = "/usr/local/libexec/sub2api-daily-retention"
LEGACY = "/usr/local/libexec/sub2api-backup-receiver-legacy"
RELEASE_HELPER = Path("/usr/local/libexec/sub2api-release-transport-v2")
RELEASE_HELPER_SHA256 = "8a32becd90172d17b8911d518986600d9e49ed8f46b92f832076d09f3754b07e"
CAPACITY_RELEASE_HELPER = Path("/usr/local/libexec/sub2api-release-transport-capacity-v1")
CAPACITY_RELEASE_HELPER_SHA256 = "aec8e27d2f739f17dfb53011fb1c276f2eb1448da004bd01f31f848a4b164773"
RELEASE_ID = r"[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]{1,18}-[0-9a-f]{8}"
RELEASE_BUDGET = r" ([1-9][0-9]{0,17}) [1-9][0-9]{0,17}"
RELEASE_CHECK = re.compile(rf"check release-v2 ({RELEASE_ID})" + RELEASE_BUDGET)
RELEASE_UPLOAD = re.compile(
    rf"upload release-v2 {RELEASE_ID} (sub2api-[0-9]{{8}}T[0-9]{{6}}Z\.tar\.age) ([0-9a-f]{{64}}) ([1-9][0-9]{{0,17}})"
    + RELEASE_BUDGET
)
FLOOR = 5 * 1024**3
CAPACITY_FLOOR = 1073741824
LEGACY_RELEASE_FLOOR = 5905580032
AGE_HEADER = b"age-encryption.org/v1\n"
TRANSPORT = re.compile(r"upload daily (sub2api-(\d{8}T\d{6}Z)\.tar\.age) ([0-9a-f]{64})", re.ASCII)
BASELINE = re.compile(r"upload baseline sub2api-\d{8}T\d{6}Z(?:-baseline)?\.tar\.age [0-9a-f]{64}", re.ASCII)
COMMAND = re.compile(
    r"(upload|confirm) (scheduled|scheduled-v1) (sub2api-(\d{8}T\d{6}Z)\.tar\.age) ([0-9a-f]{64}) ([1-9]\d{0,14})",
    re.ASCII,
)


def require(condition):
    if not condition:
        raise ValueError("invalid backup request or state")


def verify(artifact, checksum, expected, size):
    for path in (artifact, checksum):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid())
    require(artifact.stat().st_size == size and checksum.stat().st_size == len(artifact.name) + 67)
    require(checksum.read_bytes() == f"{expected}  {artifact.name}\n".encode())
    with artifact.open("rb") as stream:
        require(stream.readline(len(AGE_HEADER)) == AGE_HEADER)
        stream.seek(0)
        require(hashlib.file_digest(stream, "sha256").hexdigest() == expected)


def sync_folder(folder):
    directory = os.open(folder, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def receive(artifact, checksum, expected, size, source, floor):
    folder = artifact.parent
    sidecar_bytes = f"{expected}  {artifact.name}\n".encode()
    capacity_frame = floor == CAPACITY_FLOOR
    if capacity_frame:
        unit = os.statvfs(folder).f_frsize
        require(type(unit) is int and 512 <= unit < 10**18)
        artifact_bytes = (size + unit - 1) // unit * unit
        sidecar_allocation = (len(sidecar_bytes) + unit - 1) // unit * unit
        require(shutil.disk_usage(folder).free >= floor + unit + artifact_bytes + sidecar_allocation)
        limit = size
    else:
        budget = shutil.disk_usage(folder).free - floor - 8192
        require(budget > 0 and (size is None or budget >= size))
        # The old upload daily frame supplies a digest without a length.
        limit = budget if size is None else size
    require(not os.path.lexists(artifact))
    with tempfile.TemporaryDirectory(dir=folder, prefix=".scheduled-") as temporary:
        pending = Path(temporary) / artifact.name
        sidecar = Path(temporary) / checksum.name
        with pending.open("xb") as output:
            while block := source.read(1024 * 1024):
                offset = output.tell()
                require(offset + len(block) <= limit)
                if capacity_frame:
                    # Credit allocated blocks of the observed prefix, bounded by its logical length.
                    current = os.fstat(output.fileno())
                    require(current.st_size == offset and type(current.st_blocks) is int and current.st_blocks >= 0)
                    occupied = min((offset + unit - 1) // unit, current.st_blocks * 512 // unit) * unit
                    require(shutil.disk_usage(folder).free >= floor + artifact_bytes - occupied + sidecar_allocation)
                require(output.write(block) == len(block))
                if capacity_frame:
                    output.flush()
            if size is None:
                size = output.tell()
            output.flush()
            os.fsync(output.fileno())
        if capacity_frame:
            require(shutil.disk_usage(folder).free >= floor + sidecar_allocation)
        with sidecar.open("xb") as output:
            output.write(sidecar_bytes)
            output.flush()
            os.fsync(output.fileno())
        verify(pending, sidecar, expected, size)
        require(shutil.disk_usage(folder).free >= floor)
        # Publish the checksum durably first. Only the final rename makes
        # the pair visible to the cleaner. A matching orphan is resumable.
        if os.path.lexists(checksum):
            verify(pending, checksum, expected, size)
        else:
            sidecar.rename(checksum)
        sync_folder(folder)
        require(not os.path.lexists(artifact))
        pending.rename(artifact)
        sync_folder(folder)


def rotate(name, digest, floor):
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C",
           "VERIFIED_DAILY_NAME": name, "VERIFIED_DAILY_SHA256": digest,
           "MINIMUM_KEEP_DAILY": "1", "MINIMUM_FREE_BYTES": str(floor)}

    def clean(*args):
        output = subprocess.check_output(
            [CLEANER, *args], env=env, text=True, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        lines = output.splitlines()
        values = dict(line.split("=", 1) for line in lines)
        numbers = {"candidate_count", "candidate_bytes", "free_before", "free_after"}
        fields = numbers | {"plan_sha256", "cleanup_mode", "cleanup_status", "protected_name", "protected_sha256"}
        require(len(lines) == len(fields) and values.keys() == fields)
        require(values["protected_name"] == name and values["protected_sha256"] == digest)
        require(all(re.fullmatch("[0-9]+", values[field]) for field in numbers))
        require(int(values["free_after"]) >= floor)
        return values

    plan = clean("dry-run")
    require(plan["cleanup_mode"] == "dry-run" and plan["cleanup_status"] == "ready")
    require(re.fullmatch("[a-f0-9]{64}", plan["plan_sha256"]))
    receipt = clean("apply", plan["plan_sha256"])
    require(receipt["cleanup_mode"] == "apply" and receipt["cleanup_status"] == "completed")
    for key in ("plan_sha256", "candidate_count", "candidate_bytes"):
        require(plan[key] == receipt[key])


def check_helper(helper, digest):
    require(os.geteuid() != 0 and helper.resolve(strict=True) == helper)
    for path in helper.parents:
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)
    info = helper.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == info.st_gid == 0 and info.st_nlink == 1)
    require(stat.S_IMODE(info.st_mode) == 0o755 and info.st_size < 1024 * 1024)
    require(hashlib.sha256(helper.read_bytes()).hexdigest() == digest)


def release_request(command, source):
    probe = RELEASE_CHECK.fullmatch(command)
    if probe:
        length = 0
        expected = f"READY release-v2 {probe[1]}"
        minimum = int(probe[2])
    else:
        upload = RELEASE_UPLOAD.fullmatch(command)
        require(upload)
        name, digest, size, minimum_bytes = upload.groups()
        length = int(size)
        expected = f"OK {name} {digest}"
        minimum = int(minimum_bytes)
    if minimum == CAPACITY_FLOOR:
        helper, helper_digest = CAPACITY_RELEASE_HELPER, CAPACITY_RELEASE_HELPER_SHA256
    else:
        require(minimum >= LEGACY_RELEASE_FLOOR)
        helper, helper_digest = RELEASE_HELPER, RELEASE_HELPER_SHA256
    check_helper(helper, helper_digest)
    # No shell, argv, path or environment chosen by the sender. The helper
    # independently parses the frame and checks the invoking uid and EOF.
    with subprocess.Popen(
        ["/usr/bin/sudo", "-n", "--", str(helper)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, cwd="/",
    ) as process:
        process.stdin.write(command.encode("ascii") + b"\n")
        remaining = length + 1
        while remaining and (block := source.read(min(remaining, 1024 * 1024))):
            process.stdin.write(block)
            remaining -= len(block)
        process.stdin.close()
        reply = process.stdout.read(512)
        require(remaining == 1 and reply == (expected + "\n").encode("ascii") and process.wait() == 0)
    return f"{expected} {helper_digest}" if probe else expected


def handle(command, source):
    if command.startswith(("check release-v2 ", "upload release-v2 ")):
        return release_request(command, source)
    if BASELINE.fullmatch(command):
        os.execl(LEGACY, LEGACY)
    if command == "check scheduled-v1":
        require(not source.read(1))
        return f"READY scheduled-v1 {CAPACITY_FLOOR}"
    transport = TRANSPORT.fullmatch(command)
    floor = FLOOR
    if transport:
        name, stamp, expected = transport.groups()
        action, size = "upload", None
    else:
        match = COMMAND.fullmatch(command)
        require(match)
        action, protocol, name, stamp, expected, length = match.groups()
        size = int(length)
        if protocol == "scheduled-v1":
            floor = CAPACITY_FLOOR
    datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
    folder = ROOT / "daily"
    require(folder.resolve(strict=True) == folder and folder.is_dir())
    require(folder.stat().st_uid == os.geteuid() and folder.stat().st_mode & 0o077 == 0)
    artifact = folder / name
    checksum = folder / (name + ".sha256")
    lock_path = ROOT / ".backup-retention.lock"
    require(not lock_path.is_symlink() and lock_path.is_file())
    with lock_path.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(os.path.samestat(os.fstat(lock.fileno()), lock_path.lstat()))
        if action == "upload":
            receive(artifact, checksum, expected, size, source, floor)
        else:
            require(not source.read(1))
            verify(artifact, checksum, expected, size)
            if floor == CAPACITY_FLOOR:
                require(shutil.disk_usage(folder).free >= floor)
    if action == "confirm":
        rotate(name, expected, floor)
    free = shutil.disk_usage(folder).free
    require(free >= floor)
    if transport:
        return f"OK {name} {expected}"
    return f"OK {action} {name} {expected} {size} {free}"


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(handle(os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin.buffer))
    except Exception:
        sys.exit("scheduled backup rejected")

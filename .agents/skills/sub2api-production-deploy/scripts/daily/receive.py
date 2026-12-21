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
RELEASE_ID = r"[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]{1,18}-[0-9a-f]{8}"
RELEASE_BUDGET = r" [1-9][0-9]{0,17} [1-9][0-9]{0,17}"
RELEASE_CHECK = re.compile(rf"check release-v2 ({RELEASE_ID})" + RELEASE_BUDGET)
RELEASE_UPLOAD = re.compile(
    rf"upload release-v2 {RELEASE_ID} (sub2api-[0-9]{{8}}T[0-9]{{6}}Z\.tar\.age) ([0-9a-f]{{64}}) ([1-9][0-9]{{0,17}})"
    + RELEASE_BUDGET
)
FLOOR = 5 * 1024**3
AGE_HEADER = b"age-encryption.org/v1\n"
TRANSPORT = re.compile(r"upload daily (sub2api-(\d{8}T\d{6}Z)\.tar\.age) ([0-9a-f]{64})", re.ASCII)
BASELINE = re.compile(r"upload baseline sub2api-\d{8}T\d{6}Z(?:-baseline)?\.tar\.age [0-9a-f]{64}", re.ASCII)
COMMAND = re.compile(
    r"(upload|confirm) scheduled (sub2api-(\d{8}T\d{6}Z)\.tar\.age) ([0-9a-f]{64}) ([1-9]\d{0,14})",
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


def receive(artifact, checksum, expected, size, source):
    folder = artifact.parent
    budget = shutil.disk_usage(folder).free - FLOOR - 8192
    require(budget > 0 and (size is None or budget >= size))
    require(not os.path.lexists(artifact))
    sidecar_bytes = f"{expected}  {artifact.name}\n".encode()
    with tempfile.TemporaryDirectory(dir=folder, prefix=".scheduled-") as temporary:
        pending = Path(temporary) / artifact.name
        sidecar = Path(temporary) / checksum.name
        with pending.open("xb") as output:
            # Release uploads carry a digest but no length. Bound these by
            # the available space and require EOF for both protocols.
            limit = budget if size is None else size
            while block := source.read(1024 * 1024):
                require(output.tell() + len(block) <= limit)
                output.write(block)
            if size is None:
                size = output.tell()
            output.flush()
            os.fsync(output.fileno())
        with sidecar.open("xb") as output:
            output.write(sidecar_bytes)
            output.flush()
            os.fsync(output.fileno())
        verify(pending, sidecar, expected, size)
        require(shutil.disk_usage(folder).free >= FLOOR)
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


def rotate(name, digest):
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C",
           "VERIFIED_DAILY_NAME": name, "VERIFIED_DAILY_SHA256": digest,
           "MINIMUM_KEEP_DAILY": "1"}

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
        require(int(values["free_after"]) >= FLOOR)
        return values

    plan = clean("dry-run")
    require(plan["cleanup_mode"] == "dry-run" and plan["cleanup_status"] == "ready")
    require(re.fullmatch("[a-f0-9]{64}", plan["plan_sha256"]))
    receipt = clean("apply", plan["plan_sha256"])
    require(receipt["cleanup_mode"] == "apply" and receipt["cleanup_status"] == "completed")
    for key in ("plan_sha256", "candidate_count", "candidate_bytes"):
        require(plan[key] == receipt[key])


def check_helper():
    require(os.geteuid() != 0 and RELEASE_HELPER.resolve(strict=True) == RELEASE_HELPER)
    for path in RELEASE_HELPER.parents:
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)
    info = RELEASE_HELPER.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == info.st_gid == 0 and info.st_nlink == 1)
    require(stat.S_IMODE(info.st_mode) == 0o755 and info.st_size < 1024 * 1024)
    require(hashlib.sha256(RELEASE_HELPER.read_bytes()).hexdigest() == RELEASE_HELPER_SHA256)


def release_request(command, source):
    probe = RELEASE_CHECK.fullmatch(command)
    if probe:
        length = 0
        expected = f"READY release-v2 {probe[1]}"
    else:
        upload = RELEASE_UPLOAD.fullmatch(command)
        require(upload)
        name, digest, size = upload.groups()
        length = int(size)
        expected = f"OK {name} {digest}"
    check_helper()
    # No shell, argv, path or environment chosen by the sender. The helper
    # independently parses the frame and checks the invoking uid and EOF.
    with subprocess.Popen(
        ["/usr/bin/sudo", "-n", "--", str(RELEASE_HELPER)],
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
    return f"{expected} {RELEASE_HELPER_SHA256}" if probe else expected


def handle(command, source):
    if command.startswith(("check release-v2 ", "upload release-v2 ")):
        return release_request(command, source)
    if BASELINE.fullmatch(command):
        os.execl(LEGACY, LEGACY)
    transport = TRANSPORT.fullmatch(command)
    if transport:
        name, stamp, expected = transport.groups()
        action, size = "upload", None
    else:
        match = COMMAND.fullmatch(command)
        require(match)
        action, name, stamp, expected, length = match.groups()
        size = int(length)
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
            receive(artifact, checksum, expected, size, source)
        else:
            require(not source.read(1))
            verify(artifact, checksum, expected, size)
    if action == "confirm":
        rotate(name, expected)
    free = shutil.disk_usage(folder).free
    require(free >= FLOOR)
    if transport:
        return f"OK {name} {expected}"
    return f"OK {action} {name} {expected} {size} {free}"


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(handle(os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin.buffer))
    except Exception:
        sys.exit("scheduled backup rejected")

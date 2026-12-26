#!/usr/bin/python3 -I
"""Install managed backup capacity assets from the signed release's Git bytes."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path


HELPER = Path("/usr/local/libexec/sub2api-release-transport-capacity-v1")
RECEIVER = Path("/usr/local/sbin/sub2api-backup-receiver")
SENDER = Path("/usr/local/sbin/sub2api-backup")
LEGACY_HELPER = Path("/usr/local/libexec/sub2api-release-transport-v2")
CLEANER = Path("/usr/local/libexec/sub2api-daily-retention")
DAILY = Path("/srv/sub2api-backups/daily")
SUDO_RULE = Path("/etc/sudoers.d/sub2api-backup-capacity-v1")
PRODUCTION_LOCK = Path("/run/lock/sub2api-production-release.lock")
GLOBAL_LOCK = Path("/run/lock/sub2api-backup-global.lock")
ACTIVE_CLAIM = Path("/opt/sub2api/releases/.active-release")
BACKUP_LOCKS = (
    (Path("/srv/sub2api-backups/.release-promotion.lock"), 0o640),
    (Path("/srv/sub2api-backups/.backup-retention.lock"), 0o644),
)

HELPER_SHA = "aec8e27d2f739f17dfb53011fb1c276f2eb1448da004bd01f31f848a4b164773"
RECEIVER_SHA = "be560426abd7be0982a4bf6a8a8a12b40c4689181bc266ef3d0dc41ddc80c9cf"
SENDER_SHA = "3b60a8e6aa7ec1dd74fba7930a05cd9e787f144c54471eace04df1ebc07bafe3"
LEGACY_HELPER_SHA = "8a32becd90172d17b8911d518986600d9e49ed8f46b92f832076d09f3754b07e"
LEGACY_RECEIVER_SHA = "6a632f47c14111662d9108faf8565a74033fed99db3bdbbfba25103a9d79b4eb"
LEGACY_SENDER_SHA = "991a6ec666a5faa4c3d7d890d2cebd4eb3bde111a30f1be38acafa03921442d2"
CLEANER_SHAS = frozenset({
    # The installed release and its current repository copy both accept the
    # exact MINIMUM_FREE_BYTES set by the forced receiver.
    "d78e2f2d63f61093df342180820b6c6bde6cad686c40ce1932ff68f30fd4f8ee",
    "7272c2817797298ec844066df42feda1227d5a3760721a12e45754fb0b3a4812",
})
ASSETS = {
    "backup-helper": ("daily/release_transport.py", HELPER, HELPER_SHA, None),
    "backup-receiver": ("daily/receive.py", RECEIVER, RECEIVER_SHA, LEGACY_RECEIVER_SHA),
    "production": ("daily/backup.sh", SENDER, SENDER_SHA, LEGACY_SENDER_SHA),
}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verified_source(path: Path, expected: str) -> bytes:
    info = path.lstat()
    require(path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1 and 0 < info.st_size < 1024 ** 2, "unsafe installation source")
    data = path.read_bytes()
    require(len(data) == info.st_size and sha(data) == expected, "installation source digest differs")
    return data


def trusted_directory(path: Path) -> None:
    for directory in [path, *path.parents]:
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                "installation directory is unsafe")


def trusted_file(path: Path) -> os.stat_result:
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == info.st_gid == 0
            and not info.st_mode & 0o022 and 0 < info.st_size < 1024 ** 2, "managed file is unsafe")
    return info


def verify_installed(path: Path, expected: frozenset[str], mode: int = 0o755) -> bytes:
    trusted_directory(path.parent)
    info = trusted_file(path)
    data = path.read_bytes()
    require(stat.S_IMODE(info.st_mode) == mode and sha(data) in expected, "installed backup asset differs")
    return data


def publish(target: Path, data: bytes, mode: int) -> None:
    trusted_directory(target.parent)
    expected = frozenset({sha(data)})
    if os.path.lexists(target):
        require(stat.S_IMODE(trusted_file(target).st_mode) == mode, "managed target mode differs")
        if sha(target.read_bytes()) in expected:
            return
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", delete=False) as output:
        temporary = Path(output.name)
        try:
            os.fchown(output.fileno(), 0, 0)
            os.fchmod(output.fileno(), mode)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            verify_installed(temporary, expected, mode)
            os.replace(temporary, target)
            directory = os.open(target.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            verify_installed(target, expected, mode)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def existing_lock(path: Path, mode: int):
    import fcntl

    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as lock:
        expected = os.fstat(lock.fileno())
        require(stat.S_ISREG(expected.st_mode) and expected.st_uid == expected.st_gid == 0 and expected.st_nlink == 1
                and stat.S_IMODE(expected.st_mode) == mode,
                "backup lock is unsafe")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = path.lstat()
        require(path.resolve(strict=True) == path and os.path.samestat(expected, current)
                and current.st_uid == current.st_gid == 0 and current.st_nlink == 1
                and stat.S_IMODE(current.st_mode) == mode, "backup lock identity changed")
        yield


def verify_sudo_rule(user: str) -> None:
    require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user) is not None, "upload user is unsafe")
    expected = f'{user} ALL=(root) NOPASSWD: {HELPER} ""\n'.encode("ascii")
    verify_installed(SUDO_RULE, frozenset({sha(expected)}), 0o440)
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   env={"PATH": "/usr/sbin:/usr/bin:/bin", "LC_ALL": "C"}, timeout=10)
    subprocess.run(["/usr/sbin/visudo", "-c", "-q"], check=True, **options)
    for helper in (LEGACY_HELPER, HELPER):
        check = ["/usr/bin/sudo", "-n", "-l", "-U", user, "--", str(helper)]
        subprocess.run(check, check=True, **options)
        require(subprocess.run([*check, "--promote"], **options).returncode == 1,
                "upload user can pass arguments to the release helper")


def verify_upload_authorization() -> None:
    import pwd

    info = DAILY.lstat()
    require(DAILY.resolve(strict=True) == DAILY and stat.S_ISDIR(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid != 0, "daily upload owner is invalid")
    verify_sudo_rule(pwd.getpwuid(info.st_uid).pw_name)


def activate(target: Path, data: bytes, expected: str, prior: str | None, rollback: bool) -> str:
    if prior is None:
        require(not rollback, "the versioned helper can coexist with both receivers")
        if os.path.lexists(target):
            verify_installed(target, frozenset({expected}))
        else:
            publish(target, data, 0o755)
        return expected
    previous = target.with_name(f".{target.name}.before-capacity-v1")
    receipt = target.with_name(f".{target.name}.capacity-v1.receipt")
    current = verify_installed(target, frozenset({expected, prior}))
    if rollback:
        data = verify_installed(previous, frozenset({prior}))
    elif sha(current) == prior and not os.path.lexists(previous):
        publish(previous, current, 0o755)
    verify_installed(previous, frozenset({prior}))
    installed = f"status=installed\nprevious_sha256={prior}\nactive_sha256={expected}\nuid=0\ngid=0\nmode=0755\n"
    restored = f"status=rolled_back\nprevious_sha256={prior}\nactive_sha256={prior}\nuid=0\ngid=0\nmode=0755\n"
    receipts = frozenset({sha(installed.encode("ascii")), sha(restored.encode("ascii"))})
    if os.path.lexists(receipt):
        verify_installed(receipt, receipts, 0o600)
    publish(target, data, 0o755)
    publish(receipt, (restored if rollback else installed).encode("ascii"), 0o600)
    return prior if rollback else expected


def install(role: str, scripts: Path, *, rollback: bool = False) -> str:
    require(sys.platform == "linux" and os.getuid() == os.geteuid() == os.getegid() == 0,
            "installation requires a Linux root session")
    relative, target, expected, prior = ASSETS[role]
    data = verified_source(scripts.absolute() / relative, expected)
    with ExitStack() as locks:
        if role == "production":
            locks.enter_context(existing_lock(PRODUCTION_LOCK, 0o600))
            locks.enter_context(existing_lock(GLOBAL_LOCK, 0o644))
            require(not os.path.lexists(ACTIVE_CLAIM), "production release claim exists")
        else:
            for path, mode in BACKUP_LOCKS:
                locks.enter_context(existing_lock(path, mode))
        if role == "backup-receiver":
            verify_installed(LEGACY_HELPER, frozenset({LEGACY_HELPER_SHA}))
            verify_installed(CLEANER, CLEANER_SHAS)
            if not rollback:
                verify_installed(HELPER, frozenset({HELPER_SHA}))
                verify_upload_authorization()
        return activate(target, data, expected, prior, rollback)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=ASSETS)
    parser.add_argument("scripts", type=Path)
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    try:
        digest = install(args.role, args.scripts, rollback=args.rollback)
    except (OSError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"backup capacity installation rejected ({type(error).__name__})\n")
    print(f"backup_capacity_asset={args.role}\nbackup_capacity_sha256={digest}")


if __name__ == "__main__":
    main()

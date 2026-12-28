#!/usr/bin/env python3
"""Inventory and remove Full DR staging files under the caller's production locks."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat


RELEASES = Path("/opt/sub2api/releases")
PROC = Path("/proc")
CAPTURE_ROOT = r"(?:full-dr-capture|fullcapture[0-9]+)\.[A-Za-z0-9]{8}"
CAPTURE_ARCHIVE = r"sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age"
EXPORT_DIR = "source-transfer-current"
EXPORT_FILES = ("app.tar", "postgres.tar", "redis.tar")
CAPTURE_PATH = re.compile(rf"{CAPTURE_ROOT}/(?:{CAPTURE_ARCHIVE}|{EXPORT_DIR}/(?:app|postgres|redis)\.tar)")
MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")
INPUT_FIELDS = {"path", "sha256", "bytes"}
IDENTITY_FIELDS = {"device", "inode", "mtime_ns", "ctime_ns"}


class CaptureError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise CaptureError(reason)


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate_capture_field")
    return result


def read_rows(path, mode):
    fields = INPUT_FIELDS | IDENTITY_FIELDS if mode == "apply" else INPUT_FIELDS
    rows = {}
    prefix = RELEASES.as_posix() + "/"
    with path.open("rb") as stream:
        while raw := stream.readline(1025):
            require(len(raw) <= 1024, "capture_record_too_large")
            row = json.loads(raw, object_pairs_hook=unique_fields)
            require(isinstance(row, dict) and row.keys() == fields, "invalid_capture_fields")
            name = row["path"]
            require(isinstance(name, str) and name.startswith(prefix)
                    and CAPTURE_PATH.fullmatch(name[len(prefix):]), "unsafe_capture_path")
            require(name not in rows, "duplicate_capture_path")
            checksum = row["sha256"]
            require(isinstance(checksum, str) and re.fullmatch(r"[0-9a-f]{64}", checksum),
                    "invalid_capture_hash")
            require(type(row["bytes"]) is int and row["bytes"] > 0, "invalid_capture_size")
            if mode == "apply":
                require(all(type(row[field]) is int and row[field] >= 0 for field in IDENTITY_FIELDS)
                        and row["inode"] > 0, "invalid_capture_identity")
            rows[name] = row
    return [rows[name] for name in sorted(rows)]


def mount_records(proc):
    for line in (proc / "mountinfo").read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        fields = line.split()
        require(len(fields) >= 10, "invalid_mount_record")
        device = os.makedev(*(int(value) for value in fields[2].split(":")))
        root, target = (MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), field)
                        for field in fields[3:5])
        yield device, Path(root), Path(target)


def process_exited(proc):
    try:
        fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return True
    # PF_KTHREAD and exited user tasks lack a userspace namespace.
    return fields[0] in {"Z", "X", "x"} or bool(int(fields[6]) & 0x00200000)


def verify_references(roots, files):
    current_mounts = list(mount_records(PROC / "self"))
    source_roots = set()
    for root in roots:
        matches = [(device, source, target) for device, source, target in current_mounts
                   if root.is_relative_to(target)]
        require(bool(matches), "capture_mount_unknown")
        device, source, target = max(matches, key=lambda match: len(match[2].parts))
        source_roots.add((device, source / root.relative_to(target)))

    namespaces = set()
    for proc in PROC.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            namespace = os.readlink(proc / "ns" / "mnt")
            if namespace not in namespaces:
                for device, source, target in mount_records(proc):
                    require(not any(target.is_relative_to(root) for root in roots)
                            and not any(device == root_device and source.is_relative_to(root_path)
                                        for root_device, root_path in source_roots),
                            "capture_mount_in_use")
                namespaces.add(namespace)

            for descriptor in (proc / "fd").iterdir():
                try:
                    info = descriptor.stat()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                require((info.st_dev, info.st_ino) not in files, "capture_file_open")

            with (proc / "maps").open("rb") as maps:
                for line in maps:
                    fields = line.split(None, 5)
                    require(len(fields) >= 5, "invalid_process_mapping")
                    inode = int(fields[4])
                    if inode:
                        device = os.makedev(*(int(value, 16) for value in fields[3].split(b":")))
                        require((device, inode) not in files, "capture_file_mapped")
        except (FileNotFoundError, ProcessLookupError):
            require(process_exited(proc), "process_scan_incomplete")
    require(bool(namespaces), "empty_mount_scan")


def open_directory(path, parent, stack):
    name = path if parent is None else path.name
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, descriptor)
    info = os.fstat(descriptor)
    require(info.st_uid == info.st_gid == 0, "unsafe_capture_directory")
    if parent is not None:
        require(stat.S_IMODE(info.st_mode) == 0o700, "unsafe_capture_directory")
    return descriptor


def file_metadata(info):
    require(stat.S_ISREG(info.st_mode) and info.st_uid == info.st_gid == 0 and info.st_nlink == 1,
            "unsafe_capture_file")
    return {
        "device": info.st_dev,
        "inode": info.st_ino,
        "bytes": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
    }


def open_capture_directory(path, parent, stack):
    try:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        return None
    return open_directory(path, parent, stack)


def scan_capture_files():
    candidates = {}
    inventory = {"count": 0, "bytes": 0}

    def observe(path, parent, disposable):
        try:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode):
            return
        inventory["count"] += 1
        inventory["bytes"] += info.st_size
        if disposable and info.st_uid == info.st_gid == 0 and info.st_nlink == 1 and info.st_size > 0:
            candidates[path.as_posix()] = {"path": path.as_posix(), **file_metadata(info)}

    with ExitStack() as stack:
        require(RELEASES.resolve(strict=True) == RELEASES, "unsafe_release_directory")
        release_fd = open_directory(RELEASES, None, stack)
        for name in os.listdir(release_fd):
            if not re.fullmatch(CAPTURE_ROOT, name):
                continue
            root = RELEASES / name
            with ExitStack() as capture_stack:
                root_fd = open_capture_directory(root, release_fd, capture_stack)
                if root_fd is None:
                    continue
                for entry in os.listdir(root_fd):
                    if re.fullmatch(CAPTURE_ARCHIVE, entry):
                        # A capture can be the sole copy of a point-in-time database snapshot.
                        observe(root / entry, root_fd, disposable=False)
                export = root / EXPORT_DIR
                export_fd = open_capture_directory(export, root_fd, capture_stack)
                if export_fd is not None:
                    for entry in EXPORT_FILES:
                        observe(export / entry, export_fd, disposable=True)
    return candidates, inventory


def verify_file(parent, filename, row):
    before = file_metadata(os.stat(filename, dir_fd=parent, follow_symlinks=False))
    require(all(row[key] == value for key, value in before.items() if key in row),
            "capture_identity_changed")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(filename, flags, dir_fd=parent), "rb") as stream:
        require(before == file_metadata(os.fstat(stream.fileno())), "capture_identity_changed")
        checksum = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
        require(before == file_metadata(os.fstat(stream.fileno())), "capture_identity_changed")
        digest = checksum.hexdigest()
        require("sha256" not in row or digest == row["sha256"], "capture_hash_changed")
    return {**before, "sha256": digest}


def same_directory(path, descriptor):
    current = path.stat(follow_symlinks=False)
    opened = os.fstat(descriptor)
    return (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)


def execute(rows, mode):
    if not rows:
        return []
    with ExitStack() as stack:
        require(RELEASES.resolve(strict=True) == RELEASES, "unsafe_release_directory")
        directories = {RELEASES: open_directory(RELEASES, None, stack)}
        roots = set()
        verified = []
        for row in rows:
            path = Path(row["path"])
            capture_root = RELEASES / path.relative_to(RELEASES).parts[0]
            try:
                for directory in (capture_root, path.parent):
                    if directory not in directories:
                        directories[directory] = open_directory(directory, directories[directory.parent], stack)
                observed = verify_file(directories[path.parent], path.name, row)
            except FileNotFoundError:
                if mode == "plan":
                    continue
                raise
            roots.add(capture_root)
            verified.append({**row, **observed})

        if not verified:
            return []
        verify_references(roots, {(row["device"], row["inode"]) for row in verified})
        require(all(same_directory(path, fd) for path, fd in directories.items()),
                "capture_directory_changed")

        def verify_current(row):
            path = Path(row["path"])
            parent = directories[path.parent]
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(all(row[key] == value for key, value in file_metadata(info).items()),
                    "capture_identity_changed")
            return path, parent

        for row in verified:
            verify_current(row)
        if mode == "apply":
            for row in verified:
                path, parent = verify_current(row)
                require(same_directory(path.parent, parent), "capture_directory_changed")
                os.unlink(path.name, dir_fd=parent)
                os.fsync(parent)
            require(all(not os.path.lexists(row["path"]) for row in verified), "capture_file_still_present")
        return verified


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "apply"))
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--details", type=Path)
    args = parser.parse_args()
    if args.mode != "plan" and (args.inventory is not None or args.details is not None):
        parser.error("inventory and details require plan")
    try:
        rows = read_rows(args.manifest, args.mode)
        if args.mode == "plan":
            explicit_paths = {row["path"] for row in rows}
            candidates, inventory = scan_capture_files()
            candidates.update((row["path"], row) for row in rows)
            rows = [candidates[name] for name in sorted(candidates)]
        verified = execute(rows, args.mode)
        if args.inventory is not None:
            args.inventory.write_text(json.dumps(inventory), encoding="ascii")
        if args.details is not None:
            with args.details.open("w", encoding="ascii") as stream:
                for row in verified:
                    path = row["path"]
                    name = Path(path).name
                    detail = {
                        "source": "explicit" if path in explicit_paths else "discovered",
                        "kind": "encrypted" if name.endswith(".age") else Path(name).stem,
                        "path_sha256": hashlib.sha256(path.encode("utf-8")).hexdigest(),
                        "sha256": row["sha256"],
                        "bytes": row["bytes"],
                    }
                    print(json.dumps(detail, sort_keys=True, separators=(",", ":")), file=stream)
    except CaptureError as error:
        parser.exit(1, f"{error}\n")
    except (json.JSONDecodeError, UnicodeError):
        parser.exit(1, "invalid_capture_manifest\n")
    except (ValueError, IndexError):
        parser.exit(1, "capture_verification_failed\n")
    except OSError as error:
        parser.exit(1, f"capture_io_failed errno={error.errno}\n")
    if args.mode == "plan":
        for row in verified:
            print(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    else:
        print(len(verified), sum(row["bytes"] for row in verified))


if __name__ == "__main__":
    main()

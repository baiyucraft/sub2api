#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

if [[ ${1-} == retire-readback-parts ]]; then
  shift
  exec python3 -I -S -B - "$@" <<'RETIRE_READBACK_PARTS'
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from pathlib import Path


BACKUP_ROOT = Path("/srv/sub2api-backups")
CHUNKS = ".readback"
PART_BYTES = 64 * 1024**2
MAX_ARTIFACT_BYTES = 8 * 1024**3
READ_BYTES = 4 * 1024**2
DIRECTORY = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOATIME
BUNDLE_CONTENTS = ("artifact.tar.age", "artifact.tar.age.sha256", "manifest")


class Rejected(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def identity(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid, st.st_nlink,
            st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_blocks)


def exact_entries(fd, expected):
    require(set(os.listdir(fd)) == set(expected), "unexpected directory entries")


def open_member(stack, parent, name, *, mode, device, directory=False, owner=(0, 0)):
    fd = os.open(name, DIRECTORY if directory else FILE, dir_fd=parent)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(kind(info.st_mode) and (info.st_uid, info.st_gid) == owner
            and stat.S_IMODE(info.st_mode) == mode and (device is None or info.st_dev == device)
            and (directory or info.st_nlink == 1), "unsafe member")
    require(identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) == identity(info),
            "member changed during open")
    return fd, identity(info)


def verify_member(parent, name, expected):
    require(identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) == expected,
            "member identity changed")


def small_file(fd, size_limit):
    require(0 < os.fstat(fd).st_size <= size_limit, "metadata size out of range")
    with os.fdopen(os.dup(fd), "rb") as stream:
        data = stream.read(size_limit + 1)
    require(0 < len(data) <= size_limit, "metadata changed during read")
    return data


def unmounted(path):
    with open("/proc/self/mountinfo", "rb") as stream:
        for row in stream:
            target = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), row.split()[4])
            require(target != path and not target.startswith(path + b"/"), "mount under restore proof")


def no_users(path, members):
    """Review visible process mentions, directory users, open files and file mappings."""
    def is_under(target):
        target = target.removesuffix(b" (deleted)")
        return target == path or target.startswith(path + b"/")

    def check_fd(entry):
        try:
            target = os.readlink(os.fsencode(entry))
            st = os.stat(entry)
        except FileNotFoundError:
            return
        require(not is_under(target) and (st.st_dev, st.st_ino) not in members, "restore proof in use")

    for process in Path("/proc").iterdir():
        if not process.name.isascii() or not process.name.isdecimal() or process.name == str(os.getpid()):
            continue
        try:
            require(path not in (process / "cmdline").read_bytes(), "restore proof command active")
            for name in ("cwd", "root", "exe"):
                check_fd(process / name)
            for entry in (process / "fd").iterdir():
                check_fd(entry)
            with (process / "maps").open("rb") as mappings:
                for row in mappings:
                    columns = row.split(None, 5)
                    major, minor = (int(part, 16) for part in columns[3].split(b":"))
                    address = (os.makedev(major, minor), int(columns[4]))
                    require(address not in members
                            and (len(columns) < 6 or not is_under(columns[5].rstrip(b"\n"))),
                            "restore proof mapped by process")
        except FileNotFoundError:
            # A process may exit between enumeration and inspection.
            if process.exists():
                raise


def verify_bytes(artifact, parts, expected, byte_length):
    digest = hashlib.sha256()
    with os.fdopen(os.dup(artifact), "rb") as combined:
        for fd, row in parts:
            remaining = row[6]
            with os.fdopen(os.dup(fd), "rb") as part:
                while remaining:
                    chunk = part.read(min(remaining, READ_BYTES))
                    require(chunk and combined.read(len(chunk)) == chunk, "readback content differs")
                    digest.update(chunk)
                    remaining -= len(chunk)
                require(part.read(1) == b"", "readback length changed")
        require(combined.read(1) == b"" and combined.tell() == byte_length
                and digest.hexdigest() == expected, "full artifact digest differs")


def free_bytes(fd):
    space = os.fstatvfs(fd)
    return space.f_bavail * space.f_frsize


def retire(args):
    require(len(args) == 8, "expected eight retirement arguments")
    mode, given_plan, proof, binding, bundle_sha, artifact_sha, length, directory_sha = args
    require(mode in {"dry-run", "apply"}, "invalid retirement mode")
    require((mode == "dry-run" and given_plan == "-")
            or (mode == "apply" and re.fullmatch(r"[a-f0-9]{64}", given_plan)), "invalid plan")
    require(re.fullmatch(r"restore-proof\.[A-Za-z0-9]{8}", proof), "invalid restore proof name")
    require(all(re.fullmatch(r"[a-f0-9]{64}", h)
                for h in (binding, bundle_sha, artifact_sha, directory_sha)), "invalid digest")
    require(directory_sha == sha(CHUNKS.encode("ascii")), "readback directory digest differs")
    require(re.fullmatch(r"[1-9][0-9]{0,9}", length), "invalid artifact size")
    size = int(length)
    require(PART_BYTES < size <= MAX_ARTIFACT_BYTES, "unexpected artifact size")
    part_count = (size + PART_BYTES - 1) // PART_BYTES
    require(os.geteuid() == 0 and BACKUP_ROOT.resolve(strict=True) == BACKUP_ROOT, "unsafe backup root")
    path = os.fsencode(BACKUP_ROOT / proof)

    with ExitStack() as lock_stack, ExitStack() as proof_stack:
        parent_path = BACKUP_ROOT.parent
        parent = os.open(parent_path, DIRECTORY)
        lock_stack.callback(os.close, parent)
        parent_stat = os.fstat(parent)
        parent_id = identity(parent_stat)[:5]
        require((parent_stat.st_uid, parent_stat.st_gid) == (0, 0) and not parent_stat.st_mode & 0o022
                and identity(parent_path.lstat())[:5] == parent_id, "unsafe backup root parent")
        backup = os.open(BACKUP_ROOT.name, DIRECTORY, dir_fd=parent)
        lock_stack.callback(os.close, backup)
        root = os.fstat(backup)
        backup_id = identity(root)[:5]
        require(not root.st_mode & 0o022 and identity(BACKUP_ROOT.lstat())[:5] == backup_id,
                "unsafe backup root")
        device = root.st_dev
        upload_user = ""
        daily_id = None
        if (root.st_uid, root.st_gid) != (0, 0):
            import pwd

            upload_user = os.environ.get("SUB2API_READBACK_UPLOAD_USER", "")
            require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,31}", upload_user), "upload account required")
            try:
                upload_account = pwd.getpwnam(upload_user)
            except KeyError as error:
                raise Rejected("upload account unavailable") from error
            owner = (upload_account.pw_uid, upload_account.pw_gid)
            require(owner[0] != 0 and (root.st_uid, root.st_gid) == owner,
                    "backup root and upload account differ")
            _, daily = open_member(lock_stack, backup, "daily", mode=0o700, device=None,
                                   directory=True, owner=owner)
            daily_id = daily[:5]
        locks = {}
        for name, perm in ((".release-promotion.lock", 0o640), (".backup-retention.lock", 0o644)):
            fd, locks[name] = open_member(lock_stack, backup, name, mode=perm, device=device)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def member(parent, name, *, directory=False):
            return open_member(proof_stack, parent, name, mode=0o700 if directory else 0o600,
                               device=device, directory=directory)

        root_fd, root_id = member(backup, proof, directory=True)
        marker_fd, marker_id = member(root_fd, ".transfer-binding")
        require(small_file(marker_fd, 65) == (binding + "\n").encode("ascii"), "transfer binding differs")
        bundle_fd, bundle_id = member(root_fd, "bundle", directory=True)
        chunks_fd, chunks_id = member(root_fd, CHUNKS, directory=True)
        bundle = {n: member(bundle_fd, n) for n in (*BUNDLE_CONTENTS, "bundle.sha256")}
        artifact_fd, artifact_id = bundle["artifact.tar.age"]
        require(artifact_id[6] == size, "original size differs")
        sidecar = small_file(bundle["artifact.tar.age.sha256"][0], 128)
        require(sidecar == (artifact_sha + "  artifact.tar.age\n").encode("ascii"), "artifact sidecar differs")
        manifest = small_file(bundle["manifest"][0], 512)
        require(re.fullmatch(
            rb"release_id=[1-9][0-9]*-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}\n"
            rb"transport_artifact=sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age\n"
            rb"sha256=" + artifact_sha.encode("ascii") + rb"\n", manifest
        ), "unsupported bundle manifest")
        checksum = small_file(bundle["bundle.sha256"][0], 512)
        canonical = "".join(f"{digest}  {name}\n" for name, digest in zip(
            BUNDLE_CONTENTS, (artifact_sha, sha(sidecar), sha(manifest))
        )).encode("ascii")
        require(checksum == canonical and sha(checksum) == bundle_sha, "bundle checksum differs")

        names = tuple(f"part-{i:04d}" for i in range(part_count))
        parts = {name: member(chunks_fd, name) for name in names}
        for i, (_, row) in enumerate(parts.values()):
            require(row[6] == min(PART_BYTES, size - i * PART_BYTES), "readback part size differs")
        root_children = (".transfer-binding", "bundle", CHUNKS)
        members = {row[:2] for row in (root_id, marker_id, bundle_id, chunks_id,
                   *(row for _, row in bundle.values()), *(row for _, row in parts.values()))}

        def verify_anchors():
            require(identity(parent_path.lstat())[:5] == parent_id, "backup root parent changed")
            require(identity(os.stat(BACKUP_ROOT.name, dir_fd=parent, follow_symlinks=False))[:5] == backup_id,
                    "backup root changed")
            if daily_id is not None:
                require(identity(os.stat("daily", dir_fd=backup, follow_symlinks=False))[:5] == daily_id,
                        "daily directory changed")
            for name, row in locks.items():
                verify_member(backup, name, row)
            verify_member(backup, proof, root_id)

        def verify_layout():
            verify_anchors()
            verify_member(root_fd, ".transfer-binding", marker_id)
            verify_member(root_fd, "bundle", bundle_id)
            verify_member(root_fd, CHUNKS, chunks_id)
            exact_entries(root_fd, root_children)
            exact_entries(bundle_fd, bundle)
            exact_entries(chunks_fd, names)
            for n, (_, row) in bundle.items():
                verify_member(bundle_fd, n, row)
            for n, (_, row) in parts.items():
                verify_member(chunks_fd, n, row)
            unmounted(path)

        verify_layout()
        no_users(path, members)
        plan = sha(json.dumps({
            "schema": 1, "operation": "retire-readback-parts", "proof": proof,
            "binding": binding, "bundle_sha": bundle_sha, "artifact_sha": artifact_sha,
            "size": size, "directory_sha": directory_sha, "backup_parent": parent_id, "backup": backup_id,
            "upload_user": upload_user, "daily": daily_id,
            "locks": locks, "root": root_id, "marker": marker_id, "bundle_dir": bundle_id,
            "parts_dir": chunks_id, "bundle": {k: row for k, (_, row) in bundle.items()},
            "parts": {k: row for k, (_, row) in parts.items()},
        }, sort_keys=True, separators=(",", ":")).encode("ascii"))
        if mode == "apply":
            require(given_plan == plan, "plan drift")
        verify_bytes(artifact_fd, parts.values(), artifact_sha, size)
        verify_layout()
        no_users(path, members)
        before = free_bytes(backup)
        allocated = sum(row[9] * 512 for _, row in parts.values())
        removed = 0
        if mode == "apply":
            # Keep the open directory and pinned names throughout. A failure after
            # some unlinks is visible and leaves the original bundle intact.
            for name, (_, row) in parts.items():
                verify_anchors()
                require(identity(os.stat(CHUNKS, dir_fd=root_fd, follow_symlinks=False))[:5] == chunks_id[:5],
                        "readback directory changed")
                verify_member(chunks_fd, name, row)
                os.unlink(name, dir_fd=chunks_fd)
                removed += 1
            exact_entries(chunks_fd, ())
            os.fsync(chunks_fd)
            verify_anchors()
            current = identity(os.stat(CHUNKS, dir_fd=root_fd, follow_symlinks=False))
            require(current[:5] == chunks_id[:5], "readback directory changed")
            os.rmdir(CHUNKS, dir_fd=root_fd)
            os.fsync(root_fd)
            exact_entries(root_fd, root_children[:2])
            verify_member(root_fd, ".transfer-binding", marker_id)
            verify_member(root_fd, "bundle", bundle_id)
            exact_entries(bundle_fd, bundle)
            for n, (_, row) in bundle.items():
                verify_member(bundle_fd, n, row)
        # Unlinked blocks may remain charged while their descriptors are open.
        # Close them before measuring and keep both locks through the measurement.
        proof_stack.close()
        after = free_bytes(backup) if removed else before
        return {"cleanup_mode": mode, "cleanup_status": "completed" if removed else "ready",
                "plan_sha256": plan, "candidate_count": len(parts), "candidate_bytes": size,
                "allocated_bytes": allocated, "free_before": before, "free_after": after,
                "removed_count": removed, "artifact_sha256": artifact_sha, "artifact_bytes": size,
                "bundle_sha256": bundle_sha, "binding_sha256": binding, "chunks_dir_sha256": directory_sha}


try:
    result = retire(sys.argv[1:])
    for key, value in result.items():
        print(f"{key}={value}")
except Rejected as error:
    print(f"readback retirement refused: {error}", file=sys.stderr)
    sys.exit(1)
except OSError as error:
    print(f"readback retirement failed: {errno.errorcode.get(error.errno, 'I/O')}", file=sys.stderr)
    sys.exit(1)
RETIRE_READBACK_PARTS
fi

mode=${1:-dry-run}
plan_sha256=${2:-}
backup_root=${BACKUP_ROOT:-/srv/sub2api-backups}
minimum_free_bytes=${MINIMUM_FREE_BYTES:-5368709120}
retention_days=${RETENTION_DAYS:-15}
minimum_keep_daily=${MINIMUM_KEEP_DAILY:-2}
verified_daily_name=${VERIFIED_DAILY_NAME-}
verified_daily_sha256=${VERIFIED_DAILY_SHA256-}
verified_mode=false

if [[ ${VERIFIED_DAILY_NAME+x} || ${VERIFIED_DAILY_SHA256+x} ]]; then
  [[ -n ${VERIFIED_DAILY_NAME-} && -n ${VERIFIED_DAILY_SHA256-} ]]
  [[ $verified_daily_name =~ ^sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age$ ]]
  [[ $verified_daily_sha256 =~ ^[0-9a-f]{64}$ ]]
  verified_mode=true
fi

[[ $mode == dry-run || $mode == apply ]]
[[ $backup_root == /srv/sub2api-backups ]]
[[ $retention_days =~ ^[0-9]+$ && $retention_days -ge 1 ]]
[[ $minimum_keep_daily =~ ^[0-9]+$ && $minimum_keep_daily -ge 1 ]]
[[ $minimum_free_bytes =~ ^[0-9]+$ ]]
[[ -d $backup_root && ! -L $backup_root ]]
{
  required_query_1=$(realpath -e -- "$backup_root")
  [[ ${required_query_1} == "$backup_root" ]]
}
daily="$backup_root/daily"
[[ -d $daily && ! -L $daily ]]
{
  required_query_daily=$(realpath -e -- "$daily")
  [[ ${required_query_daily} == "$daily" ]]
}
daily_owner=$(stat -c '%U:%G' "$daily")
[[ $daily_owner =~ ^[A-Za-z_][A-Za-z0-9_-]*:[A-Za-z_][A-Za-z0-9_-]*$ ]]
promotion_lock="$backup_root/.release-promotion.lock"
{
  required_query_2=$(stat -c '%h' "$promotion_lock")
  [[ -f $promotion_lock && ! -L $promotion_lock && ${required_query_2} == 1 ]]
}

if [[ $verified_mode == true ]]; then
  # A release promotion may still be copying a transport from daily/.
  # Take the locks in the same order as backup-host-space-clean.sh.
  promotion_identity=$(stat -c '%u:%g:%a:%h:%d:%i' -- "$promotion_lock")
  [[ $promotion_identity == 0:0:640:1:* ]]
  exec 8< "$promotion_lock"
  flock -xn 8
  [[ $(stat -Lc '%u:%g:%a:%h:%d:%i' -- /proc/self/fd/8) == "$promotion_identity" ]]
  retention_lock="$backup_root/.backup-retention.lock"
  [[ -f $retention_lock && ! -L $retention_lock ]]
  lock_identity=$(stat -c '%u:%g:%a:%h:%d:%i' -- "$retention_lock")
  [[ $lock_identity == 0:0:644:1:* ]]
  exec 9< "$retention_lock"
  flock -xn 9
  [[ $(stat -Lc '%u:%g:%a:%h:%d:%i' -- /proc/self/fd/9) == "$lock_identity" ]]
  daily_identity=$(stat -c '%d:%i:%u:%g' -- "$daily")
  inventory=( "$daily"/*.tar.age )
fi

file_identity() {
  stat -c '%d:%i:%u:%g:%a:%h:%s:%y:%z' -- "$1"
}

now_epoch=$(date -u +%s)
cutoff_epoch=$((now_epoch - retention_days * 86400))
[[ $now_epoch =~ ^[0-9]+$ && $cutoff_epoch =~ ^[0-9]+$ ]]

work=$(mktemp -d /tmp/sub2api-backup-retention.XXXXXX)
cleanup() { rm -rf -- "$work"; }
trap cleanup EXIT
entries="$work/entries"
plan="$work/plan"
: > "$entries"
: > "$plan"

for artifact in "$daily"/*.tar.age; do
  [[ -e $artifact || $verified_mode == true && -L $artifact ]] || continue
  {
    required_query_3=$(stat -c '%h' "$artifact")
    [[ -f $artifact && ! -L $artifact && ${required_query_3} == 1 ]]
  }
  checksum="$artifact.sha256"
  {
    required_query_4=$(stat -c '%h' "$checksum")
    [[ -f $checksum && ! -L $checksum && ${required_query_4} == 1 ]]
  }
  {
    required_query_5=$(stat -c '%U:%G' "$artifact")
    [[ ${required_query_5} == "$daily_owner" ]]
  }
  {
    required_query_6=$(stat -c '%U:%G' "$checksum")
    [[ ${required_query_6} == "$daily_owner" ]]
  }
  name=${artifact##*/}
  [[ $name =~ ^sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age$ ]]
  stamp=${name#sub2api-}
  stamp=${stamp%.tar.age}
  date_input="${stamp:0:8} ${stamp:9:2}:${stamp:11:2}:${stamp:13:2}"
  artifact_epoch=$(date -u -d "$date_input" +%s)
  [[ $artifact_epoch =~ ^[0-9]+$ ]]
  if [[ $verified_mode == true ]]; then
    [[ $(date -u -d "@$artifact_epoch" +%Y%m%dT%H%M%SZ) == "$stamp" ]]
    artifact_identity=$(file_identity "$artifact")
    checksum_identity=$(file_identity "$checksum")
  fi
  expected=$(sha256sum "$artifact" | awk '{print $1}')
  {
    required_query_7=$(cat "$checksum")
    required_query_8=$(cat "$checksum")
    [[ ${required_query_7} == "$expected  $name" || ${required_query_8} == "$expected *$name" ]]
  }
  {
    required_query_9=$(stat -c '%Y' "$artifact")
    required_query_10=$(stat -c '%s' "$artifact")
    printf '%s\t%s\t%s\t%s\t%s\n' \
    "$artifact_epoch" "$required_query_9" "$name" "$required_query_10" "$expected"
  } >> "$entries"
  if [[ $verified_mode == true ]]; then
    checksum_size=$(stat -c '%s' "$checksum")
    checksum_digest=$(sha256sum "$checksum" | awk '{print $1}')
    kind=candidate
    if [[ $name == "$verified_daily_name" ]]; then
      [[ $expected == "$verified_daily_sha256" && $required_query_10 =~ ^[1-9][0-9]*$ ]]
      kind=protect
    fi
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "$artifact_epoch" "$kind" "$artifact" "$required_query_10" "$expected" "$artifact_identity" \
      "$checksum_size" "$checksum_digest" "$checksum_identity" >> "$plan"
  fi
done

if [[ $verified_mode == true ]]; then
  LC_ALL=C sort -nr "$plan" > "$work/sorted"
  mv -- "$work/sorted" "$plan"
  IFS=$'\t' read -r newest_epoch kind rest < "$plan"
  [[ $kind == protect ]]
  # Recheck the entire directory and each pair after hashing and before any deletion.
  [[ ! -L $daily && $(stat -c '%d:%i:%u:%g' -- "$daily") == "$daily_identity" ]]
  current_inventory=( "$daily"/*.tar.age )
  [[ ${#current_inventory[@]} == ${#inventory[@]} ]]
  for index in "${!inventory[@]}"; do
    [[ ${current_inventory[index]} == "${inventory[index]}" ]]
  done
  while IFS=$'\t' read -r artifact_epoch kind artifact bytes digest artifact_identity checksum_size checksum_digest checksum_identity; do
    checksum="$artifact.sha256"
    for path in "$artifact" "$checksum"; do
      [[ -f $path && ! -L $path && $(stat -c '%h:%U:%G' -- "$path") == "1:$daily_owner" ]]
    done
    [[ $(file_identity "$artifact") == "$artifact_identity" && $(file_identity "$checksum") == "$checksum_identity" ]]
  done < "$plan"
else
  LC_ALL=C sort -nr "$entries" > "$work/sorted"
  index=0
  while IFS=$'\t' read -r artifact_epoch mtime name bytes digest; do
    index=$((index + 1))
    if (( index > minimum_keep_daily && artifact_epoch < cutoff_epoch )); then
      artifact="$daily/$name"
      checksum="$artifact.sha256"
      printf '%s\t%s\t%s\t%s\n' "$artifact" "$bytes" "$mtime" "$digest" >> "$plan"
      {
        required_query_11=$(stat -c '%s' "$checksum") || exit $?
        required_query_12=$(stat -c '%Y' "$checksum") || exit $?
        required_query_13=$(sha256sum "$checksum" | awk '{print $1}') || exit $?
        printf '%s\t%s\t%s\t%s\n' "$checksum" "${required_query_11}" "${required_query_12}" "${required_query_13}"
      } >> "$plan"
    fi
  done < "$work/sorted"
fi

plan_sha=$(sha256sum "$plan" | awk '{print $1}')
if [[ $verified_mode == true ]]; then
  candidate_count=$(awk -F '\t' '$2 == "candidate" {n+=2} END {print n+0}' "$plan")
  candidate_bytes=$(awk -F '\t' '$2 == "candidate" {s += $4 + $7} END {printf "%.0f\n", s+0}' "$plan")
else
  candidate_count=$(awk 'NF {n++} END {print n+0}' "$plan")
  candidate_bytes=$(awk -F '\t' '{s += $2} END {printf "%.0f\n", s+0}' "$plan")
fi
free_before=$(df -PB1 "$backup_root" | awk 'NR==2 {print $4}')

if [[ $mode == apply ]]; then
  [[ $plan_sha256 =~ ^[0-9a-f]{64}$ && $plan_sha256 == "$plan_sha" ]]
  if [[ $verified_mode == true ]]; then
    while IFS=$'\t' read -r artifact_epoch kind artifact rest; do
      [[ $kind == protect ]] && continue
      name=${artifact##*/}
      [[ $kind == candidate && $artifact == "$daily/$name" && $name != "$verified_daily_name" ]]
      rm -- "$artifact"
      rm -- "$artifact.sha256"
    done < "$plan"
    free_after=$(df -PB1 "$backup_root" | awk 'NR==2 {print $4}')
    (( free_after >= minimum_free_bytes ))
    printf 'cleanup_mode=apply\ncleanup_status=completed\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\nfree_before=%s\nfree_after=%s\nprotected_name=%s\nprotected_sha256=%s\n' \
      "$plan_sha" "$candidate_count" "$candidate_bytes" "$free_before" "$free_after" "$verified_daily_name" "$verified_daily_sha256"
    exit 0
  fi
  lock_file="$backup_root/.backup-retention.lock"
  [[ ! -e $lock_file || ! -L $lock_file ]]
  exec 9>"$lock_file"
  {
    required_query_14=$(stat -c '%h' "$lock_file") || exit $?
    [[ ${required_query_14} == 1 ]]
  }
  flock -n 9
  while IFS=$'\t' read -r path bytes mtime digest; do
    {
      required_query_15=$(stat -c '%h' "$path") || exit $?
      [[ -f $path && ! -L $path && ${required_query_15} == 1 ]]
    }
    {
      required_query_16=$(stat -c '%s' "$path") || exit $?
      [[ ${required_query_16} == "$bytes" ]]
    }
    {
      required_query_17=$(sha256sum "$path" | awk '{print $1}') || exit $?
      [[ ${required_query_17} == "$digest" ]]
    }
    rm -- "$path"
  done < "$plan"
  free_after=$(df -PB1 "$backup_root" | awk 'NR==2 {print $4}')
  (( free_after >= minimum_free_bytes ))
  printf 'retention_days=%s\nminimum_keep_daily=%s\ncutoff_epoch=%s\n' "$retention_days" "$minimum_keep_daily" "$cutoff_epoch"
  printf 'cleanup_mode=apply\ncleanup_status=completed\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\nfree_before=%s\nfree_after=%s\n' \
    "$plan_sha" "$candidate_count" "$candidate_bytes" "$free_before" "$free_after"
else
  if [[ $verified_mode == true ]]; then
    printf 'cleanup_mode=dry-run\ncleanup_status=ready\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\nfree_before=%s\nfree_after=%s\nprotected_name=%s\nprotected_sha256=%s\n' \
      "$plan_sha" "$candidate_count" "$candidate_bytes" "$free_before" "$free_before" "$verified_daily_name" "$verified_daily_sha256"
    exit 0
  fi
  printf 'retention_days=%s\nminimum_keep_daily=%s\ncutoff_epoch=%s\n' "$retention_days" "$minimum_keep_daily" "$cutoff_epoch"
  printf 'cleanup_mode=dry-run\ncleanup_status=ready\nplan_sha256=%s\ncandidate_count=%s\ncandidate_bytes=%s\nfree_before=%s\nfree_after=%s\n' \
    "$plan_sha" "$candidate_count" "$candidate_bytes" "$free_before" "$free_before"
fi

import hashlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).parents[2] / "release" / "backup-retention-clean.sh"
BRANCH = "  exec python3 -I -S -B - \"$@\" <<'RETIRE_READBACK_PARTS'\n"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def payload():
    _, program = SCRIPT.read_text(encoding="utf-8").split(BRANCH, 1)
    return program.split("\nRETIRE_READBACK_PARTS\n", 1)[0]


def bundle_fixture(root):
    proof = root / "restore-proof.xA012Bbc"
    proof.mkdir(mode=0o700)
    bundle = proof / "bundle"
    bundle.mkdir(mode=0o700)
    chunks = proof / ".readback"
    chunks.mkdir(mode=0o700)
    data = bytes(i % 256 for i in range(30 * 16 - 5))
    digest = sha(data)
    marker = b"e" * 64 + b"\n"
    manifest = (
        "release_id=298-475438424f8a-1797618550-c984893a\n"
        "transport_artifact=sub2api-20261222T000000Z.tar.age\n"
        f"sha256={digest}\n"
    ).encode()
    originals = {"artifact.tar.age": data, "artifact.tar.age.sha256": (digest + "  artifact.tar.age\n").encode(),
                 "manifest": manifest}
    contents = originals | {"bundle.sha256": "".join(
        f"{sha(content)}  {name}\n" for name, content in originals.items()
    ).encode()}
    for name, content in contents.items():
        path = bundle / name
        path.write_bytes(content)
        path.chmod(0o600)
    for i in range(30):
        part = chunks / f"part-{i:04d}"
        part.write_bytes(data[16 * i:16 * (i + 1)])
        part.chmod(0o600)
    (proof / ".transfer-binding").write_bytes(marker)
    (proof / ".transfer-binding").chmod(0o600)
    for name, mode in ((".release-promotion.lock", 0o640), (".backup-retention.lock", 0o644)):
        (root / name).touch()
        (root / name).chmod(mode)
    (root / "daily").mkdir()
    (root / "daily" / "unrelated.age").write_bytes(b"retain")
    args = [proof.name, marker.decode().strip(), sha(contents["bundle.sha256"]), digest,
            str(len(data)), sha(b".readback")]
    return proof, bundle, chunks, contents, args


class LocalFS:
    """Thin descriptor adapter for exercising the embedded Linux payload on Windows."""

    def __init__(self, root):
        self.root = root
        self.opened = {}
        self.dirs = {}
        self.next = -1
        self.busy = None
        self.locked = []
        self.mode_overrides = {}
        self.owner_overrides = {}
        self.inode_overrides = {}
        self.failed_unlink = None
        self.removed = []
        self.closed_parts = set()
        self.O_NOATIME = getattr(os, "O_NOATIME", 0)
        self.O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
        self.O_DIRECTORY = getattr(os, "O_DIRECTORY", 0o0200000)
        self.O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
        self.O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
        self.geteuid = lambda: 0
        self.fsync = lambda fd: None

    def __getattr__(self, key):
        return getattr(os, key)

    def open(self, name, flags, *, dir_fd=None):
        f = self.dirs[dir_fd] / name if dir_fd is not None else Path(name)
        if f.is_symlink():
            raise OSError("unsafe symlink")
        if flags & self.O_DIRECTORY:
            if not f.is_dir():
                raise OSError("directory expected")
            fd, self.next = self.next, self.next - 1
            self.dirs[fd] = f
        else:
            fd = os.open(f, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        self.opened[fd] = f
        return fd

    def close(self, fd):
        p = self.opened.pop(fd)
        if fd < 0:
            self.dirs.pop(fd)
        elif fd not in self.closed_parts:
            os.close(fd)
        if p.name in self.locked:
            self.locked.remove(p.name)

    def stat(self, name, *, dir_fd=None, follow_symlinks=True):
        path = self.dirs[dir_fd] / name if dir_fd is not None else Path(name)
        st = path.stat(follow_symlinks=follow_symlinks)
        mode = self.mode_overrides.get(path.name, 0o755 if path == self.root else
                                   0o700 if stat.S_ISDIR(st.st_mode) else 0o600)
        simulated = {name: getattr(st, name) for name in (
            "st_dev", "st_ino", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")}
        simulated["st_ino"] = self.inode_overrides.get(path, simulated["st_ino"])
        uid, gid = self.owner_overrides.get(path, (0, 0))
        return SimpleNamespace(**simulated, st_uid=uid, st_gid=gid,
                               st_mode=stat.S_IFMT(st.st_mode) | mode, st_blocks=(st.st_size + 511) // 512)

    def fstat(self, fd):
        return self.stat(self.opened[fd], follow_symlinks=False)

    def fstatvfs(self, fd):
        assert self.dirs[fd] == self.root
        assert self.locked == [".release-promotion.lock", ".backup-retention.lock"]
        if self.removed:
            assert all(not path.name.startswith("part-") for path in self.opened.values())
        return SimpleNamespace(f_bavail=100 + len(self.removed), f_frsize=512)

    def listdir(self, fd):
        return [p.name for p in self.dirs[fd].iterdir()]

    def flock(self, fd, flags):
        assert flags == 6
        name = self.opened[fd].name
        if name == self.busy:
            raise BlockingIOError("in use")
        self.locked.append(name)

    def unlink(self, name, *, dir_fd):
        assert self.locked == [".release-promotion.lock", ".backup-retention.lock"]
        if name == self.failed_unlink:
            raise OSError("unlink failure")
        path = self.dirs[dir_fd] / name
        if os.name == "nt":
            # Windows CRT descriptors deny deletion, so release the underlying
            # handle while keeping the simulated descriptor until the caller closes it.
            fd, = (n for n, f in self.opened.items() if f == path)
            os.close(fd)
            self.closed_parts.add(fd)
        path.unlink()
        self.removed.append(name)

    def rmdir(self, name, *, dir_fd):
        (self.dirs[dir_fd] / name).rmdir()


@pytest.fixture
def policy(tmp_path):
    proof, bundle, chunks, contents, args = bundle_fixture(tmp_path)
    fs = LocalFS(tmp_path)
    fs.mode_overrides = {".release-promotion.lock": 0o640, ".backup-retention.lock": 0o644}

    class LocalPath(type(tmp_path)):
        def lstat(self):
            return fs.stat(self, follow_symlinks=False)

    # Execute the Linux program with a portable descriptor adapter, then exercise the
    # actual main Bash dispatch independently. Linux-only native coverage follows.
    import builtins

    def fake_upload_account(user):
        if user != "backup":
            raise KeyError(user)
        return SimpleNamespace(pw_uid=1001, pw_gid=1001)

    def import_for_fixture(name, *args, **kwargs):
        if name == "os":
            return fs
        if name == "fcntl":
            return SimpleNamespace(flock=fs.flock, LOCK_EX=2, LOCK_NB=4)
        if name == "pwd":
            return SimpleNamespace(getpwnam=fake_upload_account)
        return builtins.__import__(name, *args, **kwargs)

    defs, _ = payload().rsplit("\ntry:\n    result = retire(sys.argv[1:])", 1)
    scope = {"__builtins__": vars(builtins) | {"__import__": import_for_fixture}}
    exec(compile(defs, str(SCRIPT), "exec"), scope)
    scope.update(BACKUP_ROOT=LocalPath(tmp_path), PART_BYTES=16, READ_BYTES=7,
                 no_users=lambda path, members: None, unmounted=lambda path: None)

    def invoke(mode, plan="-", args_=args):
        return scope["retire"]([mode, plan, *args_])

    return SimpleNamespace(proof=proof, bundle=bundle, contents=contents, chunks=chunks, args=args,
                           invoke=invoke, fs=fs, scope=scope)


def assert_preserved(policy):
    assert (policy.proof / ".transfer-binding").read_text() == policy.args[1] + "\n"
    assert {p.name: p.read_bytes() for p in policy.bundle.iterdir()} == policy.contents
    assert (policy.proof.parent / "daily" / "unrelated.age").read_bytes() == b"retain"


def test_readback_parts_verify_and_remove_only_partition_directory(policy):
    dry = policy.invoke("dry-run")
    assert dry["cleanup_status"] == "ready" and dry["candidate_count"] == 30
    assert dry["candidate_bytes"] == int(policy.args[4]) and dry["free_before"] == dry["free_after"]
    assert dry["removed_count"] == 0 and len(list(policy.chunks.iterdir())) == 30
    result = policy.invoke("apply", dry["plan_sha256"])
    assert result["cleanup_status"] == "completed" and result["candidate_count"] == result["removed_count"] == 30
    assert result["free_after"] - result["free_before"] == result["allocated_bytes"] == 30 * 512
    assert not policy.chunks.exists()
    assert_preserved(policy)


@pytest.mark.parametrize("mutation", ["additional-part", "other-tree", "bad-content", "bad-tail",
                                      "bundle-sidecar", "binding", "wrong-scope", "first-lock", "second-lock",
                                      "mount", "active-user", "over-limit", "file-mode", "hardlink", "symlink"])
def test_readback_parts_refuse_before_unlink(policy, mutation):
    def refuse(*args):
        raise policy.scope["Rejected"]("fixture containment refused")

    if mutation == "additional-part":
        (policy.chunks / "part-0030").touch()
    if mutation == "other-tree":
        (policy.proof / ".incoming").mkdir()
    if mutation == "bad-content":
        (policy.chunks / "part-0029").write_bytes(b"x" * 11)
    if mutation == "bad-tail":
        (policy.chunks / "part-0029").write_bytes(b"x" * 12)
    if mutation == "bundle-sidecar":
        (policy.bundle / "bundle.sha256").write_bytes(b"x")
    if mutation == "binding":
        (policy.proof / ".transfer-binding").write_bytes(b"bad")
    if mutation == "wrong-scope":
        policy.args[5] = sha(b".incoming")
    if mutation == "over-limit":
        policy.args[4] = str(8 * 1024**3 + 1)
    if mutation == "file-mode":
        policy.fs.mode_overrides["part-0004"] = 0o640
    if mutation == "hardlink":
        part = policy.chunks / "part-0004"
        os.link(part, part.parent.parent.parent / "unexpected-hardlink")
    if mutation == "symlink":
        part = policy.chunks / "part-0004"
        part.unlink()
        try:
            part.symlink_to(policy.bundle / "artifact.tar.age")
        except OSError:
            pytest.skip("Symlink creation unavailable")
    if mutation == "first-lock":
        policy.fs.busy = ".release-promotion.lock"
    if mutation == "second-lock":
        policy.fs.busy = ".backup-retention.lock"
    if mutation == "mount":
        policy.scope["unmounted"] = refuse
    if mutation == "active-user":
        policy.scope["no_users"] = refuse
    with pytest.raises((OSError, policy.scope["Rejected"])):
        policy.invoke("dry-run")
    assert policy.fs.removed == []
    assert policy.fs.locked == []


def use_upload_owner(policy, monkeypatch):
    root = policy.proof.parent
    policy.fs.owner_overrides[root] = (1001, 1001)
    policy.fs.owner_overrides[root / "daily"] = (1001, 1001)
    monkeypatch.setenv("SUB2API_READBACK_UPLOAD_USER", "backup")


def test_readback_parts_allow_registered_receiver_root(policy, monkeypatch):
    use_upload_owner(policy, monkeypatch)
    plan = policy.invoke("dry-run")
    assert plan["cleanup_status"] == "ready"
    assert policy.invoke("apply", plan["plan_sha256"])["removed_count"] == 30
    assert_preserved(policy)


@pytest.mark.parametrize("violation", ["no-account", "unknown-account", "root-owner", "daily-owner",
                                       "other-write", "daily-mode", "ancestor-mode",
                                       "root-replaced", "daily-replaced"])
def test_readback_parts_refuse_unproven_upload_owner_or_ancestor(policy, monkeypatch, violation):
    use_upload_owner(policy, monkeypatch)
    root = policy.proof.parent
    if violation == "no-account":
        monkeypatch.delenv("SUB2API_READBACK_UPLOAD_USER")
    if violation == "unknown-account":
        monkeypatch.setenv("SUB2API_READBACK_UPLOAD_USER", "other")
    if violation == "root-owner":
        policy.fs.owner_overrides[root] = (1001, 65534)
    if violation == "daily-owner":
        policy.fs.owner_overrides[root / "daily"] = (1001, 65534)
    if violation == "other-write":
        policy.fs.mode_overrides[root.name] = 0o770
    if violation == "daily-mode":
        policy.fs.mode_overrides["daily"] = 0o755
    if violation == "ancestor-mode":
        policy.fs.mode_overrides[root.parent.name] = 0o775
    if violation in {"root-replaced", "daily-replaced"}:
        verify = policy.scope["verify_bytes"]
        target = root if violation == "root-replaced" else root / "daily"

        def swap_after_hash(*args):
            verify(*args)
            policy.fs.inode_overrides[target] = target.stat().st_ino + 1

        policy.scope["verify_bytes"] = swap_after_hash
    with pytest.raises(policy.scope["Rejected"]):
        policy.invoke("dry-run")
    assert not policy.fs.removed and not policy.fs.locked
    assert_preserved(policy)


def test_readback_parts_refuse_plan_drift_even_with_equal_content(policy):
    plan = policy.invoke("dry-run")["plan_sha256"]
    part = policy.chunks / "part-0007"
    replacement = policy.chunks / "replacement"
    replacement.write_bytes(part.read_bytes())
    os.replace(replacement, part)
    with pytest.raises(policy.scope["Rejected"], match="plan drift"):
        policy.invoke("apply", plan)
    assert policy.fs.removed == []
    assert_preserved(policy)


def test_readback_parts_partial_failure_preserves_original_and_refuses_retry(policy):
    plan = policy.invoke("dry-run")["plan_sha256"]
    policy.fs.failed_unlink = "part-0007"
    with pytest.raises(OSError, match="unlink failure"):
        policy.invoke("apply", plan)
    assert policy.fs.removed == [f"part-{i:04d}" for i in range(7)]
    assert_preserved(policy)
    with pytest.raises((OSError, policy.scope["Rejected"])):
        policy.invoke("apply", plan)
    assert len(policy.fs.removed) == 7


def git_bash():
    if os.name == "nt":
        path = Path(os.getenv("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        if path.is_file():
            return str(path)
    return shutil.which("bash")


def test_readback_parts_stdin_dispatch_keeps_argument_order(tmp_path):
    bash = git_bash()
    if bash is None:
        pytest.skip("No Bash executable")
    source = SCRIPT.read_text(encoding="utf-8")
    stub = (
        'printf "%s\\n" "$@"\n'
        "payload=$(cat)\n"
        '[[ $payload == *"def retire(args):"* ]] || exit 8\n'
    )
    helper = tmp_path / "python3"
    helper.write_text("#!/usr/bin/env bash\n" + stub, encoding="utf-8", newline="\n")
    helper.chmod(0o700)
    args = ["dry-run", "-", "restore-proof.xA012Bbc", "a" * 64, "b" * 64, "c" * 64,
            "2000585784", sha(b".readback")]
    # Put the stub in front of python without leaking an ambient PATH into the payload.
    bash_args = [bash, "-c", 'fixture="$1"; if command -v cygpath >/dev/null; then fixture=$(cygpath -u "$fixture"); fi; export PATH="$fixture:$PATH"; shift; exec bash -s -- "$@"', "_",
                 tmp_path.as_posix(), "retire-readback-parts", *args]
    run = subprocess.run(bash_args, input=source, capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == ["-I", "-S", "-B", "-", *args]


@pytest.mark.skipif(sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
                    reason="Linux procfs and root-owned proof directories are required")
def test_readback_parts_native_open_part_blocks_then_removes(tmp_path):
    proof, bundle, chunks, contents, args = bundle_fixture(tmp_path)
    source = payload().replace('Path("/srv/sub2api-backups")', "Path(" + repr(str(tmp_path)) + ")")
    source = source.replace("PART_BYTES = 64 * 1024**2", "PART_BYTES = 16")
    bash = SCRIPT.read_text(encoding="utf-8")
    fixture = bash.replace(payload(), source)

    def run(mode, plan="-"):
        return subprocess.run(["bash", "-s", "--", "retire-readback-parts", mode, plan, *args],
                              input=fixture, text=True, capture_output=True, timeout=30)

    with (chunks / "part-0008").open("rb"):
        held = run("dry-run")
    assert held.returncode != 0 and "restore proof in use" in held.stderr
    dry = run("dry-run")
    assert dry.returncode == 0, dry.stderr
    record = dict(line.split("=", 1) for line in dry.stdout.splitlines())
    applied = run("apply", record["plan_sha256"])
    assert applied.returncode == 0, applied.stderr
    assert not chunks.exists()
    assert {p.name: p.read_bytes() for p in bundle.iterdir()} == contents
    assert (proof / ".transfer-binding").is_file()

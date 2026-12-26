"""Execute PostgreSQL snapshot capture with bounded fake store processes."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from release.process import run_hidden

SCRIPT = Path(__file__).resolve().parents[2] / "maintenance/release/full-recovery-capture.sh"
BASH = shutil.which("bash") or (r"C:\Program Files\Git\bin\bash.exe" if os.name == "nt" else None)


class CaptureCapacityTests(unittest.TestCase):
    def setUp(self):
        script = SCRIPT.read_text()
        self.guard, program = script.split("<<'CAPTURE_CAPACITY'\n", 1)
        self.program = program.split("\ntry:\n    print(json.dumps(recheck()", 1)[0]
        self.namespace = {}
        exec(compile(self.program, str(SCRIPT), "exec"), self.namespace)
        self.boot = hashlib.sha256(b"current boot\n").hexdigest()
        self.device = 4321
        self.block = 4096
        self.peak = 8 * self.block
        self.required = self.peak + (1 << 30)
        self.env = {
            "CAPTURE_CAPACITY_DEVICE": str(self.device),
            "CAPTURE_CAPACITY_BLOCK_BYTES": str(self.block),
            "CAPTURE_CAPACITY_BOOT_SHA256": self.boot,
            "CAPTURE_CAPACITY_SAMPLE_NS": "1000000000",
            "CAPTURE_CAPACITY_PEAK_BYTES": str(self.peak),
            "CAPTURE_CAPACITY_REQUIRED_INODES": "256",
        }

    def recheck(self, *, free_blocks=None, inodes=256, device=None, block=None,
                checked=301_000_000_000, lock_inode=2, redis_tmp_device=23):
        lock = SimpleNamespace(st_dev=self.device, st_ino=2, st_mode=0o100644,
                               st_uid=0, st_gid=0, st_nlink=1)
        opened = SimpleNamespace(st_dev=self.device, st_ino=lock_inode)
        fs = SimpleNamespace(f_frsize=self.block if block is None else block,
                             f_favail=inodes)
        fs.f_bavail = self.required // self.block if free_blocks is None else free_blocks
        args = ["-", "/test/lock", "/test/deploy", "/test/work", "/test/out"]
        ns = self.namespace
        responses = {"info": "/test/docker", "inspect": "[]\nnull\nnull", "exec": f"/tmp\n23\n{redis_tmp_device}"}
        with (patch.dict(ns, {"canonical": lambda path: path,
                              "docker": lambda *args: responses[args[0]],
                              "postgres_storage": lambda: [Path("/test/pg"), Path("/test/pg/wal")]}),
              patch.dict(os.environ, self.env, clear=True),
              patch.object(sys, "argv", args),
              patch.object(Path, "lstat", return_value=lock),
              patch.object(Path, "resolve", lambda path, *, strict: path),
              patch.object(Path, "read_bytes", return_value=b"current boot\n"),
              patch.object(Path, "stat", return_value=SimpleNamespace(
                  st_dev=self.device if device is None else device)),
              patch.object(os.path, "lexists", return_value=False),
              patch.object(os, "fstat", return_value=opened),
              patch.object(os, "statvfs", return_value=fs, create=True),
              patch.object(ns["time"], "CLOCK_BOOTTIME", 7, create=True),
              patch.object(ns["time"], "clock_gettime_ns", return_value=checked, create=True)):
            return ns["recheck"]()

    def test_capture_accepts_exact_fixed_reserve_and_inode_budget(self):
        result = self.recheck()
        self.assertEqual(result["policy"], "full-dr-capture-v1")
        self.assertEqual(result["reserve_bytes"], 1073741824)
        self.assertEqual(result["required_bytes"], self.required)
        self.assertEqual(result["available_bytes"], self.required)
        self.assertEqual(result["available_inodes"], result["required_inodes"])

    def test_capture_rejects_one_block_short_and_one_inode_short(self):
        with self.assertRaisesRegex(ValueError, "insufficient capture"):
            self.recheck(free_blocks=self.required // self.block - 1)
        with self.assertRaisesRegex(ValueError, "insufficient capture"):
            self.recheck(inodes=255)
        self.block = 1
        self.env["CAPTURE_CAPACITY_BLOCK_BYTES"] = "1"
        with self.assertRaisesRegex(ValueError, "insufficient capture"):
            self.recheck(free_blocks=self.required - 1)

    def test_capture_rejects_changed_storage_lock_and_capture_clock(self):
        for params, message in [
            ({"device": self.device + 1}, "storage layout"),
            ({"block": self.block * 2}, "storage layout"),
            ({"lock_inode": 3}, "backup lock identity"),
            ({"redis_tmp_device": 24}, "redis RDB output filesystem"),
            ({"checked": 301_000_000_001}, "sizing sample expired"),
            ({"checked": 999_999_999}, "sizing sample expired"),
        ]:
            with self.subTest(params=params), self.assertRaisesRegex(ValueError, message):
                self.recheck(**params)
        self.env["CAPTURE_CAPACITY_BOOT_SHA256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "sizing boot changed"):
            self.recheck()

    def test_capture_rejects_custom_postgres_tablespaces(self):
        def docker(*args):
            if args[0] == "inspect":
                return "a" * 64
            return "/var/lib/postgresql/data\n:pg_default\n1"

        with patch.dict(self.namespace, {"docker": docker}):
            with self.assertRaisesRegex(ValueError, "postgres tablespace storage"):
                self.namespace["postgres_storage"]()

    def test_capture_recheck_is_before_work_creation_and_snapshot(self):
        script = SCRIPT.read_text()
        locked = script.index('exec 9<"$backup_lock"')
        checked = script.index("capacity_recheck=$(python3", locked)
        self.assertLess(script.index("flock -n 9", locked), checked)
        self.assertLess(checked, script.index("  ensure_work_root", checked))
        self.assertLess(checked, script.index('mkdir -m 700 "$work"'))
        self.assertLess(checked, script.index('export TMPDIR="$work"'))
        self.assertLess(checked, script.index("coproc PG_SNAPSHOT"))
        self.assertIn('[[ $capture_purpose == pre_gate', self.guard)

    @unittest.skipUnless(sys.platform.startswith("linux") and os.geteuid() == 0,
                         "requires Linux root and a real backup lock")
    def test_capture_reads_real_filesystem_under_backup_lock(self):
        import fcntl
        import time

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for child in ("releases", "out", "pg", "pg/pg_wal"):
                (root / child).mkdir()
            lock = root / "backup.lock"
            lock.touch(mode=0o644)
            lock.chmod(0o644)
            fake_docker = root / "docker"
            fake_docker.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
args = sys.argv[1:]
if args[0] == "info":
    print(root)
elif args[0] == "inspect":
    if args[2] == "{{.Id}}":
        print("a" * 64)
    elif args[-1] == "sub2api-redis":
        print("[]", "null", "null", sep="\\n")
    else:
        print(json.dumps([dict(Type="volume", Destination="/fixture/pg", Source=str(root / "pg"))]))
elif args[2] == "psql":
    print("/fixture/pg")
    print(":pg_default")
    print("0")
elif args[2] == "sh":
    print("/tmp", 23, 23, sep="\\n")
elif args[2] == "readlink":
    print(args[-1])
elif args[2] == "stat":
    item = (root / Path(args[-1]).relative_to("/fixture")).stat()
    print(f"{item.st_dev}:{item.st_ino}")
else:
    raise SystemExit(1)
""")
            fake_docker.chmod(0o700)
            section = SCRIPT.read_text().split("capacity_recheck=\n", 1)[1].split("\nstamp=", 1)[0]
            section = section.replace("/run/lock/sub2api-backup-global.lock", str(lock))
            section = section.replace('Path("/")', "Path(sys.argv[2])")
            section = section.replace('Path("/var/lib/containerd")', "Path(sys.argv[2])")
            harness = ('set -Eeuo pipefail\ncapture_purpose=pre_gate\ndeploy_dir=$1\n'
                       'work_root=$1/work\noutput_dir=$1/out\nensure_work_root() { mkdir "$work_root"; }\n'
                       'capacity_recheck=\n' + section + '\nprintf "%s\\n" "$capacity_recheck"\n')
            fs = os.statvfs(root)
            env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"],
                       CAPTURE_CAPACITY_POLICY="full-dr-capture-v1",
                       CAPTURE_CAPACITY_DEVICE=str(root.stat().st_dev),
                       CAPTURE_CAPACITY_BLOCK_BYTES=str(fs.f_frsize),
                       CAPTURE_CAPACITY_BOOT_SHA256=hashlib.sha256(
                           Path("/proc/sys/kernel/random/boot_id").read_bytes()).hexdigest(),
                       CAPTURE_CAPACITY_SAMPLE_NS=str(time.clock_gettime_ns(time.CLOCK_BOOTTIME)),
                       CAPTURE_CAPACITY_PEAK_BYTES=str(fs.f_frsize),
                       CAPTURE_CAPACITY_REQUIRED_INODES="1")
            argv = [BASH, "-c", harness, "capture", str(root)]
            with lock.open() as holder:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                blocked = run_hidden(argv, env=env, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(blocked.returncode, 0)
                self.assertFalse((root / "work").exists())
            too_large = dict(env, CAPTURE_CAPACITY_PEAK_BYTES=str(fs.f_blocks * fs.f_frsize))
            blocked = run_hidden(argv, env=too_large, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("capture_stage=capacity_recheck", blocked.stderr)
            self.assertFalse((root / "work").exists())
            result = run_hidden(argv, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["device"], root.stat().st_dev)
            self.assertEqual(receipt["block_bytes"], fs.f_frsize)
            self.assertTrue((root / "work").is_dir())


@unittest.skipUnless(BASH and Path(BASH).is_file(), "Git Bash or bash required")
class FullRecoveryCaptureTests(unittest.TestCase):
    def run_bash(self, script):
        return run_hidden([BASH, "--noprofile", "--norc", "-c", script], capture_output=True, text=True, timeout=20)

    def test_shell_syntax(self):
        result = run_hidden([BASH, "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exact_snapshot_is_shared_by_dump_and_all_metadata_readers(self):
        text = SCRIPT.read_text()
        begin = text.index("coproc PG_SNAPSHOT")
        end = text.index("redis_password=", begin)
        code = text[begin:end]
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary).resolve().as_posix()
            # The exporter responds once then stays alive until ROLLBACK + \q.
            # Every importer must request that same live snapshot; stale or
            # independently sampled metadata is an actual test failure.
            harness = r'''
set -Eeuo pipefail
work=WORK
mkdir -p "$work/database" "$work/metadata"
docker() {
  printf '%s\n' "$*" >> "$work/calls"
  if [[ $* == 'exec -i sub2api-postgres psql '* ]]; then
    IFS= read -r statement
    [[ $statement == *'pg_export_snapshot();' ]]
    printf '00000003-00000123-1\n'
    while IFS= read -r statement; do [[ $statement == '\q' ]] && break; done
    return 0
  fi
  if [[ $* == 'exec sub2api-postgres pg_dump '* ]]; then
    [[ $* == *'--snapshot=00000003-00000123-1'* ]]
    printf 'PGDMPfixture'
    return 0
  fi
  if [[ $* == 'exec sub2api-postgres pg_dumpall '* ]]; then printf 'globals'; return 0; fi
  [[ $* == *"SET TRANSACTION SNAPSHOT '00000003-00000123-1';"* ]]
  printf 'fixture metadata\n'
}
timeout() { shift; "$@"; }
CODE
test -s "$work/database/sub2api.dump"
test -s "$work/metadata/core-counts.txt"
test -s "$work/metadata/core-content-digests.txt"
test -s "$work/metadata/migrations.txt"
test -s "$work/metadata/postgres.txt"
test "$(grep -c 'SET TRANSACTION SNAPSHOT' "$work/calls")" = 4
'''
            # Single quote is absent from a TemporaryDirectory generated path.
            result = self.run_bash(harness.replace("WORK", "'" + work + "'").replace("CODE", code))
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_failed_snapshot_export_prevents_dump_and_metadata(self):
        text = SCRIPT.read_text()
        begin = text.index("coproc PG_SNAPSHOT")
        end = text.index("redis_password=", begin)
        code = text[begin:end]
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary).resolve().as_posix()
            harness = r'''
set -Eeuo pipefail
work=WORK
mkdir -p "$work/database" "$work/metadata"
docker() {
  if [[ $* == 'exec -i sub2api-postgres psql '* ]]; then IFS= read -r statement; printf 'bad_snapshot\n'; return 0; fi
  touch "$work/unexpected_dump"
  return 1
}
CODE
'''
            result = self.run_bash(harness.replace("WORK", "'" + work + "'").replace("CODE", code))
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(temporary).resolve() / "unexpected_dump").exists())

    def test_error_receipt_contains_only_stage_line_and_exit_code(self):
        text = SCRIPT.read_text()
        begin = text.index("capture_stage=preflight")
        end = text.index("cleanup()", begin)
        code = text[begin:end]
        result = self.run_bash("set -Eeuo pipefail\n" + code + "capture_stage=redis_snapshot\nprivate_fixture=never-echo-this-fixture\nfalse \"$private_fixture\"\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("capture_stage=redis_snapshot", result.stderr)
        self.assertIn("failed_line=", result.stderr)
        self.assertIn("exit_code=1", result.stderr)
        self.assertNotIn("never-echo", result.stderr + result.stdout)
        self.assertNotIn("false", result.stderr)

    def test_copied_data_root_permissions_do_not_touch_live_data(self):
        text = SCRIPT.read_text()
        begin = text.index('cp -a "$deploy_dir/data"')
        end = text.index('(cd "$work/config/app/data"', begin)
        code = text[begin:end]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve().as_posix()
            harness = r'''
set -Eeuo pipefail
root=ROOT
deploy_dir="$root/live"
work="$root/work"
mkdir -p "$deploy_dir/data" "$work/config/app"
printf 'same bytes' > "$deploy_dir/data/file"
chmod() { printf '%s\n' "$*" >> "$root/chmod-calls"; }
CODE
cmp "$deploy_dir/data/file" "$work/config/app/data/file"
test "$(cat "$root/chmod-calls")" = "700 $work/config/app/data"
'''
            result = self.run_bash(harness.replace("ROOT", "'" + root + "'").replace("CODE", code))
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()

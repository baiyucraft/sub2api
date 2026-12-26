from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path


SCRIPT = Path(__file__).parents[2] / "daily" / "backup.sh"
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.is_file() else shutil.which("bash")
STAMP = "20261215T123456Z"
NAME = f"sub2api-{STAMP}.tar.age"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
RELEASE = f"294-{COMMIT[:12]}-1797289576-d9356234"
RELEASE_ASSET = f"sub2api-20261212T120000Z-{RELEASE}.tar.age"
OLDER = "sub2api-20261213T120000Z.tar.age"
PREVIOUS = "sub2api-20261214T120000Z.tar.age"
APP_FILES = {
    ".installed": b"installed\n",
    ".sub2api-active-instance": b"active\n",
    ".sub2api-channel-monitor-public-ready": b"ready\n",
    "config.yaml": b"server: {}\n",
    "model_pricing.json": b"{}\n",
    "model_pricing.sha256": b"fixture digest\n",
}

COMMANDS = r"""
FIXTURE_ROOT=$(pwd -P)
printf 'start\n' > "$FIXTURE_ROOT/calls"
export FIXTURE_ROOT
# GNU tools otherwise risk resolving against a developer-specific PATH.
export PATH=/usr/bin:/bin
unset HEALTHCHECKS_URL
trace() { printf '%s\n' "$*" >> "$FIXTURE_ROOT/calls"; }

date() { printf '%s\n' 20261215T123456Z; }
df() {
  local free=$((1073741824 + 1048576))
  [[ $* == "-PB1 -- $FIXTURE_ROOT/opt/sub2api/backups/automated" ]] || return 91
  if [[ $FIXTURE_FAILURE == preflight || $FIXTURE_FAILURE == config && $stage == config ||
        $FIXTURE_FAILURE == encrypt && $stage == encrypt ||
        $FIXTURE_FAILURE == local-confirm && -f $FIXTURE_ROOT/uploaded.age ]]; then
    free=1073741823
  fi
  printf 'Filesystem 1-blocks Used Available Capacity Mounted on\nfixture 4000000000 0 %s 0%% /\n' "$free"
}
stat() {
  case "$1 $2" in
    '-Lc %d') printf '7\n';;
    '-f -c') printf '4096\n';;
    '-c %u:%a') printf '0:700\n';;
    '-c %u:%a:%h') printf '0:600:1\n';;
    '-c %s') command stat "$@";;
    *) return 91;;
  esac
}
python3() {
  [[ $1 == -I && $2 == -B && $3 == -c && $6 == 1073741824 && $7 == 7 && $8 == 4096 ]] || return 91
  if [[ $5 == */sub2api.dump && $FIXTURE_FAILURE == database ]]; then
    cat >/dev/null
    return 1
  fi
  cat > "$5"
}
sync() { [[ $1 == -f && -s $2 ]]; }
jq() {
  case "$2" in
    .key) [[ -f $3 ]] && printf '%s\n' "$FIXTURE_ROOT/root/upload.key";;
    .target) [[ -f $3 ]] && printf '%s\n' backup@fixture.invalid;;
    '.port // 22') [[ -f $3 ]] && printf '%s\n' 22;;
    .manifest.commit_sha) [[ -f $3 ]] && printf '%s\n' "$FIXTURE_COMMIT";;
    .manifest.version) [[ -f $3 ]] && printf '%s\n' 0.2.29-baiyu;;
    *requirepass*) [[ $(cat) == fixture-inspect ]] && printf '%s\n' fixture-password;;
    *) return 91;;
  esac
}
nginx() { [[ $# == 1 && $1 == -T ]] && trace 'nginx -T' && printf '# fixture\n'; }
systemctl() { trace "systemctl $*"; [[ "$*" == 'is-active --quiet nginx' ]]; }
curl() {
  trace "curl $*"
  [[ "$*" == '-fsS --max-time 8 http://127.0.0.1:18080/health' ]]
}

postgres() {
  case "$1" in
    psql)
      case "$*" in
        *'SELECT COALESCE(MAX(id),0)'*) printf '14|20\n';;
        *'SELECT version()'*) printf 'fixture-postgres\n';;
        *"SELECT 'accounts='"*) printf 'accounts=2\n';;
        *)
          local query
          IFS= read -r query && [[ $query == *pg_advisory_lock* ]] || return 91
          trace 'postgres advisory-lock'
          printf 'locked\n'
          IFS= read -r query && [[ $query == *pg_export_snapshot*pg_advisory_unlock* ]] || return 91
          trace 'postgres export-snapshot'
          printf '00000010-00000020-1\nt\n'
          IFS= read -r query && [[ $query == 'ROLLBACK;' ]] || return 91
          IFS= read -r query && [[ $query == '\q' ]] || return 91
          trace 'postgres rollback'
          ;;
      esac
      ;;
    pg_dump)
      [[ $* == *'--snapshot=00000010-00000020-1'* ]] || return 91
      trace 'postgres pg_dump'
      printf 'PGDMP fixture\n'
      ;;
    pg_dumpall)
      [[ $* == *--globals-only ]] || return 91
      printf 'CREATE ROLE fixture;\n'
      ;;
    pg_restore)
      [[ $* == 'pg_restore --list' && $(cat) == 'PGDMP fixture' ]] || return 91
      trace 'postgres pg_restore --list'
      ;;
    *) return 91;;
  esac
}
redis() { return 91; }
redis_command() {
  case "$*" in
    'mktemp -d /tmp/sub2api-daily.XXXXXXXX') printf '/tmp/sub2api-daily.ABC12345\n';;
    'df -Pk /tmp/sub2api-daily.ABC12345')
      local free=2097152
      if [[ $FIXTURE_FAILURE == redis ]]; then free=1048576; fi
      printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\nfixture 4000000 0 %s 0%% /\n' "$free";;
    'stat -c %s /tmp/sub2api-daily.ABC12345/dump.rdb') printf '18\n';;
    'redis-check-rdb /tmp/sub2api-daily.ABC12345/dump.rdb')
      trace 'redis redis-check-rdb'
      ;;
    'rm -rf -- /tmp/sub2api-daily.ABC12345') trace 'redis cleanup';;
    'sh -c '*)
      local provided
      IFS= read -r provided && [[ $provided == fixture-password ]] || return 91
      if [[ $3 == *'ulimit -f'* ]]; then
        [[ $5 == 67584 && $6 == /tmp/sub2api-daily.ABC12345/dump.rdb ]] || return 91
        trace 'redis snapshot'
        return
      fi
      shift 4
      case "$*" in
        PING) printf 'PONG\n';;
        'GET sched:v2:outbox:watermark') printf '12\n';;
        'INFO memory') printf 'used_memory:1048576\r\n';;
        'INFO server persistence keyspace') printf 'redis_version:fixture\n';;
        '--scan --pattern refresh_token:*'|'--scan --pattern token_family:*') printf 'fixture:key\n';;
        *) return 91;;
      esac
      ;;
    *) return 91;;
  esac
}
docker() {
  local operation=$1
  shift
  case "$operation" in
    inspect)
      case "$1" in
        --format)
          [[ $* == *'sub2api-active sub2api-postgres sub2api-redis' ]] || return 91
          trace 'docker inspect health'
          printf 'active fixture 2026T00 healthy\npg fixture 2026T00 healthy\nredis fixture 2026T00 healthy\n'
          ;;
        sub2api-active) printf 'fixture image metadata\n';;
        sub2api-redis) printf 'fixture-inspect\n';;
        *) return 91;;
      esac
      ;;
    exec)
      if [[ $1 == -i ]]; then shift; fi
      local container=$1
      shift
      case "$container" in
        sub2api-postgres) postgres "$@";;
        sub2api-redis) redis_command "$@";;
        *) return 91;;
      esac
      ;;
    cp)
      [[ $1 == sub2api-redis:/tmp/sub2api-daily.ABC12345/dump.rdb ]] || return 91
      printf 'REDIS0011 fixture\n' > "$2"
      ;;
    *) trace "unexpected docker $operation"; return 91;;
  esac
}
age() {
  [[ $# == 2 && $1 == -R && -f $2 ]] || return 91
  cat > "$FIXTURE_ROOT/captured.tar" || return
  printf 'fixture ciphertext\n'
}
ssh() {
  local action protocol name digest size extra free
  read -r action protocol name digest size extra <<< "${!#}"
  trace "ssh $action $protocol"
  if [[ $action == check ]]; then
    [[ $protocol == scheduled-v1 && -z $name && -z $(cat) ]] || return 91
    case "$FIXTURE_RECEIVER" in
      legacy) printf 'scheduled backup rejected\n' >&2; return 1;;
      unavailable) printf 'fixture connection failure\n' >&2; return 255;;
      malformed) printf 'READY scheduled-v1 5368709120\n'; return;;
      *) printf 'READY scheduled-v1 1073741824\n'; return;;
    esac
  fi
  if [[ $FIXTURE_RECEIVER == legacy ]]; then
    [[ $protocol == scheduled ]] || return 91
    free=5368709120
  else
    [[ $protocol == scheduled-v1 ]] || return 91
    free=1073741824
  fi
  [[ -z $extra && $name == sub2api-20261215T123456Z.tar.age ]] || return 91
  case "$action" in
    upload)
      local actual
      actual=$(tee "$FIXTURE_ROOT/uploaded.age" | sha256sum)
      [[ ${actual%% *} == "$digest" && $(wc -c < "$FIXTURE_ROOT/uploaded.age") -eq $size ]] || return 91
      [[ $FIXTURE_FAILURE != upload ]] || return 92
      ;;
    confirm)
      [[ -f $FIXTURE_ROOT/uploaded.age && -z $(cat) ]] || return 91
      if [[ $FIXTURE_FAILURE == confirm ]]; then
        printf 'OK confirm %s %064d %s %s\n' "$name" 0 "$size" "$free"
        return
      fi
      ;;
    *) return 91;;
  esac
  if [[ $FIXTURE_FAILURE == low-receipt ]]; then free=$((free - 1)); fi
  printf 'OK %s %s %s %s %s\n' "$action" "$name" "$digest" "$size" "$free"
}
"""


@unittest.skipUnless(BASH, "requires Bash and GNU coreutils")
class DailyBackupTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = Path(temporary.name)
        self.backups = self.fixture / "opt/sub2api/backups/automated"
        self.backups.mkdir(parents=True)
        for name in (OLDER, PREVIOUS, RELEASE_ASSET):
            (self.backups / name).write_bytes(name.encode())
        self.write("root/upload.key", "fixture key\n")
        self.write("root/.config/sub2api-backup/age-recipient.txt", "fixture recipient\n")
        self.write(
            "etc/sub2api-daily-upload.json",
            json.dumps({"key": "/root/upload.key", "target": "backup@fixture.invalid"}),
        )
        self.write("etc/nginx/nginx.conf", "# fixture\n")
        for folder in ("nginx/sites-enabled", "nginx/conf.d", "nginx/snippets",
                       "letsencrypt/live", "letsencrypt/archive", "letsencrypt/renewal"):
            (self.fixture / "etc" / folder).mkdir(parents=True)
        self.write("opt/sub2api/active-app", f"container=sub2api-active\nport=18080\nrelease_id={RELEASE}\n")
        self.write(
            f"opt/sub2api/releases/{RELEASE}/gate.json",
            json.dumps({"manifest": {"commit_sha": COMMIT, "version": "0.2.29-baiyu"}}),
        )
        self.write("opt/sub2api/.env", "FIXTURE_ONLY=1\n")
        self.write("opt/sub2api/docker-compose.yml", "services: {}\n")
        for name, content in APP_FILES.items():
            (self.fixture / "opt/sub2api/data" / name).parent.mkdir(parents=True, exist_ok=True)
            (self.fixture / "opt/sub2api/data" / name).write_bytes(content)
        self.write("opt/sub2api/data/plugins/state.json", "{}\n")

    def write(self, name: str, content: str) -> None:
        path = self.fixture / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())

    def run_backup(self, failure: str = "", receiver: str = "capacity") -> subprocess.CompletedProcess:
        script = SCRIPT.read_text(encoding="utf-8")
        for path in ("/opt/sub2api", "/root/", "/etc/"):
            script = script.replace(path, '"$FIXTURE_ROOT"' + path)
        env = {name: value for name, value in os.environ.items()
               if name not in {"BASH_ENV", "ENV", "SHELLOPTS"} and not name.startswith("BASH_FUNC_")}
        env.update(FIXTURE_COMMIT=COMMIT, FIXTURE_FAILURE=failure, FIXTURE_RECEIVER=receiver)
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-s"],
            cwd=self.fixture,
            env=env,
            input=(COMMANDS + "\n" + script).encode(),
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(list(self.backups.glob(".daily-*")), [])
        for name in (PREVIOUS, RELEASE_ASSET):
            self.assertEqual((self.backups / name).read_bytes(), name.encode())
        return result

    def test_success_collects_online_snapshot_and_rotates_only_old_daily(self) -> None:
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, f"{result.stdout!r}; {result.stderr!r}")
        self.assertEqual((self.backups / NAME).read_bytes(), b"fixture ciphertext\n")
        ciphertext = (self.backups / NAME).read_bytes()
        digest = hashlib.sha256(ciphertext).hexdigest()
        self.assertEqual(result.stdout.decode().strip(), f"daily_backup_ok={NAME} bytes={len(ciphertext)} sha256={digest}")
        self.assertEqual({path.name for path in self.backups.iterdir()}, {PREVIOUS, RELEASE_ASSET, NAME})
        self.assertEqual((self.fixture / "uploaded.age").read_bytes(), ciphertext)

        with tarfile.open(fileobj=io.BytesIO((self.fixture / "captured.tar").read_bytes())) as archive:
            for name, content in APP_FILES.items():
                self.assertEqual(archive.extractfile(f"./config/app/{name}").read(), content)
                self.assertEqual(archive.extractfile(f"./config/app/data/{name}").read(), content)
            self.assertEqual(archive.extractfile("./config/app/data/plugins/state.json").read(), b"{}\n")
            self.assertEqual(archive.extractfile("./database/sub2api.dump").read(), b"PGDMP fixture\n")
            self.assertEqual(archive.extractfile("./database/globals.sql").read(), b"CREATE ROLE fixture;\n")
            self.assertEqual(archive.extractfile("./redis/dump.rdb").read(), b"REDIS0011 fixture\n")
            self.assertIn(b"backup_capture=online\n", archive.extractfile("./metadata/manifest.txt").read())
            self.assertEqual(archive.extractfile("./metadata/outbox.txt").read(), b"12|12|14\n")
            checksum_lines = archive.extractfile("./SHA256SUMS").read().decode().splitlines()
            # GNU sha256sum uses a space in text mode and '*' in binary mode.
            checksums = {line[66:]: line[:64] for line in checksum_lines}
            self.assertEqual(set(checksums), {entry.name for entry in archive if entry.isfile()} - {"./SHA256SUMS"})
            for name, digest in checksums.items():
                self.assertEqual(hashlib.sha256(archive.extractfile(name).read()).hexdigest(), digest)

        self.assertEqual(self.calls(), [
            *self.health_calls(), "nginx -T", "postgres advisory-lock", "redis snapshot",
            "redis redis-check-rdb", "redis cleanup", "postgres export-snapshot", "postgres pg_dump",
            "postgres rollback", "postgres pg_restore --list", *self.health_calls(),
            "ssh check scheduled-v1", "ssh upload scheduled-v1", *self.health_calls(),
            "ssh confirm scheduled-v1", *self.health_calls(),
        ])

    def calls(self) -> list[str]:
        return [line for line in (self.fixture / "calls").read_text().splitlines() if line != "start"]

    @staticmethod
    def health_calls() -> list[str]:
        return ["docker inspect health", "systemctl is-active --quiet nginx",
                "curl -fsS --max-time 8 http://127.0.0.1:18080/health"]

    def assert_backup_failure(self, failure: str, stage: str, upload_calls: list[str], receiver: str = "capacity") -> None:
        result = self.run_backup(failure, receiver)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.decode().strip(), f"daily_backup_failed={stage}", self.calls())
        self.assertEqual((self.backups / "LAST_FAILURE").read_text(), f"{STAMP} backup failed at {stage}\n")
        self.assertEqual((self.backups / OLDER).read_bytes(), OLDER.encode())
        self.assertEqual([call for call in self.calls() if call.startswith("ssh ")], upload_calls)

    def test_upload_failure_preserves_previous_backups(self) -> None:
        self.assert_backup_failure("upload", "upload", ["ssh check scheduled-v1", "ssh upload scheduled-v1"])

    def test_invalid_confirmation_preserves_previous_backups(self) -> None:
        self.assert_backup_failure("confirm", "confirm", [
            "ssh check scheduled-v1", "ssh upload scheduled-v1", "ssh confirm scheduled-v1",
        ])

    def test_new_sender_uses_legacy_when_old_receiver_rejects_probe(self) -> None:
        result = self.run_backup(receiver="legacy")
        self.assertEqual(result.returncode, 0, self.calls())
        self.assertEqual([call for call in self.calls() if call.startswith("ssh ")], [
            "ssh check scheduled-v1", "ssh upload scheduled", "ssh confirm scheduled",
        ])

    def test_legacy_receipt_still_requires_five_gib(self) -> None:
        self.assert_backup_failure("low-receipt", "upload", ["ssh check scheduled-v1", "ssh upload scheduled"], "legacy")

    def test_capacity_receipt_requires_full_one_gib(self) -> None:
        self.assert_backup_failure("low-receipt", "upload", ["ssh check scheduled-v1", "ssh upload scheduled-v1"])

    def test_invalid_probe_never_triggers_an_upload(self) -> None:
        for receiver in ("unavailable", "malformed"):
            with self.subTest(receiver=receiver):
                self.assert_backup_failure("", "upload", ["ssh check scheduled-v1"], receiver)
                (self.backups / NAME).unlink()

    def test_local_archive_capacity_blocks_configuration_redis_dump_and_encryption(self) -> None:
        for stage in ("preflight", "config", "redis", "database", "encrypt"):
            with self.subTest(stage=stage):
                self.assert_backup_failure(stage, stage, [])
                self.assertFalse((self.backups / NAME).exists())
                self.assertFalse((self.fixture / "captured.tar").exists())

    def test_local_capacity_rechecked_before_confirming_remote_archive(self) -> None:
        self.assert_backup_failure("local-confirm", "confirm", ["ssh check scheduled-v1", "ssh upload scheduled-v1"])


class DailyWriteBudgetTest(unittest.TestCase):
    def test_stream_checks_remaining_allocations_before_writing_each_block(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8").split("python3 -I -B -c '\n", 1)[1].split("\n' ", 1)[0]
        unit, floor = 4096, 1073741824
        for filename in ("sub2api.dump", NAME):
            for insufficient in (False, True):
                with self.subTest(filename=filename, insufficient=insufficient):
                    payload = b"x" * (1024 * 1024 + 1)
                    output = io.BytesIO()
                    output.close = lambda: None
                    output_fd = 6
                    output.fileno = lambda: output_fd
                    free = [floor + 1024 * 1024, floor + unit - int(insufficient), floor]
                    # statvfs free space is an integral block count.
                    values = iter(free)
                    fake_os = SimpleNamespace(
                        fstat=lambda fd: SimpleNamespace(st_dev=7, st_size=output.tell(),
                                                        st_blocks=output.tell() // 512),
                        fstatvfs=lambda fd: SimpleNamespace(f_frsize=unit, f_bavail=next(values) // unit),
                        fsync=lambda fd: None,
                    )
                    fake_sys = SimpleNamespace(argv=["-c", filename, str(floor), "7", str(unit)],
                                               stdin=SimpleNamespace(buffer=io.BytesIO(payload)))
                    namespace = {"__builtins__": dict(vars(__import__("builtins")),
                                                       __import__=lambda name, *args: {"os": fake_os, "sys": fake_sys}[name]),
                                 "open": lambda *args, **kwargs: output}
                    if insufficient:
                        with self.assertRaises(SystemExit):
                            exec(compile(script, str(SCRIPT), "exec"), namespace)
                        self.assertEqual(len(output.getvalue()), 1024 * 1024)
                    else:
                        exec(compile(script, str(SCRIPT), "exec"), namespace)
                        self.assertEqual(output.getvalue(), payload)


if __name__ == "__main__":
    unittest.main()

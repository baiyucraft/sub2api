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
stat() {
  case "$1 $2" in
    '-c %u:%a') printf '0:700\n';;
    '-c %u:%a:%h') printf '0:600:1\n';;
    '-c %s') command stat "$@";;
    *) return 91;;
  esac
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
    'redis-check-rdb /tmp/sub2api-daily.ABC12345/dump.rdb')
      trace 'redis redis-check-rdb'
      ;;
    'rm -rf -- /tmp/sub2api-daily.ABC12345') trace 'redis cleanup';;
    'sh -c '*)
      local provided
      IFS= read -r provided && [[ $provided == fixture-password ]] || return 91
      shift 4
      case "$*" in
        PING) printf 'PONG\n';;
        'GET sched:v2:outbox:watermark') printf '12\n';;
        '--rdb /tmp/sub2api-daily.ABC12345/dump.rdb') trace 'redis snapshot';;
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
  [[ $# == 4 && $1 == -R && -f $2 && $3 == -o ]] || return 91
  cat > "$FIXTURE_ROOT/captured.tar" || return
  printf 'fixture ciphertext\n' > "$4"
}
ssh() {
  local action protocol name digest size extra
  read -r action protocol name digest size extra <<< "${!#}"
  trace "ssh $action $protocol"
  [[ $protocol == scheduled && -z $extra && $name == sub2api-20261215T123456Z.tar.age ]] || return 91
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
        printf 'OK confirm %s %064d %s 5368709120\n' "$name" 0 "$size"
        return
      fi
      ;;
    *) return 91;;
  esac
  printf 'OK %s %s %s %s 5368709120\n' "$action" "$name" "$digest" "$size"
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

    def run_backup(self, failure: str = "") -> subprocess.CompletedProcess:
        script = SCRIPT.read_text(encoding="utf-8")
        for path in ("/opt/sub2api", "/root/", "/etc/"):
            script = script.replace(path, '"$FIXTURE_ROOT"' + path)
        env = {name: value for name, value in os.environ.items()
               if name not in {"BASH_ENV", "ENV", "SHELLOPTS"} and not name.startswith("BASH_FUNC_")}
        env.update(FIXTURE_COMMIT=COMMIT, FIXTURE_FAILURE=failure)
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
            "ssh upload scheduled", *self.health_calls(), "ssh confirm scheduled", *self.health_calls(),
        ])

    def calls(self) -> list[str]:
        return [line for line in (self.fixture / "calls").read_text().splitlines() if line != "start"]

    @staticmethod
    def health_calls() -> list[str]:
        return ["docker inspect health", "systemctl is-active --quiet nginx",
                "curl -fsS --max-time 8 http://127.0.0.1:18080/health"]

    def assert_send_failure(self, stage: str, upload_calls: list[str]) -> None:
        result = self.run_backup(stage)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.decode().strip(), f"daily_backup_failed={stage}", self.calls())
        self.assertEqual((self.backups / "LAST_FAILURE").read_text(), f"{STAMP} backup failed at {stage}\n")
        self.assertEqual((self.backups / OLDER).read_bytes(), OLDER.encode())
        self.assertEqual([call for call in self.calls() if call.startswith("ssh ")], upload_calls)

    def test_upload_failure_preserves_previous_backups(self) -> None:
        self.assert_send_failure("upload", ["ssh upload scheduled"])

    def test_invalid_confirmation_preserves_previous_backups(self) -> None:
        self.assert_send_failure("confirm", ["ssh upload scheduled", "ssh confirm scheduled"])


if __name__ == "__main__":
    unittest.main()

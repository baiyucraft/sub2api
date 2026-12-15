import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


def _assert_required_capture(source, producer, assertion, failure):
    # The standalone assignment must propagate the producer status before its
    # adjacent check reads the same variable. CAPTURE is a regex backreference.
    assert "set -Eeuo pipefail\n" in source
    pattern = (r"(?m)^[ \t]*(?P<capture>[A-Za-z_]\w*)="
               + re.escape(producer + failure) + r"\n[ \t]*"
               + re.escape(assertion).replace("CAPTURE", r"(?P=capture)"))
    assert re.search(pattern, source), (producer, assertion, failure)


SCRIPT = Path(__file__).parents[2] / "release" / "backup-retention-clean.sh"
REFERENCE = Path(__file__).parents[3] / "references" / "backup-and-restore.md"


def test_backup_retention_script_has_fail_closed_contract() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "[[ $backup_root == /srv/sub2api-backups ]]" in text
    assert "retention_days=${RETENTION_DAYS:-15}" in text
    assert "minimum_keep_daily=${MINIMUM_KEEP_DAILY:-2}" in text
    assert "[[ $retention_days =~ ^[0-9]+$ && $retention_days -ge 1 ]]" in text
    assert "[[ $minimum_keep_daily =~ ^[0-9]+$ && $minimum_keep_daily -ge 1 ]]" in text
    assert "cutoff_epoch=$((now_epoch - retention_days * 86400))" in text
    assert 'date_input="${stamp:0:8} ${stamp:9:2}:${stamp:11:2}:${stamp:13:2}"' in text
    assert "printf '%s\\t%s\\t%s\\t%s\\t%s\\n'" in text
    assert "if (( index > minimum_keep_daily && artifact_epoch < cutoff_epoch )); then" in text
    assert "[[ -d $backup_root && ! -L $backup_root ]]" in text
    assert "[[ -f $promotion_lock && ! -L $promotion_lock" in text
    assert "[[ $plan_sha256 =~ ^[0-9a-f]{64}$ && $plan_sha256 == \"$plan_sha\" ]]" in text
    _assert_required_capture(text, '$(stat -c \'%h\' "$path")', '[[ -f $path && ! -L $path && ${CAPTURE} == 1 ]]', ' || exit $?')
    assert "(( free_after >= minimum_free_bytes ))" in text
    assert 'rm -rf -- "$backup_root' not in text
    assert 'rm -rf -- "$daily' not in text


@pytest.fixture
def retention_fixture(tmp_path):
    bash = shutil.which("bash")
    if os.name == "nt":
        git_bash = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        if git_bash.is_file():
            bash = str(git_bash)
    if not bash:
        pytest.skip("Bash is unavailable")

    daily = tmp_path / "daily"
    daily.mkdir()
    (tmp_path / ".release-promotion.lock").touch()
    (tmp_path / ".backup-retention.lock").touch()
    # The fixture uses its own root and supplies the observed production ownership
    # for lock files. File contents, hashes, timestamps, and deletion are real.
    stat_stub = r"""
stat() {
  case "$1:$2" in
    -c:%U:%G) printf 'backup:backup\n' ;;
    -c:%h:%U:%G) printf '1:backup:backup\n' ;;
    -c:%u:%g:%a:%h:%d:%i|-Lc:%u:%g:%a:%h:%d:%i)
      case "$4" in
        */.release-promotion.lock|*/fd/8) printf '0:0:640:1:1:1\n' ;;
        *) printf '0:0:644:1:1:2\n' ;;
      esac ;;
    *) command stat "$@" ;;
  esac
}
flock() {
  [[ $1 == -xn && ( $2 == 8 || $2 == 9 ) && $2 != "$TEST_LOCK_BUSY" ]]
}
"""
    source = SCRIPT.read_text(encoding="utf-8")
    scripts = tmp_path / "cleaner.sh"
    scripts.write_text(
        source.replace("/srv/sub2api-backups", tmp_path.as_posix())
        .replace("umask 077\n", "umask 077\n" + stat_stub),
        encoding="utf-8", newline="\n",
    )

    def pair(stamp, data):
        artifact = daily / f"sub2api-{stamp}.tar.age"
        artifact.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        artifact.with_suffix(".age.sha256").write_bytes(f"{digest}  {artifact.name}\n".encode())
        return artifact, digest

    def run(*args, name=None, digest=None, lock_busy=""):
        env = {**os.environ, "MINIMUM_FREE_BYTES": "0", "TEST_LOCK_BUSY": lock_busy}
        env.pop("VERIFIED_DAILY_NAME", None)
        env.pop("VERIFIED_DAILY_SHA256", None)
        env.pop("BACKUP_ROOT", None)
        if name is not None:
            env["VERIFIED_DAILY_NAME"] = name
        if digest is not None:
            env["VERIFIED_DAILY_SHA256"] = digest
        return subprocess.run(
            [bash, scripts.as_posix(), *args], env=env, text=True, capture_output=True, timeout=20,
        )

    return daily, pair, run


def test_verified_daily_cleanup_keeps_newest_pair_and_unrelated_files(retention_fixture):
    daily, pair, run = retention_fixture
    old, _ = pair("20261215T010000Z", b"old daily")
    new, digest = pair("20261215T020000Z", b"verified daily")
    unrelated = daily / "scratch.part"
    unrelated.write_bytes(b"upload in progress")
    release = daily.parent / "releases"
    release.mkdir()
    release_copy = release / old.name
    release_copy.write_bytes(old.read_bytes())
    data = dict(name=new.name, digest=digest)
    planned = run("dry-run", **data)
    assert planned.returncode == 0, planned.stderr
    fields = dict(line.split("=", 1) for line in planned.stdout.splitlines())
    assert fields["candidate_count"] == "2"
    assert int(fields["candidate_bytes"]) == old.stat().st_size + old.with_suffix(".age.sha256").stat().st_size
    assert fields["protected_name"] == new.name
    assert fields["protected_sha256"] == digest

    applied = run("apply", fields["plan_sha256"], **data)
    assert applied.returncode == 0, applied.stderr
    assert "cleanup_status=completed" in applied.stdout
    assert sorted(path.name for path in daily.iterdir()) == sorted(
        (new.name, new.name + ".sha256", unrelated.name)
    )
    assert release_copy.read_bytes() == b"old daily"


def test_verified_daily_cleanup_refuses_unverified_or_stale_plan(retention_fixture):
    daily, pair, run = retention_fixture
    old, old_digest = pair("20261215T010000Z", b"older")
    new, digest = pair("20261215T020000Z", b"newest")
    assert run("dry-run", name=old.name, digest=old_digest).returncode != 0
    assert run("dry-run", name=new.name).returncode != 0
    assert run("dry-run", name=new.name, digest=old_digest).returncode != 0
    for lock_fd in ("8", "9"):
        assert run("dry-run", name=new.name, digest=digest, lock_busy=lock_fd).returncode != 0

    planned = run("dry-run", name=new.name, digest=digest)
    assert planned.returncode == 0, planned.stderr
    plan_sha = dict(line.split("=", 1) for line in planned.stdout.splitlines())["plan_sha256"]
    # Both checksum representations are valid, but changing a protected
    # sidecar after planning invalidates this apply.
    new.with_suffix(".age.sha256").write_bytes(f"{digest} *{new.name}\n".encode())
    applied = run("apply", plan_sha, name=new.name, digest=digest)
    assert applied.returncode != 0
    assert len(list(daily.iterdir())) == 4


def test_backup_retention_reference_documents_protected_sets() -> None:
    text = REFERENCE.read_text(encoding="utf-8")
    assert "备份机容量清理合同" in text
    assert "默认清理文件名时间早于 15 天" in text
    assert "至少保留最新 1 组" in text
    assert "candidate" in text and "verified" in text and "profile 235" in text
    assert "plan_sha256" in text

import re
from pathlib import Path


def _assert_required_capture(source, producer, assertion, failure):
    # The standalone assignment must propagate the producer status before its
    # adjacent check reads the same variable. CAPTURE is a regex backreference.
    assert "set -Eeuo pipefail\n" in source
    pattern = (r"(?m)^[ \t]*(?P<capture>[A-Za-z_]\w*)="
               + re.escape(producer + failure) + r"\n[ \t]*"
               + re.escape(assertion).replace("CAPTURE", r"(?P=capture)"))
    assert re.search(pattern, source), (producer, assertion, failure)


SCRIPT = Path(__file__).parents[2] / "release" / "backup-host-space-clean.sh"
REFERENCE = Path(__file__).parents[3] / "references" / "backup-and-restore.md"
PITFALLS = Path(__file__).parents[3] / "references" / "known-pitfalls.md"


def test_backup_host_space_clean_has_bounded_journal_contract() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "[[ $backup_root == /srv/sub2api-backups ]]" in text
    assert "[[ $journal_root == /var/log/journal ]]" in text
    assert "journal_max_bytes=${JOURNAL_MAX_BYTES:-1073741824}" in text
    assert "minimum_free_bytes=1073741824" in text
    assert "required_free_bytes=$minimum_free_bytes" in text
    assert "UPLOAD_RESERVE_BYTES" not in text
    assert "[[ $backup_device == \"$journal_device\" ]]" in text
    assert "journalctl --rotate" in text
    assert 'journalctl --vacuum-size="$journal_max_bytes"' in text
    assert 'raw_log="$log_dir/backup-host-space-clean.raw.log"' in text
    assert '} >>"$raw_log" 2>&1' in text
    _assert_required_capture(text, '$(stat -c \'%u:%g:%a\' "$raw_log")', '[[ ${CAPTURE} == 0:0:600 ]]', ' || exit $?')
    assert "(( free_after >= required_free_bytes ))" in text
    assert "rm -rf" not in text
    assert "find \"$backup_root\"" not in text


def test_backup_host_space_clean_binds_apply_to_plan() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "schema=backup-host-space-clean-v2" in text
    assert '[[ $plan_sha256 =~ ^[0-9a-f]{64}$ && $plan_sha256 == "$plan_sha" ]]' in text
    assert 'flock -n 8' in text
    assert 'flock -n 7' in text
    assert 'flock -n 9' in text


def test_backup_host_cleanup_is_documented() -> None:
    reference = REFERENCE.read_text(encoding="utf-8")
    pitfalls = PITFALLS.read_text(encoding="utf-8")
    assert "备份机宿主日志清理合同" in reference
    assert "backup-host-space-clean.sh" in reference
    assert "1073741824" in reference
    assert "上传前空间只贴着 5 GiB" in pitfalls

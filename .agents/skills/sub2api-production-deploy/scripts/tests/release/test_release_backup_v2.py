"""Release-v2 backup. Use the signed scripts' shell sections with inert capture and SSH."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
from release import production

ASSETS = SCRIPTS / 'maintenance/release'
BASH = 'C:/Program Files/Git/bin/bash.exe' if os.name == 'nt' else shutil.which('bash')
ID = '299-aaaaaaaaaaaa-1-bbbbbbbb'
pytestmark = pytest.mark.skipif(not BASH or not Path(BASH).is_file(), reason='Bash required')


def shell(root, program, case):
    env = {k: v for k, v in os.environ.items() if k in ('SYSTEMROOT', 'SystemRoot', 'WINDIR', 'COMSPEC')}
    env.update(PATH=os.defpath, HOME=str(root), TMPDIR=str(root), LC_ALL='C')
    return subprocess.run([BASH, '--noprofile', '--norc', '-s', '--', case],
                          input=program, cwd=root, env=env, text=True, capture_output=True, timeout=60)


# Keep all release paths inside the pytest directory. No project or user config
# is sourced. Run real tar, checksums, byte comparison, receipts and retries.
STUBS = r'''
set -Eeuo pipefail
PATH=/usr/bin:/bin
case_name=$1
release_id=299-aaaaaaaaaaaa-1-bbbbbbbb
RELEASE_DIR=/opt/sub2api/releases/$release_id
BACKUP_ATTEMPT_ID=$release_id-1
RELEASE_TRANSPORT_V2=1 RELEASE_LOCK_HELD=true RELEASE_STATE_DEVICE=1 RELEASE_STATE_UNIT=4096 RELEASE_CAPTURE_BYTES=65536
RELEASE_MINIMUM_FREE_BYTES=1073741824 RELEASE_NEXT_DAILY_BYTES=100 RELEASE_PRODUCTION_FLOOR=1073741824
BACKUP_UPLOAD_USER=fake BACKUP_UPLOAD_HOST=fixture.invalid BACKUP_UPLOAD_PORT=22 BACKUP_UPLOAD_KEY=/fixture
manifest_schema=2 deployment_mode=downtime active_claim=fixture candidate_image_id=candidate
state_dir=$PWD/state
AGE_RECIPIENT_FILE=$PWD/recipient
if [[ ! -e state ]]; then
  mkdir state
  printf 'old\n' > state/pre-image-id
  (cd state && sha256sum pre-image-id > SHA256SUMS)
  printf 'fixture\n' > recipient
fi
if [[ $case_name == occupied ]]; then printf 'keep\n' > state/recovery-point.age; fi
jq() { printf '1\n'; }
release_redis_password() { printf 'fixture\n'; }
assert_downtime_online() { :; }
stat() {
  if [[ $1 == -f ]]; then
    if [[ $case_name == shifted ]]; then printf '8192\n'; else printf '4096\n'; fi
    return
  fi
  if [[ $1 == -Lc && $2 == %d ]]; then printf '1\n'; return; fi
  case $2 in
    %u:%g:%a) printf '0:0:700\n' ;;
    %u:%g:%a:%h)
      if [[ ${3##*/} == backup-* ]]; then printf '0:0:400:1\n'; else printf '0:0:600:1\n'; fi ;;
    *) command stat "$@" ;;
  esac
}
df() {
  local free=999999999999
  if [[ $case_name == space && -e state/recovery-point.age ]]; then free=$((RELEASE_PRODUCTION_FLOOR - 1)); fi
  if [[ $case_name == short ]]; then free=$((1073741824 + RELEASE_CAPTURE_BYTES - 1)); fi
  printf 'fixture\nfs 1 1 %s\n' "$free"
}
sync() { :; }
python3() {
  [[ $1 == -I && $2 == -B && $3 == -c && $4 == *time.monotonic_ns* ]] || return 93
  if [[ -f fixture-ms ]]; then cat fixture-ms; else printf '1000\n'; fi
}
timeout() {
  [[ $1 == --signal=KILL && $2 =~ ^[1-9][0-9]{0,3}s$ && $3 == ssh ]] || return 92
  printf '%s\n' "${2%s}" >> limits
  if [[ $case_name == real_timeout && -f checks ]]; then
    [[ $2 == 1s && -x $PWD/fake-bin/ssh ]] || return 94
    command timeout "$1" "$2" "$PWD/fake-bin/ssh" "${@:4}"
    return $?
  fi
  shift 2
  "$@"
}
sleep() {
  printf '%s\n' "$1" >> delays
  if [[ $case_name == late_sleep ]]; then printf '2402000\n' > fixture-ms; return; fi
  local now=1000
  if [[ -f fixture-ms ]]; then now=$(<fixture-ms); fi
  printf '%s\n' "$(( now + $1 * 1000 ))" > fixture-ms
}
age() {
  [[ ! -e $work && -s $plain && $1 == -R && $3 == "$plain" ]] || return 1
  printf 'once\n' >> encryptions
  if [[ $case_name == encrypt ]]; then return 91; fi
  printf 'inert:'; command cat "$plain"
}
tar() {
  if [[ $case_name == omitted && $1 == -C ]]; then
    command tar -C "$work" --exclude='./metadata/outbox.txt' -cf - .
  else
    command tar "$@"
  fi
}
ssh() {
  local command=${!#}
  if [[ $command == "check release-v2 $release_id 1073741824 100" ]]; then
    printf 'check\n' >> checks
    if [[ $case_name == real_timeout ]]; then printf '2340000\n' > fixture-ms; fi
    [[ $case_name != refused ]] || return 13
    printf 'READY release-v2 %s %s\n' "$release_id" "$fixture_helper"
    return
  fi
  read -r op protocol rid name digest size floor daily <<<"$command"
  [[ $op == upload && $protocol == release-v2 && $rid == "$release_id" &&
      $floor == 1073741824 && $daily == "$size" && $size -gt 100 ]] || return 2
  actual=$(sha256sum) || return 3
  [[ ${actual%% *} == "$digest" && $(command stat -c %s state/recovery-point.age) == "$size" ]] || return 4
  printf '%s\n' "$command" >> sends
  case "$case_name" in
    expire) printf '2402000\n' > fixture-ms; return 255 ;;
    late_ack) printf '2402000\n' > fixture-ms ;;
    late_sleep) return 255 ;;
    barely) printf '2336000\n' > fixture-ms; return 255 ;;
    timeout124) return 124 ;;
    timeout137) return 137 ;;
    lost) if [[ $(wc -l < sends) -lt 3 ]]; then return 255; fi ;;
    drift) printf x >> state/recovery-point.age; return 1 ;;
    recipient) printf x >> recipient; return 1 ;;
    bad_ack) printf 'OK %s %s\n\n' "$name" "$digest"; return ;;
    fail) return 1 ;;
  esac
  printf 'OK %s %s\n' "$name" "$digest"
}
'''

CAPTURE = r'''
printf 'once\n' >> captures
traffic_field=traffic_preserved
mkdir "$work/metadata" "$work/config"
printf 'synthetic file\n' > "$work/config/with space"
watermark_before=42 watermark_after=43 bounds='40|44'
printf '42|43|40\n' > "$work/metadata/outbox.txt"
if [[ $case_name == watermark ]]; then watermark_after=44; fi
redis_started_at=$timestamp postgres_snapshot_at=$timestamp files_copied_at=$timestamp
printf 'release_id=%s\ncandidate_image_id=candidate\npre_switch_image_id=old\ntraffic_preserved=true\nredis_backup_mode=rdb\n' "$release_id" > "$work/metadata/manifest.txt"
online_snapshot_metadata >> "$work/metadata/manifest.txt"
'''


def actual_backup():
    source = (ASSETS / 'backup.sh').read_text(encoding='utf-8')
    upload = (ASSETS / 'backup-upload.sh').read_text(encoding='utf-8')
    downtime = (ASSETS / 'downtime.sh').read_text(encoding='utf-8')
    metadata = downtime[downtime.index('online_snapshot_metadata()'):downtime.index('assert_online_backup_receipt()')]
    start = source[:source.index('source /opt/')]
    setup = source[source.index('# A release is captured'):source.index('cd "$deploy_dir"')]
    end = source[source.index('(cd "$work" && find . -type f !'):]
    helper = hashlib.sha256((SCRIPTS / 'daily/release_transport.py').read_bytes()).hexdigest()
    return STUBS + f'fixture_helper={helper}\n' + upload + metadata + start + setup + CAPTURE + end


def count(root, name):
    file = root / name
    return len(file.read_text().splitlines()) if file.exists() else 0


@pytest.mark.parametrize('case', ['ok', 'lost'])
def test_one_seal_ack_replay_and_terminal_closure(tmp_path, case):
    result = shell(tmp_path, actual_backup(), case)
    assert result.returncode == 0, result.stderr
    state = tmp_path / 'state'
    values = dict(x.split('=', 1) for x in result.stdout.splitlines())
    assert count(tmp_path, 'checks') == count(tmp_path, 'captures') == count(tmp_path, 'encryptions') == 1
    attempts = 3 if case == 'lost' else 1
    assert count(tmp_path, 'sends') == attempts
    assert len(set((tmp_path / 'sends').read_text().splitlines())) == 1
    assert values.pop('backup_transfer_attempt') == str(attempts)
    assert int(values.pop('recovery_extract_bytes')) >= 7 * 4096
    assert int(values.pop('recovery_tar_size')) == (state / 'recovery-point.tar').stat().st_size
    assert values['backup_attempt_id'] == ID + '-1'
    assert values['artifact'] == 'sub2api-' + ID + '-' + values['transport_artifact'].removeprefix('sub2api-')
    assert production.online_receipt(ID, values) == values
    promoted = dict(values, release_sha256=values['artifact_sha256'], backup_promotion='verified', release_artifact=ID)
    assert production.promoted_receipt_sha(ID, promoted) == hashlib.sha256((state / 'backup-result').read_bytes()).hexdigest()
    if case == 'lost':
        assert (tmp_path / 'delays').read_text().splitlines() == ['5', '15']
        assert (tmp_path / 'limits').read_text().splitlines() == ['2340', '2340', '2335', '2320']
    assert not (state / '.backup-work').exists()
    assert not (tmp_path / 'automated').exists()
    assert len(list(tmp_path.rglob('*.age'))) == len(list(tmp_path.rglob('*.tar'))) == 1
    assert not list(state.glob('*.tmp'))
    # Production command reply lost: re-read the two committed receipts only.
    reconcile = STUBS + '\nstate=$state_dir\n' + production.TRANSFER_RECONCILE + ' && cat "$state/backup-result"'
    observed = shell(tmp_path, reconcile, 'recover')
    assert observed.returncode == 0, observed.stderr
    assert sorted(observed.stdout.splitlines()) == sorted(result.stdout.splitlines())
    # A valid digest for the wrong member cannot stand in for the tar checksum.
    sidecar = state / 'recovery-point.tar.sha256'
    original = sidecar.read_bytes()
    sidecar.write_bytes((state / 'recovery-point.age.sha256').read_bytes())
    assert shell(tmp_path, reconcile, 'recover').returncode != 0
    sidecar.write_bytes(original)
    assert shell(tmp_path, actual_backup(), case).returncode != 0
    assert count(tmp_path, 'captures') == count(tmp_path, 'checks') == 1
    cleanup = (ASSETS / 'cleanup-state.sh').read_text(encoding='utf-8')
    block = cleanup[cleanup.index('    retained=()'):cleanup.index('    state_cleanup=recovery_point_preserved')]
    assert shell(tmp_path, STUBS + block, 'cleanup').returncode == 0
    assert {p.name for p in state.iterdir()} == {'recovery-point.age', 'recovery-point.age.sha256',
                                                  'pre-image-id', 'backup-result', 'backup-result.sha256'}


@pytest.mark.parametrize('case,checks,captures,encryptions,sends', [
    ('refused', 1, 0, 0, 0), ('occupied', 0, 0, 0, 0), ('shifted', 0, 0, 0, 0), ('short', 0, 0, 0, 0), ('omitted', 1, 1, 0, 0),
    ('watermark', 1, 1, 0, 0), ('encrypt', 1, 1, 1, 0), ('fail', 1, 1, 1, 3), ('bad_ack', 1, 1, 1, 3),
    ('drift', 1, 1, 1, 1), ('recipient', 1, 1, 1, 1), ('space', 1, 1, 1, 0),
])
def test_no_regeneration_or_false_commit(tmp_path, case, checks, captures, encryptions, sends):
    result = shell(tmp_path, actual_backup(), case)
    assert result.returncode and not result.stdout, result
    assert [count(tmp_path, n) for n in ('checks', 'captures', 'encryptions', 'sends')] == [
        checks, captures, encryptions, sends], result.stderr
    state = tmp_path / 'state'
    assert not (state / 'backup-result.sha256').exists()
    if case == 'occupied':
        assert (state / 'recovery-point.age').read_bytes() == b'keep\n'
    if case in ('omitted', 'watermark'):
        assert (state / '.backup-work/metadata/outbox.txt').is_file()
    if encryptions:
        assert (state / 'recovery-point.tar').is_file()
        assert (state / 'backup-failure').read_text().startswith('attempt_id=' + ID + '-1\n')
    if sends:
        assert (state / 'recovery-point.age').is_file()
        assert not (state / '.backup-work').exists()


@pytest.mark.parametrize('case,code,delays', [
    ('expire', 124, 0), ('late_ack', 124, 0), ('late_sleep', 124, 1), ('barely', 124, 0),
    ('timeout124', 124, 0), ('timeout137', 137, 0),
])
def test_one_deadline_and_unmasked_timeout(tmp_path, case, code, delays):
    result = shell(tmp_path, actual_backup(), case)
    assert result.returncode == code and not result.stdout, result
    assert [count(tmp_path, n) for n in ('checks', 'captures', 'encryptions', 'sends', 'delays')] == [
        1, 1, 1, 1, delays]
    state = tmp_path / 'state'
    assert (state / 'recovery-point.age').stat().st_size > 0
    assert (state / 'recovery-point.tar').stat().st_size > 0
    assert not (state / 'backup-result.sha256').exists()
    assert f'exit_code={code}' in (state / 'backup-failure').read_text()


def test_native_gnu_timeout_preserves_the_only_sealed_artifact(tmp_path):
    # Only the synthetic SSH executable is killed. No actual connection or key access.
    binary = tmp_path / 'fake-bin' / 'ssh'
    binary.parent.mkdir()
    binary.write_bytes(b'#!/usr/bin/env bash\nprintf "start\\n" >> real-sends\nexec /usr/bin/sleep 20\n')
    binary.chmod(0o700)
    result = shell(tmp_path, actual_backup(), 'real_timeout')
    assert result.returncode in (124, 137) and not result.stdout, result
    assert count(tmp_path, 'real-sends') == 1 and not count(tmp_path, 'delays')
    assert (tmp_path / 'limits').read_text().splitlines() == ['2340', '1']
    state = tmp_path / 'state'
    assert (state / 'recovery-point.age').is_file() and (state / 'recovery-point.tar').is_file()
    assert not (state / 'backup-result.sha256').exists()
    assert f'exit_code={result.returncode}' in (state / 'backup-failure').read_text()

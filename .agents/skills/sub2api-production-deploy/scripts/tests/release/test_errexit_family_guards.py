from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from vm_errexit_family_integration import ROOT, shell_function


@pytest.fixture
def bash():
    bundled = Path('C:/Program Files/Git/bin/bash.exe')
    value = str(bundled) if bundled.is_file() else shutil.which('bash')
    if not value:
        pytest.skip('Bash is required for actual shell fault injection')
    return value


@pytest.mark.parametrize('failure', ['idle', 'marker', 'services', 'inspect', 'remove', 'list', 'retained', 'none'])
def test_image_removal_formal_entry_propagates_failure(bash, failure):
    source = (ROOT / 'release/production-space-clean.sh').read_text()
    function = shell_function(source, 'remove_image_candidates')
    start = source.index('if [[ $mode == apply ]]; then\n  [[ $plan_sha256 ==')
    end = source.index('\nif [[ $mode == apply ]]; then\n  write_candidate_archive_records', start)
    guards = '\n'.join('assert_release_' + name + '() { ' + ('return 70;' if failure == name else ':;') + ' }' for name in ('idle', 'marker'))
    script = '''set -Eeuo pipefail
work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
mode=apply; plan_sha256=x; expected_plan_sha256=x; build_cache_records_before=0; capture_candidate_count=0
remove_candidate_archives() { printf '0 0\n'; }
list_image_candidates() { printf 'sha256:fixture\n'; }
write_protected_images() { :; }
assert_release_identity() { :; }
'''+guards+'\nassert_services() { '+('return 70;' if failure=='services' else ':;')+' }\n'+'''
docker() {
  case "$1 $2" in
    'image inspect') [[ $failure != inspect ]] || return 70; printf 'sub2api:273-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n' ;;
    'image rm') [[ $failure != remove ]] || return 70; printf 'mutation=true\n' >&2 ;;
    'image ls') [[ $failure != list ]] || return 70; [[ $failure != retained ]] || printf 'sha256:fixture\n' ;;
    *) return 97 ;;
  esac
}
'''.replace('$failure', failure)+'\n'+function+'\n'+source[start:end]+"\nprintf 'success=true\\n'\n"
    result = subprocess.run([bash, '-c', script], capture_output=True, text=True, timeout=15)
    assert (result.returncode == 0) == (failure == 'none')
    assert ('success=true' in result.stdout) == (failure == 'none')
    if failure in ('idle', 'marker', 'services', 'inspect'):
        assert 'mutation=true' not in result.stderr


def test_process_collection_failure_returns_unknown(bash):
    source = (ROOT / 'maintenance/release/context.sh').read_text()
    functions = '\n'.join(shell_function(source, name) for name in ('nginx_draining_worker_count', 'wait_for_application_drain'))
    script = 'set -Eeuo pipefail\nps() { return 70; }\ndocker() { return 0; }\napplication_connection_count() { printf "0\\n"; }\n'+functions+'\nvalue=$(wait_for_application_drain fixture 0)\n[[ $value == unknown ]]'
    assert subprocess.run([bash, '-c', script], capture_output=True, timeout=15).returncode == 0


@pytest.mark.parametrize("failure", ["checksum", "capture", "none"])
def test_capture_apply_is_plan_bound_and_stops_other_cleanup(bash, failure):
    source = (ROOT / "release/production-space-clean.sh").read_text()
    start = source.index('if [[ $mode == apply ]]; then\n  [[ $plan_sha256 ==')
    end = source.index('\nif [[ $mode == apply ]]; then\n  write_candidate_archive_records', start)
    fixture = r"""
set -Eeuo pipefail
work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
mode=apply
plan_sha256=x
expected_plan_sha256=x
capture_input=/tmp/capture-input.jsonl
capture_helper=fixture.py
capture_plan="$work_dir/capture-plan.jsonl"
capture_candidate_count=1
capture_candidate_bytes=42
build_cache_records_before=0
assert_release_idle() { :; }
assert_release_marker() { :; }
assert_release_identity() { :; }
assert_services() { :; }
python3() {
  printf 'capture_attempted\n' >&2
  [[ $failure != capture ]] || return 70
  printf '1 42\n'
}
remove_candidate_archives() { printf 'archive_attempted\n' >&2; printf '0 0\n'; }
remove_image_candidates() { printf '0\n'; }
[[ $failure != checksum ]] || expected_plan_sha256=drifted
""".replace("$failure", failure)
    result = subprocess.run([bash, "-c", fixture + source[start:end]], capture_output=True,
                            text=True, timeout=15)
    assert (result.returncode == 0) == (failure == "none")
    assert ("capture_attempted" in result.stderr) == (failure != "checksum")
    assert ("archive_attempted" in result.stderr) == (failure == "none")


@pytest.mark.parametrize("failure", ["none", "services", "replaced"])
def test_candidate_archive_inventory_includes_all_release_locations(bash, failure):
    source = (ROOT / 'release/production-space-clean.sh').read_text()
    functions = '\n'.join(shell_function(source, name) for name in (
        'write_candidate_archive_records', 'verify_consumed_archive_owner', 'recovered_archive_receipt',
        'verify_recovered_archive_claim', 'select_candidate_archive_sets', 'remove_candidate_archives',
    ))
    fixture = r"""
set -Eeuo pipefail
work_dir=$(mktemp -d)
release_root="$work_dir/releases"
state_root="$work_dir/release-state"
release_id=199-aaaaaaaaaaaa-1-deadbeef
protected_recovery_release=-
candidate="$release_root/199-aaaaaaaaaaaa-2-deadbeef/.consumed/candidate.tar.gz"
trap 'if [[ -f $candidate ]]; then printf "archive_retained\n" >&2; fi; rm -rf -- "$work_dir"' EXIT
candidate_archive_records="$work_dir/archive-records"
candidate_archive_sorted="$work_dir/archive-sorted"
candidate_archive_candidates="$work_dir/archive-candidates"
candidate_archive_min_count=3
candidate_archive_cutoff_epoch=2
assert_release_idle() { :; }
assert_release_marker() { :; }
assert_services() { [[ $failure != services ]]; :; }
for sequence in 1 2 3 4 5; do
  mkdir -p "$release_root/199-aaaaaaaaaaaa-$sequence-deadbeef/.consumed"
  printf archive > "$release_root/199-aaaaaaaaaaaa-$sequence-deadbeef/.consumed/candidate.tar.gz"
done
touch -d @1 "$candidate"
recovered="$release_root/199-aaaaaaaaaaaa-6-deadbeef/.recovered"
mkdir -p "$recovered"
printf recovered > "$recovered/candidate.tar.gz"
printf staged > "$release_root/199-aaaaaaaaaaaa-6-deadbeef/candidate.tar.gz"
touch -d @1 "$recovered/candidate.tar.gz" "$release_root/199-aaaaaaaaaaaa-6-deadbeef/candidate.tar.gz"
write_candidate_archive_records
select_candidate_archive_sets "$candidate_archive_cutoff_epoch"
[[ $(wc -l < "$candidate_archive_records") == 7 ]]
[[ $(wc -l < "$candidate_archive_candidates") == 1 ]]
if [[ $failure == replaced ]]; then
  mv "$candidate" "$work_dir/original"
  printf archive > "$candidate"
  touch -d @1 "$candidate"
fi
remove_candidate_archives > "$work_dir/removed-archives"
[[ $(< "$work_dir/removed-archives") == $'1\t7' ]]
[[ -f $recovered/candidate.tar.gz ]]
[[ -f $release_root/199-aaaaaaaaaaaa-6-deadbeef/candidate.tar.gz ]]
""".replace("$failure", failure)
    result = subprocess.run([bash, "-s"], input=functions + "\n" + fixture,
                            capture_output=True, text=True, timeout=15)
    assert (result.returncode == 0) == (failure == "none"), result.stderr
    assert ("archive_retained" in result.stderr) == (failure != "none")


@pytest.mark.parametrize("failure", ["none", "proof_drift", "archive_drift", "receipt_conflict", "sync", "retry"])
def test_recovered_archive_requires_verified_and_durable_receipt(bash, failure):
    source = (ROOT / "release/production-space-clean.sh").read_text()
    functions = "\n".join(shell_function(source, name) for name in (
        "write_candidate_archive_records", "select_candidate_archive_sets", "remove_candidate_archives",
        "verify_recovered_archive_claim", "publish_recovered_archive_receipt",
    ))
    fixture = r"""
set -Eeuo pipefail
failure=$1
work_dir=$(mktemp -d)
release_root="$work_dir/releases"
release_id=199-aaaaaaaaaaaa-1-deadbeef
recovered="$release_root/199-aaaaaaaaaaaa-2-deadbeef/.recovered"
archive="$recovered/candidate.tar.gz"
receipt_path="$recovered/candidate-archive-retired.json"
observe_files() {
  if [[ -e $archive ]]; then printf 'archive_present\n' >&2; fi
  if [[ -e $receipt_path ]]; then printf 'receipt_present\n' >&2; fi
  command rm -rf -- "$work_dir"
}
trap observe_files EXIT
candidate_archive_records="$work_dir/archive-records"
candidate_archive_sorted="$work_dir/archive-sorted"
candidate_archive_candidates="$work_dir/archive-candidates"
candidate_archive_min_count=3
candidate_archive_cutoff_epoch=2
assert_release_idle() { :; }
assert_release_marker() { :; }
assert_services() { :; }
recovered_archive_receipt() { printf '{"fixture":"%s"}\n' "$receipt_identity"; }
stat() {
  if [[ $* == *'%u:%g:%a:%h'* && ${!#} == "$receipt_path" ]]; then
    printf '0:0:400:1\n'
  else
    command stat "$@"
  fi
}
sync() {
  if [[ $failure == sync ]]; then return 71; fi
}
rm() {
  if [[ ${!#} == "$archive" ]]; then
    [[ $(< "$receipt_path") == '{"fixture":"verified"}' ]] || return 72
    if [[ $failure == retry && ! -e $work_dir/interrupted ]]; then
      touch "$work_dir/interrupted"
      return 73
    fi
  fi
  command rm "$@"
}
mkdir -p "$recovered/assets"
printf archive > "$archive"
printf fixture > "$recovered/gate.json"
printf fixture > "$recovered/gate.sig"
printf fixture > "$recovered/assets/test.sh"
(cd "$recovered" && sha256sum --text gate.json gate.sig assets/test.sh candidate.tar.gz > CLAIM_SHA256SUMS)
touch -d @1 "$archive"
receipt_identity=verified
if [[ $failure == receipt_conflict ]]; then printf 'foreign\n' > "$receipt_path"; fi
write_candidate_archive_records
select_candidate_archive_sets "$candidate_archive_cutoff_epoch"
[[ $(wc -l < "$candidate_archive_candidates") == 1 ]]
if [[ $failure != receipt_conflict ]]; then [[ ! -e $receipt_path ]]; fi
if [[ $failure == proof_drift ]]; then receipt_identity=changed; fi
if [[ $failure == archive_drift ]]; then printf forgery > "$archive"; fi
if [[ $failure == retry ]]; then
  set +e
  remove_candidate_archives > "$work_dir/interrupted-result"
  status=$?
  set -e
  [[ $status != 0 && -f $archive && -f $receipt_path ]]
fi
remove_candidate_archives > "$work_dir/result"
[[ $(< "$work_dir/result") == $'1\t7' ]]
for evidence in gate.json gate.sig assets/test.sh CLAIM_SHA256SUMS; do
  [[ -f $recovered/$evidence ]]
done
write_candidate_archive_records
select_candidate_archive_sets "$candidate_archive_cutoff_epoch"
[[ ! -s $candidate_archive_candidates ]]
"""
    result = subprocess.run([bash, "-s", "--", failure], input=functions + "\n" + fixture,
                            capture_output=True, text=True, timeout=15)
    removed = failure in {"none", "retry"}
    assert (result.returncode == 0) == removed, result.stderr
    assert ("archive_present" in result.stderr) != removed
    assert ("receipt_present" in result.stderr) == (removed or failure == "receipt_conflict")


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or getattr(os, "geteuid", lambda: 1)() != 0
    or shutil.which("jq") is None or shutil.which("openssl") is None,
    reason="real owner metadata, jq, and OpenSSL are required",
)
def test_recovered_archive_proof_checks_signed_gate_and_terminal_state(bash):
    source = (ROOT / "release/production-space-clean.sh").read_text()
    functions = "\n".join(shell_function(source, name) for name in (
        "file_sha256", "recovered_archive_receipt", "verify_recovered_archive_claim",
    )).replace(
        "/opt/sub2api-release-trust/vm-gate-ed25519.pub", '"$work_dir/trust.pub"',
    )
    fixture = r"""
set -Eeuo pipefail
work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
release_root="$work_dir/releases"
state_root="$work_dir/release-state"
release=290-aaaaaaaaaaaa-2-deadbeef
parent="$release_root/$release"
recovered="$parent/.recovered"
cutoff=86400
protected_recovery_release=-
expected_current_image=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
pre_switch_image=sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
image=sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
running_candidate=
docker() { printf '%s\n' "$running_candidate"; }
mkdir -m 700 -p "$recovered/assets" "$state_root"
chmod 700 "$release_root" "$parent" "$recovered"
printf '%s\n' archive > "$recovered/candidate.tar.gz"
archive_sha=$(file_sha256 "$recovered/candidate.tar.gz")
jq -cnS --arg release "$release" --arg archive_sha "$archive_sha" --arg image "$image" \
  '{manifest:{schema:2,profile:"290",release_id:$release},evidence:{candidate_size:8,candidate_archive_sha256:$archive_sha,candidate_image_id:$image}}' \
  > "$recovered/gate.json"
openssl genpkey -algorithm ED25519 -out "$work_dir/test.key"
openssl pkey -in "$work_dir/test.key" -pubout -out "$work_dir/trust.pub"
openssl pkeyutl -sign -inkey "$work_dir/test.key" -rawin -in "$recovered/gate.json" -out "$recovered/gate.sig"
printf 'release_id=%s\nrecovered_at=1970-01-01T00:01:04Z\n' "$release" > "$recovered/marker"
printf 'release_id=%s\n' "$release" > "$recovered/release_id"
printf 'cleaned_at=1970-01-01T00:01:03Z\n' > "$recovered/plaintext-cleaned"
printf '#!/bin/sh\ntrue\n' > "$recovered/assets/test.sh"
(cd "$recovered" && sha256sum --text gate.json gate.sig assets/test.sh candidate.tar.gz > CLAIM_SHA256SUMS)
chmod 400 "$recovered/"{gate.json,gate.sig,marker,release_id,plaintext-cleaned,CLAIM_SHA256SUMS}
verify_recovered_archive_claim "$recovered"
if protected_recovery_release=$release recovered_archive_receipt "$release" 8 "$cutoff"; then exit 1; fi
if expected_current_image=$image recovered_archive_receipt "$release" 8 "$cutoff"; then exit 1; fi
if running_candidate="sub2api-candidate-$release" recovered_archive_receipt "$release" 8 "$cutoff"; then exit 1; fi
if recovered_archive_receipt "$release" 8 60; then exit 1; fi
if recovered_archive_receipt "$release" 7 "$cutoff"; then exit 1; fi
mkdir -p "$state_root/$release"
touch "$state_root/$release/recovery-point.tar"
if recovered_archive_receipt "$release" 8 "$cutoff"; then exit 1; fi
rm "$state_root/$release/recovery-point.tar"
mkdir "$parent/recovery-checkpoints"
if recovered_archive_receipt "$release" 8 "$cutoff"; then exit 1; fi
rmdir "$parent/recovery-checkpoints"
cp "$recovered/gate.sig" "$work_dir/original-sig"
rm "$recovered/gate.sig"
printf 'wrong signature\n' > "$recovered/gate.sig"
chmod 400 "$recovered/gate.sig"
if recovered_archive_receipt "$release" 8 "$cutoff"; then exit 1; fi
mv -f "$work_dir/original-sig" "$recovered/gate.sig"
chmod 400 "$recovered/gate.sig"
recovered_archive_receipt "$release" 8 "$cutoff"
"""
    result = subprocess.run([bash, "-s"], input=functions + "\n" + fixture,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["release_id"] == "290-aaaaaaaaaaaa-2-deadbeef"
    assert receipt["schema"] == 1
    assert set(receipt) >= {"claim_sha256", "candidate_archive_sha256", "recovery_marker_sha256"}


@pytest.mark.parametrize('result,expected', [(70, False), (0, True)])
def test_log_collection_status_is_required(bash, result, expected):
    function = shell_function((ROOT / 'maintenance/release/context.sh').read_text(), 'critical_startup_log_count')
    script = f'set -Eeuo pipefail\ndocker() {{ printf "startup ready\\n"; return {result}; }}\n'+function+'\nvalue=$(critical_startup_log_count fixture 5m)\n[[ $value == 0 ]]\nprintf "success=true\\n"'
    outcome = subprocess.run([bash, '-c', script], capture_output=True, text=True, timeout=15)
    assert (outcome.returncode == 0) == expected
    assert ('success=true' in outcome.stdout) == expected


def test_production_cleaner_required_producers_cannot_hide_nonzero(bash):
    source = (ROOT / 'release/production-space-clean.sh').read_text()
    captures = re.findall(r'^\s*required_value=\$\(.*\)(?: \|\| return 1)?$', source, re.M)
    assert len(captures) >= 15
    stubs = '\n'.join(name+'() { printf "expected-output\\n"; return 70; }' for name in ('ps','awk','tr','docker','systemctl','curl','stat'))
    for capture in captures:
        script='set -Eeuo pipefail\nactive_container=fixture; pre_switch_image=fixture; active_port=18080; release_state_dir=/tmp; path=/tmp\n'+stubs+'\ncapture() {\n'+capture+'\n}\ncapture\nprintf "unsafe=true\\n"\n'
        outcome=subprocess.run([bash,'-c',script],capture_output=True,text=True,timeout=15)
        assert outcome.returncode != 0
        assert 'unsafe=true' not in outcome.stdout


def test_protected_image_pipeline_rejects_partial_container_inventory(bash):
    source = (ROOT / 'release/production-space-clean.sh').read_text()
    functions = '\n'.join(shell_function(source,name) for name in ('write_container_images','write_protected_images'))
    script='set -Eeuo pipefail\nexpected_current_image=current; pre_switch_image=previous\ndocker() { printf "partial-image\\n"; return 70; }\n'+functions+'\nwrite_protected_images | sort\nprintf "unsafe=true\\n"\n'
    outcome=subprocess.run([bash,'-c',script],capture_output=True,text=True,timeout=15)
    assert outcome.returncode != 0
    assert 'unsafe=true' not in outcome.stdout

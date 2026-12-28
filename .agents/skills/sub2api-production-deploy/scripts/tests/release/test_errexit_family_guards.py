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


@pytest.mark.parametrize('failure', ['idle', 'marker', 'services', 'inspect', 'tag_drift', 'remove', 'list', 'retained', 'none'])
def test_image_removal_formal_entry_propagates_failure(bash, failure):
    source = (ROOT / 'release/production-space-clean.sh').read_text()
    function = '\n'.join(shell_function(source, name) for name in ('read_image_tags', 'remove_image_candidates'))
    start = source.index('if [[ $mode == apply ]]; then\n  [[ $plan_sha256 ==')
    end = source.index('\nif [[ $mode == apply ]]; then\n  write_candidate_archive_records', start)
    guards = '\n'.join('assert_release_' + name + '() { ' + ('return 70;' if failure == name else ':;') + ' }' for name in ('idle', 'marker'))
    script = '''set -Eeuo pipefail
work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
mode=apply; plan_sha256=x; expected_plan_sha256=x; build_cache_records_before=0; capture_candidate_count=0
image_candidates=1
printf 'sha256:fixture\t1\tsub2api:273-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa,\n' > "$work_dir/planned-images"
printf '[]\n' > "$work_dir/build-cache-plan.json"
snapshot_build_cache() { printf '[]\n'; }
jq() { if [[ $1 == -er ]]; then printf '0\n'; fi; }
remove_candidate_archives() { printf '0 0\n'; }
list_image_candidates() { printf 'sha256:fixture\n'; }
write_protected_images() { :; }
assert_release_identity() { :; }
'''+guards+'\nassert_services() { '+('return 70;' if failure=='services' else ':;')+' }\n'+'''
docker() {
  case "$1 $2" in
    'image inspect')
      [[ $failure != inspect ]] || return 70
      printf 'sub2api:273-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n'
      if [[ $failure == tag_drift ]]; then printf 'sub2api:273-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n'; fi
      ;;
    'image rm')
      [[ $3 == --no-prune && $4 == sub2api:273-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa && $# == 4 ]] || return 97
      [[ $failure != remove ]] || return 70
      printf 'mutation=true\n' >&2
      ;;
    'image ls') [[ $failure != list ]] || return 70; [[ $failure != retained ]] || printf 'sha256:fixture\n' ;;
    *) return 97 ;;
  esac
}
'''.replace('$failure', failure)+'\n'+function+'\n'+source[start:end]+"\nprintf 'success=true\\n'\n"
    result = subprocess.run([bash, '-c', script], capture_output=True, text=True, timeout=15)
    assert (result.returncode == 0) == (failure == 'none')
    assert ('success=true' in result.stdout) == (failure == 'none')
    if failure in ('idle', 'marker', 'services', 'inspect', 'tag_drift'):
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
image_candidates=0
printf '[]\n' > "$work_dir/build-cache-plan.json"
snapshot_build_cache() { printf '[]\n'; }
jq() { printf '0\n'; }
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


@pytest.mark.parametrize("failure", ["none", "services", "replaced", "marker_drift"])
def test_candidate_archive_inventory_includes_all_release_locations(bash, failure):
    source = (ROOT / 'release/production-space-clean.sh').read_text()
    functions = '\n'.join(shell_function(source, name) for name in (
        'write_candidate_archive_records', 'verify_consumed_archive_owner', 'file_sha256',
        'consumed_archive_time', 'recovered_archive_receipt',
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
current_epoch=300000
candidate_archive_cutoff_epoch=40800
stat() {
  if [[ $* == *'%u:%g:%a:%h'* && ${@: -1} == */marker ]]; then
    printf '0:0:400:1\n'
  else
    command stat "$@"
  fi
}
assert_release_idle() { :; }
assert_release_marker() { :; }
assert_services() { [[ $failure != services ]]; }
for sequence in 1 2 3 4 5; do
  mkdir -p "$release_root/199-aaaaaaaaaaaa-$sequence-deadbeef/.consumed"
  dir="$release_root/199-aaaaaaaaaaaa-$sequence-deadbeef/.consumed"
  printf archive > "$dir/candidate.tar.gz"
  printf 'release_id=199-aaaaaaaaaaaa-%s-deadbeef\ncandidate_image_id=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\nconsumed_at=%s\n' "$sequence" \
    "$(date -u -d "@$((sequence + 100))" +%Y-%m-%dT%H:%M:%SZ)" > "$dir/marker"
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
if [[ $failure == marker_drift ]]; then
  printf 'consumed_at=1970-01-01T00:04:00Z\n' >> "${candidate%/*}/marker"
fi
remove_candidate_archives > "$work_dir/removed-archives"
[[ $(< "$work_dir/removed-archives") == $'1\t7' ]]
[[ -f $recovered/candidate.tar.gz ]]
[[ -f $release_root/199-aaaaaaaaaaaa-6-deadbeef/candidate.tar.gz ]]
""".replace("$failure", failure)
    result = subprocess.run([bash, "-s"], input=functions + "\n" + fixture,
                            capture_output=True, text=True, timeout=45)
    assert (result.returncode == 0) == (failure == "none"), result.stderr
    assert ("archive_retained" in result.stderr) == (failure != "none")


def test_archive_retention_uses_consumption_time_at_rank_and_age_boundaries(bash):
    if not shutil.which("jq"):
        pytest.skip("jq required for configured profile fixtures")
    openssl = shutil.which("openssl")
    if not openssl or b"-rawin" not in subprocess.run(
        [openssl, "pkeyutl", "-help"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5,
    ).stdout:
        pytest.skip("OpenSSL with pkeyutl -rawin required for configured profile fixtures")
    source = (ROOT / "release/production-space-clean.sh").read_text()
    names = ("write_candidate_archive_records", "verify_consumed_archive_owner", "verify_configured_cleanup_gate", "file_sha256",
             "consumed_archive_time", "select_candidate_archive_sets")
    functions = "\n".join(shell_function(source, name) for name in names)
    functions = functions.replace("/opt/sub2api-release-trust/vm-gate-ed25519.pub", '"$work_dir/vm-gate-ed25519.pub"')
    fixture = r"""
set -Eeuo pipefail
work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
fixture_openssl=$1
openssl() { "$fixture_openssl" "$@"; }
release_root="$work_dir/releases"
release_id=301-aaaaaaaaaaaa-1000000-cafebabe
protected_recovery_release=237-aaaaaaaaaaaa-1000000-cafebabe
candidate_archive_records="$work_dir/records"
candidate_archive_sorted="$work_dir/sorted"
candidate_archive_candidates="$work_dir/candidates"
candidate_archive_min_count=3
current_epoch=2259200
cutoff=2000000
image=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
openssl genpkey -algorithm ED25519 -out "$work_dir/fixture.key"
openssl pkey -in "$work_dir/fixture.key" -pubout -out "$work_dir/vm-gate-ed25519.pub"
stat() {
  if [[ $* == *'%u:%g:%a:%h'* && ${@: -1} == */marker ]]; then
    if [[ ${@: -1} == */234-*/.consumed/marker ]]; then
      printf '0:0:644:1\n'
    else
      printf '0:0:400:1\n'
    fi
  else
    command stat "$@"
  fi
}
archive() {
  local id="$1-aaaaaaaaaaaa-1000000-cafebabe" dir
  dir="$release_root/$id/.consumed"
  mkdir -p "$dir"
  printf archive > "$dir/candidate.tar.gz"
  touch -d "@$3" "$dir/candidate.tar.gz"
  if [[ $2 != unknown ]]; then
    printf 'release_id=%s\ncandidate_image_id=%s\nconsumed_at=%s\n' "$id" "$image" \
      "$(date -u -d "@$2" +%Y-%m-%dT%H:%M:%SZ)" > "$dir/marker"
  fi
  if (( $1 > 286 )); then
    printf '{"manifest":{"schema":2,"release_id":"%s","profile":"%s","created_at":1000000,"profile_contract_sha256":"%064d"},"evidence":{"candidate_image_id":"%s"}}\n' \
      "$id" "$1" 0 "$image" > "$dir/gate.json"
    openssl pkeyutl -sign -inkey "$work_dir/fixture.key" -rawin -in "$dir/gate.json" -out "$dir/gate.sig"
  fi
}
archive 301 2010000 0
archive 298 1990000 0
archive 296 1980000 0
archive 241 1300300 1300399
archive 240 1300200 1300299
archive 239 1300100 1300199
archive 238 unknown 0
archive 237 1300000 0
archive 236 2259201 0
archive 235 1980000 0
archive 234 1300000 0
archive 299 1400000 0
printf '\n' >> "$release_root/299-aaaaaaaaaaaa-1000000-cafebabe/.consumed/gate.json"
write_candidate_archive_records
select_candidate_archive_sets "$cutoff"
cut -f4 "$candidate_archive_candidates" | cut -d- -f1 | sort
printf '%s\n' :
archive 242 2000000 0
archive 243 2000001 0
archive 244 2000002 0
archive 245 1999999 0
archive 246 1700000 2000000
write_candidate_archive_records
select_candidate_archive_sets "$cutoff"
cut -f4 "$candidate_archive_candidates" | cut -d- -f1 | sort
"""
    result = subprocess.run([bash, "-s", "--", Path(openssl).as_posix()], input=functions + "\n" + fixture,
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "239", "240", "241", ":", "235", "239", "240", "241", "245", "296", "298",
    ]


@pytest.mark.parametrize("scenario", [
    "none", "empty", "shrunk", "emptied", "parent", "returned", "image", "cache", "added", "builder_error", "missing_id",
])
def test_native_plan_details_match_frozen_plan_and_drift_blocks_apply(bash, scenario):
    if not shutil.which("jq"):
        pytest.skip("jq required for native cleanup plans")
    source = (ROOT / "release/production-space-clean.sh").read_text()
    names = ("file_sha256", "snapshot_build_cache", "write_cleanup_details", "read_image_tags", "remove_image_candidates")
    functions = "\n".join(shell_function(source, name) for name in names)
    start = source.index('snapshot_build_cache > "$work_dir/build-cache-plan.json"')
    end = source.index('\nif [[ $mode == apply ]]; then\n  write_candidate_archive_records', start)
    post_start = source.index('list_image_candidates > "$work_dir/image-candidate-ids-after"')
    post_end = source.index('snapshot_build_cache > "$work_dir/build-cache-after.json"', post_start)
    fixture = r"""
set -Eeuo pipefail
work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
scenario=$1
exec 3>&2
release_id=301-aaaaaaaaaaaa-1000000-cafebabe
expected_current_image=active
pre_switch_image=previous
candidate_archive_retention_days=3
candidate_archive_min_count=3
protected_recovery_release=-
build_cache_policy=all_lru_maxused_2gb_reserved_2gb
build_cache_max_used_space=2gb
build_cache_reserved_space=2gb
capture_input_sha256=fixture
capture_candidate_count=0
capture_plan="$work_dir/capture-plan"
candidate_archive_sorted="$work_dir/sorted"
candidate_archive_candidates="$work_dir/candidates"
image=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
other=sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
image_candidates=1
cache_ids=(cache1 cache2)
if [[ $scenario == empty ]]; then cache_ids=(); fi
printf '%s\n' "$image" > "$work_dir/image-candidate-ids"
printf '%s\t100\t-\n' "$image" > "$work_dir/planned-images"
: > "$candidate_archive_sorted"
: > "$capture_plan"
: > "$work_dir/capture-details.jsonl"
printf '10\t27\t1\t241-aaaaaaaaaaaa-1000000-cafebabe/.consumed/candidate.tar.gz\tfixture-id\t-\t1200000\tfixture-marker\n' > "$candidate_archive_candidates"
assert_release_idle() { :; }
assert_release_marker() { :; }
assert_release_identity() { :; }
assert_services() { :; }
write_protected_images() { :; }
remove_candidate_archives() { printf 'archive\n' >&2; printf '1 27\n'; }
list_image_candidates() {
  image_inventory_final=1
  if [[ $scenario == parent ]]; then printf '%s\n' "$other"; fi
}
docker() {
  case "$1 $2" in
    'buildx du')
      local id
      for id in "${cache_ids[@]}"; do
        printf '{"ID":"%s","Description":"fixture","UsageCount":"%s"}\n' "$id" "$mode"
      done
      if [[ $mode == apply && $scenario == missing_id ]]; then printf '{"Description":"missing ID"}\n'; fi
      [[ $mode != apply || $scenario != builder_error ]]
      ;;
    'buildx prune') printf 'prune\n' >&3 ;;
    'image inspect') : ;;
    'image ls')
      if [[ ${image_inventory_final:-0} == 1 ]]; then
        case "$scenario" in
          parent) printf '%s\n' "$other" ;;
          returned) printf '%s\n' "$image" ;;
        esac
      fi
      ;;
    'image rm')
      [[ $3 == --no-prune && $4 == "$image" && $# == 4 ]] || return 97
      printf '%s\n' "$4" >&3
      case "$scenario" in
        shrunk) cache_ids=(cache2) ;;
        emptied|returned) cache_ids=() ;;
        added) cache_ids+=(cache3) ;;
      esac
      ;;
    *) return 97 ;;
  esac
}
plan() {
PLAN_BUILD_AND_APPLY
}
mode=dry-run
details=--details
plan
printf '%s\n' "$plan_details"
expected_plan_sha256=$plan_sha256
mode=apply
details=
case "$scenario" in
  image) printf '%s\t100\t-\n' "$other" > "$work_dir/planned-images" ;;
  cache) cache_ids=(cache2 cache3) ;;
  empty) ;;
  *) cache_ids=(cache2 cache1) ;;
esac
plan
PLAN_POST_IMAGE_CHECK
printf 'same_digest=%s\n' "$plan_sha256"
printf 'gc_attempted=%s\n' "$build_cache_gc_attempted"
printf 'image_candidates_after=%s\n' "$image_candidates_after"
""".replace('PLAN_BUILD_AND_APPLY', source[start:end]).replace('PLAN_POST_IMAGE_CHECK', source[post_start:post_end])
    result = subprocess.run([bash, '-s', '--', scenario], input=functions + '\n' + fixture,
                            capture_output=True, text=True, timeout=35)
    assert result.stdout, result.stderr
    details = json.loads(result.stdout.splitlines()[0])
    assert details['images'] == ['sha256:' + 'a' * 64]
    assert details['archives'][0]['release_id'] == '241-aaaaaaaaaaaa-1000000-cafebabe'
    assert details['archives'][0]['bytes'] == 27
    expected_records = 0 if scenario == 'empty' else 2
    assert details['buildx']['records'] == expected_records
    assert details['buildx']['prune_if_nonempty'] is (expected_records > 0)
    if scenario in ('none', 'empty', 'shrunk', 'emptied', 'parent'):
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[1] == 'same_digest=' + details['plan_sha256']
        expected_gc = scenario in ('none', 'shrunk', 'parent')
        assert result.stdout.splitlines()[2] == 'gc_attempted=' + str(expected_gc).lower()
        assert result.stdout.splitlines()[3] == 'image_candidates_after=' + ('1' if scenario == 'parent' else '0')
        assert result.stderr.splitlines() == ['archive', *details['images']] + (['prune'] if expected_gc else [])
    else:
        assert result.returncode != 0
        assert 'prune' not in result.stderr.splitlines()
        assert ('archive' in result.stderr.splitlines()) is (scenario in ('added', 'returned'))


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
protected_recovery_release=-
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

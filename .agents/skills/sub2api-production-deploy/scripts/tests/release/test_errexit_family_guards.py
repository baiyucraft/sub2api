from __future__ import annotations

import shutil
import subprocess
import re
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
        'write_candidate_archive_records', 'verify_consumed_archive_owner',
        'select_candidate_archive_sets', 'remove_candidate_archives',
    ))
    fixture = r"""
set -Eeuo pipefail
work_dir=$(mktemp -d)
release_root="$work_dir/releases"
release_id=199-aaaaaaaaaaaa-1-deadbeef
candidate="$release_root/199-aaaaaaaaaaaa-2-deadbeef/.consumed/candidate.tar.gz"
trap 'if [[ -f $candidate ]]; then printf "archive_retained\n" >&2; fi; rm -rf -- "$work_dir"' EXIT
candidate_archive_records="$work_dir/archive-records"
candidate_archive_sorted="$work_dir/archive-sorted"
candidate_archive_candidates="$work_dir/archive-candidates"
candidate_archive_min_count=3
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
select_candidate_archive_sets 2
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
    result = subprocess.run([bash, "-c", functions + "\n" + fixture],
                            capture_output=True, text=True, timeout=15)
    assert (result.returncode == 0) == (failure == "none"), result.stderr
    assert ("archive_retained" in result.stderr) == (failure != "none")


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

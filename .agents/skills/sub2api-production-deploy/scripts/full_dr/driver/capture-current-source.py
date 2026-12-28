"""Orchestrate the committed encrypted capture under the production lock."""
import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import tarfile
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'), run_name='maintenance_bootstrap')['_maintenance_imports'](SCRIPTS)
from release.atomic import canonical_json, read_replaceable_bytes
from release.backup_keys import prepare_identity, default_root
from release.doctor import ReleaseDoctor
from release.manifest import _git_output
from release.production_snapshot import decode_snapshot, snapshot_sha256
from release.recovery_bundle import recovery_bundle_sha256
from release.ssh import SSHRunner

OUT = Path(__file__).resolve().parent
SCOPE = json.loads((OUT / 'recovery-review-scope.json').read_bytes())
INTENT = json.loads((OUT / 'drill-intent.json').read_bytes())
TARGET = INTENT['target_commit']
BASE = SCOPE['report']['base_commit']
IMAGE = SCOPE['production_current_image_id']
LOCKS = runpy.run_path(str(OUT / 'hold-locks.py'))
SOURCE = runpy.run_path(str(OUT / 'source-transfer.py'))
ACTIVE = LOCKS['DRIVER']['ACTIVE']
POLICY = runpy.run_path(str(OUT / 'capacity-policy.py'))
CAPACITY_FIELDS = {
    'production_identity',
    'capacity_boot_sha256', 'capacity_sample_ns',
    'capacity_observed_at', 'root_free_bytes', 'docker_free_bytes', 'releases_free_bytes',
    'work_free_bytes', 'containerd_free_bytes', 'storage_filesystems', 'production_device',
    'production_block_bytes', 'production_capture_need_inodes', 'postgres_database_bytes', 'redis_memory_bytes',
    'production_max_wal_size_bytes', 'production_max_index_bytes', 'production_observed_wal_bytes',
    'copied_config_bytes', 'native_config_bytes', 'config_sizing', 'image_inventory_bytes', 'capacity_floor_bytes',
    'source_archive_budget_bytes', 'growth_margin_bytes', 'capture_peak_bytes', 'export_peak_bytes',
    'projected_free_bytes', 'capacity_ready', 'pg_dump_bytes', 'capacity_available_min_bytes',
    'capacity_available_min_inodes', 'storage_free_inodes',
    'pg_free_bytes', 'wal_free_bytes', 'config_root_objects',
}
OFFSITE_FIELDS = {'backup_ready', 'backup_free_bytes', 'relay_external_health', 'offsite_fixed_bytes'}
MAX_AGE_NS = 180_000_000_000
CLOCK_CODE = r'''
import hashlib,time
from pathlib import Path
boot=hashlib.sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest()
stamp=time.clock_gettime_ns(time.CLOCK_BOOTTIME)
'''
CLOCK_PROBE = CLOCK_CODE + "print('boot_sha256='+boot);print('stamp_ns='+str(stamp))\n"


def sample_clock(row):
    boot, stamp = row['capacity_boot_sha256'], row['capacity_sample_ns']
    if not (isinstance(boot, str) and re.fullmatch('[a-f0-9]{64}', boot) and
            isinstance(stamp, str) and re.fullmatch('[1-9][0-9]{0,18}', stamp)):
        raise RuntimeError('invalid_capacity_clock')
    return boot, int(stamp)


def capacity_guard(row):
    boot, stamp = sample_clock(row)
    return ("python3 -X utf8 -I -S -B - <<'CHECK_CAPACITY_CLOCK'\n" + CLOCK_CODE +
            f"if boot!={boot!r} or not 0<=stamp-{stamp}<={MAX_AGE_NS}:raise SystemExit(1)\nCHECK_CAPACITY_CLOCK\n")


def capacity_window(ssh, row):
    boot, sample = sample_clock(row)
    # The remote tick occurs inside this frame. Charging the entire frame is conservative.
    start = time.monotonic_ns()
    observed = ssh.run_with_input('racknerd', 'python3 -X utf8 -I -S -B -', {'boot_sha256', 'stamp_ns'},
                                CLOCK_PROBE.encode(), timeout=30).values
    if set(observed) != {'boot_sha256', 'stamp_ns'}:
        raise RuntimeError('invalid_capacity_clock_reply')
    current, stamp = sample_clock(dict(capacity_boot_sha256=observed['boot_sha256'], capacity_sample_ns=observed['stamp_ns']))
    if boot != current or stamp < sample:
        raise RuntimeError('capacity_boot_or_clock_changed')
    last = start

    def fresh():
        nonlocal last
        now = time.monotonic_ns()
        if now < last or stamp - sample + now - start > MAX_AGE_NS:
            raise RuntimeError('capacity_expired_or_clock_changed')
        last = now
        return stamp - sample + now - start
    age = fresh()
    row.update(capacity_checked_ns=str(stamp), capacity_frame_ns=str(last - start), capacity_age_upper_ns=str(age))
    return fresh


from release.capacity import POSTGRES_STORAGE

CAPACITY_SCRIPT = r"""
available() { df -PB1 -- "$1" | awk 'NR==2{print $4}'; }
# Count a fresh stream on the production node. Do not stage the sizing dump.
pg_dump_bytes=$(timeout 900 docker exec -e 'PGOPTIONS=-c default_transaction_read_only=on -c lock_timeout=5000' sub2api-postgres sh -c 'exec nice -n 15 pg_dump -U sub2api -d sub2api -Fc -Z 6' | wc -c)
[[ $pg_dump_bytes =~ ^[1-9][0-9]{0,14}$ ]]
printf 'pg_dump_bytes=%s\n' "$pg_dump_bytes"
# The long sizing stream is complete. Age the oldest subsequent storage observation.
read -r capacity_boot_sha256 capacity_sample_ns capacity_observed_at < <(python3 -X utf8 -I -S -B - <<'CAPACITY_SAMPLE'
import hashlib,time
from pathlib import Path
print(hashlib.sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest(),time.clock_gettime_ns(time.CLOCK_BOOTTIME),int(time.time()))
CAPACITY_SAMPLE
)
printf 'capacity_boot_sha256=%s\ncapacity_sample_ns=%s\n' "$capacity_boot_sha256" "$capacity_sample_ns"
root_free=$(available /)
docker_free=$(available /var/lib/docker)
releases_free=$(available /opt/sub2api/releases)
work_path=/var/lib/sub2api/recovery-capture
if [[ ! -e $work_path && ! -L $work_path ]]; then work_path=/var/lib/sub2api; fi
test "$(realpath -e "$work_path")" = "$work_path"
work_free=$(available "$work_path")
containerd_free=$(available /var/lib/containerd)
pg_client=(psql -U sub2api -d sub2api)
storage() { test "$1" = database; test -d "$2"; }
FULL_DR_POSTGRES_STORAGE
pg_host=$host_dir
test "$(realpath -e "$pg_host/pg_wal")" = "$pg_host/pg_wal"
paths=(/ /var/lib/docker /var/lib/containerd /opt/sub2api/releases "$work_path" "$pg_host" "$pg_host/pg_wal")
devices=$(stat -c '%d' -- "${paths[@]}" | sort -u | wc -l)
test "$devices" -eq 1
device=$(stat -c '%d' -- /)
block=$(stat -f -c '%S' -- /)
[[ $block =~ ^[1-9][0-9]{0,5}$ ]]
(( (block & (block - 1)) == 0 ))
round_bytes() { printf '%s' "$(( (($1 + block - 1) / block) * block ))"; }
pg_bytes=$database
pg_wal=$(docker exec sub2api-postgres psql -X -qAt -v ON_ERROR_STOP=1 -U sub2api -d sub2api -c "SELECT pg_size_bytes(current_setting('max_wal_size'))")
pg_index=$(docker exec sub2api-postgres psql -X -qAt -v ON_ERROR_STOP=1 -U sub2api -d sub2api -c "SELECT max(pg_relation_size(oid)) FROM pg_class WHERE relkind='i'")
pg_wal_current=$(docker exec sub2api-postgres psql -X -qAt -v ON_ERROR_STOP=1 -U sub2api -d sub2api -c "SELECT sum(size)::bigint FROM pg_ls_waldir()")
redis_bytes=$(printf '%s\n' "$redis_password" | docker exec -i sub2api-redis sh -c 'IFS= read -r REDISCLI_AUTH; export REDISCLI_AUTH; redis-cli --no-auth-warning INFO memory' | tr -d '\r' | awk -F: '$1=="used_memory"{print $2}')
read -r config_bytes native_config_bytes config_sizing < <(python3 -X utf8 -I -S -B - "$capacity_boot_sha256" "$device" "$block" "$capacity_observed_at" <<'FULL_DR_CONFIG_SIZING'
FULL_DR_CONFIG_SOURCE
FULL_DR_CONFIG_SIZING
)
[[ $config_bytes =~ ^[1-9][0-9]{0,14}$ && $native_config_bytes =~ ^[1-9][0-9]{0,14}$ && -n $config_sizing ]]
printf 'native_config_bytes=%s\nconfig_sizing=%s\n' "$native_config_bytes" "$config_sizing"
config_objects=$(timeout 60 find /opt/sub2api/data /etc/nginx /etc/letsencrypt -xdev -printf '.' | wc -c)
[[ $config_objects =~ ^[1-9][0-9]{0,8}$ ]]
capture_inodes=$((2 * config_objects + 256))
FULL_DR_IMAGE_CAPACITY
for bytes in "$root_free" "$docker_free" "$releases_free" "$work_free" "$containerd_free" "$pg_bytes" "$redis_bytes" "$config_bytes" "$pg_wal" "$pg_index" "$pg_wal_current"; do
  [[ $bytes =~ ^[1-9][0-9]{0,14}$ ]]
done
floor=FULL_DR_PRODUCTION_FIXED
settled=$(( $(round_bytes "$pg_dump_bytes") + $(round_bytes "$redis_bytes") + $(round_bytes "$config_bytes") + 67108864 ))
margin=$(round_bytes "$(( pg_bytes / 20 ))")
(( margin >= 1073741824 )) || margin=1073741824
read -r capture_peak export_peak < <(python3 -X utf8 -I -S -B - "$device" "$block" "$settled" "$redis_bytes" "$images" "$margin" <<'FULL_DR_PEAKS'
FULL_DR_PEAK_SOURCE
FULL_DR_PEAKS
)
[[ $capture_peak =~ ^[1-9][0-9]{0,17}$ && $export_peak =~ ^[1-9][0-9]{0,17}$ ]]
peak=$capture_peak
(( export_peak <= peak )) || peak=$export_peak
available_min=$root_free
pg_free_bytes=$(available "$pg_host")
wal_free_bytes=$(available "$pg_host/pg_wal")
for bytes in "$docker_free" "$containerd_free" "$releases_free" "$work_free" "$pg_free_bytes" "$wal_free_bytes"; do
  [[ $bytes =~ ^[1-9][0-9]{0,14}$ ]]
  (( bytes >= available_min )) || available_min=$bytes
done
read -r available_min_inodes storage_free_inodes < <(python3 -X utf8 -I -S -B - "$device" "$block" "${paths[@]}" <<'FULL_DR_CAPTURE_INODES'
import os, sys

device, block = map(int, sys.argv[1:3])
samples = []
for path in sys.argv[3:]:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info, fs = os.fstat(descriptor), os.fstatvfs(descriptor)
        if (info.st_dev, fs.f_frsize) != (device, block) or not 0 <= fs.f_favail < 10**15:
            raise SystemExit('capture_inode_filesystem_changed')
        samples.append(fs.f_favail)
    finally:
        os.close(descriptor)
print(min(samples), ','.join(map(str, samples)))
FULL_DR_CAPTURE_INODES
)
projected=$(( available_min - peak ))
printf 'capacity_available_min_bytes=%s\npg_free_bytes=%s\nwal_free_bytes=%s\nconfig_root_objects=%s\n' \
  "$available_min" "$pg_free_bytes" "$wal_free_bytes" "$config_objects"
printf 'capacity_available_min_inodes=%s\nstorage_free_inodes=%s\n' "$available_min_inodes" "$storage_free_inodes"
capacity_ready=false
if (( projected >= floor && settled <= 8589934592 && available_min_inodes >= capture_inodes )); then capacity_ready=true; fi
printf 'capacity_observed_at=%s\nroot_free_bytes=%s\ndocker_free_bytes=%s\nreleases_free_bytes=%s\nwork_free_bytes=%s\nstorage_filesystems=%s\npostgres_database_bytes=%s\nredis_memory_bytes=%s\ncopied_config_bytes=%s\nimage_inventory_bytes=%s\ncapacity_floor_bytes=%s\nsource_archive_budget_bytes=%s\ngrowth_margin_bytes=%s\ncapture_peak_bytes=%s\nexport_peak_bytes=%s\nprojected_free_bytes=%s\ncapacity_ready=%s\n' "$capacity_observed_at" "$root_free" "$docker_free" "$releases_free" "$work_free" "$devices" "$pg_bytes" "$redis_bytes" "$config_bytes" "$images" "$floor" "$settled" "$margin" "$capture_peak" "$export_peak" "$projected" "$capacity_ready"
printf 'containerd_free_bytes=%s\nproduction_device=%s\nproduction_block_bytes=%s\n' "$containerd_free" "$device" "$block"
printf 'production_capture_need_inodes=%s\nproduction_max_wal_size_bytes=%s\nproduction_max_index_bytes=%s\nproduction_observed_wal_bytes=%s\n' "$capture_inodes" "$pg_wal" "$pg_index" "$pg_wal_current"
""".replace('FULL_DR_PRODUCTION_FIXED', str(POLICY['PRODUCTION_FIXED_BYTES'])).replace(
    'FULL_DR_POSTGRES_STORAGE', POSTGRES_STORAGE)


def image_capacity_script(images):
    expected_ids = ' '.join(shlex.quote(row['image_id']) for row in images)
    expected_sizes = ' '.join(shlex.quote(str(row['image_size_bytes'])) for row in images)
    return f'expected_image_ids=({expected_ids})\nexpected_image_sizes=({expected_sizes})\n' + r'''
containers=("$active_container" sub2api-postgres sub2api-redis)
images=0
for i in "${!containers[@]}"; do
  image=$(docker container inspect -f '{{.Image}}' "${containers[i]}")
  if [[ $image != "${expected_image_ids[i]}" ]]; then exit 1; fi
  bytes=$(docker image inspect -f '{{.Size}}' "$image")
  if [[ $bytes != "${expected_image_sizes[i]}" ]]; then exit 1; fi
  images=$(( images + bytes ))
done
'''


def allocation_capacity_script(*, fresh=True):
    driver = LOCKS['DRIVER']
    measured = driver['validate_export_measurement'](driver['read'](driver['EXPORT_LENGTHS']), ACTIVE['PIN'], TARGET,
                                                    max_age_seconds=7200 if fresh else None)
    filesystem = measured['storage_after'][0]
    layout = driver['validate_archive_layout'](driver['read'](driver['ARCHIVE_LAYOUT']), ACTIVE['PIN'], TARGET,
                                           max_age_seconds=7200 if fresh else None)
    frozen_window = layout['config_window']
    config_source = ACTIVE['REMOTE'] + POLICY['CONFIG_ACCOUNTING_SOURCE'] + f'''
import json,sys
boot,device,block,stamp=sys.argv[1:]
window,storage=observe_config_window()
if (storage!=(boot,int(device),int(block)) or storage!={(layout['boot_sha256'],layout['device'],layout['allocation_unit'])!r}
        or not int(stamp)<=window['started_ns']//10**9<=window['finished_ns']//10**9<=int(stamp)+180):
    raise SystemExit('config_capacity_window_or_filesystem_changed')
bound=config_sizing({frozen_window!r},window,{layout['limits']!r})
witness={{'layout_sha256':{driver['sha'](driver['ARCHIVE_LAYOUT'])!r},'window':window,'bound':bound}}
print(bound['config_bound_bytes'],bound['native_config_bytes'],json.dumps(witness,sort_keys=True,separators=(',',':')))
'''
    plan = POLICY['production_export_plan'](measured, filesystem['block'])
    image_bytes = sum(row['image_size_bytes'] for row in measured['images'])
    calculation = POLICY['PRODUCTION_PEAK_SOURCE'] + f'''
import sys
device,block,plain,redis,images,margin=map(int,sys.argv[1:])
if (device,block,images)!={(filesystem['device'],filesystem['block'],image_bytes)!r}:
    raise SystemExit('production_export_capacity_identity_changed')
capture,export=production_reserve_plan(plain,redis,images,block,{plan!r})
print(capture+margin,export)
'''
    return (CAPACITY_SCRIPT.replace('FULL_DR_PEAK_SOURCE', calculation)
            .replace('FULL_DR_CONFIG_SOURCE', config_source)
            .replace('FULL_DR_IMAGE_CAPACITY', image_capacity_script(measured['images'])))


def readonly_workload_payload(*, fresh=True):
    doctor = (SCRIPTS / 'release/doctor.py').read_text(encoding='utf-8')
    redis_line, = (line for line in doctor.splitlines() if line.startswith('redis_password=$(docker inspect sub2api-redis'))
    return ('set -Eeuo pipefail\n' + ACTIVE['guard']() +
            'active_container=' + shlex.quote(ACTIVE['PIN']['active_app']['container']) + '\n' + redis_line +
            '\ntest -n "$redis_password"\n' + allocation_capacity_script(fresh=fresh) + ACTIVE['guard'](True)).encode()


class CapacityDoctor(ReleaseDoctor):
    def _run_racknerd_readonly(self, script, allowed, timeout):
        return self._ssh().run_with_input('racknerd', 'bash -s', allowed|CAPACITY_FIELDS,
            ('set -Eeuo pipefail\n' + ACTIVE['guard']() + script + allocation_capacity_script() + ACTIVE['guard'](True)).encode(), timeout=1250).values


def capacity_check(ssh):
    doctor = CapacityDoctor(INTENT['profile'], TARGET, runner=ssh)
    offsite = doctor.check_backup()
    if (offsite.get('backup_ready') != 'true' or offsite.get('relay_external_health') != 'pass'
            or int(offsite['backup_free_bytes']) < POLICY['OFFSITE_FIXED_BYTES']):
        raise RuntimeError('offsite_backup_or_reserve_unproven')
    result = doctor.check_racknerd(require_ingress_policy=False)
    ACTIVE['require'](ACTIVE['exact'](json.loads(result['production_identity']), ACTIVE['PIN']))
    if (result['production_current_commit_sha'], result['production_current_image_id']) != (BASE, IMAGE):
        raise RuntimeError('production_capacity_baseline_changed')
    if snapshot_sha256(decode_snapshot(result['production_snapshot_b64'])) != INTENT['production_snapshot_sha256']:
        raise RuntimeError('production_migrations_or_runtime_changed')
    fields = CAPACITY_FIELDS|{'racknerd_ready', 'backup_protocol_ready', 'production_current_commit_sha', 'production_current_image_id'}
    safe = {key: result[key] for key in fields}
    if not verified_peaks(safe):
        raise RuntimeError('production_config_or_peaks_unproven')
    safe.update({key: offsite[key] for key in OFFSITE_FIELDS - {'offsite_fixed_bytes'}})
    safe['offsite_fixed_bytes'] = POLICY['OFFSITE_FIXED_BYTES']
    safe.update(drill_id=INTENT['drill_id'], target_commit=TARGET, source_release_id=INTENT['source_release_id'],
                intent_sha256=hashlib.sha256((OUT / 'drill-intent.json').read_bytes()).hexdigest(), production_app_postgres_redis_health='healthy')
    return safe


def verified_peaks(row):
    driver = LOCKS['DRIVER']
    name = driver['ARCHIVE_LAYOUT']
    return POLICY['production_peaks_match'](row, driver['read'](driver['EXPORT_LENGTHS']), driver['read'](name), driver['sha'](name))


def approved_capture_guard(admission, digest):
    fields = {'config_sizing': 'config_sizing', 'pg_dump_bytes': 'pg_dump_bytes', 'redis_memory_bytes': 'redis_bytes',
            'postgres_database_bytes': 'pg_bytes', 'production_max_index_bytes': 'pg_index',
            'production_max_wal_size_bytes': 'pg_wal', 'production_observed_wal_bytes': 'pg_wal_current',
            'production_capture_need_inodes': 'capture_inodes', 'source_archive_budget_bytes': 'settled',
            'growth_margin_bytes': 'margin', 'capture_peak_bytes': 'capture_peak', 'export_peak_bytes': 'export_peak',
            'capacity_available_min_bytes': 'available_min', 'capacity_available_min_inodes': 'available_min_inodes'}
    argv = ' '.join(f'"${name}"' for name in fields.values())
    constants = f"PRODUCTION_FIXED_BYTES={POLICY['PRODUCTION_FIXED_BYTES']}\nARCHIVE_LIMIT_BYTES={POLICY['ARCHIVE_LIMIT_BYTES']}\n"
    return (f"python3 -X utf8 -I -S -B - {argv} <<'FULL_DR_APPROVED_CAPTURE'\nimport json,sys\n" + constants
            + inspect.getsource(POLICY['config_growth_matches']) + inspect.getsource(POLICY['workload_within_admission'])
            + f"\nrow=dict(zip({tuple(fields)!r},sys.argv[1:],strict=True))\n"
            + f"if not workload_within_admission(row,{admission!r}):raise SystemExit('capture_growth_admission_exceeded')\n"
            + f"print('capacity_admission_sha256={digest}')\nFULL_DR_APPROVED_CAPTURE\n")


def approved_capture_environment(admission):
    return (f"CAPTURE_CAPACITY_PEAK_BYTES={admission['capture_peak_bytes']} "
            f"CAPTURE_CAPACITY_REQUIRED_INODES={admission['required_inodes']} "
            f"FULL_DR_CAPTURE_PLAIN_LIMIT={admission['plain_limit_bytes']}")


class CaptureTransactionDoctor(ReleaseDoctor):
    """Run the recovery observation and encrypted capture under one lock."""

    def __init__(self, *args, capture_command, helper_sha256, helper_archive_sha256, holder_proof, **kwargs):
        super().__init__(*args, **kwargs)
        self.capture_command = capture_command
        self.helper_sha256 = helper_sha256
        self.helper_archive_sha256 = helper_archive_sha256
        self.holder_proof = holder_proof
        self.transaction_provenance = None

    def _run_racknerd_readonly(self, script, allowed, timeout):
        claim_absent = 'test ! -e /opt/sub2api/releases/.active-release\ntest ! -L /opt/sub2api/releases/.active-release'
        if script.count(claim_absent) != 1 or 'flock -sn 8' in script:
            raise RuntimeError('expected one native absent-claim check and no competing release lock')
        production_lock = """
set -Eeuo pipefail
lock=/run/lock/sub2api-production-release.lock
test -f "$lock"
test ! -L "$lock"
metadata=$(stat -c '%d:%i:%u:%g:%a:%h' -- "$lock")
case "$metadata" in *:0:0:600:1|*:0:0:644:1) ;; *) exit 1 ;; esac
exec 8<"$lock"
test "$(stat -Lc '%d:%i:%u:%g:%a:%h' /proc/self/fd/8)" = "$metadata"
flock -xn 8
test "$(stat -c '%d:%i:%u:%g:%a:%h' -- "$lock")" = "$metadata"
"""
        transaction_script = production_lock + ACTIVE['guard']() + script + allocation_capacity_script() + '\ntest "$capacity_ready" = true\n' + self.capture_command
        self.transaction_provenance = {
            'schema': 1,
            'type': 'full-dr-capture-transaction',
            'release_id': INTENT['source_release_id'],
            'intent_sha256': self.holder_proof['run_binding'].split()[-1],
            'drill_id': INTENT['drill_id'],
            'target_commit': TARGET,
            'vm_boot_id': self.holder_proof['boot_id'],
            'doctor_observation_script_sha256': hashlib.sha256(script.encode('utf-8')).hexdigest(),
            'capture_helper_sha256': self.helper_sha256,
            'helper_archive_sha256': self.helper_archive_sha256,
            'combined_transaction_script_sha256': hashlib.sha256(transaction_script.encode('utf-8')).hexdigest(),
            'lock': '/run/lock/sub2api-production-release.lock',
            'lock_mode': 'exclusive',
            'remote_retries': 0,
        }
        write_new('capture-transaction-provenance.json', self.transaction_provenance)

        # Capture has side effects, so a lost SSH reply must not cause a retry.
        if self.environment is None:
            raise RuntimeError('local deployment configuration is required')
        ssh = self._ssh()
        if LOCKS['require_holder'](INTENT, ssh) != self.holder_proof:
            raise RuntimeError('capture_doctor_holder_changed')
        return ssh.run_with_input(
            self.environment.direct_route['target_node'], 'bash -s',
            allowed | CAPACITY_FIELDS | {'capacity_admission_sha256', 'capacity_capture_ns', 'capture_exit', 'capture_status',
                                         'capture_receipt', 'artifact_sha256', 'artifact_bytes'},
            transaction_script.encode(), timeout=4800,
        ).values


def write_new(name, value):
    data = canonical_json(value) + b'\n'
    with (OUT / name).open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.utf8_mode
            and sys.flags.dont_write_bytecode and not sys.flags.optimize):
        raise RuntimeError('fixed_interpreter_required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preflight', action='store_true')
    args = parser.parse_args()
    started = time.monotonic()
    assert _git_output(['git', 'rev-parse', '--verify', 'HEAD^{commit}'], cwd=ROOT, text=True).strip() == TARGET
    assert not _git_output(['git', 'status', '--porcelain'], cwd=ROOT, text=True).strip()
    assert not (OUT / 'session.json').exists(), 'existing capture session requires inspection'
    scope = json.loads((OUT / 'recovery-review-scope.json').read_text(encoding='utf-8-sig'))
    assert scope['report']['base_commit'] == BASE and scope['report']['target_commit'] == TARGET
    assert hashlib.sha256((OUT / 'recovery-review-scope.json').read_bytes()).hexdigest() == INTENT['scope_file_sha256']
    assert INTENT['base_commit'] == BASE and INTENT['production_current_image_id'] == IMAGE
    LOCKS['run_binding'](INTENT)
    ssh = SSHRunner(require_environment=True)
    review = LOCKS['REVIEW_DRIVER'](INTENT)
    approved, binding = LOCKS['DRIVER']['capacity_admission'](INTENT, fresh=True)
    assert LOCKS['REVIEW_DRIVER'](INTENT) == review
    admission = approved['growth_admission']
    admission_sha = binding['capacity_source_sha256']
    if not args.preflight:
        proof = LOCKS['require_holder'](INTENT, ssh)
    capacity = capacity_check(ssh)
    if not POLICY['workload_within_admission'](capacity, admission):
        raise RuntimeError('preflight_growth_admission_exceeded')
    capacity['capacity_admission_sha256'] = admission_sha
    fresh = capacity_window(ssh, capacity)
    print(json.dumps(capacity, sort_keys=True), flush=True)
    if args.preflight:
        LOCKS['vm_capacity'](ssh, INTENT, None, capacity, 'before_capture')
        fresh()
        return
    LOCKS['REVIEW_DRIVER'](INTENT)
    fresh()
    write_new('capture-capacity-preflight.json', capacity)
    assert LOCKS['require_holder'](INTENT, ssh) == proof
    LOCKS['vm_capacity'](ssh, INTENT, proof, capacity, 'before_capture')
    fresh()
    key_root = default_root() / INTENT['drill_id']
    if os.path.lexists(key_root):
        raise RuntimeError('new_key_directory_required')
    fresh()
    write_new('key-generation-intent.json', {'drill_id': INTENT['drill_id'], 'intent_sha256': proof['run_binding'].split()[-1]})
    fresh()
    key = prepare_identity(root=key_root)
    write_new('key-public.json', key.public())
    document = json.loads((OUT / 'helper/recovery-helper-bundle.json').read_bytes())
    bundle_sha = recovery_bundle_sha256(document)
    assert bundle_sha == scope['scope']['recovery_helper_bundle_sha256'] == INTENT['bundle_sha256']
    from release.recovery_bundle import verify_recovery_bundle
    helper = OUT / 'helper'
    verify_recovery_bundle(helper, document)
    archive = OUT / 'helper.tar'
    archive_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    closure = json.loads((OUT / 'closure-receipt.json').read_bytes())
    assert archive_sha == closure['helper_tar_sha256'] and closure['target_commit'] == TARGET
    session = {'schema': 1, 'drill_id': INTENT['drill_id'],
               'release_id': INTENT['source_release_id'],
               'target_commit': TARGET, 'base_commit': BASE, 'pre_image_id': IMAGE,
               'bundle_sha256': bundle_sha, 'helper_archive_sha256': archive_sha,
               'key_public': key.public(), 'created_at': int(time.time())}
    fresh()
    write_new('session.json', session)
    print(json.dumps({'stage': 'helper_frozen', 'drill_id': session['drill_id'], 'bundle_sha256': bundle_sha}), flush=True)
    require_holder = LOCKS['require_holder']
    assert proof == require_holder(INTENT, ssh)
    fresh()
    guard = ACTIVE['guard']() + capacity_guard(capacity)
    remote, binding, stage_check = SOURCE['create_capture_stage'](ssh, INTENT, proof, fresh=fresh, guard=guard)
    q = shlex.quote
    absent = SOURCE['absent']

    def upload(raw, name, mode):
        path = remote + '/' + name
        digest = hashlib.sha256(raw).hexdigest()
        assert require_holder(INTENT, ssh) == proof
        script = ('set -Eeuo pipefail\nset -o noclobber\numask 077\n' + stage_check + absent(path) + guard
                + f"""cat > {q(path)}
test "$(sha256sum < {q(path)} | cut -d' ' -f1)" = {digest}
test "$(stat -c '%u:%g:%a:%h:%s' -- {q(path)})" = 0:0:600:1:{len(raw)}
chmod {mode} -- {q(path)}
printf 'capture_input_verified=true\\n'
""")
        fresh()
        assert ssh.run_with_input('racknerd', script, {'capture_input_verified'}, raw, timeout=60).values == {'capture_input_verified': 'true'}
        return (path, digest)
    uploaded = []
    for name in ('full-recovery-capture.sh', 'recovery-compose.sh', 'nginx-ingress-contract.sh', 'compose-contract.sh', 'rollback-input.sh'):
        uploaded.append(upload(read_replaceable_bytes(helper / name, max_bytes=1024 * 1024), name, 400))
    # This file contains the public encryption recipient, never its identity.
    recipient = OUT / 'recipient-public.txt'
    fresh()
    with recipient.open('xb') as stream:
        stream.write(key.metadata['recipient'].encode('ascii') + b'\n')
    recipient_raw = read_replaceable_bytes(recipient, max_bytes=1024 * 1024)
    uploaded.append(upload(recipient_raw, 'recipient.txt', 600))
    driver = LOCKS['DRIVER']
    layout_name = driver['ARCHIVE_LAYOUT']
    layout = driver['validate_archive_layout'](driver['read'](layout_name), ACTIVE['PIN'], TARGET, max_age_seconds=7200)
    meter_config = {'policy': 'full-dr-archive-placement-v1', 'layout_sha256': driver['sha'](layout_name),
        'capacity_admission_sha256': admission_sha, 'approved_plain_limit': admission['plain_limit_bytes'],
        **{key: admission['config'][key] for key in ('app_data_limit_bytes', 'config_limit_bytes')},
        'target_commit': TARGET, 'release_id': session['release_id'], 'drill_id': session['drill_id'],
        'output_dir': remote, 'production_boot_sha256': layout['boot_sha256'], 'device': layout['device'],
        'allocation_unit': layout['allocation_unit'], 'limits': layout['limits'], 'age': layout['age'],
        'parser_limit': POLICY['ARCHIVE_MAX_MEMBERS'], 'reserve_bytes': POLICY['PRODUCTION_FIXED_BYTES'],
        'recipient_file_sha256': hashlib.sha256(recipient_raw).hexdigest()}
    meter_code = ('#!/usr/bin/env -S /usr/bin/python3 -X utf8 -I -S -B\nCONFIG=' + repr(meter_config) + '\n' + POLICY['STREAM_ALLOCATION_SOURCE']
                + '\n' + POLICY['ARCHIVE_METER_SOURCE']).encode()
    compile(meter_code, '<capture-archive-meter>', 'exec')
    meter_path, meter_sha = upload(meter_code, 'age-capacity-meter', 500)
    uploaded.append((meter_path, meter_sha))
    write_new('capture-meter-intent.json', {'source_sha256': meter_sha, 'layout_sha256': meter_config['layout_sha256'],
              'capacity_admission_sha256': admission_sha,
              'drill_id': session['drill_id'], 'run_binding': proof['run_binding']})
    input_hash_checks = ''.join(f"test \"$(sha256sum < {q(path)} | cut -d' ' -f1)\" = {digest}\n" for path, digest in uploaded)
    capture_command = '\n' + stage_check + input_hash_checks + f'''\n# Doctor observation fields and active container remain protected by fd 8.
test "$production_current_image_id" = {q(IMAGE)}
test "$production_current_commit_sha" = {q(BASE)}
python3 -X utf8 -I -S -B - {q(INTENT['production_snapshot_sha256'])} 3<<<"$snapshot_payload" <<'CHECK_DR_SNAPSHOT'
import hashlib,json,sys
with open(3,'rb') as source:
    doc=json.load(source)
if set(doc)!={{'current_image_id','production_current_commit_sha','schema_migrations'}}: raise SystemExit(1)
canonical=json.dumps(doc,ensure_ascii=True,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
if hashlib.sha256(canonical).hexdigest()!=sys.argv[1]: raise SystemExit(1)
CHECK_DR_SNAPSHOT
test "$(docker inspect -f '{{{{.Image}}}}' "$active_container")" = {q(IMAGE)}
test "$device" = {layout['device']}
test "$block" = {layout['allocation_unit']}
test "$capacity_boot_sha256" = {q(layout['boot_sha256'])}
{approved_capture_guard(admission,admission_sha)}
umask 077
test ! -e {q(remote+'/'+session['release_id']+'-capture-receipt.json')}
python3 -X utf8 -I -S -B - "$capacity_boot_sha256" "$capacity_sample_ns" <<'TRANSACTION_CAPACITY'
{CLOCK_CODE}
import sys
if boot!=sys.argv[1] or boot!={sample_clock(capacity)[0]!r} or not 0<=stamp-int(sys.argv[2])<={MAX_AGE_NS}:raise SystemExit(1)
print('capacity_capture_ns='+str(stamp))
TRANSACTION_CAPACITY
{ACTIVE['guard']()}
set +e
CAPTURE_CAPACITY_POLICY={q(POLICY['CAPTURE_POLICY'])} CAPTURE_CAPACITY_DEVICE="$device" \
CAPTURE_CAPACITY_BLOCK_BYTES="$block" CAPTURE_CAPACITY_BOOT_SHA256="$capacity_boot_sha256" \
CAPTURE_CAPACITY_SAMPLE_NS="$capacity_sample_ns" {approved_capture_environment(admission)} CAPTURE_PURPOSE=pre_gate RELEASE_ID={q(session['release_id'])} \
AGE_RECIPIENT_FILE={q(remote+'/recipient.txt')} CAPTURE_OUTPUT_DIR={q(remote)} EXPECTED_PRE_IMAGE_ID={q(IMAGE)} \
FULL_DR_CAPTURE_CONFIG_WITNESS="$config_sizing" \
ACTIVE_CONTAINER="$active_container" AGE_BIN={q(meter_path)} bash {q(remote+'/full-recovery-capture.sh')} </dev/null >{q(remote+'/capture.raw.log')} 2>&1
code=$?
set -e
{ACTIVE['guard'](True)}
printf 'capture_exit=%s\\n' "$code"
if (( code == 0 )); then
  printf 'capture_status=verified\\n'
  python3 -X utf8 -I -S -B - {q(remote+'/'+session['release_id']+'-capture-receipt.json')} <<'CAPTURE_RECEIPT_ONLY'
import json,sys
p=sys.argv[1]
d=json.load(open(p))
print('capture_receipt='+p)
print('artifact_sha256='+d['artifact_sha256'])
print('artifact_bytes='+str(d['artifact_bytes']))
CAPTURE_RECEIPT_ONLY
else
  printf 'capture_status=failed\\ncapture_receipt=\\nartifact_sha256=\\nartifact_bytes=\\n'
fi
'''
    doctor = CaptureTransactionDoctor(
        INTENT['profile'], TARGET, runner=ssh, capture_command=capture_command,
        helper_sha256=hashlib.sha256((helper / 'full-recovery-capture.sh').read_bytes()).hexdigest(),
        helper_archive_sha256=archive_sha, holder_proof=proof)
    assert require_holder(INTENT, ssh) == proof
    result = doctor.check_racknerd(require_ingress_policy=False)
    if doctor.transaction_provenance is None:
        raise RuntimeError('combined production capture transaction provenance is missing')
    write_new('capture-execution.json', result)
    if (result['capacity_admission_sha256'] != admission_sha or not verified_peaks(result)
            or not POLICY['workload_within_admission'](result, admission)):
        raise RuntimeError('locked_growth_admission_exceeded')
    ACTIVE['require'](ACTIVE['exact'](json.loads(result['production_identity']), ACTIVE['PIN']))
    assert result['production_current_image_id'] == IMAGE and result['production_current_commit_sha'] == BASE
    snapshot = decode_snapshot(result['production_snapshot_b64'])
    assert snapshot_sha256(snapshot) == INTENT['production_snapshot_sha256']
    write_new('source-snapshot.json', snapshot)
    assert result['capture_exit'] == '0' and result['capture_status'] == 'verified', 'capture failed; inspect owned remote diagnostics without rerunning'
    receipt_path = result['capture_receipt']
    assert receipt_path == remote + '/' + session['release_id'] + '-capture-receipt.json'
    assert require_holder(INTENT, ssh) == proof
    ACTIVE['confirm'](ssh)
    ssh.download_file('racknerd', receipt_path, OUT / 'capture-receipt.json')
    receipt = json.loads((OUT / 'capture-receipt.json').read_bytes())
    assert receipt['release_id'] == session['release_id'] and receipt['pre_switch_image_id'] == IMAGE
    assert receipt['artifact_sha256'] == result['artifact_sha256'] and receipt['artifact_bytes'] == int(result['artifact_bytes'])
    if not POLICY['production_locked_capture_matches'](receipt.get('capacity_recheck'), result, admission):
        raise RuntimeError('locked_production_capture_capacity_unproven')
    assert require_holder(INTENT, ssh) == proof
    ACTIVE['confirm'](ssh)
    meter_receipt = remote + '/archive-capacity-meter.json'
    ssh.download_file('racknerd', meter_receipt, OUT / 'archive-capacity-meter.json')
    meter = driver['read']('archive-capacity-meter.json')
    if not POLICY['archive_meter_matches'](meter, layout, receipt, INTENT, result, driver['sha'](layout_name), admission):
        raise RuntimeError('captured_archive_capacity_meter_differs')
    assert require_holder(INTENT, ssh) == proof
    write_new('capture-completed.json', {'schema': 1, **binding,
               'production_identity': json.loads(result['production_identity']),
               'capture_stage_sha256': LOCKS['DRIVER']['sha']('capture-stage.json'),
               'capture_remote_dir': remote, 'artifact_path': remote + '/sub2api-' + receipt['captured_at'] + '.tar.age',
               'artifact_sha256': receipt['artifact_sha256'], 'artifact_bytes': receipt['artifact_bytes'],
               'capacity_admission_sha256': admission_sha,
               'archive_capacity_meter_sha256': driver['sha']('archive-capacity-meter.json'),
               'source_snapshot_sha256': hashlib.sha256((OUT / 'source-snapshot.json').read_bytes()).hexdigest(),
               'duration_seconds': round(time.monotonic() - started, 3), 'production_switch_performed': False})
    print(json.dumps({'stage': 'capture_completed', 'drill_id': session['drill_id'], 'artifact_bytes': receipt['artifact_bytes'],
                      'seconds': round(time.monotonic() - started, 3), 'production_switch_performed': False}), flush=True)


if __name__ == '__main__':
    try:
        main()
    except BaseException as error:
        print(json.dumps({'stage': 'capture_blocked', 'error_type': type(error).__name__, 'evidence_preserved': True}), flush=True)
        raise SystemExit(1) from None

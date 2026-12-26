from __future__ import annotations

import gzip
import hashlib
import json
import re
import shlex
import time
from pathlib import Path

from .atomic import atomic_write, canonical_json, read_replaceable_text
from .backup_maintenance import RELEASE_ID
from .capacity_policy import CAPACITY_POLICY, backup_free_bytes, capacity_v1, rack_free_bytes
from .bluegreen_peak import validate_peak
from .environment import DeploymentEnvironment
from .migration_capacity_evidence import (BASELINE_COMMIT as _BUDGET_SOURCE_COMMIT,
                                          BASELINE_IMAGE as _BUDGET_SOURCE_IMAGE,
                                          BASELINE_SNAPSHOT_SHA256 as _BUDGET_SOURCE_SNAPSHOT_SHA256,
                                          CATALOG_SHA256 as _BUDGET_CATALOG_SHA256,
                                          CHECKSUM_POLICY_SHA256 as _BUDGET_CHECKSUM_POLICY_SHA256,
                                          MIGRATION_319_329_BUDGET_BYTES, WORKLOAD_TABLES,
                                          migration_capacity_contract, verify_migration_capacity_evidence)
from .migration_planner import plan_migrations
from .production_snapshot import snapshot_sha256
from .paths import MAINTENANCE_ROOT, TRUSTED_VM_PUBLIC_KEY, WORKSPACE, skill_asset_path
from .profiles import requires_profile
from .ssh import SSHRunner


GIB = 1024 ** 3
ARCHIVE_MARGIN = 64 * 1024 ** 2
INODE_MARGIN = 1024
EMPTY_TABLE_MIGRATIONS = {
    '318_activity_spend_floors.sql': '0d35b795601f4734926b236dd6691b541cd8257613fa83215abe72bf23cd07b3',
}
# Both releases use the same reviewed 298 source and 319–329 catalog.
_BUDGET_PROFILES = ('300', '301')
SIGNED_MIGRATION_CAPACITY = 'signed_vm_migration_capacity'
PROVISIONAL_MIGRATION_CAPACITY = 'pending_vm_migration_capacity'
FILESYSTEMS = {
    'vm': ('docker', 'containerd', 'temporary', 'source', 'input', 'gates', 'database'),
    'racknerd': ('docker', 'containerd', 'temporary', 'release', 'automated', 'state', 'database', 'data'),
    'backup': ('root', 'daily', 'releases'),
}
INVENTORIES = {'vm': (), 'racknerd': ('archives', 'automated'), 'backup': ('daily', 'releases')}
MEASUREMENTS = {
    'vm': {'database_bytes', 'image_bytes', 'exited_containers', 'data_bytes'},
    'racknerd': {'database_bytes', 'image_bytes', 'redis_bytes', 'data_bytes', 'log_bytes',
                 'latest_daily_bytes', 'previous_daily_bytes', 'recent_release_bytes'},
    'backup': set(),
}

STORAGE_PROBE = r'''set -Eeuo pipefail
export LC_ALL=C
storage() {
  local name=$1 path=$2 device free inodes unit checked
  [[ -d $path && ! -L $path ]]
  device=$(stat -Lc %d -- "$path")
  free=$(df -PB1 -- "$path" | awk 'NR==2 {print $4}')
  inodes=$(df -Pi -- "$path" | awk 'NR==2 {print $4}')
  if [[ -n ${release_profile:-} ]]; then
    unit=$(stat -f -c %S -- "$path")
    checked=$(stat -Lc %d -- "$path")
    [[ $device == "$checked" ]]
    printf '%s_allocation_unit=%s\n' "$name" "$unit"
  fi
  printf '%s_device=%s\n%s_free_bytes=%s\n%s_free_inodes=%s\n' "$name" "$device" "$name" "$free" "$name" "$inodes"
}
inventory() {
  local name=$1 root=$2 depth=$3 pattern=$4 keep=$5
  [[ -d $root && ! -L $root ]]
  find "$root" -xdev -mindepth "$depth" -maxdepth "$depth" -type f -name "$pattern" -printf '%T@ %s\n' |
    awk -v name="$name" -v keep="$keep" '
      { total+=$2; if ($2>largest) largest=$2
        if ($1>latest) {second=latest; previous=size; latest=$1; size=$2}
        else if ($1>second) {second=$1; previous=$2} }
      END { printf "%s_count=%d\n%s_bytes=%.0f\n%s_largest_bytes=%.0f\n%s_older_bytes=%.0f\n", name,NR,name,total,name,largest,name,total-size-(keep==2 ? previous : 0) }'
}
'''

POSTGRES_STORAGE = r'''
pg_id=$(docker inspect -f '{{.Id}}' sub2api-postgres)
[[ $pg_id =~ ^[0-9a-f]{64}$ ]]
pg_row=$(docker exec "$pg_id" "${pg_client[@]}" -X -A -t -v ON_ERROR_STOP=1 \
  -c 'SELECT pg_database_size(current_database())' -c 'SHOW data_directory')
database=${pg_row%%$'\n'*}
pg_dir=${pg_row#*$'\n'}
[[ $database =~ ^[1-9][0-9]*$ ]]
# A nested bind shadows its parent volume. Map only the deepest covering mount.
pg_path=$(docker inspect -f '{{json .Mounts}}' "$pg_id" | python3 -I -B -c '
import json, sys
from pathlib import PurePosixPath

def absolute(value):
    path = PurePosixPath(value)
    if path.anchor != "/" or str(path) != value or ".." in path.parts or not value.isprintable():
        raise ValueError
    return path

try:
    directory = absolute(sys.argv[1])
    matches = {}
    for mount in json.load(sys.stdin):
        dest = absolute(mount["Destination"])
        if dest == directory or dest in directory.parents:
            matches.setdefault(dest, []).append(mount)
    deepest = max(matches, key=lambda path: len(path.parts))
    selected, = matches[deepest]
    if selected["Type"] not in ("bind", "volume") or not directory.name:
        raise ValueError
    print(absolute(selected["Source"]) / directory.relative_to(deepest))
except (KeyError, TypeError, ValueError):
    raise SystemExit(1) from None
' "$pg_dir")
host_dir=$(readlink -e -- "$pg_path")
guest_dir=$(docker exec "$pg_id" readlink -f -- "$pg_dir")
[[ $guest_dir == "$pg_dir" && $host_dir == "$pg_path" && -d $host_dir ]]
host_id=$(stat -Lc '%d:%i' -- "$host_dir")
guest_id=$(docker exec "$pg_id" stat -Lc '%d:%i' -- "$pg_dir")
[[ $host_id =~ ^[0-9]+:[1-9][0-9]*$ && $host_id == "$guest_id" ]]
current_id=$(docker inspect -f '{{.Id}}' sub2api-postgres)
[[ $current_id == "$pg_id" ]]
storage database "$host_dir"
'''

DOCKER_PROBE = r'''
docker_root=$(docker info -f '{{.DockerRootDir}}')
[[ $docker_root == /* ]]
storage docker "$docker_root"
if [[ -e /var/lib/containerd ]]; then storage containerd /var/lib/containerd; else storage containerd "$docker_root"; fi
storage temporary /tmp
''' + POSTGRES_STORAGE + r'''
image=$(docker inspect -f '{{.Image}}' "$container")
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]]
size=$(docker image inspect -f '{{.Size}}' "$image")
printf 'image_bytes=%s\ndatabase_bytes=%s\n' "$size" "$database"
'''

PROBES = {
    'vm': STORAGE_PROBE + r'''
container=sub2api-dev
pg_client=(sh -c 'exec psql -U "${POSTGRES_USER:-sub2api}" -d sub2api_dev "$@"' sh)
storage source /opt/sub2api-src
input=/opt/sub2api-deploy/release-input
if [[ ! -e $input && ! -L $input ]]; then input=/opt/sub2api-deploy; fi
storage input "$input"
gates=/opt/sub2api-deploy/release-gates
if [[ ! -e $gates && ! -L $gates ]]; then gates=/opt/sub2api-deploy; fi
storage gates "$gates"
data=$(du -sb -- /opt/sub2api-deploy/data-dev | awk '{print $1}')
printf 'data_bytes=%s\n' "$data"
exited=$(docker ps -a --filter status=exited --format '{{.Names}}' | awk '/^sub2api-dev-pre/ {count++} END {print count+0}')
printf 'exited_containers=%s\n' "$exited"
''' + DOCKER_PROBE,
    'racknerd': STORAGE_PROBE + r'''
container=$(sed -n 's/^container=//p' /opt/sub2api/active-app)
[[ $container =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}$ ]]
pg_client=(psql -U sub2api -d sub2api)
redis=$(docker exec sub2api-redis awk '/^VmRSS:/ && $3=="kB" {printf "%.0f\n", $2*1024}' /proc/1/status)
data=$(du -sb -- /opt/sub2api/data | awk '{print $1}')
logs=0
if [[ -d /opt/sub2api/data/logs ]]; then logs=$(du -sb -- /opt/sub2api/data/logs | awk '{print $1}'); fi
printf 'log_bytes=%s\n' "$logs"
printf 'redis_bytes=%s\ndata_bytes=%s\n' "$redis" "$data"
storage release /opt/sub2api/releases
storage automated /opt/sub2api/backups/automated
storage state /opt/sub2api/backups/release-state
storage data /opt/sub2api/data
inventory archives /opt/sub2api/releases 2 candidate.tar.gz 1
inventory automated /opt/sub2api/backups/automated 1 'sub2api-*.tar.age' 2
{
find /opt/sub2api/backups/automated -xdev -maxdepth 1 -type f -links 1 -mmin -2880 ! -newermt now \
  -name 'sub2api-*.tar.age' -printf '%f %s\n' || exit 1
find /opt/sub2api/backups/release-state -xdev -mindepth 2 -maxdepth 2 -type f -links 1 -mmin -2880 ! -newermt now \
  -name recovery-point.age -printf '%P %s\n'
} | awk '
  /^[1-9][0-9]*-[0-9a-f]+-[0-9]+-[0-9a-f]+\/recovery-point\.age / {if ($2>release) release=$2}
  /^sub2api-[0-9]+-[0-9a-f]+-[0-9]+-[0-9a-f]+-[0-9]+T[0-9]+Z\.tar\.age / {if ($2>release) release=$2}
  /^sub2api-[0-9]+T[0-9]+Z\.tar\.age / && length($1)==32 {
    if ($1>latest) {prior=latest; previous=size; latest=$1; size=$2}
    else if ($1>prior) {prior=$1; previous=$2} }
  END {printf "latest_daily_bytes=%.0f\nprevious_daily_bytes=%.0f\nrecent_release_bytes=%.0f\n", size,previous,release}'
''' + DOCKER_PROBE,
    'backup': STORAGE_PROBE + r'''
storage root /srv/sub2api-backups
storage daily /srv/sub2api-backups/daily
inventory daily /srv/sub2api-backups/daily 1 'sub2api-*.tar.age' 1
releases=/srv/sub2api-backups/releases
if [[ -e $releases || -L $releases ]]; then
  storage releases "$releases"
  if [[ -n ${release_profile:-} ]]; then
    profile_dir="$releases/$release_profile"
    missing=1
    if [[ -e $profile_dir || -L $profile_dir ]]; then
      [[ -d $profile_dir && ! -L $profile_dir ]]
      parent_device=$(stat -Lc %d -- "$releases")
      profile_device=$(stat -Lc %d -- "$profile_dir")
      [[ $profile_device == "$parent_device" ]]
      missing=0
    fi
    printf 'release_profile_missing=%s\n' "$missing"
  fi
  inventory releases "$releases" 3 artifact.tar.age 1
else
  [[ -z ${release_profile:-} ]]
  storage releases /srv/sub2api-backups
  printf 'releases_count=0\nreleases_bytes=0\nreleases_largest_bytes=0\nreleases_older_bytes=0\n'
fi
''',
}


def measure(runner: SSHRunner, node: str, role: str, *, release_id: str | None = None) -> dict[str, int]:
    fields = {f'{name}_{field}' for name in FILESYSTEMS[role] for field in ('device', 'free_bytes', 'free_inodes')}
    fields.update(f'{name}_{field}' for name in INVENTORIES[role] for field in ('count', 'bytes', 'largest_bytes', 'older_bytes'))
    fields.update(MEASUREMENTS[role])
    profile = ''
    if release_id is not None:
        if role not in ('racknerd', 'backup') or not RELEASE_ID.fullmatch(release_id):
            raise RuntimeError('invalid capacity measurement identity')
        profile = release_id.split('-')[0]
        fields.update(f'{name}_allocation_unit' for name in FILESYSTEMS[role])
        if role == 'backup':
            fields.add('release_profile_missing')
    script = f'release_profile={profile}\n' + PROBES[role] if profile else PROBES[role]
    values = runner.run(node, script, fields, timeout=120).values
    if set(values) != fields or any(not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,17}', value)
                                    for value in values.values()):
        raise RuntimeError(f'{role} capacity measurement invalid')
    result = {field: int(value) for field, value in values.items()}
    if any(result[field] == 0 for field in MEASUREMENTS[role] & {'database_bytes', 'image_bytes', 'redis_bytes', 'data_bytes'}):
        raise RuntimeError(f'{role} capacity measurement empty')
    for name in INVENTORIES[role]:
        if not (result[f'{name}_older_bytes'] <= result[f'{name}_bytes'] and
                result[f'{name}_largest_bytes'] <= result[f'{name}_bytes']):
            raise RuntimeError(f'{role} inventory inconsistent')
    if release_id is not None:
        allocation_units(role, result)
    return result


def allocation_units(role: str, observed: dict) -> dict[str, int]:
    """GNU stat -f %S is statvfs.f_frsize, not the preferred I/O size."""
    units = {}
    devices = {}
    for name in FILESYSTEMS[role]:
        device = observed.get(name + '_device')
        unit = observed.get(name + '_allocation_unit')
        if (type(device) is not int or not 0 <= device < 10 ** 18 or type(unit) is not int
                or not 512 <= unit < 10 ** 18 or devices.setdefault(device, unit) != unit):
            raise RuntimeError('unproven release-v2 storage allocation unit')
        units[name] = unit
    return units


def allocated(size: int, unit: int) -> int:
    return (size + unit - 1) // unit * unit


def filesystem_peaks(role: str, observed: dict, phases: dict, reserve: int, vm_floor: int = 0,
                     inode_costs: dict | None = None) -> list[dict]:
    devices = {}
    for name in FILESYSTEMS[role]:
        devices.setdefault(observed[f'{name}_device'], []).append(name)
    results = []
    for names in devices.values():
        free = min(observed[f'{name}_free_bytes'] for name in names)
        inodes = min(observed[f'{name}_free_inodes'] for name in names)
        required_inodes = max(1, sum((inode_costs or {}).get(name, 0) for name in names))
        writes = {phase: sum(costs.get(name, 0) for name in names) for phase, costs in phases.items()}
        peak = max(writes.values())
        required = peak + reserve
        if role == 'vm' and 'docker' in names:
            required = max(required, vm_floor + max(writes['pre_build'], writes['post_build']))
        results.append({'paths': names, 'free_bytes': free, 'free_inodes': inodes, 'phase_bytes': writes,
                        'peak_write_bytes': peak, 'reserve_bytes': reserve, 'required_bytes': required,
                        'required_inodes': required_inodes, 'shortfall_inodes': max(0, required_inodes - inodes),
                        'shortfall_bytes': max(0, required - free),
                        'sufficient': free >= required and inodes >= required_inodes})
    return results


def migration_kind(run_dir: Path, release_id: str) -> str:
    try:
        manifest = json.loads(read_replaceable_text(run_dir / 'manifest.json'))
        snapshot = json.loads(read_replaceable_text(run_dir / 'production-snapshot.json'))
    except FileNotFoundError:
        return 'unknown'
    if (manifest.get('release_id') != release_id or not manifest.get('migration_catalog')
            or ('production_snapshot_sha256' in manifest and manifest['production_snapshot_sha256'] != snapshot_sha256(snapshot))):
        raise RuntimeError('capacity migration identity mismatch')
    plan = plan_migrations(manifest['migration_catalog'], snapshot['schema_migrations'])
    if (plan != snapshot.get('plan') or not plan['existing_checksums_verified']
            or plan['catalog_sha256'] != manifest.get('catalog_sha256')):
        raise RuntimeError('capacity migration plan mismatch')
    if not plan['pending']:
        return 'none'
    if all(EMPTY_TABLE_MIGRATIONS.get(item['filename']) == item['checksum'] for item in plan['pending']):
        return 'empty_table'
    return 'unknown'


def migration_319_329_budget_binding(manifest: dict, snapshot: dict) -> dict | None:
    """Identify the plan whose 256 MiB budget is being evaluated."""
    release_id = manifest.get('release_id')
    target = manifest.get('commit_sha')
    report = manifest.get('recovery_gate')
    profile = manifest.get('profile')
    if (manifest.get('schema') != 2 or profile not in _BUDGET_PROFILES
            or manifest.get('deployment_mode') != 'downtime' or 'online_migration' in manifest
            or not isinstance(release_id, str) or not RELEASE_ID.fullmatch(release_id)
            or not isinstance(target, str) or not re.fullmatch(r'[0-9a-f]{40}', target)
            or not release_id.startswith(f'{profile}-{target[:12]}-')
            or not isinstance(report, dict) or report.get('mode') != 'full'
            or report.get('base_commit') != _BUDGET_SOURCE_COMMIT
            or report.get('target_commit') != target
            or snapshot.get('production_current_commit_sha') != _BUDGET_SOURCE_COMMIT
            or snapshot.get('current_image_id') != _BUDGET_SOURCE_IMAGE
            or manifest.get('production_current_image_id') != _BUDGET_SOURCE_IMAGE
            or manifest.get('catalog_sha256') != _BUDGET_CATALOG_SHA256
            or manifest.get('checksum_policy_sha256') != _BUDGET_CHECKSUM_POLICY_SHA256):
        return None
    snapshot_digest = snapshot_sha256(snapshot)
    if (manifest.get('production_snapshot_sha256') != snapshot_digest
            or snapshot_digest != _BUDGET_SOURCE_SNAPSHOT_SHA256):
        return None
    catalog, applied = manifest.get('migration_catalog'), snapshot.get('schema_migrations')
    if not isinstance(catalog, list) or len(catalog) != 380 or not isinstance(applied, list) or len(applied) != 369:
        return None
    try:
        plan = plan_migrations(catalog, applied)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    if (plan != snapshot.get('plan') or not plan['existing_checksums_verified']
            or len(plan['existing']) != 369 or plan['unknown'] or plan['conflicts']
            or plan['catalog_sha256'] != _BUDGET_CATALOG_SHA256
            or plan['checksum_policy_sha256'] != _BUDGET_CHECKSUM_POLICY_SHA256):
        return None
    pending = plan['pending']
    if ([entry['filename'][:4] for entry in pending] != [f'{n}_' for n in range(319, 330)]
            or any(entry['non_transactional'] for entry in pending)):
        return None
    return {
        'release_id': release_id,
        'profile': profile,
        'deployment_mode': 'downtime',
        'target_commit': target,
        'baseline_commit': _BUDGET_SOURCE_COMMIT,
        'baseline_image_id': _BUDGET_SOURCE_IMAGE,
        'manifest_sha256': hashlib.sha256(canonical_json(manifest)).hexdigest(),
        'production_snapshot_sha256': snapshot_digest,
        'catalog_sha256': _BUDGET_CATALOG_SHA256,
        'checksum_policy_sha256': _BUDGET_CHECKSUM_POLICY_SHA256,
        'pending': [{key: entry[key] for key in ('filename', 'checksum', 'non_transactional')} for entry in pending],
        'migration_bytes': MIGRATION_319_329_BUDGET_BYTES,
    }


def _verify_capacity_recovery_binding(manifest: dict) -> None:
    from .recovery_evidence import verify_reviewed_report

    verify_reviewed_report(manifest['recovery_gate'], workspace=WORKSPACE)


def signed_migration_capacity_record(manifest: dict, evidence: dict) -> dict:
    measured = verify_migration_capacity_evidence(manifest, evidence)
    return {
        'authority': 'signed_vm_gate',
        'manifest_sha256': hashlib.sha256(canonical_json(manifest)).hexdigest(),
        'evidence_sha256': hashlib.sha256(canonical_json(measured)).hexdigest(),
    }


_MIGRATION_WORKLOAD_PROBE = r'''
import sys

try:
    program = sys.stdin.buffer.read(65537)
    if len(program) > 65536:
        raise ValueError
    vm = {'__name__': 'migration_workload_probe'}
    exec(compile(program, 'vm_migration_capacity.py', 'exec'), vm)
    container = vm['command']('docker', 'inspect', '-f', '{{.Id}}', vm['PG_CONTAINER']).decode().strip()
    before, paths = vm['observe'](container, 'sub2api')
    rows = vm['workload_counts'](container, 'sub2api')
    after, current_paths = vm['observe'](container, 'sub2api')
    stable = ('database_oid', 'container_started', 'postmaster_started', 'system_identifier', 'server_version_num', 'settings', 'migrations')
    if paths != current_paths or any(before[key] != after[key] for key in stable):
        raise ValueError
    devices = {vm['directory_identity'](path)[0] for path in paths.values()}
    temporary = paths['temp'] / 'pgsql_tmp'
    if temporary.exists() or temporary.is_symlink():
        devices.add(vm['directory_identity'](temporary)[0])
    if len(devices) != 1:
        raise ValueError
    print('migration_database_device=' + str(devices.pop()))
    print('migration_settings_sha256=' + vm['settings_digest'](after))
    print('migration_history_sha256=' + vm['digest'](after['migrations']))
    print('migration_workload=' + vm['canonical'](rows).decode())
except Exception:
    raise SystemExit(1) from None
'''


def migration_capacity_covers_production(runner: SSHRunner, node: str, database_device: int, snapshot: dict,
                                        manifest: dict, measured: dict) -> bool:
    """Recheck the live migration workload via the same read-only VM observations."""
    script = 'python3 -I -B -c ' + shlex.quote(_MIGRATION_WORKLOAD_PROBE)
    allowed = {'migration_database_device', 'migration_settings_sha256', 'migration_history_sha256', 'migration_workload'}
    try:
        program = Path(__file__).with_name('vm_migration_capacity.py').read_bytes()
        source_digest = manifest['release_asset_sha256'].get(skill_asset_path('release/vm_migration_capacity.py'))
        if hashlib.sha256(program).hexdigest() != source_digest:
            return False
        values = runner.run_with_sensitive_input(node, script, allowed, bytearray(program), timeout=125).values
        workload = json.loads(values['migration_workload'])
    except (KeyError, OSError, RuntimeError, ValueError):
        return False
    history_sha = hashlib.sha256(canonical_json(snapshot['schema_migrations'])).hexdigest()
    # Both callers verify the complete signed observation before this live probe.
    # A historical single-run Gate covers only the original restored row counts.
    limits = measured.get('growth_trial', measured)['workload_rows_before']
    return (set(values) == allowed and values['migration_database_device'] == str(database_device)
            and values['migration_history_sha256'] == history_sha
            and values['migration_settings_sha256'] == measured['postgres_settings_sha256']
            and isinstance(workload, dict) and workload.keys() == WORKLOAD_TABLES
            and all(type(count) is int and 0 <= count <= limits[table]
                    for table, count in workload.items()))


def backup_estimates(rack: dict, backup: dict) -> dict:
    latest, previous = rack['latest_daily_bytes'], rack['previous_daily_bytes']
    recent = rack['recent_release_bytes']
    if rack['log_bytes'] > rack['data_bytes'] or (previous and not latest):
        raise RuntimeError('capacity backup history inconsistent')
    daily_data = rack['data_bytes'] - rack['log_bytes']
    if previous <= daily_data:
        previous = 0
    if latest <= daily_data:
        latest, previous = previous, 0
    if recent <= rack['data_bytes']:
        recent = 0
    non_database = rack['redis_bytes'] + rack['data_bytes']
    if latest or recent:
        source = 'recent_daily' if latest else 'recent_release'
        daily = max(latest, previous, non_database - rack['log_bytes']) if latest else max(recent, non_database)
        base = max(daily + rack['log_bytes'], recent) if latest else daily
        growth = max(ARCHIVE_MARGIN, latest - previous if previous else base // 10)
    else:
        source = 'physical_fallback'
        base = max(rack['database_bytes'] + non_database, rack['automated_largest_bytes'],
                   backup['daily_largest_bytes'], backup['releases_largest_bytes'])
        daily = base
        growth = ARCHIVE_MARGIN + base // 10
    return {'backup_source': source, 'growth_bytes': growth, 'encrypted_bytes': base + growth,
            'next_daily_bytes': max(base + growth, daily + 2 * growth)}


LIVE_FIELDS = {'cpu_limit', 'cpu_available', 'cpu_millicores', 'memory_bytes', 'memory_available_bytes',
               'pg_connections', 'pg_limit', 'redis_connections', 'redis_limit', 'file_descriptors',
               'fd_limit', 'fd_available', 'candidate_port', 'port_available'}


def measure_live_capacity(runner: SSHRunner, node: str, *, candidate_port: int | None = None) -> dict:
    if candidate_port is not None and (type(candidate_port) is not int or candidate_port not in (18080, 18081)):
        raise RuntimeError('invalid live capacity port')
    source = Path(__file__).with_name('bluegreen_peak.py').read_text(encoding='utf-8')
    script = "set -Eeuo pipefail\npython3 -I -B - <<'SUB2API_CAPACITY'\n" + source + '''
try:
    for key, value in live_capacity().items():
        print(f'{key}={value}')
except Exception:
    raise SystemExit(1) from None
SUB2API_CAPACITY'''
    if candidate_port is not None:
        script = script.replace('live_capacity().items()', f'live_capacity({candidate_port}).items()')
    values = runner.run(node, script, LIVE_FIELDS, timeout=120).values
    if set(values) != LIVE_FIELDS or any(not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,18}', value)
                                       for value in values.values()):
        raise RuntimeError('invalid dual instance live measurement')
    return {name: int(value) for name, value in values.items()}


def dual_instance_budget(peak: dict, live: dict) -> dict:
    validate_peak(peak)
    zero_allowed = {'port_available', 'cpu_available', 'cpu_millicores', 'memory_available_bytes', 'fd_available'}
    if (set(live) != LIVE_FIELDS or any(type(value) is not int or not 0 <= value < 2 ** 63
                                      or (value == 0 and name not in zero_allowed) for name, value in live.items())
            or live['cpu_available'] > live['cpu_limit'] or live['candidate_port'] not in {18080, 18081}
            or live['port_available'] not in {0, 1}):
        raise RuntimeError('unproven dual instance live capacity')
    available = {'cpu_millicores': live['cpu_available'], 'memory_bytes': live['memory_available_bytes'],
                 'pg_connections': live['pg_limit'] - live['pg_connections'],
                 'redis_connections': live['redis_limit'] - live['redis_connections'],
                 'file_descriptors': min(live['fd_available'], live['fd_limit']), 'port': live['port_available']}
    required = {field: (5 * max(peak[field], live[field]) + 3) // 4 for field in available if field != 'port'}
    required['port'] = 1
    shortfall = {field: max(0, required[field] - free) for field, free in available.items()}
    storage = {'docker': 'docker', 'containerd': 'docker', 'data': 'data', 'database': 'database'}
    disk = {path: peak[source + '_bytes'] + ARCHIVE_MARGIN for path, source in storage.items()}
    inodes = {path: peak[source + '_inodes'] + INODE_MARGIN for path, source in storage.items()}
    return {'vm_peak': peak, 'live': live, 'available': available, 'required': required, 'shortfall': shortfall,
            'additional_disk_bytes': disk, 'additional_disk_inodes': inodes, 'sufficient': not any(shortfall.values())}


def release_transport_v2(manifest: dict) -> bool:
    """The signed helper closure selects the protocol, never the profile alone."""
    assets = manifest.get('release_asset_sha256', {})
    names = ('backup.sh', 'backup-upload.sh', 'promote-backup.sh')
    signed = [assets.get(skill_asset_path('maintenance/release/' + name)) for name in names]
    if not any(signed):
        if capacity_v1(manifest):
            raise RuntimeError('missing release backup transport assets for the signed capacity policy')
        return False
    scripts = [(MAINTENANCE_ROOT / name).read_bytes() for name in names]
    matches = [hashlib.sha256(script).hexdigest() == digest for script, digest in zip(scripts, signed)]
    if not any(matches):
        # An older signed closure must still use its original, larger budget.
        if capacity_v1(manifest):
            raise RuntimeError('release backup transport differs from the signed capacity policy')
        return False
    if (not all(matches) or manifest.get('schema') != 2 or b'backup_upload_send_release ' not in scripts[0]
            or b'backup_upload_send_release()' not in scripts[1] or b'RELEASE_TRANSPORT_V2' not in scripts[2]):
        raise RuntimeError('inconsistent release backup transport assets')
    return True


def release_store_phases(observed: dict, encrypted: int, daily: int, *, sealed: bool = False,
                         fixed_reserve: bool = False) -> dict:
    units = allocation_units('backup', observed)
    block = units['releases']
    # Staging becomes the final directory. The profile can still be absent
    # after upload, but the payload and three sidecars are already paid.
    missing = observed.get('release_profile_missing', 1)
    if type(missing) is not int or missing not in (0, 1):
        raise RuntimeError('unproven release-v2 profile directory')
    pending = missing * block
    if not sealed:
        pending += allocated(encrypted, block) + 4 * block
    # scheduled-v1 has one private directory and one checksum sidecar.
    daily_unit = units['daily']
    daily_write = allocated(daily, daily_unit) + (2 * daily_unit if fixed_reserve else 0)
    return {'promotion': {'releases': pending},
            'next_daily': {'releases': pending, 'daily': daily_write}}


def release_backup_phases(rack: dict, encrypted: int, daily: int, migration: int, *,
                          sealed: bool = False, extract: int = 0) -> dict[str, dict[str, int]]:
    units = allocation_units('racknerd', rack)
    block = units['state']
    point = allocated(encrypted, block)
    dump = allocated(daily, units['automated'])
    redis = allocated(rack['redis_bytes'], units['docker'])
    # Two point checksums, two receipts (result can exceed one small block)
    # and both receipt checksums. Retain only age + result and their checksums
    # after successful cleanup. No credit for such cleanup in the peak.
    receipts = allocated(2048, block) + 5 * block
    retained = 0 if sealed else point + receipts - 3 * block
    both = 0 if sealed else 2 * point + receipts
    # Payload estimates include members. Count the fixed work directories
    # separately, including the root, and a block for the source listing.
    capture_dirs = 13 * block
    daily_tree = dump + 11 * units['automated']  # temp, active-app, payload and subdirectories
    costs = {'database': allocated(migration, units['database'])}
    return {
        **({} if sealed else {
            'redis_capture': {'docker': redis, 'state': point + capture_dirs},
            'online_backup': {'state': max(both, 2 * point + capture_dirs + block)},
        }),
        'migration': {**costs, 'state': both},
        'rollback_extract': {**costs, 'state': both + max(point + capture_dirs, allocated(extract, block))},
        'daily_redis': {**costs, 'state': retained, 'docker': redis, 'automated': daily_tree},
        'next_daily': {**costs, 'state': retained, 'automated': daily_tree + dump},
        'pending_cleanup_redis': {**costs, 'state': both, 'docker': redis, 'automated': daily_tree},
        'pending_cleanup_daily': {**costs, 'state': both, 'automated': daily_tree + dump},
    }


def plan_capacity(profile: dict, observations: dict, mode: str, candidate: dict | None = None,
                  migration: str = 'unknown', dual_instance: dict | None = None, *,
                  transport_v2: bool = False, fixed_reserve: bool = False) -> dict:
    database = observations['racknerd']['database_bytes']
    migration_bytes = {'none': 0, 'empty_table': ARCHIVE_MARGIN}.get(migration, database)
    return _plan_capacity(profile, observations, mode, candidate, migration, migration_bytes, dual_instance,
                          transport_v2=transport_v2, fixed_reserve=fixed_reserve)


def estimate_migration_319_329_capacity(profile: dict, observations: dict, manifest: dict, snapshot: dict,
                                            candidate: dict | None = None) -> dict | None:
    """Recompute the normal filesystem peaks under the proposed fixed budget."""
    binding = migration_319_329_budget_binding(manifest, snapshot)
    if binding is None or not release_transport_v2(manifest):
        return None
    result = _plan_capacity(profile, observations, 'full', candidate, f"profile_{binding['profile']}_estimate",
                            MIGRATION_319_329_BUDGET_BYTES, None, transport_v2=True, fixed_reserve=capacity_v1(manifest))
    result['estimated_sufficient'] = result['status'] == 'verified'
    result['status'] = 'diagnostic_only'
    result['binding'] = binding
    return result


def _plan_capacity(profile: dict, observations: dict, mode: str, candidate: dict | None, migration: str,
                   migration_bytes: int, dual_instance: dict | None, *, transport_v2: bool,
                   fixed_reserve: bool = False) -> dict:
    if fixed_reserve and not transport_v2:
        raise RuntimeError("fixed release capacity policy requires the signed release-v2 transport")
    rack = observations['racknerd']
    estimates = backup_estimates(rack, observations['backup'])
    encrypted, daily = estimates['encrypted_bytes'], estimates['next_daily_bytes']
    database = rack['database_bytes']
    image = max(rack['image_bytes'], observations.get('vm', {}).get('image_bytes', 0))
    archive = image if candidate is None else candidate['candidate_size']
    if candidate is not None:
        image = max(image, archive, candidate['unpacked_bytes'])
    estimates.update(image_bytes=image, archive_bytes=archive, migration_kind=migration, migration_bytes=migration_bytes)
    if fixed_reserve:
        estimates['capacity_policy'] = CAPACITY_POLICY
    installed = {'release': archive, 'docker': image, 'containerd': image}
    rack_phases = {
        'upload': {'release': 2 * archive},
        'image_import': {**installed, 'temporary': image},
    }
    if transport_v2:
        estimates['release_transport'] = 'release-v2'
        units = allocation_units('racknerd', rack)
        installed = {name: allocated(size, units[name]) for name, size in installed.items()}
        rack_phases['upload'] = {'release': 2 * installed['release']}
        rack_phases['image_import'] = {**installed, 'temporary': allocated(image, units['temporary'])}
        for phase, costs in release_backup_phases(rack, encrypted, daily, migration_bytes).items():
            rack_phases[phase] = {**installed, **costs, 'docker': installed['docker'] + costs.get('docker', 0)}
        backup_phases = release_store_phases(observations['backup'], encrypted, daily, fixed_reserve=fixed_reserve)
    else:
        retained = {**installed, 'automated': encrypted, 'state': encrypted, 'database': migration_bytes}
        rack_phases.update({
            'redis_capture': {**installed, 'docker': image + rack['redis_bytes'], 'automated': encrypted},
            'online_backup': {**installed, 'automated': 3 * encrypted, 'state': 2 * encrypted},
            'migration': {**retained, 'state': 2 * encrypted},
            'rollback_extract': {**retained, 'state': 3 * encrypted},
            'daily_redis': {**retained, 'docker': image + rack['redis_bytes'], 'automated': encrypted + daily},
            'next_daily': {**retained, 'automated': encrypted + 2 * daily},
        })
        backup_phases = {'promotion': {'daily': encrypted, 'releases': encrypted},
                         'next_daily': {'daily': encrypted + daily, 'releases': encrypted}}
    if dual_instance is not None:
        for costs in rack_phases.values():
            for path, growth in dual_instance['additional_disk_bytes'].items():
                costs[path] = costs.get(path, 0) + (allocated(growth, units[path]) if transport_v2 else growth)
    phases = {'racknerd': rack_phases, 'backup': backup_phases}
    reserves = {'racknerd': rack_free_bytes(profile, fixed_reserve),
                'backup': backup_free_bytes(profile, fixed_reserve, reserve=True)}
    vm_floor = 0
    if candidate is None:
        vm = observations['vm']
        restore = mode != 'fast'
        snapshot = 2 * encrypted if restore else 0
        compatibility = rack['image_bytes'] if restore else 0
        probe_db = database if restore else vm['database_bytes']
        probe_growth = max(GIB, probe_db // 4)
        probe_data = rack['data_bytes'] + rack['redis_bytes'] if restore else vm['data_bytes']
        estimates.update(snapshot_bytes=snapshot, probe_database_bytes=probe_db, probe_growth_bytes=probe_growth)
        built = {'docker': image + compatibility, 'containerd': image, 'source': GIB}
        probe = {**built, 'database': probe_db + probe_growth, 'gates': snapshot + probe_data}
        phases['vm'] = {
            'pre_build': {'input': snapshot + compatibility},
            'build': {**built, 'temporary': image, 'input': snapshot},
            'post_build': {**built, 'input': snapshot},
            'restore': probe,
            'gate_output': {**probe, 'database': probe['database'] + (probe_db if migration == 'unknown' else migration_bytes),
                            'gates': probe['gates'] + 2 * archive},
        }
        if restore:
            rack_phases['snapshot_redis'] = {'release': snapshot, 'docker': rack['redis_bytes']}
            rack_phases['snapshot'] = {'release': 2 * snapshot + compatibility}
            if transport_v2:
                snapshot_cost = 2 * allocated(encrypted, units['release'])
                rack_phases['snapshot_redis'] = {'release': snapshot_cost,
                                                 'docker': allocated(rack['redis_bytes'], units['docker'])}
                rack_phases['snapshot'] = {'release': 2 * snapshot_cost + allocated(compatibility, units['release'])}
            phases['vm']['load_compatibility'] = {'input': snapshot + compatibility, 'docker': compatibility,
                                                  'temporary': compatibility, 'containerd': compatibility}
            phases['vm']['extract'] = {**built, 'input': snapshot, 'gates': snapshot}
        reserves['vm'] = profile['minimum_free_after_bytes']
        vm_floor = max(8 * GIB, 2 * (vm['database_bytes'] + vm['image_bytes']) + GIB) + 1
    nodes = {}
    for role, costs in phases.items():
        observed = observations[role]
        inodes = dual_instance['additional_disk_inodes'] if role == 'racknerd' and dual_instance else None
        filesystems = filesystem_peaks(role, observed, costs, reserves[role], vm_floor, inode_costs=inodes)
        review = {'eligible_bytes': None, 'credited_bytes': 0,
                  'older_bytes': {name: observed[f'{name}_older_bytes'] for name in INVENTORIES[role]},
                  'retained_bytes': {name: observed[f'{name}_bytes'] - observed[f'{name}_older_bytes']
                                     for name in INVENTORIES[role]}}
        if role == 'vm':
            review['exited_containers'] = observed['exited_containers']
        nodes[role] = {'measurements': observed, 'filesystems': filesystems, 'cleanup_review': review,
                       'sufficient': all(item['sufficient'] for item in filesystems)}
    if dual_instance is not None:
        dual_instance['resources_sufficient'] = dual_instance['sufficient']
        dual_instance['disk_sufficient'] = nodes['racknerd']['sufficient']
        dual_instance['sufficient'] &= dual_instance['disk_sufficient']
        nodes['racknerd']['sufficient'] = dual_instance['sufficient']
    return {'nodes': nodes, 'estimates': estimates,
            'status': 'verified' if all(node['sufficient'] for node in nodes.values()) else 'insufficient'}


def check_peak_capacity(runner: SSHRunner, environment: DeploymentEnvironment, profile: dict, run_dir: Path,
                        release_id: str, mode: str, candidate_size: int | None = None, *,
                        gate_manifest: dict | None = None, gate_evidence: dict | None = None,
                        signed_gate_dir: Path | None = None) -> dict:
    if not RELEASE_ID.fullmatch(release_id) or run_dir.is_symlink() or mode not in {'fast', 'specialized', 'full'}:
        raise RuntimeError('invalid peak capacity context')
    path = run_dir / ('capacity-preflight.json' if candidate_size is None else 'capacity-production.json')
    report = {'schema': 1, 'release_id': release_id, 'mode': mode, 'checked_at': int(time.time()), 'status': 'unproven'}
    try:
        candidate = None
        peak = None
        transport_v2 = False
        fixed_reserve = False
        if requires_profile(release_id.split('-')[0], 297):
            manifest = gate_manifest if candidate_size is not None else json.loads(read_replaceable_text(run_dir / 'manifest.json'))
            if (not isinstance(manifest, dict) or manifest.get('release_id') != release_id
                    or manifest.get('profile') != release_id.split('-')[0]
                    or manifest.get('deployment_mode') not in ('blue-green', 'downtime')):
                raise RuntimeError('unproven capacity deployment identity')
            transport_v2 = release_transport_v2(manifest)
            fixed_reserve = capacity_v1(manifest)
            if manifest['deployment_mode'] == 'blue-green':
                if candidate_size is None:
                    report['dual_instance'] = {'status': 'pending_vm_peak'}
                else:
                    peak = (gate_evidence or {}).get('dual_instance_peak')
                    validate_peak(peak)
                    drill = gate_evidence.get('bluegreen_drill')
                    if not isinstance(drill, dict) or not isinstance(drill.get('measurements'), dict) or not isinstance(
                            drill.get('lifecycle'), dict) or not gate_evidence.get('candidate_image_id'):
                        raise RuntimeError('unproven dual instance VM binding')
                    validate_peak(peak, gate_evidence['candidate_image_id'], drill.get('images'),
                                  drill['measurements'].get('launch_ms'), drill['measurements'].get('activated_ms'),
                                  drill['lifecycle'].get('candidate_container_id'))
        nodes = {'racknerd': environment.direct_route['target_node'], 'backup': environment.deployment['backup_upload']['node']}
        if candidate_size is None:
            nodes['vm'] = 'local_vm'
        else:
            archive = run_dir / 'gate' / 'candidate.tar.gz'
            if type(candidate_size) is not int or candidate_size <= 0 or archive.is_symlink() or archive.stat().st_size != candidate_size:
                raise RuntimeError('invalid capacity image size')
            with gzip.open(archive, 'rb') as source:
                unpacked = sum(len(block) for block in iter(lambda: source.read(1024 ** 2), b''))
            if not unpacked:
                raise RuntimeError('empty candidate image')
            candidate = {'candidate_size': candidate_size, 'unpacked_bytes': unpacked}
        report['candidate'] = candidate
        observed = {}
        for role, node in nodes.items():
            environment.assert_current()
            runner.assert_configuration_current()
            observed[role] = (measure(runner, node, role, release_id=release_id)
                              if transport_v2 and role != 'vm' else measure(runner, node, role))
        dual = None
        if peak is not None:
            environment.assert_current()
            runner.assert_configuration_current()
            dual = dual_instance_budget(peak, measure_live_capacity(runner, nodes['racknerd']))
            report['dual_instance'] = dual
        migration = migration_kind(run_dir, release_id)
        report.update(plan_capacity(profile, observed, mode, candidate, migration, dual,
                                    transport_v2=transport_v2, fixed_reserve=fixed_reserve))
        if release_id.split('-', 1)[0] in _BUDGET_PROFILES and mode == 'full' and transport_v2 and migration == 'unknown':
            try:
                snapshot = json.loads(read_replaceable_text(run_dir / 'production-snapshot.json'))
            except FileNotFoundError:
                snapshot = None
            if snapshot is not None:
                diagnostic = estimate_migration_319_329_capacity(profile, observed, manifest, snapshot, candidate)
                if diagnostic is not None:
                    report['migration_capacity_estimate'] = diagnostic
                    if manifest['profile'] == '301':
                        budget = _migration_budget(runner, environment, run_dir, nodes['racknerd'], observed['racknerd'],
                                                   manifest, snapshot, candidate, gate_evidence, signed_gate_dir)
                        if budget is not None:
                            kind, authority = budget
                            report.update(_plan_capacity(profile, observed, mode, candidate, kind,
                                                         MIGRATION_319_329_BUDGET_BYTES, None, transport_v2=True,
                                                         fixed_reserve=fixed_reserve))
                            report['migration_capacity'] = authority
    except Exception as error:
        report['error_type'] = type(error).__name__
        atomic_write(path, canonical_json(report) + b'\n', 0o600)
        raise
    atomic_write(path, canonical_json(report) + b'\n', 0o600)
    if report['status'] != 'verified':
        failed = ','.join(role for role, node in report['nodes'].items() if not node['sufficient'])
        raise RuntimeError(f'insufficient release peak capacity on {failed}')
    return report


def _migration_budget(runner: SSHRunner, environment: DeploymentEnvironment, run_dir: Path, rack_node: str,
                      rack: dict, manifest: dict, snapshot: dict, candidate: dict | None,
                      gate_evidence: dict | None, gate_dir: Path | None) -> tuple[str, dict] | None:
    try:
        migration_capacity_contract(manifest)
        if candidate is None:
            if not manifest.get('created_at', 0) <= int(time.time()) < manifest.get('expires_at', 0):
                return None
            _verify_capacity_recovery_binding(manifest)
            return PROVISIONAL_MIGRATION_CAPACITY, {'authority': 'vm_measurement_pending'}
        if gate_dir != run_dir / 'gate' or gate_dir.is_symlink() or not isinstance(gate_evidence, dict):
            return None
        if 'migration_capacity' not in gate_evidence or gate_evidence.get('candidate_size') != candidate['candidate_size']:
            return None
        from .gate import verify_gate

        # A dict from a caller or an on-disk capacity report cannot authorize production.
        document = verify_gate(gate_dir, TRUSTED_VM_PUBLIC_KEY, manifest['profile'], accepted_schemas=frozenset({2}))
        if document['manifest'] != manifest or document['evidence'] != gate_evidence:
            return None
        _verify_capacity_recovery_binding(manifest)
        authority = signed_migration_capacity_record(manifest, gate_evidence)
        environment.assert_current()
        runner.assert_configuration_current()
        if not migration_capacity_covers_production(runner, rack_node, rack['database_device'], snapshot, manifest,
                                                    gate_evidence['migration_capacity']):
            return None
        return SIGNED_MIGRATION_CAPACITY, authority
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None


def promotion_reserve(report: dict, actual_bytes: int) -> int:
    return max(report['estimates']['next_daily_bytes'], actual_bytes)

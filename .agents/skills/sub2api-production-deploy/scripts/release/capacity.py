from __future__ import annotations

import gzip
import json
import re
import time
from pathlib import Path

from .atomic import atomic_write, canonical_json, read_replaceable_text
from .backup_maintenance import RELEASE_ID, UPLOAD_RESERVE_BYTES
from .bluegreen_peak import validate_peak
from .environment import DeploymentEnvironment
from .migration_planner import plan_migrations
from .production_snapshot import snapshot_sha256
from .profiles import requires_profile
from .ssh import SSHRunner


GIB = 1024 ** 3
ARCHIVE_MARGIN = 64 * 1024 ** 2
INODE_MARGIN = 1024
EMPTY_TABLE_MIGRATIONS = {
    '318_activity_spend_floors.sql': '0d35b795601f4734926b236dd6691b541cd8257613fa83215abe72bf23cd07b3',
}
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
  local name=$1 path=$2 device free inodes
  [[ -d $path && ! -L $path ]]
  device=$(stat -Lc %d -- "$path")
  free=$(df -PB1 -- "$path" | awk 'NR==2 {print $4}')
  inodes=$(df -Pi -- "$path" | awk 'NR==2 {print $4}')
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
find /opt/sub2api/backups/automated -xdev -maxdepth 1 -type f -links 1 -mmin -2880 ! -newermt now \
  -name 'sub2api-*.tar.age' -printf '%f %s\n' | awk '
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
  inventory releases "$releases" 3 artifact.tar.age 1
else
  storage releases /srv/sub2api-backups
  printf 'releases_count=0\nreleases_bytes=0\nreleases_largest_bytes=0\nreleases_older_bytes=0\n'
fi
''',
}


def measure(runner: SSHRunner, node: str, role: str) -> dict[str, int]:
    fields = {f'{name}_{field}' for name in FILESYSTEMS[role] for field in ('device', 'free_bytes', 'free_inodes')}
    fields.update(f'{name}_{field}' for name in INVENTORIES[role] for field in ('count', 'bytes', 'largest_bytes', 'older_bytes'))
    fields.update(MEASUREMENTS[role])
    values = runner.run(node, PROBES[role], fields, timeout=120).values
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
    return result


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


def plan_capacity(profile: dict, observations: dict, mode: str, candidate: dict | None = None,
                  migration: str = 'unknown', dual_instance: dict | None = None) -> dict:
    rack = observations['racknerd']
    estimates = backup_estimates(rack, observations['backup'])
    encrypted, daily = estimates['encrypted_bytes'], estimates['next_daily_bytes']
    database = rack['database_bytes']
    migration_bytes = {'none': 0, 'empty_table': ARCHIVE_MARGIN}.get(migration, database)
    image = max(rack['image_bytes'], observations.get('vm', {}).get('image_bytes', 0))
    archive = image if candidate is None else candidate['candidate_size']
    if candidate is not None:
        image = max(image, archive, candidate['unpacked_bytes'])
    estimates.update(image_bytes=image, archive_bytes=archive, migration_kind=migration, migration_bytes=migration_bytes)
    installed = {'release': archive, 'docker': image, 'containerd': image}
    retained = {**installed, 'automated': encrypted, 'state': encrypted, 'database': migration_bytes}
    rack_phases = {
        'upload': {'release': 2 * archive},
        'image_import': {**installed, 'temporary': image},
        'redis_capture': {**installed, 'docker': image + rack['redis_bytes'], 'automated': encrypted},
        'online_backup': {**installed, 'automated': 3 * encrypted, 'state': 2 * encrypted},
        'migration': {**retained, 'state': 2 * encrypted},
        'rollback_extract': {**retained, 'state': 3 * encrypted},
        'daily_redis': {**retained, 'docker': image + rack['redis_bytes'], 'automated': encrypted + daily},
        'next_daily': {**retained, 'automated': encrypted + 2 * daily},
    }
    if dual_instance is not None:
        for costs in rack_phases.values():
            for path, growth in dual_instance['additional_disk_bytes'].items():
                costs[path] = costs.get(path, 0) + growth
    phases = {'racknerd': rack_phases, 'backup': {
        'promotion': {'daily': encrypted, 'releases': encrypted},
        'next_daily': {'daily': encrypted + daily, 'releases': encrypted},
    }}
    reserves = {'racknerd': profile['minimum_rack_free_bytes'],
                'backup': profile['minimum_backup_free_bytes'] + UPLOAD_RESERVE_BYTES}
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
                        gate_manifest: dict | None = None, gate_evidence: dict | None = None) -> dict:
    if not RELEASE_ID.fullmatch(release_id) or run_dir.is_symlink() or mode not in {'fast', 'specialized', 'full'}:
        raise RuntimeError('invalid peak capacity context')
    path = run_dir / ('capacity-preflight.json' if candidate_size is None else 'capacity-production.json')
    report = {'schema': 1, 'release_id': release_id, 'mode': mode, 'checked_at': int(time.time()), 'status': 'unproven'}
    try:
        candidate = None
        peak = None
        if requires_profile(release_id.split('-')[0], 297):
            manifest = gate_manifest if candidate_size is not None else json.loads(read_replaceable_text(run_dir / 'manifest.json'))
            if (not isinstance(manifest, dict) or manifest.get('release_id') != release_id
                    or manifest.get('profile') != release_id.split('-')[0]
                    or manifest.get('deployment_mode') not in ('blue-green', 'downtime')):
                raise RuntimeError('unproven capacity deployment identity')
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
            observed[role] = measure(runner, node, role)
        dual = None
        if peak is not None:
            environment.assert_current()
            runner.assert_configuration_current()
            dual = dual_instance_budget(peak, measure_live_capacity(runner, nodes['racknerd']))
            report['dual_instance'] = dual
        report.update(plan_capacity(profile, observed, mode, candidate, migration_kind(run_dir, release_id), dual))
    except Exception as error:
        report['error_type'] = type(error).__name__
        atomic_write(path, canonical_json(report) + b'\n', 0o600)
        raise
    atomic_write(path, canonical_json(report) + b'\n', 0o600)
    if report['status'] != 'verified':
        failed = ','.join(role for role, node in report['nodes'].items() if not node['sufficient'])
        raise RuntimeError(f'insufficient release peak capacity on {failed}')
    return report


def promotion_reserve(report: dict, actual_bytes: int) -> int:
    return max(report['estimates']['next_daily_bytes'], actual_bytes)

from __future__ import annotations

import math
import os
import re
import subprocess
import threading
import time
from pathlib import Path


ROLES = ('candidate', 'postgres', 'redis')
MAX_GAP_MS = 10000
CGROUP = Path('/sys/fs/cgroup')
PEAK_FIELDS = {'cpu_millicores', 'memory_bytes', 'docker_bytes', 'data_bytes', 'database_bytes',
               'docker_inodes', 'data_inodes', 'database_inodes', 'container_ids', 'image_ids',
               'started_ms', 'first_sample_ms', 'last_sample_ms', 'finished_ms', 'max_gap_ms',
               'pg_connections', 'redis_connections', 'file_descriptors', 'samples', 'duration_seconds'}


def _identities(values, pattern):
    return (isinstance(values, dict) and set(values) == set(ROLES)
            and all(isinstance(value, str) and re.fullmatch(pattern, value) for value in values.values())
            and len(set(values.values())) == len(ROLES))


def validate_peak(peak: dict, candidate_image_id=None, images=None, launch_ms=None, activated_ms=None,
                  candidate_container_id=None) -> None:
    if (not isinstance(peak, dict) or set(peak) != PEAK_FIELDS
            or not _identities(peak['container_ids'], '[0-9a-f]{64}')
            or not _identities(peak['image_ids'], 'sha256:[0-9a-f]{64}')
            or any(type(peak[key]) is not int or not 0 < peak[key] < 2 ** 63
                   for key in PEAK_FIELDS - {'container_ids', 'image_ids'})
            or peak['samples'] < 2 or peak['duration_seconds'] < 1800):
        raise RuntimeError('unproven dual instance VM peak')
    first, last, gap = peak['first_sample_ms'], peak['last_sample_ms'], peak['max_gap_ms']
    if (gap > MAX_GAP_MS or not 0 <= first - peak['started_ms'] <= gap
            or not 0 <= peak['finished_ms'] - last <= gap
            or not peak['samples'] - 1 <= last - first <= (peak['samples'] - 1) * gap
            or (last - first) // 1000 != peak['duration_seconds']):
        raise RuntimeError('unproven dual instance VM sampling interval')
    if any(value is not None for value in (candidate_image_id, images, launch_ms, activated_ms, candidate_container_id)):
        if (not isinstance(images, dict) or peak['container_ids']['candidate'] != candidate_container_id
                or peak['image_ids'] != {'candidate': candidate_image_id, 'postgres': images.get('postgres'),
                                         'redis': images.get('redis')}
                or type(launch_ms) is not int or type(activated_ms) is not int
                or not peak['started_ms'] <= launch_ms <= first <= activated_ms <= last <= peak['finished_ms']):
            raise RuntimeError('unproven dual instance VM sampling coverage')


def _run(*args: str) -> str:
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                          check=True, timeout=8).stdout.strip()


def _process(container: str, pid=None) -> tuple[Path, Path]:
    if pid is None:
        pid = int(_run('docker', 'inspect', '-f', '{{.State.Pid}}', container))
    process = Path('/proc') / str(pid)
    group = (process / 'cgroup').read_text().strip()
    if pid <= 1 or not re.fullmatch(r'0::/[^/\n][^\n]*', group) or '..' in group:
        raise RuntimeError('unproven container cgroup')
    return process, CGROUP / group[4:]


def _usage(process: Path, group: Path) -> dict:
    cpu = dict(line.split() for line in (group / 'cpu.stat').read_text().splitlines())
    memory = int((group / 'memory.current').read_text())
    descriptors = len(list((process / 'fd').iterdir()))
    if memory <= 0 or descriptors <= 0:
        raise RuntimeError('empty container measurements')
    return {'cpu_usec': int(cpu['usage_usec']), 'memory_bytes': memory, 'file_descriptors': descriptors}


def _redis_clients(info: str) -> tuple[int, int]:
    fields = dict(line.split(':', 1) for line in info.splitlines() if ':' in line)
    connected, limit = int(fields['connected_clients']), int(fields['maxclients'])
    if not 0 < connected <= limit:
        raise RuntimeError('unproven Redis capacity')
    return connected, limit


def _constraints(group, memory_available):
    cpu_limits = {}
    if CGROUP not in group.parents:
        raise RuntimeError('unproven cgroup hierarchy')
    while group != CGROUP:
        quota, period = (group / 'cpu.max').read_text().split()
        if quota != 'max':
            limit = int(quota) * 1000 // int(period)
            used = dict(line.split() for line in (group / 'cpu.stat').read_text().splitlines())
            cpu_limits[group] = (limit, int(used['usage_usec']))
        maximum = (group / 'memory.max').read_text().strip()
        if maximum != 'max':
            available = int(maximum) - int((group / 'memory.current').read_text())
            memory_available = min(memory_available, max(0, available))
        group = group.parent
    return cpu_limits, memory_available


def _host_snapshot(container: str) -> dict:
    process, group = _process(container)
    usage = _usage(process, group)
    affinity = os.sched_getaffinity(int(process.name)) & os.sched_getaffinity(0)
    processors = {f'cpu{number}' for number in affinity}
    rows = [list(map(int, line.split()[1:9])) for line in Path('/proc/stat').read_text().splitlines()
            if line.split()[0] in processors]
    if not rows or len(rows) != len(processors):
        raise RuntimeError('unproven CPU affinity')
    memory = Path('/proc/meminfo').read_text()
    available = int(re.search(r'^MemAvailable:\s+(\d+) kB$', memory, re.M)[1]) * 1024
    constraints, available = _constraints(group, available)
    timestamp = time.monotonic()
    limits = (process / 'limits').read_text()
    allocated, unused, maximum = map(int, Path('/proc/sys/fs/file-nr').read_text().split())
    query = ("SELECT count(*) FILTER (WHERE backend_type='client backend'), "
             "current_setting('max_connections')::int - current_setting('superuser_reserved_connections')::int "
             "- COALESCE(current_setting('reserved_connections',true)::int,0) FROM pg_stat_activity")
    counts = _run('docker', 'exec', 'sub2api-postgres', 'psql', '-XAt', '-v', 'ON_ERROR_STOP=1',
                  '-U', 'sub2api', '-d', 'sub2api', '-c', query)
    usage['pg_connections'], usage['pg_limit'] = map(int, counts.split('|'))
    redis = _run('bash', '-euo', 'pipefail', '-c', r'''
docker inspect sub2api-redis | jq -er '((.[0].Config.Entrypoint // []) + (.[0].Config.Cmd // [])) as $args |
  ($args | index("--requirepass")) as $index | if $index != null then $args[$index+1]
  else ([$args[] | select(startswith("--requirepass=")) | ltrimstr("--requirepass=")] | first) end' |
  docker exec -i sub2api-redis sh -ec 'IFS= read -r REDISCLI_AUTH; export REDISCLI_AUTH; redis-cli --no-auth-warning INFO clients'
''')
    usage['redis_connections'], usage['redis_limit'] = _redis_clients(redis)
    usage.update(identity=(process, group), ticks=sum(map(sum, rows)), idle=sum(row[3] for row in rows),
                 affinity=affinity, constraints=constraints, timestamp=timestamp, memory_available_bytes=available,
                 fd_available=maximum - allocated + unused,
                 fd_limit=int(re.search(r'^Max open files\s+(\d+)', limits, re.M)[1]))
    return usage


def live_capacity(candidate_port=None) -> dict:
    slot = Path('/opt/sub2api/active-app')
    original = slot.read_text()
    fields = dict(line.split('=', 1) for line in original.splitlines())
    container = fields['container']
    if (slot.is_symlink() or len(fields) != len(original.splitlines()) or fields['port'] not in {'18080', '18081'}
            or not re.fullmatch(r'sub2api(?:-candidate-[0-9a-f-]+)?', container)):
        raise RuntimeError('unproven active slot')
    port = 18081 if fields['port'] == '18080' else 18080
    if candidate_port is not None:
        if candidate_port not in (18080, 18081):
            raise RuntimeError('unproven candidate port')
        port = candidate_port
    network = _run('docker', 'inspect', '-f', '{{.HostConfig.NetworkMode}}', container)
    if not network:
        raise RuntimeError('unproven network mode')
    ports = (port, port + 1000) if network == 'host' else (port,)
    result = {'candidate_port': port, 'port_available': 1}
    for index in range(3):
        if index:
            time.sleep(1)
        sample = _host_snapshot(container)
        total = len(sample['affinity']) * 1000
        constraints = sample['constraints']
        result['cpu_limit'] = min([total] + [values[0] for values in constraints.values()])
        if index:
            ticks = sample['ticks'] - previous['ticks']
            idle = sample['idle'] - previous['idle']
            used = sample['cpu_usec'] - previous['cpu_usec']
            elapsed = sample['timestamp'] - previous['timestamp']
            if (sample['identity'] != previous['identity'] or sample['affinity'] != previous['affinity']
                    or constraints.keys() != previous['constraints'].keys() or not 0 <= idle <= ticks or ticks <= 0
                    or used < 0 or elapsed <= 0):
                raise RuntimeError('unproven host CPU')
            available = total * idle // ticks
            for group, (limit, current) in constraints.items():
                prior_limit, prior_usage = previous['constraints'][group]
                if prior_limit != limit or current < prior_usage:
                    raise RuntimeError('unproven cgroup CPU')
                available = min(available, max(0, limit - math.ceil((current - prior_usage) / (1000 * elapsed))))
            result['cpu_available'] = min(result.get('cpu_available', total), available)
            result['cpu_millicores'] = max(result.get('cpu_millicores', 0), math.ceil(used / (1000 * elapsed)))
        for field in ('memory_bytes', 'file_descriptors', 'pg_connections', 'redis_connections'):
            result[field] = max(result.get(field, 0), sample[field])
        for field in ('memory_available_bytes', 'fd_available', 'fd_limit', 'pg_limit', 'redis_limit'):
            result[field] = min(result.get(field, sample[field]), sample[field])
        for target in ports:
            if (_run('ss', '-H', '-ltn', 'sport', '=', f':{target}')
                    or _run('docker', 'ps', '--filter', f'publish={target}', '--format', '{{.ID}}')):
                result['port_available'] = 0
        previous = sample
    if slot.read_text() != original or _process(container) != previous['identity']:
        raise RuntimeError('active slot changed during capacity sampling')
    return result


def _clock_ms():
    return time.monotonic_ns() // 1000000


class PeakSampler:
    def __init__(self, candidate: str, postgres: str, redis: str, candidate_image_id: str,
                 postgres_image_id: str, redis_image_id: str):
        self.containers = (candidate, postgres, redis)
        images = dict(zip(ROLES, (candidate_image_id, postgres_image_id, redis_image_id)))
        if (not _identities(images, 'sha256:[0-9a-f]{64}')
                or any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name) for name in self.containers)):
            raise RuntimeError('invalid VM capacity context')
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._collect, daemon=True)
        self.failed = False
        self.peak = {'samples': 0, 'image_ids': images, 'max_gap_ms': 0}

    def _inspect(self, before_start=False):
        template = '{{.Id}} {{.Image}} {{.State.Status}} {{.State.Pid}} {{.State.StartedAt}} {{.RestartCount}}'
        lines = _run('docker', 'inspect', '-f', template, *self.containers).splitlines()
        if len(lines) != 3:
            raise RuntimeError('incomplete capacity identities')
        ids, processes = {}, {}
        for role, line in zip(ROLES, lines):
            identifier, image, status, pid, started, restarts = line.split()
            created = before_start and role == 'candidate'
            if (image != self.peak['image_ids'][role] or restarts != '0'
                    or status != ('created' if created else 'running') or (int(pid) == 0) != created):
                raise RuntimeError('VM capacity runtime identity changed')
            ids[role] = identifier
            if not created:
                processes[role] = (*_process(identifier, int(pid)), started)
        if not _identities(ids, '[0-9a-f]{64}') or ids != self.peak.setdefault('container_ids', ids):
            raise RuntimeError('VM capacity container changed')
        if before_start:
            self.processes = processes
        elif any(processes[role] != previous for role, previous in self.processes.items()):
            raise RuntimeError('VM capacity process changed')
        else:
            self.processes = processes

    def _storage(self):
        usage = {}
        for name, directory in self.directories.items():
            for field, option in (('bytes', '-b'), ('inodes', '--inodes')):
                amount = int(_run('du', '-s', option, '--', str(directory)).split()[0])
                if amount <= 0:
                    raise RuntimeError('empty VM storage measurement')
                usage[name + '_' + field] = amount
        return usage

    def _snapshot(self) -> dict:
        self._inspect()
        candidate, postgres, redis = (self.peak['container_ids'][role] for role in ROLES)
        usage = _usage(*self.processes['candidate'][:2])
        usage['timestamp'] = _clock_ms()
        usage.update(self._storage())
        usage['docker_bytes'] = int(_run('docker', 'inspect', '--size', '-f', '{{.SizeRw}}', candidate))
        usage['docker_inodes'] = len(_run('docker', 'diff', candidate).splitlines()) + 1
        query = "SELECT count(*) FILTER (WHERE backend_type = 'client backend') FROM pg_stat_activity"
        counts = _run('docker', 'exec', postgres, 'sh', '-c',
                      'exec psql -XAt -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d postgres -c "$1"',
                      'probe', query)
        usage['pg_connections'] = int(counts)
        usage['redis_connections'], _ = _redis_clients(_run('docker', 'exec', redis, 'redis-cli', 'INFO', 'clients'))
        if usage['pg_connections'] <= 0 or usage['docker_bytes'] < 0 or usage['cpu_usec'] < 0:
            raise RuntimeError('invalid VM capacity snapshot')
        return usage

    def _record(self) -> None:
        current = self._snapshot()
        elapsed = current['timestamp'] - self.previous['timestamp']
        delta = current['cpu_usec'] - self.previous['cpu_usec']
        if not 0 < elapsed <= MAX_GAP_MS or delta < 0:
            raise RuntimeError('VM capacity measurement gap')
        self.peak['max_gap_ms'] = max(elapsed, self.peak['max_gap_ms'])
        self.peak['cpu_millicores'] = max(self.peak.get('cpu_millicores', 0), math.ceil(delta / elapsed))
        for field in ('memory_bytes', 'file_descriptors', 'pg_connections', 'redis_connections', 'docker_bytes',
                      'docker_inodes'):
            self.peak[field] = max(self.peak.get(field, 1), current[field])
        for field, initial in self.initial.items():
            self.peak[field] = max(self.peak.get(field, 1), current[field] - initial)
        self.peak['samples'] += 1
        first = self.peak.setdefault('first_sample_ms', current['timestamp'])
        self.peak['last_sample_ms'] = current['timestamp']
        self.peak['duration_seconds'] = (current['timestamp'] - first) // 1000
        self.previous = current

    def _collect(self) -> None:
        try:
            while not self.stopping.wait(1):
                self._record()
        except Exception:
            self.failed = True

    def start(self) -> None:
        try:
            self._inspect(before_start=True)
            ids = self.peak['container_ids']
            data = _run('docker', 'inspect', '-f',
                        '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Source}}{{end}}{{end}}', ids['candidate'])
            database = _run('docker', 'exec', ids['postgres'], 'sh', '-ec',
                            'exec psql -XAt -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d postgres -c "SHOW data_directory"')
            if not all(path.startswith('/') and '..' not in path for path in (data, database)):
                raise RuntimeError('unproven storage location')
            self.directories = {'data': Path(data), 'database': self.processes['postgres'][0] / 'root' / database[1:]}
            self.initial = self._storage()
            self.peak['started_ms'] = _clock_ms()
            self.previous = {'timestamp': self.peak['started_ms'], 'cpu_usec': 0}
        except Exception:
            raise RuntimeError('VM capacity sampling failed') from None

    def started(self) -> None:
        try:
            self._record()
            self.thread.start()
        except Exception:
            raise RuntimeError('VM capacity sampling failed') from None

    def stop(self) -> dict:
        self.stopping.set()
        self.thread.join(timeout=65)
        if self.thread.is_alive() or self.failed:
            raise RuntimeError('VM capacity sampling failed')
        try:
            self._record()
            self._inspect()
            self.peak['finished_ms'] = _clock_ms()
            self.peak['max_gap_ms'] = max(self.peak['max_gap_ms'], self.peak['finished_ms'] - self.peak['last_sample_ms'])
        except Exception:
            raise RuntimeError('VM capacity sampling failed') from None
        validate_peak(self.peak)
        return dict(self.peak)

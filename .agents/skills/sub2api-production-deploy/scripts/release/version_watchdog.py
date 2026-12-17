"""Read-only host checks for a signed active release. No release runner or SSH required."""

import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path('/opt/sub2api')
TRUST = Path('/opt/sub2api-release-trust/vm-gate-ed25519.pub')
UPSTREAM = Path('/etc/nginx/conf.d/sub2api-release-upstream.conf')
RELEASE_PATTERN = re.compile(r'([0-9]+)-([a-f0-9]{12})-[0-9]+-[a-f0-9]{8}')
PHASE_TIMEOUTS = {'releasing': 7200, 'intent': 600, 'candidate': 4500, 'rollback': 4200,
                  'final': 900, 'downtime': 1800}
RESTART_ROOT = '/run/sub2api-rollback'
RESTART_SCRIPT_SHA256 = 'f3ecd928e6367f13fbf0c8b06e2f51d80e2b13a7daec07c28292b11dd5943318'


class VerificationFailure(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise VerificationFailure(reason)


def command(*args, data=None):
    stderr = subprocess.STDOUT if args[-1] == '--version' else subprocess.DEVNULL
    result = subprocess.run(args, text=True, input=data, stdout=subprocess.PIPE, stderr=stderr,
                            timeout=12, check=True)
    return result.stdout.strip()


def regular(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
            and info.st_nlink == 1 and 0 < info.st_size <= 8 * 1024 * 1024, 'unsafe_file')
    return path.read_bytes()


def fields(path):
    lines = regular(path).decode().splitlines()
    result = dict(line.split('=', 1) for line in lines)
    require(len(lines) == len(result), 'ambiguous_metadata')
    return result


def signed_claim(directory, trust_sha, *, rollback=False, restart_release=None):
    require(directory.is_dir() and not directory.is_symlink() and not directory.parent.is_symlink(), 'claim')
    gate, signature = directory / 'gate.json', directory / 'gate.sig'
    raw = regular(gate)
    signature_bytes = regular(signature)
    require(hashlib.sha256(regular(TRUST)).hexdigest() == trust_sha, 'trust')
    command('openssl', 'pkeyutl', '-verify', '-pubin', '-inkey', str(TRUST), '-rawin',
            '-in', str(gate), '-sigfile', str(signature))
    require(regular(gate) == raw and regular(signature) == signature_bytes, 'gate_changed')
    document = json.loads(raw)
    manifest = document['manifest']
    identity = RELEASE_PATTERN.fullmatch(manifest['release_id'])
    require(identity and identity[1] == manifest['profile'] and identity[2] == manifest['commit_sha'][:12]
            and document['gate_version'] == manifest['schema'] == 2 and document['profile_id'] == int(identity[1])
            and re.fullmatch('[0-9a-f]{40}', manifest['commit_sha'])
            and re.fullmatch('[0-9][0-9A-Za-z.-]*', manifest['version']), 'gate_identity')
    if rollback or restart_release is not None:
        require((restart_release or directory.parent.name) == manifest['release_id']
                and regular(directory / 'gate.pub') == regular(TRUST),
                'rollback_identity')
    else:
        require(fields(directory / 'release_id') == {'release_id': manifest['release_id']}, 'gate_identity')
    return manifest, document['evidence']


def _phase_age(path, phase, now):
    require(0 <= now - int(path.lstat().st_mtime) <= PHASE_TIMEOUTS[phase], 'stale_phase')


def releasing(trust_sha, observed):
    claim = ROOT / 'releases/.active-release'
    if not os.path.lexists(claim):
        return None
    manifest, _ = signed_claim(claim, trust_sha)
    now = int(time.time())
    require(manifest['created_at'] <= now < manifest['expires_at'], 'stale_release')
    state = ROOT / 'backups/release-state' / manifest['release_id']
    require(not state.is_symlink() and not state.parent.is_symlink(), 'unsafe_state')
    mode = manifest['deployment_mode']
    require(mode in ('downtime', 'blue-green'), 'release_mode')
    routes = (state / 'route-switch-intent', state / 'route-switched')
    observed.update(_state_stamp(routes))
    for record in routes:
        if not os.path.lexists(record):
            continue
        contents = fields(record)
        require(set(contents) == {'phase', 'route_port', 'previous_port'}, 'route_intent')
        phase, port, previous = (contents[key] for key in ('phase', 'route_port', 'previous_port'))
        intent = record == routes[0]
        if mode == 'downtime':
            require(phase == 'downtime' and previous == port and port in ('18080', '18081'), 'route_intent')
        else:
            allowed = ('candidate', 'rollback') if intent else ('candidate', 'rollback', 'final')
            require(phase in allowed and {port, previous} == {'18080', '18081'}, 'route_intent')
        _phase_age(record, 'intent' if intent and mode == 'blue-green' else phase, now)
        return 'switching'
    _phase_age(claim, 'releasing', now)
    return 'releasing'


def _restart_mount(slot, directory, files):
    template = ('{{.Id}} {{.Image}} {{.State.Running}}\n{{json .Config.Entrypoint}}\n{{json .Config.Cmd}}\n'
                '{{json .Mounts}}\n{{range .Config.Env}}{{if eq (index (split . "=") 0) "SUB2API_INSTANCE_ID"}}'
                '{{println .}}{{end}}{{end}}')
    lines = command('docker', 'inspect', '-f', template, slot['container']).splitlines()
    container_id, image, running = lines[0].split()
    require(re.fullmatch('[a-f0-9]{64}', container_id) and image == slot['image_id'] and running == 'true'
            and json.loads(lines[1]) == ['/app/docker-entrypoint.sh']
            and json.loads(lines[2]) == ['/bin/sh', RESTART_ROOT + '/start.sh']
            and lines[4:] == ['SUB2API_INSTANCE_ID=' + slot['instance_id']], 'rollback_container')
    mounts = [mount for mount in json.loads(lines[3]) if mount['Destination'] == RESTART_ROOT
              or mount['Destination'].startswith(RESTART_ROOT + '/')]
    require(len(mounts) == 1 and mounts[0]['Source'] == str(directory) and mounts[0]['Type'] == 'bind'
            and mounts[0]['Destination'] == RESTART_ROOT and mounts[0]['RW'] is False, 'rollback_mount')
    expected = {RESTART_ROOT + '/' + name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    actual = command('docker', 'exec', '-u', 'sub2api', container_id, 'sha256sum', *expected)
    require(actual.splitlines() == [digest + '  ' + path for path, digest in expected.items()], 'rollback_mount_bytes')
    return container_id


def _recovered_gate(slot, manifest, trust_sha):
    root = ROOT / 'releases' / slot['release_id'] / 'restart-input'
    active = root / 'active'
    require(not root.parent.is_symlink() and not root.is_symlink() and not active.is_symlink(), 'unsafe_state')
    files = {name: regular(root / name) for name in ('start.sh', 'instance', 'image', 'active/identity',
             'active/progress', 'active/gate.json', 'active/gate.sig', 'active/gate.pub')}
    instance, old, candidate, identifier = files['active/identity'].decode().splitlines()
    require(instance == slot['instance_id'] and old == slot['image_id'] and RELEASE_PATTERN.fullmatch(identifier)
            and files['active/identity'] == f'{instance}\n{old}\n{candidate}\n{identifier}\n'.encode()
            and files['instance'] == (instance + '\n').encode() and files['image'] == (old + '\n').encode()
            and hashlib.sha256(files['start.sh']).hexdigest() == RESTART_SCRIPT_SHA256, 'rollback_identity')
    container_id = _restart_mount(slot, root, files)
    state = ROOT / 'backups/release-state' / identifier
    require(not state.parent.is_symlink() and not state.is_symlink(), 'unsafe_state')
    require(regular(state / 'old-container-id').decode().splitlines() == [container_id]
            and regular(state / 'bg-reverse-drained').decode().splitlines() == [identifier]
            and regular(state / 'bg-rollback-intent').decode().splitlines() == [
                identifier, slot['container'], slot['port'], slot['image_id']]
            and fields(state / 'route-switched') == {'phase': 'rollback', 'route_port': slot['port'],
                                                     'previous_port': '18081' if slot['port'] == '18080' else '18080'},
            'rollback_state')
    directory = ROOT / 'releases' / identifier / '.recovered'
    require(fields(directory / 'marker')['release_id'] == identifier, 'rollback_marker')
    forward, evidence = signed_claim(directory, trust_sha)
    original, prior = signed_claim(active, trust_sha, restart_release=identifier)
    _extension_catalog(slot, manifest, original, prior, candidate)
    prefix = prior['online_migration'].get('completed_prefix', [])
    require(forward['release_id'] == identifier and all(original[key] == forward[key] for key in (
                'commit_sha', 'catalog_sha256', 'online_migration'))
            and evidence['online_migration'].get('completed_prefix', [])[:len(prefix)] == prefix
            and files['active/progress'] == (str(len(original['online_migration']['steps'])) + '\n').encode()
            and all(regular(root / name) == data for name, data in files.items()), 'rollback_binding')
    return forward, evidence, candidate


def _rollback_gate(slot, manifest, trust_sha):
    template = ('{{range .Config.Env}}{{if or (eq (index (split . "=") 0) "SUB2API_ROLLBACK_GATE") '
                '(eq (index (split . "=") 0) "SUB2API_RELEASE_ID") (eq (index (split . "=") 0) "SUB2API_OLD_IMAGE_ID") '
                '(eq (index (split . "=") 0) "SUB2API_CANDIDATE_IMAGE_ID")}}{{println .}}{{end}}{{end}}'
                '{{range .Mounts}}{{if eq .RW false}}{{println "mount" .Destination .Source}}{{end}}{{end}}')
    lines = command('docker', 'inspect', '-f', template, slot['container']).splitlines()
    if not any(line.startswith('SUB2API_ROLLBACK_GATE=') for line in lines):
        return _recovered_gate(slot, manifest, trust_sha)
    environment = {}
    for key in ('SUB2API_ROLLBACK_GATE', 'SUB2API_RELEASE_ID', 'SUB2API_OLD_IMAGE_ID', 'SUB2API_CANDIDATE_IMAGE_ID'):
        values = [line.partition('=')[2] for line in lines if line.startswith(key + '=')]
        require(len(values) == 1, 'rollback_environment')
        environment[key] = values[0]
    identifier = environment['SUB2API_RELEASE_ID']
    candidate = environment['SUB2API_CANDIDATE_IMAGE_ID']
    require(RELEASE_PATTERN.fullmatch(identifier) and re.fullmatch('sha256:[0-9a-f]{64}', candidate)
            and candidate != slot['image_id'] == environment['SUB2API_OLD_IMAGE_ID']
            and environment['SUB2API_ROLLBACK_GATE'] == '/input/gate.json', 'rollback_environment')
    directory = ROOT / 'releases' / identifier / 'rollback-input'
    for filename in ('gate.json', 'gate.sig', 'gate.pub'):
        require(lines.count(f'mount /input/{filename} {directory / filename}') == 1, 'rollback_mount')
    forward, evidence = signed_claim(directory, trust_sha, rollback=True)
    return forward, evidence, candidate


def _extension_catalog(slot, manifest, forward, evidence, candidate):
    proof = evidence['online_migration']
    require(int(forward['profile']) >= 297 and forward['deployment_mode'] == 'blue-green'
            and re.fullmatch('sha256:[0-9a-f]{64}', candidate) and candidate != slot['image_id']
            and re.fullmatch('[0-9a-f]{64}', forward['production_snapshot_sha256'])
            and forward['production_current_image_id'] == slot['image_id'] == proof['old_image_id']
            and evidence['candidate_image_id'] == proof['candidate_image_id'] == candidate
            and all(forward[key] == evidence[key] for key in ('production_current_image_id', 'production_snapshot_sha256',
                                                               'catalog_sha256', 'checksum_policy_sha256'))
            and forward['checksum_policy_sha256'] == manifest['checksum_policy_sha256']
            and evidence['migration_evidence']['existing_checksums_verified'] is True
            and all(proof[key] is True for key in ('old_read_write_verified', 'candidate_read_write_verified',
                                                   'rollback_read_write_verified', 'concurrent_writes_verified')),
            'rollback_proof')
    steps = forward['online_migration']['steps']
    prefix = proof.get('completed_prefix', [])
    require(forward['online_migration']['schema'] == 1 and steps and isinstance(prefix, list)
            and ('completed_prefix' not in proof or prefix)
            and prefix + evidence['migration_evidence']['pending'] == [
        {'filename': step['filename'], 'checksum': step['checksum']} for step in steps], 'rollback_steps')
    catalog = list(manifest['migration_catalog'])
    for step in steps:
        require(step['kind'] in ('expand', 'online_index', 'backfill', 'compat_trigger')
                and step['filename'].endswith('_notx.sql') == (step['kind'] == 'online_index')
                and re.fullmatch('[0-9a-f]{64}', step['raw_sha256']), 'rollback_step')
        catalog.append({'filename': step['filename'], 'checksum': step['checksum'],
                        'non_transactional': step['kind'] == 'online_index'})
    ordered = sorted(catalog, key=lambda item: item['filename'])
    require(ordered == forward['migration_catalog'], 'rollback_catalog')
    return ordered, forward['catalog_sha256']


def verify_migrations(manifest, planner, slot, trust_sha):
    query = ("BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; "
             "SELECT COALESCE(json_agg(json_build_object('filename', filename, 'checksum', checksum)), '[]') "
             "FROM schema_migrations; ROLLBACK;")
    rows = json.loads(command('docker', 'exec', 'sub2api-postgres', 'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1',
                              '-U', 'sub2api', '-d', 'sub2api', '-c', query))
    catalog = manifest['migration_catalog']
    require(catalog and isinstance(rows, list) and len(rows) >= len(catalog), 'migration_count')
    digest = manifest['catalog_sha256']
    if len(rows) > len(catalog):
        require(planner(catalog, [])['catalog_sha256'] == digest, 'migration_catalog')
        catalog, digest = _extension_catalog(slot, manifest, *_rollback_gate(slot, manifest, trust_sha))
        require(len(rows) == len(catalog), 'migration_count')
    plan = planner(catalog, rows)
    require(plan['existing_checksums_verified'] and not plan['pending'] and not plan['unknown']
            and len(plan['existing']) == len(rows) and plan['catalog_sha256'] == digest
            and plan['checksum_policy_sha256'] == manifest['checksum_policy_sha256'], 'migration_drift')


def verify_runtime(slot, manifest, evidence):
    identifier = manifest['release_id']
    blue_green = manifest['deployment_mode'] == 'blue-green'
    name = 'sub2api-candidate-' + identifier if blue_green else 'sub2api'
    expected = identifier + ('-candidate' if blue_green else '-active')
    require(manifest['deployment_mode'] in ('downtime', 'blue-green') and slot['container'] == name
            and slot['instance_id'] == expected and slot['image_id'] == evidence['candidate_image_id']
            and re.fullmatch('sha256:[0-9a-f]{64}', slot['image_id']), 'slot_identity')
    running = command('docker', 'ps', '--format', '{{.Names}}').splitlines()
    apps = {item for item in running if item == 'sub2api' or item.startswith('sub2api-candidate-')}
    attached = command('docker', 'ps', '--filter', 'volume=/app/data', '--format', '{{.Names}}').splitlines()
    for item in set(attached) - apps:
        source = command('docker', 'inspect', '-f',
                         '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Source}}{{end}}{{end}}', item)
        if source == str(ROOT / 'data'):
            apps.add(item)
    require(apps == {name}, 'background_ownership')
    actual = command('docker', 'inspect', '-f', '{{.Image}} {{.State.Health.Status}} {{.HostConfig.NetworkMode}}', name)
    image, health, network = actual.split()
    require(image == slot['image_id'] and health == 'healthy', 'runtime_image')
    version = command('docker', 'exec', name, '/app/sub2api', '--version')
    require(re.findall(r'Sub2API ([^\s]+) \(commit: ([0-9a-f]{40}), built: ', version)
            == [(manifest['version'], manifest['commit_sha'])], 'runtime_version')
    internal = int(slot['port']) + 1000 if network == 'host' else 18081
    probe = json.loads(command('docker', 'exec', name, 'wget', '-q', '-T', '4', '-O', '-',
                               f'http://127.0.0.1:{internal}/internal/release'))
    require(probe['schema'] == 1 and probe['instance_id'] == expected and probe['ready'] is True
            and probe['background_ready'] is True and probe['background_failed'] is False
            and probe['draining'] is False, 'background_state')


def verify_routes(slot, domain, direct, relay):
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}', domain)
            and ipaddress.IPv4Address(direct) != ipaddress.IPv4Address(relay), 'route_config')
    upstream = regular(UPSTREAM).decode()
    require(command('systemctl', 'is-active', 'nginx') == 'active'
            and re.fullmatch(r'\s*upstream\s+sub2api_release_backend\s*\{\s*server\s+127\.0\.0\.1:'
                             + slot['port'] + r';\s*(?:keepalive\s+\d+;\s*)?\}\s*', upstream), 'nginx_route')
    for route, address in (('local', None), ('direct', direct), ('relay', relay)):
        destination = ['--resolve', f'{domain}:443:{address}', f'https://{domain}/health'] if address else [
            'http://127.0.0.1:' + slot['port'] + '/health']
        output = command('curl', '-q', '-fsS', '--noproxy', '*', '--connect-timeout', '3', '--max-time', '8',
                         '-H', 'Connection: close', '-H', 'Cache-Control: no-cache', '-D', '-', '-o', '/dev/null',
                         '-w', '%{http_code}', *destination)
        lines = output.splitlines()
        require(lines and lines[-1] == '200', route + '_health')
        for header, value in (('x-sub2api-instance', slot['instance_id']), ('x-sub2api-background-ready', 'true')):
            require([line.partition(':')[2].strip() for line in lines if line.partition(':')[0].lower() == header]
                    == [value], route + '_identity')


def _verify_once(domain, direct, relay, trust_sha, planner, observed):
    phase = releasing(trust_sha, observed)
    if phase:
        return phase
    slot_path = ROOT / 'active-app'
    slot = fields(slot_path)
    identifier = slot['release_id']
    require(set(slot) == {'container', 'image_id', 'release_id', 'instance_id', 'port'}
            and RELEASE_PATTERN.fullmatch(identifier) and slot['port'] in {'18080', '18081'}, 'slot')
    consumed = ROOT / 'releases' / identifier / '.consumed'
    manifest, evidence = signed_claim(consumed, trust_sha)
    marker = fields(consumed / 'marker')
    require(marker['release_id'] == manifest['release_id'] == identifier
            and marker['candidate_image_id'] == slot['image_id'], 'consumed_binding')
    verify_runtime(slot, manifest, evidence)
    verify_migrations(manifest, planner, slot, trust_sha)
    verify_routes(slot, domain, direct, relay)
    require(slot == fields(slot_path), 'release_changed')
    return 'verified'


def _state_stamp(paths):
    stamp = {}
    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            stamp[path] = None
        else:
            stamp[path] = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns)
    return stamp


def verify(domain, direct, relay, trust_sha, planner):
    claim = ROOT / 'releases/.active-release'
    for attempt in range(2):
        before = _state_stamp((claim, claim / 'gate.json', claim / 'gate.sig', claim / 'release_id', ROOT / 'active-app'))
        try:
            result = _verify_once(domain, direct, relay, trust_sha, planner, before)
        except Exception:
            if before == _state_stamp(before):
                raise
        else:
            if before == _state_stamp(before):
                return result
    raise VerificationFailure('release_changed')


def monitor(config, planner):
    try:
        state = verify(config['PUBLIC_DOMAIN'], config['DIRECT_IP'], config['RELAY_IP'], config['TRUST_SHA256'], planner)
        success = True
    except Exception as error:
        state = str(error) if isinstance(error, VerificationFailure) else 'unproven'
        success = False
    print('version_watchdog=' + state, flush=True)
    url = config.get('HEALTHCHECKS_URL', '')
    try:
        require(re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::[0-9]+)?/[a-zA-Z0-9_./-]+', url), 'alert_config')
        destination = url if success else url + '/fail'
        command('curl', '-q', '-fsS', '--max-time', '8', '-o', '/dev/null', '--config', '-',
                data=f'url = "{destination}"\n')
    except Exception:
        print('watchdog_alert=unavailable', flush=True)
        return 2
    return 0 if success else 1


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from migration_planner import plan_migrations

    settings = dict(os.environ)
    os.environ.pop('HEALTHCHECKS_URL', None)
    raise SystemExit(monitor(settings, plan_migrations))

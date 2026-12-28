"""Build unsigned Full DR inputs from this run's fresh captured source only."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release.atomic import read_replaceable_bytes
from release.full_recovery_guest import validate_manifest, DAEMON_BYTES
from release.full_recovery_drill_authorization import validate as validate_request
from release.full_recovery_drill import cfg, BACKEND
from release.profiles import get_profile
from release.production_snapshot import snapshot_sha256
from release.recovery_bundle import verify_recovery_bundle, recovery_bundle_sha256

PREFIX = '.agents/skills/sub2api-production-deploy/scripts/'


def need(value, reason):
    if not value:
        raise RuntimeError(reason)


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def safe(path):
    for item in (path, *path.parents):
        info = item.lstat()
        need(not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400, 'linked_input')
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'nonregular_input')


def read(path):
    safe(path)

    def unique(items):
        result = {}
        for key, value in items:
            need(key not in result, 'duplicate_json_field')
            result[key] = value
        return result
    result = json.loads(read_replaceable_bytes(path, max_bytes=4 * 1024 * 1024), object_pairs_hook=unique,
        parse_constant=lambda _: need(False, 'nonfinite_json'))
    need(isinstance(result, dict), 'input_not_object')
    return result


def file_sha(path):
    safe(path)
    before = path.stat()
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''): h.update(block)
    after = path.stat()
    need((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) ==
         (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns), 'source_changed_during_hash')
    return h.hexdigest()


def write(name, value):
    path, raw = HERE / name, canonical(value)
    if path.exists():
        safe(path)
        need(read_replaceable_bytes(path) == raw, 'existing_input_differs')
    else:
        with path.open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        need(read_replaceable_bytes(path) == raw, 'input_readback_failed')
    return sha(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', type=Path, default=HERE / 'source')
    parser.add_argument('--identity-metadata', type=Path, default=HERE / 'key-public.json')
    parser.add_argument('--reviewer', required=True)
    parser.add_argument('--audit-id', required=True)
    parser.add_argument('--user-authorization-sha256', required=True)
    args = parser.parse_args()
    source = args.source_dir.resolve(strict=True)
    need(source == HERE / 'source' and source.is_dir(), 'source_must_belong_to_this_run')
    active_source = runpy.run_path(str(HERE / 'active-source.py'))
    active_source['validate_evidence'](lambda n: read(HERE / n))
    intent, closure = read(HERE / 'drill-intent.json'), read(HERE / 'closure-receipt.json')
    runtime = read(HERE / 'guest-runtime-result.json')
    runtime_intent = read(HERE / 'guest-runtime-intent.json')
    runtime_capacity = read(HERE / 'capacity-before_runtime.json')
    need(runtime['status'] == 'runtime_prepared_never_started'
         and runtime['target_commit'] == intent['target_commit'] == runtime_intent['target_commit']
         and runtime['drill_id'] == intent['drill_id'] == runtime_intent['drill_id']
         and runtime['run_binding_sha256'] == runtime_intent['binding_sha256']
         and runtime['vm_seed_sha256'] == runtime_intent['vm_seed_sha256'] == runtime_capacity['vm_metrics']['vm_seed_sha256']
         and runtime['guest_started'] is runtime['inputs_staged'] is False,
         'guest_runtime_receipt_differs')
    need(file_sha(HERE / 'user-authorization.txt') == args.user_authorization_sha256,
         'run_authorization_digest_differs')
    wrapper = read(HERE / 'recovery-review-scope.json')
    need(file_sha(HERE / 'recovery-review-scope.json') == intent['scope_file_sha256'] == closure['scope_file_sha256'], 'scope_file_drift')
    need(sha(canonical(wrapper['scope'])) == intent['scope_sha256'] == closure['scope_sha256'], 'scope_payload_drift')
    need(file_sha(HERE / 'closure-receipt.json') == intent['closure_receipt_sha256'], 'closure_receipt_drift')
    bundle = read(HERE / 'helper/recovery-helper-bundle.json')
    verify_recovery_bundle(HERE / 'helper', bundle)
    need(bundle['commit_sha'] == intent['target_commit'] == wrapper['scope']['target_commit'], 'target_drift')
    need(recovery_bundle_sha256(bundle) == intent['bundle_sha256'] == closure['helper_bundle_sha256'], 'helper_bundle_drift')
    for name in ('full_recovery_guest.py', 'full_recovery_drill.py', 'full_recovery_drill_authorization.py', 'recovery_bundle.py'):
        need(file_sha(SCRIPTS / 'release' / name) == bundle['files'][PREFIX + 'release/' + name], 'formal_api_drift')
    metadata, export = read(source / 'source-metadata.json'), read(source / 'export-receipt.json')
    snapshot, capture = read(source / 'source-snapshot.json'), read(source / 'capture-receipt.json')
    identity = read(args.identity_metadata)
    need(identity.get('permissions_verified') is True and identity.get('encryption_decryption_selftest') is True,
         'identity_preparation_not_verified')
    for key in ('identity_sha256', 'recipient_sha256'):
        need(isinstance(identity.get(key), str) and re.fullmatch('[0-9a-f]{64}', identity[key]), 'identity_fingerprint_invalid')
    image = snapshot['current_image_id']
    need(snapshot_sha256(snapshot) == intent['production_snapshot_sha256'], 'actual_source_snapshot_differs')
    need(snapshot['production_current_commit_sha'] == intent['base_commit'] == wrapper['scope']['base_commit'], 'actual_source_commit_differs')
    need(image == intent['production_current_image_id'] == wrapper['production_current_image_id'], 'actual_source_image_differs')
    artifact = metadata['artifact']
    need(file_sha(source / 'artifact.tar.age') == artifact['sha256'] == capture['artifact_sha256'] and
         (source / 'artifact.tar.age').stat().st_size == artifact['bytes'] == capture['artifact_bytes'], 'encrypted_artifact_differs')
    need(file_sha(source / 'capture-receipt.json') == metadata['capture_receipt']['sha256'], 'capture_receipt_differs')
    need(capture['release_id'] == intent['source_release_id'] and capture.get('kind') == 'encrypted-production-baseline-capture'
         and capture.get('capture_purpose') == 'pre_gate' and capture.get('cross_store_writes_frozen') is False
         and capture['captured_image_id'] == capture['pre_switch_image_id'] == image, 'fresh_capture_identity_differs')
    captured = int(datetime.datetime.strptime(capture['captured_at'], '%Y%m%dT%H%M%SZ').replace(tzinfo=datetime.timezone.utc).timestamp())
    need(captured >= intent['created_at'] and type(export['completed_at']) is int and export['completed_at'] >= captured, 'capture_not_fresh_for_intent')
    active = metadata['active_app']
    active_source['validate_meta'](metadata)
    match = re.fullmatch(r'([0-9]{3})-([0-9a-f]{12})-[0-9]+-[0-9a-f]{8}', active['release_id'])
    need(match is not None and active['release_id'] == active_source['RELEASE_ID'] and
         match.group(2) == snapshot['production_current_commit_sha'][:12], 'actual_active_release_identity_differs')
    actual_profile = get_profile(match.group(1))
    images, units = [], []
    records = export['records']
    need(isinstance(records, list) and len(records) == 5, 'source_export_closure_incomplete')
    for row in records:
        if 'role' in row:
            need(row['role'] in {'app', 'postgres', 'redis'}, 'unknown_image_role')
            name = row['role'] + '.tar'
            images.append({key: row[key] for key in ('role', 'image_id', 'sha256', 'bytes')} |
                          {'path': '/opt/sub2api-full-recovery-input/images/' + name})
        else:
            name = row['name']
            need(name in {'sub2api-backup.service', 'sub2api-backup.timer'}, 'unknown_backup_unit')
            units.append({key: row[key] for key in ('name', 'sha256', 'bytes')} |
                         {'path': '/opt/sub2api-full-recovery-input/units/' + name})
        need(type(row['bytes']) is int and row['bytes'] > 0 and (source / name).stat().st_size == row['bytes']
             and file_sha(source / name) == row['sha256'], 'export_asset_differs')
    by_role = {row['role']: row['image_id'] for row in images}
    need(len(images) == len(by_role) == 3 and by_role['app'] == image and
         {row['role']: row['image_id'] for row in metadata['images']} == by_role, 'source_image_roles_differ')
    manifest = {'schema': 1, 'drill_id': intent['drill_id'], 'release_id': intent['source_release_id'],
        'pre_image_id': image, 'images': images, 'backup_units': units, 'active_app': active,
        'source_snapshot_path': '/opt/sub2api-full-recovery-input/source-snapshot.json',
        'compose_plugin_sha256': runtime['compose_plugin_sha256'], 'docker_daemon_config_sha256': sha(DAEMON_BYTES),
        'docker_version': runtime['docker_version']}
    validate_manifest(manifest)
    manifest_sha = write('guest-manifest.json', manifest)
    now = int(time.time())
    existing = read(HERE / 'offline-request.json') if (HERE / 'offline-request.json').exists() else None
    created, expires = (existing['created_at'], existing['expires_at']) if existing else (now, now + 7200)
    files = bundle['files']
    collector = files[PREFIX + 'release/full_recovery_drill.py']
    payload = {'schema': 1, 'type': 'sub2api-isolated-recovery-authorization', 'intended_use': 'offline-full-dr-only',
        'drill_id': intent['drill_id'], 'release_id': intent['source_release_id'], 'target_commit': intent['target_commit'],
        'recovery_helper_bundle_sha256': intent['bundle_sha256'], 'trusted_public_key_sha256': files[PREFIX + 'release/trust/vm-gate-ed25519.pub'],
        'collector_sha256': collector, 'collector_id': 'linux-root:' + collector,
        'verifier_sha256': files[PREFIX + 'release/full_recovery_drill_authorization.py'],
        'bundle_verifier_sha256': files[PREFIX + 'release/recovery_bundle.py'],
        'isolation_guard_sha256': files[PREFIX + 'maintenance/release/recovery-isolation.sh'],
        'artifact_sha256': artifact['sha256'], 'artifact_bytes': artifact['bytes'], 'recipient_type': 'age1', 'pre_image_id': image,
        'approved_identity_sha256': identity['identity_sha256'], 'approved_recipient_sha256': identity['recipient_sha256'],
        'created_at': created, 'expires_at': expires, 'reviewer': args.reviewer, 'audit_id': args.audit_id,
        'user_authorization_sha256': args.user_authorization_sha256, 'guest_manifest_sha256': manifest_sha,
        'drill_context': {'schema': 1, 'type': 'sub2api-offline-recovery-context', 'release_id': intent['source_release_id'],
            'source_snapshot_sha256': file_sha(source / 'source-snapshot.json'), 'commit_sha': snapshot['production_current_commit_sha'],
            'profile': int(actual_profile['name']), 'version': actual_profile['version'], 'deployment_mode': 'downtime',
            'candidate_image_id': image, 'archive_kind': 'encrypted-recovery-source', 'archive_sha256': artifact['sha256']}}
    active_source['validate_evidence'](lambda n: read(HERE / n), manifest, payload)
    validate_request(payload, now=now)
    request_sha = write('offline-request.json', payload)
    config = {key: payload[key] for key in ('drill_id', 'release_id', 'artifact_sha256', 'pre_image_id',
        'recovery_helper_bundle_sha256', 'approved_identity_sha256', 'approved_recipient_sha256', 'guest_manifest_sha256')}
    config.update(schema=1, backend=BACKEND, fixture_kind='encrypted-production-baseline',
        artifact_path='/opt/sub2api-full-recovery-input/artifact.tar.age', identity_path='/opt/sub2api-full-recovery-input/identity.age',
        authorization_path='/opt/sub2api-full-recovery-input/authorization.json',
        guest_manifest_path='/opt/sub2api-full-recovery-input/guest-manifest.json', redis_health_budget_seconds=180)
    driver = runpy.run_path(str(HERE / 'run.py'))
    storage_policy = driver['guest_storage_policy'](intent)
    need(runtime_capacity['ready'] is True and runtime_capacity['phase'] == 'before_runtime'
         and runtime_capacity['intent_sha256'] == file_sha(HERE / 'drill-intent.json')
         and runtime_capacity['vm_metrics']['guest_storage_policy'] == storage_policy, 'runtime_capacity_differs')
    if storage_policy:
        capacity_api = runpy.run_path(str(HERE / 'capacity-policy.py'))
        config['guest_restore_capacity'] = capacity_api['guest_restore_capacity'](runtime_capacity)
    cfg(config)
    config_sha = write('drill-config.json', config)
    print(json.dumps({'status': 'unsigned_inputs_prepared_independent_approval_required', 'drill_id': intent['drill_id'],
        'manifest_sha256': manifest_sha, 'request_sha256': request_sha, 'config_sha256': config_sha,
        'actual_source_commit': snapshot['production_current_commit_sha'], 'actual_source_profile': actual_profile['name'],
        'expires_at': expires, 'images': len(images), 'units': len(units)}, sort_keys=True))


if __name__ == '__main__':
    main()

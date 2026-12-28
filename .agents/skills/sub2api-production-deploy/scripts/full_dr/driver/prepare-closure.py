"""Prepare only this local Full DR closure from immutable Git objects."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import subprocess
import tarfile
import time
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release.recovery_bundle import (build_recovery_bundle, recovery_bundle_document,
    recovery_bundle_sha256, verify_recovery_bundle)
from release.manifest import release_asset_checksums
from release.profiles import get_profile
from release.recovery_evidence import derive_expected_scope


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    raw = canonical(value)
    with path.open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    if path.read_bytes() != raw:
        raise RuntimeError('local_readback_failed')
    return sha(raw)


def git(*args, data=None):
    return subprocess.run(['git', *args], cwd=ROOT, input=data,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True)
    args = parser.parse_args()
    profile = get_profile(args.profile)
    report_path, scope_path = HERE / 'classification.json', HERE / 'recovery-review-scope.json'
    report, wrapper = read(report_path), read(scope_path)
    scope = wrapper['scope']
    if wrapper['report'] != report or derive_expected_scope(ROOT, report) != scope:
        raise RuntimeError('actual_scope_mismatch')
    target, base = scope['target_commit'], scope['base_commit']
    pins = read(HERE / 'phase-sources.json')
    manifest = read(HERE.parent / 'source-manifest.json')
    if (manifest['target_commit'], manifest['profile'], manifest['mode'], manifest['files']) != (
            target, args.profile, 'downtime', pins['files']):
        raise RuntimeError('source_manifest_mismatch')
    if (target, base, args.profile) != (
            pins['target_commit'], pins['base_commit'], pins['profile']):
        raise RuntimeError('frozen_scope_mismatch')
    if profile['name'] != args.profile or pins['files'] != {
            file.name: sha(file.read_bytes()) for file in HERE.glob('*.py')}:
        raise RuntimeError('frozen_driver_mismatch')
    if git('rev-parse', 'HEAD').decode().strip() != target or git('status', '--porcelain').strip():
        raise RuntimeError('fresh_clean_target_checkout_required')
    if report['mode'] != 'full' or not all(re.fullmatch('[0-9a-f]{40}', x) for x in (target, base)):
        raise RuntimeError('full_scope_required')
    assets = release_asset_checksums(target)
    bundle = recovery_bundle_document(target, assets)
    bundle_sha = recovery_bundle_sha256(bundle)
    if bundle_sha != scope['recovery_helper_bundle_sha256']:
        raise RuntimeError('scope_bundle_mismatch')
    output_names = ('helper', 'helper.tar', 'review-objects.pack', 'review-objects.idx',
                    'closure-receipt.json', 'drill-intent.json')
    if any((HERE / name).exists() for name in output_names):
        raise RuntimeError('closure_output_exists_inspect_first')
    build_recovery_bundle(HERE / 'helper', bundle, ROOT)
    verify_recovery_bundle(HERE / 'helper', bundle)
    with tarfile.open(HERE / 'helper.tar', 'x', format=tarfile.PAX_FORMAT) as archive:
        for path in sorted((HERE / 'helper').rglob('*')):
            info = archive.gettarinfo(str(path), path.relative_to(HERE / 'helper').as_posix())
            if not (info.isdir() or info.isfile()):
                raise RuntimeError('nonregular_helper_tar')
            info.uid = info.gid = info.mtime = 0
            info.uname = info.gname = ''
            info.mode = 0o700 if info.isdir() else (0o500 if '/' not in info.name and info.name.endswith('.sh') else 0o400)
            if info.isfile():
                with path.open('rb') as stream:
                    archive.addfile(info, stream)
            else:
                archive.addfile(info)
    objects, trees = {base, target}, {}
    for commit in (base, target):
        objects.add(git('rev-parse', commit + '^{tree}').decode().strip())
        entries = {}
        for row in git('ls-tree', '-r', '-t', '-z', commit).split(b'\0'):
            if not row:
                continue
            header, path = row.split(b'\t', 1)
            mode, kind, oid = header.decode().split()
            entries[path.decode()] = oid
            if kind == 'tree':
                objects.add(oid)
        trees[commit] = entries
    for item in scope['inventory']:
        for state in (item['before'], item['after']):
            if state is not None:
                objects.add(state['blob_sha1'])
    objects.update(trees[target][name] for name in assets)
    # Native downstream checks discover the complete target catalog and Dockerfile.
    # Include their actual Git blobs now instead of patching a later evidence episode.
    required_application = {'Dockerfile'} | {name for name in trees[target]
        if name.startswith('backend/migrations/') and name.endswith('.sql')}
    if 'Dockerfile' not in trees[target] or not any(name.endswith('.sql') for name in required_application):
        raise RuntimeError('target_application_validation_inputs_missing')
    objects.update(trees[target][name] for name in required_application)
    objects.add(trees[base]['.agents/skills/sub2api-production-deploy/scripts/release/trust/vm-gate-ed25519.pub'])
    packed = git('pack-objects', '--stdout', data=('\n'.join(sorted(objects)) + '\n').encode())
    with (HERE / 'review-objects.pack').open('xb') as stream:
        stream.write(packed)
        stream.flush()
        os.fsync(stream.fileno())
    pack_object_id = git('index-pack', '-o', str(HERE / 'review-objects.idx'), str(HERE / 'review-objects.pack')).decode().strip()
    receipt = {'schema': 1, 'base_commit': base, 'target_commit': target,
        'scope_file_sha256': sha(scope_path.read_bytes()), 'scope_sha256': sha(canonical(scope)),
        'classification_file_sha256': sha(report_path.read_bytes()),
        'classification_sha256': scope['classification_sha256'],
        'helper_bundle_sha256': bundle_sha, 'helper_tar_sha256': sha((HERE / 'helper.tar').read_bytes()),
        'review_objects_sha256': sha(packed), 'review_objects_git_sha1': pack_object_id,
        'review_object_count': len(objects), 'asset_count': len(assets),
        'script_sha256': sha(Path(__file__).read_bytes())}
    receipt_sha = write(HERE / 'closure-receipt.json', receipt)
    now = int(time.time())
    intent = {'schema': 1, 'drill_id': 'full-dr-' + str(uuid.uuid4()),
        'source_release_id': str(profile['name']) + '-' + target[:12] + '-' + str(now) + '-' + secrets.token_hex(4),
        'phase_source_pins_sha256': sha((HERE / 'phase-sources.json').read_bytes()),
        'base_commit': base, 'target_commit': target, 'profile': str(profile['name']),
        'bundle_sha256': bundle_sha, 'scope_file_sha256': receipt['scope_file_sha256'],
        'scope_sha256': receipt['scope_sha256'], 'closure_receipt_sha256': receipt_sha,
        'production_current_image_id': wrapper['production_current_image_id'],
        'production_identity': pins['production_identity'],
        'production_snapshot_sha256': pins['production_snapshot_sha256'], 'created_at': now}
    intent_sha = write(HERE / 'drill-intent.json', intent)
    print(json.dumps({'status': 'local_closure_prepared', 'intent_sha256': intent_sha,
        'drill_id': intent['drill_id'], 'source_release_id': intent['source_release_id'],
        **receipt}, sort_keys=True))


if __name__ == '__main__':
    main()

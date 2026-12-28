"""Clone the observed, never-started Guest seed while the Full DR holder is live."""

import hashlib
import json
from pathlib import Path
import runpy
import sys


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.utf8_mode
            and sys.flags.dont_write_bytecode and not sys.flags.optimize):
        raise RuntimeError('fixed_interpreter_required')
    runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
    from release.full_recovery_guest import NGINX_MIME_BYTES, NGINX_MIME_SHA256
    from release.ssh import SSHRunner

    locks = runpy.run_path(str(HERE / 'hold-locks.py'))
    driver = locks['DRIVER']
    policy = locks['CAPACITY']
    require = locks['need']
    intent = driver['read']('drill-intent.json')
    proof = locks['require_holder'](intent)
    stage = locks['helper_stage'](driver['read']('helper-stage.json'), intent, proof)
    runner = SSHRunner(require_environment=True)
    require(locks['require_holder'](intent, runner) == proof, 'runtime_holder_changed')
    binding = locks['helper_binding'](intent, proof, stage)

    upload = driver['read']('source/vm-upload-receipt.json')
    archive_size = next(item['bytes'] for item in upload['files'] if item['name'] == 'artifact.tar.age')
    source = policy['receiving_source'](
        driver['read']('capture-execution.json'), archive_size, driver['read']('source/export-receipt.json'),
        driver['read']('archive-capacity-meter.json'), policy['read_transfer_metadata_lengths'](HERE),
    )
    capacity = locks['vm_capacity'](runner, intent, proof, source, 'before_runtime',
                                    sum(item['bytes'] for item in upload['files']))
    metrics = capacity['vm_metrics']
    pending_bytes = capacity['vm_breakdown']['pending_clone_bytes']
    request = {
        'drill_id': intent['drill_id'], 'target_commit': intent['target_commit'], 'binding': binding,
        'vm_seed_sha256': metrics['vm_seed_sha256'], 'clone': {
            'device': metrics['vm_device'], 'block': metrics['vm_block_bytes'], 'maximum': pending_bytes,
            'minimum_before': capacity['vm_required_bytes'],
            'minimum_after': capacity['vm_required_bytes'] - pending_bytes,
        },
    }
    clone_source = driver['raw']('guest-clone.py')
    require(driver['digest'](clone_source) == driver['read']('phase-sources.json')['files']['guest-clone.py'],
            'guest_clone_driver_changed')
    payload = (locks['CHECK_REMOTE'] + f'\nverify_holder({proof!r})\nINPUT={request!r}'
               + f'\nMIME={(NGINX_MIME_BYTES, NGINX_MIME_SHA256)!r}\nHOLDER={proof!r}'
               + '\ndef verify_run_holder():\n    verify_holder(HOLDER)\n'
               + policy['SEED_ALLOCATION_SOURCE'] + '\n').encode() + clone_source
    compile(payload, '<full-dr-guest-clone>', 'exec')
    binding_sha = hashlib.sha256(binding.encode()).hexdigest()
    driver['save']('guest-runtime-intent.json', {
        'drill_id': intent['drill_id'], 'target_commit': intent['target_commit'], 'vm_boot_id': proof['boot_id'],
        'payload_sha256': hashlib.sha256(payload).hexdigest(), 'binding_sha256': binding_sha,
        'vm_seed_sha256': request['vm_seed_sha256'],
    })
    require(locks['require_holder'](intent, runner) == proof, 'runtime_holder_changed')
    values = runner.run_with_input('local_vm', 'python3 -X utf8 -I -S -B -', {'data'}, payload, timeout=600).values
    require(locks['require_holder'](intent, runner) == proof, 'runtime_holder_changed')
    result = json.loads(values['data'])
    require(result['target_commit'] == intent['target_commit'] and result['drill_id'] == intent['drill_id']
            and result['rootfs'] == '/var/lib/sub2api-full-recovery-drills/' + intent['drill_id'] + '/rootfs'
            and result['status'] == 'runtime_prepared_never_started'
            and result['run_binding_sha256'] == binding_sha
            and result['vm_seed_sha256'] == request['vm_seed_sha256']
            and result['guest_started'] is result['inputs_staged'] is result['approved'] is result['signed'] is False
            and result['ip_guest_resolved'] is result['source_unchanged'] is True
            and result['only_clone_delta'] == ['etc/machine-id'] and result['runtime_files_verified'] == 19,
            'runtime_receipt_changed')
    driver['save']('guest-runtime-result.json', result)
    print(json.dumps({key: result[key] for key in ('status', 'runtime_files_verified',
                                                     'source_unchanged', 'elapsed_seconds')}), flush=True)


if __name__ == '__main__':
    main()

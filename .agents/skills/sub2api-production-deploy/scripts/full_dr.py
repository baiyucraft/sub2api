#!/usr/bin/env python3
"""Prepare and run one signed downtime Full DR session."""

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time


TOOLS = Path(__file__).resolve().parent / 'full_dr'
sys.path.insert(0, str(TOOLS))
import binding as bind


OBSERVATIONS = {
    'scope': 'recovery-review-scope.json',
    'snapshot': 'production-observation.json',
    'active-pin': 'active-pin.json',
    'export-lengths': 'production-export-lengths.json',
    'archive-layout': 'production-archive-layout.json',
}
PRODUCTION_OBSERVATIONS = ('observe', 'observe-exports', 'observe-archive-layout', 'observe-workload')
FRESH = ('observe', 'observe-exports', 'observe-archive-layout', 'observe-vm-capacity', 'vm-meter-check',
         'validate', 'freeze')
REVIEWS = {
    'review-prepare': ('independent-review-offline.py', '--prepare-reviews'),
    'review-offline': ('independent-review-offline.py',),
    'review-post': ('independent-review-post-v3.py',),
}
LIVE = ('preflight', 'hold', 'capture', 'probe', 'download', 'export', 'upload', 'helper', 'runtime', 'inputs',
        'stage', 'launch', 'monitor', 'collect', 'clock', 'sign', 'release', 'abort', 'retain',
        'reconcile-launch', 'reconcile-release')
PHASES = ('manifest', 'verify', 'prepare', *FRESH, 'verify-frozen', 'review-material', 'check-reviews', 'workload-plan',
          'observe-workload', 'budget', *REVIEWS, 'independent-offsite', 'precapture', *LIVE)
RECORDED_PHASES = ('hold', 'capture', 'retain')


def sha256(value):
    if not bind.hex_digest(value):
        raise argparse.ArgumentTypeError('expected lowercase SHA-256')
    return value


def arguments(argv=None):
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument('--source-manifest-sha256', '--manifest-sha256', required=True, type=sha256)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest='phase', required=True)
    for phase in PHASES:
        cli = sub.add_parser(phase, parents=[] if phase == 'manifest' else [common], allow_abbrev=False)
        if phase == 'manifest':
            string_options = ('commit', 'profile', 'active-release-id')
            for name in string_options:
                cli.add_argument(f'--{name}', required=True)
            for name in ('owner-source', 'owner-item-readback', 'owner-scope', 'output'):
                cli.add_argument(f'--{name}', required=True, type=Path)
            cli.add_argument('--guest-storage-report', type=Path)
            continue
        if phase in ('verify', 'prepare'):
            cli.add_argument('--source-manifest', required=True, type=Path)
            cli.add_argument('--owner-source', required=True, type=Path)
            cli.add_argument('--owner-item-readback', required=True, type=Path)
            cli.add_argument('--owner-scope', required=True, type=Path)
            if phase == 'prepare':
                cli.add_argument('--run-dir', required=True, type=Path)
            continue
        cli.add_argument('--run-dir', required=True, type=Path)
        if phase == 'precapture':
            cli.add_argument('action', choices=('verify', 'inspect', 'apply'))
            continue
        if phase not in FRESH:
            cli.add_argument('--intent-sha256', required=True, type=sha256)
        if phase in PRODUCTION_OBSERVATIONS:
            cli.add_argument('--observe-production-readonly', required=True, action='store_true')
        if phase == 'observe-vm-capacity':
            cli.add_argument('--observe-vm-readonly', required=True, action='store_true')
        if phase in LIVE or phase == 'vm-meter-check':
            cli.add_argument('--execute', action='store_true', required=phase == 'vm-meter-check')
        if phase in LIVE:
            cli.add_argument('--review-sha256', type=sha256)
        if phase in ('validate', 'freeze'):
            cli.add_argument('--observation-sha256', nargs=5, type=sha256, required=True,
                             metavar=('SCOPE', 'SNAPSHOT', 'ACTIVE', 'EXPORTS', 'LAYOUT'))
            for name in ('snapshot', 'helper', 'archive-meter-linux'):
                cli.add_argument(f'--{name}-sha256', required=True, type=sha256)
        if phase in ('budget', 'observe-workload'):
            cli.add_argument('--workload-sha256', required=True, type=sha256)
        if phase == 'budget':
            for name in ('phase', 'review-material', 'vm'):
                cli.add_argument(f'--{name}-sha256', required=True, type=sha256)
            cli.add_argument('--vm-boot', required=True)
            cli.add_argument('--vm-device', required=True, type=int)
            cli.add_argument('--vm-block', required=True, type=int)
        if phase == 'independent-offsite':
            cli.add_argument('--active-pin-sha256', required=True, type=sha256)
        if phase in REVIEWS:
            cli.add_argument('--approve', action='store_true')
            cli.add_argument('--role', choices=('independent-reviewer',))
            cli.add_argument('--reviewer')
        if phase == 'review-prepare':
            cli.add_argument('--driver-reviewed', action='store_true')
            cli.add_argument('--owner-scope-reviewed', action='store_true')
            cli.add_argument('--material-sha256', type=sha256)
            cli.add_argument('--transfer-checks-sha256', type=sha256)
            cli.add_argument('--guest-storage-approval', type=Path)
            cli.add_argument('--guest-storage-approval-sha256', type=sha256)
        if phase == 'review-offline':
            cli.add_argument('--request-sha256', type=sha256)
        if phase == 'review-post':
            cli.add_argument('--receipt-sha256', type=sha256)
    args, extra = parser.parse_known_args(argv)
    if extra and args.phase != 'precapture':
        parser.error(f'unrecognized arguments: {" ".join(extra)}')
    if args.phase in LIVE and args.execute and args.review_sha256 is None:
        parser.error('--execute requires --review-sha256')
    if args.phase == 'precapture' and any(
        flag.split('=', 1)[0] in ('--run-dir', '--source-manifest-sha256', '--manifest-sha256') for flag in extra
    ):
        parser.error('precapture cannot override the validated run')
    return args, extra


def verify_source(args):
    manifest = bind.verify_manifest(args.source_manifest, args.source_manifest_sha256)
    inputs = {name: bind.original(path, manifest[bind.OWNER_FILES[name]]) for name, path in owner_paths(args).items()}
    for raw in inputs.values():
        bind.document(raw)
    return manifest, inputs


def owner_paths(args):
    return {'owner-source.json': args.owner_source, 'owner-item-readback.json': args.owner_item_readback,
            'owner-scope.json': args.owner_scope}


def prepare(args, manifest, inputs):
    run = args.run_dir
    observation, work = bind.run_paths(run)
    bind.require(run.name.startswith(f"run-{manifest['target_commit'][:12]}-r"), 'run_target_differs')
    bind.verify_owner_scope(run, manifest, inputs['owner-scope.json'])
    paths = {name: bind.original(bind.DRIVER / name, checksum) for name, checksum in manifest['files'].items()}
    source = bind.original(args.source_manifest, args.source_manifest_sha256)
    session = run.parent
    bind.physical(bind.ROOT / '.tmp', directory=True)
    session.parent.mkdir(mode=0o700, exist_ok=True)
    bind.physical(session.parent, directory=True)
    try:
        session.mkdir(mode=0o700)
    except FileExistsError:
        bind.physical(session, directory=True)
        bind.require(bind.original(session / 'source-manifest.json', args.source_manifest_sha256) == source,
                     'session_has_another_manifest')
        for name, data in inputs.items():
            bind.require(bind.original(session / name) == data, 'session_owner_original_changed')
    else:
        bind.save(session / 'source-manifest.json', source)
        for name, data in inputs.items():
            bind.save(session / name, data)
    bind.require(not any(os.path.lexists(path) for path in (run, work, observation)), 'attempt_already_exists')
    run.mkdir(mode=0o700)
    work.mkdir(mode=0o700)
    observation.mkdir(mode=0o700)
    for name, data in paths.items():
        bind.save(run / name, data)
    bind.save(work / 'prepare.json', bind.canonical(bind.prepare_record(run, manifest, args.source_manifest_sha256)))
    bind.verify_run(run, args.source_manifest_sha256)
    print(run)


def invoke(script, flags, *, capture=False):
    return subprocess.run([sys.executable, *bind.FLAGS, str(script), *flags], cwd=bind.ROOT,
                          stdout=subprocess.PIPE if capture else None, check=False)


def native(args, manifest, phase, *flags, capture=False):
    fixed = ('--commit', manifest['target_commit'], '--profile', manifest['profile'],
             '--mode', 'downtime', '--source-manifest-sha256', args.source_manifest_sha256)
    return invoke(args.run_dir / 'run.py', (phase, *fixed, *flags), capture=capture)


def validate_freeze(args, manifest, observation, work):
    bind.require({file.name for file in args.run_dir.iterdir()} == bind.DRIVER_FILES
                 and not os.path.lexists(work / 'freeze-started.json'), 'freeze_already_attempted')
    pins = dict(zip(OBSERVATIONS, args.observation_sha256, strict=True))
    flags = []
    for name, file in OBSERVATIONS.items():
        source = observation / file
        bind.original(source, pins[name])
        option = 'snapshot-file' if name == 'snapshot' else name
        flags.extend((f'--{name}', str(source), f'--{option}-sha256', pins[name]))
    meter = observation / 'archive-meter-linux.json'
    bind.original(meter, args.archive_meter_linux_sha256)
    flags.extend(('--helper-sha256', args.helper_sha256, '--snapshot-sha256', args.snapshot_sha256,
                  '--archive-meter-linux', str(meter), '--archive-meter-linux-sha256', args.archive_meter_linux_sha256))
    checked = native(args, manifest, 'validate-inputs', *flags, capture=True)
    checked.check_returncode()
    validation = bind.document(checked.stdout)
    bind.require(validation['status'] == 'validated_inputs' and validation['target'] == manifest['target_commit']
                 and validation['profile'] == manifest['profile'] and validation['execution_authorized'] is False
                 and validation['source_count'] == len(bind.DRIVER_FILES)
                 and validation['source_set_sha256'] == bind.digest(bind.canonical(manifest['files']))
                 and bind.hex_digest(validation['episode_pins_sha256']), 'native_validation_binding_differs')
    record = work / 'validate-inputs.json'
    if record.exists():
        bind.require(bind.original(record) == checked.stdout, 'prior_native_validation_differs')
    else:
        bind.save(record, checked.stdout)
    if args.phase == 'validate':
        sys.stdout.buffer.write(checked.stdout)
        return
    marker = {'binding': bind.prepare_record(args.run_dir, manifest, args.source_manifest_sha256),
              'episode_pins_sha256': validation['episode_pins_sha256']}
    bind.save(work / 'freeze-started.json', bind.canonical(marker))
    frozen = native(args, manifest, 'freeze', *flags, capture=True)
    frozen.check_returncode()
    closure_line, material_line = frozen.stdout.splitlines()
    closure, material = bind.document(closure_line), bind.document(material_line)
    bind.require(closure['status'] == 'local_closure_prepared' and closure['intent_sha256'] == material['intent_sha256']
                 and closure['drill_id'] == material['drill_id'], 'native_closure_and_review_disagree')
    bind.save(work / 'freeze-result.json', frozen.stdout)
    bind.save(work / 'review-material.json', material_line + b'\n')
    bind.verify_frozen(args.run_dir, manifest, args.source_manifest_sha256, material['intent_sha256'])
    check = native(args, manifest, 'review-material', capture=True)
    check.check_returncode()
    bind.require(bind.document(check.stdout) == material, 'native_review_material_disagrees')
    bind.save(work / 'freeze-completed.json', bind.canonical({
        'intent_sha256': material['intent_sha256'], 'review_material_sha256': bind.digest(material_line + b'\n'),
    }))
    sys.stdout.buffer.write(check.stdout)


def receipt_digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def record_phase(args, manifest, work, flags):
    from release.process import process_identity

    directory = work / 'receipts'
    directory.mkdir(mode=0o700, exist_ok=True)
    bind.physical(directory, directory=True)
    directory = directory / args.phase
    directory.mkdir(mode=0o700)
    start = bind.canonical({'schema': 1, 'phase': args.phase, 'run': args.run_dir.relative_to(bind.ROOT).as_posix(),
                            'intent_sha256': args.intent_sha256, 'review_sha256': args.review_sha256,
                            'source_manifest_sha256': args.source_manifest_sha256, 'started_at': int(time.time())})
    bind.save(directory / 'start.json', start)
    output, errors = directory / 'stdout', directory / 'stderr'
    command = [sys.executable, *bind.FLAGS, str(args.run_dir / 'run.py'), args.phase,
               '--commit', manifest['target_commit'], '--profile', manifest['profile'], '--mode', 'downtime',
               '--source-manifest-sha256', args.source_manifest_sha256, *flags]
    with output.open('xb') as stdout, errors.open('xb') as stderr:
        # An interruption leaves start.json without an exit receipt. A subsequent
        # command cannot replace the record or assume the subprocess has exited.
        child = subprocess.Popen(command, cwd=bind.ROOT, stdout=stdout, stderr=stderr)
        try:
            token = process_identity(child.pid)
        except (OSError, RuntimeError):
            token = None
        code = child.wait()
        for stream in (stdout, stderr):
            stream.flush()
            os.fsync(stream.fileno())
    exit_row = {'schema': 1, 'phase': args.phase, 'start_sha256': bind.digest(start), 'returncode': code,
                'stdout_sha256': receipt_digest(output), 'stderr_sha256': receipt_digest(errors),
                'pid': child.pid, 'exited_at': int(time.time())}
    if token is not None:
        exit_row['process_token'] = token
    bind.save(directory / 'exit.json', bind.canonical(exit_row))
    if output.stat().st_size:
        sys.stdout.buffer.write(bind.original(output))
    if code:
        print(f'{args.phase} exited with code {code}. See the local receipt directory {directory}', file=sys.stderr)
    return code


def review_flags(args):
    return tuple(flag for name in ('approve', 'role', 'reviewer', 'driver_reviewed', 'owner_scope_reviewed', 'material_sha256',
                                  'transfer_checks_sha256', 'guest_storage_approval', 'guest_storage_approval_sha256',
                                  'request_sha256', 'receipt_sha256')
                 if (value := getattr(args, name, None))
                 for flag in (('--' + name.replace('_', '-'),) if value is True
                              else ('--' + name.replace('_', '-'), str(value))))


def main(argv=None):
    args, extra = arguments(argv)
    bind.fixed_environment()
    phase = args.phase
    if phase == 'manifest':
        bind.physical(args.output.parent, directory=True)
        manifest = bind.build_manifest(args.commit, args.profile, args.active_release_id, owner_paths(args),
                                       args.guest_storage_report)
        contents = bind.canonical(manifest) + b'\n'
        bind.save(args.output, contents)
        print(bind.digest(contents))
        return 0
    if phase in ('verify', 'prepare'):
        manifest, inputs = verify_source(args)
        if phase == 'prepare':
            prepare(args, manifest, inputs)
        else:
            print(bind.canonical({'source_count': len(manifest['files']), 'target_commit': manifest['target_commit'],
                                  'source_manifest_sha256': args.source_manifest_sha256}).decode())
        return 0
    run = args.run_dir
    manifest = bind.verify_run(run, args.source_manifest_sha256)
    observation, work = bind.run_paths(run)
    os.environ['SUB2API_FULL_DR_MANIFEST_SHA256'] = args.source_manifest_sha256
    fixture = os.path.lexists(work / 'offline-only.json')
    if phase in FRESH:
        bind.require({file.name for file in run.iterdir()} == bind.DRIVER_FILES,
                     'fresh_run_driver_inventory_required')
        if phase not in ('validate', 'freeze'):
            bind.require(not fixture and not os.path.lexists(work / 'freeze-started.json'), 'fresh_observation_required')
    else:
        bind.verify_frozen(run, manifest, args.source_manifest_sha256, getattr(args, 'intent_sha256', None))
        completion = bind.document(bind.original(work / 'freeze-completed.json'))
        bind.require(completion == {
            'intent_sha256': bind.digest(bind.original(run / 'drill-intent.json')),
            'review_material_sha256': bind.digest(bind.original(work / 'review-material.json')),
        }, 'freeze_completion_binding_differs')
        if phase not in ('verify-frozen', 'review-material', 'workload-plan', 'budget'):
            bind.require(not fixture, 'offline_fixture_has_no_execution_authority')
    if phase in ('validate', 'freeze'):
        validate_freeze(args, manifest, observation, work)
        return 0
    if phase == 'verify-frozen':
        print(bind.canonical({'status': 'frozen_inputs_verified', 'intent_sha256': args.intent_sha256}).decode())
        return 0
    if phase == 'budget':
        from budget import budget

        budget(run, args)
        return 0
    if phase in REVIEWS:
        script, *flags = REVIEWS[phase]
        return invoke(run / script, (*flags, *review_flags(args))).returncode
    if phase in ('vm-meter-check', 'independent-offsite', 'precapture'):
        flags = ('--run-dir', str(run), '--source-manifest-sha256', args.source_manifest_sha256)
        if phase == 'precapture':
            flags = (args.action, *flags, *extra)
        elif phase == 'vm-meter-check':
            flags += ('--execute',)
        elif phase == 'independent-offsite':
            bind.original(run / 'active-pin.json', args.active_pin_sha256)
            flags += ('--intent-sha256', args.intent_sha256, '--active-pin-sha256', args.active_pin_sha256)
        return invoke(TOOLS / f'{phase}.py', flags).returncode
    flags = ()
    if phase in PRODUCTION_OBSERVATIONS:
        flags = ('--observe-production-readonly', '--observation-dir', str(observation))
        if phase == 'observe-workload':
            flags += ('--workload-sha256', args.workload_sha256)
    elif phase == 'observe-vm-capacity':
        flags = ('--observe-vm-readonly', '--observation-dir', str(observation))
    elif phase in LIVE and args.execute:
        flags = ('--execute', '--intent-sha256', args.intent_sha256, '--review-sha256', args.review_sha256)
        if phase in RECORDED_PHASES:
            return record_phase(args, manifest, work, flags)
    return native(args, manifest, phase, *flags).returncode


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        raise SystemExit(f'Full DR blocked: {error}') from None

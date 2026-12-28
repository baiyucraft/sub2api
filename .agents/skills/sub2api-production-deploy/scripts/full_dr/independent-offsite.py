"""Sample native production and offsite capacity against a frozen Full DR run."""

import argparse
import json
from pathlib import Path
import re
import runpy
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', required=True, type=Path)
    parser.add_argument('--source-manifest-sha256', required=True)
    parser.add_argument('--intent-sha256', required=True)
    parser.add_argument('--active-pin-sha256', required=True)
    args = parser.parse_args()
    run = args.run_dir

    tools = runpy.run_path(str(Path(__file__).with_name('vm-meter-check.py')))
    require = tools['require']
    read_file = tools['read_file']
    digest = tools['digest']
    manifest = tools['checked_context'](run, args.source_manifest_sha256)
    target = manifest['target_commit']
    profile = manifest['profile']
    pins = {'active-source.py': manifest['files']['active-source.py'],
            'active-pin.json': args.active_pin_sha256, 'drill-intent.json': args.intent_sha256}

    def checked_inputs():
        require(digest(read_file(run.parent / 'source-manifest.json')) == args.source_manifest_sha256,
                'source_manifest_changed')
        tools['check_driver'](run, manifest, 'active-source.py')
        documents = {name: read_file(run / name) for name in pins}
        require(all(digest(raw) == pins[name] for name, raw in documents.items()), 'bound_inputs_changed')
        return documents

    documents = checked_inputs()
    intent = tools['document'](documents['drill-intent.json'])
    pin = tools['document'](documents['active-pin.json'])
    release_id = intent['source_release_id']
    require(type(intent['schema']) is int and intent['schema'] == 1
            and intent['target_commit'] == target and intent['profile'] == profile
            and re.fullmatch(re.escape(profile + '-' + target[:12]) + r'-[0-9]+-[0-9a-f]{8}', release_id),
            'source_intent_changed')

    from release import capacity
    from release.ssh import SSHRunner

    active = runpy.run_path(str(run / 'active-source.py'))
    require(active['RELEASE_ID'] == manifest['active_release_id'] and intent['base_commit'] == active['COMMIT']
            and intent['production_identity'] == active['PIN'] == pin, 'active_manifest_changed')
    runner = SSHRunner(require_environment=True)
    environment = runner.deployment_environment

    def check_runner():
        environment.assert_current()
        runner.assert_configuration_current()
        require(not any(getattr(runner, key, None) for key in ('event_log_path', 'release_id', 'deployment_mode')),
                'remote_context_forbidden')

    def check_live():
        check_runner()
        require(active['confirm'](runner) == pin, 'active_source_changed')
        check_runner()

    def measure(role, node):
        check_runner()
        sample = capacity.measure(runner, node, role, release_id=release_id)
        check_runner()
        require(all(type(value) is int and value >= 0 for value in sample.values()), 'capacity_fields_invalid')
        capacity.allocation_units(role, sample)
        return sample, int(time.time())

    check_live()
    production, production_at = measure('racknerd', environment.direct_route['target_node'])
    backup, backup_at = measure('backup', environment.deployment['backup_upload']['node'])
    check_live()
    tools['check_main'](target)
    require(checked_inputs() == documents, 'observation_inputs_changed')

    estimate = capacity.backup_estimates(production, backup)
    phases = capacity.release_store_phases(
        backup, estimate['encrypted_bytes'], estimate['next_daily_bytes'], fixed_reserve=True,
    )
    reserve = 1024 ** 3
    rows = capacity.filesystem_peaks('backup', backup, phases, reserve)
    units = capacity.allocation_units('backup', backup)
    for row in rows:
        name = row['paths'][0]
        row.update(device=backup[name + '_device'], allocation_unit=units[name],
                   margin_bytes=row['free_bytes'] - row['required_bytes'])
    print(json.dumps({
        'schema': 1, 'scope': 'independent_readonly_offsite_preview', 'target_commit': target,
        'source_manifest_sha256': args.source_manifest_sha256,
        'run_dir': run.relative_to(tools['ROOT']).as_posix(), 'profile_lookup_only': release_id, 'pins': pins,
        'active_confirmed_before_and_after': True, 'production_observed_at': production_at,
        'offsite_observed_at': backup_at, 'inputs': {'production': production, 'offsite': backup},
        'estimates': estimate, 'phase_write_bytes': phases, 'offsite_filesystems': rows,
        'credited_reclaim_bytes': 0, 'actual_recheck_required': True, 'execution_authorized': False,
    }, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        import traceback

        locations = [(Path(frame.filename).name, frame.lineno) for frame in traceback.extract_tb(error.__traceback__)]
        print('read_only_capacity_failed', type(error).__name__, locations, file=sys.stderr)
        raise SystemExit(1) from None

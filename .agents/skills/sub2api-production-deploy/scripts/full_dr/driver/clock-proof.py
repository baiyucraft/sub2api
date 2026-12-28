"""Two read-only frozen collector observations; no historical clock conversion."""
from pathlib import Path
import argparse, hashlib, json, os, runpy, sys, time

HERE = Path(__file__).resolve().parent
RUN = HERE
FILES = ('phase-sources.json', 'collect-drill-result.py', 'independent-review-post-v3.py',
         'measurements.json', 'run-result.json', 'collection-provenance.json',
         'drill-intent.json', 'review-offline-findings.json', 'review-offline-approval.json')


def need(ok, reason):
    if not ok:
        raise RuntimeError('clock_review:' + reason)


def sha(raw): return hashlib.sha256(raw).hexdigest()
def canonical(value): return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
def read(path): return json.loads(path.read_bytes())


def original_files(provenance):
    downloaded = set(provenance['downloaded_sha256'])
    native = {'measurements.json', 'run-result.json'}
    need(downloaded in (native, native | {'guest-temporary-storage.json'}), 'unexpected_downloaded_file')
    return set(FILES) | downloaded


def verify(proof, receipt, provenance, expected_code):
    need(proof['schema'] == 1 and proof['type'] == 'full-dr-two-readonly-collector-windows', 'proof_type')
    intent = read(RUN / 'drill-intent.json')
    need(proof['drill_id'] == intent['drill_id'] == receipt['drill_id'] and
         proof['target_commit'] == intent['target_commit'] == provenance['target_commit'], 'identity')
    need(proof['collector_code_sha256'] == expected_code == provenance['remote_code_sha256'], 'collector_code')
    need(set(proof['original_sha256']) == original_files(provenance) and
         all(sha((RUN / name).read_bytes()) == digest for name, digest in proof['original_sha256'].items()), 'original_bytes_drift')
    prior_before, prior_after = provenance['remote_before'], provenance['remote_after']
    need(receipt['created_at'] <= receipt['completed_at'] <= prior_before['observed_at']
         <= prior_after['observed_at'], 'original_same_remote_order')
    windows = proof['windows']
    need(len(windows) == 2, 'two_windows_required')
    lower, upper = [], []
    previous_mono = previous_wall = 0
    previous_remote = prior_after['observed_at']
    for window in windows:
        ws, we, ms, me = (
            window[key] for key in (
                'wall_start_ns', 'wall_end_ns', 'monotonic_start_ns', 'monotonic_end_ns'))
        need(all(type(v) is int for v in (ws, we, ms, me)) and 0 <= previous_mono <= ms < me and
             0 <= previous_wall <= ws < we and me - ms <= 180_000_000_000 and
             abs((we - ws) - (me - ms)) <= 1_000_000_000, 'local_window_clock_step_or_order')
        observed = window['observation']
        need(observed['status'] == 'terminal_measured_unsigned' and observed['rootfs_destroyed'] is True and
             observed['original_guest_preserved'] is True and observed['source_bound'] is True and
             observed['drill_id'] == intent['drill_id'] and observed['release_id'] == intent['source_release_id'] and
             observed['target_commit'] == intent['target_commit'] and observed['bundle_sha256'] == intent['bundle_sha256'], 'terminal_identity')
        need(observed['files'] == prior_before['files'] == prior_after['files'] and
             observed['boot_id_sha256'] == prior_before['boot_id_sha256'] == prior_after['boot_id_sha256'], 'same_boot_and_original_receipts')
        need(observed['files']['foreign-before.fingerprints.json']['sha256'] ==
             observed['files']['foreign-after.fingerprints.json']['sha256'], 'foreign_unchanged')
        for period in ('unit_before', 'unit_after'):
            unit = observed[period]
            state = unit['properties']
            idle = state['ActiveState'] == 'inactive' and state['SubState'] == 'dead' and state['MainPID'] == state['ControlPID'] == '0'
            loaded = unit['exit_status_available'] is True and unit['basis'] == 'inactive_loaded_success' and state[
                'LoadState'] == 'loaded' and state['Result'] == 'success' and state['ExecMainStatus'] == '0' and state['ExecMainCode'] == '1'
            unloaded = unit['exit_status_available'] is False and unit['basis'] == 'unloaded_unit_with_complete_receipts_and_empty_cgroup' and state[
                'LoadState'] == 'not-found' and state['Result'] == 'success' and state['ExecMainStatus'] == state['ExecMainCode'] == '0' and state['ControlGroup'] == state['InvocationID'] == ''
            need(idle and (loaded or unloaded), 'honest_terminal_unit')
        remote = observed['observed_at']
        need(type(remote) is int and previous_remote <= remote, 'same_remote_current_order')
        # Integer remote timestamps represent [second, second+1). Local wall
        # time of that event lies somewhere inside this measured request window.
        lower.append(remote * 1_000_000_000 - we)
        upper.append((remote + 1) * 1_000_000_000 - ws)
        previous_mono, previous_wall, previous_remote = me, we, remote
    offset = {'lower_ns': max(lower), 'upper_ns': min(upper)}
    need(offset['lower_ns'] <= offset['upper_ns']
         and proof['current_remote_minus_local_offset'] == offset, 'offset_interval')
    need(proof['historical_local_timestamp_converted'] is False, 'historical_clock_conversion_forbidden')
    return {'same_remote_event_chain': True, 'two_local_wall_monotonic_windows': True,
            'same_boot_original_receipts_terminal_guest_foreign': True,
            'current_remote_minus_local_offset': offset, 'historical_local_timestamp_converted': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args()
    need(sys.flags.isolated == sys.flags.no_site == sys.flags.utf8_mode ==
         sys.flags.dont_write_bytecode == 1 and not sys.flags.optimize, 'isolated_interpreter')
    if not args.execute:
        print(json.dumps({'status': 'two_readonly_collector_observations_plan_only', 'remote_executed': False}))
        return
    need(not (HERE / 'clock-proof.json').exists(), 'proof_exists_inspect_first')
    need(
        not any(
            os.environ.get(key) for key in (
                'SUB2API_EVENT_LOG',
                'SUB2API_RELEASE_ID',
                'SUB2API_DEPLOYMENT_MODE')),
        'release_logging_context')
    collector = runpy.run_path(str(RUN / 'collect-drill-result.py'), run_name='_frozen_readonly_collector')
    intent, config, hashes, data = collector['inputs']()
    code = ('DATA=' + repr(data) + '\n' + collector['REMOTE']).encode()
    original = read(RUN / 'collection-provenance.json')
    need(sha(code) == original['remote_code_sha256'], 'frozen_collector_differs')
    from release.ssh import SSHRunner
    runner = SSHRunner(require_environment=True)
    need(not getattr(runner, 'release_id', None), 'no_remote_log_writes')
    originals = {name: sha((RUN / name).read_bytes()) for name in sorted(original_files(original))}
    proof = {'schema': 1, 'type': 'full-dr-two-readonly-collector-windows', 'drill_id': intent['drill_id'],
             'target_commit': intent['target_commit'], 'collector_code_sha256': sha(code), 'original_sha256': originals,
             'windows': [], 'historical_local_timestamp_converted': False, 'remote_executed': 'two_readonly_collectors_only'}
    for _ in range(2):
        held = collector['require_lock'](intent, runner)
        need(sha((held['boot_id'] + '\n').encode()) ==
             original['remote_before']['boot_id_sha256'], 'clock_boot_changed')
        window = {'wall_start_ns': time.time_ns(), 'monotonic_start_ns': time.monotonic_ns()}
        result = runner.run_with_input('local_vm', 'python3 -X utf8 -I -S -B -', {'collection'}, code, timeout=180)
        window.update(monotonic_end_ns=time.monotonic_ns(), wall_end_ns=time.time_ns(),
                      observation=collector['parse'](result.values['collection'].encode()))
        need(collector['require_lock'](intent, runner) == held, 'clock_holder_changed')
        proof['windows'].append(window)
    lower = max(w['observation']['observed_at'] * 1_000_000_000 - w['wall_end_ns'] for w in proof['windows'])
    upper = min((w['observation']['observed_at'] + 1) * 1_000_000_000 - w['wall_start_ns'] for w in proof['windows'])
    proof['current_remote_minus_local_offset'] = {'lower_ns': lower, 'upper_ns': upper}
    verify(proof, read(RUN / 'measurements.json'), original, sha(code))
    raw = canonical(proof) + b'\n'
    with (HERE / 'clock-proof.json').open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    need((HERE / 'clock-proof.json').read_bytes() == raw, 'proof_readback')
    print(json.dumps({'status': 'two_readonly_collector_windows_verified', 'proof_sha256': sha(raw),
                      'current_offset_lower_seconds': lower / 1e9, 'current_offset_upper_seconds': upper / 1e9,
                      'historical_local_timestamp_converted': False, 'signature_issued': False}, sort_keys=True))


if __name__ == '__main__':
    main()

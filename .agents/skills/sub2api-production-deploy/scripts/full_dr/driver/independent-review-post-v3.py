"""Independently review only this run's actual terminal recovery receipts."""

from pathlib import Path
import argparse, ast, hashlib, json, os, re, runpy, sys, time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
SCRIPTS = REPO / '.agents/skills/sub2api-production-deploy/scripts'


def findings_binding_matches(approval, findings_sha256, launch_intent=None):
    if not isinstance(findings_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', findings_sha256):
        return False
    if approval.get('findings_sha256') != findings_sha256:
        return False
    return launch_intent is None or launch_intent.get('findings_sha256') == findings_sha256


def offline_approval_schema_matches(approval):
    return (
        type(approval.get('schema')) is int
        and approval.get('schema') == 2
        and approval.get('type') == 'sub2api-isolated-recovery-approval'
        and approval.get('independent') is True
    )


def review_launch_chain(driver, helper, intent, proof, before, after):
    read, document, need = helper['read'], helper['document'], helper['need']
    raw = read('drill-launch-receipt.json')
    receipt = document('drill-launch-receipt.json')
    driver['validate_launch_record'](intent, proof, document('drill-launch-intent.json'), receipt)
    need(raw == driver['canonical'](receipt), 'launch_receipt_encoding_changed')
    for observed in (before, after):
        remote = observed['files']['launch-confirmed.json']
        need(
            remote['path']
            == '/var/lib/sub2api-full-recovery-drills/' + intent['drill_id'] + '/launch-confirmed.json'
            and remote['mode'] == '0o400'
            and remote['uid'] == remote['gid'] == 0
            and remote['links'] == 1
            and remote['bytes'] == len(raw)
            and remote['sha256'] == helper['checksum'](raw),
            'remote_launch_unconfirmed',
        )
    # Cache every original stage witness used by the shared XOR/sequence verifier.
    for phase in driver['ONCE']:
        if phase == 'sign':
            break
        read('phase-' + phase + '-start.json')
        end = 'phase-' + phase + '-exit.json'
        if phase == 'launch' and os.path.lexists(HERE / 'phase-launch-uncertain.json'):
            end = 'phase-launch-uncertain.json'
        read(end)
    if os.path.lexists(HERE / 'launch-reconciled.json'):
        read('launch-reconciled.json')
        need(read('launch-confirmed.remote.json') == raw, 'reconciliation_missing_remote_receipt')
    else:
        need(not os.path.lexists(HERE / 'launch-confirmed.remote.json'), 'orphan_remote_receipt')
    need(driver['phase_state'](intent) == ('sign', None), 'post_phase_not_ready')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--approve', action='store_true')
    parser.add_argument('--role', choices=('independent-reviewer',))
    parser.add_argument('--reviewer')
    parser.add_argument('--receipt-sha256')
    args = parser.parse_args()
    if not (
        sys.flags.isolated == sys.flags.no_site == sys.flags.utf8_mode == sys.flags.dont_write_bytecode == 1
        and not sys.flags.optimize
    ):
        raise RuntimeError('fixed_isolated_interpreter_required')
    missing = [
        name
        for name in (
            'measurements.json',
            'run-result.json',
            'collection-provenance.json',
            'review-offline-findings.json',
            'review-offline-approval.json',
        )
        if not (HERE / name).is_file()
    ]
    if missing:
        print(
            json.dumps(
                {
                    'status': 'waiting_for_actual_terminal_receipts',
                    'missing': missing,
                    'approval_issued': False,
                }
            )
        )
        return
    helper = runpy.run_path(
        str(HERE / 'independent-review-offline.py'), run_name='_independent_review_helpers'
    )
    REVIEWER = helper['reviewer']()
    document, read, checksum, canonical, need = (
        helper[x] for x in ('document', 'read', 'checksum', 'canonical', 'need')
    )
    git, derive_scope, write_new = (helper[x] for x in ('git', 'derive_scope_batched', 'write_new'))
    runpy.run_path(str(SCRIPTS / 'release.py'), run_name='_independent_post_maintenance')[
        '_maintenance_imports'
    ](SCRIPTS)
    from release import recovery_evidence as evidence
    from release.recovery_evidence import (
        validate_measurements,
        validate_redis_measurement,
        original_report,
        PHASES,
    )
    from release.full_recovery_authorization import _receipt, _approval, _payload, APPROVAL_FIELDS
    from release.recovery_bundle import verify_recovery_bundle, recovery_bundle_sha256
    from release.process import process_identity

    def sha(name):
        return checksum(read(name))

    checks = {}

    def check(name, condition):
        checks[name] = bool(condition)
        need(condition, 'review_failed:' + name)

    now = int(time.time())
    receipt = _receipt(document('measurements.json'), now=now)
    run, provenance, request, config = (
        document(x)
        for x in (
            'run-result.json',
            'collection-provenance.json',
            'offline-request.json',
            'drill-config.json',
        )
    )
    intent, capture, report, wrapper, closure = (
        document(x)
        for x in (
            'drill-intent.json',
            'capture-receipt.json',
            'classification.json',
            'recovery-review-scope.json',
            'closure-receipt.json',
        )
    )
    offline, approval = document('review-offline-findings.json'), document('review-offline-approval.json')
    source, measured = receipt['source'], receipt['measurements']
    target, base, drill = intent['target_commit'], intent['base_commit'], intent['drill_id']
    driver_review = document('followup-driver-independent-review.json')
    source_transfer_review = document('source-transfer-independent-review.json')
    driver = runpy.run_path(str(HERE / 'run.py'))
    storage_policy = driver['guest_storage_policy'](intent, source_transfer_review)
    downloaded_names = {'measurements.json', 'run-result.json'}
    if storage_policy:
        read(driver['GUEST_STORAGE_TEST_REPORT'])
        read(driver['GUEST_STORAGE_TEST_OUTPUT'])
        read(driver['GUEST_STORAGE_ASSET_PROOF'])
        downloaded_names.add('guest-temporary-storage.json')
    active_source = runpy.run_path(str(HERE / 'active-source.py'))
    check(
        'actual_active_slot_and_docker',
        offline['checks']['actual_active_slot_and_docker'] is True
        and active_source['validate_evidence'](document, document('guest-manifest.json'), request)
        and all(
            active_source['exact'](row['production_identity'], active_source['PIN'])
            for row in (driver_review, source_transfer_review)
        ),
    )
    check(
        'exact_current_target',
        git('rev-parse', 'HEAD').decode().strip()
        == target
        == request['target_commit']
        == wrapper['scope']['target_commit']
        == document('phase-sources.json')['target_commit']
        == driver_review['target_commit']
        == source_transfer_review['target_commit'],
    )
    check('clean_worktree', not git('status', '--porcelain').strip())
    offline_findings_sha256 = sha('review-offline-findings.json')
    check(
        'exact_independent_offline_review',
        offline['independent'] is True
        and offline['role'] == helper['REVIEW_ROLE']
        and offline['reviewer'] == approval['reviewer'] == request['reviewer'] == REVIEWER
        and offline['audit_id'] == approval['audit_id'] == request['audit_id']
        and offline['drill_id'] == drill
        and offline['target_commit'] == target
        and offline['base_commit'] == base
        and offline['request_sha256'] == approval['request_sha256'] == sha('offline-request.json')
        and offline_approval_schema_matches(approval)
        and findings_binding_matches(approval, offline_findings_sha256)
        and offline['review_script_sha256'] == sha('independent-review-offline.py')
        and all(value is True for value in offline['checks'].values()),
    )
    check(
        'offline_review_inputs_unchanged',
        all(sha(name) == value for name, value in offline['input_sha256'].items()),
    )
    check(
        'original_classification_preserved',
        report == original_report(report)
        and report['base_commit'] == base
        and report['target_commit'] == target
        and report['mode'] == 'full'
        and sha('classification.json') == closure['classification_file_sha256'],
    )
    scope = derive_scope(evidence, report)
    check(
        'native_current_scope_exact',
        scope == wrapper['scope']
        and wrapper['report'] == report
        and checksum(canonical(scope)) == intent['scope_sha256'] == closure['scope_sha256']
        and checksum(canonical(report)) == closure['classification_sha256']
        and sha('recovery-review-scope.json') == intent['scope_file_sha256'] == closure['scope_file_sha256'],
    )
    check(
        'fresh_driver_review_binding',
        driver_review['independent'] is True
        and driver_review['base_commit'] == base
        and driver_review['target_commit'] == target
        and driver_review['scope_file_sha256'] == intent['scope_file_sha256']
        and driver_review['scope_sha256'] == checksum(canonical(scope))
        and driver_review['helper_bundle_sha256'] == intent['bundle_sha256']
        and driver_review['authorization_sha256'] == request['user_authorization_sha256']
        and driver_review['decision'] == 'approve',
    )
    check(
        'fresh_source_transfer_review_binding',
        source_transfer_review['independent'] is True
        and source_transfer_review['base_commit'] == base
        and source_transfer_review['target_commit'] == target
        and source_transfer_review['scope_file_sha256'] == intent['scope_file_sha256']
        and source_transfer_review['scope_sha256'] == checksum(canonical(scope))
        and source_transfer_review['helper_bundle_sha256'] == intent['bundle_sha256']
        and source_transfer_review['authorization_sha256'] == request['user_authorization_sha256']
        and source_transfer_review['driver_review_sha256'] == sha('followup-driver-independent-review.json')
        and source_transfer_review['reviewed_files'] == driver_review['reviewed_files']
        and source_transfer_review['source_transfer_sha256']
        == driver_review['reviewed_files']['source-transfer.py']
        and set(source_transfer_review['checks']) == helper['SOURCE_TRANSFER_CHECKS']
        and all(value is True for value in source_transfer_review['checks'].values()),
    )
    driver['reviewed_driver'](intent)
    bundle = document('helper/recovery-helper-bundle.json')
    verify_recovery_bundle(HERE / 'helper', bundle)
    check(
        'exact_current_helper_closure',
        bundle['commit_sha'] == target
        and recovery_bundle_sha256(bundle)
        == scope['recovery_helper_bundle_sha256']
        == receipt['recovery_helper_bundle_sha256']
        == request['recovery_helper_bundle_sha256']
        == provenance['bundle_sha256'],
    )
    collector_path = '.agents/skills/sub2api-production-deploy/scripts/release/full_recovery_drill.py'
    collector = git('show', target + ':' + collector_path)
    collector_sha = checksum(collector)
    check(
        'exact_current_collector',
        collector == (REPO / collector_path).read_bytes()
        and collector_sha == request['collector_sha256']
        and request['collector_id'] == 'linux-root:' + collector_sha,
    )
    authorization_raw = read('user-authorization.txt')
    check(
        'actual_user_authorization',
        helper['authorization_matches'](authorization_raw, request, read)
        and checksum(authorization_raw) == approval['user_authorization_sha256']
        and driver_review['authorization_sha256']
        == source_transfer_review['authorization_sha256']
        == request['user_authorization_sha256'],
    )
    meter_name = driver['ARCHIVE_METER_LINUX']
    check(
        'archive_meter_linux_input_unchanged',
        driver['archive_meter_linux_matches'](document(meter_name), target)
        and sha(meter_name) == document('phase-sources.json')['archive_meter_linux_sha256'],
    )
    check(
        'reviewed_driver_bytes_unchanged',
        set(driver_review['reviewed_files']) == set(helper['DRIVER_FILES'])
        and all(sha(name) == digest for name, digest in driver_review['reviewed_files'].items())
        and source_transfer_review['source_transfer_sha256']
        == driver_review['reviewed_files']['source-transfer.py']
        and source_transfer_review['driver_review_sha256'] == sha('followup-driver-independent-review.json'),
    )
    launched, launch_intent = document('drill-launch-receipt.json'), document('drill-launch-intent.json')
    staged_hashes = {
        name: sha(name) for name in ('guest-manifest.json', 'offline-request.json', 'drill-config.json')
    }
    check(
        'launch_bound_to_actual_approval',
        launch_intent['approval_sha256'] == sha('review-offline-approval.json')
        and findings_binding_matches(approval, offline_findings_sha256, launch_intent)
        and launch_intent['input_sha256'] == staged_hashes
        and launched['status'] == 'worker_launched'
        and launch_intent['unit'] == launched['unit'] == 'sub2api-' + drill
        and all(
            launched[k] == 'true'
            for k in ('authorization_verified', 'probe_ready', 'plan_verified', 'drill_started')
        ),
    )
    check(
        'current_run_namespace',
        all(
            x['drill_id'] == drill
            for x in (receipt, run, provenance, request, config, launched, launch_intent)
        )
        and source['release_id']
        == config['release_id']
        == request['release_id']
        == intent['source_release_id'],
    )
    result_fields = {
        'schema',
        'status',
        'drill_id',
        'measurements_sha256',
        'owned_guest_destroyed',
        'signed_review',
        'candidate_load_status',
    }
    check(
        'actual_terminal_measured_result',
        set(run) == result_fields
        and type(run['schema']) is int
        and run['schema'] == 1
        and run['status'] == 'measured'
        and run['owned_guest_destroyed'] is True
        and run['signed_review'] == 'pending'
        and run['candidate_load_status'] == 'not_required'
        and run['measurements_sha256'] == sha('measurements.json'),
    )
    check(
        'unsigned_collection_only',
        provenance['status'] == 'collected_unsigned_measurements'
        and provenance['signature_issued'] is False
        and provenance['signed_review'] == 'pending'
        and provenance['target_commit'] == target,
    )
    check(
        'exact_reviewed_collection_script',
        sha('collect-drill-result.py')
        == provenance['script_sha256']
        == offline['input_sha256']['collect-drill-result.py'],
    )
    check(
        'collection_inputs_unchanged',
        all(sha(name) == digest for name, digest in provenance['input_sha256'].items()),
    )
    check(
        'downloaded_original_receipts_exact',
        set(provenance['downloaded_sha256']) == downloaded_names
        and all(sha(name) == digest for name, digest in provenance['downloaded_sha256'].items()),
    )
    before, after = provenance['remote_before'], provenance['remote_after']
    check(
        'remote_files_and_boot_stable',
        before['files'] == after['files']
        and before['boot_id_sha256'] == after['boot_id_sha256']
        and before['observed_at'] <= after['observed_at'],
    )
    check(
        'remote_observations_are_terminal',
        all(
            x['status'] == 'terminal_measured_unsigned'
            and x['rootfs_destroyed'] is True
            and x['original_guest_preserved'] is True
            and x['source_bound'] is True
            and x['drill_id'] == drill
            and x['release_id'] == source['release_id']
            and x['target_commit'] == target
            and x['bundle_sha256'] == scope['recovery_helper_bundle_sha256']
            for x in (before, after)
        ),
    )
    bases = set()
    for label, observed in (('before', before), ('after', after)):
        check(
            'remote_' + label + '_root_regular_receipts',
            all(
                x['uid'] == x['gid'] == 0
                and x['links'] == 1
                and x['mode'] in {'0o400', '0o600'}
                and x['bytes'] > 0
                for x in observed['files'].values()
            ),
        )
        check(
            'remote_' + label + '_actual_downloaded_bytes',
            all(
                observed['files'][name]['sha256'] == sha(name)
                and observed['files'][name]['bytes'] == len(read(name))
                for name in downloaded_names
            ),
        )
        for period in ('unit_before', 'unit_after'):
            unit = observed[period]
            state = unit['properties']
            bases.add(unit['basis'])
            inactive = (
                state['ActiveState'] == 'inactive'
                and state['SubState'] == 'dead'
                and state['MainPID'] == state['ControlPID'] == '0'
            )
            loaded = (
                unit['exit_status_available'] is True
                and unit['basis'] == 'inactive_loaded_success'
                and state['LoadState'] == 'loaded'
                and state['Result'] == 'success'
                and state['ExecMainStatus'] == '0'
                and state['ExecMainCode'] == '1'
            )
            unloaded = (
                unit['exit_status_available'] is False
                and unit['basis'] == 'unloaded_unit_with_complete_receipts_and_empty_cgroup'
                and state['LoadState'] == 'not-found'
                and state['Result'] == 'success'
                and state['ExecMainStatus'] == state['ExecMainCode'] == '0'
                and state['ControlGroup'] == state['InvocationID'] == ''
            )
            check(
                'remote_' + label + '_' + period + '_honest_terminal_identity',
                inactive and (loaded or unloaded),
            )
    check(
        'foreign_original_receipts_unchanged',
        before['files']['foreign-before.fingerprints.json']['sha256']
        == before['files']['foreign-after.fingerprints.json']['sha256'],
    )
    tree = ast.parse(read('collect-drill-result.py').decode('utf8'))
    constants = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for name in node.targets:
                if isinstance(name, ast.Name) and name.id in {'REMOTE', 'RESULT_FIELDS'}:
                    constants[name.id] = ast.literal_eval(node.value)
    data = {
        'drill_id': drill,
        'release_id': intent['source_release_id'],
        'stage': document('helper-stage.json')['remote'],
        'target_commit': target,
        'base_commit': base,
        'bundle_sha256': intent['bundle_sha256'],
        'bundle_file_sha256': sha('helper/recovery-helper-bundle.json'),
        'bundle_verifier_sha256': bundle['files'][
            '.agents/skills/sub2api-production-deploy/scripts/release/recovery_bundle.py'
        ],
        'source_snapshot_sha256': sha('source/source-snapshot.json'),
        'launch_started_at': launched['started_at'],
        'launch_receipt_sha256': sha('drill-launch-receipt.json'),
        'result_fields': sorted(constants['RESULT_FIELDS']),
        'input_sha256': staged_hashes,
        'guest_storage_policy': storage_policy,
    }
    check(
        'exact_remote_collector_code',
        checksum(('DATA=' + repr(data) + '\n' + constants['REMOTE']).encode())
        == provenance['remote_code_sha256'],
    )
    # Fresh observations establish current clock bounds and unchanged original
    # receipt bytes. Historical local timestamps are never translated using it.
    proof_raw = read('clock-proof.json')
    clock_proof = helper['decode_object'](proof_raw)
    check(
        'clock_source_review_binding',
        {'clock-proof.py', 'independent-review-post-v3.py'} <= set(driver_review['reviewed_files'])
        and sha('clock-proof.py') == driver_review['reviewed_files']['clock-proof.py']
        and sha('independent-review-post-v3.py')
        == driver_review['reviewed_files']['independent-review-post-v3.py'],
    )
    clock_api = runpy.run_path(str(HERE / 'clock-proof.py'), run_name='_review_clock_windows')
    clock_checks = clock_api['verify'](clock_proof, receipt, provenance, provenance['remote_code_sha256'])
    check(
        'actual_collection_time_chain',
        all(
            clock_checks[key] is True
            for key in (
                'same_remote_event_chain',
                'two_local_wall_monotonic_windows',
                'same_boot_original_receipts_terminal_guest_foreign',
            )
        )
        and clock_checks['historical_local_timestamp_converted'] is False,
    )
    source_fields = {
        'kind',
        'artifact_sha256',
        'observed_artifact_sha256',
        'artifact_bytes',
        'identity_available',
        'decryption_verified',
        'decrypted_sha256',
        'release_id',
        'recovery_point_sha256',
        'pre_image_id',
        'recipient_type',
        'approved_recipient_sha256',
        'derived_recipient_sha256',
        'approved_identity_sha256',
        'observed_identity_sha256',
        'archive_inventory',
        'archive_inventory_sha256',
    }
    check(
        'real_encrypted_source_shape',
        set(source) == source_fields
        and source['kind'] == 'encrypted-production-baseline'
        and source['identity_available'] is True
        and source['decryption_verified'] is True
        and source['recipient_type'] == 'age1',
    )
    check(
        'actual_ciphertext_and_decrypted_point',
        source['artifact_sha256']
        == source['observed_artifact_sha256']
        == request['artifact_sha256']
        == capture['artifact_sha256']
        and source['artifact_bytes'] == request['artifact_bytes'] == capture['artifact_bytes']
        and source['decrypted_sha256'] == source['recovery_point_sha256'] == capture['recovery_point_sha256'],
    )
    check(
        'actual_decryption_identity',
        source['approved_identity_sha256']
        == source['observed_identity_sha256']
        == request['approved_identity_sha256']
        and source['approved_recipient_sha256']
        == source['derived_recipient_sha256']
        == request['approved_recipient_sha256'],
    )
    archive = source['archive_inventory']
    check(
        'actual_archive_inventory',
        set(archive)
        == {
            'artifact_sha256',
            'decrypted_sha256',
            'recovery_point_sha256',
            'postgres_dump_sha256',
            'redis_rdb_sha256',
        }
        and all(
            archive[key] == source[key]
            for key in ('artifact_sha256', 'decrypted_sha256', 'recovery_point_sha256')
        )
        and checksum(canonical(archive)) == source['archive_inventory_sha256']
        and archive['postgres_dump_sha256']
        == capture['postgres_dump_sha256']
        == measured['postgres']['dump_sha256']
        and archive['redis_rdb_sha256'] == capture['redis_rdb_sha256'] == measured['redis']['rdb_sha256'],
    )
    snapshot = document('source/source-snapshot.json')
    check(
        'actual_source_image_and_compose',
        source['pre_image_id']
        == request['pre_image_id']
        == capture['captured_image_id']
        == capture['pre_switch_image_id']
        == measured['compose']['old_image_id']
        == measured['compose']['restored_image_id']
        == snapshot['current_image_id']
        == intent['production_current_image_id']
        and measured['compose']['render_before_sha256']
        == measured['compose']['render_after_sha256']
        == capture['compose_render_sha256'],
    )
    check(
        'actual_source_commit',
        request['drill_context']['commit_sha'] == snapshot['production_current_commit_sha'] == base
        and request['drill_context']['source_snapshot_sha256'] == sha('source/source-snapshot.json'),
    )
    validate_measurements(measured, receipt)
    validate_redis_measurement(
        measured['redis'],
        isolation=measured['isolation'],
        rdb_sha256=archive['redis_rdb_sha256'],
        created_at=receipt['created_at'],
        completed_at=receipt['completed_at'],
        health_budget_max=180000,
    )
    check('native_measurement_validators', True)
    check(
        'eight_checkpoints_once_resume_zero',
        set(measured['checkpoints']) == set(PHASES)
        and all(
            x['apply_count'] == 1
            and x['resume_apply_count'] == 0
            and x['completed'] is True
            and x['live_reverified'] is True
            for x in measured['checkpoints'].values()
        ),
    )
    check(
        'two_real_interruptions_resume_without_reload',
        all(
            measured['faults'][name]['exit_code'] == 79
            and measured['faults'][name]['resume_verified'] is True
            and measured['faults'][name]['postgres_oid_before']
            == measured['faults'][name]['postgres_oid_after']
            and measured['faults'][name]['redis_run_before_sha256']
            == measured['faults'][name]['redis_run_after_sha256']
            for name in ('app_healthy_interrupt', 'cleanup_before_interrupt')
        ),
    )
    check(
        'seven_private_namespaces_and_engine',
        len(measured['isolation']['namespaces']) == 7
        and all(
            x['host'] != x['guest'] == x['guest_pid1'] for x in measured['isolation']['namespaces'].values()
        )
        and measured['isolation']['host_docker_engine_id_sha256']
        != measured['isolation']['guest_docker_engine_id_sha256'],
    )
    check(
        'owned_cleanup_and_foreign_unchanged',
        all(
            measured['cleanup'][name] is True
            for name in (
                'plaintext_destroyed',
                'owned_guest_destroyed',
                'active_claim_cleared',
                'stale_ingress_removed',
                'foreign_resources_unchanged',
            )
        )
        and measured['cleanup']['foreign_before_sha256'] == measured['cleanup']['foreign_after_sha256'],
    )
    check(
        'measured_rto_within_budget',
        measured['rto']['started_at'] == receipt['created_at']
        and measured['rto']['completed_at'] == receipt['completed_at']
        and 0 < measured['rto']['elapsed_ms'] <= measured['rto']['budget_ms'] <= 7200000,
    )
    lock_api = runpy.run_path(str(HERE / 'hold-locks.py'))
    held, proof = lock_api['local_holder'](intent)
    check(
        'current_shared_holder',
        held['status'] == 'held'
        and held['drill_id'] == drill
        and held['target_commit'] == target
        and process_identity(held['pid']) == held['process_token']
        and int(time.time()) - held['heartbeat_at'] <= 15
        and all(
            held[k] is True
            for k in ('global_release_lock', 'canonical_vm_guard', 'remote_vm_gate_lock', 'remote_unit_lock')
        )
        and held['remote_vm_gate_mode'] == 'WRITE'
        and held['remote_unit_mode'] == 'READ',
    )
    check(
        'remote_launch_budget_and_identity',
        launched['vm_boot_id'] == proof['boot_id']
        and launched['run_binding'] == proof['run_binding']
        and 600 <= launched['runtime_limit'] == launch_intent['timeout'] <= 7200
        and launched['started_at'] + launch_intent['timeout'] + 60 <= request['expires_at']
        and measured['rto']['budget_ms'] == launch_intent['timeout'] * 1000,
    )
    check('post_phase_ready', review_launch_chain(lock_api['DRIVER'], helper, intent, proof, before, after))
    check(
        'collected_on_holder_boot', before['boot_id_sha256'] == checksum((proof['boot_id'] + '\n').encode())
    )
    capacity = document('capacity-before_launch.json')
    approved, binding = lock_api['DRIVER']['capacity_admission'](intent)
    vm_ceiling = (
        approved['vm_compact_requires_independent_approval']
        if storage_policy
        else approved['vm_conservative']
    )
    launch_source = lock_api['CAPACITY']['receiving_source'](
        document('capture-execution.json'),
        request['artifact_bytes'],
        document('source/export-receipt.json'),
        document('archive-capacity-meter.json'),
        lock_api['CAPACITY']['read_transfer_metadata_lengths'](HERE),
    )
    launch_breakdown = lock_api['capacity_components'](
        launch_source, 'before_launch', 0, capacity['vm_metrics']
    )
    check(
        'launch_capacity',
        capacity['ready'] is True
        and capacity['phase'] == 'before_launch'
        and capacity['vm_boot_id'] == proof['boot_id']
        and capacity['capacity_admission_sha256'] == binding['capacity_source_sha256']
        and capacity['intent_sha256'] == sha('drill-intent.json')
        and capacity['budget_sha256'] == checksum(canonical(launch_source))
        and capacity['archive_layout_sha256'] == sha(lock_api['DRIVER']['ARCHIVE_LAYOUT'])
        and capacity['archive_meter_sha256'] == sha('archive-capacity-meter.json')
        and capacity['vm_metrics']['guest_storage_policy'] == storage_policy
        and capacity['vm_breakdown'] == launch_breakdown
        and capacity['vm_free_bytes'] == capacity['vm_metrics']['vm_free_bytes']
        and capacity['vm_metrics']['vm_free_inodes'] >= launch_breakdown['vm_required_inodes']
        and launch_breakdown['vm_required_inodes'] <= vm_ceiling['vm_required_inodes']
        and launch_breakdown['vm_required_bytes'] <= vm_ceiling['vm_required_bytes']
        and capacity['vm_free_bytes']
        >= capacity['vm_required_bytes']
        == launch_breakdown['vm_required_bytes']
        > 0,
    )
    if storage_policy:
        storage = document('guest-temporary-storage.json')
        monitor_raw = read('guest-monitor.jsonl')
        capacity_api = runpy.run_path(str(HERE / 'capacity-policy.py'))
        samples = [json.loads(line) for line in monitor_raw.splitlines()]
        check(
            'guest_restore_capacity_matches_launch',
            config.get('guest_restore_capacity') == capacity_api['guest_restore_capacity'](capacity),
        )
        check(
            'guest_storage_actual_evidence',
            capacity_api['guest_storage_receipt_matches'](
                storage, intent, capacity, source, measured['isolation'], proof, storage_policy
            ),
        )
        low_water = capacity_api['guest_low_water'](
            samples, storage, capacity, proof, sha('drill-launch-intent.json'), receipt, measured['isolation']
        )
        check('guest_storage_host_low_water_and_identity', low_water is not None)
    else:
        check('conservative_guest_config', 'guest_restore_capacity' not in config)
    helper_stage = lock_api['helper_stage'](document('helper-stage.json'), intent, proof)
    check(
        'local_lease_binds_frozen_run_boot_capture_and_holder',
        held['source_release_id'] == intent['source_release_id']
        and held['run_binding'] == proof['run_binding']
        and held['remote']['boot_id'] == proof['boot_id']
        and request['artifact_sha256'] == lock_api['capture_sha'](intent, proof)
        and helper_stage == document('helper-stage.json')['remote'],
    )
    approved_at = int(time.time())
    findings = {
        'schema': 1,
        'type': 'independent-full-recovery-findings',
        'independent': True,
        'reviewer': REVIEWER,
        'audit_id': request['audit_id'],
        'reviewed_at': approved_at,
        'drill_id': drill,
        'source_release_id': source['release_id'],
        'base_commit': base,
        'target_commit': target,
        'classification': report,
        'scope_sha256': checksum(canonical(scope)),
        'helper_bundle_sha256': scope['recovery_helper_bundle_sha256'],
        'collector_sha256': collector_sha,
        'checks': checks,
        'input_sha256': {name: checksum(raw) for name, raw in helper['SOURCE_CACHE'].items()},
        'review_script_sha256': checksum(Path(__file__).read_bytes()),
        'measured_summary': {
            'created_at': receipt['created_at'],
            'completed_at': receipt['completed_at'],
            'rto_elapsed_ms': measured['rto']['elapsed_ms'],
            'redis_health_wait_ms': measured['redis']['health_wait_ms'],
            'redis_health_budget_ms': measured['redis']['health_budget_ms'],
            'checkpoint_count': len(PHASES),
            'interruption_exit_codes': [
                measured['faults'][name]['exit_code']
                for name in ('app_healthy_interrupt', 'cleanup_before_interrupt')
            ],
            'old_image_id': source['pre_image_id'],
            'artifact_sha256': source['artifact_sha256'],
            'recovery_point_sha256': source['recovery_point_sha256'],
            'worker_terminal_bases': sorted(bases),
        },
        'decision': (
            'Approve exact completed pre-Gate Full DR measurements for the existing controlled signer; '
            'no application Gate, production deployment or postrelease baseline is asserted.'
        ),
        'limits': [
            'Original collection and two fresh read-only observations use the exact frozen collector. '
            'Current wall/monotonic clock bounds are not used to reconstruct historical cross-machine times.',
            'An unloaded worker historical exit status is unavailable; its terminal proof is complete original '
            'receipts, empty cgroup, absent Guest rootfs and mounts, and stable file and boot identities.',
            'No complete tool qualification test-suite pass is asserted by this measurement review.',
            'PostgreSQL and Redis were captured at separate consistency points; cross-store atomicity is not claimed.',
            'Current application Gate and production deployment, plus fresh postrelease recovery evidence, '
            'remain separate.',
        ],
        'formal_measurements_approved': True,
        'signature_issued_by_reviewer': False,
    }
    findings['clock_boundary_review'] = {
        'proof_sha256': checksum(proof_raw),
        'driver_review_sha256': sha('followup-driver-independent-review.json'),
        'checks': clock_checks,
    }
    findings['role'] = helper['REVIEW_ROLE']
    if storage_policy:
        findings['guest_sampled_storage'] = low_water
    findings_raw = canonical(findings) + b'\n'
    consent = {
        'schema': 1,
        'type': 'sub2api-full-recovery-approval',
        'drill_id': drill,
        'collector_id': 'linux-root:' + collector_sha,
        'collector_sha256': collector_sha,
        'reviewer': REVIEWER,
        'audit_id': request['audit_id'],
        'independent': True,
        'approved_at': approved_at,
        'expires_at': receipt['completed_at'] + 86400,
        'findings_sha256': checksum(findings_raw),
        'user_authorization_sha256': request['user_authorization_sha256'],
        'receipt_sha256': sha('measurements.json'),
        'classification_sha256': checksum(canonical(report)),
        'approved_identity_sha256': source['approved_identity_sha256'],
        'approved_recipient_sha256': source['approved_recipient_sha256'],
    }
    check(
        'native_final_approval_schema',
        set(consent) == APPROVAL_FIELDS and approved_at >= receipt['completed_at'],
    )
    _approval(consent, now=approved_at)
    payload = _payload(receipt, consent, scope)
    need(all(payload[key] == value for key, value in scope.items()), 'native_payload_scope_differs')
    for name, raw in list(helper['SOURCE_CACHE'].items()):
        need(read(name) == raw, 'input_changed_before_approval')
    if not args.approve:
        print(
            json.dumps(
                {
                    'status': 'actual_terminal_receipts_reviewed_no_approval_issued',
                    'checks': len(checks),
                    'receipt_sha256': sha('measurements.json'),
                    'rto_elapsed_ms': measured['rto']['elapsed_ms'],
                }
            )
        )
        return
    helper['explicit_approval'](args, REVIEWER, sha('measurements.json'), args.receipt_sha256)
    need(lock_api['local_holder'](intent)[1] == proof, 'holder_changed_before_approval')
    need(
        not any(
            (HERE / name).exists() for name in ('review-post-v3-findings.json', 'review-post-approval.json')
        ),
        'approval_output_exists_inspect_first',
    )
    # Freeze the schema check before serializing; its value is already verified.
    findings['checks'] = dict(checks)
    findings_raw = canonical(findings) + b'\n'
    consent['findings_sha256'] = checksum(findings_raw)
    findings_sha = write_new('review-post-v3-findings.json', findings)
    approval_sha = write_new('review-post-approval.json', consent)
    print(
        json.dumps(
            {
                'status': 'exact_completed_full_dr_approved_for_signer',
                'checks': len(checks),
                'drill_id': drill,
                'target_commit': target,
                'receipt_sha256': sha('measurements.json'),
                'findings_sha256': findings_sha,
                'approval_sha256': approval_sha,
                'rto_elapsed_ms': measured['rto']['elapsed_ms'],
                'signature_issued': False,
            },
            sort_keys=True,
        )
    )


if __name__ == '__main__':
    main()

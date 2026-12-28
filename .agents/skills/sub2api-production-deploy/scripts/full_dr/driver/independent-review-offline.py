"""Independently approve only this run's actual offline recovery request."""

from pathlib import Path
import argparse, datetime, hashlib, json, os, re, runpy, stat, subprocess, sys, tarfile, time

HERE = Path(__file__).resolve().parent
PACKAGE_ROOT = HERE.parent
REPO = HERE.parents[3]
SCRIPTS = REPO / '.agents/skills/sub2api-production-deploy/scripts'
PREFIX = '.agents/skills/sub2api-production-deploy/scripts/'
DRIVER_FILES = (
    'active-source.py',
    'capacity-policy.py',
    'run.py',
    'prepare-closure.py',
    'hold-locks.py',
    'capture-current-source.py',
    'source-transfer.py',
    'stage-helper.py',
    'prepare-runtime.py',
    'guest-clone.py',
    'make-drill-inputs.py',
    'stage-drill.py',
    'launch-drill.py',
    'collect-drill-result.py',
    'sign-drill-result.py',
    'monitor-guest.py',
    'independent-review-offline.py',
    'independent-review-post-v3.py',
    'clock-proof.py',
)
DRIVER_REVIEW = 'followup-driver-independent-review.json'
SOURCE_TRANSFER_REVIEW = 'source-transfer-independent-review.json'
SOURCE_TRANSFER_CHECKS = frozenset(
    {
        'verified_current_slot_and_docker_instance_before_transfer',
        'fresh_capture_receipt_and_ciphertext_identity',
        'active_image_and_service_image_inventory',
        'download_exact_bytes_and_sha256',
        'export_only_observed_images_and_backup_units',
        'upload_only_run_scoped_inputs_to_private_vm_paths',
        'no_production_service_or_data_mutation',
        'exclusive_run_namespace_and_live_holder',
        'capture_recovery_target_boot_binding',
        'production_transfer_writes_prechecked_against_live_holder',
        'vm_staged_inputs_published_under_live_holder',
        'no_shell_interpolation_of_unvalidated_values',
        'current_drill_only_stage_namespace',
        'signed_offline_findings_sha256_binding',
        'disk_blocks_all_phases_and_no_vm_floor_reduction',
        'stream_logical_lengths_separate_from_admitted_filesystem_allocation',
        'production_and_vm_remaining_streams_and_physical_readbacks',
        'same_window_configuration_dedup_and_locked_production_recalculation',
        'production_entry_engine_directory_and_controller_resident_readbacks',
        'preapproved_app_growth_and_workload_peaks_bind_runtime_and_archive',
        'native_sftp_parallel_checkpoint_peak_and_sequential_racknerd_readback',
    }
)
SOURCE_CACHE, LARGE_FILES = {}, {}
OWNER_SOURCE = 'owner-source.json'
OWNER_ITEM = 'owner-item-readback.json'
OWNER_SCOPE = 'owner-scope.json'
REVIEW_ROLE = 'independent-reviewer'
IDENTIFIER = re.compile(r'[A-Za-z0-9_.@-]{3,128}')
SHA256 = re.compile(r'[a-f0-9]{64}')


def reviewer():
    identity = validate_owner_authorization(read(OWNER_SOURCE), read(OWNER_ITEM))['grant']['reviewer']
    for name in (DRIVER_REVIEW, SOURCE_TRANSFER_REVIEW):
        approval = document(name)
        need(
            approval.get('reviewer') == identity
            and approval.get('role') == REVIEW_ROLE
            and approval.get('owner_scope_reviewed') is True
            and approval.get('owner_scope_sha256') == OWNER_SCOPE_SHA256
            and isinstance(approval.get('material_sha256'), str)
            and SHA256.fullmatch(approval['material_sha256']),
            'independent_reviewer_not_authorized',
        )
    return identity


def need(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def canonical(value):
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False
    ).encode()


def checksum(raw):
    return hashlib.sha256(raw).hexdigest()


def decode_object(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            need(key not in value, 'duplicate_json_field')
            value[key] = item
        return value

    value = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: need(False, 'nonfinite_json'))
    need(isinstance(value, dict), 'json_object_required')
    return value


def validate_owner_authorization(source_raw, item_raw):
    """Bind the operator's scope to the original owner message and selected owner event."""
    need(
        checksum(source_raw) == OWNER_SOURCE_SHA256 and checksum(item_raw) == OWNER_ITEM_SHA256,
        'full_dr_owner_originals_changed',
    )
    scope_raw = small_file(PACKAGE_ROOT / OWNER_SCOPE)
    need(checksum(scope_raw) == OWNER_SCOPE_SHA256, 'full_dr_owner_scope_changed')
    grant = decode_object(scope_raw)
    source, item = map(decode_object, (source_raw, item_raw))
    entry, events = source['entry'], item['events']
    need(
        isinstance(entry, dict)
        and entry.get('role') == 'user'
        and isinstance(entry.get('text'), str)
        and entry['text'].strip()
        and isinstance(events, list)
        and events,
        'invalid_owner_originals',
    )
    if 'item' in source and 'item' in item:
        need(
            type(source['item']) is int
            and source['item'] > 0
            and type(item['item']) is int
            and source['item'] == item['item'],
            'owner_authorization_item_differs',
        )
    events_by_id = {}
    for event in events:
        need(
            isinstance(event, dict)
            and isinstance(event.get('id'), str)
            and re.fullmatch(r'[A-Za-z0-9_.:@-]{1,128}', event['id'])
            and event['id'] not in events_by_id
            and isinstance(event.get('text'), str),
            'invalid_owner_event_identity',
        )
        events_by_id[event['id']] = event
    event_id = grant.get('owner_event_id')
    need(isinstance(event_id, str) and event_id in events_by_id, 'owner_authorization_event_missing')
    event = events_by_id[event_id]
    need(
        event['text'].strip()
        and event.get('actor', 'owner') == 'owner'
        and grant.get('owner_event_text_sha256') == checksum(event['text'].encode('utf-8')),
        'owner_authorization_event_differs',
    )
    if 'owner_event' in source:
        original_event = source['owner_event']
        need(
            isinstance(original_event, dict)
            and original_event.get('id') == event_id
            and isinstance(original_event.get('actor'), dict)
            and original_event['actor'].get('kind') == 'owner'
            and isinstance(original_event.get('data'), dict)
            and original_event['data'].get('text') == event['text'],
            'owner_authorization_event_readback_differs',
        )
    target = SOURCE_MANIFEST['target_commit']
    expected = {
        'schema': 1,
        'type': 'full-dr-owner-authorization',
        'decision': 'approve',
        'scope': 'offline-full-dr-only',
        'target_commit': target,
        'profile': SOURCE_MANIFEST['profile'],
        'mode': 'downtime',
        'active_release_id': SOURCE_MANIFEST['active_release_id'],
        'session': PACKAGE_ROOT.name,
        'run': HERE.name,
        'owner_source_sha256': OWNER_SOURCE_SHA256,
        'owner_item_sha256': OWNER_ITEM_SHA256,
    }
    need(
        re.fullmatch(r'run-' + re.escape(target[:12]) + r'-r[1-9][0-9]*', HERE.name)
        and set(grant)
        == set(expected) | {'operator', 'reviewer', 'owner_event_id', 'owner_event_text_sha256'}
        and all(canonical(grant.get(key)) == canonical(value) for key, value in expected.items()),
        'owner_authorization_scope_or_run_differs',
    )
    operator, identity = grant['operator'], grant['reviewer']
    need(
        all(isinstance(name, str) and IDENTIFIER.fullmatch(name) for name in (operator, identity))
        and operator.casefold() != identity.casefold(),
        'owner_authorization_roles_not_independent',
    )
    return {
        'grant': grant,
        'owner_message': entry['text'],
        'owner_event_id': event_id,
        'owner_event_text': event['text'],
        'owner_scope_sha256': OWNER_SCOPE_SHA256,
    }


def authorization_record(intent_raw, source_raw, item_raw):
    authorization = validate_owner_authorization(source_raw, item_raw)
    grant = authorization['grant']
    intent = decode_object(intent_raw)
    active = runpy.run_path(str(HERE / 'active-source.py'))
    target, profile = grant['target_commit'], grant['profile']
    need(
        (
            intent['target_commit'],
            intent['profile'],
            intent['base_commit'],
            intent['production_current_image_id'],
        )
        == (target, profile, active['COMMIT'], active['IMAGE'])
        and active['PIN'] is not None
        and active['exact'](intent['production_identity'], active['PIN'])
        and re.fullmatch(r'full-dr-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', intent['drill_id'])
        and re.fullmatch(
            re.escape(profile + '-' + target[:12]) + r'-[0-9]+-[a-f0-9]{8}', intent['source_release_id']
        )
        and SHA256.fullmatch(intent['bundle_sha256']),
        'full_dr_authorization_intent_differs',
    )
    capacity = runpy.run_path(str(HERE / 'capacity-policy.py'))
    return (
        canonical(
            {
                'schema': 1,
                'type': 'full-dr-operator-scope',
                'owner_source_sha256': OWNER_SOURCE_SHA256,
                'owner_item_readback_sha256': OWNER_ITEM_SHA256,
                **authorization,
                'target_commit': target,
                'profile': profile,
                'deployment_mode': 'downtime',
                'production_reserve_bytes': capacity['PRODUCTION_FIXED_BYTES'],
                'offsite_reserve_bytes': capacity['OFFSITE_FIXED_BYTES'],
                'production_release_id': active['RELEASE_ID'],
                'production_commit': active['COMMIT'],
                'drill_id': intent['drill_id'],
                'capture_release_id': intent['source_release_id'],
                'intent_sha256': checksum(intent_raw),
                'target_helper_bundle_sha256': intent['bundle_sha256'],
            }
        )
        + b'\n'
    )


def authorization_matches(raw, request, read_input):
    try:
        intent_raw = read_input('drill-intent.json')
        intent = decode_object(intent_raw)
        bound = authorization_record(intent_raw, read_input(OWNER_SOURCE), read_input(OWNER_ITEM))
        active = runpy.run_path(str(HERE / 'active-source.py'))
        context = request['drill_context']
        return (
            isinstance(raw, bytes)
            and raw == bound
            and checksum(raw) == request['user_authorization_sha256']
            and (
                request['target_commit'],
                request['drill_id'],
                request['release_id'],
                request['reviewer'],
                request['recovery_helper_bundle_sha256'],
                request['intended_use'],
            )
            == (
                intent['target_commit'],
                intent['drill_id'],
                intent['source_release_id'],
                decode_object(bound)['grant']['reviewer'],
                intent['bundle_sha256'],
                'offline-full-dr-only',
            )
            and (
                context['release_id'],
                context['commit_sha'],
                context['deployment_mode'],
                context['version'],
                context['candidate_image_id'],
            )
            == (intent['source_release_id'], active['COMMIT'], 'downtime', active['VERSION'], active['IMAGE'])
            and type(context['profile']) is int
            and context['profile'] == int(active['PROFILE'])
        )
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        return False


def safe(path):
    need(
        path.name.casefold() not in ('locks-status.json', 'vm-lifecycle.json'),
        'live_state_is_not_immutable_evidence',
    )
    for item in (path, *path.parents):
        info = item.lstat()
        need(
            not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400,
            'linked_input',
        )
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'nonregular_input')
    return info


def small_file(path):
    info = safe(path)
    need(info.st_size <= 4 * 1024 * 1024, 'oversized_json')
    raw = path.read_bytes()
    need(len(raw) == info.st_size, 'changed_json_read')
    return raw


manifest_path = PACKAGE_ROOT / 'source-manifest.json'
SOURCE_MANIFEST = decode_object(small_file(manifest_path)) if os.path.lexists(manifest_path) else {}
OWNER_SOURCE_SHA256 = SOURCE_MANIFEST.get('owner_source_sha256')
OWNER_ITEM_SHA256 = SOURCE_MANIFEST.get('owner_item_sha256')
OWNER_SCOPE_SHA256 = SOURCE_MANIFEST.get('owner_scope_sha256')


def read(name):
    need(
        isinstance(name, str)
        and '\\' not in name
        and ':' not in name
        and all(part not in ('', '.', '..') for part in name.split('/')),
        'unsafe_review_input_name',
    )
    raw = small_file(HERE / name)
    if name in SOURCE_CACHE:
        need(SOURCE_CACHE[name] == raw, 'changed_review_input')
    SOURCE_CACHE[name] = raw
    return raw


def document(name):
    return decode_object(read(name))


def file_checksum(name):
    path = HERE / name
    before = safe(path)
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    after = safe(path)
    signature = lambda x: (x.st_dev, x.st_ino, x.st_size, x.st_mtime_ns, x.st_ctime_ns)
    need(signature(before) == signature(after), 'artifact_changed_during_read')
    LARGE_FILES[name] = signature(after)
    return h.hexdigest(), after.st_size


def capacity_timing(sizing, execution):
    def ns(row, name):
        value = row[name]
        need(isinstance(value, str) and re.fullmatch(r'0|[1-9][0-9]{0,18}', value), 'invalid_capacity_time')
        return int(value)

    boot = sizing['capacity_boot_sha256']
    sample = ns(sizing, 'capacity_sample_ns')
    checked = ns(sizing, 'capacity_checked_ns')
    elapsed = ns(sizing, 'capacity_frame_ns')
    age = ns(sizing, 'capacity_age_upper_ns')
    resample = ns(execution, 'capacity_sample_ns')
    capture = ns(execution, 'capacity_capture_ns')
    return (
        isinstance(boot, str)
        and re.fullmatch('[a-f0-9]{64}', boot)
        and boot == execution['capacity_boot_sha256']
        and 0 < sample <= checked <= resample <= capture
        and checked - sample + elapsed == age <= 180_000_000_000
        and capture - resample <= 180_000_000_000
    )


def git(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1')
    return subprocess.check_output(
        ['git', *args],
        cwd=REPO,
        env=env,
        timeout=30,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )


def derive_scope_batched(api, report):
    """Use the native Git batch verifier for the complete object stream."""
    return api.derive_expected_scope(REPO, report)


def image_identity(path, identity):
    """Read OCI/config descriptors without extraction or Docker execution."""
    with tarfile.open(path, 'r:') as archive:

        def member(name, maximum=4 * 1024 * 1024):
            item = archive.getmember(name)
            need(item.isfile() and item.size <= maximum, 'unsafe_image_descriptor')
            stream = archive.extractfile(item)
            need(stream is not None, 'missing_image_descriptor')
            raw = stream.read(maximum + 1)
            need(len(raw) == item.size <= maximum, 'descriptor_size_differs')
            return raw

        manifest = json.loads(member('manifest.json'))
        digest = identity.removeprefix('sha256:')
        need(re.fullmatch('[0-9a-f]{64}', digest), 'invalid_image_identity')
        root_name = 'blobs/sha256/' + digest
        root_raw = member(root_name)
        need('sha256:' + checksum(root_raw) == identity, 'image_identity_blob_differs')
        root = json.loads(root_raw)
        if 'manifests' in root:
            index = json.loads(member('index.json'))
            advertised = [x for x in index['manifests'] if x['digest'] == identity]
            need(
                len(advertised) == 1 and advertised[0]['size'] == len(root_raw),
                'image_index_identity_differs',
            )
            selected = [
                x
                for x in root['manifests']
                if x.get('platform', {}).get('os') == 'linux'
                and x.get('platform', {}).get('architecture') == 'amd64'
            ]
            need(len(selected) == 1, 'image_platform_ambiguous')
            chosen = selected[0]
            raw = member('blobs/sha256/' + chosen['digest'].split(':')[1])
            need(
                'sha256:' + checksum(raw) == chosen['digest'] and len(raw) == chosen['size'],
                'selected_manifest_differs',
            )
            child = json.loads(raw)
            config_name = 'blobs/sha256/' + child['config']['digest'].split(':')[1]
            config_raw = member(config_name)
            need(
                'sha256:' + checksum(config_raw) == child['config']['digest']
                and len(config_raw) == child['config']['size'],
                'image_config_differs',
            )
        elif 'config' in root and 'layers' in root:
            child = root
            config_name = 'blobs/sha256/' + child['config']['digest'].split(':')[1]
            config_raw = member(config_name)
            need(
                'sha256:' + checksum(config_raw) == child['config']['digest']
                and len(config_raw) == child['config']['size'],
                'image_config_differs',
            )
            index = json.loads(member('index.json'))
            advertised = [x for x in index['manifests'] if x['digest'] == identity]
            need(
                len(advertised) == 1 and advertised[0]['size'] == len(root_raw),
                'image_manifest_identity_differs',
            )
        else:
            config_name, config_raw = root_name, root_raw
        config = json.loads(config_raw)
        need(
            config.get('os') == 'linux'
            and config.get('architecture') == 'amd64'
            and any(x['Config'] == config_name for x in manifest),
            'docker_save_config_identity_differs',
        )
    return True


def write_new(name, value):
    raw = canonical(value) + b'\n'
    fd = os.open(HERE / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    need((HERE / name).read_bytes() == raw, 'approval_readback_failed')
    return checksum(raw)


def allowed_timeout(request, now):
    """Reserve 600 seconds in addition to the launch's 600-second minimum runtime."""
    need(request['created_at'] <= now, 'authorization_not_yet_valid')
    timeout = min(7200, request['expires_at'] - now - 600)
    need(timeout >= 600, 'insufficient_remaining_authorization_window')
    return timeout


def write_offline_approval(request, findings, request_sha256):
    now = int(time.time())
    allowed_timeout(request, now)
    findings_sha = write_new('review-offline-findings.json', {**findings, 'reviewed_at': now})
    approval = {
        'schema': 2,
        'type': 'sub2api-isolated-recovery-approval',
        'request_sha256': request_sha256,
        'findings_sha256': findings_sha,
        'reviewer': request['reviewer'],
        'audit_id': request['audit_id'],
        'independent': True,
        'approved_at': now,
        'user_authorization_sha256': request['user_authorization_sha256'],
    }
    allowed_timeout(request, int(time.time()))
    approval_sha = write_new('review-offline-approval.json', approval)
    return findings_sha, approval_sha


def explicit_approval(args, reviewer_id, digest, supplied_digest):
    need(
        args.approve
        and args.role == REVIEW_ROLE
        and args.reviewer == reviewer_id
        and supplied_digest == digest,
        'explicit_independent_review_binding_required',
    )


def prepare_reviews(args):
    """Present exact frozen inputs, or record the reviewer's explicit attestations."""
    runpy.run_path(str(SCRIPTS / 'release.py'), run_name='_independent_driver_review')[
        '_maintenance_imports'
    ](SCRIPTS)
    intent = document('drill-intent.json')
    driver = runpy.run_path(str(HERE / 'run.py'))
    review_material = driver['review_material'](intent)
    _, budget_binding = driver['capacity_admission'](intent)
    material = {**review_material, 'capacity_admission': budget_binding}
    material_digest = checksum(canonical(material))
    checks_digest = checksum(canonical(sorted(SOURCE_TRANSFER_CHECKS)))
    authorization = validate_owner_authorization(read(OWNER_SOURCE), read(OWNER_ITEM))
    identity = authorization['grant']['reviewer']
    storage = {}
    need(
        (args.guest_storage_approval is None) == (args.guest_storage_approval_sha256 is None),
        'guest_storage_approval_requires_paired_path_and_digest',
    )
    if args.guest_storage_approval is not None:
        raw = small_file(args.guest_storage_approval.absolute())
        need(checksum(raw) == args.guest_storage_approval_sha256, 'guest_storage_approval_digest_differs')
        storage['guest_storage_policy'] = decode_object(raw)
        need(driver['guest_storage_policy'](intent, storage) is not None, 'guest_storage_approval_invalid')
    if not args.approve:
        print(
            json.dumps(
                {
                    'status': 'awaiting_independent_review',
                    'reviewer': identity,
                    'role': REVIEW_ROLE,
                    'material_sha256': material_digest,
                    'material': material,
                    'transfer_checks_sha256': checks_digest,
                    'transfer_checks': sorted(SOURCE_TRANSFER_CHECKS),
                    'owner_scope': authorization['grant'],
                    'owner_scope_sha256': OWNER_SCOPE_SHA256,
                    'guest_storage_approval_sha256': args.guest_storage_approval_sha256,
                }
            )
        )
        return
    explicit_approval(args, identity, material_digest, args.material_sha256)
    need(
        args.driver_reviewed and args.owner_scope_reviewed and args.transfer_checks_sha256 == checks_digest,
        'explicit_driver_source_transfer_and_owner_scope_attestations_required',
    )
    need(
        canonical(driver['review_material'](intent)) == canonical(review_material)
        and driver['capacity_admission'](intent)[1] == budget_binding,
        'review_material_changed',
    )
    attestation = {
        **material,
        'independent': True,
        'reviewer': identity,
        'role': REVIEW_ROLE,
        'material_sha256': material_digest,
        'owner_scope_reviewed': True,
        'owner_scope_sha256': OWNER_SCOPE_SHA256,
        'decision': 'approve',
    }
    code = {**attestation, 'type': 'full-dr-driver-review'}
    transfer = {
        **attestation,
        **storage,
        'type': 'full-dr-source-transfer-review',
        'driver_review_sha256': checksum(canonical(code) + b'\n'),
        'source_transfer_sha256': material['reviewed_files']['source-transfer.py'],
        'checks': dict.fromkeys(sorted(SOURCE_TRANSFER_CHECKS), True),
    }
    for name, value in ((DRIVER_REVIEW, code), (SOURCE_TRANSFER_REVIEW, transfer)):
        if os.path.lexists(HERE / name):
            need(read(name) == canonical(value) + b'\n', 'independent_review_output_differs')
    for name, value in ((DRIVER_REVIEW, code), (SOURCE_TRANSFER_REVIEW, transfer)):
        if not os.path.lexists(HERE / name):
            write_new(name, value)
    print(
        json.dumps(
            {
                'status': 'explicit_independent_reviews_recorded',
                'reviewer': identity,
                'material_sha256': material_digest,
                'review_sha256': driver['reviewed_driver'](intent),
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        '--prepare-reviews', action='store_true', help='review frozen driver and source-transfer material'
    )
    parser.add_argument('--approve', action='store_true')
    parser.add_argument('--role', choices=(REVIEW_ROLE,))
    parser.add_argument('--reviewer')
    parser.add_argument('--request-sha256')
    parser.add_argument('--material-sha256')
    parser.add_argument('--driver-reviewed', action='store_true')
    parser.add_argument('--owner-scope-reviewed', action='store_true')
    parser.add_argument('--transfer-checks-sha256')
    parser.add_argument('--guest-storage-approval', type=Path)
    parser.add_argument('--guest-storage-approval-sha256')
    args = parser.parse_args()
    need(
        sys.flags.isolated == sys.flags.no_site == sys.flags.utf8_mode == sys.flags.dont_write_bytecode == 1
        and not sys.flags.optimize,
        'fixed_isolated_interpreter_required',
    )
    if args.prepare_reviews:
        need(args.request_sha256 is None, 'offline_request_digest_is_not_a_driver_review_digest')
        return prepare_reviews(args)
    need(
        args.material_sha256 is None
        and not args.driver_reviewed
        and not args.owner_scope_reviewed
        and args.transfer_checks_sha256 is None
        and args.guest_storage_approval is None
        and args.guest_storage_approval_sha256 is None,
        'driver_review_flags_require_prepare_reviews',
    )
    required = [
        'offline-request.json',
        'guest-manifest.json',
        'drill-config.json',
        'guest-stage-receipt.json',
        'source/vm-upload-receipt.json',
    ]
    missing = [name for name in required if not (HERE / name).is_file()]
    if missing:
        print(
            json.dumps({'status': 'waiting_for_actual_inputs', 'missing': missing, 'approval_issued': False})
        )
        return
    REVIEWER = reviewer()
    runpy.run_path(str(SCRIPTS / 'release.py'), run_name='_independent_current_offline_review')[
        '_maintenance_imports'
    ](SCRIPTS)
    from release import recovery_evidence as evidence
    from release.full_recovery_drill_authorization import validate
    from release.full_recovery_guest import validate_manifest
    from release.full_recovery_drill import cfg
    from release.profiles import get_profile
    from release.recovery_bundle import verify_recovery_bundle, recovery_bundle_sha256
    from release.process import process_identity

    request, guest, config = (document(name) for name in required[:3])
    validate(request, now=int(time.time()))
    validate_manifest(guest)
    cfg(config)
    intent, wrapper, closure = (
        document(name) for name in ('drill-intent.json', 'recovery-review-scope.json', 'closure-receipt.json')
    )
    report, scope = document('classification.json'), wrapper['scope']
    code_review = document(DRIVER_REVIEW)
    source_transfer_review = document(SOURCE_TRANSFER_REVIEW)
    checks = {}

    def check(name, ok):
        checks[name] = bool(ok)
        need(ok, 'review_failed:' + name)

    target, base = scope['target_commit'], scope['base_commit']
    check(
        'current_exact_target',
        target
        == request['target_commit']
        == intent['target_commit']
        == code_review['target_commit']
        == document('phase-sources.json')['target_commit']
        == git('rev-parse', 'HEAD').decode().strip(),
    )
    check('clean_worktree', not git('status', '--porcelain').strip())
    check(
        'native_scope_rederived',
        derive_scope_batched(evidence, report) == scope and wrapper['report'] == report,
    )
    scope_file_sha256 = checksum(read('recovery-review-scope.json'))
    scope_sha256 = checksum(canonical(scope))
    check(
        'frozen_scope_and_closure',
        scope_file_sha256
        == intent['scope_file_sha256']
        == closure['scope_file_sha256']
        == code_review['scope_file_sha256']
        == source_transfer_review['scope_file_sha256']
        and scope_sha256
        == intent['scope_sha256']
        == closure['scope_sha256']
        == code_review['scope_sha256']
        == source_transfer_review['scope_sha256']
        and checksum(read('closure-receipt.json')) == intent['closure_receipt_sha256'],
    )
    check(
        'current_driver_review_identity',
        code_review['schema'] == 1
        and code_review['type'] == 'full-dr-driver-review'
        and code_review['independent'] is True
        and code_review['reviewer'] == REVIEWER
        and code_review['base_commit'] == base
        and code_review['target_commit'] == target
        and code_review['profile'] == intent['profile']
        and code_review['deployment_mode'] == 'downtime'
        and code_review['helper_bundle_sha256']
        == intent['bundle_sha256']
        == scope['recovery_helper_bundle_sha256']
        and code_review['authorization_sha256'] == request['user_authorization_sha256']
        and code_review['scope_inventory_count'] == len(scope['inventory'])
        and code_review['classification_file_sha256'] == checksum(read('classification.json'))
        and code_review['classification_sha256'] == closure['classification_sha256']
        and code_review['decision'] == 'approve',
    )
    check('reviewed_driver_file_set', set(code_review['reviewed_files']) == set(DRIVER_FILES))
    check(
        'reviewed_driver_bytes',
        all(checksum(read(name)) == value for name, value in code_review['reviewed_files'].items()),
    )
    check(
        'source_transfer_review_identity',
        source_transfer_review['schema'] == 1
        and source_transfer_review['type'] == 'full-dr-source-transfer-review'
        and source_transfer_review['independent'] is True
        and source_transfer_review['reviewer'] == REVIEWER
        and source_transfer_review['target_commit'] == target
        and source_transfer_review['base_commit'] == base
        and source_transfer_review['helper_bundle_sha256'] == intent['bundle_sha256']
        and source_transfer_review['authorization_sha256'] == request['user_authorization_sha256']
        and source_transfer_review['driver_review_sha256'] == checksum(read(DRIVER_REVIEW))
        and source_transfer_review['source_transfer_sha256']
        == code_review['reviewed_files']['source-transfer.py']
        and source_transfer_review['reviewed_files'] == code_review['reviewed_files']
        and source_transfer_review['decision'] == 'approve',
    )
    check(
        'source_transfer_review_checks',
        set(source_transfer_review['checks']) == SOURCE_TRANSFER_CHECKS
        and all(value is True for value in source_transfer_review['checks'].values()),
    )
    check(
        'independent_identity',
        request['reviewer'] == REVIEWER
        and re.fullmatch('audit-[0-9a-f]{32}', request['audit_id']) is not None,
    )
    authorization_raw = read('user-authorization.txt')
    check(
        'actual_user_authorization_record',
        authorization_matches(authorization_raw, request, read)
        and code_review['authorization_sha256'] == request['user_authorization_sha256']
        and source_transfer_review['authorization_sha256'] == request['user_authorization_sha256'],
    )
    check(
        'source_transfer_reviewed_bytes',
        source_transfer_review['source_transfer_sha256'] == checksum(read('source-transfer.py'))
        and source_transfer_review['scope_file_sha256'] == intent['scope_file_sha256']
        and source_transfer_review['authorization_sha256'] == request['user_authorization_sha256'],
    )
    bundle = document('helper/recovery-helper-bundle.json')
    verify_recovery_bundle(HERE / 'helper', bundle)
    check(
        'exact_target_helper_closure',
        bundle['commit_sha'] == target
        and recovery_bundle_sha256(bundle)
        == request['recovery_helper_bundle_sha256']
        == intent['bundle_sha256']
        == scope['recovery_helper_bundle_sha256'],
    )
    for field, relative in {
        'collector_sha256': 'release/full_recovery_drill.py',
        'verifier_sha256': 'release/full_recovery_drill_authorization.py',
        'bundle_verifier_sha256': 'release/recovery_bundle.py',
        'isolation_guard_sha256': 'maintenance/release/recovery-isolation.sh',
    }.items():
        raw = git('show', target + ':' + PREFIX + relative)
        check(
            field,
            checksum(raw) == request[field] == bundle['files'][PREFIX + relative]
            and raw == (SCRIPTS / relative).read_bytes(),
        )
    trust = PREFIX + 'release/trust/vm-gate-ed25519.pub'
    check(
        'unchanged_existing_trust',
        git('show', target + ':' + trust) == git('show', base + ':' + trust)
        and checksum(git('show', base + ':' + trust)) == request['trusted_public_key_sha256'],
    )
    snapshot, capture, copied_capture = (
        document(name)
        for name in ('source/source-snapshot.json', 'capture-receipt.json', 'source/capture-receipt.json')
    )
    session, completed, key = (
        document(name) for name in ('session.json', 'capture-completed.json', 'key-public.json')
    )
    upload, metadata = document('source/vm-upload-receipt.json'), document('source/source-metadata.json')
    execution, exported, downloaded = (
        document(name)
        for name in ('capture-execution.json', 'source/export-receipt.json', 'source/download-receipt.json')
    )
    context = request['drill_context']
    image = snapshot['current_image_id']
    release = intent['source_release_id']
    drill = intent['drill_id']
    active_source = runpy.run_path(str(HERE / 'active-source.py'))
    check(
        'actual_active_slot_and_docker',
        active_source['validate_evidence'](document, guest, request)
        and all(
            active_source['exact'](row['production_identity'], active_source['PIN'])
            for row in (code_review, source_transfer_review)
        ),
    )
    check(
        'source_snapshot_identity',
        read('source/source-snapshot.json') == read('source-snapshot.json')
        and snapshot['production_current_commit_sha']
        == base
        == request['drill_context']['commit_sha']
        == intent['base_commit'],
    )
    from release.production_snapshot import snapshot_sha256

    driver = runpy.run_path(str(HERE / 'run.py'))
    episode = driver['episode']()
    observation = read(driver['SNAPSHOT_FILE'])
    driver['reviewed_driver'](intent)
    if driver['guest_storage_policy'](intent, source_transfer_review):
        read(driver['GUEST_STORAGE_TEST_REPORT'])
    check(
        'pinned_production_snapshot',
        snapshot_sha256(snapshot)
        == episode['production_snapshot_sha256']
        == intent['production_snapshot_sha256']
        == code_review['production_snapshot_sha256']
        == source_transfer_review['production_snapshot_sha256'],
    )
    check(
        'pinned_episode_document',
        checksum(read(driver['EPISODE_FILE'])) == code_review['episode_pins_sha256'],
    )
    check(
        'native_frozen_classification',
        driver['validate_scope'](read('recovery-review-scope.json'), observation, episode) == wrapper,
    )
    check(
        'actual_source_image',
        image
        == intent['production_current_image_id']
        == wrapper['production_current_image_id']
        == request['pre_image_id']
        == context['candidate_image_id']
        == capture['captured_image_id']
        == capture['pre_switch_image_id'],
    )
    check(
        'fresh_capture_domain',
        capture == copied_capture
        and capture['capture_purpose'] == 'pre_gate'
        and capture['cross_store_writes_frozen'] is False
        and capture['kind'] == 'encrypted-production-baseline-capture',
    )
    captured_at = int(
        datetime.datetime.strptime(capture['captured_at'], '%Y%m%dT%H%M%SZ')
        .replace(tzinfo=datetime.timezone.utc)
        .timestamp()
    )
    check(
        'capture_freshness_and_success',
        intent['created_at']
        <= session['created_at']
        <= captured_at
        <= exported['completed_at']
        <= upload['completed_at']
        and execution['capture_exit'] == '0'
        and execution['capture_status'] == 'verified'
        and completed['production_switch_performed'] is False,
    )
    check(
        'new_capture_session',
        all(value['drill_id'] == drill for value in (request, session, completed))
        and all(value['release_id'] == release for value in (request, session, completed, capture))
        and session['target_commit'] == target
        and session['base_commit'] == base,
    )
    check(
        'capture_session_frozen_inputs',
        session['bundle_sha256'] == intent['bundle_sha256']
        and session['pre_image_id'] == image
        and session['key_public'] == key
        and file_checksum('helper.tar')[0] == session['helper_archive_sha256'],
    )
    check(
        'source_ciphertext_binding',
        capture['artifact_sha256']
        == request['artifact_sha256']
        == context['archive_sha256']
        == completed['artifact_sha256']
        and capture['artifact_bytes'] == request['artifact_bytes'] == completed['artifact_bytes']
        and context['source_snapshot_sha256']
        == checksum(read('source/source-snapshot.json'))
        == completed['source_snapshot_sha256'],
    )
    check(
        'approved_encryption_identity',
        request['approved_identity_sha256'] == key['identity_sha256']
        and request['approved_recipient_sha256'] == key['recipient_sha256']
        and key['permissions_verified'] is True
        and key['encryption_decryption_selftest'] is True,
    )
    hashes = {name: checksum(read(name)) for name in required[:3]}
    check(
        'manifest_request_config',
        guest['drill_id'] == config['drill_id'] == drill
        and guest['release_id'] == config['release_id'] == release
        and guest['pre_image_id'] == config['pre_image_id'] == image
        and request['guest_manifest_sha256']
        == config['guest_manifest_sha256']
        == hashes['guest-manifest.json']
        and config['recovery_helper_bundle_sha256'] == intent['bundle_sha256']
        and config['artifact_sha256'] == request['artifact_sha256']
        and 'postrelease_candidate' not in config,
    )
    check(
        'fixed_private_guest_paths',
        all(
            v.startswith('/opt/sub2api-full-recovery-input/') and '..' not in v.split('/')
            for k, v in config.items()
            if k.endswith('_path')
        ),
    )
    match = re.fullmatch(r'([0-9]{3})-([0-9a-f]{12})-[0-9]+-[0-9a-f]{8}', guest['active_app']['release_id'])
    need(match is not None, 'invalid_actual_active_release')
    source_profile = get_profile(match.group(1))
    check(
        'actual_source_profile',
        match.group(2) == base[:12]
        and context['profile'] == int(source_profile['name'])
        and context['version'] == source_profile['version']
        and guest['active_app'] == upload['active_app'] == metadata['active_app'],
    )
    locks = runpy.run_path(str(HERE / 'hold-locks.py'))
    policy = locks['CAPACITY']
    expected_names = policy['UPLOAD_NAMES']
    check('complete_source_transfer_set', tuple(x['name'] for x in upload['files']) == expected_names)
    local_artifacts = []
    by_name = {}
    for item in upload['files']:
        name = item['name']
        need(name in expected_names, 'unexpected_transferred_name')
        actual, size = file_checksum('source/' + name)
        check('actual_source_' + name, actual == item['sha256'] and size == item['bytes'])
        by_name[name] = item
        local_artifacts.append({'name': name, 'sha256': actual, 'bytes': size})
    check(
        'actual_ciphertext_bytes',
        by_name['artifact.tar.age']['sha256'] == request['artifact_sha256']
        and by_name['artifact.tar.age']['bytes'] == request['artifact_bytes'],
    )
    check(
        'source_download_receipt',
        downloaded['artifact_sha256'] == request['artifact_sha256']
        and downloaded['artifact_bytes'] == request['artifact_bytes']
        and downloaded['capture_receipt_sha256'] == checksum(read('source/capture-receipt.json')),
    )
    for item in guest['images']:
        saved = by_name[item['role'] + '.tar']
        check(
            'image_archive_' + item['role'],
            item['sha256'] == saved['sha256'] and item['bytes'] == saved['bytes'],
        )
        check(
            'image_identity_' + item['role'],
            image_identity(HERE / 'source' / saved['name'], item['image_id']),
        )
    check(
        'captured_application_image',
        next(x['image_id'] for x in guest['images'] if x['role'] == 'app') == image,
    )
    for item in guest['backup_units']:
        saved = by_name[item['name']]
        check(
            'backup_unit_' + item['name'],
            item['sha256'] == saved['sha256'] and item['bytes'] == saved['bytes'],
        )
    staged, runtime = document('guest-stage-receipt.json'), document('guest-runtime-result.json')
    check(
        'actual_stage_receipt',
        staged['status'] == 'staged'
        and staged['drill_id'] == drill
        and staged['guest_started'] is False
        and all(staged[k] is True for k in ('source_verified', 'helper_verified', 'identity_verified'))
        and staged['input_sha256'] == hashes
        and staged['manifest_sha256'] == hashes['guest-manifest.json']
        and staged['bundle_sha256'] == intent['bundle_sha256'],
    )
    check(
        'fresh_unstarted_runtime',
        runtime['status'] == 'runtime_prepared_never_started'
        and runtime['drill_id'] == drill
        and runtime['target_commit'] == target
        and runtime['guest_started'] is False
        and runtime['source_unchanged'] is True
        and runtime['only_clone_delta'] == ['etc/machine-id'],
    )
    held, proof = locks['local_holder'](intent)
    check('phase_ready', locks['DRIVER']['phase_state'](intent) == ('launch', None))
    stage = locks['helper_stage'](document('helper-stage.json'), intent, proof)
    check(
        'exact_staging',
        staged['helper_stage'] == stage
        and staged['vm_boot_id'] == upload['vm_boot_id'] == proof['boot_id']
        and runtime['run_binding_sha256'] == checksum(locks['helper_binding'](intent, proof, stage).encode())
        and runtime['ip_guest_resolved'] is True
        and runtime['runtime_files_verified'] == 19
        and document('helper-stage-intent.json') == document('helper-stage.json')
        and document('source/vm-stage-intent.json') == document('source/vm-stage.json'),
    )
    check(
        'capture_intent_before_exact_stage',
        locks['capture_sha'](intent, proof) == request['artifact_sha256']
        and document('capture-stage.json')['capture_intent_sha256'] == checksum(read('capture-intent.json'))
        and completed['capture_stage_sha256'] == checksum(read('capture-stage.json')),
    )
    sizing = document('capture-capacity-preflight.json')
    check('capacity_same_boot_and_age', capacity_timing(sizing, execution))
    approved, binding = driver['capacity_admission'](intent)
    admission = approved['growth_admission']
    admission_sha = binding['capacity_source_sha256']
    check(
        'production_capacity_rechecked_with_backup_lock',
        policy['production_locked_capture_matches'](capture.get('capacity_recheck'), execution, admission),
    )
    layout_name = driver['ARCHIVE_LAYOUT']
    layout = driver['validate_archive_layout'](document(layout_name), driver['ACTIVE']['PIN'], target)
    meter = document('archive-capacity-meter.json')
    meter_intent = document('capture-meter-intent.json')
    meter_sha = checksum(read('archive-capacity-meter.json'))
    layout_sha = checksum(read(layout_name))
    check(
        'production_plaintext_meter_binds_capture_receipt',
        policy['archive_meter_matches'](meter, layout, capture, intent, execution, layout_sha, admission)
        and meter_sha == completed['archive_capacity_meter_sha256']
        and meter_intent['layout_sha256'] == layout_sha
        and meter_intent['capacity_admission_sha256'] == admission_sha
        and meter_intent['drill_id'] == drill
        and meter_intent['run_binding'] == proof['run_binding']
        and driver['archive_meter_linux_matches'](document(driver['ARCHIVE_METER_LINUX']), target),
    )
    export_intent = document('source/export-intent.json')
    measured_exports = document(driver['EXPORT_LENGTHS'])
    plan = policy['production_export_plan'](measured_exports, int(execution['production_block_bytes']))
    lengths = [row['logical_bytes'] for row in plan]
    check(
        'production_export_bounded_streams',
        export_intent['capture_sha256'] == capture['artifact_sha256']
        and export_intent['drill_id'] == drill
        and export_intent['vm_boot_id'] == proof['boot_id']
        and export_intent['measurement_sha256'] == checksum(read(driver['EXPORT_LENGTHS']))
        and lengths == [row['bytes'] for row in exported['records']]
        and export_intent['streams'] == plan == source_transfer_review['stream_allocation']['streams']
        and export_intent['initial_write_peak_bytes']
        == source_transfer_review['stream_allocation']['initial_write_peak_bytes']
        and policy['production_export_matches'](exported, execution, export_intent),
    )
    local_exports = document('source/export-download-allocation.json')
    local_checks = downloaded['local_download_capacity'] + local_exports['checks']
    expected_sizes = [
        [request['artifact_bytes'], len(read('source/capture-receipt.json'))],
        [len(read('source/capture-receipt.json'))],
    ] + [lengths[index:] for index in range(len(lengths))]
    local_names = ['artifact.tar.age', 'capture-receipt.remote.json', *policy['EXPORT_NAMES']]

    def download_matches(row, sizes):
        block = row['allocation_unit']
        kwargs = {'host': 'racknerd', 'direction': 'download'}
        before, inodes = policy['sftp_pending_peak'](sizes, block, **kwargs)
        after, remaining = policy['sftp_pending_peak'](sizes[1:], block, **kwargs)
        return (
            row['download_host'] == 'racknerd'
            and row['transfer_peak_inodes'] == inodes
            and row['required_bytes'] == row['reserve_bytes'] + before
            and row['available_bytes'] >= row['required_bytes']
            and row['after_free_bytes'] >= row['reserve_bytes'] + after
            and (row['free_inodes'] is None or row['free_inodes'] >= inodes + 1)
            and (row['after_free_inodes'] is None or row['after_free_inodes'] >= remaining + 1)
        )

    check(
        'local_download_real_disk_admission',
        local_exports['drill_id'] == drill
        and local_exports['files'] == list(policy['EXPORT_NAMES'])
        and len(local_checks) == len(expected_sizes)
        and all(
            row['sizes'] == sizes
            and row['reserve_bytes'] == policy['PRODUCTION_FIXED_BYTES']
            and download_matches(row, sizes)
            and policy['physical_allocation_matches'](
                row['allocated_bytes'], sizes[0], row['allocation_unit'], resident=row['resident_files']
            )
            and (row['device'], row['directory_inode'], row['allocation_unit'])
            == (
                local_checks[0]['device'],
                local_checks[0]['directory_inode'],
                local_checks[0]['allocation_unit'],
            )
            for row, sizes in zip(local_checks, expected_sizes)
        ),
    )
    check(
        'actual_local_download_allocations',
        all(
            policy['local_file_allocation'](HERE / 'source' / name, row['sizes'][0], row['device'])
            == row['allocated_bytes']
            for name, row in zip(local_names, local_checks, strict=True)
        ),
    )
    controller = policy['local_storage'](HERE / 'source')
    check(
        'actual_controller_filesystem_and_resident_policy',
        all(
            all(
                row[key] == controller[key]
                for key in ('device', 'directory_inode', 'allocation_unit', 'resident_files')
            )
            and (
                (row['free_inodes'] is None and row['after_free_inodes'] is None)
                if controller['free_inodes'] is None
                else (type(row['free_inodes']) is int and type(row['after_free_inodes']) is int)
            )
            for row in local_checks
        ),
    )
    check(
        'fresh_sizing',
        all(
            row['capacity_ready'] == 'true'
            and int(row['pg_dump_bytes']) > 0
            and int(row['storage_filesystems']) == 1
            and int(row['production_block_bytes']) > 0
            and policy['production_peaks_match'](row, measured_exports, layout, layout_sha)
            for row in (sizing, execution)
        ),
    )
    check(
        'locked_workloads_within_fixed_approved_budget',
        all(
            row['capacity_admission_sha256'] == admission_sha
            and policy['workload_within_admission'](row, admission)
            for row in (sizing, execution)
        ),
    )
    check(
        'independent_offsite_capacity',
        sizing['backup_ready'] == 'true'
        and sizing['relay_external_health'] == 'pass'
        and int(sizing['backup_free_bytes'])
        >= sizing['offsite_fixed_bytes']
        == policy['OFFSITE_FIXED_BYTES'],
    )
    storage_policy = driver['guest_storage_policy'](intent, source_transfer_review)
    if storage_policy:
        read(driver['GUEST_STORAGE_TEST_REPORT'])
        read(driver['GUEST_STORAGE_TEST_OUTPUT'])
        read(driver['GUEST_STORAGE_ASSET_PROOF'])
    vm_ceiling = (
        approved['vm_compact_requires_independent_approval']
        if storage_policy
        else approved['vm_conservative']
    )
    source_after = policy['receiving_source'](
        execution, request['artifact_bytes'], exported, meter, policy['read_transfer_metadata_lengths'](HERE)
    )
    upload_sizes = [x['bytes'] for x in upload['files']]
    check('source_transfer_sizes_in_upload_order', source_after['source_stream_lengths'] == upload_sizes)
    for phase in ('before_capture', 'before_upload', 'before_runtime', 'before_stage'):
        cap = document('capacity-' + phase + '.json')
        source = sizing if phase == 'before_capture' else source_after
        uploaded = 0 if phase == 'before_capture' else sum(upload_sizes)
        breakdown = locks['capacity_components'](source, phase, uploaded, cap['vm_metrics'])
        check(
            'budget_' + phase,
            cap['ready'] is True
            and cap['phase'] == phase
            and cap['vm_boot_id'] == proof['boot_id']
            and cap['capacity_admission_sha256'] == admission_sha
            and cap['intent_sha256'] == checksum(read('drill-intent.json'))
            and cap['budget_sha256'] == checksum(canonical(source))
            and cap['archive_layout_sha256'] == layout_sha
            and cap['archive_meter_sha256'] == (None if phase == 'before_capture' else meter_sha)
            and cap['vm_metrics']['guest_storage_policy'] == storage_policy
            and cap['vm_breakdown'] == breakdown
            and cap['vm_free_bytes'] == cap['vm_metrics']['vm_free_bytes']
            and cap['vm_free_bytes'] >= cap['vm_required_bytes'] == breakdown['vm_required_bytes']
            and cap['vm_metrics']['vm_free_inodes'] >= breakdown['vm_required_inodes']
            and breakdown['vm_required_bytes'] <= vm_ceiling['vm_required_bytes']
            and breakdown['vm_required_inodes'] <= vm_ceiling['vm_required_inodes']
            and cap['local_free_bytes'] >= cap['local_required_bytes'] > 0
            and cap['local_required_bytes'] <= approved['local_required_bytes'],
        )
    clone_capacity = document('capacity-before_runtime.json')
    check(
        'vm_upload_each_physical_allocation',
        all(
            policy['vm_copy_matches'](
                item['allocation'],
                policy['vm_copy_policy'](document('capacity-before_upload.json')),
                upload_sizes[index:],
            )
            for index, item in enumerate(upload['files'])
        ),
    )
    stage_names = [
        'artifact.tar.age',
        'source-snapshot.json',
        *[Path(x['path']).name for x in guest['images']],
        *[x['name'] for x in guest['backup_units']],
    ]
    stage_sizes = [by_name[name]['bytes'] for name in stage_names]
    stage_policy = policy['vm_copy_policy'](document('capacity-before_stage.json'))
    stage_rows = staged['stream_allocations']
    check(
        'guest_input_copies_physical_allocations',
        len(stage_rows) == len(stage_names)
        and all(
            policy['guest_input_copy_matches'](
                row,
                policy['vm_copy_step'](stage_policy, stage_sizes[index:]),
                name,
                by_name[name]['sha256'],
                stage_sizes[index],
            )
            for index, (name, row) in enumerate(zip(stage_names, stage_rows, strict=True))
        ),
    )
    check(
        'actual_guest_capacity_config',
        config.get('guest_restore_capacity')
        == policy['guest_restore_capacity'](clone_capacity)
        == policy['guest_restore_capacity'](document('capacity-before_stage.json')),
    )
    clone = runtime['clone_storage']
    check(
        'clone_physical_and_sampled_free',
        clone['device'] == clone_capacity['vm_metrics']['vm_device']
        and clone['block'] == clone_capacity['vm_metrics']['vm_block_bytes']
        and clone['minimum_before'] == clone_capacity['vm_required_bytes']
        and clone['maximum'] == clone_capacity['vm_breakdown']['pending_clone_bytes']
        and clone['minimum_after'] == clone['minimum_before'] - clone['maximum']
        and clone['before_free_bytes'] >= clone['minimum_before']
        and clone['after_free_bytes'] == runtime['free_bytes']
        and min(clone['before_free_bytes'], clone['after_free_bytes'])
        >= clone['lowest_sampled_free_bytes']
        >= clone['minimum_after']
        and 0 < clone['clone_allocated_bytes'] <= clone['maximum'],
    )
    check(
        'fresh_pg_workload_metrology',
        all(
            int(row['production_max_wal_size_bytes']) > 0 and int(row['production_max_index_bytes']) > 0
            for row in (sizing, execution)
        ),
    )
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
        'not_previously_launched',
        not any(
            (HERE / name).exists()
            for name in (
                'drill-launch-intent.json',
                'drill-launch-receipt.json',
                'run-result.json',
                'measurements.json',
                'full-recovery-evidence.json',
            )
        ),
    )
    check('authorization_not_expired', allowed_timeout(request, int(time.time())) > 0)
    for name, raw in list(SOURCE_CACHE.items()):
        need(read(name) == raw, 'review_input_changed_before_approval')
    for name, signature in LARGE_FILES.items():
        info = safe(HERE / name)
        need(
            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) == signature,
            'artifact_changed_before_approval',
        )
    findings = {
        'schema': 1,
        'type': 'independent-offline-drill-findings',
        'independent': True,
        'reviewer': REVIEWER,
        'audit_id': request['audit_id'],
        'target_commit': target,
        'base_commit': base,
        'drill_id': drill,
        'release_id': release,
        'request_sha256': hashes['offline-request.json'],
        'guest_manifest_sha256': hashes['guest-manifest.json'],
        'drill_config_sha256': hashes['drill-config.json'],
        'user_authorization_sha256': request['user_authorization_sha256'],
        'checks': checks,
        'input_sha256': {name: checksum(raw) for name, raw in SOURCE_CACHE.items()},
        'local_artifacts': local_artifacts,
        'scope_sha256': checksum(canonical(scope)),
        'helper_bundle_sha256': intent['bundle_sha256'],
        'review_script_sha256': checksum(Path(__file__).read_bytes()),
        'decision': (
            'Approve only the exact planned offline-full-dr-only authorization; '
            'no completed Full DR or production Gate is asserted.'
        ),
        'limits': [
            'Remote file ownership, upload, seed and staging facts are producer observations '
            'reviewed under the approved drivers; this reviewer did not connect to the VM.',
            'The actual run must independently enforce existing trust, isolation, encrypted restore, '
            'checkpoint interruption/resume, Docker image identity, cleanup and unchanged foreign resources.',
            'PostgreSQL and Redis capture consistency points are separate; cross-store atomicity is not claimed.',
        ],
        'full_dr_pass': False,
        'production_deployment_approved_by_this_record': False,
    }
    findings['authorization_record_kind'] = (
        'Operator summary for this Full DR and its necessary preparation only. '
        'Production deployment requires a separate dispatch.'
    )
    findings['role'] = REVIEW_ROLE
    if not args.approve:
        print(
            json.dumps(
                {
                    'status': 'actual_inputs_reviewed_no_approval_issued',
                    'checks': len(checks),
                    'request_sha256': hashes['offline-request.json'],
                }
            )
        )
        return
    explicit_approval(args, REVIEWER, hashes['offline-request.json'], args.request_sha256)
    need(locks['local_holder'](intent)[1] == proof, 'execution_holder_changed')
    need(
        not any(
            (HERE / name).exists()
            for name in ('review-offline-findings.json', 'review-offline-approval.json')
        ),
        'approval_output_exists_inspect_first',
    )
    findings_sha, approval_sha = write_offline_approval(request, findings, hashes['offline-request.json'])
    print(
        json.dumps(
            {
                'status': 'offline_execution_approved_only',
                'checks': len(checks),
                'drill_id': drill,
                'target_commit': target,
                'request_sha256': hashes['offline-request.json'],
                'findings_sha256': findings_sha,
                'approval_sha256': approval_sha,
                'full_dr_pass': False,
            },
            sort_keys=True,
        )
    )


if __name__ == '__main__':
    main()

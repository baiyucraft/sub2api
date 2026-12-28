"""Prepare, or explicitly execute, measured-result authorization for this drill."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release.atomic import canonical_json, read_replaceable_bytes
from release.recovery_evidence import derive_expected_scope, load_signed_evidence, verify_full_recovery_evidence
LOCKS = runpy.run_path(str(HERE / 'hold-locks.py'))


def raw(name):
    return read_replaceable_bytes(HERE / name, max_bytes=4 * 1024 * 1024)


def read(name):
    return json.loads(raw(name))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_new(name, value):
    with (HERE / name).open('xb') as stream:
        stream.write(canonical_json(value) + b'\n')
        stream.flush()
        os.fsync(stream.fileno())


def build(stage, intent, scope, input_hashes, proof):
    helper = stage + '/helper'
    context, gitdir = stage + '/review-context', stage + '/review.git'
    issued = '/var/lib/sub2api-full-recovery-drills/' + intent['drill_id']
    q = shlex.quote
    live = LOCKS['remote_holder_shell'](proof) + LOCKS['helper_stage_check'](intent, proof, stage)
    python = LOCKS['REMOTE_PYTHON']
    authorize = LOCKS['remote_helper_command'](helper, module='release.full_recovery_authorization')
    script = f'''set -Eeuo pipefail
set -o noclobber
umask 077
unset PYTHONOPTIMIZE
{live}
export GIT_DIR={q(gitdir)}
export SUB2API_APP_ROOT={q(context)}
cd {q(helper + '/sources')}
test -s {q(issued + '/measurements.json')}
test ! -e {q(issued + '/rootfs')}
test ! -L {q(issued + '/rootfs')}
for path in {q(issued + '/sign-request.json')} {q(issued + '/full-recovery-evidence.json')} {q(issued + '/request.raw.log')} {q(issued + '/sign.raw.log')}; do test ! -e "$path"; test ! -L "$path"; done
{python} {q(helper + '/recovery_bundle.py')} --verify {q(helper)} --expected {q(intent['bundle_sha256'])} >/dev/null
{python} - <<'CHECK_SIGN_INPUTS'
{LOCKS['remote_helper_imports'](helper)}
import hashlib,json,stat
from pathlib import Path
from release.paths import WORKSPACE
from release.recovery_evidence import derive_expected_scope
p = Path({stage!r})
context, gitdir = Path({context!r}), Path({gitdir!r})
pointer = context / '.git'
info = pointer.lstat()
assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and pointer.resolve() == pointer
assert info.st_uid == info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o400
assert pointer.read_text() == 'gitdir: ' + str(gitdir) + '\\n'
assert gitdir.is_dir() and gitdir.resolve() == gitdir and WORKSPACE.resolve() == context
def checked(path, expected):
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path
    assert info.st_uid == info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o400
    data = path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == expected
    return json.loads(data)
classification = checked(p / 'classification.json', {input_hashes['classification.json']!r})
scope_document = checked(p / 'recovery-review-scope.json', {intent['scope_file_sha256']!r})
receipt = checked(Path({(issued + '/measurements.json')!r}), {input_hashes.get('measurements.json')!r})
approval = checked(p / 'review-post-approval.json', {input_hashes.get('review-post-approval.json')!r})
findings = checked(p / 'review-post-v3-findings.json', {input_hashes.get('review-post-v3-findings.json')!r})
assert derive_expected_scope(WORKSPACE, classification) == scope_document['scope'] == {scope!r}
assert classification['target_commit'] == {intent['target_commit']!r}
assert receipt['drill_id'] == approval['drill_id'] == {intent['drill_id']!r}
assert receipt['recovery_helper_bundle_sha256'] == {intent['bundle_sha256']!r}
assert approval['independent'] is findings['independent'] is findings['formal_measurements_approved'] is True
assert approval['findings_sha256'] == {input_hashes.get('review-post-v3-findings.json')!r}
assert approval['receipt_sha256'] == {input_hashes.get('measurements.json')!r}
assert approval['reviewer'] == findings['reviewer'] and approval['audit_id'] == findings['audit_id']
assert findings['drill_id'] == receipt['drill_id'] and findings['target_commit'] == classification['target_commit']
CHECK_SIGN_INPUTS
{live}
{authorize} request --classification {q(stage + '/classification.json')} --receipt {q(issued + '/measurements.json')} --approval {q(stage + '/review-post-approval.json')} --output {q(issued + '/sign-request.json')} >{q(issued + '/request.raw.log')} 2>&1
{live}
{authorize} sign --classification {q(stage + '/classification.json')} --receipt {q(issued + '/measurements.json')} --approval {q(stage + '/review-post-approval.json')} --request {q(issued + '/sign-request.json')} --output {q(issued + '/full-recovery-evidence.json')} >{q(issued + '/sign.raw.log')} 2>&1
printf 'full_recovery_signed=true\\n'
'''
    return script, issued


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.utf8_mode
            and sys.flags.dont_write_bytecode and not sys.flags.optimize):
        raise RuntimeError('fixed_interpreter_required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true', help='requires the real collector receipt and independent final approval')
    parser.add_argument('--approved-inputs-sha256')
    args = parser.parse_args()
    if not (sys.flags.isolated == sys.flags.no_site == sys.flags.utf8_mode == sys.flags.dont_write_bytecode == 1 and not sys.flags.optimize):
        raise RuntimeError('fixed_isolated_interpreter_required')
    intent, report, review = read('drill-intent.json'), read('classification.json'), read('recovery-review-scope.json')
    assert re.fullmatch(r'full-dr-[0-9a-f-]{36}', intent['drill_id'])
    assert re.fullmatch(r'[0-9]{3}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}', intent['source_release_id'])
    assert sha(raw('recovery-review-scope.json')) == intent['scope_file_sha256']
    assert report == review['report']
    scope = review['scope']
    assert report['target_commit'] == scope['target_commit'] == intent['target_commit']
    assert report['base_commit'] == scope['base_commit'] == intent['base_commit']
    assert scope['recovery_helper_bundle_sha256'] == intent['bundle_sha256']
    assert derive_expected_scope(ROOT, report) == scope
    LOCKS['DRIVER']['ACTIVE']['validate_evidence'](read, read('guest-manifest.json'), read('offline-request.json'))
    proof = LOCKS['require_holder'](intent)
    stage = LOCKS['helper_stage'](read('helper-stage.json'), intent, proof)
    names = ('classification.json', 'measurements.json', 'review-post-approval.json', 'review-post-v3-findings.json')
    hashes = {name: sha(raw(name)) for name in names if (HERE / name).exists()}
    missing = [name for name in names if name not in hashes]
    driver = LOCKS['DRIVER']
    if args.execute:
        approved, expected = driver['reviewed_post_inputs'](intent)
        assert args.approved_inputs_sha256 == sha(driver['canonical'](expected))
        assert all(hashes[name] == value for name, value in expected.items())
    if not missing:
        from release.full_recovery_authorization import build_request
        request = build_request(classification=HERE / 'classification.json', receipt=HERE / 'measurements.json', approval=HERE / 'review-post-approval.json', workspace=ROOT)
        assert request['payload']['drill_id'] == intent['drill_id']
        assert request['payload']['target_commit'] == intent['target_commit']
        assert request['payload']['recovery_helper_bundle_sha256'] == intent['bundle_sha256']
    script, issued = build(stage, intent, scope, hashes, proof)
    if not args.execute:
        print(json.dumps({'status': 'offline_plan_only', 'drill_id': intent['drill_id'], 'target_commit': intent['target_commit'], 'bundle_sha256': intent['bundle_sha256'], 'review_context': stage + '/review-context', 'missing_final_inputs': missing, 'script_sha256': sha(script.encode()), 'input_sha256': hashes, 'remote_executed': False, 'signature_issued': False}, sort_keys=True))
        return
    assert not missing, 'real collector measurements and independent final approval required'
    assert not (HERE / 'sign-drill-intent.json').exists() and not (HERE / 'full-recovery-evidence.json').exists(), 'existing attempt must be inspected; never sign twice'
    write_new('sign-drill-intent.json', {'schema': 1, 'drill_id': intent['drill_id'], 'target_commit': intent['target_commit'], 'bundle_sha256': intent['bundle_sha256'], 'started_at': int(time.time()), 'script_sha256': sha(script.encode()), 'input_sha256': hashes})
    from release.ssh import SSHRunner
    runner = SSHRunner(require_environment=True)
    LOCKS['DRIVER']['ACTIVE']['confirm'](runner)
    runner.temp_dirs.update({('local_vm', stage), ('local_vm', issued)})
    for name in ('review-post-approval.json', 'review-post-v3-findings.json'):
        assert sha(approved[name]) == hashes[name]
        LOCKS['upload_review_file'](runner, intent, proof, stage, name, approved[name])
    assert driver['reviewed_post_inputs'](intent)[1] == expected
    assert LOCKS['require_holder'](intent, runner) == proof
    result = runner.run_with_input('local_vm', 'bash -s', {'full_recovery_signed'}, script.encode('utf-8'), timeout=240)
    assert result.values == {'full_recovery_signed': 'true'}
    assert LOCKS['require_holder'](intent, runner) == proof
    for name in ('sign-request.json', 'full-recovery-evidence.json'):
        runner.download_file('local_vm', issued + '/' + name, HERE / name)
    assert LOCKS['require_holder'](intent, runner) == proof
    assert all(sha(raw(name)) == expected for name, expected in hashes.items())
    assert canonical_json(LOCKS['DRIVER']['read']('sign-request.json')) == canonical_json(request)
    envelope = load_signed_evidence(HERE / 'full-recovery-evidence.json')
    assert canonical_json(envelope['payload']) == canonical_json(request['payload'])
    verified = verify_full_recovery_evidence(envelope, workspace=ROOT, report=report)
    assert verified.drill_id == intent['drill_id'] and verified.target_commit == intent['target_commit']
    assert envelope['payload']['recovery_helper_bundle_sha256'] == intent['bundle_sha256']
    out = {'schema': 1, 'status': 'verified', 'drill_id': verified.drill_id, 'target_commit': verified.target_commit, 'bundle_sha256': intent['bundle_sha256'], 'evidence_sha256': verified.evidence_sha256, 'completed_at': verified.completed_at, 'verified_at': int(time.time()), 'file_sha256': sha(raw('full-recovery-evidence.json')), **result.values}
    write_new('signed-verification.json', out)
    print(json.dumps(out, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()

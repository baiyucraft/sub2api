"""Stage the frozen recovery helper and verify its Git scope on the held VM."""

import hashlib
import json
from pathlib import Path
import runpy
import secrets
import shlex
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SCRIPTS = ROOT / '.agents/skills/sub2api-production-deploy/scripts'


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.utf8_mode
            and sys.flags.dont_write_bytecode and not sys.flags.optimize):
        raise RuntimeError('fixed_interpreter_required')
    runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
    from release.ssh import SSHRunner

    p = HERE
    locks = runpy.run_path(str(p / 'hold-locks.py'))
    require_holder = locks['require_holder']
    intent = json.loads((p / 'drill-intent.json').read_bytes())
    closure = json.loads((p / 'closure-receipt.json').read_bytes())
    bundle = intent['bundle_sha256']
    target = intent['target_commit']
    pack = closure['review_objects_sha256']
    archive = closure['helper_tar_sha256']
    classification = closure['classification_file_sha256']
    scope = closure['scope_file_sha256']
    assert closure['target_commit'] == target
    assert scope == intent['scope_file_sha256']
    assert hashlib.sha256((p / 'closure-receipt.json').read_bytes()).hexdigest() == intent['closure_receipt_sha256']
    files = {}
    for name, expected in (('helper.tar', archive), ('review-objects.pack', pack),
                          ('classification.json', classification), ('recovery-review-scope.json', scope)):
        files[name] = (p / name).read_bytes()
        assert hashlib.sha256(files[name]).hexdigest() == expected, 'local_closure_input_drift: ' + name
    proof = require_holder(intent)
    capture_sha = locks['capture_sha'](intent, proof)
    meta = p / 'helper-stage.json'
    assert not meta.exists() and not meta.is_symlink(), 'existing helper staging requires inspection'
    r = SSHRunner(require_environment=True)
    assert require_holder(intent, r) == proof
    base = locks['VM_INPUT']
    qbase = shlex.quote(base)
    remote = base + '/' + locks['helper_prefix'](intent) + secrets.token_hex(4)
    expected = shlex.quote(remote)
    create = locks['remote_holder_shell'](proof) + f"""test "$(realpath -e -- {qbase})" = {qbase}
test "$(stat -c '%u:%g:%a' -- {qbase})" = 0:0:700
test ! -e {expected}
test ! -L {expected}
mkdir -m 700 -- {expected}
printf 'temp_dir=%s\\n' {expected}
"""
    binding = locks['helper_binding'](intent, proof, remote)
    d = {'schema': 1, 'remote': remote, 'created_at': int(time.time()), 'drill_id': intent['drill_id'],
       'target_commit': target, 'source_release_id': intent['source_release_id'], 'intent_sha256': proof['run_binding'].split()[-1],
       'vm_boot_id': proof['boot_id'], 'capture_sha256': capture_sha,
       'binding_sha256': hashlib.sha256(binding.encode()).hexdigest()}
    locks['DRIVER']['save']('helper-stage-intent.json', d)
    assert require_holder(intent, r) == proof
    assert r.run('local_vm', 'set -Eeuo pipefail\numask 077\n' + create, {'temp_dir'}).values == {'temp_dir': remote}
    q = shlex.quote(remote)
    assert require_holder(intent, r) == proof
    marker = f'''set -Eeuo pipefail
set -o noclobber
umask 077
{locks['remote_holder_shell'](proof)}
test "$(realpath -e -- {q})" = {q}
test "$(stat -c '%u:%g:%a' -- {q})" = 0:0:700
cd {q}
printf '%s\\n' {shlex.quote(binding.rstrip())} > .run-binding
chmod 400 .run-binding
printf 'stage_bound=true\\n'
'''
    assert r.run('local_vm', marker, {'stage_bound'}).values == {'stage_bound': 'true'}
    for name, raw in files.items():
        locks['upload_review_file'](r, intent, proof, remote, name, raw)
    script = f'''set -Eeuo pipefail
umask 077
{locks['remote_holder_shell'](proof)}
{locks['helper_stage_check'](intent,proof,remote)}
cd {q}
test "$(sha256sum helper.tar | cut -d' ' -f1)" = {archive}
test "$(sha256sum review-objects.pack | cut -d' ' -f1)" = {pack}
test "$(sha256sum classification.json | cut -d' ' -f1)" = {classification}
test "$(sha256sum recovery-review-scope.json | cut -d' ' -f1)" = {scope}
mkdir -m 700 helper
tar -xf helper.tar -C helper --no-same-owner
find helper -type d -exec chmod 700 {{}} +
if [ -d helper/sources/.git ] && [ ! -e review.git ]; then mv -T helper/sources/.git review.git; fi
if [ ! -d review.git ]; then git init --bare -q review.git >/dev/null 2>&1; fi
export GIT_DIR="$PWD/review.git"
if [ ! -d review-context ]; then mkdir -m 700 review-context; fi
if [ ! -e review-context/.git ]; then printf 'gitdir: %s\n' "$GIT_DIR" >review-context/.git; chmod 400 review-context/.git; fi
export SUB2API_APP_ROOT="$PWD/review-context"
git index-pack --stdin < review-objects.pack >/dev/null
git rev-parse --verify {target}^{{commit}} >/dev/null
{locks['REMOTE_PYTHON']} helper/recovery_bundle.py --verify "$PWD/helper" --expected {bundle} >/dev/null
cd helper/sources
{locks['REMOTE_PYTHON']} - <<'CHECK_GIT_SCOPE'
{locks['remote_helper_imports'](remote + '/helper')}
import json
from release.recovery_evidence import derive_expected_scope
scope = json.loads((helper.parent / 'recovery-review-scope.json').read_bytes())
assert derive_expected_scope(Path.cwd(), scope['report']) == scope['scope']
CHECK_GIT_SCOPE
printf 'helper_verified=true\ngit_scope_verified=true\n'
'''
    assert require_holder(intent, r) == proof
    out = r.run('local_vm', script, {'helper_verified', 'git_scope_verified'}, timeout=180)
    assert out.values == {'helper_verified': 'true', 'git_scope_verified': 'true'} and require_holder(intent, r) == proof
    locks['DRIVER']['save']('helper-stage.json', d)
    print(json.dumps({'status': 'staged', **d, **out.values}, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()

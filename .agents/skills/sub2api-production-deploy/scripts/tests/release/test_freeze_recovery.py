"""Run the signed shell protocol in a private tree with inert host observers."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest import mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
ASSETS = SCRIPTS / 'maintenance/release'
sys.path.insert(0, str(SCRIPTS))
from release import full_recovery_drill, production, recovery_drill
from release.gate import gate_payload
from release.production_snapshot import snapshot_sha256


def shell(root, script, *, require_jq=True, **env):
    git_bash = Path('C:/Program Files/Git/bin/bash.exe')
    bash = str(git_bash) if git_bash.is_file() else shutil.which('bash')
    if not bash or (require_jq and not shutil.which('jq')):
        pytest.skip('Bash and jq required' if require_jq else 'Bash required')
    clean = {key: value for key, value in os.environ.items() if key not in {'BASH_ENV', 'ENV', 'SHELLOPTS'}}
    prefix = 'set -Eeuo pipefail\n'
    if os.name == 'nt':
        prefix += 'jq() { MSYS2_ARG_CONV_EXCL="/app/" command jq -b "$@"; }\nexport -f jq\n'
        if shutil.which('openssl'):
            env['OPENSSL_BIN'] = Path(shutil.which('openssl')).as_posix()
            prefix += 'openssl() { "$OPENSSL_BIN" "$@"; }\nexport -f openssl\n'
    return subprocess.run([bash, '--noprofile', '--norc', '-s'], input=prefix + script, cwd=root,
                          env={**clean, **env}, encoding='utf-8', capture_output=True, timeout=180)


@pytest.mark.parametrize('entry,cmd,valid', [
    (None, ['--requirepass', 'fixture=x'], True),
    (['redis-server', '--requirepass'], ['fixture=x', '--appendonly=yes'], True),
    (['--requirepass=fixture=x', '--APPENDONLY', 'YES'], ['--requirepass', 'fixture=x', '--appendonly=yes'], True),
    ([], [], False), ([], ['--requirepass'], False), ([], ['--requirepass='], False),
    ([], ['--requirepass', '--appendonly', 'yes'], False), (['--requirepass=a'], ['--requirepass', 'b'], False),
    (['--requirepass=a'], ['--requirepass'], False), ([], ['--requirepass', 'a\n'], False),
    (['--requirepass=a'], ['--appendonly'], False), (['--requirepass=a'], ['--appendonly='], False),
    (['--requirepass=a'], ['--appendonly=yes', '--appendonly', 'no'], False),
    (['--requirepass=a'], ['--appendonly=maybe'], False), ('bad', ['--requirepass=a'], False),
])
def test_redis_argument_parity(tmp_path, entry, cmd, valid):
    source = (ASSETS / 'context.sh').read_text(encoding='utf-8')
    inspect = json.dumps([{'Config': {'Entrypoint': entry, 'Cmd': cmd}}])
    result = shell(tmp_path, source[source.index('release_redis_password()'):source.index('application_connection_count()')] + r'''
docker() { printf '%s\n' "$INSPECT"; }
password=$(release_redis_password)
[[ $password == fixture=x ]]
release_redis_argument appendonly
''', INSPECT=inspect)
    assert (result.returncode == 0) == valid, result.stderr
    assert 'fixture=x' not in result.stderr + result.stdout
    with mock.patch.object(full_recovery_drill, 'observed', return_value=inspect), \
            mock.patch.object(subprocess, 'run', return_value=mock.Mock(returncode=0, stdout=b'1\n0\n1\n0\n', stderr=b'')) as run:
        if valid:
            assert result.stdout.strip() == ('no' if entry is None else 'yes')
            assert recovery_drill.redis_password([entry, cmd]) == 'fixture=x'
            assert full_recovery_drill.redis_lazy_observation({}, tmp_path / 'raw') == (1, 0, 1, 0)
            assert run.call_args.kwargs['input'] == b'fixture=x\n' and 'fixture=x' not in str(run.call_args.args)
        else:
            with pytest.raises(recovery_drill.DrillBlocked):
                full_recovery_drill.redis_lazy_observation({}, tmp_path / 'raw')
            run.assert_not_called()


def fixture_assets(root):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    contract = (SCRIPTS.parents[3] / '.release/contract.json').read_bytes()
    latest = json.loads(contract)['profiles'][-1]
    identifier = latest['profile'] + '-aaaaaaaaaaaa-1-deadbeef'
    claim = root / 'opt/sub2api/releases/.active-release'
    assets = claim / 'assets'
    assets.mkdir(parents=True)
    files = [ASSETS / name for name in ('context.sh', 'profile-contract.sh', 'compose-contract.sh', 'runtime-identity.sh',
                                       'slot-identity.sh', 'rollback-input.sh', 'downtime.sh', 'freeze-recovery.sh', 'freeze-backup.sh', 'freeze.sh',
                                       'cleanup-state.sh', 'resume-old.sh', 'reconcile.sh')]
    files.extend(ASSETS.parent / '181' / name for name in ('mask-backup-units.sh', 'restore-backup-units.sh'))
    checksums = {}
    for path in files:
        target = assets / path.name
        source = isolate(path.read_text(encoding='utf-8'))
        target.write_bytes(source.encode())
        target.chmod(0o700)
        checksums[path.relative_to(SCRIPTS.parents[3]).as_posix()] = hashlib.sha256(target.read_bytes()).hexdigest()
    old = 'sha256:' + 'b' * 64
    candidate = 'sha256:' + 'c' * 64
    ledger = [{'filename': '001_test.sql', 'checksum': 'd' * 64}]
    snapshot = snapshot_sha256(dict(current_image_id=old, production_current_commit_sha='e' * 40, schema_migrations=ledger))
    manifest = dict(schema=2, deployment_mode='downtime', release_id=identifier, commit_sha='a' * 40,
                    profile_contract_sha256=hashlib.sha256(contract).hexdigest(), release_asset_sha256=checksums,
                    parent_profile=latest['parent'], profile=latest['profile'], version=latest['version'], new_migrations=latest['new_migrations'])
    evidence = dict(production_current_image_id=old, candidate_image_id=candidate, candidate_archive_sha256='f' * 64,
                    production_snapshot_sha256=snapshot, migration_evidence={'pending': []})
    gate = gate_payload(manifest, evidence)
    key = Ed25519PrivateKey.generate()
    trust = root / 'opt/sub2api-release-trust/vm-gate-ed25519.pub'
    trust.parent.mkdir()
    trust.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    (claim / 'gate.json').write_bytes(gate)
    (claim / 'gate.sig').write_bytes(key.sign(gate))
    (claim / 'profile-contract.json').write_bytes(contract)
    sha = lambda name: hashlib.sha256((claim / name).read_bytes()).hexdigest()
    guard = production.downtime_claim_guard(manifest, sha('gate.json'), sha('gate.sig'))
    proof = production.recovered_claim_probe_script(identifier, candidate, sha('gate.json'), sha('gate.sig'))
    health = ['CMD', 'wget', '-q', '-T', '5', '-O', '/dev/null', 'http://127.0.0.1:18080/health']
    service = dict(image=old, container_name='sub2api', network_mode='host', healthcheck=dict(test=health),
                   environment=dict(SERVER_HOST='127.0.0.1', SERVER_PORT='18080', SUB2API_INSTANCE_ID='old-active',
                                    SUB2API_BACKGROUND_ACTIVATION_FILE='/app/data/.sub2api-active-instance'),
                   volumes=[dict(type='volume', source='sub2api_observer', target='/app/.tmp/maibon-probe-observation')])
    runtime = dict(Id='1'.zfill(64), Image=old, State=dict(Status='running'),
                   Config=dict(Env=['SERVER_HOST=127.0.0.1', 'SERVER_PORT=18080', 'SUB2API_INSTANCE_ID=old-active'], Healthcheck=dict(Test=health)),
                   HostConfig=dict(NetworkMode='host'))
    return dict(ID=identifier, OLD=old, CANDIDATE=candidate, ROWS=json.dumps(ledger),
                COMPOSE=json.dumps(dict(services=dict(sub2api=service))), RUNTIME=json.dumps([runtime])), isolate(guard), isolate(proof)


def isolate(source):
    for path in ('/opt/sub2api', '/etc/systemd/system', '/etc/nginx', '/run/lock'):
        source = source.replace(path, '$work' + path)
    return source


HOST = r'''
export work=$PWD
export RELEASE_DIR=$work/opt/sub2api/releases/$ID unit_root=$work/etc/systemd/system
export PUBLIC_DOMAIN=fixture.test DIRECT_IP=192.0.2.1
units=$unit_root
deploy=$work/opt/sub2api
claim=$deploy/releases/.active-release
assets=$claim/assets
export state=$deploy/backups/release-state/$ID
mkdir -p "$units" "$work/etc/nginx/conf.d" "$work/run/lock" "$RELEASE_DIR" "${state%/*}"
printf 'upstream sub2api_release_backend {\n    server 127.0.0.1:18080;\n    keepalive 128;\n}\n' > "$work/etc/nginx/conf.d/sub2api-release-upstream.conf"
printf 'container=sub2api\nport=18080\nrelease_id=old\ninstance_id=old-active\nimage_id=%s\n' "$OLD" > "$deploy/active-app"
printf 'release_id=%s\n' "$ID" > "$claim/release_id"
printf 'release_id=%s\ncandidate_image_id=%s\n' "$ID" "$CANDIDATE" > "$RELEASE_DIR/.prepared"
(cd "$claim" && sha256sum gate.json gate.sig profile-contract.json assets/* > CLAIM_SHA256SUMS)
printf 'fixture\n' > "$deploy/.env"
printf 'compose\n' > "$deploy/docker-compose.yml"
printf 'service\n' > "$units/sub2api-backup.service"
printf 'timer\n' > "$units/sub2api-backup.timer"
touch "$work/timer"
flock() { :; }
nginx() { [[ $1 == -t ]]; }
curl() {
  [[ ${fault:-} != unhealthy ]] || return 22
  while (( $# )); do
    if [[ $1 == -D ]]; then
      printf 'X-Sub2API-Instance: old-active\r\nX-Sub2API-Background-Ready: true\r\n' > "$2"
      printf '200'
      return
    fi
    shift
  done
}
timeout() { if [[ $1 == --signal=KILL ]]; then shift; fi; shift; "$@"; }
stat() {
  if [[ $2 == %d:%i ]]; then command stat "$@"; return; fi
  case "$3" in
    */gate.json|*/gate.sig|*/release_id|*/freeze-*|*/downtime-resumed|*/plaintext-cleaned) echo 0:0:400:1 ;;
    */release-state/"$ID") echo 0:0:700 ;;
    *) echo 0:0:600:1 ;;
  esac
}
docker() {
  case "$*" in
    'image inspect -f {{.Id}} '"$OLD") echo "$OLD" ;;
    'compose '*config*) echo "$COMPOSE" ;;
    'inspect sub2api') echo "$RUNTIME" ;;
    'inspect sub2api-redis') echo '[{"Config":{"Cmd":["--requirepass","fixture"]}}]' ;;
    'exec -i sub2api-redis '*) read -r password; [[ $password == fixture ]] && echo 3 ;;
    *scheduler_outbox_id_seq*) echo '3|3' ;;
    'ps -q --no-trunc') printf '%064d\n' 1 ;;
    *'{{.Image}} {{.State.StartedAt}} {{.State.Status}}'*) printf '%064d %s 2026-12-01T00:00:00Z running\n' 1 "$OLD" ;;
    'inspect -f {{.State.Status}} sub2api') echo running ;;
    'image inspect -f {{.Id}} '*) echo "$CANDIDATE" ;;
    *RepoTags*) echo '["sub2api:baiyu-0.2.28-eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"]' ;;
    *StartedAt*) printf '%064d 2026-12-01T00:00:00Z %s running healthy\n' 1 "$OLD" ;;
    'inspect -f {{.Id}} '*) printf '%064d\n' 1 ;;
    *Health.Status*) echo healthy ;;
    *State.Running*) echo true ;;
    *Config.Image*) echo fixture ;;
    *'{{.Image}}'*) echo "$OLD" ;;
    *json_agg*) if [[ ${fault:-} == drift ]]; then echo '[]'; else echo "$ROWS"; fi ;;
    *'SELECT filename,checksum'*) echo '001_test.sql|fixture' ;;
    'ps -a --format'*) echo sub2api; if [[ ${fault:-} == candidate ]]; then echo "sub2api-candidate-$ID"; fi ;;
    'ps -aq'*) [[ ${fault:-} != candidate ]] || echo unexpected ;;
    *) return 91 ;;
  esac
}
systemctl() {
  case "$*" in
    'is-active nginx') echo active ;;
    'show nginx '*) printf '%032d\n' 2 ;;
    'is-active '*)
      if [[ $2 == *.timer && -f $work/timer || $2 == *.service && -f $work/service ]]; then
        echo active
      else
        echo inactive
        return 3
      fi ;;
    'is-enabled '*) if [[ -L $unit_root/$2 ]]; then echo masked; return 1; elif [[ $2 == *.timer ]]; then echo enabled; else echo static; fi ;;
    'stop '*)
      if [[ ${fault:-} == mask_stop ]]; then
        rm -f "$work/timer"
        trap - ERR EXIT
        exit 55
      fi
      rm -f "$work/service" "$work/timer" ;;
    'enable '*) : ;;
    'start '*)
      [[ ${fault:-} != start ]] || return 50
      if [[ $2 == *.service ]]; then touch "$work/service"; else touch "$work/timer"; fi ;;
    'daemon-reload') [[ ${fault:-} != reload || -L $unit_root/sub2api-backup.timer ]] ;;
    *) return 92 ;;
  esac
}
install() {
  [[ ${fault:-} != second || $* != *timer.restore.* ]] || return 51
  [[ ${fault:-} != early || $* != *pre-migrations* && $* != *nginx-upstream* ]] || return 52
  if [[ $1 == -d ]]; then mkdir -p "${!#}"; else cp -- "${@: -2}"; fi
}
mv() {
  if [[ ${fault:-} == mask_rename && $* == *.timer.mask.* || ${fault:-} == restore_rename && $* == *.timer.restore.* ]]; then
    [[ -e ${!#} || -L ${!#} ]] || exit 77
    trap - ERR EXIT
    exit 58
  fi
  [[ ${fault:-} != before_marker || ${!#} != */plaintext-cleaned ]] || return 57
  [[ ${fault:-} != sealed || ${!#} != */SHA256SUMS ]] || return 53
  [[ ${fault:-} != renamed || ${!#} != */freeze-published ]] || return 54
  command mv "$@"
}
rm() {
  if [[ ${fault:-} == midway && ${!#} == "$state" ]]; then command rm -f "$state/SHA256SUMS"; return 56; fi
  if [[ ${fault:-} == cleanup && $* == *backup-units.sha256* ]]; then command rm -f "$state/.env"; return 55; fi
  command rm "$@"
}
export -f docker systemctl stat curl flock install mv rm nginx timeout
'''


@pytest.mark.parametrize('case', ['no_state', 'early', 'sealed', 'renamed', 'published', 'second', 'reload', 'start',
                                  'cleanup', 'drift', 'candidate', 'unhealthy', 'tamper', 'unknown', 'partial', 'broken',
                                  'resume', 'corrupt', 'mask_abort', 'marker_loss', 'reentry', 'reentry_sealed',
                                  'reentry_conflict', 'mask_rolled_back', 'plain_reentry', 'mask_stop', 'mask_rename',
                                  'restore_rename', 'clean_removed', 'clean_preserved', 'clean_tamper', 'clean_drift',
                                  'clean_partial', 'clean_extra'])
def test_actual_freeze_and_recovery(tmp_path, case):
    env, guard, proof = fixture_assets(tmp_path)
    script = HOST + r'''
if [[ $CASE == no_state ]]; then
  source "$assets/context.sh"
  source "$assets/freeze-recovery.sh"
  begin_freeze_capture
elif [[ $CASE == mask_abort || $CASE == mask_rolled_back ]]; then
  source "$assets/context.sh"
  source "$assets/freeze-recovery.sh"
  begin_freeze_capture
  umask 077
  STATE_ROOT=${state%/*} STATE_DIR=$state "$assets/mask-backup-units.sh"
  rm "$state/masked.committed" "$units/sub2api-backup.service"
  cp "$state/sub2api-backup.service" "$units/"
  if [[ $CASE == mask_rolled_back ]]; then
    rm "$units/sub2api-backup.timer"
    cp "$state/sub2api-backup.timer" "$units/"
    touch "$work/timer"
    export fault=start
  fi
elif [[ $CASE == resume || $CASE == published || $CASE == broken || $CASE == clean_* ]]; then
  "$assets/freeze-backup.sh"
  source "$assets/context.sh"
  source "$assets/freeze-recovery.sh"
  verify_published_freeze
  if [[ $CASE == resume || $CASE == clean_* ]]; then
    "$assets/resume-old.sh"
    STATE_ROOT=${state%/*} STATE_DIR=$state "$assets/restore-backup-units.sh"
    if [[ $CASE == clean_* ]]; then
      if [[ $CASE == clean_preserved ]]; then
        printf 'encrypted\n' > "$state/recovery-point.age"
        digest=$(sha256sum < "$state/recovery-point.age")
        printf '%s  recovery-point.age\n' "${digest%% *}" > "$state/recovery-point.age.sha256"
      fi
      interruption=before_marker
      if [[ $CASE == clean_partial || $CASE == clean_extra ]]; then interruption=midway; fi
      if fault=$interruption "$assets/cleanup-state.sh"; then exit 25; fi
      [[ -f $claim/freeze-cleanup && ! -e $state/SHA256SUMS && ! -e $claim/plaintext-cleaned ]]
      export PUBLISHED_CLEANUP_RETRY=true
      if [[ $CASE == clean_tamper || $CASE == clean_drift || $CASE == clean_extra ]]; then
        case $CASE in
          clean_extra) touch "$state/unexpected" ;;
          clean_tamper) sed '$d' "$claim/freeze-cleanup" > "$work/truncated"; mv -Tf "$work/truncated" "$claim/freeze-cleanup" ;;
          clean_drift) export fault=drift ;;
        esac
        if "$assets/cleanup-state.sh"; then exit 26; fi
        [[ ! -e $claim/plaintext-cleaned ]]
        if [[ $CASE == clean_extra ]]; then [[ -f $state/unexpected ]]; fi
        echo checked; exit 0
      fi
    fi
    "$assets/cleanup-state.sh"
    if [[ $CASE == clean_preserved ]]; then
      (cd "$state" && sha256sum -c recovery-point.age.sha256 >/dev/null)
    else
      [[ ! -e $state ]]
    fi
    [[ -f $work/timer && -f $claim/plaintext-cleaned && -f $claim/downtime-resumed ]]
    bash -c "$(<"$assets/reconcile.sh")"
''' + proof + r'''
    echo checked
    exit 0
  elif [[ $CASE == broken ]]; then
    rm "$state/SHA256SUMS"
    if "$assets/resume-old.sh" || "$assets/cleanup-state.sh"; then exit 20; fi
  fi
  if FREEZE_RECOVERY_ONLY=true "$assets/cleanup-state.sh"; then exit 21; fi
  [[ -L $units/sub2api-backup.timer && -f $claim/freeze-published ]]
  echo checked
  exit 0
else
  export fault=early
  if [[ $CASE == sealed || $CASE == renamed ]]; then fault=$CASE; fi
  if [[ $CASE == mask_stop || $CASE == mask_rename ]]; then fault=$CASE; fi
  if [[ $CASE == corrupt || $CASE == reentry_sealed ]]; then fault=renamed; fi
  if "$assets/freeze-backup.sh"; then exit 22; fi
  unset fault
  if [[ $CASE == mask_rename ]]; then
    [[ -L $units/sub2api-backup.service && -f $units/sub2api-backup.timer && ! -e $state/masked.committed ]]
  elif [[ $CASE == mask_stop ]]; then
    [[ -f $claim/freeze-capturing && -d $state && ! -e $state/pre-migrations.tsv &&
       -f $units/sub2api-backup.service && -f $units/sub2api-backup.timer && ! -e $work/service && ! -e $work/timer ]]
  else
    [[ -f $claim/freeze-capturing && -f $state/pre-migrations.tsv && -L $units/sub2api-backup.timer ]]
  fi
  if [[ $CASE == sealed ]]; then test -f "$state/SHA256SUMS.tmp"; fi
  if [[ $CASE == renamed ]]; then test -f "$state/SHA256SUMS"; fi
fi
''' + guard + r'''
export FREEZE_RECOVERY_ONLY=true
case "$CASE" in
  restore_rename)
    if fault=restore_rename assets/cleanup-state.sh; then exit 27; fi
    [[ -f $units/sub2api-backup.service && -L $units/sub2api-backup.timer && ! -e $state/restored.committed ]] ;;
  partial) rm "$units/sub2api-backup.service"; cp "$state/sub2api-backup.service" "$units/" ;;
  tamper) echo changed > "$state/sub2api-backup.timer" ;;
  unknown) touch "$state/downtime-drain-intent" ;;
  corrupt) echo changed >> "$state/pre-image-id" ;;
  marker_loss) rm freeze-capturing ;;
  reentry|reentry_sealed|reentry_conflict|plain_reentry)
    capture=$(<freeze-capturing)
    export STATE_ROOT=${state%/*} STATE_DIR=$state
    exec 9>"$work/run/lock/sub2api-backup-global.lock"
    options=(--interrupted-freeze "${capture%% *}")
    case "$CASE" in
      reentry) export fault=drift ;;
      reentry_sealed) echo changed >> "$state/pre-image-id" ;;
      reentry_conflict) cp freeze-capturing freeze-restored ;;
      plain_reentry) unset FREEZE_RECOVERY_ONLY; options=() ;;
    esac
    if assets/restore-backup-units.sh "${options[@]}"; then exit 24; fi
    [[ -L $units/sub2api-backup.service && -L $units/sub2api-backup.timer && ! -e $work/timer ]]
    echo checked; exit 0 ;;
esac
case "$CASE" in
  second|reload|start|cleanup|drift|candidate|unhealthy|tamper|unknown|corrupt|marker_loss)
    if fault=$CASE assets/cleanup-state.sh; then exit 23; fi
    if [[ $CASE == cleanup ]]; then
      [[ -f freeze-restored && -f $work/timer && ! -e $state/.env ]]
    else
      [[ -L $units/sub2api-backup.service && -L $units/sub2api-backup.timer && ! -e $work/timer && ! -e plaintext-cleaned ]]
    fi
    case "$CASE" in drift|candidate|unhealthy|tamper|unknown|corrupt|marker_loss) echo checked; exit 0 ;; esac ;;
esac
assets/cleanup-state.sh
[[ ! -e $state && -f freeze-restored && -f downtime-resumed && -f plaintext-cleaned && -f $work/timer ]]
if [[ $CASE == mask_stop ]]; then [[ ! -e $work/service ]]; fi
if [[ $CASE == cleanup ]]; then assets/cleanup-state.sh >/dev/null; fi
cd "$work"
# Windows cannot rename the claim while the interpreter holds its script open.
bash -c "$(<"$assets/reconcile.sh")"
''' + proof + '\necho checked\n'
    result = shell(tmp_path, script, CASE=case, **env)
    assert result.returncode == 0 and result.stdout.endswith('checked\n'), (result.stdout, result.stderr)
    if 'release_claim_reconciled=true' in result.stdout:
        values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        production.validate_recovered_claim_evidence(values, env['CANDIDATE'], env['OLD'])

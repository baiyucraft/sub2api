"""Bind production observations to the verified release serving this run."""
import hashlib
import json
from pathlib import Path
import re
import stat

P = Path(__file__).absolute().parent
PACKAGE_ROOT = P.parent
ROOT = P.parents[3]
ACTIVE_FILES = frozenset({
    'manifest.json', 'gate/gate.json', 'gate/gate.sig',
    'gate/production-result.json', 'release-report.json',
})
RELEASE = re.compile(r'([1-9][0-9]*)-([a-f0-9]{12})-[0-9]+-[a-f0-9]{8}')
SHA256 = re.compile(r'[a-f0-9]{64}')
IDENTITY_FILE = 'active-pin.json'
FORMAT = '[{{json .Name}},{{json .Image}},{{json .State.Running}}{{range .Config.Env}}{{if eq (index (split . "=") 0) "SUB2API_INSTANCE_ID"}},{{json .}}{{end}}{{end}}]'


def require(ok, reason='full_dr_production_identity_differs'):
    if not ok:
        raise RuntimeError(reason)


def exact(a, b):
    return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(b, sort_keys=True, allow_nan=False)


def validate_pin(data):
    require(isinstance(data, dict) and set(data) == {'active_app', 'slot_sha256', 'docker_instance_id', 'image_id'})
    app = data['active_app']
    require(isinstance(app, dict) and set(app) == {'release_id', 'container', 'port', 'instance_id'})
    require(app['release_id'] == RELEASE_ID and data['image_id'] == IMAGE)
    require(isinstance(app['container'], str) and re.fullmatch('[A-Za-z0-9_.-]{1,80}', app['container']))
    require(type(app['port']) is int and app['port'] in (18080, 18081))
    require(isinstance(app['instance_id'], str) and re.fullmatch('[A-Za-z0-9_.-]{1,128}', app['instance_id']))
    require(data['docker_instance_id'] == app['instance_id'])
    require(isinstance(data['slot_sha256'], str) and re.fullmatch('[a-f0-9]{64}', data['slot_sha256']))
    return data


def read_pinned(path, expected=None):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve(strict=True) == path
            and not getattr(info, 'st_file_attributes', 0) & 0x400 and 0 < info.st_size <= 4 * 1024 * 1024)
    raw = path.read_bytes()
    after = path.lstat()
    require(len(raw) == info.st_size and (after.st_dev, after.st_ino, after.st_ctime_ns, after.st_mtime_ns)
            == (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns))
    if expected is not None:
        require(hashlib.sha256(raw).hexdigest() == expected)
    return raw


def decode_object(raw):
    def unique(pairs):
        fields = {}
        for key, value in pairs:
            require(key not in fields, 'duplicate_json_field')
            fields[key] = value
        return fields

    data = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: require(False, 'nonfinite_json'))
    require(isinstance(data, dict), 'json_object_required')
    return data


def load_source_manifest(package_root):
    source = decode_object(read_pinned(package_root / 'source-manifest.json'))
    require(type(source.get('schema')) is int and source['schema'] == 1
            and source.get('mode') == 'downtime'
            and isinstance(source.get('target_commit'), str)
            and re.fullmatch(r'[a-f0-9]{40}', source['target_commit'])
            and isinstance(source.get('profile'), str)
            and re.fullmatch(r'[1-9][0-9]*', source['profile'])
            and isinstance(source.get('active_release_id'), str)
            and RELEASE.fullmatch(source['active_release_id']), 'invalid_full_dr_source_manifest')
    files = source.get('active_files')
    require(isinstance(files, dict) and set(files) == ACTIVE_FILES and
            all(isinstance(digest, str) and SHA256.fullmatch(digest) for digest in files.values()),
            'invalid_full_dr_active_file_pins')
    return source


def origin_identity(release_id, checked):
    manifest = decode_object(checked['manifest.json'])
    signed = decode_object(checked['gate/gate.json'])
    terminal = decode_object(checked['gate/production-result.json'])
    report = decode_object(checked['release-report.json'])
    profile, commit_prefix = RELEASE.fullmatch(release_id).groups()
    commit, version = manifest['commit_sha'], manifest['version']
    image = signed['evidence']['candidate_image_id']
    require(exact(signed['manifest'], manifest) and re.fullmatch(r'[a-f0-9]{40}', commit)
            and commit.startswith(commit_prefix) and re.fullmatch(r'sha256:[a-f0-9]{64}', image)
            and isinstance(version, str) and version)
    require(manifest['release_id'] == terminal['release_id'] == report['release_id'] == release_id
            and manifest['profile'] == report['profile'] == profile and report['commit'] == commit
            and report['version'] == version
            and manifest['deployment_mode'] == terminal['deployment_mode'] == report['deployment_mode'] == 'downtime')
    require(terminal['status'] == report['production_status'] == report['runner_status'] == 'verified'
            and report['claim_consumed'] is True and report['images']['running'] == image)
    return profile, commit, image, version


SOURCE_MANIFEST = load_source_manifest(PACKAGE_ROOT)
RELEASE_ID = SOURCE_MANIFEST['active_release_id']
ORIGIN = ROOT / '.tmp' / 'releases' / RELEASE_ID


def read_origin():
    return {name: read_pinned(ORIGIN / name, digest) for name, digest in SOURCE_MANIFEST['active_files'].items()}


ORIGIN_BYTES = read_origin()
PROFILE, COMMIT, IMAGE, VERSION = origin_identity(RELEASE_ID, ORIGIN_BYTES)

pin_path = P / IDENTITY_FILE
try:
    PIN = validate_pin(decode_object(read_pinned(pin_path)))
except FileNotFoundError:
    PIN = None


def verify_origin(root, base, image):
    """Verify the consumed serving release identity using its public Gate material."""
    from release.gate import verify_gate
    from release.paths import TRUSTED_VM_PUBLIC_KEY
    from release.recovery_evidence import git

    require(root == ROOT and base == COMMIT and image == IMAGE)
    trust = read_pinned(TRUSTED_VM_PUBLIC_KEY)
    trust_path = TRUSTED_VM_PUBLIC_KEY.relative_to(ROOT).as_posix()
    require(trust == git(ROOT, 'show', COMMIT + ':' + trust_path), 'active_release_trust_changed')
    require(read_origin() == ORIGIN_BYTES)
    signed = verify_gate(ORIGIN / 'gate', TRUSTED_VM_PUBLIC_KEY, PROFILE, allow_expired=True,
                         allow_historical_runner=True, accepted_schemas=frozenset({2}))
    require(exact(signed, decode_object(ORIGIN_BYTES['gate/gate.json']))
            and read_origin() == ORIGIN_BYTES and read_pinned(TRUSTED_VM_PUBLIC_KEY) == trust)


def validate_meta(metadata):
    require(PIN is not None and exact(metadata.get('active_app'), PIN['active_app'])
            and exact(metadata.get('production_identity'), PIN))
    require(metadata['images'][0]['role'] == 'app' and metadata['images'][0]['image_id'] == IMAGE)


def validate_evidence(read, manifest=None, request=None):
    intent = read('drill-intent.json')
    require(intent['base_commit'] == COMMIT and intent['production_current_image_id'] == IMAGE)
    validate_meta(read('source/source-metadata.json'))
    upload = read('source/vm-upload-receipt.json')
    require(exact(upload['active_app'], PIN['active_app']))
    for row in (intent, read('phase-sources.json'), read('capture-completed.json'), upload,
                read('source/download-receipt.json'), read('source/export-receipt.json')):
        require(exact(row.get('production_identity'), PIN))
    for name in ('capture-capacity-preflight.json', 'capture-execution.json'):
        require(exact(json.loads(read(name)['production_identity']), PIN))
    if manifest is not None:
        require(exact(manifest['active_app'], PIN['active_app']) and manifest['pre_image_id'] == IMAGE)
    if request is not None:
        context = request['drill_context']
        require(context['commit_sha'] == COMMIT and type(context['profile']) is int and context['profile'] == int(PROFILE)
                and context['version'] == VERSION and context['candidate_image_id'] == IMAGE)
    return True


REMOTE = f'RELEASE_ID={RELEASE_ID!r}\nIMAGE={IMAGE!r}\nFORMAT={FORMAT!r}\nPIN={PIN!r}\n' + r'''
import hashlib, json, os, re, stat, subprocess
from pathlib import Path

def check(ok):
    if not ok:
        raise RuntimeError('active_source_changed')

def slot_bytes():
    path = Path('/opt/sub2api/active-app')
    check(path.resolve(strict=True) == path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as data:
        info = os.fstat(data.fileno())
        check(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
              and info.st_nlink == 1 and info.st_uid == info.st_gid == 0 and 0 < info.st_size <= 4096)
        raw = data.read(info.st_size + 1)
        check(len(raw) == info.st_size and os.path.samestat(info, path.lstat()))
        return raw

def observe():
    raw = slot_bytes()
    rows = [line.split('=', 1) for line in raw.decode('ascii').splitlines()]
    check(len(rows) == 5 and all(len(row) == 2 for row in rows))
    slot = dict(rows)
    check(set(slot) == {'container', 'port', 'image_id', 'release_id', 'instance_id'})
    check(slot.pop('image_id') == IMAGE and slot['release_id'] == RELEASE_ID)
    check(slot['port'] in ('18080', '18081') and re.fullmatch('[A-Za-z0-9_.-]{1,80}', slot['container'])
          and re.fullmatch('[A-Za-z0-9_.-]{1,128}', slot['instance_id']))
    slot['port'] = int(slot['port'])
    result = json.loads(subprocess.check_output(['docker', 'container', 'inspect', '--format', FORMAT, '--', slot['container']],
                                               timeout=15, stderr=subprocess.DEVNULL))
    check(isinstance(result, list) and len(result) == 4 and result[0] == '/' + slot['container']
          and result[1] == IMAGE and result[2] is True and result[3] == 'SUB2API_INSTANCE_ID=' + slot['instance_id'])
    check(slot_bytes() == raw)
    binding = {'active_app': slot, 'slot_sha256': hashlib.sha256(raw).hexdigest(),
               'docker_instance_id': slot['instance_id'], 'image_id': IMAGE}
    check(PIN is None or binding == PIN)
    return binding
'''
OUTPUT = "print('production_identity='+json.dumps(observe(),sort_keys=True,separators=(',',':')))\n"


def guard(record=False):
    require(PIN is not None)
    return "python3 -X utf8 -I -S -B - <<'FULL_DR_ACTIVE_IDENTITY'\n" + REMOTE + (OUTPUT if record else 'observe()\n') + "FULL_DR_ACTIVE_IDENTITY\n"


def confirm(ssh):
    result = ssh.run_with_input('racknerd', 'python3 -X utf8 -I -S -B -', {'production_identity'},
                                (REMOTE + OUTPUT).encode(), timeout=45)
    require(set(result.values) == {'production_identity'})
    observed = validate_pin(json.loads(result.values['production_identity']))
    require(PIN is None or exact(observed, PIN))
    return observed

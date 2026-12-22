"""Exercise the Guest's captured managed-slot cold-start inputs."""
import os
from pathlib import Path
import shutil
import stat
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from release import full_recovery_guest as guest

ASSETS = Path(__file__).resolve().parents[2] / "maintenance/release"
OLD = "298-" + "a" * 12 + "-1000-" + "b" * 8
NEW = "301-" + "c" * 12 + "-2000-" + "d" * 8
IMAGE = "sha256:" + "e" * 64
NAMES = {"start.sh", "instance", "image"}


def bash_path(path):
    path = Path(path)
    return f"/{path.drive[0].lower()}/{path.as_posix()[3:]}" if os.name == "nt" else str(path)


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    binary = Path("C:/Program Files/Git/bin/bash.exe") if os.name == "nt" else None
    bash = str(binary) if binary and binary.is_file() else shutil.which("bash")
    if not bash:
        pytest.skip("Bash is unavailable")

    root = tmp_path.resolve()
    inventory = root / "inventory"
    source = inventory / "metadata/restart-input"
    source.mkdir(parents=True)
    source.chmod(0o755)
    deploy = root / "opt/sub2api"
    releases = deploy / "releases"
    (releases / NEW).mkdir(parents=True)
    raw = root / "diagnostic"
    env = dict(os.environ)
    run = guest.command
    observed = []

    def check(argv, output, env=None):
        _, flag, script, label, validator, directory, instance, image = argv
        assert flag == "-c" and label == "guest-restart-input"
        assert 'bg_restart_files "$2" "$3" "$4"' in script
        assert Path(validator) == ASSETS / "rollback-input.sh"
        # Windows cannot faithfully represent Unix permissions. Exercise the
        # installed comparison helper with native Bash realpath, id and cmp;
        # its Unix mode metadata comes from the permissions fixture.
        if os.name == "nt":
            script = """stat() {
  case "$2" in
    '%u:%a') printf '%s:755\\n' "$(id -u)";;
    '%u:%a:%h') printf '%s:444:1\\n' "$(id -u)";;
    *) command stat "$@";;
  esac
}
""" + script
        observed.append((Path(directory), instance, image))
        return run([bash, flag, script, label, bash_path(validator), bash_path(directory), instance, image], output, env)

    monkeypatch.setattr(guest, "command", check)

    # Simulate root ownership on unprivileged local runners and retain real
    # type, link count, canonical paths and file reads throughout the test.
    if os.name == "nt" or os.geteuid() != 0:
        real_lstat, real_chmod = Path.lstat, Path.chmod
        modes = {source: 0o755}

        def portable_lstat(path):
            value = real_lstat(path)
            if not path.is_relative_to(root):
                return value
            fields = list(value)
            if stat.S_ISREG(value.st_mode) or stat.S_ISDIR(value.st_mode):
                fields[0] = stat.S_IFMT(value.st_mode) | modes.get(path, 0o700 if stat.S_ISDIR(value.st_mode) else 0o600)
            fields[4] = fields[5] = 0
            return os.stat_result(fields)

        def portable_chmod(path, mode):
            real_chmod(path, mode)
            modes[path] = mode

        monkeypatch.setattr(Path, "lstat", portable_lstat)
        monkeypatch.setattr(Path, "chmod", portable_chmod)

    expected = run([bash, "-c", 'set -e; source "$1"; bg_restart_script', "expected",
                    bash_path(ASSETS / "rollback-input.sh")], raw, env)
    for name, data in {"start.sh": expected, "instance": (OLD + "-active\n").encode(),
                       "image": (IMAGE + "\n").encode()}.items():
        path = source / name
        path.write_bytes(data)
        path.chmod(0o444)

    manifest = {"release_id": NEW, "pre_image_id": IMAGE,
                "active_app": {"release_id": OLD, "instance_id": OLD + "-active",
                               "container": "sub2api", "port": 18080}}

    def install():
        guest.prepare_restart_input(manifest, inventory, releases, ASSETS, env, raw)

    return root, inventory, source, releases, manifest, raw, env, observed, install


@pytest.mark.parametrize("postrelease", (False, True))
def test_restores_exact_inputs_under_running_release(scenario, postrelease):
    _, _, source, releases, manifest, _, _, observed, install = scenario
    owner = releases / OLD
    if postrelease:
        manifest["release_id"] = OLD
        (owner / "recovery-helpers").mkdir(parents=True)
    install()
    target = owner / "restart-input"
    assert {p.name for p in target.iterdir()} == NAMES
    for name in NAMES:
        assert (target / name).read_bytes() == (source / name).read_bytes()
        assert not (target / name).samefile(source / name)
        assert stat.S_IMODE((target / name).lstat().st_mode) == 0o444
    assert stat.S_IMODE(target.lstat().st_mode) == 0o755
    assert observed == [(source, OLD + "-active", IMAGE), (target, OLD + "-active", IMAGE)]
    assert not (releases / NEW / "restart-input").exists()
    if postrelease:
        assert (owner / "recovery-helpers").is_dir()


def test_uses_historical_candidate_slot_suffix(scenario):
    _, _, source, releases, manifest, _, _, observed, install = scenario
    slot = manifest["active_app"]
    slot.update(container="sub2api-candidate-" + OLD, instance_id=OLD + "-candidate")
    path = source / "instance"
    path.chmod(0o600)
    path.write_bytes((OLD + "-candidate\n").encode())
    path.chmod(0o444)
    install()
    assert observed[-1] == (releases / OLD / "restart-input", OLD + "-candidate", IMAGE)


def test_unmanaged_legacy_archive_remains_accepted(scenario):
    _, _, source, releases, manifest, _, _, observed, install = scenario
    archived = source.with_name("archived-test-fixture")
    source.rename(archived)
    legacy = "296" + OLD[3:]
    manifest["active_app"].update(release_id=legacy, instance_id=legacy + "-active")
    install()
    assert not observed and not (releases / legacy).exists()


def test_legacy_archive_rejects_unexpected_restart_input(scenario):
    _, _, _, _, manifest, _, _, _, install = scenario
    legacy = "296" + OLD[3:]
    manifest["active_app"].update(release_id=legacy, instance_id=legacy + "-active")
    with pytest.raises(guest.GuestPreparationBlocked, match="unexpected Guest restart input"):
        install()


@pytest.mark.parametrize("fault", ("missing", "extra", "active", "successor", "wrong-directory-mode",
                                  "wrong-file-mode", "linked-file", "nested-directory"))
def test_rejects_missing_or_unsafe_input_before_destination(scenario, fault):
    _, _, source, releases, _, _, _, observed, install = scenario
    if fault == "missing":
        source.rename(source.with_name("absent"))
    elif fault == "wrong-directory-mode":
        source.chmod(0o777)
    elif fault == "wrong-file-mode":
        (source / "image").chmod(0o600)
    elif fault == "linked-file":
        original = source / "image"
        elsewhere = source.parent / "other-image"
        original.rename(elsewhere)
        os.link(elsewhere, original)
    elif fault == "nested-directory":
        original = source / "image"
        original.rename(source.parent / "image")
        original.mkdir()
    else:
        (source / fault).mkdir()
    with pytest.raises(guest.GuestPreparationBlocked):
        install()
    assert not observed and not (releases / OLD).exists()


@pytest.mark.parametrize("name", tuple(sorted(NAMES)))
def test_rejects_corrupted_contents_with_native_validator(scenario, name):
    root, _, source, releases, _, _, _, observed, install = scenario
    corrupted = source / name
    corrupted.chmod(0o600)
    corrupted.write_bytes(f'touch "{bash_path(root / "archive-script-executed")}"\n'.encode())
    corrupted.chmod(0o444)
    with pytest.raises(guest.GuestPreparationBlocked, match="owned Guest preparation command failed"):
        install()
    assert observed == [(source, OLD + "-active", IMAGE)]
    assert not (releases / OLD).exists()
    assert not (root / "archive-script-executed").exists()


@pytest.mark.parametrize("owner,instance,container", (
    (OLD, OLD + "-candidate", "sub2api"),
    (OLD, OLD + "-active", "sub2api-candidate-" + OLD),
    ("298-../../bad", OLD + "-active", "sub2api"),
    (OLD, NEW + "-active", "sub2api"),
))
def test_rejects_unbound_slot(scenario, owner, instance, container):
    _, _, _, releases, manifest, _, _, observed, install = scenario
    manifest["active_app"].update(release_id=owner, instance_id=instance, container=container)
    with pytest.raises(guest.GuestPreparationBlocked, match="restart release|restart slot identity"):
        install()
    assert not observed and not (releases / OLD).exists()


@pytest.mark.parametrize("postrelease", (False, True))
def test_refuses_preexisting_owner_or_restart_destination(scenario, postrelease):
    _, _, _, releases, manifest, _, _, _, install = scenario
    owner = releases / OLD
    owner.mkdir()
    marker = owner / "restart-input"
    marker.write_bytes(b"existing protected output")
    if postrelease:
        manifest["release_id"] = OLD
    with pytest.raises(guest.GuestPreparationBlocked, match="already exists"):
        install()
    assert marker.read_bytes() == b"existing protected output"


def test_prepare_source_stages_old_mount_before_copying_archived_compose(scenario, monkeypatch):
    root, inventory, _, releases, manifest, raw, env, observed, _ = scenario
    deploy = releases.parent
    monkeypatch.setattr(guest, "Path", lambda value: deploy if value == "/opt/sub2api" else Path(value))
    target = releases / OLD / "restart-input"

    # Stop at the first existing configuration collision, after the actual
    # restart preparation through prepare_source and before service startup.
    archive = inventory / "config/app"
    archive.mkdir(parents=True)
    (archive / "compose.yml").write_bytes(b"new config")
    (deploy / "compose.yml").write_bytes(b"existing config")
    with pytest.raises(guest.GuestPreparationBlocked, match="deployment input already exists"):
        guest.prepare_source(manifest, {}, inventory, {}, ASSETS, env, raw, stage=lambda _: None)
    assert observed[-1] == (target, OLD + "-active", IMAGE)
    assert (target / "image").read_bytes() == (IMAGE + "\n").encode()
    assert (root / "opt/sub2api/compose.yml").read_bytes() == b"existing config"

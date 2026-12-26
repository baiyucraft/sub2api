from __future__ import annotations

import errno
import hashlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from release import full_recovery_drill as drill


linux_root = pytest.mark.skipif(
    sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="requires Linux root and real private temporary files",
)


def test_compaction_only_selects_the_authorized_pre_gate_guest_input():
    legacy = {"artifact_path": str(drill.GUEST_INPUT)}
    cfg = {**legacy, "guest_restore_capacity": {"policy": drill.TEMPORARY_STORAGE_POLICY}}
    approval = {"intended_use": "offline-full-dr-only"}
    assert drill.compact_guest_storage(cfg, approval)
    assert not drill.compact_guest_storage(legacy, approval)
    assert not drill.compact_guest_storage(cfg, {"intended_use": "production"})
    assert not drill.compact_guest_storage({**cfg, "artifact_path": "/different/backup.age"}, approval)
    assert not drill.compact_guest_storage({**cfg, "postrelease_candidate": {}}, approval)


def test_restore_keeps_formal_checkpoints_and_reads_inventory_before_removal():
    source = Path(drill.__file__).read_text(encoding="utf-8").split("def guest_run():", 1)[1]
    prepare = source.index("guest_api.prepare_source")
    observe = source.index('counts_before=canonical_rowcounts')
    remove = source.index('remove_guest_inventory(out, inventory_identity, storage["ciphertext"])')
    capacity = source.index('storage.update(guest_restore_capacity(state')
    receipt = source.index('private_write(out / "guest-temporary-storage.json"')
    pg = source.index('invoke("restore.sh","postgres_restored")')
    redis = source.index('invoke("restore.sh","redis_restored")')
    app = source.index("invoke('restore.sh','app_healthy')")
    finish = source.index('invoke("recovery-finish.sh","backup_units_restored")')
    assert prepare < observe < remove < capacity < receipt < pg < redis < app < finish
    assert 'code==79' in source and 'completed restore live re-verification failed' in source


def test_guest_restore_capacity_checks_current_allocation_and_exact_floor(monkeypatch, tmp_path):
    capacity = {"allocation_unit": 4096, "required_free_bytes": 16 * 4096}
    fs = SimpleNamespace(f_frsize=4096, f_bavail=16)
    monkeypatch.setattr(drill.os, "statvfs", lambda path: fs, raising=False)
    result = drill.guest_restore_capacity(tmp_path, capacity)
    assert result["state_free_bytes_before_restore"] == result["state_required_bytes_before_restore"]
    fs.f_bavail -= 1
    with pytest.raises(drill.FullDrillBlocked, match="capacity before restore"):
        drill.guest_restore_capacity(tmp_path, capacity)
    fs.f_frsize = 8192
    with pytest.raises(drill.FullDrillBlocked, match="capacity before restore"):
        drill.guest_restore_capacity(tmp_path, capacity)


@pytest.fixture
def ciphertext(tmp_path, monkeypatch):
    incoming, state, outer = (tmp_path / name for name in ("incoming", "state", "outer"))
    for path in (incoming, state, outer):
        path.mkdir(mode=0o700)
    asset = incoming / "artifact.tar.age"
    data = b"guest ciphertext fixture"
    asset.write_bytes(data)
    asset.chmod(0o400)
    outer_asset = outer / asset.name
    outer_asset.write_bytes(data)
    monkeypatch.setattr(drill, "GUEST_INPUT", asset)
    expected = {"artifact_bytes": len(data), "artifact_sha256": hashlib.sha256(data).hexdigest()}
    return asset, state, outer_asset, expected


@linux_root
def test_kernel_move_preserves_inode_and_external_copy(ciphertext):
    source, state, outside, expected = ciphertext
    old = source.stat()
    measurement = drill.move_guest_ciphertext(source, state, expected)
    final = state / "recovery-point.age"
    assert not source.exists() and outside.read_bytes() == final.read_bytes()
    assert final.stat().st_ino == old.st_ino == measurement["destination_inode"]
    assert final.stat().st_nlink == 1 and measurement["parents_synced"]
    assert (state / "recovery-point.age.sha256").read_text() == f"{expected['artifact_sha256']}  recovery-point.age\n"
    with pytest.raises(FileNotFoundError):
        drill.move_guest_ciphertext(source, state, expected)


@linux_root
@pytest.mark.parametrize("failure", ["existing", "symlink", "hardlink", "different_mount", "wrong_digest"])
def test_ciphertext_move_rejects_without_mutating_source(ciphertext, monkeypatch, failure):
    source, state, outside, expected = ciphertext
    target = state / "recovery-point.age"
    original = source.read_bytes()
    error = drill.FullDrillBlocked
    if failure == "existing":
        target.write_bytes(b"existing destination")
        error = FileExistsError
    elif failure == "symlink":
        source.unlink()
        source.symlink_to(outside)
        error = OSError
    elif failure == "hardlink":
        os.link(source, source.with_name("extra"))
    elif failure == "different_mount":
        identifiers = iter((11, 12))
        monkeypatch.setattr(drill, "mount_id", lambda fd: next(identifiers))
    else:
        expected["artifact_sha256"] = "a" * 64
    with pytest.raises(error):
        drill.move_guest_ciphertext(source, state, expected)
    assert source.read_bytes() == outside.read_bytes() == original
    if failure == "existing":
        assert target.read_bytes() == b"existing destination"
    else:
        assert not target.exists()


@linux_root
def test_ciphertext_move_interruption_preserves_moved_bytes_without_receipt(ciphertext, monkeypatch):
    source, state, outside, expected = ciphertext

    def interrupted(*args):
        raise OSError(errno.EIO, "fixture interruption")

    monkeypatch.setattr(drill, "private_write", interrupted)
    with pytest.raises(OSError, match="interruption"):
        drill.move_guest_ciphertext(source, state, expected)
    assert not source.exists()
    assert (state / "recovery-point.age").read_bytes() == outside.read_bytes()
    assert not (state / "recovery-point.age.sha256").exists()


@linux_root
@pytest.mark.parametrize("change", ["mode", "digest"])
def test_postmove_drift_preserves_bytes_and_never_emits_sidecar(ciphertext, monkeypatch, change):
    source, state, outside, expected = ciphertext
    original_move = drill.rename_exclusive
    original = source.stat()

    def mutate_after_move(*args):
        original_move(*args)
        moved = state / "recovery-point.age"
        if change == "mode":
            moved.chmod(0o644)
        else:
            moved.chmod(0o600)
            moved.write_bytes(b"x" * original.st_size)
            moved.chmod(0o400)
            os.utime(moved, ns=(original.st_atime_ns, original.st_mtime_ns))

    monkeypatch.setattr(drill, "rename_exclusive", mutate_after_move)
    with pytest.raises(drill.FullDrillBlocked, match="differs"):
        drill.move_guest_ciphertext(source, state, expected)
    assert (state / "recovery-point.age").stat().st_ino == original.st_ino
    assert hashlib.sha256(outside.read_bytes()).hexdigest() == expected["artifact_sha256"]
    assert not (state / "recovery-point.age.sha256").exists()


@linux_root
def test_guest_inventory_cleanup_rejects_replacement_and_preserves_other_paths(tmp_path):
    out = tmp_path / "out"
    inventory = out / "source-inventory"
    out.mkdir(mode=0o700)
    inventory.mkdir(mode=0o700)
    original = inventory.stat()
    inventory.rename(out / "prior-inventory")
    inventory.mkdir(mode=0o700)
    data = inventory / "file"
    data.write_bytes(b"temporary extracted file")
    with drill.private_directory_fd(out) as parent:
        storage = {"device": out.stat().st_dev, "mount_id": drill.mount_id(parent)}
    with pytest.raises(drill.FullDrillBlocked, match="identity changed"):
        drill.remove_guest_inventory(out, original, storage)
    with pytest.raises(drill.FullDrillBlocked, match="different mounts"):
        drill.remove_guest_inventory(out, inventory.stat(), {**storage, "mount_id": storage["mount_id"] + 1})
    assert data.exists()
    os.link(data, out / "extra")
    with pytest.raises(drill.FullDrillBlocked, match="unsafe entry"):
        drill.remove_guest_inventory(out, inventory.stat(), storage)
    (out / "extra").unlink()
    assert data.exists()
    observed = drill.remove_guest_inventory(out, inventory.stat(), storage)
    assert observed["absent"] and observed["parent_synced"] and observed["file_count"] == 1
    assert not inventory.exists() and (out / "prior-inventory").is_dir()

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "release" / "production-capture-clean.py"
SPEC = importlib.util.spec_from_file_location("production_capture_clean", SCRIPT)
cleaner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleaner)


CAPTURE = "full-dr-capture.aBCd1234"
ARCHIVE = CAPTURE + "/sub2api-20261107T033520Z.tar.age"
MIRROR = CAPTURE + "/source-transfer-current/app.tar"
LEGACY_CAPTURE = "fullcapture270.XyZa4321"


def evidence(name, data=b"staged copy"):
    return {
        "path": cleaner.RELEASES.as_posix() + "/" + name,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def manifest(tmp_path, *rows):
    path = tmp_path / "manifest.jsonl"
    path.write_bytes(b"".join(json.dumps(row).encode("ascii") + b"\n" for row in rows))
    return path


def test_plan_input_is_sorted_and_unique(tmp_path):
    legacy = MIRROR.replace(CAPTURE, LEGACY_CAPTURE)
    rows = [evidence(ARCHIVE), evidence(MIRROR), evidence(legacy)]
    assert cleaner.read_rows(manifest(tmp_path, *reversed(rows)), "plan") == sorted(rows, key=lambda row: row["path"])
    with pytest.raises(cleaner.CaptureError, match="duplicate_capture_path"):
        cleaner.read_rows(manifest(tmp_path, rows[0], rows[0]), "plan")


def test_redacted_details_come_from_exact_verified_plan(tmp_path, monkeypatch, capsys):
    explicit = evidence(ARCHIVE)
    automatic = evidence(MIRROR)
    missing = evidence(MIRROR.replace(CAPTURE, LEGACY_CAPTURE))
    report = tmp_path / "details.jsonl"
    monkeypatch.setattr(cleaner, "scan_capture_files", lambda: ({automatic["path"]: automatic}, {"count": 2, "bytes": 22}))
    verified_rows = [explicit, automatic]
    monkeypatch.setattr(cleaner, "execute", lambda rows, mode: [row for row in rows if row in verified_rows])
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "plan", str(manifest(tmp_path, explicit, missing)), "--details", str(report)])
    cleaner.main()
    plan = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    details = [json.loads(line) for line in report.read_text().splitlines()]
    assert len(plan) == len(details) == 2
    for row, detail in zip(plan, details):
        assert detail == {
            "source": "explicit" if row == explicit else "discovered",
            "kind": "encrypted" if row == explicit else "app",
            "path_sha256": hashlib.sha256(row["path"].encode()).hexdigest(),
            "sha256": row["sha256"],
            "bytes": row["bytes"],
        }


@pytest.mark.parametrize(
    "name",
    (
        "../backups/" + ARCHIVE,
        CAPTURE + "/../" + ARCHIVE,
        CAPTURE + "//sub2api-20261107T033520Z.tar.age",
        CAPTURE + "/source-transfer-current/extra.tar",
        CAPTURE + "/capture-receipt.json",
        CAPTURE + "/.consumed/candidate.tar.gz",
    ),
)
def test_plan_rejects_targets_outside_allowlist(tmp_path, name):
    with pytest.raises(cleaner.CaptureError, match="unsafe_capture_path"):
        cleaner.read_rows(manifest(tmp_path, evidence(name)), "plan")


def test_apply_requires_complete_identity(tmp_path):
    row = dict(evidence(ARCHIVE), device=1, inode=1, mtime_ns=1, ctime_ns=1)
    assert cleaner.read_rows(manifest(tmp_path, row), "apply") == [row]
    del row["ctime_ns"]
    with pytest.raises(cleaner.CaptureError, match="invalid_capture_fields"):
        cleaner.read_rows(manifest(tmp_path, row), "apply")


def test_empty_scope_has_no_filesystem_requirements(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cleaner, "RELEASES", tmp_path / "nonexistent")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "apply", str(manifest(tmp_path))])
    cleaner.main()
    assert capsys.readouterr().out == "0 0\n"


def test_malformed_manifest_diagnostics_withhold_input(tmp_path, monkeypatch, capsys):
    path = tmp_path / "manifest.jsonl"
    path.write_bytes(b'{"example": unsupported_text}\n')
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "plan", str(path)])
    with pytest.raises(SystemExit, match="1"):
        cleaner.main()
    assert capsys.readouterr().err == "invalid_capture_manifest\n"


@pytest.fixture
def proc_tree(tmp_path, monkeypatch):
    host = tmp_path / "self"
    worker = tmp_path / "321"
    host.mkdir()
    worker.mkdir()
    (worker / "fd").mkdir()
    mount = "1 0 8:2 / / rw - ext4 /dev/sda2 rw\n"
    (host / "mountinfo").write_text(mount)
    (worker / "mountinfo").write_text(mount)
    (worker / "maps").touch()
    monkeypatch.setattr(cleaner, "PROC", tmp_path)
    monkeypatch.setattr(cleaner.os, "makedev", lambda major, minor: (major, minor), raising=False)
    monkeypatch.setattr(cleaner.os, "readlink", lambda path: "mnt:[12345]")
    return worker


def test_rejects_bind_mount_with_different_mountpoint(proc_tree):
    root = Path("/opt/sub2api/releases") / CAPTURE
    with (proc_tree / "mountinfo").open("a") as stream:
        stream.write(f"2 1 8:2 {root.as_posix()}/source-transfer-current /elsewhere rw - ext4 /dev/sda2 rw\n")
    with pytest.raises(cleaner.CaptureError, match="capture_mount_in_use"):
        cleaner.verify_references({root}, set())


def test_rejects_open_file_by_inode(proc_tree, monkeypatch):
    descriptor = proc_tree / "fd" / "4"
    descriptor.touch()
    original_stat = Path.stat

    def fake_stat(path, *args, **kwargs):
        if path == descriptor:
            return SimpleNamespace(st_dev=(8, 2), st_ino=456)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    with pytest.raises(cleaner.CaptureError, match="capture_file_open"):
        cleaner.verify_references({Path("/opt/sub2api/releases") / CAPTURE}, {((8, 2), 456)})


def test_rejects_memory_mapping_after_descriptor_closes(proc_tree):
    (proc_tree / "maps").write_text("7f80-7fa0 r--p 0000000 08:02 456 /elsewhere/app.tar\n")
    with pytest.raises(cleaner.CaptureError, match="capture_file_mapped"):
        cleaner.verify_references({Path("/opt/sub2api/releases") / CAPTURE}, {((8, 2), 456)})


@pytest.fixture
def staging(tmp_path, monkeypatch):
    if sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("production helper requires Linux root directory and inode checks")
    monkeypatch.setattr(cleaner, "RELEASES", tmp_path)
    monkeypatch.setattr(cleaner, "verify_references", lambda *_: None)
    archive = tmp_path / ARCHIVE
    mirror = tmp_path / MIRROR
    archive.parent.mkdir(mode=0o700)
    mirror.parent.mkdir(mode=0o700)
    archive.write_bytes(b"staged copy")
    mirror.write_bytes(b"staged copy")
    return archive, mirror


def test_rechecks_all_files_before_unlink(staging):
    archive, mirror = staging
    rows = [evidence(MIRROR), evidence(ARCHIVE)]
    approved = cleaner.execute(rows, "plan")
    assert archive.exists()
    assert mirror.exists()
    archive.write_bytes(b"changed")
    with pytest.raises(cleaner.CaptureError, match="capture_identity_changed"):
        cleaner.execute(approved, "apply")
    assert mirror.read_bytes() == b"staged copy"
    assert archive.read_bytes() == b"changed"


def test_rejects_same_size_wrong_content(staging):
    with pytest.raises(cleaner.CaptureError, match="capture_hash_changed"):
        cleaner.execute([evidence(ARCHIVE, b"wrong bytes")], "plan")


def test_unlinks_only_approved_files(staging):
    archive, mirror = staging
    receipt = archive.parent / "capture-receipt.json"
    receipt.write_bytes(b"saved evidence")
    rows = cleaner.execute([evidence(ARCHIVE), evidence(MIRROR)], "plan")
    assert cleaner.execute(rows, "apply") == rows
    assert not archive.exists()
    assert not mirror.exists()
    assert receipt.read_bytes() == b"saved evidence"


def test_new_plan_skips_staging_already_removed(staging):
    archive, mirror = staging
    rows = [evidence(ARCHIVE), evidence(MIRROR)]
    old_plan = cleaner.execute(rows, "plan")
    archive.unlink()
    with pytest.raises(FileNotFoundError):
        cleaner.execute(old_plan, "apply")
    assert mirror.exists()
    fresh_plan = cleaner.execute(rows, "plan")
    assert len(fresh_plan) == 1 and fresh_plan[0]["path"] == str(mirror)
    cleaner.execute(fresh_plan, "apply")
    assert cleaner.execute(rows, "plan") == []


def test_rejects_linked_staging_file(staging):
    archive, mirror = staging
    os.link(archive, mirror.parent / "other.tar")
    with pytest.raises(cleaner.CaptureError, match="unsafe_capture_file"):
        cleaner.execute([evidence(ARCHIVE)], "plan")


def test_rejects_linked_staging_directory(staging):
    _, mirror = staging
    other = mirror.parent.with_name("other")
    mirror.parent.rename(other)
    mirror.parent.symlink_to(other, target_is_directory=True)
    with pytest.raises(OSError):
        cleaner.execute([evidence(MIRROR)], "plan")


def test_default_plan_reports_and_cleans_modern_and_legacy_capture_exports(staging, monkeypatch, capsys):
    archive, mirror = staging
    old_mirror = cleaner.RELEASES / MIRROR.replace(CAPTURE, LEGACY_CAPTURE)
    old_mirror.parent.parent.mkdir(mode=0o700)
    old_mirror.parent.mkdir(mode=0o700)
    old_mirror.write_bytes(b"old image")
    old_archive = old_mirror.parent.parent / archive.name
    old_archive.write_bytes(b"old snapshot")
    incomplete = cleaner.RELEASES / "full-dr-capture.FaIL1111"
    incomplete.mkdir(mode=0o700)
    failed_mirror = incomplete / "source-transfer-current" / "redis.tar"
    failed_mirror.parent.mkdir(mode=0o700)
    failed_mirror.write_bytes(b"partial image export")
    (cleaner.RELEASES / "full-dr-capture.EmPt2222").mkdir(mode=0o700)
    (mirror.parent / "ignored.tar").write_bytes(b"unknown file")
    inventory = cleaner.RELEASES / "inventory.json"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "plan", str(manifest(cleaner.RELEASES)),
                                    "--inventory", str(inventory)])
    cleaner.main()
    verified = [json.loads(row) for row in capsys.readouterr().out.splitlines()]
    mirrors = [mirror, old_mirror, failed_mirror]
    assert [row["path"] for row in verified] == sorted(file.as_posix() for file in mirrors)
    assert json.loads(inventory.read_text()) == {
        "count": 5,
        "bytes": sum(file.stat().st_size for file in [archive, old_archive, *mirrors]),
    }
    assert all(file.is_file() for file in [archive, old_archive, *mirrors])
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "apply", str(manifest(cleaner.RELEASES, *verified))])
    cleaner.main()
    assert all(not file.exists() for file in mirrors)
    assert archive.is_file()
    assert old_archive.is_file()


def test_session_and_automatic_candidates_use_one_row_and_keep_evidence(staging, monkeypatch, capsys):
    archive, mirror = staging
    rows = [evidence(ARCHIVE), evidence(MIRROR)]
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "plan", str(manifest(cleaner.RELEASES, *rows))])
    cleaner.main()
    assert len(capsys.readouterr().out.splitlines()) == 2
    mirror.write_bytes(b"wrong bytes")
    with pytest.raises(SystemExit, match="1"):
        cleaner.main()
    assert capsys.readouterr().err == "capture_hash_changed\n"
    assert archive.is_file()
    assert mirror.is_file()


def test_default_scan_retains_hardlinked_images_and_ignores_symlinks(staging):
    archive, mirror = staging
    os.link(mirror, mirror.parent / "other.tar")
    (mirror.parent / "redis.tar").symlink_to(mirror)
    (cleaner.RELEASES / LEGACY_CAPTURE).symlink_to(archive.parent, target_is_directory=True)
    candidates, inventory = cleaner.scan_capture_files()
    assert candidates == {}
    assert inventory == {"count": 2, "bytes": archive.stat().st_size + mirror.stat().st_size}


def test_default_candidate_rechecks_identity_discovered_by_scan(staging):
    _, mirror = staging
    candidates, _ = cleaner.scan_capture_files()
    assert set(candidates) == {mirror.as_posix()}
    scanned_mtime_ns = candidates[mirror.as_posix()]["mtime_ns"]
    mirror.write_bytes(b"wrong bytes")
    os.utime(mirror, ns=(mirror.stat().st_atime_ns, scanned_mtime_ns - 10_000_000_000))
    assert mirror.stat().st_mtime_ns != scanned_mtime_ns
    with pytest.raises(cleaner.CaptureError, match="capture_identity_changed"):
        cleaner.execute(list(candidates.values()), "plan")
    assert mirror.is_file()

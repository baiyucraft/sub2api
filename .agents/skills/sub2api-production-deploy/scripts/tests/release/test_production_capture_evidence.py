from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from release import production_capture_evidence as evidence


def write_json(path, document):
    path.write_text(json.dumps(document), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def session(tmp_path, monkeypatch):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    capture_dir = "/opt/sub2api/releases/full-dr-capture.A1b2C3d4"
    image = "sha256:" + "a" * 64
    release = "290-cccccccccccc-1-deadbeef"
    drill = "full-dr-5c7553a6-32a6-4e36-a531-3af6994a9e1b"
    bundle = "b" * 64
    uploaded = []
    for filename in ("artifact.tar.age", "app.tar", "postgres.tar", "redis.tar"):
        data = filename.encode()
        (source_dir / filename).write_bytes(data)
        uploaded.append({"name": filename, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    artifact = {"artifact_bytes": uploaded[0]["bytes"], "artifact_sha256": uploaded[0]["sha256"]}
    source = dict(artifact, release_id=release, pre_image_id=image, recovery_point_sha256="d" * 64)
    envelope = {"payload": {"source": source, "recovery_helper_bundle_sha256": bundle}}
    file_sha = write_json(tmp_path / "full-recovery-evidence.json", envelope)
    report = {"mode": "full"}
    write_json(tmp_path / "classification.json", report)
    proof = SimpleNamespace(drill_id=drill, target_commit="c" * 40, evidence_sha256="e" * 64)

    def verify(actual, *, workspace, report, allow_expired):
        assert actual == envelope and workspace == evidence.WORKSPACE
        assert report == {"mode": "full"} and allow_expired is True
        return proof

    monkeypatch.setattr(evidence, "verify_full_recovery_evidence", verify)
    write_json(tmp_path / "signed-verification.json", {
        "schema": 1, "status": "verified", "full_recovery_signed": "true", "drill_id": drill,
        "target_commit": proof.target_commit, "bundle_sha256": bundle,
        "evidence_sha256": proof.evidence_sha256, "file_sha256": file_sha,
    })
    write_json(tmp_path / "locks-status.json", {
        "schema": 1, "status": "released", "drill_id": drill, "canonical_vm_guard": True,
        "global_release_lock": True, "remote_unit_lock": True, "remote_vm_gate_lock": True,
    })
    write_json(tmp_path / "capture-completed.json", {
        **artifact, "schema": 1, "drill_id": drill, "release_id": release, "production_switch_performed": False,
        "capture_remote_dir": capture_dir, "artifact_path": capture_dir + "/sub2api-20261107T033520Z.tar.age",
    })
    receipt_sha = write_json(source_dir / "capture-receipt.json", {
        "schema": 1, "kind": "encrypted-production-baseline-capture", "capture_purpose": "pre_gate",
        **source, "pre_switch_image_id": image,
    })
    write_json(source_dir / "download-receipt.json", {**artifact, "capture_receipt_sha256": receipt_sha})
    export_dir = capture_dir + "/source-transfer-current"
    records = [{
        "path": export_dir + "/" + entry["name"], "sha256": entry["sha256"], "bytes": entry["bytes"],
    } for entry in uploaded[1:]]
    write_json(source_dir / "export-receipt.json", {
        "export_dir": export_dir,
        "records": [{
            "role": row["path"].rsplit("/", 1)[1].removesuffix(".tar"), "remote_path": row["path"],
            "bytes": row["bytes"], "sha256": row["sha256"], "image_id": image,
        } for row in records],
    })
    write_json(source_dir / "vm-upload-receipt.json", {"files": uploaded})
    records.append({
        "path": capture_dir + "/sub2api-20261107T033520Z.tar.age",
        "bytes": artifact["artifact_bytes"], "sha256": artifact["artifact_sha256"],
    })
    return tmp_path, records


def test_verified_copies_return_only_exact_cleanup_candidates(session):
    directory, rows = session
    assert evidence.load_capture_candidates([directory]) == rows


def test_duplicate_capture_scope_is_rejected(session):
    directory, _ = session
    with pytest.raises(RuntimeError, match="duplicate capture directory"):
        evidence.load_capture_candidates([directory, directory])


@pytest.mark.parametrize(("file", "field", "value", "reason"), [
    ("locks-status.json", "status", "active", "lock release"),
    ("signed-verification.json", "file_sha256", "f" * 64, "signed verification receipt"),
    ("capture-completed.json", "artifact_path", "/opt/sub2api/releases/not-capture.tar.age", "unsafe capture path"),
    ("source/download-receipt.json", "capture_receipt_sha256", "f" * 64, "archive evidence"),
])
def test_drifted_receipts_are_rejected(session, file, field, value, reason):
    directory, _ = session
    path = directory / file
    document = json.loads(path.read_text(encoding="utf-8"))
    document[field] = value
    write_json(path, document)
    with pytest.raises(RuntimeError, match=reason):
        evidence.load_capture_candidates([directory])


def test_changed_copy_is_rejected_even_when_the_size_matches(session):
    directory, _ = session
    (directory / "source" / "postgres.tar").write_bytes(b"x" * len("postgres.tar"))
    with pytest.raises(RuntimeError, match="retained copy size or checksum differs"):
        evidence.load_capture_candidates([directory])

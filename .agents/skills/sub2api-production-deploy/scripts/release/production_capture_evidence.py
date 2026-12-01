"""Authorize cleanup candidates from completed Full DR captures and retained copies."""
from __future__ import annotations

from collections.abc import Sequence
import hashlib
import os
from pathlib import Path
import re
import stat

from .atomic import hash_replaceable_file
from .paths import WORKSPACE
from .recovery_evidence import (
    MAX_EVIDENCE_BYTES,
    integer,
    read_regular_bytes,
    sha,
    strict_json,
    verify_full_recovery_evidence,
)


CAPTURE_DIR = re.compile(r"/opt/sub2api/releases/full-dr-capture\.[A-Za-z0-9]{8}")
ARCHIVE = re.compile(r"sub2api-[0-9]{8}T[0-9]{6}Z\.tar\.age")
ROLES = ("app", "postgres", "redis")


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise RuntimeError("production capture cleanup rejected: " + reason)


def read_document(path: Path) -> dict:
    return strict_json(read_regular_bytes(path, maximum=MAX_EVIDENCE_BYTES))


def verify_copy(path: Path, size: int, checksum: str) -> None:
    def identity(info: os.stat_result) -> tuple[int, ...]:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    require(integer(size, 1) and sha(checksum), "invalid retained copy metadata")
    try:
        before = path.lstat()
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                and not getattr(before, "st_file_attributes", 0) & 0x400
                and path.resolve(strict=True) == path, "unsafe retained copy path")
        require(before.st_size == size and hash_replaceable_file(path, size) == checksum
                and identity(path.lstat()) == identity(before), "retained copy size or checksum differs")
    except (OSError, ValueError) as error:
        raise RuntimeError("production capture cleanup rejected: retained copy unavailable") from error


def load_session(session: Path) -> list[dict]:
    session = session.absolute()
    source_dir = session / "source"
    envelope_bytes = read_regular_bytes(session / "full-recovery-evidence.json", maximum=MAX_EVIDENCE_BYTES)
    envelope = strict_json(envelope_bytes)
    verification = verify_full_recovery_evidence(
        envelope,
        workspace=WORKSPACE,
        report=read_document(session / "classification.json"),
        allow_expired=True,
    )
    payload = envelope["payload"]
    source = payload["source"]
    signed = read_document(session / "signed-verification.json")
    require(
        signed.get("schema") == 1
        and signed.get("status") == "verified"
        and (signed.get("full_recovery_signed") is True or signed.get("full_recovery_signed") == "true")
        and signed.get("drill_id") == verification.drill_id
        and signed.get("target_commit") == verification.target_commit
        and signed.get("bundle_sha256") == payload["recovery_helper_bundle_sha256"]
        and signed.get("evidence_sha256") == verification.evidence_sha256
        and signed.get("file_sha256") == hashlib.sha256(envelope_bytes).hexdigest(),
        "signed verification receipt differs",
    )
    locks = read_document(session / "locks-status.json")
    require(locks.get("schema") == 1 and locks.get("status") == "released"
            and locks.get("drill_id") == verification.drill_id
            and all(locks.get(key) is True for key in (
                "canonical_vm_guard", "global_release_lock", "remote_unit_lock", "remote_vm_gate_lock",
            )), "completed lock release receipt required")

    capture = read_document(session / "capture-completed.json")
    require(capture.get("schema") == 1 and capture.get("drill_id") == verification.drill_id
            and capture.get("release_id") == source["release_id"]
            and capture.get("production_switch_performed") is False, "completed capture receipt differs")
    capture_dir = capture.get("capture_remote_dir")
    archive_path = capture.get("artifact_path")
    require(isinstance(capture_dir, str) and CAPTURE_DIR.fullmatch(capture_dir)
            and isinstance(archive_path, str) and archive_path.startswith(capture_dir + "/")
            and ARCHIVE.fullmatch(archive_path[len(capture_dir) + 1:]), "unsafe capture path")

    receipt_bytes = read_regular_bytes(source_dir / "capture-receipt.json", maximum=MAX_EVIDENCE_BYTES)
    receipt = strict_json(receipt_bytes)
    download = read_document(source_dir / "download-receipt.json")
    require(receipt.get("schema") == 1 and receipt.get("kind") == "encrypted-production-baseline-capture"
            and receipt.get("capture_purpose") == "pre_gate"
            and receipt.get("release_id") == source["release_id"]
            and receipt.get("pre_switch_image_id") == source["pre_image_id"]
            and receipt.get("recovery_point_sha256") == source["recovery_point_sha256"]
            and download.get("capture_receipt_sha256") == hashlib.sha256(receipt_bytes).hexdigest()
            and all(record.get(key) == source[key] for record in (receipt, download, capture)
                    for key in ("artifact_sha256", "artifact_bytes")), "captured archive evidence differs")

    archive = {"path": archive_path, "sha256": source["artifact_sha256"], "bytes": source["artifact_bytes"]}
    copies = {"artifact.tar.age": archive}
    export = read_document(source_dir / "export-receipt.json")
    upload = read_document(source_dir / "vm-upload-receipt.json")
    export_dir = capture_dir + "/source-transfer-current"
    records = export.get("records")
    uploaded = upload.get("files")
    require(export.get("export_dir") == export_dir and isinstance(records, list)
            and isinstance(uploaded, list)
            and all(isinstance(row, dict) for row in records + uploaded), "image export receipts invalid")
    for role in ROLES:
        filename = role + ".tar"
        expected_path = export_dir + "/" + filename
        exported = [row for row in records if row.get("role") == role]
        require(len(exported) == 1 and exported[0].get("remote_path") == expected_path,
                "missing, duplicate or unsafe image export")
        record = exported[0]
        if role == "app":
            require(record.get("image_id") == source["pre_image_id"], "captured app image differs")
        copies[filename] = {"path": expected_path, "sha256": record.get("sha256"), "bytes": record.get("bytes")}

    # The archive is bound to the Full DR signature. The exported Docker
    # tarballs are bound to matching copy receipts and local file contents.
    for filename, item in copies.items():
        matches = [row for row in uploaded if row.get("name") == filename]
        require(len(matches) == 1 and all(matches[0].get(key) == item[key] for key in ("bytes", "sha256")),
                "copied archive or image receipt differs")
        verify_copy(source_dir / filename, item["bytes"], item["sha256"])
    return list(copies.values())


def load_capture_candidates(sessions: Sequence[Path]) -> list[dict]:
    candidates = {}
    capture_dirs = set()
    for session in sessions:
        rows = load_session(session)
        capture_dir = rows[0]["path"].rsplit("/", 1)[0]
        require(capture_dir not in capture_dirs, "duplicate capture directory")
        capture_dirs.add(capture_dir)
        candidates.update((row["path"], row) for row in rows)
    return [candidates[path] for path in sorted(candidates)]

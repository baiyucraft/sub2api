"""Explicit database billing baseline for the 296 to 298 downtime upgrade."""
from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import stat
from pathlib import Path

from .atomic import atomic_write, read_replaceable_bytes
from .manifest import RELEASE_ID, profile_contract_digest, validate_commit, validate_image_id
from .paths import MAINTENANCE_ROOT, skill_asset_path
from .profiles import get_profile


FIELD = "billing_database_baseline_sha256"
FILENAME = "billing-database-baseline.json"
LIMIT = 40 * 1024


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _invalid_number(_):
    raise ValueError("invalid number")


def read_report(path: Path) -> bytes:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        raw = read_replaceable_bytes(path, max_bytes=LIMIT)
        report = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
        if not isinstance(report, dict):
            raise ValueError
        # Do not create a __pycache__ in the signed maintenance asset directory.
        validate = runpy.run_path(str(MAINTENANCE_ROOT / "billing_history.py"))["validate_report"]
        validate(report)
        kinds = [row["source_kind"] for row in report["sources"]]
        if len(kinds) != len(set(kinds)) or set(kinds) not in ({"release"}, {"release", "daily"}):
            raise ValueError
        return raw
    except Exception:
        # Neither a caller's filename nor validator exceptions belong in logs.
        raise RuntimeError("invalid billing database baseline report") from None


def selected_report(args) -> bytes | None:
    path = getattr(args, "billing_database_baseline", None)
    if path is None:
        return None
    if (getattr(args, "command", None) != "deploy-downtime" or args.profile != "298"
            or args.deployment_mode != "downtime" or getattr(args, "reissue_from", None) is not None):
        raise RuntimeError("billing database baseline requires deploy-downtime profile 298")
    return read_report(Path(path))


def stage_report(root: Path, manifest: dict, raw: bytes) -> None:
    path = root / FILENAME
    if os.path.lexists(path):
        raise RuntimeError("billing database baseline already staged")
    atomic_write(path, raw, 0o400)
    manifest[FIELD] = hashlib.sha256(raw).hexdigest()


def selection(manifest: dict) -> str | None:
    if FIELD not in manifest:
        return None
    digest = manifest[FIELD]
    if (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or manifest.get("profile") != "298" or manifest.get("schema") != 2
            or manifest.get("deployment_mode") != "downtime" or manifest.get("launch_mode") != "worker"
            or "online_migration" in manifest or manifest.get("new_migrations") != []):
        raise RuntimeError("invalid billing database baseline selection")
    return digest


def check_selection(manifest: dict, expected: str | None) -> None:
    if selection(manifest) != expected:
        raise RuntimeError("billing database baseline selection changed")


def pinned_report(root: Path, manifest: dict) -> bytes | None:
    digest = selection(manifest)
    path = root / FILENAME
    if digest is None:
        if os.path.lexists(path):
            raise RuntimeError("unexpected billing database baseline")
        return None
    if root.name != manifest["release_id"]:
        raise RuntimeError("billing database baseline release differs")
    raw = read_report(path)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise RuntimeError("billing database baseline digest differs")
    return raw


def check_source(commit: str) -> None:
    # 296 and 297 share an application version and migration set.
    if not isinstance(commit, str) or not profile_contract_digest(validate_commit(commit), get_profile("296")):
        raise RuntimeError("billing database baseline requires source profile 296")


def check_manifest(manifest: dict) -> None:
    if selection(manifest) is None:
        return
    recovery = manifest.get("recovery_gate") or {}
    check_source(recovery.get("base_commit", ""))
    match = RELEASE_ID.fullmatch(manifest.get("release_id", ""))
    if (not match or match[1] != "298" or match[2] != validate_commit(manifest["commit_sha"])[:12]
            or recovery.get("target_commit") != manifest["commit_sha"]
            or recovery["base_commit"] == manifest["commit_sha"]):
        raise RuntimeError("billing database baseline release identity differs")
    assets = manifest.get("release_asset_sha256", {})
    for name in ("billing_history.py", "billing_snapshot.py", "billing_baseline.py",
                 "downtime.sh", "stop-downtime.sh", "switch.sh"):
        if not re.fullmatch("[a-f0-9]{64}", assets.get(skill_asset_path("maintenance/release/" + name), "")):
            raise RuntimeError("missing signed billing database baseline helper")


def check_gate(manifest: dict, evidence: dict) -> None:
    if FIELD not in manifest:
        return
    check_manifest(manifest)
    previous = validate_image_id(evidence.get("production_current_image_id", ""))
    candidate = validate_image_id(evidence.get("candidate_image_id", ""))
    if (previous != manifest.get("production_current_image_id") or candidate == previous
            or evidence.get("migration_evidence", {}).get("existing_checksums_verified") is not True
            or evidence.get("migration_evidence", {}).get("pending") != []):
        raise RuntimeError("billing database baseline image or migration plan differs")


def binding(manifest: dict, evidence: dict, receipt_sha256: str) -> dict[str, str]:
    return {
        FIELD: manifest[FIELD],
        "billing_source_profile": "296",
        "billing_source_commit": manifest["recovery_gate"]["base_commit"],
        "billing_release_id": manifest["release_id"],
        "billing_previous_image_id": evidence["production_current_image_id"],
        "billing_candidate_image_id": evidence["candidate_image_id"],
        "promoted_receipt_sha256": receipt_sha256,
    }


def check_ack(values: dict, digest: str | None) -> None:
    if values.get(FIELD) != digest or (digest is None and FIELD in values):
        raise RuntimeError("billing database baseline acknowledgement differs")


def verify_history(manifest: dict, evidence: dict, history: list, receipt_sha256: str) -> None:
    digest = selection(manifest)
    if digest is None:
        if any(FIELD in (event.get("evidence") or {}) for event in history if isinstance(event, dict)):
            raise RuntimeError("unexpected billing database baseline evidence")
        return
    required = ["downtime_stopped", "migration_and_switch", "candidate_healthy", "public_route_verification"]
    events = [event for event in history if isinstance(event, dict) and event.get("stage") in required]
    if [event["stage"] for event in events] != required:
        raise RuntimeError("billing database baseline sequence is incomplete")
    stopped, switched = events[0].get("evidence", {}), events[2].get("evidence", {})
    expected = binding(manifest, evidence, receipt_sha256)
    if (any(stopped.get(k) != v for k, v in expected.items())
            or switched.get("running_image_id") != evidence["candidate_image_id"]):
        raise RuntimeError("billing database baseline binding differs")
    check_ack(switched, digest)

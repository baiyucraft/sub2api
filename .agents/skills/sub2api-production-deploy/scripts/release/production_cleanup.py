from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .manifest import profile_contract_digest, sha256_file, validate_image_id
from .atomic import canonical_json, read_replaceable_text
from .production_capture_evidence import load_capture_candidates
from .profiles import get_profile
from .recovery_evidence import strict_json
from .paths import RELEASE_PACKAGE_ROOT, RUN_ROOT, TRUSTED_VM_PUBLIC_KEY, WORKSPACE
from .ssh import SSHRunner
from .state import RunLock
from .process import run_hidden
from . import vm_lifecycle


PRODUCTION_SPACE_CLEANER = RELEASE_PACKAGE_ROOT / "production-space-clean.sh"
PRODUCTION_CAPTURE_CLEANER = RELEASE_PACKAGE_ROOT / "production-capture-clean.py"
RELEASE_ID = re.compile(r"^([1-9][0-9]{0,8})-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}$")
FINAL_STAGES = {"production_verified", "production_verified_after_reconciliation"}
SHA256 = re.compile(r"[0-9a-f]{64}")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
PRODUCTION_CLEAN_FIELDS = {
    "cleanup_mode",
    "cleanup_status",
    "plan_sha256",
    "release_id",
    "current_image_id",
    "pre_switch_image_id",
    "candidate_archive_retention_days",
    "candidate_archive_min_count",
    "candidate_archive_cutoff_epoch",
    "candidate_archive_count_before",
    "candidate_archive_bytes_before",
    "candidate_archive_count_after",
    "candidate_archive_candidate_count",
    "candidate_archive_candidate_count_after",
    "candidate_archive_candidate_bytes",
    "candidate_archive_removed",
    "candidate_archive_removed_bytes",
    "capture_count_before",
    "capture_bytes_before",
    "capture_candidate_count",
    "capture_candidate_bytes",
    "capture_removed",
    "capture_removed_bytes",
    "root_free_before_bytes",
    "root_free_after_bytes",
    "root_free_delta_bytes",
    "containerd_free_before_bytes",
    "containerd_free_after_bytes",
    "containerd_free_delta_bytes",
    "migration_evidence_containers",
    "image_candidates",
    "image_candidates_after",
    "image_candidate_logical_bytes",
    "removed_images",
    "build_cache_records_before",
    "build_cache_records_after",
    "build_cache_policy",
    "build_cache_gc_attempted",
}


@dataclass(frozen=True)
class CleanupIdentity:
    release_id: str
    current_image_id: str
    pre_switch_image_id: str


def validate_cleanup_evidence(
    values: dict[str, str], identity: CleanupIdentity, mode: str, expected_plan_sha256: str | None
) -> None:
    if (
        values["release_id"] != identity.release_id
        or values["current_image_id"] != identity.current_image_id
        or values["pre_switch_image_id"] != identity.pre_switch_image_id
    ):
        raise RuntimeError("production cleanup returned a different protected identity")
    expected_status = "ready" if mode == "dry-run" else "completed"
    if values["cleanup_mode"] != mode or values["cleanup_status"] != expected_status:
        raise RuntimeError("production cleanup returned an invalid status")
    if values["build_cache_policy"] != "all_lru_maxused_2gb_reserved_2gb":
        raise RuntimeError("production cleanup returned an invalid BuildKit policy")
    if not re.fullmatch(r"[0-9a-f]{64}", values["plan_sha256"]):
        raise RuntimeError("production cleanup returned an invalid plan checksum")
    if expected_plan_sha256 is not None and values["plan_sha256"] != expected_plan_sha256:
        raise RuntimeError("production cleanup returned a different plan checksum")
    unsigned_fields = {
        "candidate_archive_retention_days",
        "candidate_archive_min_count",
        "candidate_archive_cutoff_epoch",
        "candidate_archive_count_before",
        "candidate_archive_bytes_before",
        "candidate_archive_count_after",
        "candidate_archive_candidate_count",
        "candidate_archive_candidate_count_after",
        "candidate_archive_candidate_bytes",
        "candidate_archive_removed",
        "candidate_archive_removed_bytes",
        "capture_count_before",
        "capture_bytes_before",
        "capture_candidate_count",
        "capture_candidate_bytes",
        "capture_removed",
        "capture_removed_bytes",
        "root_free_before_bytes",
        "root_free_after_bytes",
        "containerd_free_before_bytes",
        "containerd_free_after_bytes",
        "migration_evidence_containers",
        "image_candidates",
        "image_candidates_after",
        "image_candidate_logical_bytes",
        "removed_images",
        "build_cache_records_before",
        "build_cache_records_after",
    }
    signed_fields = {"root_free_delta_bytes", "containerd_free_delta_bytes"}
    if any(not re.fullmatch(r"[0-9]+", values[field]) for field in unsigned_fields):
        raise RuntimeError("production cleanup returned an invalid unsigned measurement")
    if any(not re.fullmatch(r"-?[0-9]+", values[field]) for field in signed_fields):
        raise RuntimeError("production cleanup returned an invalid signed measurement")
    numbers = {field: int(values[field]) for field in unsigned_fields | signed_fields}
    if (
        numbers["capture_candidate_count"] > numbers["capture_count_before"]
        or numbers["capture_candidate_bytes"] > numbers["capture_bytes_before"]
        or (numbers["capture_candidate_count"] == 0) != (numbers["capture_candidate_bytes"] == 0)
    ):
        raise RuntimeError("production cleanup returned an inconsistent capture inventory")
    expected_capture_count = numbers["capture_candidate_count"] if mode == "apply" else 0
    expected_capture_bytes = numbers["capture_candidate_bytes"] if mode == "apply" else 0
    if (numbers["capture_removed"] != expected_capture_count
            or numbers["capture_removed_bytes"] != expected_capture_bytes):
        raise RuntimeError("production cleanup returned inconsistent capture results")
    if numbers["candidate_archive_retention_days"] != 3 or numbers["candidate_archive_min_count"] != 3:
        raise RuntimeError("production cleanup returned an invalid candidate archive retention policy")
    if numbers["candidate_archive_count_after"] != numbers["candidate_archive_count_before"] - numbers["candidate_archive_removed"]:
        raise RuntimeError("production cleanup returned an inconsistent candidate archive count")
    if (
        numbers["candidate_archive_candidate_count"] > numbers["candidate_archive_count_before"]
        or numbers["candidate_archive_candidate_bytes"] > numbers["candidate_archive_bytes_before"]
    ):
        raise RuntimeError("production cleanup returned an inconsistent candidate archive inventory")
    if numbers["candidate_archive_removed"] > numbers["candidate_archive_candidate_count"]:
        raise RuntimeError("production cleanup removed more candidate archives than planned")
    if numbers["candidate_archive_removed_bytes"] > numbers["candidate_archive_candidate_bytes"]:
        raise RuntimeError("production cleanup removed more candidate archive bytes than planned")
    if mode == "dry-run":
        if (
            numbers["candidate_archive_removed"] != 0
            or numbers["candidate_archive_removed_bytes"] != 0
            or numbers["candidate_archive_count_after"] != numbers["candidate_archive_count_before"]
            or numbers["candidate_archive_candidate_count_after"] != numbers["candidate_archive_candidate_count"]
        ):
            raise RuntimeError("production cleanup dry-run changed candidate archive state")
    elif (
        numbers["candidate_archive_removed"] != numbers["candidate_archive_candidate_count"]
        or numbers["candidate_archive_candidate_count_after"] != 0
    ):
        raise RuntimeError("production cleanup did not converge candidate archive candidates")
    elif numbers["candidate_archive_removed_bytes"] != numbers["candidate_archive_candidate_bytes"]:
        raise RuntimeError("production cleanup did not converge candidate archive bytes")
    if numbers["root_free_after_bytes"] - numbers["root_free_before_bytes"] != numbers["root_free_delta_bytes"]:
        raise RuntimeError("production cleanup returned an inconsistent root filesystem delta")
    if (
        numbers["containerd_free_after_bytes"] - numbers["containerd_free_before_bytes"]
        != numbers["containerd_free_delta_bytes"]
    ):
        raise RuntimeError("production cleanup returned an inconsistent containerd filesystem delta")
    planned_cache = numbers["build_cache_records_before"]
    remaining_cache = numbers["build_cache_records_after"]
    expected_gc = planned_cache > 0 and mode == "apply"
    cache_emptied_by_image_removal = expected_gc and numbers["removed_images"] > 0 and remaining_cache == 0
    valid_gc = {str(expected_gc).lower()}
    if cache_emptied_by_image_removal:
        valid_gc.add("false")
    if values["build_cache_gc_attempted"] not in valid_gc or (mode == "dry-run" and planned_cache != remaining_cache):
        raise RuntimeError("production cleanup returned an inconsistent BuildKit GC result")
    if mode == "dry-run":
        if numbers["removed_images"] != 0 or numbers["image_candidates_after"] != numbers["image_candidates"]:
            raise RuntimeError("production cleanup dry-run changed or lost image candidates")
    elif numbers["removed_images"] != numbers["image_candidates"]:
        raise RuntimeError("production cleanup did not remove every planned image")


def validate_cleanup_details(
    values: dict[str, str], explicit_candidates: Sequence[dict], protected_recovery_release: str
) -> str:
    def require(condition: bool) -> None:
        if not condition:
            raise RuntimeError("production cleanup returned inconsistent or unsafe plan details")

    def matches(pattern: re.Pattern[str], value: object) -> bool:
        return isinstance(value, str) and pattern.fullmatch(value) is not None

    try:
        details = strict_json(values["plan_details"].encode("utf-8"))
    except (KeyError, RuntimeError, UnicodeError) as error:
        raise RuntimeError("production cleanup returned invalid plan details") from error
    require(details.keys() == {"plan_sha256", "captures", "archives", "images", "buildx"})
    require(details["plan_sha256"] == values["plan_sha256"])
    captures, archives, images, buildx = (details[key] for key in ("captures", "archives", "images", "buildx"))
    require(isinstance(captures, list) and len(captures) == int(values["capture_candidate_count"]))
    require(isinstance(archives, list) and len(archives) == int(values["candidate_archive_candidate_count"]))
    require(isinstance(images, list) and len(images) == int(values["image_candidates"]))
    require(all(matches(IMAGE_ID, image) for image in images))
    require(len(images) == len(set(images)))
    require(not {values["current_image_id"], values["pre_switch_image_id"]}.intersection(images))
    explicit = {}
    for candidate in explicit_candidates:
        path = candidate["path"]
        filename = PurePosixPath(path)
        kind = "encrypted" if filename.suffix == ".age" else filename.stem
        explicit[hashlib.sha256(path.encode("utf-8")).hexdigest()] = (candidate["sha256"], candidate["bytes"], kind)
    for row in captures:
        require(isinstance(row, dict) and row.keys() == {"source", "kind", "path_sha256", "sha256", "bytes"})
        require(matches(SHA256, row["path_sha256"]) and matches(SHA256, row["sha256"]))
        require(type(row["bytes"]) is int and row["bytes"] > 0)
        expected = explicit.get(row["path_sha256"])
        if expected is None:
            require(row["source"] == "discovered" and row["kind"] in ("app", "postgres", "redis"))
        else:
            require(row["source"] == "explicit" and (row["sha256"], row["bytes"], row["kind"]) == expected)
    require(len(captures) == len({row["path_sha256"] for row in captures}))
    require(sum(row["bytes"] for row in captures) == int(values["capture_candidate_bytes"]))
    cutoff = int(values["candidate_archive_cutoff_epoch"])
    for row in archives:
        require(isinstance(row, dict) and row.keys() == {"release_id", "kind", "identity_sha256", "bytes", "consumed_at_epoch"})
        require(matches(RELEASE_ID, row["release_id"]) and matches(SHA256, row["identity_sha256"]))
        require(row["release_id"] not in (values["release_id"], protected_recovery_release))
        epoch = row["consumed_at_epoch"]
        require((row["kind"] == "consumed" and type(epoch) is int and 0 < epoch < cutoff)
                or (row["kind"] == "recovered" and epoch is None))
        require(type(row["bytes"]) is int and row["bytes"] >= 0)
    require(len(archives) == len({(row["release_id"], row["kind"]) for row in archives}))
    require(sum(row["bytes"] for row in archives) == int(values["candidate_archive_candidate_bytes"]))
    require(isinstance(buildx, dict) and buildx.keys() == {"policy", "records", "inventory_sha256", "prune_if_nonempty"})
    records = int(values["build_cache_records_before"])
    require(buildx["policy"] == values["build_cache_policy"] and matches(SHA256, buildx["inventory_sha256"]))
    require(type(buildx["records"]) is int and buildx["records"] == records)
    require(buildx["prune_if_nonempty"] is (records > 0))
    return canonical_json(details).decode("ascii")


def load_cleanup_identity(release_id: str, run_root: Path = RUN_ROOT) -> CleanupIdentity:
    if not RELEASE_ID.fullmatch(release_id):
        raise ValueError("release ID is invalid")
    profile = get_profile(release_id.split("-", 1)[0])
    run_dir = run_root / release_id
    gate_dir = run_dir / "gate"
    if not run_dir.is_dir() or run_dir.is_symlink() or not gate_dir.is_dir() or gate_dir.is_symlink():
        raise RuntimeError("cleanup release evidence directory is incomplete or unsafe")
    gate_path = gate_dir / "gate.json"
    signature_path = gate_dir / "gate.sig"
    result_path = gate_dir / "production-result.json"
    for path in (gate_path, signature_path, result_path):
        if not path.is_file() or path.is_symlink():
            raise RuntimeError("cleanup release evidence is incomplete or unsafe")
    run_hidden(
        [
            "openssl",
            "pkeyutl",
            "-verify",
            "-pubin",
            "-inkey",
            str(TRUSTED_VM_PUBLIC_KEY),
            "-rawin",
            "-in",
            str(gate_path),
            "-sigfile",
            str(signature_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    gate = json.loads(gate_path.read_text(encoding="utf-8"))
    result = json.loads(read_replaceable_text(result_path))
    manifest = gate.get("manifest", {})
    if manifest.get("release_id") != release_id:
        raise RuntimeError("signed Gate release identity does not match")
    if int(profile["name"]) > 286:
        digest = profile_contract_digest(manifest.get("commit_sha", ""), profile)
        if manifest.get("profile") != profile["name"] or manifest.get("profile_contract_sha256") != digest:
            raise RuntimeError("signed Gate profile contract differs")
    current_image_id = validate_image_id(gate.get("evidence", {}).get("candidate_image_id", ""))
    if result.get("release_id") != release_id or result.get("status") != "verified" or result.get("stage") not in FINAL_STAGES:
        raise RuntimeError("production result is not terminal verified evidence")
    history = result.get("history")
    if not isinstance(history, list):
        raise RuntimeError("production result history is invalid")
    pre_switch_values: list[str] = []
    final_consumed = False
    for event in history:
        if not isinstance(event, dict):
            raise RuntimeError("production result event is invalid")
        evidence = event.get("evidence")
        if not isinstance(evidence, dict):
            continue
        if "pre_switch_image_id" in evidence:
            pre_switch_values.append(validate_image_id(evidence["pre_switch_image_id"]))
        if event.get("stage") in FINAL_STAGES and evidence.get("gate_consumed") == "true":
            final_consumed = True
    if not pre_switch_values or len(set(pre_switch_values)) != 1:
        raise RuntimeError("production result lacks one unambiguous pre-switch image")
    if not final_consumed:
        raise RuntimeError("production result does not prove the Gate was consumed")
    pre_switch_image_id = pre_switch_values[-1]
    if pre_switch_image_id == current_image_id:
        raise RuntimeError("current and pre-switch image identities must differ")
    return CleanupIdentity(release_id, current_image_id, pre_switch_image_id)


def cleanup_production(
    release_id: str,
    mode: str,
    plan_sha256: str | None = None,
    runner: SSHRunner | None = None,
    *,
    capture_sessions: Sequence[Path] = (),
    details: bool = False,
) -> dict[str, str]:
    if mode not in {"dry-run", "apply"}:
        raise ValueError("cleanup mode is invalid")
    if mode == "apply" and (plan_sha256 is None or not re.fullmatch(r"[0-9a-f]{64}", plan_sha256)):
        raise ValueError("apply requires the exact dry-run plan SHA-256")
    if mode == "dry-run" and plan_sha256 is not None:
        raise ValueError("dry-run does not accept a plan SHA-256")
    if details and mode != "dry-run":
        raise ValueError("--details requires dry-run")
    identity = load_cleanup_identity(release_id)
    runner = runner or SSHRunner()
    with RunLock(RUN_ROOT / ".release.lock"), ExitStack() as locks:
        protected_recovery_release = "-"
        settings = vm_lifecycle.load_settings()
        if settings is not None:
            shared = vm_lifecycle._shared_dir(settings)
            locks.enter_context(vm_lifecycle.shared_lock(settings, shared))
            owner, _ = vm_lifecycle._state_snapshot(shared / "owner.json")
            if owner and owner.get("lease_status") != "released":
                protected_recovery_release = owner.get("release_id")
                if not isinstance(protected_recovery_release, str) or not RELEASE_ID.fullmatch(protected_recovery_release):
                    raise RuntimeError("production cleanup cannot identify the pending VM release")
        candidates = load_capture_candidates(capture_sessions) if capture_sessions else []
        remote_root = runner.create_temp_dir("racknerd", "/tmp", "production-clean")
        remote_cleaner = f"{remote_root}/production-space-clean.sh"
        remote_helper = f"{remote_root}/production-capture-clean.py"
        capture_input = f"{remote_root}/capture-input.jsonl"
        try:
            data = b"".join(canonical_json(row) + b"\n" for row in candidates)
            runner.upload_file("racknerd", PRODUCTION_SPACE_CLEANER, remote_cleaner, 0o700)
            runner.upload_file("racknerd", PRODUCTION_CAPTURE_CLEANER, remote_helper, 0o600)
            runner.upload("racknerd", data, capture_input)
            checksums = [
                (sha256_file(PRODUCTION_SPACE_CLEANER), remote_cleaner),
                (sha256_file(PRODUCTION_CAPTURE_CLEANER), remote_helper),
                (hashlib.sha256(data).hexdigest(), capture_input),
            ]
            checksum_input = "".join(f"{digest}  {path}\n" for digest, path in checksums)
            runner.run(
                "racknerd",
                "set -Eeuo pipefail; "
                f"printf %s {shlex.quote(checksum_input)} | sha256sum -c --status -; "
                "printf 'cleaner_verified=true\\n'",
                {"cleaner_verified"},
            )
            command = " ".join(
                shlex.quote(value)
                for value in (
                    remote_cleaner,
                    mode,
                    identity.release_id,
                    identity.current_image_id,
                    identity.pre_switch_image_id,
                    plan_sha256 or "-",
                    capture_input,
                    protected_recovery_release,
                    *(("--details",) if details else ()),
                )
            )
            fields = PRODUCTION_CLEAN_FIELDS | {"plan_details"} if details else PRODUCTION_CLEAN_FIELDS
            values = runner.run("racknerd", command, fields, timeout=1200).values
            validate_cleanup_evidence(values, identity, mode, plan_sha256)
            if details:
                values["plan_details"] = validate_cleanup_details(values, candidates, protected_recovery_release)
            return values
        finally:
            runner.run(
                "racknerd",
                f"rm -rf -- {shlex.quote(remote_root)} && printf 'cleanup=true\\n'",
                {"cleanup"},
            )

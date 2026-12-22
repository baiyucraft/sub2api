from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from . import billing_baseline
from .atomic import atomic_write, canonical_json
from .manifest import (
    manifest_release_asset_layout,
    profile_contract_digest,
    release_asset_checksums,
    release_unit_relative_paths,
    runner_checksum,
    sha256_file,
    validate_commit,
    validate_image_id,
    validate_manifest_profile_contract,
)
from .paths import LAYOUT_DEPLOY_V1, RELEASE_PACKAGE_ROOT
from .profiles import CURRENT_RELEASE_PROFILE, get_profile, requires_profile
from .process import run_hidden
from .migration_planner import CHECKSUM_POLICY_VERSION, HOOK_REGISTRY, catalog_sha256, checksum_policy_sha256
from .vm_build import validate_build_dependency_binding


def gate_payload(manifest: dict[str, Any], evidence: dict[str, Any]) -> bytes:
    value: dict[str, Any] = {"manifest": manifest, "evidence": evidence}
    if manifest.get("schema") == 2:
        value = {"gate_version": 2, "profile_id": int(manifest["profile"]), **value}
    return canonical_json(value) + b"\n"


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def _verify_gate_signature(bundle_dir: Path, public_key: Path) -> dict[str, Any]:
    payload_path = bundle_dir / "gate.json"
    signature_path = bundle_dir / "gate.sig"
    if not payload_path.is_file() or not signature_path.is_file():
        raise RuntimeError("gate bundle is incomplete")
    run_hidden(
        ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(public_key), "-rawin", "-in", str(payload_path), "-sigfile", str(signature_path)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    document = json.loads(payload_path.read_bytes())
    if not isinstance(document, dict):
        raise RuntimeError("gate document is invalid")
    return document


def verify_gate_v1(bundle_dir: Path, public_key: Path, expected_profile: str, allow_expired: bool = False, allow_historical_runner: bool = False, *, verified_document: dict[str, Any] | None = None) -> dict[str, Any]:
    document = verified_document if verified_document is not None else _verify_gate_signature(bundle_dir, public_key)
    manifest = document["manifest"]
    if billing_baseline.FIELD in manifest:
        raise RuntimeError("billing database baseline requires Gate v2")
    validate_build_dependency_binding(manifest, required="build_dependency_contract" in manifest)
    evidence = document["evidence"]
    if isinstance(manifest.get("recovery_gate"), dict) and manifest["recovery_gate"].get("schema") == 2:
        raise RuntimeError("reviewed recovery evidence requires Gate v2")
    validate_commit(manifest["commit_sha"])
    validate_image_id(evidence["candidate_image_id"])
    if manifest["profile"] != expected_profile:
        raise RuntimeError("gate profile does not match")
    profile = get_profile(expected_profile)
    validate_manifest_profile_contract(manifest, profile)
    layout = manifest_release_asset_layout(manifest)
    if expected_profile in {"232", "233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        for field in ("compatibility_version", "compatibility_commit", "compatibility_image_id"):
            if manifest.get(field) != profile[field]:
                raise RuntimeError(f"gate {field} does not match profile {expected_profile}")
        validate_commit(manifest["compatibility_commit"])
        validate_image_id(manifest["compatibility_image_id"])
    if layout == LAYOUT_DEPLOY_V1 and not allow_historical_runner:
        raise RuntimeError("historical deploy-v1 Gate is restricted to audit or recovery")
    if layout != LAYOUT_DEPLOY_V1 and manifest["runner_sha256"] != runner_checksum():
        historical_runner = manifest.get("runner_sha256")
        if not allow_historical_runner or not _is_sha256(historical_runner):
            raise RuntimeError("gate was created by a different release runner")
    elif layout == LAYOUT_DEPLOY_V1 and not _is_sha256(manifest.get("runner_sha256")):
        raise RuntimeError("historical Gate runner checksum is invalid")
    expected_assets = release_asset_checksums(manifest["commit_sha"], layout)
    if manifest.get("release_asset_sha256") != expected_assets:
        raise RuntimeError("gate release assets do not match the manifest commit")
    release_units = release_unit_relative_paths(layout)
    unit_fields = {
        "vm_validator_sha256": "validator",
        "vm_gate_signer_sha256": "gate_signer",
        "vm_dr_signer_sha256": "dr_signer",
    }
    for field, unit in unit_fields.items():
        if manifest.get(field) != expected_assets[release_units[unit]]:
            raise RuntimeError(f"gate {field} does not match the manifest commit")
    if layout != LAYOUT_DEPLOY_V1:
        current_units = {
            "vm_validator_sha256": RELEASE_PACKAGE_ROOT / "vm-validate.sh",
            "vm_gate_signer_sha256": RELEASE_PACKAGE_ROOT / "sign-gate.sh",
            "vm_dr_signer_sha256": RELEASE_PACKAGE_ROOT / "sign-dr-evidence.sh",
        }
        for field, path in current_units.items():
            if manifest.get(field) != sha256_file(path):
                raise RuntimeError(f"gate was created by a different {path.name}")
    if not allow_expired and int(manifest["expires_at"]) <= int(time.time()):
        raise RuntimeError("gate has expired")
    if evidence.get("vm_restore_verified") is not True or evidence.get("integration_verified") is not True:
        raise RuntimeError("gate lacks VM restore or integration evidence")
    if expected_profile in {"194", "195", "197", "198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"} and evidence.get("prompt_audit_disabled") is not True:
        raise RuntimeError("gate lacks Prompt Audit disabled-state evidence")
    if expected_profile in {"195", "197", "198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        required_migration_evidence = ("migration_195_verified", "fixture_rejected", "restore_completed", "clean_preflight", "verified_replay", "verified_low_watermark_rejected")
        if any(evidence.get(field) is not True for field in required_migration_evidence):
            raise RuntimeError("gate lacks migration 195 semantic evidence")
    if expected_profile in {"198", "199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"} and evidence.get("managed_monitor_key_names_verified") is not True:
        raise RuntimeError("gate lacks managed monitor key-name evidence")
    if expected_profile in {"199", "202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        if evidence.get("reasoning_effort_policy_verified") is not True:
            raise RuntimeError("gate lacks group reasoning-effort policy evidence")
        if evidence.get("vm_old_image_compatibility_verified") is not True:
            raise RuntimeError("gate lacks VM old-image compatibility evidence")
        validate_image_id(evidence.get("vm_old_image_id", ""))
    if expected_profile in {"202", "206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        required_profile_202_evidence = (
            "alipay_mobile_precreate_migration_verified",
            "group_auth_cache_image_generation_verified",
            "composite_model_routes_verified",
        )
        if any(evidence.get(field) is not True for field in required_profile_202_evidence):
            raise RuntimeError("gate lacks profile 202 migration semantic evidence")
    if expected_profile in {"206", "207", "208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        required_profile_206_evidence = (
            "session_id_columns_verified",
            "live_request_type_verified",
            "group_allow_live_verified",
            "email_alias_index_verified",
            "live_runtime_capability_verified",
        )
        if any(evidence.get(field) is not True for field in required_profile_206_evidence):
            raise RuntimeError("gate lacks profile 206 migration semantic evidence")
    if expected_profile in {"208", "209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"} and evidence.get("passkey_schema_verified") is not True:
        raise RuntimeError("gate lacks profile 208 passkey schema evidence")
    if expected_profile in {"209", "210", "212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"} and evidence.get("user_usage_aggregation_schema_verified") is not True:
        raise RuntimeError("gate lacks profile 209 user usage aggregation schema evidence")
    if expected_profile in {"212", "213", "215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        if evidence.get("migration_211_status") not in {"absent", "verified"} or evidence.get("migration_212_status") not in {"absent", "verified"}:
            raise RuntimeError("gate lacks profile 212 migration status evidence")
        required_profile_212_evidence = (
            "group_profit_control_schema_verified",
            "group_profit_auth_cache_trigger_verified",
        )
        if any(evidence.get(field) is not True for field in required_profile_212_evidence):
            raise RuntimeError("gate lacks profile 212 profit-control migration evidence")
    if expected_profile in {"215", "232", "233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        if evidence.get("migration_214_status") not in {"absent", "verified"} or evidence.get("migration_215_status") not in {"absent", "verified"}:
            raise RuntimeError("gate lacks profile 215 migration status evidence")
        if evidence.get("usage_log_upstream_model_columns_verified") is not True:
            raise RuntimeError("gate lacks usage log upstream-model column evidence")
        if evidence.get("usage_log_upstream_model_mismatch_index_verified") is not True:
            raise RuntimeError("gate lacks usage log upstream-model mismatch index evidence")
    if expected_profile in {"232", "233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        for migration_number in range(216, 233):
            if evidence.get(f"migration_{migration_number}_status") not in {"absent", "verified"}:
                raise RuntimeError(f"gate lacks migration {migration_number} status evidence")
        required_profile_232_evidence = (
            "channel_monitor_v2_schema_verified",
            "channel_monitor_v2_defaults_verified",
            "group_media_pricing_schema_verified",
            "group_media_auth_cache_trigger_verified",
            "migration_232_data_plan_verified",
            "migration_232_postflight_verified",
        )
        if any(evidence.get(field) is not True for field in required_profile_232_evidence):
            if expected_profile == "232":
                raise RuntimeError("gate lacks profile 232 migration semantic evidence")
            raise RuntimeError(f"gate lacks profile {expected_profile} inherited migration semantic evidence")
        if evidence.get("vm_old_image_id") != manifest["compatibility_image_id"]:
            raise RuntimeError(f"gate profile {expected_profile} compatibility image does not match manifest")
    if expected_profile in {"233", "234", "235", "236", "237", "238", "239", "240", "241"}:
        if evidence.get("migration_233_status") not in {"absent", "verified"}:
            raise RuntimeError("gate lacks migration 233 status evidence")
        if evidence.get("migration_233_preflight_verified") is not True or evidence.get("migration_233_postflight_verified") is not True:
            raise RuntimeError("gate lacks profile 233 migration semantic evidence")
    if expected_profile in {"235", "236", "237", "238", "239", "240", "241"} and evidence.get("migration_234_status") not in {"absent", "verified"}:
        raise RuntimeError("gate lacks migration 234 status evidence")
    if expected_profile in {"235", "236", "237", "238", "239", "240", "241"} and evidence.get("migration_234_preflight_verified") is not True:
        raise RuntimeError("gate lacks profile 235 migration preflight evidence")
    if expected_profile in {"235", "236", "237", "238", "239", "240", "241"} and evidence.get("migration_234_schema_verified") is not True:
        raise RuntimeError("gate lacks profile 235 migration semantic evidence")
    if expected_profile in {"237", "238", "239", "240", "241"}:
        for migration_number in (235, 236):
            if evidence.get(f"migration_{migration_number}_status") not in {"absent", "verified"}:
                raise RuntimeError(f"gate lacks migration {migration_number} status evidence")
            if evidence.get(f"migration_{migration_number}_preflight_verified") is not True:
                raise RuntimeError(f"gate lacks migration {migration_number} preflight evidence")
            if evidence.get(f"migration_{migration_number}_schema_verified") is not True:
                raise RuntimeError(f"gate lacks migration {migration_number} semantic evidence")
    if expected_profile in {"238", "239", "240", "241"}:
        if evidence.get("migration_237_status") not in {"absent", "verified"}:
            raise RuntimeError("gate lacks migration 237 status evidence")
        if evidence.get("migration_237_preflight_verified") is not True:
            raise RuntimeError("gate lacks migration 237 preflight evidence")
        if evidence.get("migration_237_schema_verified") is not True:
            raise RuntimeError("gate lacks migration 237 semantic evidence")
    if expected_profile in {"239", "240", "241"}:
        if evidence.get("migration_238_status") not in {"absent", "verified"}:
            raise RuntimeError("gate lacks migration 238 status evidence")
        if evidence.get("migration_238_preflight_verified") is not True:
            raise RuntimeError("gate lacks migration 238 preflight evidence")
        if evidence.get("migration_238_schema_verified") is not True:
            raise RuntimeError("gate lacks migration 238 semantic evidence")
        if evidence.get("migration_239_status") not in {"absent", "verified"}:
            raise RuntimeError("gate lacks migration 239 status evidence")
        if evidence.get("migration_239_preflight_verified") is not True:
            raise RuntimeError("gate lacks migration 239 preflight evidence")
        if evidence.get("migration_239_schema_verified") is not True:
            raise RuntimeError("gate lacks migration 239 semantic evidence")
    if expected_profile in {"240", "241"}:
        for migration_number in (240, 241):
            if evidence.get(f"migration_{migration_number}_status") not in {"absent", "verified"}:
                raise RuntimeError(f"gate lacks migration {migration_number} status evidence")
            if evidence.get(f"migration_{migration_number}_preflight_verified") is not True:
                raise RuntimeError(f"gate lacks migration {migration_number} preflight evidence")
            if evidence.get(f"migration_{migration_number}_schema_verified") is not True:
                raise RuntimeError(f"gate lacks migration {migration_number} semantic evidence")
    if expected_profile == "241":
        for migration_number in (242, 243, 244, 245):
            if evidence.get(f"migration_{migration_number}_status") not in {"absent", "verified"}:
                raise RuntimeError(f"gate lacks migration {migration_number} status evidence")
            if evidence.get(f"migration_{migration_number}_preflight_verified") is not True:
                raise RuntimeError(f"gate lacks migration {migration_number} preflight evidence")
            if evidence.get(f"migration_{migration_number}_schema_verified") is not True:
                raise RuntimeError(f"gate lacks migration {migration_number} semantic evidence")
    archive_path = bundle_dir / "candidate.tar.gz"
    if not archive_path.is_file():
        raise RuntimeError("gate candidate archive is missing")
    digest = hashlib.sha256()
    with archive_path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != evidence.get("candidate_archive_sha256"):
        raise RuntimeError("gate candidate archive checksum does not match")
    return document


def _validate_v2_pending(manifest: dict[str, Any], evidence: dict[str, Any]) -> None:
    migration = evidence.get("migration_evidence")
    if not isinstance(migration, dict):
        raise RuntimeError("Gate v2 migration evidence is missing")
    pending = migration.get("pending")
    catalog = manifest.get("migration_catalog")
    if not isinstance(pending, list) or not isinstance(catalog, list):
        raise RuntimeError("Gate v2 pending or catalog is invalid")
    required_fields = {
        "database_high_watermark",
        "pending",
        "existing_checksums_verified",
        "isolated_upgrade_verified",
        "final_schema_verified",
    }
    lifecycle_filename = "285_upstream_null_rate_lifecycle.sql"
    lifecycle_catalog = next(
        (item for item in catalog if isinstance(item, dict) and item.get("filename") == lifecycle_filename),
        None,
    )
    if requires_profile(manifest.get("profile"), 260) and lifecycle_catalog is None:
        raise RuntimeError("Gate v2 lacks migration 285 catalog entry")
    if lifecycle_catalog is not None:
        required_fields.add("migration_285")
    account_scope_catalog = next(
        (item for item in catalog if isinstance(item, dict) and item.get("filename") == "297_upstream_cache_guard_account_scope.sql"),
        None,
    )
    if requires_profile(manifest.get("profile"), 269) and account_scope_catalog is None:
        raise RuntimeError("Gate v2 lacks migration 297 catalog entry")
    if account_scope_catalog is not None:
        required_fields.add("migration_297")
    protection_catalog = next((item for item in catalog if isinstance(item, dict) and item.get("filename") == "298_group_scheduling_protection_policies.sql"), None)
    if requires_profile(manifest.get("profile"), 270) and protection_catalog is None:
        raise RuntimeError("Gate v2 lacks migration 298 catalog entry")
    if protection_catalog is not None:
        required_fields.add("migration_298")
    revisions_catalog = next((item for item in catalog if isinstance(item, dict) and item.get("filename") == "299_upstream_cache_guard_revisions.sql"), None)
    if requires_profile(manifest.get("profile"), 271) and revisions_catalog is None:
        raise RuntimeError("Gate v2 lacks migration 299 catalog entry")
    if revisions_catalog is not None:
        required_fields.add("migration_299")
    admissions_catalog = next((item for item in catalog if isinstance(item, dict) and item.get("filename") == "301_upstream_cache_guard_admissions.sql"), None)
    if requires_profile(manifest.get("profile"), 274) and admissions_catalog is None:
        raise RuntimeError("Gate v2 lacks migration 301 catalog entry")
    if admissions_catalog is not None:
        required_fields.add("migration_301")
    if set(migration) != required_fields:
        raise RuntimeError("Gate v2 migration evidence contains unknown fields")
    by_name: dict[str, dict[str, Any]] = {}
    ordered_names = []
    for item in catalog:
        if not isinstance(item, dict) or set(item) != {"filename", "checksum", "non_transactional"}:
            raise RuntimeError("Gate v2 catalog item shape is invalid")
        if not isinstance(item.get("filename"), str) or not isinstance(item.get("checksum"), str) or not isinstance(item.get("non_transactional"), bool):
            raise RuntimeError("Gate v2 catalog item is invalid")
        filename = item["filename"]
        if "/" in filename or "\\" in filename or not filename.endswith(".sql") or filename in by_name:
            raise RuntimeError("Gate v2 catalog contains an invalid or duplicate filename")
        if not _is_sha256(item["checksum"]):
            raise RuntimeError("Gate v2 catalog checksum is invalid")
        by_name[filename] = item
        ordered_names.append(filename)
    if ordered_names != sorted(ordered_names):
        raise RuntimeError("Gate v2 catalog is not filename ordered")
    seen: set[str] = set()
    last_index = -1
    for item in pending:
        if not isinstance(item, dict):
            raise RuntimeError("Gate v2 pending item is invalid")
        filename = item.get("filename")
        checksum = item.get("checksum")
        if not isinstance(filename, str) or filename in seen or filename not in by_name:
            raise RuntimeError("Gate v2 pending filename is invalid or duplicated")
        if checksum != by_name[filename]["checksum"]:
            raise RuntimeError("Gate v2 pending checksum does not match catalog")
        if filename in HOOK_REGISTRY:
            if set(item) != {"filename", "checksum", "preflight", "postflight", "hook_results", "rollback_policy"}:
                raise RuntimeError("Gate v2 hooked pending item shape is invalid")
            if item.get("preflight") is not True or item.get("postflight") is not True:
                raise RuntimeError("Gate v2 hooked pending item lacks completed hooks")
            if not isinstance(item.get("hook_results"), dict):
                raise RuntimeError("Gate v2 hooked pending item lacks hook results")
            expected_phases = {
                phase
                for group in ("preflight", "bind", "postflight", "vm_postflight")
                for phase in HOOK_REGISTRY[filename].get(group, ())
            }
            if set(item["hook_results"]) != expected_phases or any(value is not True for value in item["hook_results"].values()):
                raise RuntimeError("Gate v2 hooked pending item has incomplete hook results")
            if item.get("rollback_policy") != HOOK_REGISTRY[filename]["rollback_policy"]:
                raise RuntimeError("Gate v2 pending rollback policy is invalid")
        else:
            if set(item) != {"filename", "checksum"}:
                raise RuntimeError("ordinary migration carries special or unknown evidence")
        index = ordered_names.index(filename)
        if index <= last_index:
            raise RuntimeError("Gate v2 pending is not filename ordered")
        last_index = index
        seen.add(filename)
    if lifecycle_catalog is not None:
        semantic = migration.get("migration_285")
        phases = {"preflight", "postflight", "vm_semantics", "verified_replay"}
        if not isinstance(semantic, dict) or set(semantic) != {"checksum", *phases}:
            raise RuntimeError("Gate v2 lacks migration 285 semantic evidence")
        if semantic["checksum"] != lifecycle_catalog["checksum"] or any(semantic[phase] is not True for phase in phases):
            raise RuntimeError("Gate v2 migration 285 semantic evidence is incomplete or unbound")
    if account_scope_catalog is not None:
        semantic = migration.get("migration_297")
        phases = {"preflight", "postflight", "vm_semantics", "verified_replay"}
        if not isinstance(semantic, dict) or set(semantic) != {"checksum", *phases}:
            raise RuntimeError("Gate v2 lacks migration 297 semantic evidence")
        if semantic["checksum"] != account_scope_catalog["checksum"] or any(semantic[phase] is not True for phase in phases):
            raise RuntimeError("Gate v2 migration 297 semantic evidence is incomplete or unbound")
    if protection_catalog is not None:
        semantic = migration.get("migration_298")
        phases = {"preflight", "postflight", "vm_semantics", "verified_replay"}
        if not isinstance(semantic, dict) or set(semantic) != {"checksum", *phases}:
            raise RuntimeError("Gate v2 lacks migration 298 semantic evidence")
        if semantic["checksum"] != protection_catalog["checksum"] or any(semantic[phase] is not True for phase in phases):
            raise RuntimeError("Gate v2 migration 298 semantic evidence is incomplete or unbound")
    if revisions_catalog is not None:
        semantic = migration.get("migration_299")
        phases = {"preflight", "postflight", "vm_semantics", "verified_replay"}
        if not isinstance(semantic, dict) or set(semantic) != {"checksum", *phases}:
            raise RuntimeError("Gate v2 lacks migration 299 semantic evidence")
        if semantic["checksum"] != revisions_catalog["checksum"] or any(semantic[phase] is not True for phase in phases):
            raise RuntimeError("Gate v2 migration 299 semantic evidence is incomplete or unbound")
    if admissions_catalog is not None:
        semantic = migration.get("migration_301")
        phases = {"preflight", "postflight", "vm_semantics", "verified_replay"}
        if not isinstance(semantic, dict) or set(semantic) != {"checksum", *phases}:
            raise RuntimeError("Gate v2 lacks migration 301 semantic evidence")
        if semantic["checksum"] != admissions_catalog["checksum"] or any(semantic[phase] is not True for phase in phases):
            raise RuntimeError("Gate v2 migration 301 semantic evidence is incomplete or unbound")
    for field in ("existing_checksums_verified", "isolated_upgrade_verified", "final_schema_verified"):
        if migration.get(field) is not True:
            raise RuntimeError(f"Gate v2 migration evidence lacks {field}")
    watermark = migration.get("database_high_watermark")
    # A high-watermark is either absent (an empty database snapshot) or one
    # concrete migration filename.  Validate the type before membership
    # lookup so malformed JSON (for example a list) is rejected cleanly
    # instead of leaking a ``TypeError`` from the dictionary lookup.
    if watermark is not None:
        if not isinstance(watermark, str) or watermark not in by_name:
            raise RuntimeError("Gate v2 database high watermark is invalid")


def verify_gate_v2(bundle_dir: Path, public_key: Path, expected_profile: str, allow_expired: bool = False, allow_historical_runner: bool = False, *, verified_document: dict[str, Any] | None = None) -> dict[str, Any]:
    document = verified_document if verified_document is not None else _verify_gate_signature(bundle_dir, public_key)
    if set(document) != {"gate_version", "profile_id", "manifest", "evidence"}:
        raise RuntimeError("Gate v2 document shape is invalid")
    manifest = document["manifest"]
    validate_build_dependency_binding(manifest, required="build_dependency_contract" in manifest)
    evidence = document["evidence"]
    if not isinstance(manifest, dict) or not isinstance(evidence, dict) or manifest.get("schema") != 2:
        raise RuntimeError("Gate v2 schema is missing")
    if document.get("gate_version") != 2 or document.get("profile_id") != int(expected_profile):
        raise RuntimeError("Gate v2 identity is invalid")
    if manifest.get("profile") != expected_profile:
        raise RuntimeError("Gate v2 manifest profile does not match expected profile")
    if expected_profile != CURRENT_RELEASE_PROFILE and not allow_historical_runner:
        raise RuntimeError(f"Gate v2 is only accepted for current profile {CURRENT_RELEASE_PROFILE}")
    profile = get_profile(expected_profile)
    validate_manifest_profile_contract(manifest, profile)
    if (manifest.get("recovery_gate") or {}).get("schema") == 2:
        from .recovery_evidence import verify_reviewed_report
        from .paths import WORKSPACE
        verify_reviewed_report(manifest["recovery_gate"], workspace=WORKSPACE, allow_expired=allow_expired)
    validate_commit(manifest["commit_sha"])
    expected_evidence_fields = {
        "candidate_image_id",
        "candidate_archive_sha256",
        "candidate_size",
        "integration_verified",
        "vm_restore_verified",
        "vm_database_boundary",
        "vm_redis_boundary",
        "data_dev_boundary",
        "production_current_image_id",
        "production_snapshot_sha256",
        "catalog_sha256",
        "checksum_policy_sha256",
        "checksum_policy_version",
        "migration_evidence",
        "release_policy",
    }
    if manifest.get("deployment_mode") == "blue-green" and int(expected_profile) >= 297:
        expected_evidence_fields.update({"online_migration", "bluegreen_drill", "dual_instance_peak"})
    if "migration_capacity" in evidence:
        from .migration_capacity_evidence import verify_migration_capacity_evidence
        try:
            verify_migration_capacity_evidence(manifest, evidence)
        except ValueError as exc:
            raise RuntimeError(f"Gate v2 {exc}") from exc
        expected_evidence_fields.add("migration_capacity")
    if set(evidence) != expected_evidence_fields:
        raise RuntimeError("Gate v2 evidence contains missing or unknown fields")
    validate_image_id(evidence.get("candidate_image_id", ""))
    if manifest.get("runner_sha256") != runner_checksum() and not (allow_historical_runner and _is_sha256(manifest.get("runner_sha256"))):
        raise RuntimeError("Gate v2 was created by a different release runner")
    expected_assets = release_asset_checksums(manifest["commit_sha"], manifest_release_asset_layout(manifest))
    if manifest.get("release_asset_sha256") != expected_assets:
        raise RuntimeError("Gate v2 release assets do not match manifest commit")
    release_units = release_unit_relative_paths(manifest_release_asset_layout(manifest))
    for field, unit in {
        "vm_validator_sha256": "validator",
        "vm_gate_signer_sha256": "gate_signer",
        "vm_dr_signer_sha256": "dr_signer",
    }.items():
        if manifest.get(field) != expected_assets[release_units[unit]]:
            raise RuntimeError(f"Gate v2 {field} does not match manifest commit")
    for field, path in {
        "vm_validator_sha256": RELEASE_PACKAGE_ROOT / "vm-validate.sh",
        "vm_gate_signer_sha256": RELEASE_PACKAGE_ROOT / "sign-gate.sh",
        "vm_dr_signer_sha256": RELEASE_PACKAGE_ROOT / "sign-dr-evidence.sh",
    }.items():
        if not allow_historical_runner and manifest.get(field) != sha256_file(path):
            raise RuntimeError(f"Gate v2 was created by a different {path.name}")
    if not allow_expired and int(manifest.get("expires_at", 0)) <= int(time.time()):
        raise RuntimeError("gate has expired")
    if any(evidence.get(field) is not True for field in (
        "integration_verified", "vm_database_boundary", "vm_redis_boundary", "data_dev_boundary",
    )):
        raise RuntimeError("Gate v2 lacks VM integration evidence")
    recovery_mode = (manifest.get("recovery_gate") or {}).get("mode")
    if recovery_mode is None:
        # Signed Gate v2 bundles created before recovery-gate classification
        # always ran the production restore probe.
        recovery_mode = "specialized"
    if recovery_mode == "fast":
        if evidence.get("vm_restore_verified") is not False:
            raise RuntimeError("fast Gate must not claim production restore verification")
    elif recovery_mode in {"specialized", "full"}:
        if evidence.get("vm_restore_verified") is not True:
            raise RuntimeError("recovery Gate lacks VM restore evidence")
    else:
        raise RuntimeError("Gate v2 recovery classification is invalid")
    baseline_image = evidence.get("production_current_image_id")
    validate_image_id(baseline_image)
    if baseline_image != manifest.get("production_current_image_id"):
        raise RuntimeError("Gate v2 production image is not bound to manifest")
    if evidence.get("production_snapshot_sha256") != manifest.get("production_snapshot_sha256") or not _is_sha256(evidence.get("production_snapshot_sha256")):
        raise RuntimeError("Gate v2 production snapshot checksum is invalid")
    if type(evidence.get("candidate_size")) is not int or evidence["candidate_size"] <= 0:
        raise RuntimeError("Gate v2 candidate size is invalid")
    if not _is_sha256(evidence.get("candidate_archive_sha256")):
        raise RuntimeError("Gate v2 candidate archive checksum is invalid")
    if catalog_sha256(manifest.get("migration_catalog", [])) != manifest.get("catalog_sha256"):
        raise RuntimeError("Gate v2 manifest catalog checksum is invalid")
    if evidence.get("catalog_sha256") != manifest.get("catalog_sha256"):
        raise RuntimeError("Gate v2 catalog checksum is not bound")
    if manifest.get("checksum_policy_sha256") != checksum_policy_sha256() or evidence.get("checksum_policy_sha256") != checksum_policy_sha256():
        raise RuntimeError("Gate v2 checksum policy is not current")
    if evidence.get("checksum_policy_version") != CHECKSUM_POLICY_VERSION:
        raise RuntimeError("Gate v2 checksum policy version is invalid")
    _validate_v2_pending(manifest, evidence)
    billing_baseline.check_gate(manifest, evidence)
    if manifest.get("deployment_mode") == "blue-green" and int(expected_profile) >= 297:
        from .bluegreen_vm import verify_bluegreen_gate
        from .online_migration import validate_online_migration

        if recovery_mode not in {"specialized", "full"}:
            raise RuntimeError("blue-green requires a signed old-image rehearsal")
        validate_online_migration(manifest, evidence)
        verify_bluegreen_gate(manifest, evidence)
    release_policy = evidence.get("release_policy")
    if not isinstance(release_policy, dict) or set(release_policy) != {"canary_verified", "restore_points_verified"}:
        raise RuntimeError("Gate v2 release policy evidence is invalid")
    expected_restore_points = recovery_mode in {"specialized", "full"}
    if release_policy.get("canary_verified") not in {True, "not_checked"} or release_policy.get("restore_points_verified") is not expected_restore_points:
        raise RuntimeError("Gate v2 release policy is not verified")
    archive_path = bundle_dir / "candidate.tar.gz"
    if not archive_path.is_file():
        raise RuntimeError("gate candidate archive is missing")
    digest = hashlib.sha256()
    with archive_path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if archive_path.stat().st_size != evidence["candidate_size"]:
        raise RuntimeError("Gate v2 candidate archive size does not match")
    if digest.hexdigest() != evidence.get("candidate_archive_sha256"):
        raise RuntimeError("gate candidate archive checksum does not match")
    return document


def verify_gate(bundle_dir: Path, public_key: Path, expected_profile: str, allow_expired: bool = False, allow_historical_runner: bool = False, accepted_schemas: frozenset[int] = frozenset({1, 2})) -> dict[str, Any]:
    """Verify a signed Gate and dispatch only after signature verification."""
    document = _verify_gate_signature(bundle_dir, public_key)
    schema = document.get("manifest", {}).get("schema") if isinstance(document, dict) else None
    if schema not in accepted_schemas:
        raise RuntimeError("gate schema is not accepted for this operation")
    if schema == 2:
        return verify_gate_v2(bundle_dir, public_key, expected_profile, allow_expired=allow_expired, allow_historical_runner=allow_historical_runner, verified_document=document)
    return verify_gate_v1(bundle_dir, public_key, expected_profile, allow_expired=allow_expired, allow_historical_runner=allow_historical_runner, verified_document=document)


def verify_vm_only_gate(
    bundle_dir: Path,
    public_key: Path,
    expected_profile: str,
    allow_expired: bool = False,
) -> dict[str, Any]:
    """Verify the isolated local-VM Gate without accepting production fields."""
    document = _verify_gate_signature(bundle_dir, public_key)
    if set(document) != {"gate_version", "profile_id", "manifest", "evidence"}:
        raise RuntimeError("VM-only Gate document shape is invalid")
    manifest = document["manifest"]
    evidence = document["evidence"]
    if not isinstance(manifest, dict) or not isinstance(evidence, dict):
        raise RuntimeError("VM-only Gate document is invalid")
    validate_build_dependency_binding(manifest, required="build_dependency_contract" in manifest)
    if document.get("gate_version") != 2 or document.get("profile_id") != int(expected_profile):
        raise RuntimeError("VM-only Gate identity is invalid")
    profile = get_profile(expected_profile)
    if expected_profile != CURRENT_RELEASE_PROFILE or profile.get("gate_schema") != 2:
        raise RuntimeError("VM-only Gate only accepts the current Gate v2 profile")
    optional_build_fields = {name for name in ("build_dependency_contract", "build_dependencies", "build_dependencies_sha256") if name in manifest}
    commit = validate_commit(str(manifest.get("commit_sha", "")))
    contract_digest = profile_contract_digest(commit, profile)
    contract_fields = {"parent_profile", "new_migrations", "profile_contract_sha256"} if contract_digest is not None else set()
    if set(manifest) != {
        "schema", "vm_only_schema", "scope", "release_id", "created_at", "expires_at", "commit_sha", "origin",
        "profile", "version", "vm_identity", "vm_port", "vm_data", "source_tree_sha256",
        "vm_only_validator_sha256", "vm_only_switch_sha256",
    } | optional_build_fields | contract_fields:
        raise RuntimeError("VM-only manifest contains unknown or missing fields")
    if contract_digest is not None and (
        manifest["parent_profile"] != profile["parent"]
        or manifest["new_migrations"] != profile["new_migrations"]
        or manifest["profile_contract_sha256"] != contract_digest
    ):
        raise RuntimeError("VM-only profile contract does not match the target commit")
    if manifest.get("schema") != 2 or manifest.get("vm_only_schema") != 1 or manifest.get("scope") != "vm-only":
        raise RuntimeError("VM-only manifest scope is invalid")
    if manifest.get("profile") != expected_profile or manifest.get("version") != profile["version"]:
        raise RuntimeError("VM-only manifest profile or version is invalid")
    if manifest.get("origin") != profile["origin"] or manifest.get("vm_identity") != "sub2api-dev":
        raise RuntimeError("VM-only manifest origin or identity is invalid")
    if manifest.get("vm_port") != 8211 or manifest.get("vm_data") != "/opt/sub2api-deploy/data-dev":
        raise RuntimeError("VM-only display target is invalid")
    if not re.fullmatch(r"[0-9a-f]{40}", str(manifest.get("source_tree_sha256", ""))):
        raise RuntimeError("VM-only source tree checksum is invalid")
    for field in ("vm_only_validator_sha256", "vm_only_switch_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", str(manifest.get(field, ""))):
            raise RuntimeError(f"VM-only {field} is invalid")
    if not allow_expired and int(manifest.get("expires_at", 0)) <= int(time.time()):
        raise RuntimeError("VM-only Gate has expired")
    expected_evidence = {
        "candidate_image_id", "candidate_archive_sha256", "candidate_size", "candidate_identity_verified",
        "candidate_health", "existing_app_health", "vm_database_boundary", "vm_redis_boundary", "data_dev_boundary",
    }
    if set(evidence) != expected_evidence:
        raise RuntimeError("VM-only Gate evidence contains unknown or missing fields")
    validate_image_id(str(evidence.get("candidate_image_id", "")))
    if evidence.get("candidate_identity_verified") is not True or evidence.get("candidate_health") != "pass":
        raise RuntimeError("VM-only candidate evidence is incomplete")
    if evidence.get("existing_app_health") != "pass" or any(evidence.get(field) is not True for field in ("vm_database_boundary", "vm_redis_boundary", "data_dev_boundary")):
        raise RuntimeError("VM-only environment evidence is incomplete")
    if type(evidence.get("candidate_size")) is not int or evidence["candidate_size"] <= 0:
        raise RuntimeError("VM-only candidate size is invalid")
    if not _is_sha256(evidence.get("candidate_archive_sha256")):
        raise RuntimeError("VM-only candidate archive checksum is invalid")
    archive_path = bundle_dir / "candidate.tar.gz"
    if not archive_path.is_file() or archive_path.is_symlink():
        raise RuntimeError("VM-only candidate archive is missing")
    if archive_path.stat().st_size != evidence["candidate_size"]:
        raise RuntimeError("VM-only candidate archive size does not match")
    digest = hashlib.sha256()
    with archive_path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != evidence["candidate_archive_sha256"]:
        raise RuntimeError("VM-only candidate archive checksum does not match")
    return document
